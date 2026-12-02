"""Only native CLI metadata and configuration belong in these adapters."""
from collections import deque
from contextlib import suppress
import json
import os
from pathlib import Path
import tomllib

import tomlkit
import yaml

from council_transport import native_settings as read_jsonc
from settings import lookup, reusable_hooks
from storage import Conflict, content, digest

ROLES = ("researcher", "architect", "coder", "reviewer", "refactorer")
SKILLS = ("devbox-context-budget", "agent-council")
CONFIG_ENV = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR", "copilot": "COPILOT_HOME"}
ROLE_SUFFIX = {"codex": ".toml", "claude": ".md", "copilot": ".agent.md"}


def role_profile(cli, name):
    return f"agents/{name}{ROLE_SUFFIX[cli]}"


def load_models(source, cli, catalog):
    with source.open("rb") as stream:
        models = tomllib.load(stream)
    if cli == "copilot":
        # Empty role tables use the native session model, including user-configured providers.
        if set(models) != set(ROLES):
            raise Conflict(f"{source} must define the five Copilot roles.")
        for role, choice in models.items():
            if choice == {}:
                continue
            if (not isinstance(choice, dict) or set(choice) != {"model"}
                    or not isinstance(choice["model"], str) or not choice["model"].strip()):
                raise Conflict(f"Invalid optional Copilot model for {role} in {source}.")
        return models
    if set(models) != set((*ROLES, "coordinator")):
        raise Conflict(f"{source} must define the coordinator and all five roles.")
    supported = None
    if cli == "codex" and catalog.is_file():
        supported = {m["slug"]: {r["effort"] for r in m.get("supported_reasoning_levels", [])}
                     for m in json.loads(catalog.read_bytes())["models"]}
    for role, choice in models.items():
        keys = {"model", "reasoning"} if cli == "codex" else {"model"}
        if set(choice) != keys or not all(isinstance(v, str) and v.strip() for v in choice.values()):
            raise Conflict(f"Invalid {cli} model mapping for {role} in {source}.")
        if supported is not None and choice["reasoning"] not in supported.get(choice["model"], set()):
            raise Conflict(f"{role}: {choice} absent from {catalog}. Refresh the catalog or edit {source}.")
    return models


def generate(cli, source, models):
    result = {}
    for role in ROLES:
        name = "devbox-" + role
        description, body = (source / "roles" / f"{role}.md").read_text().split("\n\n", 1)
        fields = dict(name=name, description=description, **models[role])
        if cli == "codex":
            fields.update(model_reasoning_effort=fields.pop("reasoning"), developer_instructions=body)
            profile = tomlkit.dumps(fields)
        else:
            if cli == "copilot":
                fields["include-custom-instructions"] = True
                if "model" in fields:
                    fields["modelPolicy"] = "required"
            header = yaml.safe_dump(fields, sort_keys=False)
            profile = f"---\n{header}---\n\n{body}"
        result["config/" + role_profile(cli, name)] = profile.encode()
    return result


def codex_skills(*roots):
    # Codex scans visible directories through six levels, including linked directories.
    pending = deque((root, 0) for root in roots)
    visited = set()
    while pending:
        directory, depth = pending.popleft()
        try:
            if not directory.is_dir():
                continue
            real = directory.resolve()
            if real in visited:
                continue
            children = list(directory.iterdir())
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        visited.add(real)
        for child in children:
            with suppress(FileNotFoundError, PermissionError):
                if child.name == "SKILL.md" and not child.is_symlink() and child.is_file():
                    name = frontmatter_name(child)
                    if isinstance(name, str):
                        yield child, " ".join(name.split())
                elif depth < 6 and not child.name.startswith(".") and child.is_dir():
                    pending.append((child, depth + 1))


def codex_role_name(path, fallback=None):
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            name = tomllib.load(stream).get("name", "")
    except (ValueError, FileNotFoundError, PermissionError):
        return None
    if isinstance(name, str):
        return name.strip() or fallback
    return None


def codex_roles(config, home):
    toml = config / "config.toml"
    if toml.is_file():
        for key, declaration in tomllib.loads(toml.read_text()).get("agents", {}).items():
            if not isinstance(declaration, dict):
                continue
            ref = declaration.get("config_file")
            if ref is None:
                yield toml, key
            elif isinstance(ref, str):
                path = Path(ref)
                path = home.joinpath(*path.parts[1:]) if path.parts[:1] == ("~",) else config / path
                yield path, codex_role_name(path, key)
    for path in (config / "agents").rglob("*.toml"):
        yield path, codex_role_name(path)


def markdown_roles(cli, directory):
    if cli == "copilot":
        for folder in copilot_directories([directory]):
            for path in folder.glob("*.md"):
                if not path.is_file():
                    continue
                relative = path.relative_to(directory).with_suffix("")
                yield path, "--".join((*relative.parts[:-1], relative.name.removesuffix(".agent")))
                yield path, frontmatter_name(path)
    else:
        for path in directory.rglob("*.md"):
            if path.is_file():
                yield path, frontmatter_name(path)


