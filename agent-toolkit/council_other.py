"""Headless council turns using the participant's configured provider and model."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib

import tomlkit

from council_transport import (
    Adapter, Invocation, ParticipantError, check_vertex_adc, coordinator_search_path, cwd_dependent_aws_profiles, execute, git_worktree_roots,
    check_vertex_account, google_credentials_env, jsonl_events, native_settings, selected_vertex_adc,
)
from storage import Conflict, access_acl, atomic, set_metadata, sync_directory


def response_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ParticipantError("No final assistant text")
    return value


def gemini_home():
    return Path(os.environ.get("GEMINI_CLI_HOME") or Path.home()).resolve()


GEMINI_PROVIDER_VARS = frozenset("""
    GEMINI_API_KEY GEMINI_MODEL GEMINI_API_KEY_AUTH_MECHANISM GEMINI_CLI_CUSTOM_HEADERS
    GEMINI_FORCE_FILE_STORAGE GEMINI_FORCE_ENCRYPTED_FILE_STORAGE
    GEMINI_CLI_USE_COMPUTE_ADC GOOGLE_API_KEY GOOGLE_GENAI_USE_GCA GOOGLE_GENAI_USE_VERTEXAI
    GOOGLE_GENAI_API_VERSION GOOGLE_GEMINI_BASE_URL GOOGLE_VERTEX_BASE_URL
    GOOGLE_APPLICATION_CREDENTIALS google_application_credentials GOOGLE_EXTERNAL_ACCOUNT_ALLOW_EXECUTABLES
    GOOGLE_CLOUD_ACCESS_TOKEN GOOGLE_CLOUD_PROJECT
    GOOGLE_CLOUD_PROJECT_ID GOOGLE_CLOUD_LOCATION GOOGLE_CLOUD_QUOTA_PROJECT
    GOOGLE_CLOUD_REGION GOOGLE_CLOUD_UNIVERSE_DOMAIN GCLOUD_PROJECT
    CODE_ASSIST_ENDPOINT CODE_ASSIST_API_VERSION
    HTTP_PROXY HTTPS_PROXY NO_PROXY http_proxy https_proxy no_proxy
""".split())


def gemini_env(home):
    # Both prompt file switches accept "false" in the native prompt provider.
    # Activity, debug, and trace destinations are enabled by a nonempty path.
    env = {"GEMINI_CLI_HOME": str(home), "GEMINI_SYSTEM_MD": "false", "GEMINI_WRITE_SYSTEM_MD": "false",
           "GEMINI_CLI_ACTIVITY_LOG_TARGET": "", "GEMINI_DEBUG_LOG_FILE": "", "GEMINI_CONTEXT_TRACE_DIR": "",
           "GEMINI_TELEMETRY_ENABLED": "false", "GEMINI_TELEMETRY_LOG_PROMPTS": "false",
           "GEMINI_TELEMETRY_OUTFILE": ""}
    return env | google_credentials_env()


def gemini_dotenv_path(home, ignore_local_env, folder_trust_enabled):
    cwd = Path.cwd()
    # findEnvFile compares the walked absolute directory to the original
    # homedir() string, even when GEMINI_CLI_HOME is relative or a symlink.
    configured_home = os.environ.get("GEMINI_CLI_HOME") or os.environ.get("HOME") or str(home)
    if cwd != home and (cwd / ".gemini/settings.json").exists():
        raise ParticipantError("Gemini workspace settings can change its provider or model. Use --manual gemini.")
    # Native 0.71.1 searches up to the filesystem root before falling back to
    # home. Folder rules and IDE state determine trust before --skip-trust.
    # If either search could select a different dotenv, keep it in the native CLI.
    trust_setting = os.environ.get("GEMINI_CLI_TRUST_WORKSPACE")
    if os.environ.get("GEMINI_RESTRICTED_MODE") == "true" or trust_setting == "false":
        trust_modes = (False,)
    elif trust_setting == "true" or not folder_trust_enabled:
        trust_modes = (True,)
    else:
        trust_modes = (True, False)
    specific = home / ".gemini/.env"
    generic = home / ".env"
    personal = next((path for path in (specific, generic) if path.exists()), None)
    selections = set()
    for trusted in trust_modes:
        for directory in (cwd, *cwd.parents):
            path = directory / ".gemini/.env"
            if trusted and path.exists():
                spelling = str(path)
                break
            path = directory / ".env"
            if (str(directory) == configured_home or not ignore_local_env) and path.exists():
                spelling = str(path)
                break
        else:
            path = personal if trusted else generic
            spelling = os.path.normpath(os.path.join(configured_home, path.relative_to(home))) if path else ""
            if path is not None and not path.exists():
                path = None
        if path is not None and path not in (specific, generic):
            raise ParticipantError("Gemini can select a project or ancestor .env instead of its home profile. "
                                   "Use --manual gemini.")
        if path != personal:
            raise ParticipantError("Gemini workspace trust affects which home .env supplies its provider. "
                                   "Use --manual gemini.")
        # Native classifies project files by the spelling of the chosen path.
        selections.add((path, path is not None and ".gemini" not in spelling))
    if len(selections) != 1:
        raise ParticipantError("Gemini workspace trust changes the .env selection. Use --manual gemini.")
    return selections.pop()


def dotenv_records(contents, name):
    """Read unambiguous single-line assignments shared by the two native dotenv parsers."""
    pattern = (r"[ \t]*(?:export[ \t]+)?([\w.-]+)[ \t]*(?:=[ \t]*|:[ \t]+)"
               r"""('[^']*'|"[^"]*"|`[^`]*`|[^\s#'"`][^#]*)?[ \t]*(?:#.*)?""")
    if any(char in contents for char in ("\0", "\u2028", "\u2029")):
        raise ParticipantError(f"Unsupported characters in {name} home .env. Use --manual {name.lower()}.")
    for line in contents.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry = re.fullmatch(pattern, line, flags=re.ASCII)
        if not entry:
            raise ParticipantError(f"Unsupported {name} home .env syntax. Use --manual {name.lower()}.")
        key, value = entry[1], entry[2] or ""
        if value[:1] in ("'", '"', "`") and value[-2:-1] == "\\":
            raise ParticipantError(f"Ambiguous quoting in {name} home .env. Use --manual {name.lower()}.")
        literal = value[1:-1] if value[:1] in ("'", '"', "`") else value.strip()
        if name == "Gemini" and value.startswith('"'):
            # dotenv.parse expands these escapes only inside double quotes.
            literal = literal.replace(r"\n", "\n").replace(r"\r", "\r")
        yield key, literal, line[:entry.end(2)] if entry[2] else key + "="


