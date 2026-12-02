"""Generate OpenCode and Kilo CLI native delegation profiles."""
import json
import os
from pathlib import Path
import re

import yaml

from . import ROLES, frontmatter_name
from council_other import inline_family_config
from council_transport import ParticipantError, native_settings
from storage import Conflict


CLIENTS = ("opencode", "kilo")
CONFIG_VARS = {cli: (f"{cli.upper()}_CONFIG_DIR", "XDG_CONFIG_HOME") for cli in CLIENTS}


def global_config(cli, home, env):
    return (Path(env.get("XDG_CONFIG_HOME") or home / ".config") / cli).resolve()


def config_dir(cli, home, env):
    override = env.get(CONFIG_VARS[cli][0])
    return Path(override).resolve() if override else global_config(cli, home, env)


def guide_path(cli, config, home, env):
    # Both clients check the explicit config directory before the XDG directory.
    return config / "AGENTS.md"


def kilo_global_handoff(home, env):
    # Kilo keeps using Claude instructions with an isolated profile or config.
    if any(env.get(key, "").strip() for key in (
        "CLAUDE_CONFIG_DIR", "KILO_CONFIG_DIR", "KILO_CONFIG", "KILO_CONFIG_CONTENT",
    )):
        return False
    if xdg_state := env.get("XDG_STATE_HOME"):
        state = Path(xdg_state) / "kilo"
    else:
        state = home / ".local/state/kilo"
        legacy = Path(env.get("XDG_DATA_HOME") or home / ".local/share") / "kilo/state"
        # Kilo retains an existing writable data-directory state after upgrade.
        if legacy.is_dir() and os.access(legacy, os.W_OK | os.X_OK, effective_ids=True):
            state = legacy
    return (state / "claude-migration.json").exists()


def claude_fallback(cli, home, env):
    prefix = cli.upper()
    flags = (env.get(f"{prefix}_DISABLE_CLAUDE_CODE", ""), env.get(f"{prefix}_DISABLE_CLAUDE_CODE_PROMPT", ""))
    if cli == "kilo":
        # Kilo's instruction service uses Effect Config.boolean.
        if set(flags) & {"true", "yes", "on", "1", "y"} or kilo_global_handoff(home, env):
            return None
        home = Path(env.get("KILO_TEST_HOME", str(home)).strip())
    elif any(value.lower() in {"true", "1"} for value in flags):
        return None
    return home / ".claude/CLAUDE.md"


