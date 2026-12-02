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
from adapters import ROLES, family_roles
from storage import Conflict


class FamilyProfiles(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="family agents ")))

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_paths_and_profile_metadata(self):
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                xdg = self.home / "xdg config"
                override = self.home / "custom config"
                directory_var, xdg_var = family_roles.CONFIG_VARS[cli]
                env = {directory_var: str(override), xdg_var: str(xdg)}
                self.assertEqual(family_roles.config_dir(cli, self.home, env), override)
                self.assertEqual(family_roles.config_dir(cli, self.home, {xdg_var: str(xdg)}), xdg / cli)
                self.assertEqual(family_roles.config_dir(cli, self.home, {}), self.home / ".config" / cli)
                self.assertEqual(family_roles.guide_path(cli, override, self.home, env), override / "AGENTS.md")

                profiles = family_roles.generate(cli, TOOLKIT)
                self.assertEqual(set(profiles), {f"config/agents/devbox-{role}.md" for role in ROLES})
                for role in ROLES:
                    _, header, body = profiles[f"config/agents/devbox-{role}.md"].decode().split("---\n", 2)
                    description, instructions = (TOOLKIT / "roles" / f"{role}.md").read_text().split("\n\n", 1)
                    self.assertEqual(yaml.safe_load(header), {"description": description, "mode": "subagent"})
                    self.assertEqual(body, "\n" + instructions)

    def test_only_native_role_ids_conflict(self):
        role = "devbox-coder"
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                config = self.home / cli
                same_basename = self.write(config / f"agents/nested/{role}.md", "Nested role name")
                self.write(config / f"mode/nested/{role}.md", "Modes are flat")
                self.write(self.home / f".claude/agents/{role}.md", "Claude role")
                self.write(self.home / f".agents/agents/{role}.md", "Unrelated agents directory")
                self.write(config / f"agent/{role}.agent.md", "The .agent part remains in the role ID")
                family_roles.check_names(cli, config, set(), self.home)

                collision_files = {
                    config / f"agent/{role}.md": "Singular agent directory",
                    config / f"modes/{role}.md": "Legacy primary mode",
                    same_basename: f"---\nname: {role}\n---\nNested role with explicit name",
                    config / "agents/.hidden/profile.md": f"---\nname: {role}\n---\nHidden role with explicit name",
                    self.home / f".{cli}/agents/{role}.md": "Legacy home profile",
                    self.home / f".config/{cli}/agents/{role}.md": "Default XDG profile",
                }
                if cli == "kilo":
                    collision_files[self.home / f".kilocode/agents/{role}.md"] = "Legacy Kilo Code profile"
                for path, body in collision_files.items():
                    with self.subTest(path=path):
                        self.write(path, body)
                        with self.assertRaises(Conflict) as failure:
                            family_roles.check_names(cli, config, set(), self.home)
                        self.assertIn(str(path), str(failure.exception))
                        path.unlink()

                owned = self.write(config / f"agents/{role}.md", "Already installed")
                family_roles.check_names(cli, config, {owned}, self.home)

    def test_collision_in_linked_agent_directory(self):
        config = self.home / ".config/opencode"
        outside = self.write(self.home / "external roles/agent.md", "---\nname: devbox-coder\n---\nLinked role")
        link = config / "agents/links"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside.parent, target_is_directory=True)
        (outside.parent / "loop").symlink_to(link, target_is_directory=True)
        with self.assertRaises(Conflict) as failure:
            family_roles.check_names("opencode", config, set(), self.home)
        self.assertIn(str(link / outside.name), str(failure.exception))
        outside.write_text("An unrelated profile")
        family_roles.check_names("opencode", config, set(), self.home)

    def test_config_declarations_use_keys_aliases_and_env(self):
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                config = self.home / (cli + " config")
                xdg = self.home / "xdg"
                prefix = cli.upper()
                env = {"XDG_CONFIG_HOME": str(xdg), "TEST_ROLE": "devbox-reviewer"}
                test_cases = {
                    xdg / cli / "config.json": '{"agent":{"devbox-coder":{"disable":true}}}',
                    config / f"{cli}.jsonc": '{/* local model */ "agent":{"custom":{"name":"devbox-architect"}},}',
                    self.home / f".{cli}/{cli}.json": '{"mode":{"devbox-refactorer":{}}}',
                    self.home / "additional config.json": '{"agent":{"{env:TEST_ROLE}":{}}}',
                }
                env[f"{prefix}_CONFIG"] = str(self.home / "additional config.json")
                for path, data in test_cases.items():
                    with self.subTest(path=path):
                        self.write(path, data)
                        with self.assertRaises(Conflict) as failure:
                            family_roles.check_names(cli, config, set(), self.home, env=env)
                        self.assertIn(str(path), str(failure.exception))
                        self.assertEqual(path.read_text(), data)
                        path.unlink()

                key = f"{prefix}_CONFIG_CONTENT"
                env[key] = '{// comment\n"mode":{"devbox-researcher":{}},}'
                with self.assertRaisesRegex(Conflict, key):
                    family_roles.check_names(cli, config, set(), self.home, env=env)
                family_roles.check_names(cli, config, set(), self.home, env={})

    def test_existing_guide_precedence(self):
        claude = self.write(self.home / ".claude/CLAUDE.md", "My Claude instructions.\n")
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                config = self.home / f"custom {cli}"
                xdg = self.home / ".config" / cli / "AGENTS.md"
                xdg.parent.mkdir(parents=True)
                xdg.touch()
                family_roles.check_guide(cli, config, self.home, {})
                xdg.write_text("My XDG instructions.\n")
                with self.assertRaisesRegex(Conflict, str(xdg)):
                    family_roles.check_guide(cli, config, self.home, {})
                env = {f"{cli.upper()}_CONFIG_DIR": str(config)}
                fallback = claude if cli == "kilo" else xdg
                with self.assertRaisesRegex(Conflict, str(fallback)):
                    family_roles.check_guide(cli, config, self.home, env)
                self.write(config / "AGENTS.md", "My selected instructions.\n")
                family_roles.check_guide(cli, config, self.home, env)

    def test_ignores_only_exact_recorded_toolkit_guide(self):
        state = self.home / ".local/share/devbox-agent-toolkit"
        block = "\n\n<!-- devbox-agent-toolkit:begin -->\nRecorded text\n<!-- devbox-agent-toolkit:end -->\n"
        claude = self.write(self.home / ".claude/CLAUDE.md", block)
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                config = self.home / f"custom {cli}"
                with self.assertRaisesRegex(Conflict, str(claude)):
                    family_roles.check_guide(cli, config, self.home, {})
                receipt = self.write(state / "claude.json", json.dumps({
                    "version": 1, "config": str(claude.parent), "guide": {"file": claude.name, "block": block},
                }))
                family_roles.check_guide(cli, config, self.home, {})
                claude.write_text("My global instructions.\n" + block)
                with self.assertRaisesRegex(Conflict, str(claude)):
                    family_roles.check_guide(cli, config, self.home, {})
                claude.write_text(block)
                receipt.unlink()

        xdg = self.write(self.home / ".config/opencode/AGENTS.md", block)
        self.write(state / "opencode.json", json.dumps({
            "version": 1, "config": str(xdg.parent), "guide": {"file": xdg.name, "block": block},
        }))
        family_roles.check_guide("opencode", self.home / "custom opencode", self.home, {})

    def test_native_claude_opt_outs_and_kilo_migration(self):
        claude = self.write(self.home / ".claude/CLAUDE.md", "My Claude instructions.\n")
        for cli, truthy in (("opencode", "TRUE"), ("kilo", "yes")):
            config = self.home / ".config" / cli
            for suffix in ("DISABLE_CLAUDE_CODE", "DISABLE_CLAUDE_CODE_PROMPT"):
                with self.subTest(cli=cli, suffix=suffix):
                    env_key = f"{cli.upper()}_{suffix}"
                    family_roles.check_guide(cli, config, self.home, {env_key: truthy})
                    with self.assertRaisesRegex(Conflict, str(claude)):
                        family_roles.check_guide(cli, config, self.home, {env_key: "false"})

        config = self.home / ".config/kilo"
        xdg_state = self.home / "xdg state"
        xdg_receipt = self.write(xdg_state / "kilo/claude-migration.json", "")
        family_roles.check_guide("kilo", config, self.home, {"XDG_STATE_HOME": str(xdg_state)})
        legacy = self.write(self.home / ".local/share/kilo/state/claude-migration.json", "")
        family_roles.check_guide("kilo", config, self.home, {})
        xdg_receipt.unlink()
        with self.assertRaisesRegex(Conflict, str(claude)):
            family_roles.check_guide("kilo", config, self.home, {"XDG_STATE_HOME": str(xdg_state)})
        for key in ("CLAUDE_CONFIG_DIR", "KILO_CONFIG_DIR", "KILO_CONFIG", "KILO_CONFIG_CONTENT"):
            with self.subTest(key=key), self.assertRaisesRegex(Conflict, str(claude)):
                family_roles.check_guide("kilo", config, self.home, {key: "{}"})
        legacy.unlink()
        self.write(self.home / ".local/state/kilo/claude-migration.json", "")
        with self.assertRaisesRegex(Conflict, str(claude)):
            family_roles.check_guide("kilo", config, self.home, {})
        legacy.parent.rmdir()
        family_roles.check_guide("kilo", config, self.home, {})


