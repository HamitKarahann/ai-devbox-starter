"""Headless council transports for Codex, Claude Code and GitHub Copilot CLI."""
import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import tomllib

import tomlkit

from council_transport import (
    Adapter, Invocation, ParticipantError, check_vertex_adc, cwd_dependent_aws_profiles, execute, git_worktree_roots,
    google_credentials_env, jsonl_events, native_settings, selected_vertex_adc,
)


def _inspect(argv, work, env, label):
    # Configuration diagnostics can include credentials. Never print them or persist them in the journal.
    with tempfile.TemporaryFile(dir=work) as output:
        status = execute(argv, work, {**os.environ, **(env or {})}, b"", output, subprocess.DEVNULL, 8)
        if status or output.tell() > 2 * 1024 * 1024:
            raise ParticipantError(f"{argv[0]} could not verify {label}")
        output.seek(0)
        return output.read()


def _inventory(argv, work, env=None, label="MCP inventory"):
    raw = _inspect(argv, work, env, label)
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise ParticipantError(f"{argv[0]} returned an invalid {label}") from None


_CODEX_FEATURES = (
    "shell_tool", "unified_exec", "shell_snapshot", "multi_agent", "multi_agent_v2",
    "multi_agent_v2_dynamic_tools", "agent_message_board", "agent_message_board_mcp",
    "apps", "plugins", "hooks", "memories", "browser_use", "computer_use", "code_mode",
    "code_mode_only", "code_mode_host", "artifact", "request_permissions_tool",
    "image_generation", "view_image", "goals", "skill_search", "skill_mcp_dependency_install",
    "step_model_switching",
)


_CODEX_MANUAL = "Codex cannot isolate this configuration and retain its provider and account. Use --manual codex."
# Personal variants of KnownPlan in Codex 0.172's protocol/src/auth.rs.
# An unrecognized plan may be managed, so only known personal tiers qualify.
_CODEX_PERSONAL_PLANS = ("free", "go", "plus", "pro", "prolite", "promax")
_CODEX_SYSTEM = Path("/etc/codex")
_CODEX_SETTINGS = (
    "model", "model_provider", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
    "service_tier", "forced_login_method", "forced_chatgpt_workspace_id", "chatgpt_base_url",
    "openai_base_url", "mcp_servers",
)
# These project-level scalar settings have the same meaning at every config path.
# Relative provider definitions, credential helpers and unknown keys are not portable.
_CODEX_PROJECT_SELECTION = {
    "model", "model_provider", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity", "service_tier",
}
_CODEX_PROJECT_AGENT_SETTINGS = {"enabled", "max_threads", "max_concurrent_threads_per_session"}
_CODEX_PROVIDER_FIELDS = {
    "name", "base_url", "wire_api", "env_key", "env_key_instructions", "experimental_bearer_token",
    "query_params", "http_headers", "env_http_headers", "requires_openai_auth", "supports_websockets",
    "request_max_retries", "stream_max_retries", "stream_idle_timeout_ms", "websocket_connect_timeout_ms",
}