def is_toolkit_guide(path, raw, home):
    state = home / ".local/share/devbox-agent-toolkit"
    for cli in ("claude", *CLIENTS):
        try:
            manifest = json.loads((state / f"{cli}.json").read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get("version") != 1:
            continue
        guide, config = manifest.get("guide"), manifest.get("config")
        if not isinstance(guide, dict) or not isinstance(config, str) or not Path(config).is_absolute():
            continue
        expected_name = "CLAUDE.md" if cli == "claude" else "AGENTS.md"
        block = guide.get("block")
        if (guide.get("file") == expected_name and isinstance(block, str)
                and raw == block.encode() and (Path(config) / expected_name).resolve() == path.resolve()):
            return True
    return False


def check_guide(cli, config, home, env):
    target = guide_path(cli, config, home, env)
    if target.exists():
        return
    fallbacks = []
    # An active Kilo override also sets the instruction service's global
    # config path. Without the override, XDG guidance is still active.
    if cli == "opencode" or not env.get("KILO_CONFIG_DIR"):
        fallbacks.append(global_config(cli, home, env) / "AGENTS.md")
    if path := claude_fallback(cli, home, env):
        fallbacks.append(path)
    for path in fallbacks:
        if path == target or not path.exists():
            continue
        # The first existing path wins even when it has no readable content.
        if path.is_file():
            raw = path.read_bytes()
            if raw.strip() and not is_toolkit_guide(path, raw, home):
                raise Conflict(f"Creating {target} would hide existing {cli} guidance at {path}. "
                               f"Create {target} with your desired instructions or a reference to {path}, then retry.")
        return


def profile(cli, role):
    return f"agents/devbox-{role}.md"


def generate(cli, source):
    result = {}
    for role in ROLES:
        description, body = (source / "roles" / f"{role}.md").read_text(encoding="utf-8").split("\n\n", 1)
        header = yaml.safe_dump({"description": description, "mode": "subagent"}, sort_keys=False)
        result["config/" + profile(cli, role)] = f"---\n{header}---\n\n{body}".encode()
    return result


def markdown_files(root):
    # Both clients follow directory links and scan dotfiles. Prune cycles while
    # retaining aliases because each distinct relative path can have its own ID.
    for directory, folders, files in os.walk(root, followlinks=True):
        folder = Path(directory)
        ancestors = {path.resolve() for path in (folder, *folder.parents)}
        folders[:] = [name for name in folders if (folder / name).resolve() not in ancestors]
        yield from (folder / name for name in files if name.endswith(".md"))


def markdown_roles(cli, root):
    for kind in ("agent", "agents", "mode", "modes"):
        folder = root / kind
        files = markdown_files(folder) if kind in ("agent", "agents") else folder.glob("*.md")
        for path in files:
            if path.is_file():
                name = frontmatter_name(path)
                if name is None:
                    name = path.relative_to(folder).with_suffix("").as_posix()
                    if cli == "opencode" and kind in ("agent", "agents"):
                        # OpenCode 1.x checks these path markers in order.
                        absolute = path.as_posix().removesuffix(".md")
                        for marker in ("/.opencode/agent/", "/.opencode/agents/", "/agent/", "/agents/"):
                            if marker in absolute:
                                name = absolute.split(marker, 1)[1]
                                break
                yield path, name


def config_names(config, env, source):
    if not isinstance(config, dict):
        raise Conflict(f"Expected a configuration object at {source}.")

    def expand(name):
        return re.sub(r"\{env:([^}]+)\}", lambda match: env.get(match[1], ""), name)

    for field in ("agent", "mode"):
        agents = config.get(field, {})
        if not isinstance(agents, dict):
            raise Conflict(f"Expected an {field} object at {source}.")
        for name, rule in agents.items():
            yield expand(name)
            if isinstance(rule, dict) and isinstance(rule.get("name"), str):
                yield expand(rule["name"])


def check_names(cli, config, owned, home, *, env=None):
    env = {} if env is None else env
    check_guide(cli, config, home, env)
    prefix = cli.upper()
    names = {f"devbox-{role}" for role in ROLES}

    def check(path, name):
        if isinstance(name, str) and name in names and path not in owned:
            raise Conflict(f"Custom agent {name} already exists at {path}. Rename the other agent or its declaration.")

    # *_CONFIG_DIR extends native global discovery without replacing the XDG or
    # legacy home roots. Claude compatibility applies to guidance, not agents.
    global_dir = global_config(cli, home, env)
    native_home = Path(env.get(f"{prefix}_TEST_HOME") or home)
    legacy_dirs = (native_home / ".opencode",) if cli == "opencode" else (
        native_home / ".kilo", native_home / ".kilocode",
    )
    roots = dict.fromkeys(path.resolve() for path in (global_dir, config, *legacy_dirs))
    files = ("opencode.json", "opencode.jsonc")
    if cli == "kilo":
        files += ("kilo.json", "kilo.jsonc")
    declarations = {global_dir / "config.json"}
    for root in roots:
        for path, name in markdown_roles(cli, root):
            check(path, name)
        declarations.update(root / filename for filename in files)
    managed_dir = Path(env.get(f"{prefix}_TEST_MANAGED_CONFIG_DIR") or Path("/etc", cli))
    declarations.update(managed_dir / filename for filename in files)
    if custom_file := env.get(f"{prefix}_CONFIG"):
        declarations.add(Path(custom_file).resolve())

    for path in sorted(declarations):
        if not path.is_file():
            continue
        try:
            native = native_settings(path, "utf-8-sig", trailing_commas=True)
        except (UnicodeError, ValueError) as exc:
            raise Conflict(f"Cannot check {cli} agent declarations in {path}. Repair the JSON configuration.") from exc
        for name in config_names(native, env, path):
            check(path, name)

    source = f"{prefix}_CONFIG_CONTENT"
    if inline := env.get(source):
        try:
            native = json.loads(inline_family_config(inline))
        except ParticipantError as exc:
            raise Conflict(f"Cannot check {cli} agent declarations in {source}. Repair the inline JSON configuration.") from exc
        for name in config_names(native, env, source):
            check(source, name)
