"""Merge only the scalar settings and the single Bash hook the toolkit manages."""
from codecs import BOM_UTF8
import json
import re
import shlex
from collections.abc import MutableMapping

import tomlkit

from storage import Conflict, content, encode


# scripts/install-rtk.sh verifies the Ubuntu package and this executable.
RTK_EXECUTABLE = "/usr/bin/rtk"


def table(doc, chain, created):
    for i, key in enumerate(chain):
        if key not in doc:
            doc[key] = {}
            created.add(tuple(chain[:i + 1]))
        doc = doc[key]
        if not isinstance(doc, MutableMapping):
            raise Conflict(f"Expected a settings table at {'.'.join(chain[:i + 1])}.")
    return doc


def lookup(doc, chain):
    for key in chain:
        if not isinstance(doc, MutableMapping) or key not in doc:
            return []
        doc = doc[key]
    return [doc]


def matches_bash(matcher, cli):
    if matcher in (None, "", "*"):
        return True
    if cli == "claude" and re.fullmatch(r"[A-Za-z0-9_ ,|-]+", matcher):
        return "Bash" in (part.strip() for part in re.split("[|,]", matcher))
    try:
        return re.search(matcher, "Bash") is not None
    except re.error as exc:
        raise Conflict(f"Cannot check existing RTK matcher {matcher!r} for overlap. Use an explicit Bash matcher or reconcile the registration manually.") from exc


def is_rtk_command(hook, cli):
    command = hook.get("command")
    if cli == "claude" and "args" in hook:
        return command in ("rtk", RTK_EXECUTABLE) and hook["args"] == ["hook", cli]
    if not isinstance(command, str):
        return False
    command = command.strip(" \t\n")
    if "\n" in command or "\r" in command:
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    return argv in (["rtk", "hook", cli], [RTK_EXECUTABLE, "hook", cli])


def hook_parts(groups, cli, *, owned_only=False):
    for group in groups:
        if isinstance(group, dict):
            for hook in group.get("hooks", []):
                if not isinstance(hook, dict) or hook.get("type") != "command":
                    continue
                if not is_rtk_command(hook, cli):
                    continue
                matcher = group.get("matcher")
                if matcher == "Bash" or (not owned_only and matches_bash(matcher, cli)):
                    yield group, hook


def reusable_hooks(groups, cli, path):
    if not isinstance(groups, list):
        raise Conflict(f"Expected a hook list in {path}.")
    matches = []
    command = "rtk hook " + cli
    for group, hook in hook_parts(groups, cli):
        condition = hook.get("if") if cli == "claude" else None
        if condition not in (None, "", "Bash", "Bash(*)"):
            # A permission rule naming a different tool never covers a Bash call.
            rule = re.fullmatch(r"([\w-]+)(?:\(.*\))?", condition) if isinstance(condition, str) else None
            if rule and rule[1] != "Bash":
                continue
            raise Conflict(f"The '{command}' hook in {path} has a conditional if rule {condition!r}. "
                           "Remove the condition to cover every Bash call or remove the overlapping registration.")
        if hook.get("async") or (cli == "claude" and hook.get("asyncRewake")):
            raise Conflict(f"An asynchronous '{command}' hook matching Bash in {path} cannot rewrite Bash input. "
                           "Make it synchronous or remove the overlapping registration before installing.")
        matches.append((group, hook))
    return matches


def scalar_comment(container, chain):
    # Repeated parent tables can be separated by unrelated tables in the file.
    # Walk the actual TOML items: a merged table lookup loses boolean trivia.
    for key, item in container.body:
        if key is None or key.key != chain[0]:
            continue
        if len(chain) == 1:
            return item.trivia.comment
        comment = scalar_comment(item.value, chain[1:])
        if comment:
            return comment
    return ""