def _codex_account(source, private):
    auth = source / "auth.json"
    credential = json.loads(auth.read_bytes())
    if not isinstance(credential, dict):
        raise ParticipantError(_CODEX_MANUAL)
    if credential.get("auth_mode", "apikey") == "apikey" and isinstance(credential.get("OPENAI_API_KEY"), str):
        if not credential["OPENAI_API_KEY"] or credential.keys() - {"auth_mode", "OPENAI_API_KEY"}:
            raise ParticipantError(_CODEX_MANUAL)
    else:
        # The native CLI uses this ID token to select workspace-managed
        # configuration for organization accounts. Only personal plans are
        # eligible; unknown claims and other authentication modes stay manual.
        if credential.get("auth_mode", "chatgpt") != "chatgpt":
            raise ParticipantError(_CODEX_MANUAL)
        token = credential["tokens"]["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        plan = claims["https://api.openai.com/auth"]["chatgpt_plan_type"]
        if plan not in _CODEX_PERSONAL_PLANS:
            raise ParticipantError("Codex could not verify a personal ChatGPT plan for this login. Use --manual codex.")
    # 0.172 resolves auth.json to its canonical target for atomic refreshes.
    # Share the same native lock paths with ordinary CLI sessions.
    for name in ("auth.json", "auth.json.lock", "auth.lock"):
        (private / name).symlink_to(source / name)


def _check_codex_layer(layer, personal):
    # Trust may enable or suppress this layer. Identical, location-independent
    # scalar settings preserve routing in both cases. Never import project files.
    try:
        with os.fdopen(os.open(layer, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Expected a regular file")
            data = stream.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError("Configuration exceeds the inspection limit")
            project = tomllib.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        raise ParticipantError(f"Codex project configuration at {layer} could not be read and checked. "
                               "Use --manual codex.") from None
    for key, value in project.items():
        if key in _CODEX_PROJECT_SELECTION:
            if isinstance(value, str) and value == personal.get(key):
                continue
            reason = f"{key} differs from the explicit personal selection"
        elif key == "agents":
            baseline = personal.get(key, {})
            if (isinstance(value, dict) and isinstance(baseline, dict)
                    and value.keys() <= _CODEX_PROJECT_AGENT_SETTINGS
                    and all(type(v) in (bool, int) and type(v) is type(baseline.get(k)) and v == baseline[k]
                            for k, v in value.items())):
                continue
            reason = "the subagent configuration differs or cannot be verified"
        else:
            reason = "the project supplies settings outside the supported model and subagent fields"
        raise ParticipantError(f"Codex project configuration at {layer}: {reason}. Use --manual codex.")


def _codex_project_layers(config, user_config):
    # 0.172 walks from cwd to the nearest configured root marker. Without
    # a marker only cwd is a project layer. Trust (including linked worktree
    # trust) decides which layers are active in the ordinary CLI.
    markers = config.get("project_root_markers", [".git"])
    if not isinstance(markers, list) or not all(isinstance(marker, str) for marker in markers):
        raise ParticipantError(_CODEX_MANUAL)
    cwd = Path.cwd()
    directories = (cwd, *cwd.parents)
    root = next((p for p in directories if any((p / marker).exists() for marker in markers)), cwd)
    for directory in directories:
        layer = directory / ".codex/config.toml"
        if layer != user_config and layer.exists():
            _check_codex_layer(layer, config)
        if directory == root:
            break


def _codex_profile(work):
    # The native global AGENTS[.override].md ignores project_doc_max_bytes.
    # Keep only the selected provider configuration in a fresh home. The native
    # CLI still resolves environment credentials and the default model itself.
    source = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    private = work / "codex-home"
    try:
        if not source.is_absolute() or not sys.platform.startswith("linux"):
            raise ParticipantError(_CODEX_MANUAL)
        try:
            if any(_CODEX_SYSTEM.iterdir()):
                raise ParticipantError(_CODEX_MANUAL)
        except FileNotFoundError:
            pass
        try:
            files = {path.name for path in source.iterdir()}
        except FileNotFoundError:
            if os.environ.get("CODEX_HOME"):
                raise ParticipantError(_CODEX_MANUAL) from None
            files = set()
        if (files & {".env", "cloud-config-bundle-cache.json"}
                or any(os.environ.get(name) for name in ("CODEX_ACCESS_TOKEN", "OPENAI_FEDERATION_RULE_ID",
                                                         "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_IDENTITY_TOKEN_SOURCE"))):
            raise ParticipantError(_CODEX_MANUAL)
        original = source / "config.toml"
        config = tomllib.loads(original.read_text(encoding="utf-8")) if "config.toml" in files else {}
        _codex_project_layers(config, original)
        features = config.get("features", {})
        if (config.get("cli_auth_credentials_store", "file") != "file" or not isinstance(features, dict)
                or any(features.get(name) for name in ("secret_auth_storage", "use_agent_identity", "use_xaa"))
                or any(key in config for key in ("profile", "model_catalog_json"))):
            raise ParticipantError(_CODEX_MANUAL)
        selected = {key: config[key] for key in _CODEX_SETTINGS if key in config}
        provider = config.get("model_provider", "openai")
        providers = config.get("model_providers", {})
        if not isinstance(providers, dict) or not isinstance(provider, str):
            raise ParticipantError(_CODEX_MANUAL)
        if provider in providers:
            definition = providers[provider]
            if not isinstance(definition, dict) or definition.keys() - _CODEX_PROVIDER_FIELDS:
                raise ParticipantError(_CODEX_MANUAL)
            selected["model_providers"] = {provider: definition}
        elif provider != "openai":
            # Other built-in providers may use their own home-relative credential stores.
            raise ParticipantError(_CODEX_MANUAL)
        private.mkdir(mode=0o700)
        (private / "config.toml").write_text(tomlkit.dumps(selected), encoding="utf-8")
        if "auth.json" in files:
            _codex_account(source, private)
    except ParticipantError:
        raise
    except (OSError, IndexError, KeyError, AttributeError, TypeError, ValueError):
        raise ParticipantError(_CODEX_MANUAL) from None
    return {"CODEX_HOME": str(private)}


def _codex_isolation(work):
    env = _codex_profile(work)
    guards = [arg for feature in _CODEX_FEATURES for arg in ("--disable", feature)]
    for setting in ('approval_policy="never"', "agents.enabled=false", "analytics.enabled=false", 'web_search="disabled"',
                    "project_doc_max_bytes=0", "skills.include_instructions=false", "skills.bundled.enabled=false"):
        guards.extend(("-c", setting))
    try:
        policy = _inventory(["codex", *guards, "app-server", "--strict-config", "--print-startup-config"],
                            work, env, "managed policy")
        if (not isinstance(policy, dict) or not isinstance(policy.get("configRequirements"), dict)
                or policy["configRequirements"].get("requirements", True) is not None):
            raise ParticipantError(_CODEX_MANUAL)
        _codex_mcp(work, env, guards)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ParticipantError(_CODEX_MANUAL) from None
    return guards, env


def _codex_mcp(work, env, guards):
    servers = _inventory(["codex", *guards, "mcp", "list", "--json"], work, env)
    if not isinstance(servers, list):
        raise ParticipantError("Codex returned an invalid MCP inventory")
    for server in servers:
        if not isinstance(server, dict) or not isinstance(server.get("enabled"), bool):
            raise ParticipantError("Codex returned an invalid MCP server entry")
        if server["enabled"]:
            name = server.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ParticipantError("Codex has an MCP server that cannot be disabled by a config override")
            guards.extend(("-c", f"mcp_servers.{name}.enabled=false"))
    if any(s["enabled"] for s in servers):
        # Managed settings can override CLI configuration. Verify effective values.
        checked = _inventory(["codex", *guards, "mcp", "list", "--json"], work, env)
        if not isinstance(checked, list) or any(
            not isinstance(s, dict) or s.get("enabled") is not False for s in checked
        ):
            raise ParticipantError("Codex could not disable every configured MCP server")


def _codex(prompt, work):
    guards, env = _codex_isolation(work)
    return Invocation(["codex", "exec", *guards, "--sandbox", "read-only", "--strict-config", "--ignore-rules",
                       "--ephemeral", "--skip-git-repo-check", "--json", "-"], prompt, env)


def _codex_text(raw, work):
    answer = None
    complete = False
    for event in jsonl_events(raw):
        kind = event.get("type")
        if kind in ("error", "turn.failed"):
            raise ParticipantError("Codex reported an unsuccessful turn")
        if kind == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                raise ParticipantError("Codex returned an invalid item")
            if item.get("type") == "agent_message":
                answer = item.get("text")
        if kind == "turn.completed":
            complete = True
    if not complete or not isinstance(answer, str) or not answer.strip():
        raise ParticipantError("Codex returned no completed answer")
    return answer


_CLAUDE_POLICY_DIR = Path("/etc/claude-code")
_CLAUDE_MANUAL = "Claude cannot verify a hook-free managed policy. Use --manual claude for packet exchange."
_NO_REMOTE_POLICY = {
    "none configured for this organization",
    "none of your organization's settings apply to Claude Code in a terminal",
    "not fetched — requires an Enterprise or Team subscription",
    "not fetched — no usable credentials for the settings fetch",
    "not fetched — not available with a custom ANTHROPIC_BASE_URL",
    "not fetched — not available on Bedrock/Vertex/third-party providers",
    "not fetched — not available: the active profile's base_url is not the Anthropic API host",
}


_AWS_INI_PATHS = ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE")
_AWS_CREDENTIAL_PATHS = (*_AWS_INI_PATHS, "AWS_WEB_IDENTITY_TOKEN_FILE")
_CLAUDE_MTLS_PATHS = ("CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY")


def _cwd_relative(key, path):
    # The AWS INI loader expands ~/ against the unchanged home. The web
    # identity loader reads its path literally, including a leading tilde.
    return bool(path) and not os.path.isabs(path) and not (key in _AWS_INI_PATHS and path.startswith("~/"))


def _claude_env():
    env = google_credentials_env()
    for key in ("CLAUDE_CONFIG_DIR", *_AWS_CREDENTIAL_PATHS, *_CLAUDE_MTLS_PATHS):
        value = os.environ.get(key)
        if _cwd_relative(key, value):
            env[key] = os.path.join(os.getcwd(), value)
    return env


def _claude_flag_enabled(value):
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _claude_backend(effective):
    # The native provider selector takes the first enabled flag in this order.
    providers = ("BEDROCK", "FOUNDRY", "ANTHROPIC_AWS", "ANTHROPIC_GOOGLE_CLOUD", "MANTLE", "VERTEX")
    return next((p for p in providers if _claude_flag_enabled(effective.get("CLAUDE_CODE_USE_" + p, ""))), None)


def _claude_vertex_credentials(personal, effective, provider):
    if (provider not in ("VERTEX", "ANTHROPIC_GOOGLE_CLOUD")
            or _claude_flag_enabled(effective.get("CLAUDE_CODE_SKIP_" + provider + "_AUTH", ""))):
        return
    selected = selected_vertex_adc(effective, home=Path.home())
    if selected is None:
        return
    for key in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
        if effective.get(key):
            if _cwd_relative(key, personal.get(key)):
                raise ParticipantError("Use an absolute Vertex credential path in Claude settings or use --manual claude.")
            break
    else:
        if not selected.is_absolute():
            raise ParticipantError("Use an absolute Vertex credential home or use --manual claude.")
    # _claude_env anchors exported paths before dispatch. The SDK resolves
    # a relative subject token path against cwd even when the ADC path is absolute.
    check_vertex_adc(selected, "claude")


def _claude_credential_settings(config):
    # Claude applies its own user settings after exec. A relative path there
    # can replace an already anchored process variable after the cwd changes.
    try:
        try:
            settings = native_settings(config / "settings.json", encoding="utf-8-sig")
        except FileNotFoundError:
            settings = {}
        if settings.get("apiKeyHelper"):
            # Even an absolute helper can select an account from its working directory.
            raise ParticipantError("Claude's apiKeyHelper can depend on the working directory. Use --manual claude.")
        env = settings.get("env", {})
        effective = os.environ | env
        # Claude can warm AWS credentials at startup for any enabled AWS
        # backend. Even an absolute helper command can read files from cwd.
        aws_auth = any(
            _claude_flag_enabled(effective.get("CLAUDE_CODE_USE_" + backend, ""))
            and not _claude_flag_enabled(effective.get("CLAUDE_CODE_SKIP_" + backend + "_AUTH", ""))
            for backend in ("BEDROCK", "ANTHROPIC_AWS", "MANTLE")
        )
        for helper in ("awsCredentialExport", "awsAuthRefresh"):
            if aws_auth and settings.get(helper):
                raise ParticipantError(f"Claude's {helper} can depend on the working directory. Use --manual claude.")
        if any(_cwd_relative(key, env.get(key)) for key in _CLAUDE_MTLS_PATHS):
            raise ParticipantError("Use absolute mTLS certificate and key paths in Claude settings or use --manual claude.")
        provider = _claude_backend(effective)
        _claude_vertex_credentials(env, effective, provider)
        if any(_cwd_relative(key, env.get(key)) for key in _AWS_CREDENTIAL_PATHS):
            raise ParticipantError("Use absolute AWS credential paths in Claude settings or use --manual claude.")
        if provider not in ("BEDROCK", "ANTHROPIC_AWS", "MANTLE"):
            return
        bearer = "ANTHROPIC_AWS_API_KEY" if provider == "ANTHROPIC_AWS" else "AWS_BEARER_TOKEN_BEDROCK"
        if _claude_flag_enabled(effective.get("CLAUDE_CODE_SKIP_" + provider + "_AUTH", "")) or effective.get(bearer):
            return
        profile = effective.get("AWS_PROFILE")
        if not profile and effective.get("AWS_ACCESS_KEY_ID") and effective.get("AWS_SECRET_ACCESS_KEY"):
            return  # The SDK uses exported static credentials ahead of its default INI profile.
        # Claude applies its personal settings to the shell before constructing
        # the selected backend's AWS SDK client.
        paths = []
        home = Path(effective.get("HOME") or Path.home())
        for key, name in (("AWS_CONFIG_FILE", "config"), ("AWS_SHARED_CREDENTIALS_FILE", "credentials")):
            value = effective.get(key)
            path = home / ".aws" / name if not value else Path(value)
            paths.append(home / value[2:] if value and value.startswith("~/") else path)
        dependent = cwd_dependent_aws_profiles(paths)
        if dependent is None or (profile or "default") in dependent:
            raise ParticipantError("Cannot preserve the AWS profile's credential source in scratch. Use --manual claude.")
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, TypeError, KeyError):
        raise ParticipantError("Cannot verify credential paths in Claude settings. Use --manual claude.") from None


def _claude_project_settings(personal):
    # Shared settings are cwd-relative. Local overrides can also live at
    # the worktree root or the primary checkout when launched in a subdirectory.
    message = "Claude project settings may select a different provider or model. Use --manual claude."
    try:
        root, primary = git_worktree_roots(linked=True)
        paths = {Path.cwd() / ".claude/settings.json"}
        for directory in (Path.cwd(), root, primary):
            if directory is not None:
                paths.add(directory / ".claude/settings.local.json")
        for path in paths:
            if path == personal / "settings.json":
                continue
            if not path.is_file():
                if path.exists() or path.is_symlink():
                    raise ParticipantError(message)
                continue
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
            # Permission approvals and hooks are common in project files and
            # are already restricted by the council. Unknown routing keys,
            # an env overlay or a future profile format require manual relay.
            if not isinstance(settings, dict) or settings.keys() - {"$schema", "permissions", "hooks", "disableAllHooks"}:
                raise ParticipantError(message)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ParticipantError(message) from None


def _claude_policy(work):
    # Even a prompt-free SDK session can execute SessionStart hooks. Use only
    # administrative commands, and fail closed on policy that cannot be inspected.
    if (not sys.platform.startswith("linux") or "microsoft" in os.uname().release.lower()
            or os.environ.get("CLAUDE_CODE_MANAGED_SETTINGS_PATH")):
        raise ParticipantError(_CLAUDE_MANUAL)
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")).absolute()
    _claude_project_settings(config)
    _claude_credential_settings(config)
    try:
        for directory, prefix in ((_CLAUDE_POLICY_DIR, "managed-settings"), (config, "remote-settings")):
            try:
                if any(path.name.startswith(prefix) for path in directory.iterdir()):
                    raise ParticipantError(_CLAUDE_MANUAL)
            except FileNotFoundError:
                pass
        env = _claude_env() | {"NO_COLOR": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        report = _inspect(["claude", "--safe-mode", "doctor"], work, env, "managed policy").decode()
        statuses = [line.removeprefix("Managed settings (remote): ") for line in report.splitlines()
                    if line.startswith("Managed settings (remote): ")]
        if len(statuses) != 1 or statuses[0] not in _NO_REMOTE_POLICY:
            raise ParticipantError(_CLAUDE_MANUAL)
        plugins = _inventory(["claude", "--safe-mode", "plugin", "list", "--json"], work, env, "plugin inventory")
        if not isinstance(plugins, list) or any(
            not isinstance(plugin, dict) or not isinstance(plugin.get("enabled"), bool)
            or (plugin["enabled"] and plugin.get("scope") not in {"user", "project", "local"})
            for plugin in plugins
        ):
            raise ParticipantError(_CLAUDE_MANUAL)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ParticipantError(_CLAUDE_MANUAL) from exc


def _claude(prompt, work):
    _claude_policy(work)
    guards = {"disableAllHooks": True, "disableClaudeAiConnectors": True,
              "fallbackModel": [], "switchModelsOnFlag": False}
    return Invocation(["claude", "--print", "--output-format", "json", "--safe-mode",
                       "--tools", "", "--disallowedTools", "*", "--strict-mcp-config",
                       "--permission-mode", "manual", "--permission-prompts", "none",
                       "--no-chrome", "--disable-slash-commands", "--no-session-persistence",
                       "--settings", json.dumps(guards)], prompt, _claude_env() | {
                           "CLAUDE_CODE_MAX_RETRIES": "0", "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
                           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                           "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1", "DISABLE_COMPACT": "1",
                           "CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK": "1",
                       })


def _claude_text(raw, work):
    result = json.loads(raw)
    if (not isinstance(result, dict) or result.get("type") != "result"
            or result.get("subtype") != "success" or result.get("is_error") is not False
            or not isinstance(result.get("result"), str) or not result["result"].strip()):
        raise ParticipantError("Claude Code returned no successful result")
    return result["result"]


_COPILOT_ENV = {
    "COPILOT_PLUGIN_DIR_ONLY": "true", "COPILOT_ALLOW_ALL": "false",
    "COPILOT_ASSISTED_APPROVAL": "false", "COPILOT_AUTO_UPDATE": "false",
    "COPILOT_DISABLE_LOGIN_SHELL_ENV": "true", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": "",
    "COPILOT_SKILLS_DIRS": "",
    # An endpoint or file path independently enables OTel, even in offline mode.
    "COPILOT_TELEMETRY_DISABLED": "true", "COPILOT_OTEL_ENABLED": "false",
    "COPILOT_OTEL_FILE_EXPORTER_PATH": "", "OTEL_EXPORTER_OTLP_ENDPOINT": "",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT": "NO_CONTENT", "OTEL_SDK_DISABLED": "true",
}
_COPILOT_POLICY_DIR = Path("/etc/github-copilot")
_COPILOT_MANUAL = ("Copilot cannot verify a hook-free managed policy for this profile. "
                   "Use --manual copilot for packet exchange.")
_COPILOT_PROVIDER_MANUAL = ("Copilot cannot isolate the selected offline provider and credentials. "
                            "Use --manual copilot for packet exchange.")


def _copilot_env(work):
    return _COPILOT_ENV | {"COPILOT_HOME": str(work / ".copilot"),
                           "COPILOT_CACHE_HOME": str(work / ".copilot-cache"),
                           "XDG_CACHE_HOME": str(work / ".cache")}


def _copilot_present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _copilot_policy():
    # The native config command only reads one settings file. It cannot attest
    # to account policy or inventory policy hooks without starting a session.
    if os.environ.get("COPILOT_OFFLINE") != "true":
        raise ParticipantError("Copilot's online profile cannot verify account-managed hooks before a turn. "
                               "Automatic participation requires a configured offline BYOK provider. "
                               "Use --manual copilot with the current profile.")
    if (sys.platform != "linux" or "microsoft" in os.uname().release.lower()
            or any(os.environ.get(key) for key in (
                "COPILOT_CLI_POLICY_HELPER", "COPILOT_MANAGED_SETTINGS_CACHE",
                "COPILOT_TEST_MANAGED_SETTINGS_FILE_PATH", "COPILOT_E2E_TEST_HOOKS",
                "COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_COPILOT_API_TOKEN",
            ))):
        raise ParticipantError(_COPILOT_MANUAL)
    try:
        hooks = _COPILOT_POLICY_DIR / "policy.d"
        if (_copilot_present(_COPILOT_POLICY_DIR / "managed-settings.json")
                or _copilot_present(hooks) and (hooks.is_symlink() or any(hooks.iterdir()))):
            raise ParticipantError(_COPILOT_MANUAL)
    except OSError as exc:
        raise ParticipantError(_COPILOT_MANUAL) from exc


def _copilot_json(path):
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if path.is_symlink():
            raise ParticipantError(_COPILOT_PROVIDER_MANUAL) from None
        return {}
    # Copilot prefixes config.json with comment lines. Leave all strings
    # (including URLs, headers and keys) intact. Unsupported syntax goes manual.
    result = json.loads(re.sub(r"\A(?:[ \t]*//[^\r\n]*\r?\n)*", "", raw))
    if not isinstance(result, dict):
        raise ParticipantError(_COPILOT_PROVIDER_MANUAL)
    return result


def _copilot_project_routing():
    message = ("Cannot preserve Copilot's repository model or provider selection in scratch. "
               "Use --manual copilot for packet exchange.")
    try:
        if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
            raise ParticipantError(message)
        # Start Git discovery in the launch directory so filesystem and explicit
        # discovery ceilings match the CLI. Outside a worktree Copilot uses cwd.
        cwd = Path.cwd()
        git = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                             env=os.environ | {"PATH": os.defpath, "LC_ALL": "C"},
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        if not git.returncode:
            directory = Path(os.fsdecode(git.stdout.removesuffix(b"\n")))
            if not directory.is_absolute() or not cwd.is_relative_to(directory):
                raise ParticipantError(message)
        elif git.stderr.startswith(b"fatal: not a git repository"):
            directory = cwd
        else:
            raise ParticipantError(message)
        for name in ("settings.json", "settings.local.json"):
            path = directory / ".github/copilot" / name
            if not _copilot_present(path):
                continue
            if not path.is_file():
                raise ParticipantError(message)
            settings = native_settings(path, encoding="utf-8-sig")
            if not isinstance(settings, dict) or {"model", "modelProviderId"} & settings.keys():
                raise ParticipantError(message)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ParticipantError(message) from None


def _copilot_profile(work):
    _copilot_policy()
    _copilot_project_routing()
    source = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")
    env = _copilot_env(work)
    private = Path(env["COPILOT_HOME"])
    try:
        # Don't hide a signed-in profile, an account policy cache, or an older
        # home the CLI would have migrated before determining its settings.
        legacy = (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"),
                  Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"))
        if not os.environ.get("COPILOT_HOME") and any(_copilot_present(p / ".copilot") for p in legacy):
            raise ParticipantError(_COPILOT_MANUAL)
        cache = Path(os.environ.get("COPILOT_CACHE_HOME") or
                     Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "copilot")
        for directory in (source, source / "cache", cache):
            managed = directory / "managed-settings"
            if _copilot_present(managed) and (managed.is_symlink() or not managed.is_dir() or any(managed.iterdir())):
                raise ParticipantError(_COPILOT_MANUAL)
        previous = _copilot_json(source / "config.json")
        if any(value and any(term in key.lower().replace("_", "") for term in
                             ("loggedin", "authtoken", "account", "entra", "managed", "policy"))
               for key, value in previous.items()):
            raise ParticipantError(_COPILOT_MANUAL)
        settings = previous | _copilot_json(source / "settings.json")
        keys = ("model", "modelProviderId", "effortLevel", "contextTier", "proxyUrl",
                "proxyKerberosServicePrincipal")
        private.mkdir(mode=0o700, exist_ok=True)
        (private / "settings.json").write_text(json.dumps({k: settings[k] for k in keys if k in settings}))

        # Preserve native precedence: an explicitly named providers file wins
        # over the environment, while a default file can be shadowed by a URL.
        explicit = os.environ.get("COPILOT_PROVIDERS_CONFIG", "").strip()
        if explicit or not os.environ.get("COPILOT_PROVIDER_BASE_URL"):
            registry = _copilot_json(Path(explicit) if explicit else source / "providers.json")
            if (not registry.get("providers") or not registry.get("models")
                    or any(not isinstance(provider, dict) or provider.get("apiKeyCommand")
                           or provider.get("type") == "local_model" for provider in registry["providers"])
                    or any(not isinstance(model, dict) or model.get("systemMessage") for model in registry["models"])):
                raise ParticipantError(_COPILOT_PROVIDER_MANUAL)
            destination = private / "providers.json"
            destination.write_text(json.dumps(registry))
            destination.chmod(0o600)
            if explicit:
                env["COPILOT_PROVIDERS_CONFIG"] = str(destination)
        elif os.environ.get("COPILOT_PROVIDER_API_KEY_COMMAND"):
            raise ParticipantError(_COPILOT_PROVIDER_MANUAL)
    except ParticipantError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ParticipantError(_COPILOT_PROVIDER_MANUAL) from exc
    return env


def _copilot(prompt, work):
    env = _copilot_profile(work)
    # An empty --available-tools list currently means defaults. Intersect two documented
    # lists: this temporary profile grants no tools and the CLI permits only the file viewer.
    github = work / ".github"
    (github / "agents").mkdir(parents=True)
    (github / "agents" / "council-reader.agent.md").write_text(
        "---\nname: council-reader\ndescription: Answer a supplied council packet\ntools: []\n"
        "---\nEvaluate the supplied packet.\n")
    (github / "copilot").mkdir()
    (github / "copilot" / "settings.json").write_text(json.dumps({
        "disableAllHooks": True, "ide": {"autoConnect": False},
        "sessionManagementTools": {"enabled": False},
    }))
    servers = _inventory(["copilot", "--no-auto-update", "mcp", "list", "--json"], work, env)
    if not isinstance(servers, dict) or not isinstance(servers.get("mcpServers"), dict):
        raise ParticipantError("Copilot returned an invalid MCP inventory")
    guards = ["--disable-builtin-mcps"]
    for name in servers["mcpServers"]:
        if not name or "\x00" in name:
            raise ParticipantError("Copilot returned an invalid MCP server name")
        guards.append(f"--disable-mcp-server={name}")
    _copilot_policy()
    return Invocation(["copilot", "--trust-folder", "--agent", "council-reader", "--available-tools=view",
                       "--deny-tool=read", "--deny-tool=write", "--deny-tool=shell", *guards,
                       "--no-custom-instructions", "--no-ask-user", "--no-auto-update",
                       "--mode", "interactive", "--stream", "off", "--sync-session=off",
                       "--output-format", "json"], prompt, env)


def _copilot_text(raw, work):
    answer = None
    complete = False
    for event in jsonl_events(raw):
        kind = event.get("type")
        if kind == "session.error" or (kind == "result" and event.get("exitCode") != 0):
            raise ParticipantError("Copilot reported an unsuccessful session")
        if kind == "assistant.message":
            message = event.get("data")
            if not isinstance(message, dict):
                raise ParticipantError("Copilot returned an invalid assistant message")
            answer = message.get("content")
        if kind == "result":
            complete = True
    if not complete or not isinstance(answer, str) or not answer.strip():
        raise ParticipantError("Copilot returned no completed answer")
    return answer


ADAPTERS = {
    "codex": Adapter("codex", ("--version",), ("exec", "--help"),
                     ("--disable", "--strict-config", "--ephemeral", "--skip-git-repo-check", "--ignore-rules",
                      "--sandbox", "--json"), _codex, _codex_text,
                     probe_env=lambda work: {"CODEX_HOME": str(work)}),
    "claude": Adapter("claude", ("--version",), ("--help",),
                      ("--print", "--output-format", "--safe-mode", "--tools", "--disallowedTools",
                       "--strict-mcp-config", "--permission-mode", "--permission-prompts", "--no-chrome",
                       "--disable-slash-commands", "--no-session-persistence", "--settings"),
                      _claude, _claude_text,
                      probe_env=lambda work: _claude_env()),
    "copilot": Adapter("copilot", ("--version",), ("--help",),
                       ("--trust-folder", "--agent", "--available-tools", "--deny-tool",
                        "--disable-builtin-mcps", "--disable-mcp-server", "--no-custom-instructions",
                        "--no-ask-user", "--no-auto-update", "--mode", "--stream", "--sync-session",
                        "--output-format"), _copilot, _copilot_text,
                       probe_env=_copilot_env),
    "cursor": Adapter("agent", ("--version",), ("--help",), (), None,
                      manual_reason="Cursor's Ask mode and sandbox do not isolate account plugins or startup "
                                    "hooks. Use --manual cursor after verifying the account and workspace "
                                    "have no active plugins, MCP or startup hooks. "
                                    "In an empty workspace run agent --mode ask --sandbox enabled with "
                                    "failClosed deny hooks on preToolUse and subagentStart."),
}
