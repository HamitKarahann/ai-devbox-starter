import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))

from adapters import ROLES
from adapters.cursor_kimi_roles import (
    CURSOR_MANIFEST, CURSOR_PLUGIN, check_names, config_dir, generate, guide_document, guide_path, profile,
)
from storage import Conflict


class CursorKimiProfiles(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="devbox external agents ")))
        self.cursor = self.home / ".cursor"
        self.kimi = self.home / ".kimi-code"

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    def tool(self, action, cli, *args, env=None, status=0):
        run = subprocess.run([str(SOURCE / "install.py"), action, "--cli", cli, *args],
                             env={"HOME": str(self.home), "PATH": os.environ["PATH"], **(env or {})},
                             capture_output=True, text=True, timeout=10)
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode, status, output)
        return output

    def markdown(self, data):
        empty, header, body = data.split("---\n", 2)
        self.assertEqual(empty, "")
        return yaml.safe_load(header), body.lstrip("\n")

    def test_discovery_follows_real_cursor_home_and_overridable_kimi_home(self):
        env = {"CURSOR_CONFIG_DIR": str(self.home / "cursor settings"),
               "XDG_CONFIG_HOME": str(self.home / "xdg"),
               "KIMI_CODE_HOME": str(self.home / "alternate kimi"),
               "KIMI_HOME": str(self.home / "legacy kimi")}
        self.assertEqual(config_dir("cursor", self.home, env), self.cursor)
        self.assertEqual(config_dir("kimi", self.home, env), self.home / "alternate kimi")
        self.assertEqual(config_dir("kimi", self.home, {}), self.kimi)
        self.assertEqual(config_dir("kimi", self.home, {"KIMI_CODE_HOME": ""}), self.kimi)
        self.assertEqual(guide_path("cursor", self.cursor, self.home, env),
                         self.cursor / CURSOR_PLUGIN / "rules/devbox-coordinator.mdc")
        self.assertEqual(guide_path("kimi", self.kimi, self.home, env), self.kimi / "AGENTS.md")

    def test_plugin_registers_the_cursor_roles_and_always_apply_rule(self):
        generated = generate("cursor", SOURCE)
        manifest = json.loads(generated.pop(f"config/{CURSOR_PLUGIN / CURSOR_MANIFEST}"))
        self.assertEqual(manifest["name"], "devbox-toolkit")
        self.assertEqual(CURSOR_PLUGIN / manifest["agents"], Path(profile("cursor", "coder")).parent)
        rule = guide_path("cursor", self.cursor, self.home, {})
        self.assertEqual(self.cursor / CURSOR_PLUGIN / manifest["rules"], rule.parent)
        self.assertEqual(rule.suffix, ".mdc")
        metadata, body = self.markdown(guide_document("cursor", "\n\nCoordinator guidance.\n"))
        self.assertIs(metadata["alwaysApply"], True)
        self.assertEqual(body, "Coordinator guidance.\n")
        self.assertEqual(len(generated), len(ROLES))
        for role in ROLES:
            self.assert_role("cursor", role, generated)

    def test_kimi_profiles_include_active_native_context(self):
        generated = generate("kimi", SOURCE)
        self.assertEqual(len(generated), len(ROLES))
        for role in ROLES:
            self.assert_role("kimi", role, generated, prefix="${base_prompt}\n\n")
        self.assertEqual(guide_document("kimi", "Coordinator guidance.\n"), "Coordinator guidance.\n")

    def assert_role(self, cli, role, generated, prefix=""):
        description, source_body = (SOURCE / "roles" / f"{role}.md").read_text().split("\n\n", 1)
        metadata, body = self.markdown(generated["config/" + profile(cli, role)].decode())
        self.assertEqual(metadata, {"name": f"devbox-{role}", "description": description})
        self.assertEqual(body, prefix + source_body)

    def test_cursor_detects_active_plugin_role_name_collision(self):
        plugin = self.cursor / CURSOR_PLUGIN.parent / "personal-plugin"
        self.write(plugin / CURSOR_MANIFEST, '{"name": "personal-plugin", "agents": "./profiles"}\n')
        role = self.write(plugin / "profiles" / "Devbox_reviewer.markdown",
                          "---\nname: devbox-reviewer\n---\nPersonal setup.\n")
        with self.assertRaisesRegex(Conflict, "devbox-reviewer"):
            check_names("cursor", self.cursor, set(), self.home)
        check_names("cursor", self.cursor, {role}, self.home)

    def test_kimi_detects_names_in_shared_and_extra_agent_roots(self):
        shared = self.write(self.home / ".agents/agents" / "nested" / "devbox-coder.md",
                            "---\ndescription: Personal coding agent\n---\nPersonal setup.\n")
        self.write(self.kimi / "config.toml", 'extra_agent_dirs = ["~/custom agents"]\n')
        extra = self.write(self.home / "custom agents" / "own-role.md",
                           "---\nname: devbox-architect\n---\nPersonal setup.\n")
        with self.assertRaisesRegex(Conflict, "devbox-coder"):
            check_names("kimi", self.kimi, set(), self.home)
        with self.assertRaisesRegex(Conflict, "devbox-architect"):
            check_names("kimi", self.kimi, {shared}, self.home)
        check_names("kimi", self.kimi, {shared, extra}, self.home)

    def test_kimi_detects_collision_in_linked_directory_and_bounds_cycles(self):
        agents = self.home / ".agents/agents"
        agents.mkdir(parents=True)
        target = self.write(self.home / "linked agents" / "personal.md",
                            "---\nname: devbox-reviewer\ndescription: Personal reviewer\n---\nPersonal setup.\n")
        link = agents / "linked"
        link.symlink_to(target.parent, target_is_directory=True)
        (link / "z-cycle").symlink_to(agents, target_is_directory=True)
        output = self.tool("install", "kimi", status=1)
        self.assertIn("Custom agent devbox-reviewer", output)
        self.assertIn(str(link / target.name), output)
        self.assertFalse(self.kimi.exists())
        check_names("kimi", self.kimi, {target}, self.home)

    def test_kimi_skips_inactive_files_and_detects_profiles_at_depth_eight(self):
        agents = self.home / ".agents/agents"
        depth_eight = agents.joinpath(*("level",) * 8)
        inactive = [
            agents / ".hidden" / "personal.md",
            agents / ".personal.md",
            agents / "node_modules" / "personal.md",
            agents / "personal.MD",
            depth_eight / "level" / "personal.md",
        ]
        data = "---\nname: devbox-coder\ndescription: Personal coder\n---\nPersonal setup.\n"
        for path in inactive:
            self.write(path, data)
        self.tool("install", "kimi")
        self.assertEqual([path.read_text() for path in inactive], [data] * len(inactive))
        active = self.write(depth_eight / "personal.md", data)
        self.assertIn(str(active), self.tool("install", "kimi", status=1))

    def test_cursor_plugin_is_installed_and_uninstalled_independently_of_cli_settings(self):
        separate_settings = self.home / "Cursor CLI settings"
        settings = self.write(separate_settings / "cli-config.json", '{"unknownPersonalSetting": true}\n')
        env = {"CURSOR_CONFIG_DIR": str(separate_settings)}
        self.tool("install", "cursor", "--dry-run", env=env)
        self.assertFalse(self.cursor.exists())
        self.tool("install", "cursor", env=env)
        manifest = self.cursor / CURSOR_PLUGIN / CURSOR_MANIFEST
        self.assertTrue(manifest.is_file())
        self.assertIn("No changes.", self.tool("install", "cursor", env=env))
        self.assertIn("present", self.tool("roles", "cursor", env=env))
        self.tool("uninstall", "cursor", env=env)
        self.assertFalse(manifest.exists())
        self.assertEqual(settings.read_text(), '{"unknownPersonalSetting": true}\n')

    def test_kimi_guide_merge_and_profiles_at_relocated_data_home(self):
        directory = self.home / "Kimi Code data"
        env = {"KIMI_CODE_HOME": str(directory)}
        guide = self.write(directory / "AGENTS.md", "Personal Kimi guidance.\n")
        settings = self.write(directory / "config.toml", 'default_model = "personal-model"\n')
        self.tool("install", "kimi", env=env)
        self.assertTrue(guide.read_text().startswith("Personal Kimi guidance.\n"))
        self.assertIn("Delegate the code to a native devbox-coder", guide.read_text())
        self.assertTrue((directory / profile("kimi", "reviewer")).is_file())
        self.assertFalse(self.kimi.exists())
        self.assertIn("No changes.", self.tool("install", "kimi", env=env))
        self.tool("uninstall", "kimi", env=env)
        self.assertEqual(guide.read_text(), "Personal Kimi guidance.\n")
        self.assertEqual(settings.read_text(), 'default_model = "personal-model"\n')
        self.assertFalse((directory / profile("kimi", "reviewer")).exists())