def configure(path, fields, cli_hook, previous, remove, plan):
    raw = content(path)
    is_toml = path.suffix == ".toml"
    parse = tomlkit.parse if is_toml else json.loads
    encoding = "utf-8-sig" if cli_hook == "claude" else "utf-8"
    doc = parse(raw.decode(encoding) if raw is not None else ("" if is_toml else "{}"))
    if not isinstance(doc, MutableMapping):
        raise Conflict(f"Expected a configuration object at {path}.")
    prior = previous.get("fields", {})
    created = {tuple(chain) for chain in previous.get("tables", [])}
    managed = {}
    changed = False
    old_file = previous.get("existed", raw is not None)
    for chain in sorted(set(tuple(k.split(".")) for k in prior) | set(fields)):
        key = ".".join(chain)
        record = prior.get(key)
        current = lookup(doc, chain)
        if record and current != record["after"]:
            if remove:
                plan.notes.append(f"KEEP user setting {path} {key}")
                continue
            raise Conflict(f"Edited setting {path} {key}. Restore {record['after']} or uninstall to keep your edit.")
        before = record["before"] if record else current
        desired = [fields[chain]] if chain in fields and not remove else before
        if not remove and chain in fields:
            managed[key] = dict(before=before, after=desired)
        if desired != current:
            plan.notes.append(f"{path}: {key} {current or '(unset)'} -> {desired or '(unset)'}")
            parent = table(doc, chain[:-1], created)
            if desired:
                parent[chain[-1]] = desired[0]
            else:
                if is_toml:
                    comment = scalar_comment(doc, chain)
                    if comment:
                        doc.add(tomlkit.comment(comment.removeprefix("#").lstrip()))
                del parent[chain[-1]]
            changed = True

    hook = previous.get("hook")
    if cli_hook:
        command = f"{RTK_EXECUTABLE} hook {cli_hook}"
        # Older manifests recorded ownership without storing the bare command.
        recorded = (hook or {}).get("command", f"rtk hook {cli_hook}")
        old_entry = {"type": "command", "command": recorded}
        chain = ("hooks", "PreToolUse")
        value = lookup(doc, chain)
        groups = value[0] if value else []
        if not isinstance(groups, list):
            raise Conflict(f"Expected a hook list in {path}.")
        matches = hook_parts(groups, cli_hook, owned_only=True) if remove else reusable_hooks(groups, cli_hook, path)
        owned_match = next(((g, h) for g, h in matches if g.get("matcher") == "Bash" and h == old_entry), None)
        if remove and hook and hook["added"]:
            if owned_match:
                group, item = owned_match
                group["hooks"].remove(item)
                if group == {"matcher": "Bash", "hooks": []}:
                    groups.remove(group)
                if not groups and hook["created_list"]:
                    del doc["hooks"]["PreToolUse"]
                changed = True
            else:
                plan.notes.append(f"KEEP changed or missing RTK hook in {path}")
        elif not remove:
            if hook and hook["added"]:
                if not owned_match:
                    raise Conflict(f"Edited RTK hook in {path}. Restore '{recorded}' or uninstall before reinstalling.")
                if recorded != command:
                    if len(matches) > 1:
                        raise Conflict(f"Multiple RTK hooks match Bash in {path}. Uninstall {cli_hook} first, "
                                       "then reinstall to keep the other registration.")
                    group, item = owned_match
                    item["command"] = command
                    hook = dict(hook, command=command)
                    plan.notes.append(f"{path}: update PreToolUse Bash command '{recorded}' to '{command}'")
                    changed = True
            elif not matches:
                parent = table(doc, chain[:-1], created)
                if not value:
                    parent["PreToolUse"] = groups
                entry = {"type": "command", "command": command}
                groups.append({"matcher": "Bash", "hooks": [entry]})
                plan.notes.append(f"{path}: register PreToolUse Bash command '{command}'")
                hook = dict(added=True, created_list=not value, command=command)
                changed = True
            elif hook is None:
                hook = dict(added=False)
    if remove:
        for chain in sorted(created, key=len, reverse=True):
            value = lookup(doc, chain)
            if value != [{}]:
                continue
            if is_toml and (value[0].as_string().strip() or value[0].trivia.comment):
                continue
            del table(doc, chain[:-1], set())[chain[-1]]
            changed = True
    if changed:
        result = tomlkit.dumps(doc).encode() if is_toml else encode(doc)
        if cli_hook == "claude" and raw and raw.startswith(BOM_UTF8):
            result = BOM_UTF8 + result
        empty = not doc and not (is_toml and result.strip())
        plan.put(path, raw, None if remove and empty and not old_file else result)
    return dict(existed=old_file, fields=managed, tables=sorted(created), hook=hook)
