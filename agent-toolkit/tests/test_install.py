from codecs import BOM_UTF8
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import tomllib
import unittest

import tomlkit
import yaml

TOOL = Path(__file__).resolve().parents[1]
INSTALL = TOOL / "install.py"


class Installation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="toolkit with spaces ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.caller_home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="toolkit caller ")))
        self.codex = self.home / ".codex"
        self.claude = self.home / ".claude"
        self.codex.mkdir()
        self.claude.mkdir()

    def run_tool(self, *args, ok=True, explicit_home=True, overrides=None, credentials=None):
        # Keep interpreter startup writes outside the installer target when possible.
        caller = self.caller_home if explicit_home else self.home
        env = dict(os.environ, HOME=str(caller), CODEX_HOME="", CLAUDE_CONFIG_DIR="")
        env.update(overrides or {})
        argv = [str(INSTALL), *args]
        if explicit_home:
            argv.extend(["--home", str(self.home)])
        p = subprocess.run(argv, capture_output=True, text=True, env=env, **(credentials or {}))
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def tree(self):
        return {p.relative_to(self.home): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.home.rglob("*")}

    def test_preview_repeat_and_uninstall(self):
        cf = self.codex / "config.toml"
        cf.write_text('# personal\nmodel = "original"\n[agents]\nmax_threads = 2\n[custom]\nx = 1\n')
        guide = self.codex / "AGENTS.md"
        guide.write_text("My instructions\n")
        existing = {"matcher": "Bash", "hooks": [{"type": "command", "command": "personal-hook"}]}
        settings = self.claude / "settings.json"
        settings.write_text(json.dumps({"theme": "dark", "hooks": {"PreToolUse": [existing]}}))
        before = self.tree()
        self.run_tool("install", "--dry-run")
        self.assertEqual(before, self.tree())
        self.run_tool("install")
        current = self.tree()
        self.run_tool("install")
        self.assertEqual(current, self.tree())
        codex = tomllib.loads(cf.read_text())
        self.assertEqual((codex["agents"]["max_threads"], codex["model"]), (5, "gpt-6.2-astra"))
        self.assertIn("# personal", cf.read_text())
        for role in ("researcher", "architect", "coder", "reviewer", "refactorer"):
            name = f"devbox-{role}"
            c = tomllib.loads((self.codex / f"agents/{name}.toml").read_text())
            front, body = (self.claude / f"agents/{name}.md").read_text()[4:].split("---\n\n", 1)
            a = yaml.safe_load(front)
            self.assertEqual(set(a), {"name", "description", "model"})
            self.assertEqual(set(c), {"name", "description", "model", "model_reasoning_effort", "developer_instructions"})
            self.assertEqual((c["name"], a["name"], c["developer_instructions"]), (name, name, body))
        for root in (self.claude/"skills", self.home/".agents/skills"):
            self.assertEqual({p.name for p in root.iterdir()}, {"devbox-context-budget", "agent-council"})
            self.assertEqual((root / "agent-council/SKILL.md").read_bytes(),
                             (TOOL / "skills/agent-council/SKILL.md").read_bytes())
        cfg = json.loads(settings.read_text())
        self.assertEqual(cfg["env"]["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"], "5")
        self.assertEqual(cfg["hooks"]["PreToolUse"][0], existing)
        cfg["env"]["MY_VARIABLE"] = "keep"
        settings.write_text(json.dumps(cfg))
        guide.write_text(guide.read_text() + "Later instruction.\n")
        self.run_tool("uninstall")
        self.assertEqual(tomllib.loads(cf.read_text()), tomllib.loads(before[cf.relative_to(self.home)][1].decode()))
        self.assertEqual(guide.read_text(), "My instructions\nLater instruction.\n")
        self.assertEqual(json.loads(settings.read_text()), {"theme": "dark", "hooks": {"PreToolUse": [existing]}, "env": {"MY_VARIABLE": "keep"}})
        self.assertFalse((self.codex / "hooks.json").exists())

    def test_council_install_preserves_existing_personal_commands_and_skills(self):
        command = self.claude / "commands/agent-council.md"
        skill = self.codex / "skills/custom-agent-discussion/SKILL.md"
        for path in (command, skill):
            with self.subTest(path=path):
                path.parent.mkdir(parents=True)
                path.write_text("---\nname: agent-council\ndescription: Personal council\n---\nMy workflow.\n")
                before = self.tree()
                self.assertIn(str(path), self.run_tool("install", "--cli", "both", ok=False))
                self.assertEqual(before, self.tree())
                path.unlink()

    def test_claude_settings_keep_utf8_bom_across_install_and_uninstall(self):
        path = self.claude / "settings.json"
        personal = {"language": "Türkçe", "env": {"PERSONAL": "ilk"}}
        original = json.dumps(personal, ensure_ascii=False).encode("utf-8-sig")
        path.write_bytes(original)
        self.run_tool("install", "--cli", "claude", "--dry-run")
        self.assertEqual(path.read_bytes(), original)
        self.run_tool("install", "--cli", "claude")
        installed = path.read_bytes()
        self.assertTrue(installed.startswith(BOM_UTF8))
        settings = json.loads(installed)
        self.assertEqual(settings["language"], personal["language"])
        self.assertIn("model", settings)
        self.assertIn("No changes.", self.run_tool("install", "--cli", "claude"))
        self.assertEqual(path.read_bytes(), installed)
        settings["env"]["PERSONAL"] = "güncel"
        path.write_bytes(json.dumps(settings, ensure_ascii=False).encode("utf-8-sig"))
        self.run_tool("uninstall", "--cli", "claude")
        self.assertTrue(path.read_bytes().startswith(BOM_UTF8))
        self.assertEqual(json.loads(path.read_bytes()), {"language": "Türkçe", "env": {"PERSONAL": "güncel"}})

    def test_name_conflict_and_edited_files(self):
        folder = self.claude / "agents/personal"
        folder.mkdir(parents=True)
        other = folder / "alias.md"
        other.write_text("---\nname: devbox-coder\ndescription: Custom\n---\nMine")
        before = self.tree()
        self.assertIn("Rename", self.run_tool("install", ok=False))
        self.assertEqual(before, self.tree())
        other.write_text(other.read_text().replace("devbox-coder", "personal-coder"))
        self.run_tool("install")
        coder = self.codex / "agents/devbox-coder.toml"
        coder.write_text(coder.read_text() + "# personal\n")
        self.assertIn("Edited generated", self.run_tool("install", ok=False))
        self.assertIn("KEEP", self.run_tool("uninstall"))
        self.assertTrue(coder.read_text().endswith("# personal\n"))
        self.assertTrue(other.exists())
        self.assertFalse((self.codex / "agents/devbox-reviewer.toml").exists())

    def test_referenced_codex_role_names_and_target_home(self):
        config = self.home / "alternate Codex"
        config.mkdir()
        toml = config / "config.toml"
        source = self.home / "personal roles" / "outside file.toml"
        source.parent.mkdir()
        common = 'description = "Personal"\ndeveloper_instructions = "Keep these instructions."\n'
        source.write_text('name = "  devbox-coder  "\n' + common)
        args = ("--codex-dir", str(config))
        for ref in ("../personal roles/outside file.toml", str(source), "~/personal roles/outside file.toml"):
            with self.subTest(ref=ref):
                toml.write_text(tomlkit.dumps({"agents": {"helper": {"config_file": ref}}}))
                before = self.tree()
                failure = self.run_tool("install", *args, ok=False)
                self.assertIn("devbox-coder", failure)
                self.assertIn(source.name, failure)
                self.assertEqual(before, self.tree())

        original = {"agents": {"devbox-coder": {"config_file": str(source)},
                               "old-helper": {"config_file": "missing.toml"}}}
        toml.write_text(tomlkit.dumps(original))
        for name_line in ("", 'name = "  "\n'):
            with self.subTest(name_line=name_line):
                source.write_text(name_line + common)
                before = self.tree()
                self.assertIn("devbox-coder", self.run_tool("install", *args, ok=False))
                self.assertEqual(before, self.tree())
        # An explicit name replaces the table key. Both it and the generated
        # devbox-coder remain available in this layout.
        source.write_text('name = "personal-agent"\n' + common)
        self.run_tool("install", "--cli", "codex", *args)
        self.assertTrue((config / "agents/devbox-coder.toml").is_file())
        self.run_tool("uninstall", "--cli", "codex")
        self.assertEqual(tomllib.loads(toml.read_text()), original)
        self.assertEqual(source.read_text(), 'name = "personal-agent"\n' + common)

    def test_selection_overrides_and_existing_hook(self):
        target = self.home / "alternate config"
        target.mkdir()
        path = target / "settings.json"
        original = {"hooks": {"PreToolUse": [{"matcher":"Bash", "hooks":[{"type":"command","command":"rtk hook claude"}]}]}}
        path.write_text(json.dumps(original))
        self.run_tool("install", "--cli", "claude", "--claude-dir", str(target))
        self.assertFalse(list(self.codex.iterdir()))
        self.assertFalse((self.home / ".agents").exists())
        cfg = json.loads(path.read_text())
        self.assertEqual(original["hooks"], cfg["hooks"])
        cfg["model"] = "personal"
        path.write_text(json.dumps(cfg))
        self.assertIn("Edited setting", self.run_tool("install", "--cli", "claude", ok=False))
        self.run_tool("uninstall", "--cli", "claude")
        self.assertEqual(json.loads(path.read_text()), dict(original, model="personal"))

    def test_changed_environment_directory_conflicts_with_recorded_target(self):
        for cli, variable in (("codex", "CODEX_HOME"), ("claude", "CLAUDE_CONFIG_DIR")):
            with self.subTest(cli=cli):
                old = self.home / f"{cli} user's config"
                new = self.home / f"{cli} new config"
                args = ("--cli", cli)
                env = {variable: str(new)}
                self.run_tool("install", *args, explicit_home=False, overrides={variable: str(old)})
                before = self.tree()
                for extra in ([], ["--dry-run"]):
                    message = self.run_tool("install", *args, *extra, explicit_home=False, overrides=env, ok=False)
                    self.assertIn(str(new), message)
                    self.assertIn(str(old), message)
                    self.assertEqual(before, self.tree())
                self.run_tool("install", *args, f"--{cli}-dir", str(old), explicit_home=False, overrides=env)
                self.run_tool("install", *args, overrides=env)
                self.assertEqual(before, self.tree())
                command = shlex.split(message.split("first run ", 1)[1])
                self.assertEqual(command[0], "devbox-toolkit")
                self.run_tool(*command[1:], explicit_home=False, overrides=env)
                self.assertFalse((old / "devbox-toolkit/workflows/feature-development.md").exists())
                self.run_tool("install", *args, explicit_home=False, overrides=env)
                self.assertTrue((new / "devbox-toolkit/workflows/feature-development.md").is_file())
                self.run_tool("uninstall", *args, explicit_home=False)

    def test_codex_skill_name_conflicts_in_both_personal_roots(self):
        config = self.home / "alternate Codex"
        for root in (self.home / ".agents/skills", config / "skills"):
            with self.subTest(root=root):
                container = root / "collection"
                container.mkdir(parents=True)
                (container / "SKILL.md").write_text("---\nname: collection\ndescription: Personal\n---\n")
                skill = self.home / "external skill" / "SKILL.md"
                skill.parent.mkdir(exist_ok=True)
                alias = container / "alias"
                alias.symlink_to(skill.parent)
                for name in ("devbox-context-budget", "|\n  devbox-context-budget", '"  devbox-context-budget  "'):
                    with self.subTest(name=name):
                        skill.write_text(f"---\nname: {name}\ndescription: Personal\n---\n")
                        before = self.tree()
                        message = self.run_tool("install", "--cli", "codex", "--codex-dir", str(config), ok=False)
                        self.assertIn(str(alias / "SKILL.md"), message)
                        self.assertEqual(before, self.tree())
                alias.unlink()

    def test_codex_owned_skill_seen_through_directory_alias(self):
        self.run_tool("install", "--cli", "codex")
        owned = self.home / ".agents/skills/devbox-context-budget"
        (self.codex / "skills").symlink_to(owned)
        before = self.tree()
        self.run_tool("install", "--cli", "codex")
        self.assertEqual(before, self.tree())
        self.run_tool("uninstall", "--cli", "codex")
        self.assertTrue((self.codex / "skills").is_symlink())

    def test_claude_personal_command_name_conflicts(self):
        config = self.home / "alternate Claude"
        commands = config / "commands"
        for relative in ("devbox-context-budget.md", "devbox-context-budget/SKILL.md", "devbox-context-budget/skill.md"):
            with self.subTest(relative=relative):
                path = commands / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("---\nname: another-name\n---\nUser command.\n")
                before = self.tree()
                self.assertIn(str(path), self.run_tool("install", "--claude-dir", str(config), ok=False))
                self.assertEqual(before, self.tree())
                path.unlink()

        alias = config / "skills/personal-tool/SKILL.md"
        alias.parent.mkdir(parents=True)
        alias.write_text("---\nname: devbox-context-budget\ndescription: Personal alias\n---\n")
        before = self.tree()
        self.assertIn(str(alias), self.run_tool("install", "--claude-dir", str(config), ok=False))
        self.assertEqual(before, self.tree())
        alias.unlink()

        independent = [commands / "personal/devbox-context-budget.md", commands / "devbox-context-budget/helper.md"]
        for path in independent:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("---\nname: devbox-context-budget\n---\nPersonal command.\n")
        self.run_tool("install", "--cli", "claude", "--claude-dir", str(config))
        self.assertTrue((config / "skills/devbox-context-budget/SKILL.md").is_file())
        self.run_tool("uninstall", "--cli", "claude")
        for path in independent:
            self.assertEqual(path.read_text(), "---\nname: devbox-context-budget\n---\nPersonal command.\n")

    def test_codex_discovery_skips_inaccessible_skills(self):
        self.caller_home = self.home
        credentials = {}
        if os.geteuid() == 0:
            credentials = dict(user=65534, group=65534, extra_groups=[])
            for path in (self.home, self.codex):
                os.chown(path, 65534, 65534)
        root = self.codex / "skills"
        private_dir = root / "vendor/private"
        private_file = root / "personal/SKILL.md"
        visible = root / "collection/visible/SKILL.md"
        for path in (private_dir / "SKILL.md", private_file, visible):
            path.parent.mkdir(parents=True)
            path.write_text("---\nname: devbox-context-budget\ndescription: Personal\n---\n")
        private_dir.chmod(0)
        private_file.chmod(0)
        self.addCleanup(private_dir.chmod, 0o700)
        self.addCleanup(private_file.chmod, 0o600)
        args = ("install", "--cli", "codex")
        self.assertIn(str(visible), self.run_tool(*args, credentials=credentials, ok=False))
        visible.unlink()
        self.run_tool(*args, credentials=credentials)
        target = self.home / ".agents/skills/devbox-context-budget/SKILL.md"
        target.chmod(0)
        self.assertIn(str(target), self.run_tool(*args, credentials=credentials, ok=False))
        target.chmod(0o600)
        self.run_tool("uninstall", "--cli", "codex", credentials=credentials)

    def test_pinned_models_and_symlink_conflict(self):
        (self.codex / "models_cache.json").write_text('{"models":[]}')
        self.assertIn("absent", self.run_tool("install", "--cli", "codex", ok=False))
        settings = self.home / "outside"
        settings.write_text("untouched")
        (self.claude / "settings.json").symlink_to(settings)
        self.assertIn("Symlink", self.run_tool("install", "--cli", "claude", ok=False))
        self.assertEqual(settings.read_text(), "untouched")

    def test_empty_override_and_toml_comments(self):
        override = self.codex / "AGENTS.override.md"
        override.write_text(" \n")
        guidance = self.codex / "AGENTS.md"
        guidance.write_text("Personal guidance.\n")
        self.run_tool("install", "--cli", "codex")
        self.assertIn("feature-development.md", guidance.read_text())
        self.assertEqual(override.read_text(), " \n")
        config = self.codex / "config.toml"
        config.write_text("# global note\n" + config.read_text()
                          .replace("[agents]", "[agents] # table note\n# inside")
                          .replace("= true", "= true # field note"))
        self.run_tool("uninstall", "--cli", "codex")
        for note in ("global note", "table note", "inside", "field note"):
            self.assertIn(note, config.read_text())
        self.assertEqual(tomllib.loads(config.read_text()), {"agents": {}})
        self.assertEqual(guidance.read_text(), "Personal guidance.\n")
        self.assertEqual(override.read_text(), " \n")
        config.unlink()
        self.run_tool("install", "--cli", "codex")
        self.run_tool("uninstall", "--cli", "codex")
        self.assertFalse(config.exists())

    def test_rtk_hook_rewrite_and_failure(self):
        if not os.access("/usr/bin/rtk", os.X_OK):
            self.skipTest("requires RTK OSS")
        local_bin = self.home / "project bin"
        local_bin.mkdir()
        (local_bin / "rtk").symlink_to("/usr/bin/false")
        env = dict(os.environ, HOME=str(self.home), PATH=f"{local_bin}:{os.defpath}")
        self.assertEqual(shutil.which("rtk", path=env["PATH"]), str(local_bin / "rtk"))
        self.run_tool("install", overrides={"PATH": env["PATH"]})
        for cli, path in (("codex", self.codex / "hooks.json"), ("claude", self.claude / "settings.json")):
            hook, = json.loads(path.read_text())["hooks"]["PreToolUse"][0]["hooks"]
            self.assertEqual(hook, {"type": "command", "command": f"/usr/bin/rtk hook {cli}"})
            payload = {"tool_name":"Bash", "tool_input":{"command":"git status"}, "permission_mode":"default",
                       "hook_event_name":"PreToolUse", "cwd":str(self.home)}
            p = subprocess.run(["/bin/sh", "-c", hook["command"]], input=json.dumps(payload), text=True,
                               capture_output=True, env=env, cwd=self.home, check=True)
            self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["updatedInput"]["command"], "rtk git status")
        for prefix in ([], ["/usr/bin/rtk"], ["/usr/bin/rtk", "proxy"]):
            p = subprocess.run(prefix + ["git", "show", "missing-toolkit-ref"], cwd=self.home,
                               env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 128)
            self.assertIn("git", (p.stdout + p.stderr).lower())

    def test_existing_managed_bare_hook_supports_direct_uninstall_and_update(self):
        for update in (False, True):
            with self.subTest(update=update):
                self.run_tool("install")
                for cli, path in (("codex", self.codex / "hooks.json"), ("claude", self.claude / "settings.json")):
                    doc = json.loads(path.read_text())
                    group, = doc["hooks"]["PreToolUse"]
                    group["hooks"][0]["command"] = f"rtk hook {cli}"
                    group["hooks"].insert(0, {"type": "command", "command": "personal-hook"})
                    path.write_text(json.dumps(doc))
                    manifest = self.home / ".local/share/devbox-agent-toolkit" / (cli + ".json")
                    state = json.loads(manifest.read_text())
                    state["settings"][path.name]["hook"] = {"added": True, "created_list": True}
                    manifest.write_text(json.dumps(state))
                if update:
                    before = self.tree()
                    preview = self.run_tool("install", "--dry-run")
                    self.assertIn("/usr/bin/rtk hook codex", preview)
                    self.assertIn("/usr/bin/rtk hook claude", preview)
                    self.assertEqual(before, self.tree())
                    self.run_tool("install")
                    for cli, path in (("codex", self.codex / "hooks.json"), ("claude", self.claude / "settings.json")):
                        group, = json.loads(path.read_text())["hooks"]["PreToolUse"]
                        self.assertEqual([h["command"] for h in group["hooks"]],
                                         ["personal-hook", f"/usr/bin/rtk hook {cli}"])
                    installed = self.tree()
                    self.run_tool("install")
                    self.assertEqual(installed, self.tree())
                self.run_tool("uninstall")
                for path in (self.codex / "hooks.json", self.claude / "settings.json"):
                    group, = json.loads(path.read_text())["hooks"]["PreToolUse"]
                    self.assertEqual(group["hooks"], [{"type": "command", "command": "personal-hook"}])
                    path.unlink()

    def test_uninstall_with_interleaved_agents_and_new_override(self):
        config = self.codex / "config.toml"
        original = ('[agents.foo]\ndescription = "first"\n'
                    '[mcp_servers.example]\ncommand = "example"\n'
                    '[agents.bar]\ndescription = "second"\n')
        config.write_text(original)
        self.run_tool("install", "--cli", "codex")
        config.write_text(config.read_text().replace("enabled = true", "enabled = true # my comment"))
        personal = self.home / "personal guidance"
        personal.write_text("Personal instructions.")
        override = self.codex / "AGENTS.override.md"
        override.symlink_to(personal)
        self.run_tool("uninstall", "--cli", "codex")
        self.assertEqual(tomllib.loads(config.read_text()), tomllib.loads(original))
        self.assertIn("# my comment", config.read_text())
        self.assertTrue(override.is_symlink())
        self.assertEqual(personal.read_text(), "Personal instructions.")
        self.assertFalse((self.codex / "AGENTS.md").exists())

    def test_existing_inline_codex_hook(self):
        config = self.codex / "config.toml"
        for matcher in ('"Bash"', '"^Bash$"', '"*"', None):
            with self.subTest(matcher=matcher):
                command = "/usr/bin/rtk hook codex" if matcher == '"^Bash$"' else "rtk hook codex"
                original = ('[[hooks.PreToolUse]]\n' + (f"matcher={matcher}\n" if matcher else "") +
                            f'hooks=[{{ type="command", command="{command}" }}]\n')
                config.write_text(original)
                self.run_tool("install", "--cli", "codex")
                self.run_tool("install", "--cli", "codex")
                self.assertFalse((self.codex / "hooks.json").exists())
                self.run_tool("uninstall", "--cli", "codex")
                self.assertEqual(tomllib.loads(config.read_text()), tomllib.loads(original))

    def test_codex_background_rtk_hook_in_either_source(self):
        config = self.codex / "config.toml"
        standalone = self.codex / "hooks.json"
        sync = {"type": "command", "command": "rtk hook codex"}
        background = sync | {"command": "/usr/bin/rtk hook codex", "async": True}
        cases = (([background], [], config), ([], [background], standalone),
                 ([sync, background], [], config), ([], [sync, background], standalone),
                 ([sync], [background], standalone), ([background], [sync], config))
        for inline, external, conflict in cases:
            with self.subTest(inline=inline, external=external):
                config.write_text(tomlkit.dumps({"hooks": {"PreToolUse": [{"matcher": "^Bash$", "hooks": inline}]}}))
                standalone.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": external}]}}))
                before = self.tree()
                failure = self.run_tool("install", ok=False)
                self.assertIn("asynchronous", failure)
                self.assertIn(str(conflict), failure)
                self.assertEqual(before, self.tree())
        config.unlink()
        standalone.unlink()
        self.run_tool("install", "--cli", "codex")
        doc = json.loads(standalone.read_text())
        groups = doc["hooks"]["PreToolUse"]
        groups.append({"matcher": ".*", "hooks": [background]})
        standalone.write_text(json.dumps(doc))
        before = self.tree()
        self.assertIn("asynchronous", self.run_tool("install", "--cli", "codex", ok=False))
        self.assertEqual(before, self.tree())
        groups[0]["hooks"][0]["async"] = True
        standalone.write_text(json.dumps(doc))
        self.assertIn("KEEP changed", self.run_tool("uninstall", "--cli", "codex"))
        self.assertEqual(json.loads(standalone.read_text()), doc)

    def test_absolute_rtk_commands_reused_and_preserved(self):
        for cli, path in (("codex", self.codex / "hooks.json"), ("claude", self.claude / "settings.json")):
            with self.subTest(cli=cli):
                absolute = {"type": "command", "command": f"'/usr/bin/rtk'  hook {cli}"}
                group = {"matcher": "^Bash$", "hooks": [absolute]}
                original = {"hooks": {"PreToolUse": [group]}}
                path.write_text(json.dumps(original))
                self.run_tool("install", "--cli", cli)
                self.assertEqual(json.loads(path.read_text())["hooks"], original["hooks"])
                self.run_tool("uninstall", "--cli", cli)
                self.assertEqual(json.loads(path.read_text()), original)

                # Only a direct invocation of the installed RTK executable is equivalent.
                unrelated = {"matcher": "Bash", "hooks": [
                    {"type": "command", "command": f"/opt/custom/rtk hook {cli}"},
                    {"type": "command", "command": f"/usr/bin/rtk hook {cli} | cat"},
                ]}
                path.write_text(json.dumps({"hooks": {"PreToolUse": [unrelated]}}))
                self.run_tool("install", "--cli", cli)
                doc = json.loads(path.read_text())
                groups = doc["hooks"]["PreToolUse"]
                self.assertEqual(groups, [unrelated, {"matcher": "Bash", "hooks": [
                    {"type": "command", "command": f"/usr/bin/rtk hook {cli}"}]}])
                groups[1]["hooks"][0]["command"] = f"rtk hook {cli}"
                path.write_text(json.dumps(doc))
                self.assertIn("KEEP changed", self.run_tool("uninstall", "--cli", cli))
                self.assertEqual(json.loads(path.read_text()), {"hooks": {"PreToolUse": groups}})

    def test_conditional_claude_rtk_hook(self):
        path = self.claude / "settings.json"
        sync = {"type": "command", "command": "rtk hook claude"}
        restricted = sync | {"command": "/usr/bin/rtk hook claude", "if": "Bash(git *)"}
        for handlers in ([restricted], [sync, restricted]):
            with self.subTest(handlers=handlers):
                path.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash|Read", "hooks": handlers}]}}))
                before = self.tree()
                failure = self.run_tool("install", ok=False)
                self.assertIn("Bash(git *)", failure)
                self.assertIn(str(path), failure)
                self.assertEqual(before, self.tree())
        for whole_tool in ("Bash", "Bash(*)"):
            with self.subTest(whole_tool=whole_tool):
                group = {"matcher": "Bash|Read", "hooks": [sync | {"if": whole_tool}]}
                original = {"hooks": {"PreToolUse": [group]}}
                path.write_text(json.dumps(original))
                self.run_tool("install", "--cli", "claude")
                self.assertEqual(json.loads(path.read_text())["hooks"], original["hooks"])
                self.run_tool("uninstall", "--cli", "claude")
                self.assertEqual(json.loads(path.read_text()), original)

        other = {"matcher": "Bash|Read", "hooks": [sync | {"if": "Read(*)", "async": True}]}
        path.write_text(json.dumps({"hooks": {"PreToolUse": [other]}}))
        self.run_tool("install", "--cli", "claude")
        doc = json.loads(path.read_text())
        groups = doc["hooks"]["PreToolUse"]
        self.assertEqual(groups, [other, {"matcher": "Bash", "hooks": [sync | {"command": "/usr/bin/rtk hook claude"}]}])
        groups[1]["hooks"][0]["if"] = "Bash(git *)"
        path.write_text(json.dumps(doc))
        self.assertIn("KEEP changed", self.run_tool("uninstall", "--cli", "claude"))
        self.assertEqual(json.loads(path.read_text()), {"hooks": {"PreToolUse": groups}})

    def test_async_claude_hook_conflict(self):
        path = self.claude / "settings.json"
        shell = {"type": "command", "command": "rtk hook claude"}
        execute = {"type": "command", "command": "/usr/bin/rtk", "args": ["hook", "claude"]}
        for matcher, field, base in (("Bash", "async", shell), ("Edit|Bash", "asyncRewake", execute)):
            with self.subTest(field=field):
                group = {"matcher": matcher, "hooks": [base | {field: True}]}
                path.write_text(json.dumps({"hooks": {"PreToolUse": [group]}}))
                before = self.tree()
                self.assertIn("asynchronous", self.run_tool("install", ok=False))
                self.assertEqual(before, self.tree())

        synchronous = {"matcher": "Edit|Bash", "hooks": [execute | {"async": False, "asyncRewake": False}]}
        original = {"hooks": {"PreToolUse": [synchronous]}}
        path.write_text(json.dumps(original))
        self.run_tool("install", "--cli", "claude")
        self.assertEqual(json.loads(path.read_text())["hooks"], original["hooks"])
        self.run_tool("uninstall", "--cli", "claude")
        self.assertEqual(json.loads(path.read_text()), original)

        unrelated = {"matcher": "Read", "hooks": [shell | {"async": True}]}
        path.write_text(json.dumps({"hooks": {"PreToolUse": [unrelated]}}))
        self.run_tool("install", "--cli", "claude")
        doc = json.loads(path.read_text())
        groups = doc["hooks"]["PreToolUse"]
        self.assertEqual(groups, [unrelated, {"matcher": "Bash", "hooks": [shell | {"command": "/usr/bin/rtk hook claude"}]}])
        groups.append({"matcher": "^Bash$", "hooks": [dict(execute, asyncRewake=True)]})
        path.write_text(json.dumps(doc))
        before = self.tree()
        self.assertIn("asynchronous", self.run_tool("install", "--cli", "claude", ok=False))
        self.assertEqual(before, self.tree())
        groups[1]["hooks"][0]["async"] = True
        path.write_text(json.dumps(doc))
        self.assertIn("KEEP changed", self.run_tool("uninstall", "--cli", "claude"))
        self.assertEqual(json.loads(path.read_text()), {"hooks": {"PreToolUse": groups}})
