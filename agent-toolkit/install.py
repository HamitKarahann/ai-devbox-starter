#!/usr/bin/python3
"""List, install or uninstall user-global devbox agents in an Ubuntu container."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import sys

sys.dont_write_bytecode = True
from adapters import CONFIG_ENV, ROLES, SKILLS, check_names, generate, load_models, native_settings, role_profile
from settings import RTK_EXECUTABLE, configure
from storage import Conflict, Plan, content, digest, encode, recover

SOURCE = Path(__file__).resolve().parent
BEGIN = "<!-- devbox-agent-toolkit:begin -->"
END = "<!-- devbox-agent-toolkit:end -->"


def guide(path, workflow, previous, remove, plan, cli):
    raw = content(path)
    current = (raw or b"").decode()
    tools = "" if cli == "copilot" else " RTK filters supported shell output; `rtk proxy` preserves raw output."
    block = (f"\n\n{BEGIN}\nFor coordinated feature work, act as the coordinator. "
             f"Read the workflow at `{workflow}` on demand. Follow repository instructions. "
             "Only the coordinator writes project-local feature records. "
             f"Use up to five subagents.{tools}\n"
             f"{END}\n")
    old = previous.get("block")
    if old and current.count(old) != 1:
        if remove:
            plan.notes.append(f"KEEP edited coordinator guidance {path}")
            return {}
        raise Conflict(f"Edited guidance in {path}. Restore the backed-up block or uninstall to keep it.")
    if not old and (BEGIN in current or END in current):
        raise Conflict(f"Existing toolkit markers in {path}. Move the marked text aside or choose another config directory.")
    updated = current.replace(old, "" if remove else block, 1) if old else current + block
    existed = previous.get("existed", raw is not None)
    plan.put(path, raw, None if remove and not existed and not updated else updated.encode())
    return dict(file=path.name, block=block, existed=existed)


def safe_child(root, relative):
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise Conflict(f"Invalid manifest path {relative!r}.")
    path = root / rel
    if path.resolve() != path:
        raise Conflict(f"Symlink in managed path {path}. Move it aside or select the real config root.")
    return path


def config_directory(args, cli, home, recorded=None):
    option = getattr(args, cli + "_dir")
    env_dir = os.environ.get(CONFIG_ENV[cli]) if args.home is None else None
    return Path(option or env_dir or recorded or home / ("." + cli)).expanduser().resolve()


def show_roles(args, clients, home):
    configs = {cli: config_directory(args, cli, home) for cli in clients}
    print("Global toolkit profile files")
    rows = [("Role", *clients)]
    for role in ROLES:
        name = "devbox-" + role
        statuses = ["present" if (directory / role_profile(cli, name)).is_file() else "missing"
                    for cli, directory in configs.items()]
        rows.append((name, *statuses))
    for label, *cells in rows:
        print(f"{label:<19} " + "  ".join(f"{cell:<7}" for cell in cells).rstrip())


def plan_adapter(args, cli, home, plan):
    state_file = plan.state / (cli + ".json")
    raw_manifest = content(state_file)
    remove = args.action == "uninstall"
    if raw_manifest is None and remove:
        return
    prev = json.loads(raw_manifest) if raw_manifest is not None else {}
    config = config_directory(args, cli, home, prev.get("config"))
    skills = home / ".agents/skills" if cli == "codex" else config / "skills"
    if prev and prev.get("version") != 1:
        raise Conflict(f"Unsupported manifest version in {state_file}. Use the matching toolkit version to uninstall it.")
    if prev and prev["config"] != str(config):
        uninstall = shlex.join(["devbox-toolkit", "uninstall", "--cli", cli, "--home", str(home),
                                f"--{cli}-dir", prev["config"]])
        raise Conflict(f"Requested {cli} directory {config} differs from {prev['config']} recorded in {state_file}. "
                       f"To switch directories, first run {uninstall}")

    def target(key):
        area, relative = key.split("/", 1)
        return safe_child({"config": config, "skills": skills}[area], relative)

    old_files = prev.get("files", {})
    wanted = {}
    fields = {}
    workflow = config / "devbox-toolkit/workflows/feature-development.md"
    if not remove:
        source = args.models_dir or SOURCE / "adapters"
        models = load_models(source / cli / "models.toml", cli, config / "models_cache.json")
        if cli == "codex" and not (config / "models_cache.json").exists():
            plan.notes.append("Codex model catalog absent in target home; account availability unverified.")
        check_names(cli, config, skills, {target(key) for key in old_files}, home)
        wanted = generate(cli, SOURCE, models)
        for folder in ("workflows", "templates/feature"):
            for file in sorted((SOURCE / folder).glob("*.md")):
                wanted[f"config/devbox-toolkit/{folder}/{file.name}"] = file.read_bytes()
        for skill in SKILLS:
            relative = f"skills/{skill}/SKILL.md"
            wanted[relative] = (SOURCE / relative).read_bytes()
        if cli != "copilot":
            fields = native_settings(cli, models["coordinator"], config)
    for key in sorted(old_files.keys() | wanted.keys()):
        path = target(key)
        before = content(path)
        if key not in old_files and before is not None:
            raise Conflict(f"Unmanaged file at {path}. Rename it or choose a separate target home.")
        if key in old_files and digest(before) != old_files[key]:
            if remove:
                plan.notes.append(f"KEEP edited or removed file {path}")
                continue
            raise Conflict(f"Edited generated file {path}. Save your variant under a new role name, then restore the installed file or uninstall first.")
        plan.put(path, before, wanted.get(key))

    settings = {}
    old_settings = prev.get("settings", {})
    for name in sorted(fields.keys() | old_settings.keys()):
        if not remove and name not in fields:
            if (old_settings[name].get("hook") or {}).get("added"):
                raise Conflict(f"RTK is now registered inline as well as in {name}. Uninstall and reinstall Codex to retain the inline hook.")
            continue
        hook = cli if name in ("hooks.json", "settings.json") else None
        settings[name] = configure(safe_child(config, name), fields.get(name, {}), hook,
                                   old_settings.get(name, {}), remove, plan)
    prior_guide = prev.get("guide", {})
    name = prior_guide.get("file")
    if not remove:
        active = "copilot-instructions.md" if cli == "copilot" else "CLAUDE.md"
        if cli == "codex":
            override = content(safe_child(config, "AGENTS.override.md"))
            active = "AGENTS.override.md" if override and override.strip() else "AGENTS.md"
        if name and name != active:
            raise Conflict(f"The active guidance has moved to {active}. Uninstall and reinstall {cli} to move the managed block.")
        name = active
    guidance = guide(safe_child(config, name), workflow, prior_guide, remove, plan, cli)
    manifest = dict(version=1, config=str(config), files={k: digest(v) for k, v in wanted.items()},
                    settings=settings, guide=guidance)
    plan.put(state_file, raw_manifest, None if remove else encode(manifest))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["roles", "install", "uninstall"])
    parser.add_argument("--cli", choices=[*CONFIG_ENV, "both", "all"],
                        help="one client, both (Codex and Claude), or all three. Defaults to all for roles and both for install/uninstall")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", type=Path, help="existing target user's home; ignores caller's CLI directory overrides")
    for cli in CONFIG_ENV:
        parser.add_argument(f"--{cli}-dir", type=Path)
    parser.add_argument("--models-dir", type=Path, help="directory containing <cli>/models.toml")
    args = parser.parse_args()
    listing = args.action == "roles"
    selection = args.cli or ("all" if listing else "both")
    clients = {"both": ("codex", "claude"), "all": tuple(CONFIG_ENV)}.get(selection, (selection,))
    home = (args.home or Path.home()).expanduser().resolve(strict=not listing)
    if listing:
        show_roles(args, clients, home)
        return
    if not home.is_dir() or home.stat().st_uid != os.geteuid():
        raise Conflict(f"Run as the owner of the target home {home}.")
    # Lock an existing directory so preview requires no file creation.
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        state = safe_child(home, ".local/share/devbox-agent-toolkit")
        if os.path.lexists(state / "pending"):
            if args.dry_run:
                raise Conflict("Pending installation. Rerun without --dry-run to resume its recorded changes.")
            recover(state, home=home)
        if args.action == "install" and not args.dry_run and args.cli != "copilot" and not shutil.which(RTK_EXECUTABLE):
            raise Conflict(f"Cannot execute {RTK_EXECUTABLE}. Use the devbox image or run scripts/install-rtk.sh inside Ubuntu first.")
        plan = Plan(state, home=home)
        for cli in clients:
            plan_adapter(args, cli, home, plan)
        plan.commit(args.dry_run)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, TypeError) as exc:
        sys.exit(f"devbox-toolkit: {exc}")
