"""User-global profiles for the legacy Cursor CLI and Kimi Code CLI."""

import json
from pathlib import Path
import stat
import tomllib

import yaml

from adapters import ROLES, frontmatter_name
from storage import Conflict, encode


CLIENTS = ("cursor", "kimi")
CONFIG_VARS = {"cursor": (), "kimi": ("KIMI_CODE_HOME",)}
CURSOR_PLUGIN = Path("plugins/local/devbox-toolkit")
CURSOR_MANIFEST = Path(".cursor-plugin/plugin.json")
CURSOR_EXTENSIONS = {".md", ".mdc", ".markdown"}
KIMI_AGENT_SCAN_DEPTH = 8


def config_dir(cli, home, env):
    # Cursor's local plugin loader always uses the OS home. CURSOR_CONFIG_DIR
    # and XDG_CONFIG_HOME relocate cli-config.json, which this adapter leaves alone.
    if cli == "cursor":
        return (home / ".cursor").resolve()
    return Path(env.get("KIMI_CODE_HOME") or home / ".kimi-code").resolve()


def guide_path(cli, config, home, env):
    if cli == "cursor":
        return config / CURSOR_PLUGIN / "rules/devbox-coordinator.mdc"
    return config / "AGENTS.md"


def guide_document(cli, text):
    if cli == "cursor":
        return "---\ndescription: Coordinate devbox feature work\nalwaysApply: true\n---\n\n" + text.lstrip("\n")
    return text


def profile(cli, role):
    path = Path("agents") / f"devbox-{role}.md"
    return str(CURSOR_PLUGIN / path if cli == "cursor" else path)


def generate(cli, source):
    result = {}
    if cli == "cursor":
        result[f"config/{CURSOR_PLUGIN / CURSOR_MANIFEST}"] = encode({
            "name": "devbox-toolkit",
            "description": "Devbox coordinator instructions and delegated feature roles",
            "agents": "./agents/",
            "rules": "./rules/",
        })
    for role in ROLES:
        description, body = (source / "roles" / f"{role}.md").read_text().split("\n\n", 1)
        header = yaml.safe_dump({"name": f"devbox-{role}", "description": description}, sort_keys=False)
        if cli == "kimi":
            # Kimi custom profile bodies replace the default prompt. Carry its
            # workspace instructions and active tool context into each role.
            body = "${base_prompt}\n\n" + body
        result["config/" + profile(cli, role)] = f"---\n{header}---\n\n{body}".encode()
    return result


def cursor_agent_roots(config):
    local = config / CURSOR_PLUGIN.parent
    if not local.is_dir():
        return
    for plugin in local.iterdir():
        if plugin.name.startswith(".") or not plugin.is_dir():
            continue
        manifest = plugin / CURSOR_MANIFEST
        # The managed plugin may not exist yet, so also detect loose profiles
        # already present under its future agents directory.
        if not manifest.is_file():
            if plugin.name == CURSOR_PLUGIN.name:
                yield plugin / "agents"
            continue
        try:
            document = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except ValueError:
            continue
        if not isinstance(document, dict):
            continue
        entries = document.get("agents", "agents")
        if isinstance(entries, str):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue
            child = Path(entry)
            if not child.is_absolute() and ".." not in child.parts:
                yield plugin / child


def kimi_agent_roots(config, home):
    yield config / "agents"
    yield home / ".agents/agents"
    settings = config / "config.toml"
    if not settings.is_file():
        return
    with settings.open("rb") as stream:
        entries = tomllib.load(stream).get("extra_agent_dirs", [])
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, str):
            continue
        path = Path(entry)
        if path.is_absolute():
            yield path
        elif path.parts[:1] == ("~",):
            yield home.joinpath(*path.parts[1:])
        # Other paths are relative to the project using Kimi.


def cursor_agent_files(config):
    for root in cursor_agent_roots(config):
        paths = root.rglob("*") if root.is_dir() else [root]
        yield from (path for path in paths if path.suffix.lower() in CURSOR_EXTENSIONS and path.is_file())


def kimi_agent_files(directory, depth=0):
    try:
        children = sorted(directory.iterdir())
    except OSError:
        return
    for child in children:
        if child.name.startswith(".") or child.name == "node_modules":
            continue
        try:
            mode = child.stat().st_mode
        except OSError:
            continue
        # Kimi follows links and stops at depth eight, including on cycles.
        if stat.S_ISDIR(mode) and depth < KIMI_AGENT_SCAN_DEPTH:
            yield from kimi_agent_files(child, depth + 1)
        elif stat.S_ISREG(mode) and child.name.endswith(".md"):
            yield child


def check_names(cli, config, owned, home, *, env=None):
    names = {f"devbox-{role}" for role in ROLES}
    if cli == "cursor":
        paths = cursor_agent_files(config)
    else:
        paths = (path for root in kimi_agent_roots(config, home) for path in kimi_agent_files(root))
    for path in paths:
        if path.resolve() in owned:
            continue
        fallback = path.stem
        if cli == "cursor":
            fallback = "-".join(fallback.replace("_", " ").split())
        name = frontmatter_name(path) or fallback
        if isinstance(name, str) and name in names:
            raise Conflict(f"Custom agent {name} already exists at {path}. Rename it before installing {cli} profiles.")