class FamilyInstallation(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="family installer ")))
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}

    def tool(self, action, cli, *args, ok=True):
        result = subprocess.run([str(TOOLKIT / "install.py"), action, "--cli", cli, *args],
                                env=self.env, capture_output=True, text=True, timeout=15)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, ok, output)
        return output

    def test_install_and_uninstall_preserve_native_settings_and_user_edits(self):
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                config = self.home / ".config" / cli
                config.mkdir(parents=True)
                settings = config / f"{cli}.jsonc"
                provider = b'{// preserve my provider\n"model":"personal-provider/my-model", "instructions": ["README.md"],}\n'
                settings.write_bytes(provider)
                guide = config / "AGENTS.md"
                guide.write_text("Existing instructions.\n")

                self.assertIn("devbox-reviewer", self.tool("install", cli, "--dry-run"))
                self.assertEqual(set(config.iterdir()), {guide, settings})
                self.tool("install", cli)
                expected = family_roles.generate(cli, TOOLKIT)
                for file, data in expected.items():
                    self.assertEqual((config / file.removeprefix("config/")).read_bytes(), data)
                workflow = config / "devbox-toolkit/workflows/feature-development.md"
                self.assertIn(str(workflow), guide.read_text())
                self.assertIn("devbox-coder", guide.read_text())
                self.assertIn("No changes.", self.tool("install", cli))
                self.assertEqual(settings.read_bytes(), provider)

                edited = config / family_roles.profile(cli, "researcher")
                edited.write_text(edited.read_text() + "My local research practice.\n")
                guide.write_text(guide.read_text() + "Later personal instruction.\n")
                self.assertIn(str(edited), self.tool("install", cli, ok=False))
                self.assertIn(str(edited), self.tool("uninstall", cli))
                self.assertTrue(edited.read_text().endswith("My local research practice.\n"))
                self.assertFalse((config / family_roles.profile(cli, "reviewer")).exists())
                self.assertEqual(guide.read_text(), "Existing instructions.\nLater personal instruction.\n")
                self.assertEqual(settings.read_bytes(), provider)

    def test_explicit_home_ignores_caller_config_overrides(self):
        self.env.update(XDG_CONFIG_HOME=str(self.home / "caller xdg"),
                        OPENCODE_CONFIG_DIR=str(self.home / "caller opencode"),
                        KILO_CONFIG_DIR=str(self.home / "caller kilo"),
                        OPENCODE_CONFIG_CONTENT='{"agent":{"devbox-coder":{}}}',
                        KILO_CONFIG_CONTENT='{"agent":{"devbox-coder":{}}}')
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                custom = self.home / f"target {cli}"
                self.tool("install", cli, "--home", str(self.home), f"--{cli}-dir", str(custom))
                self.assertTrue((custom / family_roles.profile(cli, "coder")).is_file())
                self.assertTrue((custom / "AGENTS.md").is_file())
                self.assertFalse((self.home / ".config" / cli).exists())
                self.assertFalse(Path(self.env[f"{cli.upper()}_CONFIG_DIR"]).exists())
                self.tool("uninstall", cli, "--home", str(self.home))
                self.assertFalse((custom / family_roles.profile(cli, "coder")).exists())
        self.assertFalse(Path(self.env["XDG_CONFIG_HOME"]).exists())

    def test_personal_fallback_conflicts_before_install_and_retry_preserves_it(self):
        self.env["HOME"] = self.enterContext(tempfile.TemporaryDirectory(prefix="family installer caller "))
        home_args = ("--home", str(self.home))
        claude = self.home / ".claude/CLAUDE.md"
        claude.parent.mkdir()
        claude.write_text("Keep my Claude guidance.\n")
        for cli in family_roles.CLIENTS:
            with self.subTest(cli=cli):
                config = self.home / ".config" / cli
                target = config / "AGENTS.md"
                before = {path: path.read_bytes() if path.is_file() else None for path in self.home.rglob("*")}
                for args in (("--dry-run",), ()):
                    failure = self.tool("install", cli, *home_args, *args, ok=False)
                    self.assertIn(str(claude), failure)
                    self.assertIn(str(target), failure)
                    after = {path: path.read_bytes() if path.is_file() else None for path in self.home.rglob("*")}
                    self.assertEqual(after, before)

                config.mkdir(parents=True)
                personal = claude.read_bytes()
                target.write_bytes(personal)
                self.tool("install", cli, *home_args)
                self.assertTrue(target.read_bytes().startswith(personal))
                self.assertEqual(claude.read_bytes(), personal)
                self.tool("uninstall", cli, *home_args)
                self.assertEqual(target.read_bytes(), personal)
                self.assertEqual(claude.read_bytes(), personal)

    @unittest.skipUnless(os.environ.get("DEVBOX_TEST_NATIVE_FAMILY") == "1", "native family checks are opt-in")
    def test_native_discovery_from_two_unrelated_projects(self):
        scratch = self.home / "tmp"
        scratch.mkdir()
        self.env.update(XDG_CONFIG_HOME=str(self.home / "xdg"),
                        XDG_CACHE_HOME=str(self.home / "cache"),
                        XDG_DATA_HOME=str(self.home / "data"),
                        XDG_STATE_HOME=str(self.home / "state"), TMPDIR=str(scratch),
                        OPENCODE_DISABLE_MODELS_FETCH="1", KILO_DISABLE_MODELS_FETCH="1")
        for cli in family_roles.CLIENTS:
            if shutil.which(cli) is None:
                self.fail(f"{cli} must be installed to check native discovery")
            for use_override in (False, True):
                with self.subTest(cli=cli, use_override=use_override):
                    override = f"{cli.upper()}_CONFIG_DIR"
                    if use_override:
                        self.env[override] = str(self.home / f"custom {cli}")
                    else:
                        self.env.pop(override, None)
                    self.tool("install", cli)
                    for project in (self.home / "project one", self.home / "project two"):
                        project.mkdir(exist_ok=True)
                        result = subprocess.run([cli, "--pure", "debug", "config"], cwd=project, env=self.env,
                                                capture_output=True, text=True, timeout=20)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        agents = json.loads(result.stdout)["agent"]
                        for role in ROLES:
                            agent = agents[f"devbox-{role}"]
                            source = (TOOLKIT / "roles" / f"{role}.md").read_text()
                            description, instructions = source.split("\n\n", 1)
                            self.assertEqual(agent["mode"], "subagent")
                            self.assertEqual(agent["description"], description)
                            self.assertEqual(agent["prompt"], instructions.strip())
                            self.assertNotIn("model", agent)
                        self.assertEqual(list(project.iterdir()), [])
                    self.tool("uninstall", cli)
