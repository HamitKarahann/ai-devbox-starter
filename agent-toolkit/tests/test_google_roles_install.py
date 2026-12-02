import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

TOOLKIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLKIT))

from adapters import ROLES, google_roles
from storage import Conflict


class GoogleRoleInstallation(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="devbox user ")))
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"],
                    "QWEN_CODE_SYSTEM_SETTINGS_PATH": str(self.home / "system.json")}

    def tool(self, action, cli, *args, ok=True):
        run = subprocess.run([str(TOOLKIT / "install.py"), action, "--cli", cli, *args],
                             env=self.env, cwd=self.home, capture_output=True, text=True, timeout=8)
        self.assertEqual(run.returncode == 0, ok, run.stdout + run.stderr)
        return run.stdout if ok else run.stderr

    def test_native_profiles_and_guidance_are_reversible(self):
        for cli, guide_name in (("gemini", "GEMINI.md"), ("qwen", "QWEN.md")):
            with self.subTest(cli=cli):
                config = self.home / f".{cli}"
                config.mkdir()
                guide = config / guide_name
                settings = config / "settings.json"
                guide.write_text("Personal instructions.\n")
                original = b'{"model":{"name":"personal-model"}}\n'
                settings.write_bytes(original)
                self.assertIn("devbox-reviewer", self.tool("install", cli, "--dry-run"))
                self.assertEqual(set(config.iterdir()), {guide, settings})
                self.assertFalse((config / "agents").exists())

                self.tool("install", cli)
                agents = config / "agents"
                self.assertEqual({p.name for p in agents.iterdir()}, {f"devbox-{role}.md" for role in ROLES})
                for role in ROLES:
                    path = agents / f"devbox-{role}.md"
                    opening, frontmatter, body = path.read_text().split("---\n", 2)
                    description, expected_body = (TOOLKIT / "roles" / f"{role}.md").read_text().split("\n\n", 1)
                    expected = {"name": f"devbox-{role}", "description": description}
                    if cli == "gemini":
                        expected["kind"] = "local"
                    self.assertEqual(opening, "")
                    self.assertEqual(yaml.safe_load(frontmatter), expected)
                    self.assertEqual(body, "\n" + expected_body)
                workflow = config / "devbox-toolkit/workflows/feature-development.md"
                self.assertIn(str(workflow), guide.read_text())
                self.assertEqual(workflow.read_bytes(), (TOOLKIT / "workflows/feature-development.md").read_bytes())
                self.assertEqual(settings.read_bytes(), original)
                self.assertIn("No changes.", self.tool("install", cli))

                self.tool("uninstall", cli)
                self.assertEqual(guide.read_text(), "Personal instructions.\n")
                self.assertEqual(list(agents.iterdir()), [])
                self.assertEqual(settings.read_bytes(), original)

    def test_config_override_semantics_and_explicit_home(self):
        alternate = self.home / "alternate home"
        alternate.mkdir()
        for cli, variable, value, directory in (
            ("gemini", "GEMINI_CLI_HOME", "gemini data", self.home / "gemini data/.gemini"),
            ("qwen", "QWEN_HOME", "~/qwen data", self.home / "qwen data"),
        ):
            with self.subTest(cli=cli):
                self.env[variable] = value
                self.tool("install", cli)
                self.assertTrue((directory / "agents/devbox-coder.md").is_file())
                self.assertFalse((self.home / f".{cli}").exists())
                self.assertIn("present", self.tool("roles", cli, "--" + cli + "-dir", str(directory)))
                self.tool("install", cli, "--home", str(alternate))
                self.assertTrue((alternate / f".{cli}/agents/devbox-coder.md").is_file())
                self.tool("uninstall", cli)

    @unittest.skipUnless(shutil.which("node"), "Qwen dotenv bootstrap needs Node.js")
    def test_qwen_bootstraps_the_target_home_with_native_dotenv_precedence(self):
        target = self.home / "target"
        (target / ".qwen").mkdir(parents=True)
        legacy = target / ".qwen/.env"
        legacy.write_text('QWEN_HOME=ignored\nexport QWEN_HOME: "~/active profile" # final\n', encoding="utf-8-sig")
        (target / ".env").write_text("QWEN_HOME=~/fallback\n")
        self.env["QWEN_HOME"] = "~/caller"
        self.tool("install", "qwen", "--home", str(target))
        config = target / "active profile"
        self.assertTrue((config / "agents/devbox-coder.md").is_file())
        self.assertFalse((target / "fallback").exists())
        self.assertFalse((self.home / "caller").exists())
        self.assertEqual(google_roles.config_dir("qwen", target, {"QWEN_HOME": ""}), target / ".qwen")
        legacy.unlink()
        conflict = self.tool("install", "qwen", "--home", str(target), ok=False)
        self.assertIn(str(config), conflict)
        self.assertIn(str(target / "fallback"), conflict)
        self.assertFalse((target / "fallback").exists())
        self.tool("uninstall", "qwen", "--home", str(target))
        self.assertFalse((config / "agents/devbox-coder.md").exists())
        self.tool("install", "qwen", "--home", str(target))
        self.assertTrue((target / "fallback/agents/devbox-coder.md").is_file())

    def test_qwen_honors_global_context_configuration_without_rewriting_it(self):
        config = self.home / ".qwen"
        config.mkdir()
        settings = config / "settings.json"
        original = '// Custom context\n{"context":{"fileName":["instructions/WORK.markdown","TEAM.md"]}}\n'
        settings.write_text(original)
        guide = config / "instructions/WORK.markdown"
        guide.parent.mkdir()
        guide.write_text("Personal Qwen guidance.\n")
        self.tool("install", "qwen")
        self.assertIn("devbox-toolkit/workflows/feature-development.md", guide.read_text())
        self.assertEqual(settings.read_text(), original)
        self.assertFalse((config / "QWEN.md").exists())
        self.assertFalse((config / "TEAM.md").exists())

        # A system override takes precedence. Uninstall uses the recorded guide.
        system = Path(self.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"])
        system.write_text(json.dumps({"context": {"fileName": ["POLICY.md", "QWEN.md"]}}))
        self.assertIn("guidance has moved", self.tool("install", "qwen", ok=False))
        self.tool("uninstall", "qwen")
        self.assertEqual(guide.read_text(), "Personal Qwen guidance.\n")
        self.tool("install", "qwen")
        self.assertTrue((config / "QWEN.md").is_file())
        self.assertFalse((config / "POLICY.md").exists())

    def test_qwen_selects_the_instruction_file_after_data_files(self):
        config = self.home / ".qwen"
        config.mkdir()
        guide = config / "TEAM.md"
        original_guide = b"Personal Qwen guidance.\n"
        guide.write_bytes(original_guide)
        originals = {
            "profile.json": b'{"profile":"personal"}\n',
            ".env": b"PERSONAL_OPTION=1\n",
            "settings.json": b'{"context":{"fileName":["profile.json",".env","TEAM.md"]}}\n',
        }
        for name, data in originals.items():
            (config / name).write_bytes(data)

        self.tool("install", "qwen")
        for name, data in originals.items():
            self.assertEqual((config / name).read_bytes(), data, name)
        self.assertIn(b"devbox-toolkit/workflows/feature-development.md", guide.read_bytes())

        self.tool("uninstall", "qwen")
        self.assertEqual(guide.read_bytes(), original_guide)
        for name, data in originals.items():
            self.assertEqual((config / name).read_bytes(), data, name)

    def test_qwen_rejects_config_and_credentials_only_context_before_writes(self):
        config = self.home / ".qwen"
        config.mkdir()
        originals = {
            "profile.json": b'{"profile":"personal"}\n',
            ".env": b"PERSONAL_OPTION=1\n",
            ".env.production.md": b"PERSONAL_OPTION=2\n",
            "credentials.txt": b"Personal credentials\n",
        }
        for name, data in originals.items():
            (config / name).write_bytes(data)
        for names in ("profile.json", list(originals)):
            with self.subTest(names=names):
                settings = json.dumps({"context": {"fileName": names}}).encode()
                (config / "settings.json").write_bytes(settings)
                error = self.tool("install", "qwen", ok=False)
                self.assertIn("context.fileName", error)
                self.assertIn("QWEN.md", error)
                self.assertEqual({path.name: path.read_bytes() for path in config.iterdir()},
                                 originals | {"settings.json": settings})
                self.assertFalse((self.home / ".local").exists())

    def test_qwen_rejects_context_escaping_the_active_config_before_writes(self):
        config = self.home / ".qwen"
        config.mkdir()
        settings = config / "settings.json"
        settings.write_text(json.dumps({"context": {"fileName": [
            "../EXTERNAL.md", "${CONTEXT_FILE}", "agents/devbox-reviewer.md",
            "devbox-toolkit/workflows/feature-development.md", "settings.json",
        ]}}))
        self.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"] = str(config / "operator.json")
        (config / "operator.json").write_text('{"context":{"fileName":["operator.json","settings.json"]}}')
        self.assertIn("context.fileName", self.tool("install", "qwen", ok=False))
        self.assertEqual(set(config.iterdir()), {settings, config / "operator.json"})
        (config / "operator.json").unlink()
        self.assertIn("context.fileName", self.tool("install", "qwen", ok=False))
        self.assertEqual(list(config.iterdir()), [settings])
        self.assertFalse((self.home / "EXTERNAL.md").exists())

    def test_native_discovery_conflicts_preserve_existing_declarations(self):
        examples = (
            ("gemini", "personal.md", "name: devbox-coder\ndescription: My existing role"),
            ("gemini", "remote.md", "- name: devbox-coder\n  agent_card_url: https://example.test/card"),
            ("qwen", "_personal.md", "name: DEVBOX-Coder\ndescription: My existing role"),
        )
        for cli, filename, declaration in examples:
            with self.subTest(cli=cli, filename=filename):
                agents = self.home / f".{cli}/agents"
                agents.mkdir(parents=True, exist_ok=True)
                personal = agents / filename
                original = f"---\n{declaration}\n---\n\nKeep me.\n".encode("utf-8-sig")
                personal.write_bytes(original)
                self.assertIn(str(personal), self.tool("install", cli, ok=False))
                self.assertEqual(personal.read_bytes(), original)
                self.assertFalse((agents / "devbox-coder.md").exists())
                personal.unlink()

    def test_discovery_skips_gemini_disabled_and_nested_files_but_follows_qwen_symlinks(self):
        personal = self.home / "personal.md"
        data = "---\nname: devbox-coder\ndescription: Personal role\n---\nKeep me.\n"
        personal.write_text(data)
        for cli in google_roles.CLIENTS:
            agents = self.home / f".{cli}/agents"
            (agents / "nested").mkdir(parents=True)
            (agents / "nested/personal.md").write_text(data)
            (agents / "alias.md").symlink_to(personal)
        gemini = self.home / ".gemini"
        (gemini / "agents/_personal.md").write_text(data)
        google_roles.check_names("gemini", gemini, set(), self.home)
        with self.assertRaisesRegex(Conflict, "alias.md"):
            google_roles.check_names("qwen", self.home / ".qwen", {personal}, self.home)

    def test_preserves_explicit_gemini_disable_settings(self):
        config = self.home / ".gemini"
        config.mkdir()
        settings = config / "settings.json"
        for value in ({"experimental": {"enableAgents": False}},
                      {"agents": {"overrides": {"devbox-coder": {"enabled": False}}}}):
            with self.subTest(value=value):
                settings.write_text(json.dumps(value))
                self.assertIn("disabled", self.tool("install", "gemini", ok=False))
                self.assertEqual(json.loads(settings.read_text()), value)
                self.assertEqual(list(config.iterdir()), [settings])

    def test_gemini_detects_effective_system_role_settings(self):
        config = self.home / ".gemini"
        config.mkdir()
        settings = config / "settings.json"
        settings.write_text('{"experimental":{"enableAgents":false}}')
        system = self.home / "gemini-system.json"
        env = {"GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(system)}
        system.write_text('{"experimental":{"enableAgents":true}}')
        google_roles.check_names("gemini", config, set(), self.home, env=env)
        system.write_text('{"agents":{"overrides":{"devbox-reviewer":{"enabled":false}}}}')
        settings.write_text('{"agents":{"overrides":{"devbox-reviewer":{"enabled":true}}}}')
        with self.assertRaisesRegex(Conflict, "gemini-system.json"):
            google_roles.check_names("gemini", config, set(), self.home, env=env)
