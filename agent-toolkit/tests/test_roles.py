import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INSTALL = Path(__file__).resolve().parents[1] / "install.py"
CLIENTS = {"codex", "claude", "copilot", "cursor", "kimi", "gemini", "qwen", "opencode", "kilo"}


class RoleInventory(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="role inventory ")))
        self.env = dict(os.environ, HOME=str(self.home), CODEX_HOME="", COPILOT_HOME="", CLAUDE_CONFIG_DIR="")

    def inventory(self, *args):
        result = subprocess.run([str(INSTALL), "roles", *args], env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=5)
        title, header, *rows = result.stdout.splitlines()
        self.assertIn("profile files", title)
        return header.split(), {name: cells for name, *cells in map(str.split, rows)}

    def test_empty_home_is_read_only_and_needs_no_transaction_lock(self):
        caller_home = self.enterContext(tempfile.TemporaryDirectory(prefix="role inventory caller "))
        self.env["HOME"] = caller_home
        fd = os.open(self.home, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        headers, roles = self.inventory("--home", str(self.home))
        self.assertEqual(headers[0], "Role")
        self.assertEqual(set(headers[1:]), CLIENTS)
        expected = {"devbox-" + name for name in ("researcher", "architect", "coder", "reviewer", "refactorer")}
        self.assertEqual(set(roles), expected)
        self.assertEqual(list(roles.values()), [["missing"] * len(CLIENTS)] * 5)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_reports_partial_profiles_in_the_active_cli_directories(self):
        codex = self.home / "custom codex"
        claude = self.home / "custom claude"
        copilot = self.home / "custom copilot"
        self.env.update(CODEX_HOME=str(codex), CLAUDE_CONFIG_DIR=str(claude), COPILOT_HOME=str(copilot))
        for directory, name in ((codex, "devbox-architect.toml"), (claude, "devbox-coder.md"),
                                (copilot, "devbox-reviewer.agent.md"), (copilot, "devbox-researcher.md")):
            (directory / "agents").mkdir(exist_ok=True, parents=True)
            (directory / "agents" / name).touch()
        state = self.home / ".local/share/devbox-agent-toolkit"
        state.mkdir(parents=True)
        (state / "pending").write_text("interrupted installer")
        headers, rows = self.inventory("--cli", "all")
        for role, cli in (("architect", "codex"), ("coder", "claude"), ("reviewer", "copilot")):
            self.assertEqual(rows["devbox-" + role],
                             ["present" if c == cli else "missing" for c in headers[1:]])
        self.assertEqual(rows["devbox-researcher"], ["missing"] * len(CLIENTS))
        headers, both = self.inventory("--cli", "both", "--home", str(self.home))
        self.assertEqual(headers, ["Role", "codex", "claude"])
        self.assertEqual(both["devbox-coder"], ["missing", "missing"])
        headers, single = self.inventory("--cli", "copilot", "--copilot-dir", str(self.home / "empty"))
        self.assertEqual(headers, ["Role", "copilot"])
        self.assertEqual(single["devbox-reviewer"], ["missing"])
        self.assertFalse((self.home / "empty").exists())
        self.assertEqual((state / "pending").read_text(), "interrupted installer")
