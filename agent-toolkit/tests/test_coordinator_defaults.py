"""Upgrade an existing coordinator and install the same handoff across clients."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1]
CLIENTS = ("codex", "claude", "copilot", "cursor", "gemini", "qwen", "kimi", "opencode", "kilo")


class GlobalDelegation(unittest.TestCase):
    def test_upgrade_all_and_uninstall_preserves_personal_guidance(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="delegation test ")))
        state = home / ".local/share/devbox-agent-toolkit"
        env = {"HOME": str(home), "PATH": os.defpath}

        def run(*args):
            return subprocess.run([SOURCE / "install.py", *args, "--home", home],
                                  env=env, check=True, capture_output=True, text=True).stdout

        run("install", "--cli", "both")
        guide = home / ".codex/AGENTS.md"
        manifest = state / "codex.json"
        previous = json.loads(manifest.read_bytes())
        previous["guide"]["block"] = ("\n\n<!-- devbox-agent-toolkit:begin -->\nFor coordinated feature work, "
                                     "act as the coordinator.\n<!-- devbox-agent-toolkit:end -->\n")
        personal = "Use our internal style guide.\n"
        guide.write_text(personal + previous["guide"]["block"])
        manifest.write_text(json.dumps(previous))
        before = guide.read_bytes()
        run("install", "--cli", "all", "--dry-run")
        self.assertEqual(guide.read_bytes(), before)
        run("install", "--cli", "all")
        for cli in CLIENTS:
            with self.subTest(cli=cli):
                record = json.loads((state / f"{cli}.json").read_bytes())
                directory = Path(record["config"])
                if cli == "cursor":
                    rule, = [key.removeprefix("config/") for key in record["files"] if key.endswith(".mdc")]
                else:
                    rule = record["guide"]["file"]
                text = (directory / rule).read_text()
                self.assertIn("devbox-coder", text)
                self.assertIn("devbox-reviewer", text)
                self.assertIn("discussion-only", text)
                self.assertIn(str(directory / "devbox-toolkit/workflows/feature-development.md"), text)
        self.assertIn("No changes.", run("install", "--cli", "all"))
        self.assertEqual(guide.read_text().count("devbox-agent-toolkit:begin"), 1)
        run("uninstall", "--cli", "all")
        self.assertEqual(guide.read_text(), personal)
        self.assertFalse(any((state / f"{cli}.json").exists() for cli in CLIENTS))
