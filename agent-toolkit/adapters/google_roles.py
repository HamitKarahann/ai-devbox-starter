"""Native, user-global Markdown subagents for Gemini CLI and Qwen Code."""
from pathlib import Path
import re
import subprocess

import yaml

from adapters import ROLES
from council_transport import native_settings as read_jsonc
from qwen_home import qwen_config_dir
from settings import lookup
from storage import Conflict


CLIENTS = ("gemini", "qwen")
CONFIG_VARS = {"gemini": ("GEMINI_CLI_HOME",), "qwen": ("QWEN_HOME",)}
NAMES = {f"devbox-{role}" for role in ROLES}
FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?=\n|\Z)", re.DOTALL)


def config_dir(cli, home, env):
    variable, = CONFIG_VARS[cli]
    configured = env.get(variable)
    if cli == "gemini":
        return ((Path(configured) if configured else home) / ".gemini").resolve()
    try:
        path, _ = qwen_config_dir(home, configured)
        return path.resolve()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise Conflict(f"Cannot determine QWEN_HOME for {home}. Pass --qwen-dir with the active Qwen directory.") from exc


def settings_document(path):
    try:
        doc = read_jsonc(path, "utf-8-sig")
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise Conflict(f"Cannot read the native settings at {path}. Correct the settings and rerun.") from exc
    if not isinstance(doc, dict):
        raise Conflict(f"Expected a native settings object at {path}.")
    return doc


def global_settings_paths(cli, config, env):
    prefix, system_dir = ("GEMINI_CLI_SYSTEM", "gemini-cli") if cli == "gemini" else ("QWEN_CODE_SYSTEM", "qwen-code")
    system = Path(env.get(prefix + "_SETTINGS_PATH") or f"/etc/{system_dir}/settings.json")
    defaults = Path(env.get(prefix + "_DEFAULTS_PATH") or system.with_name("system-defaults.json"))
    return defaults, config / "settings.json", system


def qwen_context(config, env):
    filename = None
    source = config / "settings.json"
    settings_paths = global_settings_paths("qwen", config, env)
    for path in settings_paths:
        doc = settings_document(path)
        context = doc.get("context", {})
        if context is None:
            filename, source = None, path
        elif not isinstance(context, dict):
            raise Conflict(f"Expected a context settings object at {path}.")
        elif "fileName" in context or "contextFileName" in doc:
            filename, source = context.get("fileName", doc.get("contextFileName")), path
    return filename, source, {path.resolve() for path in settings_paths}


def guide_path(cli, config, home, env):
    config = config.resolve()
    if cli == "gemini":
        # The native context list appends GEMINI.md even when names are configured.
        return config / "GEMINI.md"

    setting, source, settings_paths = qwen_context(config, env)
    names = setting if isinstance(setting, list) else [setting]
    if setting is None or setting == [] or (isinstance(setting, str) and not setting.strip()):
        return config / "QWEN.md"
    if all(isinstance(name, str) for name in names):
        candidates = []
        for name in names:
            name = name.strip()
            relative = Path(name)
            if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                    or relative.parts[0] in {"agents", "devbox-toolkit", "settings.json"}
                    or relative.suffix.lower() not in {".md", ".markdown"}
                    or relative.name.lower().startswith(".env.")
                    or name.startswith("~") or "\x00" in name or "$" in name):
                continue
            path = config / relative
            if path not in settings_paths and path.resolve() == path and not path.is_dir():
                candidates.append(path)
        preferred = config / "QWEN.md"
        if preferred in candidates:
            return preferred
        if candidates:
            return candidates[0]
    raise Conflict(f"Qwen context.fileName in {source} has no manageable Markdown instruction file inside {config}. "
                   "Include QWEN.md or a relative .md or .markdown instruction path in context.fileName.")


def profile(cli, role):
    return f"agents/devbox-{role}.md"


def generate(cli, source):
    result = {}
    for role in ROLES:
        description, body = (source / "roles" / f"{role}.md").read_text(encoding="utf-8").split("\n\n", 1)
        metadata = {"name": f"devbox-{role}", "description": description}
        if cli == "gemini":
            metadata["kind"] = "local"
        frontmatter = yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True)
        result["config/" + profile(cli, role)] = f"---\n{frontmatter}---\n\n{body}".encode()
    return result


def declared_names(cli, path):
    match = FRONTMATTER.match(path.read_text(encoding="utf-8-sig", errors="replace"))
    if not match:
        return
    try:
        header = yaml.safe_load(match[1])
    except yaml.YAMLError:
        return
    # Gemini also accepts a list of A2A agent declarations in a single file.
    entries = header if cli == "gemini" and isinstance(header, list) else [header]
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str):
            yield name.lower() if cli == "qwen" else name


def check_names(cli, config, owned, home, *, env=None):
    for path in sorted((config / "agents").glob("*.md")):
        if not path.is_file() or (cli == "gemini" and (path.is_symlink() or path.name.startswith("_"))):
            continue
        if path in owned:
            continue
        for name in declared_names(cli, path):
            if name in NAMES:
                raise Conflict(f"Custom agent {name} already exists at {path}. Rename it or use a different CLI directory.")

    if cli == "gemini":
        files = [(path, settings_document(path)) for path in global_settings_paths(cli, config, env or {})]
        enable_fields = [("experimental", "enableAgents")]
        enable_fields.extend(("agents", "overrides", name, "enabled") for name in sorted(NAMES))
        for field in enable_fields:
            for path, doc in reversed(files):
                value = lookup(doc, field)
                if not value:
                    continue
                if value[0] is False:
                    raise Conflict(f"Gemini delegation is disabled in {path}. Enable {'.'.join(field)} before installing Gemini roles.")
                break