def copilot_directories(roots, *, stop_at_skill=False):
    pending = deque(roots)
    visited = set()
    while pending:
        directory = pending.popleft()
        if not directory.is_dir():
            continue
        real = directory.resolve()
        if real in visited:
            continue
        visited.add(real)
        yield directory
        if stop_at_skill and (directory / "SKILL.md").is_file():
            continue  # Native discovery treats the entire skill directory as one package.
        pending.extend(child for child in directory.iterdir() if not child.name.startswith(".") and child.is_dir())


def copilot_skills(config, home):
    shared = home / ".agents/skills"
    roots = [config / "skills"]
    if config == home / ".copilot":
        roots.append(shared)
    settings = config / "settings.json"
    doc = read_jsonc(settings, "utf-8-sig", trailing_commas=True) if settings.exists() else {}
    if not isinstance(doc, dict):
        raise Conflict(f"Expected a configuration object at {settings}.")
    registered = doc.get("skillDirectories", [])
    if not isinstance(registered, list) or not all(isinstance(p, str) for p in registered):
        raise Conflict(f"Expected a list of skill directories in {settings}.")
    for directory in [*registered, *os.environ.get("COPILOT_SKILLS_DIRS", "").split(",")]:
        if directory.strip():
            path = Path(directory.strip())
            roots.append(home.joinpath(*path.parts[1:]) if path.parts[:1] == ("~",) else path)

    # A separate native copy lets either CLI uninstall its skills independently.
    # Only the shared copies recorded and still owned by the Codex installer may overlap.
    manifest = content(home / ".local/share/devbox-agent-toolkit/codex.json")
    recorded = json.loads(manifest)["files"] if manifest is not None else {}
    for folder in copilot_directories(roots, stop_at_skill=True):
        path = folder / "SKILL.md"
        if not path.is_file():
            continue
        name = frontmatter_name(path) or path.parent.name
        if name not in SKILLS:
            continue
        if path == shared / name / "SKILL.md" and digest(content(path)) == recorded.get(f"skills/{name}/SKILL.md"):
            continue
        yield path, name


def check_names(cli, config, skills, owned, home):
    names = {"devbox-" + role for role in ROLES}
    if cli == "codex":
        roles = codex_roles(config, home)
    else:
        roles = markdown_roles(cli, config / "agents")
    for path, name in roles:
        if isinstance(name, str) and name in names and path.resolve() not in owned:
            raise Conflict(f"Custom agent {name} already exists at {path}. Rename it in the agent file "
                           "or its role declaration, or choose a separate CLI directory.")
    if cli == "codex":
        declarations = codex_skills(skills, config / "skills")
    elif cli == "copilot":
        declarations = copilot_skills(config, home)
    else:
        # Flat Markdown commands and command folders with a skill.md entry both
        # expose the bare name. Other nested commands use a colon-qualified name.
        for skill in SKILLS:
            command = config / "commands" / skill
            candidates = [command.with_suffix(".md")]
            candidates.extend(p for p in command.glob("*.md") if p.stem.lower() == "skill")
            for path in candidates:
                if path.is_file():
                    raise Conflict(f"Command /{skill} already exists at {path}. "
                                   "Rename or move the personal command before installing.")
        declarations = ((path, frontmatter_name(path)) for path in skills.glob("*/SKILL.md"))
    for path, name in declarations:
        if name in SKILLS and path.resolve() not in owned:
            raise Conflict(f"Skill name already in use at {path}. Move or rename this skill before installing.")


def frontmatter_name(path):
    with path.open(encoding="utf-8-sig", errors="replace") as f:
        if f.readline().strip() != "---":
            return None
        lines = []
        for line in f:
            if line.strip() == "---":
                break
            lines.append(line)
    try:
        header = yaml.safe_load("".join(lines))
    except yaml.YAMLError:
        return None
    return header.get("name") if isinstance(header, dict) else None


def native_settings(cli, coordinator, config):
    if cli == "claude":
        return {"settings.json": {("model",): coordinator["model"],
                                  ("env", "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"): "5"}}
    # Update the spelling already in use so legacy and current aliases never coexist.
    key = "max_concurrent_threads_per_session"
    file = config / "config.toml"
    existing = tomllib.loads(file.read_text()) if file.exists() else {}
    if "max_threads" in existing.get("agents", {}):
        key = "max_threads"
    fields = {"config.toml": {("model",): coordinator["model"],
                              ("model_reasoning_effort",): coordinator["reasoning"],
                              ("agents", "enabled"): True, ("agents", key): 5}}
    groups = existing.get("hooks", {}).get("PreToolUse", [])
    if reusable_hooks(groups, "codex", file):
        # Codex loads both formats. An inline hook only replaces the need to
        # register a new handler after existing JSON handlers pass preflight.
        external = config / "hooks.json"
        raw = content(external)
        if raw is not None:
            doc = json.loads(raw)
            if not isinstance(doc, dict):
                raise Conflict(f"Expected a configuration object at {external}.")
            value = lookup(doc, ("hooks", "PreToolUse"))
            reusable_hooks(value[0] if value else [], "codex", external)
    else:
        fields["hooks.json"] = {}
    return fields
