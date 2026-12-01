from contextlib import chdir
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_other as clients


class FamilyPlugins(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.home = self.root / "user"
        self.home.mkdir()
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))

    def scratch(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))

    def test_auto_discovered_plugins_require_manual_before_probe_or_turn(self):
        plugin = self.root / "source"
        plugin.write_text("fixture module")
        for binary in ("opencode", "kilo"):
            prefix = binary.upper()
            dirs = [(self.home / ".config" / binary, {}),
                    (self.home / ("." + binary), {}),
                    (self.root / "custom", {prefix + "_CONFIG_DIR": str(self.root / "custom")}),
                    (self.root / "profile" / ("." + binary), {prefix + "_TEST_HOME": str(self.root / "profile")})]
            if binary == "kilo":
                dirs.append((self.home / ".kilocode", {}))
            for base, env in dirs:
                for name in ("plugin/profile.js", "plugins/.provider.ts"):
                    with self.subTest(binary=binary, base=base, name=name), patch.dict(os.environ, env):
                        entry = base / name
                        entry.parent.mkdir(parents=True, exist_ok=True)
                        entry.symlink_to(plugin)
                        adapter = clients.ADAPTERS[binary]
                        with patch.object(clients, "native_output") as native:
                            with self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                                adapter.check_automatic(self.scratch())
                            with self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                                adapter.prepare("packet", self.scratch())
                            native.assert_not_called()
                        entry.unlink()

    def test_effective_config_rejects_plugins_for_any_selected_model(self):
        for binary in ("opencode", "kilo"):
            for spec in ("auth-plugin@1", ["./provider.ts", {"account": "example"}],
                         ["@kilocode/plugin-atomic-chat", {}]):
                with self.subTest(binary=binary, spec=spec):
                    config = {"model": "unrelated/model", "plugin": [spec]}
                    with patch.object(clients, "inspect_native", return_value=config), \
                            patch.object(clients, "private_storage", return_value={}):
                        adapter = clients.ADAPTERS[binary]
                        with self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                            adapter.check_automatic(self.scratch())
                        with self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                            adapter.prepare("packet", self.scratch())

    def test_stock_native_plugins_and_unloaded_files_do_not_block(self):
        for binary in ("opencode", "kilo"):
            base = self.home / ("." + binary)
            for name in ("plugins/README.md", "plugins/nested/provider.js", "plugin/unused.mjs"):
                source = base / name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.touch()
            config = {"plugin": ["@kilocode/kilo-indexing", "@kilocode/plugin-atomic-chat"] if binary == "kilo" else []}
            with self.subTest(binary=binary), patch.object(clients, "inspect_native", return_value=config):
                check = self.scratch()
                clients.copy_family_config(binary, check, clients.family_probe_env(binary, check))
                self.assertEqual(clients.verified_family_config(binary, check, {}), config)

    def test_users_already_running_in_native_pure_mode_keep_their_route(self):
        for binary in ("opencode", "kilo"):
            plugin = self.home / ("." + binary) / "plugins/provider.ts"
            plugin.parent.mkdir(parents=True)
            plugin.touch()
            config = {"plugin": ["example"], "plugin_origins": [{"spec": "example"}]}
            with self.subTest(binary=binary), patch.dict(os.environ, {binary.upper() + "_PURE": "true"}), \
                    patch.object(clients, "inspect_native", return_value=config):
                check = self.scratch()
                env = clients.family_probe_env(binary, check)
                clients.copy_family_config(binary, check, env)
                self.assertFalse(list(check.rglob(plugin.name)))
                self.assertEqual(clients.verified_family_config(binary, check, env), config)
