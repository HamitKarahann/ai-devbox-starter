import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "devbox-agents.py"
COMMANDS = {
    "cdxyl": ("codex", "resume", "--dangerously-bypass-approvals-and-sandbox", "--last"),
    "ccyl": ("claude", "--continue", "--dangerously-skip-permissions"),
    "curyl": ("cursor-agent", "--continue", "--force"),
    "copilotyl": ("copilot", "--continue", "--allow-all"),
    "gemyl": ("gemini", "--resume", "latest", "--approval-mode", "yolo"),
    "qwenyl": ("qwen", "--continue", "--approval-mode", "yolo"),
    "kimiyl": ("kimi", "--continue", "--auto"),
    "ocyl": ("opencode", "--continue", "--auto"),
    "kiloyl": ("kilo", "--continue", "--auto"),
}
RECORD_CALL = """#!/usr/bin/python3
import json
import os
from pathlib import Path
import sys

Path(os.environ["HOME"], "cli-called").touch()
print(json.dumps({
    "binary": str(Path(__file__).absolute()),
    "args": sys.argv[1:],
    "cwd": os.getcwd(),
    "stdin": sys.stdin.read(),
    "sandbox": os.environ.get("IS_SANDBOX"),
}))
sys.exit(17)
"""


class AgentShortcuts(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="devbox shortcuts ")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.bin = self.root / "image bin"
        self.user_bin = self.root / "user bin"
        self.project = self.root / "working directory"
        for directory in (self.bin, self.user_bin, self.project):
            directory.mkdir()
        program = self.bin / "devbox-agents"
        shutil.copyfile(SOURCE, program)
        program.chmod(0o755)
        for alias in COMMANDS:
            (self.bin / alias).symlink_to(program.name)
        self.env = {"HOME": str(self.root), "PATH": str(self.user_bin)}

    def install_cli(self, name, directory):
        binary = directory / name
        binary.write_text(RECORD_CALL)
        binary.chmod(0o755)
        return binary

    def invoke(self, command, *args, stdin=""):
        return subprocess.run(
            [self.bin / command, *args], cwd=self.project, env=self.env, input=stdin,
            text=True, capture_output=True, timeout=5,
        )

    def test_all_shortcuts_forward_the_terminal_session(self):
        extra = ["--label", "two words", "", "*.md", "a; b"]
        stdin = "first line\nsecond line\n"
        for alias, (executable, *options) in COMMANDS.items():
            with self.subTest(alias=alias):
                binary = self.install_cli(executable, self.bin)
                result = self.invoke(alias, *extra, stdin=stdin)
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(json.loads(result.stdout), {
                    "binary": str(binary), "args": options + extra,
                    "cwd": str(self.project), "stdin": stdin,
                    "sandbox": "1" if alias == "ccyl" else None,
                })

    def test_claude_sets_its_own_value_and_other_launchers_keep_callers_value(self):
        self.env["IS_SANDBOX"] = "caller-value"
        for alias, expected in (("ccyl", "1"), ("cdxyl", "caller-value")):
            with self.subTest(alias=alias):
                self.install_cli(COMMANDS[alias][0], self.user_bin)
                result = self.invoke(alias)
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(json.loads(result.stdout)["sandbox"], expected)

    def test_prefers_cli_beside_invoked_shortcut_over_path(self):
        self.install_cli("codex", self.user_bin)
        packaged = self.install_cli("codex", self.bin)
        result = self.invoke("cdxyl")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(json.loads(result.stdout)["binary"], str(packaged))

    def test_cursor_falls_back_to_agent(self):
        fallback = self.install_cli("agent", self.user_bin)
        result = self.invoke("curyl", "with spaces")
        self.assertEqual(result.returncode, 17, result.stderr)
        call = json.loads(result.stdout)
        self.assertEqual(call["binary"], str(fallback))
        self.assertEqual(call["args"], ["--continue", "--force", "with spaces"])

    def test_table_discovers_only_installed_agents_without_running_them(self):
        self.install_cli("claude", self.bin)
        self.install_cli("agent", self.user_bin)
        (self.user_bin / "qwen").touch(mode=0o644)
        table = self.invoke("devbox-agents")
        self.assertEqual(table.returncode, 0, table.stderr)
        for alias in COMMANDS:
            with self.subTest(alias=alias):
                rows = [row for row in table.stdout.splitlines() if re.search(rf"\b{alias}\b", row)]
                if alias in ("ccyl", "curyl"):
                    self.assertEqual(len(rows), 1, table.stdout)
                    cli = "claude" if alias == "ccyl" else "agent"
                    self.assertRegex(rows[0], rf"\b{cli}\b")
                else:
                    self.assertEqual(rows, [])
        self.assertFalse((self.root / "cli-called").exists())

    def test_shortcut_inventory_includes_each_alias_once_without_installed_agents(self):
        result = self.invoke("devbox-agents", "--list-shortcuts")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.split(), COMMANDS.keys())

    def test_missing_agent_reports_an_error(self):
        result = self.invoke("kimiyl")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kimi", result.stderr)

    @unittest.skipUnless(Path("/usr/local/libexec/devbox/agent-banner.sh").is_file(),
                         "requires the devbox system shell hook")
    def test_installed_banner_runs_after_user_rc_and_only_on_the_first_prompt(self):
        hooks = (
            ("bash", "PROMPT_COMMAND=devbox_test_user_hook"),
            ("bash", "PROMPT_COMMAND=(devbox_test_user_hook)"),
            ("/bin/bash", "PROMPT_COMMAND=(devbox_test_user_hook)"),
            ("zsh", "precmd_functions+=(devbox_test_user_hook)"),
        )
        for shell, hook in hooks:
            with self.subTest(shell=shell, hook=hook):
                (self.root / f".{Path(shell).name}rc").write_text(
                    "printf '%s\\n' DEVBOX_USER_RC_READY\n"
                    "PS1='DEVBOX_PROMPT> '\n"
                    "devbox_test_user_hook() { printf '%s\\n' DEVBOX_USER_HOOK; }\n"
                    f"{hook}\n"
                )
                result = subprocess.run(
                    ["/usr/bin/script", "--quiet", "--return", "--echo", "never",
                     "--command", f"exec {shell} -i", "/dev/null"],
                    env={"HOME": str(self.root), "SHELL": "/bin/sh", "TERM": "dumb",
                         "PATH": "/usr/local/bin:/usr/bin:/bin"},
                    cwd=self.project, input=":\nexit\n", text=True, capture_output=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                output = result.stdout
                self.assertEqual(output.count("Installed agent"), 1, output)
                self.assertEqual(output.count("DEVBOX_USER_HOOK"), 2, output)
                self.assertEqual(output.count("DEVBOX_USER_RC_READY"), 1, output)
                if shell != "/bin/bash":
                    self.assertLess(output.index("DEVBOX_USER_RC_READY"), output.index("Installed agent"))
                self.assertLess(output.index("cdxyl"), output.index("DEVBOX_PROMPT>"))


if __name__ == "__main__":
    unittest.main()
