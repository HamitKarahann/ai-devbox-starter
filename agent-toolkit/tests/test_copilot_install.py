import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


TOOLKIT = Path(__file__).resolve().parents[1]
ROLES = ("researcher", "architect", "coder", "reviewer", "refactorer")


class CopilotInstallation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="devbox user ")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.config = self.home / ".copilot"
        self.env = dict(os.environ, HOME=str(self.home))
        for key in ("COPILOT_HOME", "COPILOT_SKILLS_DIRS", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "COPILOT_SKILLS_DIRS"):
            self.env.pop(key, None)

    def tool(self, action, cli, *args, ok=True):
        run = subprocess.run([str(TOOLKIT / "install.py"), action, "--cli", cli, *args],
                             env=self.env, capture_output=True, text=True)
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode == 0, ok, output)
        return output

    def test_personal_profiles_guidance_and_uninstall(self):
        self.config.mkdir()
        guidance = self.config / "copilot-instructions.md"
        guidance.write_text("My existing Copilot instructions.\n")
        settings = self.config / "settings.json"
        settings.write_text('{"model":"personal-model"}\n')
        self.assertIn("devbox-reviewer", self.tool("install", "copilot", "--dry-run"))
        self.assertEqual(set(self.config.iterdir()), {guidance, settings})
        self.assertFalse((self.home / ".local").exists())
        self.tool("install", "copilot")
        for role in ROLES:
            with self.subTest(role=role):
                name = "devbox-" + role
                profile = self.config / "agents" / f"{name}.agent.md"
                opening, front, body = profile.read_text().split("---\n", 2)
                self.assertEqual(opening, "")
                metadata = yaml.safe_load(front)
                description, source_body = (TOOLKIT / "roles" / f"{role}.md").read_text().split("\n\n", 1)
                self.assertEqual(metadata["name"], name)
                self.assertEqual(metadata["description"], description)
                self.assertIs(metadata["include-custom-instructions"], True)
                self.assertNotIn("model", metadata)
                self.assertNotIn("modelPolicy", metadata)
                self.assertEqual(body.lstrip("\n"), source_body)
        workflow = self.config / "devbox-toolkit/workflows/feature-development.md"
        self.assertIn(str(workflow), guidance.read_text())
        self.assertEqual(workflow.read_bytes(), (TOOLKIT / "workflows/feature-development.md").read_bytes())
        for skill in ("agent-council", "devbox-context-budget"):
            relative = Path(skill) / "SKILL.md"
            installed = [root / relative for root in (self.config / "skills", self.home / ".agents/skills")
                         if (root / relative).is_file()]
            self.assertEqual([path.read_bytes() for path in installed],
                             [(TOOLKIT / "skills" / relative).read_bytes()])
        self.assertEqual(json.loads(settings.read_text())["model"], "personal-model")
        self.assertIn("No changes.", self.tool("install", "copilot"))

        reviewer = self.config / "agents/devbox-reviewer.agent.md"
        reviewer.write_text(reviewer.read_text() + "\nMy review policy.\n")
        guidance.write_text(guidance.read_text() + "Another personal instruction.\n")
        self.assertIn(str(reviewer), self.tool("install", "copilot", ok=False))
        self.assertIn(str(reviewer), self.tool("uninstall", "copilot"))
        self.assertTrue(reviewer.read_text().endswith("My review policy.\n"))
        self.assertFalse((self.config / "agents/devbox-coder.agent.md").exists())
        self.assertEqual(guidance.read_text(), "My existing Copilot instructions.\nAnother personal instruction.\n")
        self.assertEqual(json.loads(settings.read_text()), {"model": "personal-model"})

    def test_legacy_both_can_be_extended_to_all(self):
        self.tool("install", "both")
        codex = self.home / ".codex/agents/devbox-coder.toml"
        claude = self.home / ".claude/agents/devbox-coder.md"
        original = {path: path.read_bytes() for path in (codex, claude)}
        copilot = self.config / "agents/devbox-coder.agent.md"
        self.assertFalse(copilot.exists())
        self.tool("install", "all")
        self.assertTrue(copilot.is_file())
        self.assertIn("No changes.", self.tool("install", "all"))
        self.tool("uninstall", "copilot")
        self.assertFalse(copilot.exists())
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertTrue((self.home / ".agents/skills/agent-council/SKILL.md").is_file())

    def test_existing_agent_ids_and_names_are_protected(self):
        agents = self.config / "agents"
        agents.mkdir(parents=True)
        for filename, declared, encoding in (("devbox-coder.md", "custom", "utf-8"),
                                             ("devbox-coder.agent.md", "custom", "utf-8"),
                                             ("my-helper.agent.md", "devbox-coder", "utf-8"),
                                             ("my-helper.agent.md", "devbox-coder", "utf-8-sig")):
            with self.subTest(filename=filename, declared=declared, encoding=encoding):
                original = f"---\nname: {declared}\ndescription: Personal helper\n---\nKeep this profile.\n".encode(encoding)
                existing = agents / filename
                existing.write_bytes(original)
                failure = self.tool("install", "all", ok=False)
                self.assertIn(str(existing), failure)
                self.assertEqual(existing.read_bytes(), original)
                self.assertFalse((self.home / ".codex/agents").exists())
                existing.unlink()

    def test_preserves_unmanaged_shared_personal_skill(self):
        root = self.home / ".agents/skills"
        personal = "---\nname: agent-council\ndescription: My own council\n---\nKeep this.\n"
        for folder, encoding in (("personal", "utf-8"), ("collection/child/personal", "utf-8"),
                                 ("personal", "utf-8-sig")):
            with self.subTest(folder=folder, encoding=encoding):
                skill = root / folder / "SKILL.md"
                skill.parent.mkdir(parents=True, exist_ok=True)
                raw = personal.encode(encoding)
                skill.write_bytes(raw)
                self.assertIn(str(skill), self.tool("install", "copilot", ok=False))
                self.assertEqual(skill.read_bytes(), raw)
                self.assertFalse(self.config.exists())
                skill.unlink()

    def test_custom_registered_skill_directories_are_checked_before_writes(self):
        self.config.mkdir()
        settings = self.config / "settings.json"
        root = self.home / "my skill collection"
        skill = root / "personal/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: agent-council\ndescription: My personal workflow\n---\nMy council.\n")
        for source in ("settings", "environment"):
            with self.subTest(source=source):
                if source == "settings":
                    settings.write_text(json.dumps({"skillDirectories": [str(root)]}))
                else:
                    settings.write_text('{"model":"personal"}\n')
                    self.env["COPILOT_SKILLS_DIRS"] = f"{self.home / 'other skills'},{root}"
                before = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
                self.assertIn(str(skill), self.tool("install", "copilot", ok=False))
                self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})

    def test_update_can_pin_just_one_role(self):
        models = self.home / "model settings"
        profile = models / "copilot/models.toml"
        profile.parent.mkdir(parents=True)
        profile.write_text("\n".join(f"{role} = {{}}" for role in ROLES) + "\n")
        self.tool("install", "copilot", "--models-dir", str(models))
        agents = self.config / "agents"
        previous = {path: path.read_bytes() for path in agents.iterdir()}
        profile.write_text(profile.read_text().replace("reviewer = {}", 'reviewer = { model = "custom-model" }'))
        self.tool("install", "copilot", "--models-dir", str(models))
        changed = [path for path in previous if path.read_bytes() != previous[path]]
        self.assertEqual(changed, [agents / "devbox-reviewer.agent.md"])
        front = changed[0].read_text().split("---\n", 2)[1]
        metadata = yaml.safe_load(front)
        self.assertEqual(metadata["model"], "custom-model")
        self.assertEqual(metadata["modelPolicy"], "required")
        self.assertIn("No changes.", self.tool("install", "copilot", "--models-dir", str(models)))

    def test_copilot_home_switch_and_directory_flag(self):
        old = self.home / "Copilot profile one"
        new = self.home / "Copilot profile two"
        self.env["COPILOT_HOME"] = str(old)
        self.tool("install", "copilot")
        role = Path("agents/devbox-architect.agent.md")
        self.assertTrue((old / role).is_file())
        self.assertFalse(self.config.exists())
        self.env["COPILOT_HOME"] = str(new)
        failure = self.tool("install", "copilot", "--dry-run", ok=False)
        for path in (old, new):
            self.assertIn(str(path), failure)
        self.tool("uninstall", "copilot", "--copilot-dir", str(old))
        self.assertFalse((old / role).exists())
        self.tool("install", "copilot")
        self.assertTrue((new / role).is_file())
