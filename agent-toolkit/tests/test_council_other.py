from contextlib import chdir
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_other as clients


class CouncilClients(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "turn"
        self.work.mkdir()

    def test_structured_success_and_error_are_distinct(self):
        fixtures = {
            "gemini": ('{"response":"vote"}', '{"response":"partial","error":{"code":1}}'),
            "qwen": ('[{"type":"result","subtype":"success","is_error":false,"result":"vote"}]',
                     '[{"type":"result","subtype":"error","is_error":true,"result":"diagnostic"}]'),
            "opencode": ('{"type":"text","part":{"text":"vote"}}\n'
                         '{"type":"step_finish","part":{"reason":"stop"}}',
                         '{"type":"text","part":{"text":"partial"}}\n{"type":"error"}'),
        }
        for name, (success, failure) in fixtures.items():
            with self.subTest(name=name):
                decode = clients.ADAPTERS[name].decode
                self.assertEqual(decode(success, self.work), "vote")
                for invalid in (failure, "ordinary CLI logs", "[]"):
                    with self.assertRaises(ValueError):
                        decode(invalid, self.work)

    def test_kimi_dispatches_with_the_packaged_acp_driver(self):
        adapter = clients.ADAPTERS["kimi"]
        self.assertEqual(adapter.help_args, ("acp", "--help"))
        self.assertIs(adapter.prepare, clients.kimi)
        self.assertEqual(Path(adapter.driver[-1]).name, "council_kimi_acp.py")

    def test_family_private_database_auth_and_model_state(self):
        for binary in ("opencode", "kilo"):
            with self.subTest(binary=binary):
                work = self.work / binary
                work.mkdir()
                original = self.root / "xdg"
                auth = original / "data" / binary / "auth.json"
                models = original / "state" / binary / "model.json"
                for path in (auth, models):
                    path.parent.mkdir(parents=True)
                    path.write_text('{"fixture":"original"}')
                (auth.parent / "private-history.db").touch()

                def native(program, args, cwd, env):
                    self.assertEqual(cwd, work)
                    shared_db = str(auth.parent / "shared.db")
                    private_db = env[binary.upper() + "_DB"]
                    self.assertNotEqual(private_db, shared_db)
                    self.assertTrue(Path(private_db).is_relative_to(work))
                    if args == ["db", "path"]:
                        return private_db
                    return "┌  Credentials " + str(Path(env["XDG_DATA_HOME"]) / binary / "auth.json")

                with patch.dict(os.environ, {"XDG_DATA_HOME": str(original / "data"),
                                             "XDG_STATE_HOME": str(original / "state"),
                                             binary.upper() + "_DB": str(auth.parent / "shared.db")}), \
                        patch.object(clients, "native_output", side_effect=native):
                    env = clients.private_storage(binary, work)
                data = Path(env["XDG_DATA_HOME"]) / binary
                state = Path(env["XDG_STATE_HOME"]) / binary
                self.assertTrue((data / "auth.json").samefile(auth))
                self.assertEqual(list(data.iterdir()), [data / "auth.json"])
                self.assertEqual((state / "model.json").read_bytes(), models.read_bytes())
                self.assertFalse((state / "model.json").samefile(models))
                self.assertTrue(Path(env["XDG_CACHE_HOME"]).is_relative_to(work))

    def test_family_probes_use_only_private_storage_and_config(self):
        for binary in ("kilo", "opencode"):
            with self.subTest(binary=binary):
                work = self.work / binary
                work.mkdir()
                env = clients.ADAPTERS[binary].probe_env(work)
                for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
                             "XDG_CACHE_HOME", binary.upper() + "_DB"):
                    self.assertTrue(Path(env[name]).is_relative_to(work))
                for suffix in ("_CONFIG", "_CONFIG_DIR", "_CONFIG_CONTENT"):
                    self.assertEqual(env[binary.upper() + suffix], "")

    def test_native_config_migrations_affect_only_copies_and_relative_references_are_preserved(self):
        for binary in ("opencode", "kilo"):
            with self.subTest(binary=binary):
                home = self.root / binary
                work = self.work / binary
                work.mkdir()
                config = home / ".config" / binary / (binary + ".jsonc")
                other = home / "explicit" / "custom.json"
                custom_agent = home / "extra" / "agents" / "team" / "custom.md"
                for source in (config, other, custom_agent):
                    source.parent.mkdir(parents=True)
                    source.write_text('{"model":"{file:../current model}"}')
                original = config.read_bytes()
                prefix = binary.upper()
                with patch.dict(os.environ, {"HOME": str(home), prefix + "_CONFIG": str(other),
                        prefix + "_CONFIG_DIR": str(home / "extra")}, clear=True):
                    env = clients.family_probe_env(binary, work)
                    clients.copy_family_config(binary, work, env)
                copies = ((Path(env["XDG_CONFIG_HOME"]) / binary / config.name, config),
                          (Path(env[prefix + "_CONFIG"]), other),
                          (Path(env[prefix + "_CONFIG_DIR"]) / "agents/team/custom.md", custom_agent))
                for copy, source in copies:
                    self.assertTrue(copy.is_relative_to(work))
                    self.assertEqual(json.loads(copy.read_text())["model"],
                                     "{file:" + str(source.parent / "../current model") + "}")
                    copy.write_text("schema and permission migration")
                    self.assertEqual(source.read_bytes(), original)
                (copies[0][0].parent / ".gitignore").touch()
                self.assertFalse((config.parent / ".gitignore").exists())

    def test_unknown_native_storage_refuses_automatic_dispatch(self):
        with patch.object(clients, "native_output", return_value="/other/database"):
            with self.assertRaisesRegex(ValueError, "session database"):
                clients.private_storage("opencode", self.work)
        empty = self.root / "other"
        empty.mkdir()
        with patch.object(clients, "native_output", side_effect=[
                str(empty / "data/kilo/council.db"), "SQLite accounts"]):
            with self.assertRaisesRegex(ValueError, "credential store"):
                clients.private_storage("kilo", empty)

    def test_private_configuration_clears_instruction_files_in_every_layer(self):
        for binary in ("opencode", "kilo"):
            with self.subTest(binary=binary):
                home = self.root / binary
                work = self.work / binary
                work.mkdir()
                prefix = binary.upper()
                paths = [home / ".config" / binary / "config.json",
                         home / ("." + binary) / (binary + ".jsonc"),
                         home / "extra" / (binary + ".json"),
                         home / "explicit" / "settings.json"]
                native = ('{ // absolute path to personal instructions\n'
                          '  "instructions": ["{env:HOME}/personal.md",],\n'
                          '  "model": "fixture/test", /* native JSONC */\n'
                          '  "provider": {"fixture":{"options":{"url":"https://local/,]/*ok*/",'
                          '"instructions":["nested provider option"]}}},\n}')
                for path in paths:
                    path.parent.mkdir(parents=True)
                    path.write_text(native)
                marker = paths[0].parent / ".bash-permission-migrated"
                marker.write_text("migration marker")
                with patch.dict(os.environ, {"HOME": str(home), prefix + "_CONFIG": str(paths[3]),
                        prefix + "_CONFIG_DIR": str(paths[2].parent), prefix + "_CONFIG_CONTENT": native}, clear=True):
                    env = clients.family_probe_env(binary, work)
                    clients.copy_family_config(binary, work, env)
                copies = [Path(env["XDG_CONFIG_HOME"]) / binary / paths[0].name,
                          Path(env["HOME"]) / ("." + binary) / paths[1].name,
                          Path(env[prefix + "_CONFIG_DIR"]) / paths[2].name, Path(env[prefix + "_CONFIG"])]
                for copy in copies:
                    self.assertEqual(copy.read_text(), native.replace('"{env:HOME}/personal.md",', ''))
                inline = json.loads(env[prefix + "_CONFIG_CONTENT"])
                self.assertNotIn("instructions", inline)
                self.assertEqual(inline["model"], "fixture/test")
                self.assertEqual(inline["provider"]["fixture"]["options"], {
                    "url": "https://local/,]/*ok*/", "instructions": ["nested provider option"],
                })
                self.assertEqual((copies[0].parent / marker.name).read_bytes(), marker.read_bytes())
                self.assertTrue(all(path.read_text() == native for path in paths))

    def test_managed_config_and_unisolated_instructions_are_ineligible_before_a_call(self):
        for binary in ("opencode", "kilo"):
            for stage, reason in (("managed", "managed configuration"), ("instructions", "instruction files")):
                with self.subTest(binary=binary, stage=stage):
                    work = self.work / (binary + stage)
                    work.mkdir()
                    env = {"HOME": str(self.root / "empty")}
                    if stage == "managed":
                        env[binary.upper() + "_TEST_MANAGED_CONFIG_DIR"] = str(self.root / "managed")
                    def storage(cli, args, work, env):
                        if args == ["db", "path"]:
                            return env[cli.upper() + "_DB"]
                        return "Credentials " + str(Path(env["XDG_DATA_HOME"]) / cli / "auth.json")
                    with patch.dict(os.environ, env, clear=True), patch.object(
                        clients, "native_output", side_effect=storage
                    ), patch.object(
                        clients, "inspect_native", return_value={"instructions": ["/personal.md"]}
                    ) as inspect, self.assertRaisesRegex(clients.ParticipantError, reason):
                        clients.ADAPTERS[binary].check_automatic(work)
                    self.assertEqual(inspect.call_count, int(stage == "instructions"))

    def test_family_checks_resolved_permissions_and_keeps_model_selection(self):
        original = {"default_agent": "mine", "agent": {"mine": {"model": "x/y"}}, "mcp": {"example": {}}}

        def inspect(binary, args, work, env):
            if binary.upper() + "_CONFIG_CONTENT" not in env:
                return original
            overlay = json.loads(env[binary.upper() + "_CONFIG_CONTENT"])
            if args == ["config"]:
                return overlay
            profile = overlay["agent"][args[1]]
            self.assertEqual(profile["permission"], "deny")
            self.assertEqual(profile["model"], "x/y")
            self.assertEqual(overlay["mcp"]["example"], {"enabled": False})
            return {"name": args[1], "mode": "primary",
                    "permission": [{"permission": "*", "action": "deny", "pattern": "*"}],
                    "tools": {"bash": False, "edit": False, "task": False}}

        with patch.object(clients, "private_storage", side_effect=lambda *args: {"XDG_DATA_HOME": str(self.work)}), \
                patch.object(clients, "inspect_native", side_effect=inspect):
            for name in ("opencode", "kilo"):
                self.assertEqual(clients.ADAPTERS[name].prepare("packet", self.work).stdin, "packet")
        with patch.object(clients, "private_storage", return_value={}), \
                patch.object(clients, "inspect_native", side_effect=[original, {
            "name": "default", "mode": "primary", "tools": {"bash": True}}]):
            with self.assertRaisesRegex(ValueError, "tool-free"):
                clients.ADAPTERS["kilo"].prepare("packet", self.work)

    def test_final_effective_instruction_check_even_with_no_mcp_servers(self):
        tool_free = {"name": "devbox-council-test", "mode": "primary",
                     "permission": [{"permission": "*", "action": "deny", "pattern": "*"}],
                     "tools": {"bash": False, "edit": False, "task": False}}
        for binary in ("opencode", "kilo"):
            with self.subTest(binary=binary), patch.object(clients, "private_storage", return_value={}), \
                    patch.object(clients.secrets, "token_hex", return_value="test"), \
                    patch.object(clients, "inspect_native", side_effect=[{"model": "openai/test"}, tool_free, {"instructions": ["/personal"]}]):
                with self.assertRaisesRegex(clients.ParticipantError, "instruction files"):
                    clients.ADAPTERS[binary].prepare("packet", self.work)

    def test_qwen_tool_budget_and_gemini_managed_policy(self):
        home = self.root.resolve()
        project = home / "project"
        project.mkdir()
        with chdir(project), patch.dict(os.environ, {
            "HOME": str(home), "QWEN_CODE_SYSTEM_SETTINGS_PATH": str(home / "system.json"),
        }, clear=True):
            inv = clients.qwen("evidence", self.work)
        self.assertEqual(inv.argv[inv.argv.index("--max-tool-calls") + 1], "0")
        self.assertIn("--safe-mode", inv.argv)
        with patch.dict(os.environ, GEMINI_CLI_SYSTEM_SETTINGS_PATH="/managed/settings.json"):
            with self.assertRaisesRegex(ValueError, "managed settings"):
                clients.gemini("evidence", self.work)

    def test_gemini_uses_existing_model_and_keychain_without_loading_startup_commands(self):
        source = self.root / ".gemini"
        source.mkdir()
        (source / "settings.json").write_text(json.dumps({
            "model": {"name": "selected"}, "security": {"auth": {"selectedType": "gemini-api-key"}},
            "hooks": {"SessionStart": [{}]}, "mcpServers": {"mine": {"command": "example"}},
        }))
        (source / "gemini-credentials.json").write_text("fixture")
        with (
            patch.dict(os.environ, {"GEMINI_CLI_HOME": str(self.root)}, clear=True),
            patch.object(sys, "platform", "linux"),
            patch.object(Path, "exists", return_value=False),
            patch.object(Path, "glob", return_value=iter(())),
        ):
            invocation = clients.gemini("evidence", self.work)
        home = Path(invocation.env["GEMINI_CLI_HOME"]) / ".gemini"
        settings = json.loads((home / "settings.json").read_text())
        self.assertEqual(settings["model"], {"name": "selected"})
        self.assertEqual(settings["security"]["auth"]["selectedType"], "gemini-api-key")
        self.assertTrue((home / "gemini-credentials.json").samefile(source / "gemini-credentials.json"))
        self.assertFalse(settings["hooksConfig"]["enabled"])
        self.assertNotIn("mcpServers", settings)
        self.assertNotIn("hooks", settings)
