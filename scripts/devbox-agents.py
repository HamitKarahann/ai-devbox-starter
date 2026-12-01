#!/usr/bin/python3 -I
"""List installed devbox agents or resume one through its shortcut."""
import os
from pathlib import Path
import shutil
import sys
from typing import NamedTuple


class Agent(NamedTuple):
    label: str
    commands: tuple[str, ...]
    args: tuple[str, ...]


AGENTS = {
    "cdxyl": Agent("Codex", ("codex",), ("resume", "--dangerously-bypass-approvals-and-sandbox", "--last")),
    "ccyl": Agent("Claude Code", ("claude",), ("--continue", "--dangerously-skip-permissions")),
    "curyl": Agent("Cursor", ("cursor-agent", "agent"), ("--continue", "--force")),
    "copilotyl": Agent("GitHub Copilot", ("copilot",), ("--continue", "--allow-all")),
    "gemyl": Agent("Gemini", ("gemini",), ("--resume", "latest", "--approval-mode", "yolo")),
    "qwenyl": Agent("Qwen Code", ("qwen",), ("--continue", "--approval-mode", "yolo")),
    "kimiyl": Agent("Kimi Code", ("kimi",), ("--continue", "--auto")),
    "ocyl": Agent("OpenCode", ("opencode",), ("--continue", "--auto")),
    "kiloyl": Agent("Kilo Code", ("kilo",), ("--continue", "--auto")),
}


def installed(agent, bin_dir):
    # Prefer the image's tested CLI when a persistent home shadows it with an older copy.
    for search_path in (str(bin_dir), os.environ.get("PATH", os.defpath)):
        for name in agent.commands:
            executable = shutil.which(name, path=search_path)
            if executable:
                return executable


def main():
    launcher = Path(sys.argv[0]).absolute()
    name = launcher.name
    if name in AGENTS:
        agent = AGENTS[name]
        executable = installed(agent, launcher.parent)
        if not executable:
            print(f"{name}: {agent.label} is not installed or on PATH", file=sys.stderr)
            return 127
        if name == "ccyl":
            os.environ["IS_SANDBOX"] = "1"
        os.execv(executable, [executable, *agent.args, *sys.argv[1:]])

    if sys.argv[1:] == ["--list-shortcuts"]:
        print(*AGENTS, sep="\n")
        return 0
    if sys.argv[1:]:
        help_requested = sys.argv[1:] in (["-h"], ["--help"])
        print("Usage: devbox-agents [--list-shortcuts]", file=sys.stdout if help_requested else sys.stderr)
        return 0 if help_requested else 2

    print(f"{'Installed agent':<16} {'CLI':<14} Resume shortcut (auto-approve)")
    print(f"{'-' * 15:<16} {'-' * 12:<14} ---------------")
    for shortcut, agent in AGENTS.items():
        executable = installed(agent, launcher.parent)
        if executable:
            print(f"{agent.label:<16} {Path(executable).name:<14} {shortcut}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