def gemini_dotenv(path, selected, excluded):
    # Leave original quoting, duplicate keys and shell precedence to Gemini.
    if path is None:
        return "", {}
    try:
        contents = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise ParticipantError("Cannot read the Gemini home .env file. Use --manual gemini.") from None
    referenced = {a or b for a, b in re.findall(r"\$(?:(\w+)|\{([^}:]+))", json.dumps(selected))}
    records = []
    provider_values = {}
    for key, literal, record in dotenv_records(contents, "Gemini"):
        if key in excluded:
            continue
        if key in GEMINI_PROVIDER_VARS:
            provider_values[key] = literal
            records.append(record)
        elif key not in os.environ and (key in referenced or key.upper().startswith((
                "GOOGLE_", "CODE_ASSIST_", "CLOUDSDK_", "GCE_", "AWS_", "SSL_CERT_", "GRPC_", "OAUTH_",
                "GEMINI_FORCE_", "GEMINI_CLI_AUTH_", "GEMINI_CLI_SYSTEM_"))
                or key in ("CLOUD_SHELL", "ALL_PROXY", "all_proxy", "NODE_EXTRA_CA_CERTS")):
            raise ParticipantError("Unsupported provider setting in Gemini home .env. Use --manual gemini.")
    if records and (os.environ.get("GEMINI_RESTRICTED_MODE") == "true"
                    or os.environ.get("GEMINI_CLI_TRUST_WORKSPACE") == "false"
                    or os.environ.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH")):
        raise ParticipantError("Gemini's workspace trust setting restricts its home .env. Use --manual gemini.")
    effective = provider_values | os.environ
    for key in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
        if credentials := effective.get(key):
            if key not in os.environ and not Path(credentials).is_absolute():
                raise ParticipantError("Relative Gemini credential path in .env. Use --manual gemini.")
            break
    return "".join(record + "\n" for record in records), provider_values


def check_gemini_auth(selected, env):
    # 0.71.1 infers gateway before Gemini API key auth when a base URL is
    # present, then its headless auth validator rejects the gateway method.
    auth = selected.get("security", {}).get("auth", {})
    method = env.get("GEMINI_CLI_AUTH_OVERRIDE")
    if method not in ("oauth-personal", "gemini-api-key", "vertex-ai", "cloud-shell",
                      "compute-default-credentials", "gateway"):
        method = auth.get("selectedType")
        if isinstance(method, str) and "$" in method:
            # Gemini expands settings after loading its dotenv file.
            def substitute(match):
                value = env.get(match[1] or match[2])
                if match[3] is not None and not value:
                    return match[3]
                return match[0] if value is None else value

            method = re.sub(r"\$(?:(\w+)|\{([^}]+?)(?::-([^}]*))?\})", substitute, method, flags=re.ASCII)
    # The CLI migrates a missing or legacy login before headless auth inference.
    if (not method or method == "cloud-shell") and (
            env.get("CLOUD_SHELL") == "true" or env.get("GEMINI_CLI_USE_COMPUTE_ADC") == "true"):
        method = "compute-default-credentials"
    if not method:
        if env.get("GOOGLE_GENAI_USE_GCA") == "true":
            method = "oauth-personal"
        elif env.get("GOOGLE_GENAI_USE_VERTEXAI") == "true":
            method = "vertex-ai"
        elif env.get("GOOGLE_GEMINI_BASE_URL"):
            method = "gateway"
        elif env.get("GEMINI_API_KEY"):
            method = "gemini-api-key"
    if method == "gateway" and auth.get("useExternal") is not True:
        raise ParticipantError("Gemini headless auth cannot validate this gateway. Use --manual gemini.")
    uses_access_token = env.get("GOOGLE_GENAI_USE_GCA") and env.get("GOOGLE_CLOUD_ACCESS_TOKEN")
    if (method in (None, "cloud-shell", "compute-default-credentials", "oauth-personal") and not uses_access_token
            and env.get("GEMINI_FORCE_ENCRYPTED_FILE_STORAGE") == "true"
            and (gemini_home() / ".gemini/oauth_creds.json").is_file()):
        raise ParticipantError("Complete the Gemini credential migration in the native profile or use --manual gemini.")
    if method in ("compute-default-credentials", "oauth-personal"):
        # Code Assist tries its saved login and the uppercase credential file
        # before falling back. It ignores the SDK's lowercase and well-known paths.
        if not uses_access_token:
            allow_executables = env.get("GOOGLE_EXTERNAL_ACCOUNT_ALLOW_EXECUTABLES") == "1"
            if env.get("GEMINI_FORCE_ENCRYPTED_FILE_STORAGE") != "true":
                check_vertex_adc(gemini_home() / ".gemini/oauth_creds.json", "gemini", optional=True,
                                 allow_executables=allow_executables)
            if candidate := env.get("GOOGLE_APPLICATION_CREDENTIALS"):
                check_vertex_adc(Path(candidate), "gemini", optional=True, allow_executables=allow_executables)
        return
    if method != "vertex-ai" or env.get("GOOGLE_API_KEY"):
        return
    # The SDK can fall back to GEMINI_API_KEY for an express-mode request
    # without a project or location. Otherwise Vertex uses application default credentials.
    if env.get("CLOUD_SHELL") != "true" and env.get("GEMINI_API_KEY", "").strip() and not any(
            env.get(key, "").strip() for key in ("GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION")):
        return
    selected_path = env.get("GOOGLE_APPLICATION_CREDENTIALS") or env.get("google_application_credentials")
    if selected_path:
        check_vertex_adc(Path(selected_path), "gemini")
    elif env.get("HOME"):
        default = Path(env["HOME"]) / ".config/gcloud/application_default_credentials.json"
        if default.exists():
            if not default.is_absolute():
                raise ParticipantError("Relative Gemini Vertex credential home. Use --manual gemini.")
            check_vertex_adc(default, "gemini")


def gemini_probe_env(work):
    # Even flag checks can load settings. Block dotenv discovery above scratch.
    (work / ".env").touch(mode=0o600)
    return gemini_env(work)


def gemini_policy(work):
    # Gemini ignores supplemental admin policies when system policies exist.
    # Managed settings can also re-enable tools or workspace integrations.
    if (not sys.platform.startswith("linux") or Path("/etc/gemini-cli/settings.json").exists()
            or Path("/etc/gemini-cli/system-defaults.json").exists()
            or any(Path("/etc/gemini-cli/policies").glob("*.toml"))
            or os.environ.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH")
            or os.environ.get("GEMINI_CLI_SYSTEM_DEFAULTS_PATH")):
        raise ParticipantError("Gemini has managed settings or an unsupported platform. Use --manual gemini.")
    home = gemini_home()
    source = home / ".gemini"
    oauth = source / "oauth_creds.json"
    if oauth.is_symlink() or (oauth.is_file() and not os.access(oauth.parent, os.W_OK | os.X_OK, effective_ids=True)):
        raise ParticipantError("Gemini cannot safely publish refreshes to this OAuth store. Use --manual gemini.")
    selected = {}
    excluded = []
    ignore_local_env = False
    folder_trust_enabled = True
    if (source / "settings.json").is_file():
        try:
            previous = native_settings(source / "settings.json")
            selected.update({key: previous[key] for key in ("model", "modelConfigs") if key in previous})
            router = previous.get("experimental", {}).get("gemmaModelRouter", {})
            router_enabled = router.get("enabled", False)
            selected["security"] = {"auth": previous.get("security", {}).get("auth", {})}
            excluded = previous.get("advanced", {}).get("excludedEnvVars") or []
            ignore_local_env = previous.get("advanced", {}).get("ignoreLocalEnv") is True
            folder_trust_enabled = previous.get("security", {}).get("folderTrust", {}).get("enabled") is not False
            if not isinstance(excluded, list) or not isinstance(selected["security"]["auth"], dict):
                raise ValueError
        except (ValueError, AttributeError, TypeError):
            raise ParticipantError("Cannot read Gemini provider settings. Use --manual gemini.") from None
        if router_enabled is not False:
            # An enabled router changes the classifier and may start a user-configured binary.
            raise ParticipantError("Gemini uses a local Gemma model router. Use --manual gemini.")
    path, is_project_env = gemini_dotenv_path(home, ignore_local_env, folder_trust_enabled)
    dotenv, provider_values = gemini_dotenv(path, selected, excluded if is_project_env else ())
    effective = provider_values | os.environ
    check_gemini_auth(selected, effective)
    return selected, dotenv


def publish_gemini_refresh(source, private, original, info, acl):
    if not private.is_file():
        return  # A failed isolated login must not clear the user's credentials.
    refreshed = private.read_bytes()
    if refreshed == original:
        return
    # Retain a usable refresh even if the native CLI rewrote the original
    # token concurrently, or if durable publication fails.
    try:
        parsed = json.loads(refreshed)
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError
    except (UnicodeError, ValueError):
        raise ParticipantError("Gemini wrote an invalid OAuth refresh. The saved login was preserved.") from None
    try:
        atomic(source, refreshed, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, acl, expected=info)
    except (Conflict, OSError) as exc:
        fd, recovery = tempfile.mkstemp(dir=source.parent, prefix=".council-oauth-recovery-")
        with os.fdopen(fd, "wb") as saved:
            saved.write(refreshed)
            saved.flush()
            set_metadata(fd, 0o600, info.st_uid, info.st_gid, None)
            os.fsync(fd)
        sync_directory(source.parent)
        raise ParticipantError(f"Gemini OAuth refresh conflicted with the saved login or could not be "
                               f"published. The refreshed credentials are available at {recovery}.") from exc


@contextmanager
def gemini_oauth(source, private):
    # Gemini atomically renames its refresh over oauth_creds.json. An individual
    # symlink there cannot persist a refresh. Serialize council refreshes, and
    # compare the original inode before sharing a native client's new tokens.
    if not source.is_file():
        yield
        return
    directory = os.open(source.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ParticipantError("Another Gemini council turn is using the OAuth credentials. Retry when it finishes.") from None
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            acl = access_acl(stream.fileno())
            original = stream.read()
        with os.fdopen(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as copy:
            copy.write(original)
        original_error = None
        try:
            yield
        except BaseException as exc:
            original_error = exc
            raise
        finally:
            try:
                publish_gemini_refresh(source, private, original, info, acl)
            except (ValueError, OSError) as refresh_error:
                if isinstance(original_error, (SystemExit, KeyboardInterrupt)):
                    print(f"Gemini OAuth recovery: {refresh_error}", file=sys.stderr)
                elif original_error is not None:
                    raise ParticipantError(f"{original_error}; {refresh_error}") from original_error
                else:
                    raise
    finally:
        os.close(directory)


def gemini(prompt, work):
    selected, dotenv = gemini_policy(work)
    policy = work / "policy"
    policy.mkdir()
    (policy / "council.toml").write_text('[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 999\n')
    # Startup hooks and MCP discovery happen before model tool policies apply.
    # Keep their registries out of this temporary CLI home.
    source = gemini_home() / ".gemini"
    private = work / "gemini-home" / ".gemini"
    private.mkdir(mode=0o700, parents=True)
    # Shadow ancestor dotenv files. Auth inference reads settings before
    # --skip-trust takes effect, so trust this directory in the private home.
    (work / ".env").touch(mode=0o600)
    if dotenv:
        (private / "trustedFolders.json").write_text(json.dumps({str(work.resolve()): "TRUST_FOLDER"}))
        directory = work / ".gemini"
        directory.mkdir(mode=0o700)
        with os.fdopen(os.open(directory / ".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            stream.write(dotenv)
    for name in ("gemini-credentials.json", "google_accounts.json"):
        if (source / name).is_file():
            (private / name).symlink_to((source / name).absolute())
    (private / "settings.json").write_text(json.dumps(selected | {
        "admin": {"secureModeEnabled": True, "mcp": {"enabled": False},
                  "extensions": {"enabled": False}, "skills": {"enabled": False}},
        "hooksConfig": {"enabled": False},
        "tools": {"core": [], "discoveryCommand": "", "callCommand": ""},
        "mcp": {"serverCommand": ""},
    }))
    return Invocation(["gemini", "--skip-trust", "--admin-policy", str(policy), "--approval-mode", "default",
                       "--output-format", "json", "--prompt", "Reply to the council packet."],
                      "Council packet:\n" + prompt, gemini_env(private.parent),
                      lambda: gemini_oauth(source / "oauth_creds.json", private / "oauth_creds.json"))


def gemini_text(stdout, work):
    result = json.loads(stdout)
    if not isinstance(result, dict) or "error" in result:
        raise ParticipantError("Gemini returned an error or an invalid result")
    if result.get("stats", {}).get("tools", {}).get("totalCalls", 0) != 0:
        raise ParticipantError("Gemini reported a tool call during its council turn")
    return response_text(result.get("response"))


def qwen_profile():
    configured = os.environ.get("QWEN_HOME")
    if configured is None:
        # The packaged Node launcher bootstraps QWEN_HOME from the first home
        # dotenv file that sets it. Use its parser for quoting and duplicates.
        for path in (Path.home() / ".qwen/.env", Path.home() / ".env"):
            if not path.is_file():
                continue
            contents = path.read_bytes()
            if b"QWEN_HOME" not in contents:
                continue
            script = r"""const source = require('node:fs').readFileSync(0, 'utf8').replace(/^\uFEFF/, '')
                .replace(/^(\s*(?:export\s+)?QWEN_HOME):[^\S\r\n]+/gm, '$1=');
                process.stdout.write(require('node:util').parseEnv(source).QWEN_HOME || '');"""
            parsed = subprocess.run([shutil.which("node") or "node", "-e", script], input=contents,
                                    capture_output=True, env={"PATH": os.defpath}, timeout=5)
            if parsed.returncode:
                raise ParticipantError("Cannot resolve the Qwen home .env. Use --manual qwen.")
            configured = parsed.stdout.decode()
            if configured:
                break
    if not configured:
        return Path.home() / ".qwen", False
    if configured == "~" or configured.startswith(("~/", "~\\")):
        return Path.home().joinpath(*re.split(r"[/\\]+", configured[2:])), True
    return Path(configured).absolute(), True


def check_qwen_credentials(files, settings_env, auth, model, providers, protocols):
    method = auth.get("selectedType")
    if method and method != "vertex-ai":
        return
    upper = "GOOGLE_APPLICATION_CREDENTIALS"
    lower = upper.lower()
    # Qwen fills unset variables from the first home file, then settings.env.
    # In one dotenv file the last assignment wins.
    keys = {upper, lower, "GOOGLE_API_KEY", "GOOGLE_MODEL", "GOOGLE_CLOUD_PROJECT", "QWEN_OAUTH",
            "OPENAI_API_KEY", "OPENAI_MODEL", "QWEN_MODEL", "OPENAI_BASE_URL", "GEMINI_MODEL", "GEMINI_API_KEY"}
    dotenv = {}
    for contents in files:
        if not any(key.encode() in contents for key in keys):
            continue
        values = {key: value for key, value, _ in dotenv_records(contents.decode("utf-8-sig"), "Qwen")
                  if key in keys}
        for key, value in values.items():
            if value:
                dotenv.setdefault(key, value)
    env = settings_env | dotenv | {k: v for k, v in os.environ.items() if v}
    if not method:
        if (not env.get("GOOGLE_MODEL") or not (env.get("GOOGLE_CLOUD_PROJECT") or env.get("GOOGLE_API_KEY"))
                or env.get("QWEN_OAUTH") or env.get("GEMINI_API_KEY") and env.get("GEMINI_MODEL")
                or env.get("OPENAI_API_KEY") and (env.get("OPENAI_MODEL") or env.get("QWEN_MODEL"))
                and env.get("OPENAI_BASE_URL")):
            return
    if env.get("GOOGLE_API_KEY") or auth.get("apiKey"):
        return
    name = model.get("name") or env.get("GOOGLE_MODEL")
    if isinstance(name, str):
        name = re.sub(r"^(?:\$runtime\|[^|]+\|)+", "", name)
    matches = [entry for provider, models in providers.items() if protocols.get(provider, provider) == "vertex-ai"
               for entry in models if entry.get("id") == name]
    if matches:
        active = next((m for m in matches if model.get("baseUrl") and m.get("baseUrl") == model["baseUrl"]), matches[0])
        # With an explicit envKey the native model validator requires an API key.
        if active.get("envKey"):
            return
    selected = selected_vertex_adc(env)
    if selected is None:
        return
    for key in (upper, lower):
        if env.get(key):
            # qwen_env anchors exported paths before the cwd change. Native
            # dotenv and settings overlay the process later.
            if os.environ.get(key) or selected.is_absolute():
                break
            raise ParticipantError("Relative or unresolved Qwen credential path in the active profile. Use --manual qwen.")
    else:
        if not selected.is_absolute():
            raise ParticipantError("Relative Qwen Vertex credential home. Use --manual qwen.")
    check_vertex_adc(selected, "qwen")


def qwen_settings_policy(work):
    # Version 0.29.1 rewrites old settings. The user layer is disposable,
    # while system defaults and policy must be read from their real locations.
    cwd = Path.cwd()
    home = Path.home()
    if cwd != home.resolve() and (cwd / ".qwen/settings.json").exists():
        raise ParticipantError("Qwen workspace settings can select a different provider or model. Use --manual qwen.")
    # Qwen looks for a trusted .qwen/.env or .env from cwd upwards, even
    # across a Git root. At HOME it switches to its normal home candidates.
    # Any variable can supply a model provider's configured envKey.
    for directory in (cwd, *cwd.parents):
        if directory == home:
            break
        if (directory / ".qwen/.env").exists() or (directory / ".env").exists():
            raise ParticipantError("Qwen can use project or ancestor .env credentials. Use --manual qwen.")
    system_dir = "/Library/Application Support/QwenCode" if sys.platform == "darwin" else "/etc/qwen-code"
    system = Path(os.environ.get("QWEN_CODE_SYSTEM_SETTINGS_PATH") or Path(system_dir) / "settings.json").absolute()
    defaults = Path(os.environ.get("QWEN_CODE_SYSTEM_DEFAULTS_PATH")
                    or system.with_name("system-defaults.json")).absolute()
    profile, custom_home = qwen_profile()
    user_path = profile / "settings.json"
    user = {}
    auth_settings = {}
    model_settings = {}
    providers = {}
    protocols = {}
    settings_env = {}
    env_oauth = bool(os.environ.get("QWEN_OAUTH"))
    for path in (defaults, user_path, system):
        if not path.is_file():
            continue
        try:
            settings = native_settings(path, encoding="utf-8-sig")
            version = settings.get("$version")
            layer_auth = settings.get("security", {}).get("auth", {})
            auth_settings.update(layer_auth)
            if (version is None or version == 1) and "selectedType" not in layer_auth and settings.get("selectedAuthType"):
                auth_settings["selectedType"] = settings["selectedAuthType"]
            model_settings.update(settings.get("model", {}) if isinstance(settings.get("model"), dict) else {})
            providers.update(settings.get("modelProviders", {}))
            protocols.update(settings.get("providerProtocol", {}))
            layer_env = settings.get("env", {})
            env_oauth |= bool(layer_env.get("QWEN_OAUTH"))
            settings_env.update(layer_env)
        except (ValueError, AttributeError):
            raise ParticipantError(f"Cannot verify the Qwen settings file {path}. Use --manual qwen.") from None
        if path == user_path:
            user = settings
        if path in (system, defaults) and (type(version) not in (int, float) or version < 4 or version == 5):
            raise ParticipantError(f"Qwen would migrate {path}. Open Qwen directly to migrate it or use --manual qwen.")
    # Qwen substitutes settings from the configured home .env. With the
    # default home it also uses ~/.env as a fallback for missing variables.
    # Dotenv resolves the last assignment in one file, so append the higher
    # priority profile last. The native loader still reads its usual ~/.env.
    primary = profile / ".env"
    generic = home / ".env"
    candidates = dict.fromkeys((primary, home / ".qwen/.env", generic))
    home_files = {path: path.read_bytes() for path in candidates if path.is_file()}
    check_qwen_credentials(home_files.values(), settings_env, auth_settings, model_settings, providers, protocols)
    selected_auth = auth_settings.get("selectedType")
    dotenv = home_files.get(primary, b"")
    if not custom_home and generic in home_files:
        dotenv = home_files[generic] + b"\n" + dotenv
    if not selected_auth:
        env_oauth |= any(re.search(rb"(?m)^\s*(?:export\s+)?QWEN_OAUTH\s*[=:]", contents)
                         for contents in home_files.values())
    if (selected_auth in ("qwen-oauth", "qwen-subscription") or (not selected_auth and env_oauth)
            or (isinstance(selected_auth, str) and "$" in selected_auth)):
        raise ParticipantError("Cannot preserve a file-backed or unresolved Qwen login in a private home. "
                               "Use --manual qwen.")
    return user, dotenv, system, defaults


def qwen_env(work):
    # The first workspace dotenv ends Qwen's upward search. An empty one
    # leaves home credentials available without consulting scratch ancestors.
    (work / ".env").touch(mode=0o600, exist_ok=False)
    # Usage statistics and SDK request logging have independent switches.
    # Qwen also writes its usage journal and cleanup markers directly to QWEN_HOME.
    return {**google_credentials_env(), "QWEN_HOME": str(work / "qwen-home"),
            "QWEN_RUNTIME_DIR": str(work / "qwen-runtime"),
            "QWEN_USAGE_STATISTICS_ENABLED": "false", "QWEN_TELEMETRY_ENABLED": "false",
            "QWEN_TELEMETRY_LOG_PROMPTS": "false", "QWEN_TELEMETRY_INCLUDE_SENSITIVE_SPAN_ATTRIBUTES": "false",
            "QWEN_TELEMETRY_OUTFILE": os.devnull, "QWEN_DEBUG_LOG_FILE": "0",
            "DEBUG": "0", "DEBUG_MODE": "0", "QWEN_DEBUG": "0", "QWEN_CODE_RELAUNCH_ARGS": "",
            "OPENAI_LOG": "off", "GEMINI_NEXT_GEN_API_LOG": "off",
            "QWEN_SYSTEM_MD": "false", "QWEN_SYSTEM_IDENTITY_MD": "false", "QWEN_WRITE_SYSTEM_MD": "false"}


def qwen(prompt, work):
    settings, dotenv, system, defaults = qwen_settings_policy(work)
    env = qwen_env(work) | {"QWEN_CODE_SYSTEM_SETTINGS_PATH": str(system),
                            "QWEN_CODE_SYSTEM_DEFAULTS_PATH": str(defaults)}
    private = Path(env["QWEN_HOME"])
    private.mkdir(mode=0o700)
    # The native CLI can migrate the private copy. Keep input/output files
    # selected for the interactive dual-output interface out of the turn.
    settings.pop("dualOutput", None)
    (private / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    if dotenv:
        (private / ".env").write_bytes(dotenv)
    return Invocation(["qwen", "--safe-mode", "--max-tool-calls", "0", "--advisor", "off",
                       "--telemetry=false", "--telemetry-log-prompts=false", "--openai-logging=false",
                       "--openai-logging-dir", str(work / "openai-logs"),
                       "--chat-recording=false", "--output-format", "json",
                       "--prompt", "Reply to the council packet."], "Council packet:\n" + prompt, env)


def qwen_text(stdout, work):
    # The bundled Google SDK uses console.debug (stdout) before Qwen's JSON
    # when an explicit Vertex key takes precedence over a configured project.
    notice = ("The user provided Vertex AI API key will take precedence over the project/location "
              "from the environment variables.\n")
    events = json.loads(stdout.removeprefix(notice))
    result = events[-1] if isinstance(events, list) and events else None
    if (not isinstance(result, dict) or result.get("type") != "result"
            or result.get("subtype") != "success" or result.get("is_error") is not False):
        raise ParticipantError("Qwen returned no successful terminal result")
    return response_text(result.get("result"))


def native_output(binary, args, work, env):
    # Effective configuration may contain credentials. Keep it out of diagnostics.
    with tempfile.TemporaryFile(dir=work) as output:
        try:
            status = execute([binary, "--pure", *args], work, os.environ | env,
                             b"", output, subprocess.DEVNULL, 15)
        except subprocess.TimeoutExpired:
            raise ParticipantError(f"{binary} timed out checking {args[0]}. Use packet exchange.") from None
        if status or output.tell() > 4 * 1024 * 1024:
            raise ParticipantError(f"{binary} could not verify {args[0]}. Use packet exchange.")
        output.seek(0)
        return output.read().decode()


def inspect_native(binary, args, work, env):
    try:
        resolved = json.loads(native_output(binary, ["debug", *args], work, env))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ParticipantError(f"{binary} returned an unexpected {args[0]} format") from None
    if not isinstance(resolved, dict):
        raise ParticipantError(f"{binary} returned an unexpected {args[0]} format")
    return resolved


def family_probe_env(binary, work):
    prefix = binary.upper()
    home = work / "home"
    home.mkdir(mode=0o700)
    database = work / "data" / binary / "council.db"
    # The packaged Kilo CLI can initialize its DB and config even for --help.
    return {"HOME": str(home), "XDG_CONFIG_HOME": str(work / "config"),
            "XDG_CACHE_HOME": str(work / "cache"), "XDG_DATA_HOME": str(work / "data"),
            "XDG_STATE_HOME": str(work / "state"), prefix + "_DB": str(database),
            prefix + "_TEST_HOME": str(home), prefix + "_CONFIG": "",
            prefix + "_CONFIG_DIR": "", prefix + "_CONFIG_CONTENT": "", prefix + "_TUI_CONFIG": "",
            prefix + "_DISABLE_PROJECT_CONFIG": "true"}


def check_family_project(binary, profile_home):
    if os.environ.get(binary.upper() + "_DISABLE_PROJECT_CONFIG", "").lower() in ("true", "1"):
        return
    cwd = Path.cwd()
    ancestors = [cwd, *cwd.parents]
    try:
        root, primary = git_worktree_roots(linked=binary == "kilo")
    except ParticipantError as exc:
        raise ParticipantError(f"{exc}. Use --manual {binary}.") from None
    if root is not None:
        ancestors = ancestors[:ancestors.index(root) + 1]
    configs = ("opencode.json", "opencode.jsonc")
    hidden = (".opencode",)
    if binary == "kilo":
        configs += ("kilo.json", "kilo.jsonc")
        hidden = (".kilo", ".kilocode")

    def check(directory, names):
        if any((directory / name).exists() for name in names):
            raise ParticipantError(f"{binary} project configuration can select its provider or model. "
                                   f"Use --manual {binary}.")

    # Inspect entry names only. Native discovery can load plugins or rewrite
    # project config. Run the CLI only against the private home and scratch cwd.
    home = profile_home.resolve()
    for directory in ancestors:
        check(directory, configs)
        # The home directories are already snapshotted as personal config.
        if directory != home:
            check(directory, hidden)
        if primary is not None:
            check(primary / directory.relative_to(root), hidden)


FAMILY_STRING = r'"(?:\\.|[^"\\])*"'
FAMILY_COMMENT = r'//[^\r\n]*|/\*[\s\S]*?\*/'


def clear_instruction_files(text):
    # Native config merging concatenates instructions. Empty the top-level
    # arrays in every copy, retaining other JSONC and native substitutions
    # verbatim. Check the resolved config in case a substitution added a list.
    tokens = re.finditer(FAMILY_STRING + "|" + FAMILY_COMMENT + r"|[\[\]{}:,]", text)
    depth = 0
    field = None
    start = None
    kept = []
    offset = 0
    for token in tokens:
        value = token[0]
        if value.startswith(("//", "/*")):
            continue
        if value in ("[", "{"):
            if value == "[" and depth == 1 and field == '"instructions"':
                start = token.end()
            depth += 1
        elif value in ("]", "}"):
            depth -= 1
            if depth == 1 and start is not None:
                kept.append(text[offset:start])
                offset = token.start()
                start = None
        elif depth == 1 and value != ":":
            field = value
    return "".join(kept) + text[offset:]


def inline_family_config(text):
    clean = re.sub(FAMILY_STRING + "|" + FAMILY_COMMENT, lambda m: m[0] if m[0][0] == '"' else " ", text)
    clean = re.sub(FAMILY_STRING + r'|,(?=\s*[}\]])', lambda m: " " if m[0] == "," else m[0], clean)
    try:
        config = json.loads(clean)
    except json.JSONDecodeError:
        config = None
    if not isinstance(config, dict):
        raise ParticipantError("Cannot isolate inline provider configuration. Use packet exchange.")
    config.pop("instructions", None)
    return json.dumps(config, ensure_ascii=False)


def copy_settings(file, target, *, config=False):
    # Native JSON/JSONC and agent frontmatter can substitute credentials via
    # {file:...}. Preserve their original base when moving them to private storage.
    text = file.read_text()
    if config:
        text = clear_instruction_files(text)

    if re.search(r'\{env:(?:HOME|XDG_(?:DATA|CONFIG|CACHE|STATE)_HOME)\}', text):
        raise ParticipantError(f"Cannot relocate a home-dependent setting in {file}. Use packet exchange.")

    def reference(match):
        raw = match[1]
        if "{" in raw or "\\" in raw:
            raise ParticipantError(f"Cannot relocate the file reference in {file}. Use packet exchange.")
        source = Path(raw).expanduser()
        resolved = str(file.parent / source)
        if any(c in resolved for c in ('"', "}", "\\", "\n")):
            raise ParticipantError(f"Cannot relocate the file reference in {file}. Use packet exchange.")
        return "{file:" + resolved + "}"

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(re.sub(r"\{file:([^}]+)\}", reference, text))


def copy_family_config(binary, work, env):
    prefix = binary.upper()
    if (sys.platform != "linux" or Path("/etc", binary).exists()
            or os.environ.get(prefix + "_TEST_MANAGED_CONFIG_DIR")):
        raise ParticipantError(f"{binary} has an unverified managed configuration. Use packet exchange.")
    profile_home = Path(os.environ.get(prefix + "_TEST_HOME") or Path.home())
    check_family_project(binary, profile_home)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    dirs = [(config_home / binary, work / "config" / binary),
            (profile_home / ("." + binary), work / "home" / ("." + binary))]
    if binary == "kilo":
        dirs.append((profile_home / ".kilocode", work / "home" / ".kilocode"))
    for suffix in ("_CONFIG_DIR", "_CONFIG"):
        if value := os.environ.get(prefix + suffix):
            source = Path(value)
            if not source.is_absolute() or not (source.is_dir() if suffix == "_CONFIG_DIR" else source.is_file()):
                raise ParticipantError(f"Cannot locate the absolute {prefix + suffix}. Use packet exchange.")
            if suffix == "_CONFIG_DIR":
                target = work / "extra-config"
                dirs.append((source, target))
            else:
                target = work / "extra-file" / source.name
                copy_settings(source, target, config=True)
            env[prefix + suffix] = str(target)
    for original, private in dirs:
        if not original.is_absolute() or (original / "config").exists():
            raise ParticipantError(f"Cannot snapshot the {binary} config directory. Use packet exchange.")
        if not original.is_dir():
            continue
        # ConfigPlugin.load follows links and includes dotfiles, but only
        # directly inside plugin/ and plugins/. The private copy omits them.
        if not native_family_pure(binary):
            for subdir in ("plugin", "plugins"):
                try:
                    if any(entry.name.endswith((".ts", ".js")) and entry.is_file()
                           for entry in (original / subdir).iterdir()):
                        raise family_plugin_error(binary)
                except (FileNotFoundError, NotADirectoryError):
                    pass
        private.mkdir(parents=True, exist_ok=True)
        for name in ("config.json", "opencode.json", "opencode.jsonc", "kilo.json", "kilo.jsonc",
                     ".bash-permission-migrated"):
            source = original / name
            if source.is_file():
                copy_settings(source, private / name, config=name.endswith((".json", ".jsonc")))
        for subdir in ("agents", "agent", "modes", "mode"):
            for directory, children, files in os.walk(original / subdir):
                base = Path(directory)
                if any((base / child).is_symlink() for child in children):
                    raise ParticipantError(f"Cannot snapshot linked {binary} agent directories. Use packet exchange.")
                for filename in files:
                    if filename.endswith(".md"):
                        source = base / filename
                        copy_settings(source, private / source.relative_to(original))
    if content := os.environ.get(prefix + "_CONFIG_CONTENT"):
        content = inline_family_config(content)
        if "{file:" in content or re.search(r"\{env:(?:HOME|XDG_(?:DATA|CONFIG|CACHE|STATE)_HOME)\}", content):
            raise ParticipantError(f"{prefix}_CONFIG_CONTENT contains path-dependent settings. Use packet exchange.")
        env[prefix + "_CONFIG_CONTENT"] = content


def sdk_file(variable, default=None):
    """Resolve a credential path in the caller's environment before changing cwd and HOME."""
    value = os.environ.get(variable)
    if value:
        return Path(value).expanduser().absolute()
    return default


def allowed_providers(ids, current):
    ids = set(ids).difference(current.get("disabled_providers", []))
    if "enabled_providers" in current:
        ids.intersection_update(current["enabled_providers"])
    return ids


def family_configured_model(binary, current):
    default = current.get("default_agent") or ("code" if binary == "kilo" else "build")
    return current.get("agent", {}).get(default, {}).get("model") or current.get("model") or ""


def family_recent_models(binary, state):
    try:
        entries = json.loads((state / binary / "model.json").read_bytes()).get("recent", [])
        return [(r["providerID"], r["modelID"]) for r in entries if isinstance(r, dict)
                and isinstance(r.get("providerID"), str) and isinstance(r.get("modelID"), str)]
    except (FileNotFoundError, ValueError, AttributeError, TypeError):
        return []  # The native clients ignore missing or malformed recent-model metadata.


def provider_ids(binary, current, recent=None):
    model = family_configured_model(binary, current)
    if model:
        return {model.split("/", 1)[0]}
    # Native clients try recent models in order, skipping unavailable providers,
    # then use their configured provider inventory.
    providers = set(current.get("provider", {}))
    if recent is None:
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        recent = family_recent_models(binary, state)
    providers.update(name for name, _ in recent)
    return allowed_providers(providers, current)


def family_bedrock_providers(configured, candidates):
    result = set()
    for name, model_id in candidates:
        provider = configured.get(name, {})
        default = provider.get("npm") or ("@ai-sdk/amazon-bedrock" if name == "amazon-bedrock" else "")
        models = provider.get("models", {})
        for key in ([model_id] if model_id else ["", *models]):
            sdk = models.get(key, {}).get("provider", {}).get("npm") or default
            if sdk in ("@ai-sdk/amazon-bedrock", "@ai-sdk/amazon-bedrock/mantle"):
                result.add(name)
                break
    return result


def family_provider_auth(binary, name):
    """Read the API key or Kilo service account that the native provider will use."""
    native_auth = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / binary / "auth.json"
    try:
        try:
            records = json.loads(os.environ.get(binary.upper() + "_AUTH_CONTENT") or "")
        except ValueError:
            try:
                records = json.loads(native_auth.read_bytes())
            except (OSError, ValueError):
                records = {}
        auth = records.get(name, {}) if isinstance(records, dict) else {}
        key = auth.get("key") if isinstance(auth, dict) and auth.get("type") == "api" else None
        if not isinstance(key, str):
            return None, False
        if binary != "kilo" or name != "google-vertex" or not key:
            return key, False
        try:
            account = json.loads(key)
        except ValueError:
            account = None
        metadata = auth.get("metadata") or {}
        if (isinstance(account, dict) and account.get("type") == "service_account"
                and all(isinstance(account.get(k), str) and account[k].strip() for k in ("client_email", "private_key"))
                and (metadata.get("project") or account.get("project_id"))):
            return None, True
        return (None if metadata.get("authType") == "serviceAccount" else key), False
    except (OSError, ValueError, AttributeError, TypeError):
        raise ParticipantError(f"Cannot verify the selected provider credentials. Use --manual {binary}.") from None


def family_vertex_sdks(name, provider, selected_model):
    sdks = set()
    # Without an explicit selection the recent/default model can have its
    # own SDK. A native google-vertex catalog includes both Google and Claude.
    models = provider.get("models", {})
    for model_id in ([selected_model] if selected_model else [*models, ""]):
        entry = models.get(model_id, {})
        npm = entry.get("provider", {}).get("npm") or provider.get("npm")
        if not npm and name == "google-vertex":
            api_id = entry.get("id") or model_id
            if api_id.startswith("claude-"):
                npm = "@ai-sdk/google-vertex/anthropic"
            elif api_id.startswith(("codestral-", "mistral-")):
                npm = "@ai-sdk/mistral"
            elif "/" in api_id:
                npm = "@ai-sdk/openai-compatible"
            else:
                npm = "@ai-sdk/google-vertex"
                if not model_id and not selected_model:
                    sdks.update(("@ai-sdk/google-vertex/anthropic", "@ai-sdk/openai-compatible"))
        if not npm and name == "google-vertex-anthropic":
            npm = "@ai-sdk/google-vertex/anthropic"
        if npm:
            sdks.add(npm)
    applicable = {"@ai-sdk/google-vertex", "@ai-sdk/google-vertex/anthropic"}
    if name == "google-vertex":
        applicable.add("@ai-sdk/openai-compatible")
    return sdks.intersection(applicable)


def family_vertex_credentials(binary, current, candidates, adc):
    """Check the selected Vertex SDK's own credential options before falling back to ADC."""
    adc_options = []
    provider_sdks = {}
    for name, model_id in candidates:
        provider = current.get("provider", {}).get(name, {})
        sdks = family_vertex_sdks(name, provider, model_id)
        if sdks:
            provider_sdks.setdefault(name, set()).update(sdks)
    for name, sdks in provider_sdks.items():
        provider = current.get("provider", {}).get(name, {})
        wrapped_fetch = name == "google-vertex" and "@ai-sdk/openai-compatible" in sdks
        vertex_sdks = sdks.intersection(("@ai-sdk/google-vertex", "@ai-sdk/google-vertex/anthropic"))
        options = provider.get("options", {})
        native_key, service_account = family_provider_auth(binary, name)
        if service_account:
            continue
        if wrapped_fetch and (options.get("project") or any(os.environ.get(key) for key in
                              ("GOOGLE_VERTEX_PROJECT", "GOOGLE_CLOUD_PROJECT", "GCP_PROJECT", "GCLOUD_PROJECT"))):
            adc_options.append({})  # This fetch wrapper creates its own GoogleAuth.
        if not vertex_sdks:
            continue
        # OpenCode and Kilo pass a stored API key or a provider's sole env key
        # as apiKey. Only the Google SDK implements Vertex express mode.
        env_keys = provider.get("env", [])
        env_key = os.environ.get(env_keys[0]) if len(env_keys) == 1 else None
        key = options.get("apiKey", native_key or env_key)
        if vertex_sdks == {"@ai-sdk/google-vertex"} and (key if key is not None else os.environ.get("GOOGLE_VERTEX_API_KEY")):
            continue
        google = options.get("googleAuthOptions") or {}
        client_options = google.get("clientOptions") or {}
        if google.get("credentials") is not None:
            try:
                check_vertex_account(google["credentials"], binary, client_options=client_options)
            except (AttributeError, TypeError, KeyError):
                raise ParticipantError(f"Cannot verify the selected Vertex credentials. Use --manual {binary}.") from None
        elif filename := google.get("keyFilename") or google.get("keyFile"):
            if not isinstance(filename, str) or not os.path.isabs(filename):
                raise ParticipantError(f"Use an absolute Vertex credential path or use --manual {binary}.")
            check_vertex_adc(Path(filename), binary, client_options=client_options)
        elif not (google.get("apiKey") or client_options.get("apiKey")):
            adc_options.append(client_options)
    if adc is not None:
        for options in adc_options:
            check_vertex_adc(adc, binary, client_options=options)
    return bool(adc_options)


def stage_family_adc(env, adc):
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or os.environ.get("google_application_credentials"):
        env.update(google_credentials_env())
    elif adc is not None:
        # The SDK reads this file independently of XDG_CONFIG_HOME. Exporting
        # its name would also enable Vertex in native provider discovery.
        target = Path(env["HOME"]) / ".config/gcloud/application_default_credentials.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        source = adc.absolute()
        try:
            target.symlink_to(source)
        except FileExistsError:
            if not target.is_symlink() or target.readlink() != source:
                raise


def family_default_model(binary, current, env, work):
    # "models" sorts providers for display. Native debug agent resolves
    # Provider.defaultModel(), including recents, exactly as a fresh run does.
    # Its built-in invalid placeholder returns our error text locally. The
    # debug command records the selected model in the already verified private DB.
    name = "devbox-model-check-" + secrets.token_hex(8)
    key = binary.upper() + "_CONFIG_CONTENT"
    config = json.loads(env.get(key) or "{}")
    config.setdefault("agent", {})[name] = {"mode": "primary", "permission": {"*": "deny", "invalid": "allow"}}
    config["mcp"] = {server: {"enabled": False} for server in current.get("mcp", {})}
    config["share"] = "disabled"
    try:
        result = inspect_native(binary, ["agent", name, "--tool", "invalid", "--params",
                                json.dumps({"tool": name, "error": name})], work, env | {key: json.dumps(config)})
        if result.get("tool") != "invalid" or result.get("input", {}).get("error") != name:
            raise ValueError
        database = Path(env[binary.upper() + "_DB"])
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT data FROM message WHERE json_extract(data, '$.agent') = ? LIMIT 2", (name,))
            (data,), = rows.fetchall()
        record = json.loads(data)
        provider, model = record["providerID"], record["modelID"]
        if (record.get("mode") != "debug" or record.get("role") != "assistant" or record.get("cost") != 0
                or not all(isinstance(value, str) and value for value in (provider, model))):
            raise ValueError
        return provider, model
    except (ParticipantError, sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ParticipantError(f"Cannot verify the native default model. Select your provider/model in "
                               f"{binary}'s personal configuration or use --manual {binary}.") from None


def stage_family_aws(env):
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if not home and os.environ.get("HOMEPATH"):
        home = os.environ.get("HOMEDRIVE", "C:/") + os.environ["HOMEPATH"]
    home = Path(home or Path.home()).absolute()
    aws = home / ".aws"
    ini_paths = []
    for variable, filename in (("AWS_CONFIG_FILE", "config"), ("AWS_SHARED_CREDENTIALS_FILE", "credentials")):
        value = os.environ.get(variable)
        if value and value.startswith("~/"):
            # The SDK applies path.join to ~/ only. Bare ~ and ~username
            # name literal entries under the caller's working directory.
            source = Path(os.path.normpath(home / value[2:].lstrip("/")))
        else:
            source = Path(value).absolute() if value else aws / filename
        ini_paths.append(source)
        if value or source.is_file():
            env[variable] = str(source)
    if token := os.environ.get("AWS_WEB_IDENTITY_TOKEN_FILE"):
        env["AWS_WEB_IDENTITY_TOKEN_FILE"] = str(Path(token).absolute())

    # Identity Center and login providers look in HOME independently of
    # shared INI paths. Their original token caches receive normal refreshes.
    for suffix in ("sso/cache", "login/cache"):
        source = aws / suffix
        if source.is_dir():
            target = Path(env["HOME"]) / ".aws" / suffix
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source, target_is_directory=True)
    return ini_paths


def family_aws_chain_active(profile):
    # The built-in loader only injects its Node credential provider when
    # one of these signals is present. A default INI file alone is insufficient.
    return bool(profile or any(os.environ.get(key) for key in (
        "AWS_ACCESS_KEY_ID", "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI")))


def check_family_aws(binary, current, names, ini_paths):
    profiles = set()
    missing_signer = False
    for name in names:
        provider = current.get("provider", {}).get(name, {})
        options = provider.get("options", {})
        native_key, _ = family_provider_auth(binary, name)
        env_keys = provider.get("env", [])
        env_key = os.environ.get(env_keys[0]) if len(env_keys) == 1 else None
        key = options.get("apiKey", native_key or env_key)
        if key is None:
            key = os.environ.get("AWS_BEARER_TOKEN_BEDROCK")
            if not key and name != "amazon-bedrock" and "amazon-bedrock" not in current.get("disabled_providers", []):
                # The built-in loader exports its stored API key for the Bedrock SDK.
                key, _ = family_provider_auth(binary, "amazon-bedrock")
        if isinstance(key, str) and key.strip():
            continue
        profile = options.get("profile") or os.environ.get("AWS_PROFILE")
        # The built-in provider injects the Node credential chain with its
        # selected profile. A standalone SDK uses explicit or exported keys.
        if (name != "amazon-bedrock" or not family_aws_chain_active(profile)
                or options.get("apiKey") or native_key or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")):
            if ((options.get("accessKeyId") or os.environ.get("AWS_ACCESS_KEY_ID"))
                    and (options.get("secretAccessKey") or os.environ.get("AWS_SECRET_ACCESS_KEY"))):
                continue
            missing_signer = True
        elif not profile and os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
            continue
        profiles.add(profile or "default")
    if profiles:
        dependent = cwd_dependent_aws_profiles(ini_paths)
        if dependent is None or profiles.intersection(dependent):
            raise ParticipantError(f"{binary} cannot verify its selected AWS credential source. Use --manual {binary}.")
    if missing_signer:
        raise ParticipantError(f"The Bedrock SDK has no active credential chain, access key pair or bearer token. "
                               f"Use --manual {binary}.")


def prepare_provider_profiles(binary, current, env, work=None, *, resolve_default=False):
    model = family_configured_model(binary, current)
    state = Path(env.get("XDG_STATE_HOME") or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    recent = [] if model else family_recent_models(binary, state)
    possible = provider_ids(binary, current, recent)
    configured = current.get("provider", {})
    if not model and not configured:
        # A stale recent entry can fall through to a built-in provider.
        builtins = {"google-vertex", "google-vertex-anthropic"}
        if family_aws_chain_active(os.environ.get("AWS_PROFILE")):
            builtins.add("amazon-bedrock")
        possible |= allowed_providers(builtins, current)
    candidates = [(name, model.partition("/")[2]) for name in possible]
    bedrock = family_bedrock_providers(configured, candidates)
    ini_paths = stage_family_aws(env) if bedrock else ()
    vertex = [(name, model_id) for name, model_id in candidates
              if family_vertex_sdks(name, configured.get(name, {}), model_id)]
    adc = selected_vertex_adc(os.environ) if vertex else None
    try:
        check_family_aws(binary, current, bedrock, ini_paths)
        uses_adc = family_vertex_credentials(binary, current, vertex, adc)
    except ParticipantError:
        if model or work is None:
            raise
        # One of the possible routes needs manual credentials; it may be inactive.
    else:
        if model or not resolve_default:
            if uses_adc:
                stage_family_adc(env, adc)
            return
    if vertex:
        stage_family_adc(env, adc)
    selection = family_default_model(binary, current, env, work)
    selected_bedrock = family_bedrock_providers(configured, [selection])
    if selected_bedrock and not ini_paths:
        ini_paths = stage_family_aws(env)
    check_family_aws(binary, current, selected_bedrock, ini_paths)
    selected_adc = selected_vertex_adc(os.environ)
    if family_vertex_credentials(binary, current, [selection], selected_adc):
        stage_family_adc(env, selected_adc)
    return "/".join(selection)


def native_family_pure(binary):
    return os.environ.get(binary.upper() + "_PURE") in ("true", "1")


def family_plugin_error(binary):
    return ParticipantError(f"{binary} plugins can select its provider or account. Use --manual {binary}.")


def verified_family_config(binary, work, env):
    config = inspect_native(binary, ["config"], work, env)
    if config.get("instructions", []) != []:
        raise ParticipantError(f"{binary} could not isolate configured instruction files. Use packet exchange.")
    if not native_family_pure(binary):
        # Kilo 7.8 injects these unconfigured indexing/chat plugins into
        # debug config. Versioned specs, options and other packages are opaque.
        bundled = ("@kilocode/kilo-indexing", "@kilocode/plugin-atomic-chat") if binary == "kilo" else ()
        plugins = config.get("plugin", [])
        if (config.get("plugin_origins") or not isinstance(plugins, list)
                or any(spec not in bundled for spec in plugins)):
            raise family_plugin_error(binary)
    return config


def family_external_accounts():
    # Azure CLI and gh logins may depend on a keychain outside the private home.
    home = Path.home()
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    azure = sdk_file("AZURE_CONFIG_DIR", home / ".azure")
    gh = sdk_file("GH_CONFIG_DIR", xdg_config / "gh")
    external = {}
    if (azure / "azureProfile.json").is_file():
        external["azure"] = "Azure CLI"
    if (gh / "hosts.yml").is_file():
        external["github-copilot"] = "GitHub CLI"
    return external


def check_family_credentials(binary, current, model, external):
    provider = model.partition("/")[0]
    if provider not in external:
        return
    native_auth = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / binary / "auth.json"
    supplied = os.environ.get(binary.upper() + "_AUTH_CONTENT")
    try:
        records = json.loads(supplied or (native_auth.read_text() if native_auth.is_file() else "{}"))
    except (ValueError, OSError):
        records = {}
    if (isinstance(records, dict) and records.get(provider) or
            current.get("provider", {}).get(provider, {}).get("options", {}).get("apiKey") or
            provider == "azure" and os.environ.get("AZURE_OPENAI_API_KEY")):
        return
    raise ParticipantError(f"{binary} uses a {external[provider]} account outside its private home. "
                           f"Use --manual {binary} for this account.")


def copy_family_catalog(binary, env, work):
    # Both native resolvers try their selected models.dev catalog before
    # using a bundled inventory. A different inventory can change the default.
    key = binary.upper() + "_MODELS_PATH"
    if key in os.environ:
        source = Path(os.environ[key]).absolute()
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        if not cache.is_absolute():
            raise ParticipantError(f"{binary} needs an absolute XDG_CACHE_HOME. Use --manual {binary}.")
        url = os.environ.get(binary.upper() + "_MODELS_URL") or "https://models.dev"
        filename = "models.json"
        if url != "https://models.dev":
            filename = "models-" + hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest() + ".json"
        source = cache / binary / filename
    if source.is_file():
        target = work / "model-catalog.json"
        shutil.copyfile(source, target)
        env[key] = str(target)
    elif key in os.environ:
        # Retain an explicitly missing override's native fallback.
        env[key] = str(source)


def private_storage(binary, work):
    env = family_probe_env(binary, work)
    copy_family_config(binary, work, env)
    data = Path(env["XDG_DATA_HOME"]) / binary
    state = Path(env["XDG_STATE_HOME"]) / binary
    data.mkdir(parents=True, mode=0o700)
    state.mkdir(parents=True, mode=0o700)
    database = data / "council.db"
    # Prove both native backends honor the selected locations before loading
    # any provider credentials. A newer CLI may use a different auth store.
    if native_output(binary, ["db", "path"], work, env).strip() != str(database):
        raise ParticipantError(f"{binary} did not select its private session database. Use packet exchange.")
    auth = data / "auth.json"
    listing = native_output(binary, ["auth", "list"], work, env)
    if not any("Credentials" in line and line.endswith(str(auth)) for line in listing.splitlines()):
        raise ParticipantError(f"{binary} has an unverified provider credential store. Use packet exchange.")

    # Share only the native credential file (including OAuth refreshes).
    # The recent model selection is a private copy and may change during a turn.
    shared_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    shared_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not shared_data.is_absolute() or not shared_state.is_absolute():
        raise ParticipantError(f"{binary} needs absolute XDG home directories. Use packet exchange.")
    original_auth = shared_data / binary / auth.name
    if original_auth.is_file():
        auth.symlink_to(original_auth)
    models = shared_state / binary / "model.json"
    if models.is_file():
        shutil.copyfile(models, state / models.name)
    copy_family_catalog(binary, env, work)
    return env


def opencode_family(binary, prompt, work):
    env = private_storage(binary, work)
    current = verified_family_config(binary, work, env)
    external = family_external_accounts()
    # A gh or az login alone does not select a provider. Let the native CLI
    # choose from its inventory and recents, then pin precisely the route we checked.
    resolve_default = bool(allowed_providers(external, current))
    resolved_model = prepare_provider_profiles(binary, current, env, work, resolve_default=resolve_default)
    check_family_credentials(binary, current, resolved_model or family_configured_model(binary, current), external)
    default = current.get("default_agent") or ("code" if binary == "kilo" else "build")
    previous = current.get("agent", {}).get(default, {})
    profile = {k: previous[k] for k in ("model", "variant") if k in previous}
    if resolved_model:
        profile["model"] = resolved_model
    profile.update(mode="primary", permission="deny", description="Council participant")
    name = "devbox-council-" + secrets.token_hex(8)
    disabled_mcp = {key: {"enabled": False} for key in current.get("mcp", {})}
    key = binary.upper() + "_CONFIG_CONTENT"
    overlay = json.loads(env.get(key) or "{}")
    agents = overlay.setdefault("agent", {})
    agents[name] = profile
    for helper in ("title", "summary"):
        agents[helper] = {"disable": True}
    overlay["mcp"] = disabled_mcp
    overlay["share"] = "disabled"
    env[key] = json.dumps(overlay)
    # These CLIs fall back to their default agent if a requested agent is
    # missing. Prove that the actual primary agent loaded and every tool is off.
    effective = inspect_native(binary, ["agent", name], work, env)
    if resolved_model:
        provider, _, model = resolved_model.partition("/")
        if effective.get("model") != {"providerID": provider, "modelID": model}:
            raise ParticipantError(f"{binary} did not retain its selected model. Use --manual {binary}.")
    tools = effective.get("tools", {})
    rules = [rule for rule in effective.get("permission", []) if rule.get("permission") != "external_directory"]
    if (effective.get("name") != name or effective.get("mode") != "primary"
            or not rules or rules[-1] != {"permission": "*", "action": "deny", "pattern": "*"}
            or not isinstance(tools, dict) or not {"bash", "edit", "task"} <= tools.keys()
            or any(enabled is not False for enabled in tools.values())):
        raise ParticipantError(f"{binary} failed to load a tool-free council agent. Use packet exchange.")
    resolved = verified_family_config(binary, work, env)
    if any(server.get("enabled") is not False for server in resolved.get("mcp", {}).values()):
        raise ParticipantError(f"{binary} could not disable configured MCP servers. Use packet exchange.")
    return Invocation([binary, "--pure", "run", "--agent", name, "--format", "json"], prompt, env)


def opencode_text(stdout, work):
    replies = []
    complete = False
    for event in jsonl_events(stdout):
        kind = event.get("type")
        part = event.get("part") or {}
        if kind == "text":
            complete = False
            replies.append(response_text(part.get("text")))
        elif kind == "step_finish":
            complete = part.get("reason") == "stop"
        elif kind == "step_start":
            complete = False
        else:
            raise ParticipantError("Unexpected event in tool-free run")
    if not complete:
        raise ParticipantError("No successful final step")
    return response_text("\n".join(replies))


KIMI_DRIVER = (sys.executable, "-I", str(Path(__file__).resolve().with_name("council_kimi_acp.py")))
KIMI_RUNTIME_OVERRIDES = ("NODE_OPTIONS", "LD_PRELOAD", "LD_AUDIT", "KIMI_CODE_FLOW_CONFIG",
                          "KIMI_PLUGIN_DIR_PATH", "KIMI_SKILL_DIR")


def kimi_env(work):
    return {**dict.fromkeys(KIMI_RUNTIME_OVERRIDES, ""),
            "HOME": str(work), "KIMI_CODE_HOME": str(work / ".kimi-code"), "KIMI_DISABLE_TELEMETRY": "1",
            "KIMI_CODE_NO_AUTO_UPDATE": "1", "KIMI_DISABLE_CRON": "1", "KIMI_CODE_BUILTIN_PRODUCT_SKILLS": "0",
            "KIMI_LOG_LEVEL": "off", "KIMI_CODE_TRUST_WORKSPACE": "0", "KIMI_CODE_INFINITE_RETRY": "0",
            "KIMI_STARTUP_TRACE": "", "KIMI_STARTUP_TRACE_LOG": str(work / "startup.log"),
            "KIMI_CODE_CACHE_DIR": str(work / ".cache/kimi"), "KIMI_SHARE_DIR": str(work / ".kimi"),
            "KIMI_LOOP_MAX_ATTEMPTS_PER_STEP": "1", "KIMI_LOOP_MAX_STEPS_PER_TURN": "1",
            "XDG_CONFIG_HOME": str(work / ".config"), "XDG_DATA_HOME": str(work / ".local/share"),
            "XDG_STATE_HOME": str(work / ".local/state"), "XDG_CACHE_HOME": str(work / ".cache"),
            "NODE_DEBUG": "", "NODE_DEBUG_NATIVE": "", "NODE_V8_COVERAGE": "",
            "SSLKEYLOGFILE": "", "OTEL_SDK_DISABLED": "true"}


def kimi(packet, work):
    if any(os.environ.get(key) for key in KIMI_RUNTIME_OVERRIDES):
        raise ParticipantError("Kimi's runtime startup overrides cannot be isolated. Use --manual kimi.")
    source = Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code") / "config.toml"
    try:
        with source.open("rb") as settings:
            profile = tomllib.load(settings)
    except FileNotFoundError:
        profile = {}
    env = kimi_env(work)
    selected = {k: profile[k] for k in ("thinking", "identity") if k in profile}
    if os.environ.get("KIMI_MODEL_NAME", "").strip():
        if not os.environ.get("KIMI_MODEL_API_KEY", "").strip():
            raise ParticipantError("Kimi's environment-selected model needs KIMI_MODEL_API_KEY. Use --manual kimi.")
        if "__kimi_env__" in profile.get("providers", {}) or "__kimi_env_model__" in profile.get("models", {}):
            raise ParticipantError("Kimi combines a configured provider with its environment model. Use --manual kimi.")
        alias = "__kimi_env_model__"
    else:
        alias = profile.get("default_model")
        if not isinstance(alias, str) or not alias or alias not in profile.get("models", {}):
            raise ParticipantError("Select a Kimi default model with a configured API-key provider, or set "
                                   "KIMI_MODEL_NAME and KIMI_MODEL_API_KEY for the desired provider. Use --manual kimi otherwise.")
        model = profile["models"][alias]
        if not isinstance(model, dict):
            raise ParticipantError("Kimi's selected model is not a table. Use --manual kimi.")
        # Match the native resolver's precedence for the canonical and older
        # model fields. Never fall through to a different provider when the
        # explicit ID is empty, invalid or missing from the provider table.
        provider_id = model.get("provider_id", model.get("provider"))
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ParticipantError("Kimi's selected model needs an explicit provider ID. Use --manual kimi.")
        provider = profile.get("providers", {}).get(provider_id, {})
        key_names = {"kimi": "KIMI_API_KEY", "openai": "OPENAI_API_KEY", "openai_responses": "OPENAI_API_KEY",
                     "anthropic": "ANTHROPIC_API_KEY"}
        if (not isinstance(provider, dict) or provider.get("type") not in key_names
                or provider.get("oauth") or model.get("oauth") or model.get("aws")
                or model.get("protocol") in {"vertexai", "bedrock"}):
            raise ParticipantError("This Kimi login needs a provider store outside the isolated session. "
                                   "Use --manual kimi or a native API-key model profile.")
        declared = provider.get("api_key_env")
        if model.get("api_key"):
            key = model["api_key"]
        elif declared:
            key = os.environ.get(declared) if declared not in env else None
        else:
            key = provider.get("api_key") or provider.get("env", {}).get(key_names[provider["type"]])
        if not isinstance(key, str) or not key.strip():
            raise ParticipantError("Kimi's selected provider needs a configured, nonempty API key. Use --manual kimi.")
        selected.update(default_model=alias, models={alias: model}, providers={provider_id: provider})
    env["DEVBOX_KIMI_ACP_MODEL"] = alias
    private = Path(env["KIMI_CODE_HOME"])
    agents = private / "agents"
    agents.mkdir(parents=True, mode=0o700)
    (work / "workspace").mkdir(mode=0o700)
    selected.update(telemetry=False, builtin_product_skills=False, tools={"enabled": ["*"]},
                    loop_control={"reserved_context_size": 0, "compaction_max_attempts": 1})
    # Kimi documents that the global non-MCP wildcard matches no tool. The
    # default profile also independently excludes tools, subagents and injections.
    (private / "config.toml").write_text(tomlkit.dumps(selected), encoding="utf-8")
    (agents / "agent.md").write_text("---\nname: agent\ndescription: Council discussion\noverride: true\n"
                                     "tools: []\nsubagents: []\n---\nDiscuss only the supplied council packet.\n",
                                     encoding="utf-8")
    binary = shutil.which("kimi", path=coordinator_search_path(os.environ))
    if not binary:
        raise ParticipantError("kimi is missing from PATH")
    rc = execute([*KIMI_DRIVER, binary, "acp", "--probe"], work, os.environ | env, b"",
                 subprocess.DEVNULL, subprocess.DEVNULL, 12)
    if rc:
        raise ParticipantError("Could not confirm Kimi Code 2.8.1 ACP and the selected authenticated model. Use --manual kimi.")
    return Invocation(["kimi", "acp"], packet, env)


ADAPTERS = {
    "gemini": Adapter("gemini", ("--version",), ("--help",),
                      ("--skip-trust", "--admin-policy", "--approval-mode", "--output-format", "--prompt"),
                      gemini, gemini_text, probe_env=gemini_probe_env),
    "qwen": Adapter("qwen", ("--version",), ("--help",),
                    ("--safe-mode", "--max-tool-calls", "--advisor", "--chat-recording", "--telemetry",
                     "--telemetry-log-prompts", "--openai-logging", "--openai-logging-dir", "--output-format", "--prompt"),
                    qwen, qwen_text, probe_env=qwen_env),
    "kimi": Adapter("kimi", ("--version",), ("acp", "--help"), ("acp",), kimi,
                    probe_env=kimi_env, driver=KIMI_DRIVER),
    **{name: Adapter(name, ("--version",), ("run", "--help"), ("--pure", "--agent", "--format"),
                     lambda prompt, work, binary=name: opencode_family(binary, prompt, work), opencode_text,
                     probe_env=lambda work, binary=name: family_probe_env(binary, work))
       for name in ("opencode", "kilo")},
}
