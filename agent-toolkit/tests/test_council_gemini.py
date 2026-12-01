import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council
import council_other as clients
import council_transport as transport


class GeminiCouncil(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.enterContext(contextlib.chdir(self.root))
        self.source = self.root / "profile/.gemini"
        self.source.mkdir(parents=True)
        self.oauth = self.source / "oauth_creds.json"
        self.enterContext(patch.dict(os.environ, {"PATH": temp, "GEMINI_CLI_HOME": str(self.source.parent)},
                                     clear=True))
        flags = " ".join(clients.ADAPTERS["gemini"].required_flags)
        binary = self.root / "gemini"
        binary.write_text(
            "#!/usr/bin/python3\n"
            "import json, os, sys\nfrom pathlib import Path\n"
            "if '--version' in sys.argv:\n    print('0.71.1')\n"
            f"elif '--help' in sys.argv:\n    print({flags!r})\n"
            "else:\n"
            "    cache = Path(os.environ['GEMINI_CLI_HOME']) / '.gemini/oauth_creds.json'\n"
            "    token = json.loads(cache.read_bytes())['refresh_token']\n"
            "    refreshed = cache.with_suffix('.tmp')\n"
            "    refreshed.write_text(json.dumps({'refresh_token': token + '-rotated'}))\n"
            "    refreshed.replace(cache)\n"
            "    print(json.dumps({'response': 'ok'}))\n"
            "    sys.exit(int(os.environ.get('FIXTURE_STATUS', 0)))\n")
        binary.chmod(0o755)

    def test_managed_settings_block_mixed_start_before_either_call(self):
        Path("brief.md").write_text("Choose a batch size.")
        with patch.dict(os.environ, {"GEMINI_CLI_SYSTEM_SETTINGS_PATH": "/managed/settings.json"}):
            details = transport.probe("gemini")
            self.assertTrue(details["available"])
            self.assertFalse(details["automatic"])
            self.assertIn("--manual gemini", details["reason"])
            with self.assertRaisesRegex(transport.ParticipantError, "managed"):
                clients.gemini("evidence", self.root)

            def probe(name, *, manual=False):
                if name == "gemini":
                    return transport.probe(name, manual=manual)
                return {"available": True, "automatic": True, "version": "test 1.0", "reason": ""}

            with (patch.object(council, "probe", side_effect=probe),
                  patch.object(council, "run_participant") as called,
                  contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(council.main(["start", "--brief", "brief.md", "--participants", "codex,gemini"]), 1)
                called.assert_not_called()
            state = json.loads(next(Path("decisions").glob("*/state.json")).read_text())
            self.assertEqual((state["status"], state["used"]), ("blocked", 0))

    def test_comments_preserve_strings_and_allowlist(self):
        model = 'https://example.test/"name"/*literal*/'
        raw = '{"model": ' + json.dumps({"name": model}) + ', // first\n' + (
            '/* "hooks": {},\n multiline **/ "modelConfigs":{"item":"//x"},'
            '"security":{"auth":{"selectedType":"oauth-personal"}}, "hooks":{"bad":true}}')
        settings = self.source / "settings.json"
        settings.write_text(raw)
        work = self.root / "turn"
        work.mkdir()
        inv = clients.gemini("packet", work)
        selected = json.loads((Path(inv.env["GEMINI_CLI_HOME"]) / ".gemini/settings.json").read_text())
        self.assertEqual(selected["model"]["name"], model)
        self.assertEqual(selected["modelConfigs"], {"item": "//x"})
        self.assertEqual(selected["security"]["auth"]["selectedType"], "oauth-personal")
        self.assertNotIn("hooks", selected)
        self.assertFalse(selected["hooksConfig"]["enabled"])
        policy = Path(inv.argv[inv.argv.index("--admin-policy") + 1]) / "council.toml"
        self.assertEqual(tomllib.loads(policy.read_text())["rule"],
                         [{"toolName": "*", "decision": "deny", "priority": 999}])
        self.assertEqual(settings.read_text(), raw)

    def test_personal_gemma_router_requires_manual_before_dispatch(self):
        router = {"enabled": True, "autoStartServer": True, "binaryPath": "/private/local-router"}
        settings = self.source / "settings.json"
        settings.write_text(json.dumps({"experimental": {"gemmaModelRouter": router}}))
        details = transport.probe("gemini")
        self.assertTrue(details["available"])
        self.assertIn("Gemma model router", details["reason"])
        self.assertIn("--manual gemini", details["reason"])
        self.assertNotIn(router["binaryPath"], details["reason"])
        self.assertEqual(transport.probe("gemini", manual=True)["reason"], "Manual relay selected.")
        with patch.object(transport, "execute") as execute:
            with self.assertRaisesRegex(transport.ParticipantError, "Gemma model router"):
                transport.run_participant("gemini", "unused packet", self.root / "router-call")
            execute.assert_not_called()
        router["enabled"] = False
        settings.write_text(json.dumps({"experimental": {"gemmaModelRouter": router}}))
        self.assertTrue(transport.probe("gemini")["automatic"])

    def test_vertex_subject_check_uses_the_effective_auth_and_adc(self):
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        lower = upper.lower()
        default = self.source.parent / ".config/gcloud/application_default_credentials.json"
        default.parent.mkdir(parents=True)
        external = {"type": "external_account", "credential_source": {"file": "private/subject-token"}}
        default.write_text(json.dumps({"type": "impersonated_service_account", "source_credentials":
                                      {"type": "impersonated_service_account", "source_credentials": external}}))
        good = self.root / "stable.json"
        good.write_text(json.dumps({"type": "external_account", "credential_source": {"file": "/absolute/token"}}))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.source.parent),
                                                 "GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        (self.source / "settings.json").write_text('{"security":{"auth":{"selectedType":"${AUTH_TYPE:-vertex-ai}"}}}')
        for name, env, dotenv, automatic in (
                ("default", {}, "", False),
                ("lower", {upper: "", lower: os.path.relpath(default)}, "", False),
                ("dotenv", {lower: str(good)}, f"{upper}={default}\n", False),
                ("export", {upper: good.name}, f"{upper}={default}\n{lower}=ignored/relative\n", True),
                ("override", {"GEMINI_CLI_AUTH_OVERRIDE": "gemini-api-key"}, "", True),
                ("setting", {"AUTH_TYPE": "gemini-api-key", "GOOGLE_GENAI_USE_VERTEXAI": "true"}, "", True),
                ("express", {}, "GOOGLE_API_KEY=fixture-key\n", True)):
            with self.subTest(name=name), patch.dict(os.environ, env):
                (self.source / ".env").write_text(dotenv)
                result = transport.probe("gemini")
                self.assertEqual(result["automatic"], automatic, result)
                if not automatic:
                    self.assertIn("subject token", result["reason"])
                    self.assertNotIn("private/", result["reason"])
                    with patch.object(transport, "execute") as execute:
                        with self.assertRaisesRegex(transport.ParticipantError, "subject token.*--manual gemini"):
                            transport.run_participant("gemini", "unused packet", self.root / name)
                        execute.assert_not_called()

    def test_code_assist_only_checks_enabled_executable_candidates(self):
        self.oauth.write_text(json.dumps({"type": "external_account", "audience": "fixture",
            "credential_source": {"executable": {"command": "/fixture/helper", "output_file": "cached.json"}}}))
        (self.source / "settings.json").write_text('{"security":{"auth":{"selectedType":"oauth-personal"}}}')
        with patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}):
            self.assertTrue(transport.probe("gemini")["automatic"])
            (self.source / ".env").write_text("GOOGLE_EXTERNAL_ACCOUNT_ALLOW_EXECUTABLES=1\n")
            self.assertIn("executable", transport.probe("gemini")["reason"])
            with self.assertRaisesRegex(transport.ParticipantError, "executable.*--manual gemini"):
                transport.run_participant("gemini", "fixture", self.root / "helper", before_dispatch=self.fail)
            with patch.dict(os.environ, GOOGLE_GENAI_USE_GCA="true", GOOGLE_CLOUD_ACCESS_TOKEN="test"):
                self.assertTrue(transport.probe("gemini")["automatic"])

    def test_compute_migration_precedes_auth_inference_and_preserves_explicit_methods(self):
        adc = self.root / "fallback.json"
        subject = {"file": "relative/subject"}
        external = {"type": "external_account", "audience": "fixture", "credential_source": subject}
        adc.write_text(json.dumps(external))
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        env = {"GOOGLE_GENAI_USE_VERTEXAI": "true", "GEMINI_CLI_USE_COMPUTE_ADC": "true",
               upper.lower(): str(adc)}
        for selected, overrides, automatic in (
                (None, {}, True), ("cloud-shell", {"GEMINI_CLI_USE_COMPUTE_ADC": "", "CLOUD_SHELL": "true"}, True),
                ("vertex-ai", {}, False), ("gateway", {}, False),
                (None, {upper: str(adc)}, False),
                (None, {upper: str(adc), "GOOGLE_GENAI_USE_GCA": "true", "GOOGLE_CLOUD_ACCESS_TOKEN": "test"}, True)):
            with self.subTest(selected=selected, overrides=overrides), patch.dict(os.environ, env | overrides):
                (self.source / "settings.json").write_text(json.dumps(
                    {"security": {"auth": {"selectedType": selected} if selected else {}}}))
                result = transport.probe("gemini")
                self.assertEqual(result["automatic"], automatic, result)
        (self.source / "settings.json").write_text("{}")
        with patch.dict(os.environ, env | {upper: str(adc)}):
            # Code Assist skips an unreadable or unusable cached ADC and tries metadata.
            adc.write_text(json.dumps({"type": "external_account", "credential_source": subject}))
            self.assertTrue(transport.probe("gemini")["automatic"])
            adc.unlink()
            self.assertTrue(transport.probe("gemini")["automatic"])

    def test_dotenv_selects_single_file_and_keeps_only_native_provider_records(self):
        file = self.source / ".env"
        raw = ("# local profile\r\nexport GEMINI_API_KEY = 'quoted#secret' # comment\r\n"
               "GEMINI_SYSTEM_MD=private/custom-system.md\r\nNODE_OPTIONS=--inspect\r\n"
               "GOOGLE_GEMINI_BASE_URL: `http://localhost:1234`\r\n"
               "GEMINI_MODEL=first\r\nGEMINI_MODEL=second\r\n")
        file.write_bytes(raw.encode())
        (self.source.parent / ".env").write_text("GOOGLE_API_KEY=other-home-key\nGEMINI_MODEL=excluded\n")
        (self.source / "settings.json").write_text(json.dumps({
            "advanced": {"excludedEnvVars": ["GEMINI_MODEL"], "ignoreLocalEnv": True},
            "security": {"auth": {"selectedType": "gemini-api-key"}, "folderTrust": {"enabled": False}}
        }))
        Path(".env").write_text("GOOGLE_API_KEY=project-key\n")
        for name, expected in [
                ("specific", "export GEMINI_API_KEY = 'quoted#secret'\n"
                             "GOOGLE_GEMINI_BASE_URL: `http://localhost:1234`\n"
                             "GEMINI_MODEL=first\nGEMINI_MODEL=second\n"),
                ("fallback", "GOOGLE_API_KEY=other-home-key\n")]:
            work = self.root / name
            work.mkdir()
            inv = clients.gemini("packet", work)
            self.assertEqual((work / ".env").read_text(), "")
            snapshot = work / ".gemini/.env"
            self.assertEqual(snapshot.read_text(), expected)
            self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
            self.assertNotIn("secret", repr((inv.argv, inv.env)))
            trust = Path(inv.env["GEMINI_CLI_HOME"]) / ".gemini/trustedFolders.json"
            self.assertEqual(json.loads(trust.read_text()), {str(work): "TRUST_FOLDER"})
            self.assertFalse((self.source / trust.name).exists())
            if name == "specific":
                self.assertEqual(file.read_bytes(), raw.encode())
                file.unlink()

    def test_workspace_or_ancestor_selection_is_manual_at_probe_and_dispatch(self):
        home_env = self.source / ".env"
        home_env.write_text("GEMINI_API_KEY=fixture-personal")
        project = self.root / "project"
        nested = project / "src"
        nested.mkdir(parents=True)
        self.enterContext(contextlib.chdir(nested))
        (self.source / "trustedFolders.json").write_text(json.dumps({str(project): "TRUST_FOLDER"}))
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        for i, relative in enumerate((".gemini/.env", ".env", "src/.gemini/.env", "src/.env",
                                      "src/.gemini/settings.json")):
            with self.subTest(relative=relative):
                path = project / relative
                path.parent.mkdir(exist_ok=True)
                self.assertTrue(transport.probe("gemini")["automatic"])
                path.write_text('{"model":{"name":"fixture-work"}}' if relative.endswith("json")
                                else "GEMINI_API_KEY=fixture-work")
                details = transport.probe("gemini")
                self.assertTrue(details["available"])
                self.assertFalse(details["automatic"])
                self.assertIn("--manual gemini", details["reason"])
                self.assertNotIn("fixture-", details["reason"])
                with patch.object(transport, "execute") as execute:
                    with self.assertRaisesRegex(transport.ParticipantError, "--manual gemini"):
                        transport.run_participant("gemini", "packet", self.root / f"call-{i}")
                    execute.assert_not_called()
                path.unlink()

    def test_dotenv_found_at_home_ancestor_is_a_supported_profile(self):
        project = self.source.parent / "workspace/project"
        project.mkdir(parents=True)
        self.enterContext(contextlib.chdir(project))
        (self.source / "settings.json").write_text('{"advanced":{"excludedEnvVars":["GEMINI_MODEL"]}}')
        (self.source.parent / ".env").write_text("GEMINI_API_KEY=fallback\nGEMINI_MODEL=ignored\n")
        (self.source / ".env").write_text("GEMINI_API_KEY=specific\nGEMINI_MODEL=selected\n")
        self.assertIn("--manual gemini", transport.probe("gemini")["reason"])
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        for name, expected in (("specific", "GEMINI_API_KEY=specific\nGEMINI_MODEL=selected\n"),
                               ("fallback", "GEMINI_API_KEY=fallback\n")):
            with self.subTest(name=name):
                work = self.root / name
                work.mkdir()
                clients.gemini("packet", work)
                self.assertEqual((work / ".gemini/.env").read_text(), expected)
                if name == "specific":
                    (self.source / ".env").unlink()

    def test_relative_home_with_ignore_local_env_does_not_hide_an_outer_dotenv(self):
        project = self.source.parent / "workspace/project"
        project.mkdir(parents=True)
        self.enterContext(contextlib.chdir(project))
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_HOME": "../..", "GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        (self.source / "settings.json").write_text('{"advanced":{"ignoreLocalEnv":true}}')
        (self.source.parent / ".env").write_text("GEMINI_API_KEY=fixture-personal\n")
        self.assertTrue(transport.probe("gemini")["automatic"])
        outer = self.root / ".gemini"
        outer.mkdir()
        (outer / ".env").write_text("GEMINI_API_KEY=fixture-work\n")
        self.assertIn("--manual gemini", transport.probe("gemini")["reason"])
        with self.assertRaisesRegex(transport.ParticipantError, "--manual gemini"):
            clients.gemini("packet", self.root / "call")

    def test_custom_home_path_containing_dot_gemini_exempts_generic_dotenv_from_exclusions(self):
        custom = self.root / ".gemini-profile"
        (custom / ".gemini").mkdir(parents=True)
        (custom / ".gemini/settings.json").write_text('{"advanced":{"excludedEnvVars":["GEMINI_API_KEY"]}}')
        (custom / ".env").write_text("GEMINI_API_KEY=fixture-work\n")
        with patch.dict(os.environ, {"GEMINI_CLI_HOME": str(custom)}):
            work = self.root / "turn"
            work.mkdir()
            clients.gemini("packet", work)
            self.assertEqual((work / ".gemini/.env").read_text(), "GEMINI_API_KEY=fixture-work\n")

    def test_ambiguous_dotenv_requires_manual_in_probe_before_spending_a_call(self):
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        (self.source / "settings.json").write_text('{"model":{"name":"${CUSTOM_MODEL:-other}"}}')
        for raw in ('NOTE="multiline\nGEMINI_API_KEY=secret\n"\n',
                    "GOOGLE_APPLICATION_CREDENTIALS=relative-secret-key.json",
                    "CUSTOM_MODEL=secret-selected-model", "GOOGLE_UNRECOGNIZED_ROUTE=secret",
                    "# alternate newline\u2028GOOGLE_GEMINI_BASE_URL=secret"):
            with self.subTest(raw=raw):
                (self.source / ".env").write_text(raw)
                details = transport.probe("gemini")
                self.assertTrue(details["available"])
                self.assertFalse(details["automatic"])
                self.assertIn("--manual gemini", details["reason"])
                self.assertNotIn("secret", details["reason"])

    def test_explicit_workspace_restrictions_gate_dotenv_profile(self):
        (self.source / ".env").write_text("GEMINI_API_KEY=sample")
        for key, value in [("GEMINI_RESTRICTED_MODE", "true"), ("GEMINI_CLI_TRUST_WORKSPACE", "false"),
                           ("GEMINI_CLI_TRUSTED_FOLDERS_PATH", "/elsewhere/trust.json")]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                details = transport.probe("gemini")
                self.assertTrue(details["available"])
                self.assertFalse(details["automatic"])
                self.assertIn("trust", details["reason"])

    def test_trust_dependent_absence_of_dotenv_requires_manual_before_dispatch(self):
        project = self.root / "project"
        project.mkdir()
        self.enterContext(contextlib.chdir(project))
        (self.source / ".env").write_text("GEMINI_API_KEY=private-key\n")
        for trust in ({}, {"GEMINI_CLI_TRUST_WORKSPACE": "false"}):
            with self.subTest(trust=trust), patch.dict(os.environ, trust):
                result = transport.probe("gemini")
                self.assertTrue(result["available"], result)
                self.assertIn("--manual gemini", result["reason"])
                with patch.object(transport, "execute") as execute:
                    with self.assertRaisesRegex(transport.ParticipantError, "workspace trust"):
                        transport.run_participant("gemini", "unused packet", project / ("call" + str(len(trust))))
                    execute.assert_not_called()
        (self.source / ".env").unlink()
        self.assertTrue(transport.probe("gemini")["automatic"])

    def test_unsupported_native_gateway_is_manual_instead_of_switching_providers(self):
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        (self.source / ".env").write_text("GEMINI_API_KEY=sample\nGOOGLE_GEMINI_BASE_URL=http://127.0.0.1:1\n")
        details = transport.probe("gemini")
        self.assertFalse(details["automatic"])
        self.assertIn("gateway", details["reason"])
        self.assertIn("--manual gemini", details["reason"])
        with patch.dict(os.environ, {"GOOGLE_GEMINI_BASE_URL": ""}):
            self.assertTrue(transport.probe("gemini")["automatic"])

    def test_gateway_without_dotenv_is_blocked_before_dispatch(self):
        for i, (settings, env) in enumerate((
                ({}, {"GOOGLE_GEMINI_BASE_URL": "http://127.0.0.1:1", "GEMINI_API_KEY": "sample"}),
                ({"selectedType": "gateway"}, {}),
                ({"selectedType": "gemini-api-key"}, {"GEMINI_CLI_AUTH_OVERRIDE": "gateway"}),
                ({"selectedType": "${COUNCIL_AUTH}"}, {"COUNCIL_AUTH": "gateway"}),
                ({"selectedType": "gateway"}, {"GEMINI_CLI_AUTH_OVERRIDE": "not-a-method"}))):
            with self.subTest(settings=settings, env=env), patch.dict(os.environ, env):
                (self.source / "settings.json").write_text(json.dumps({"security": {"auth": settings}}))
                details = transport.probe("gemini")
                self.assertTrue(details["available"])
                self.assertFalse(details["automatic"])
                self.assertIn("--manual gemini", details["reason"])
                records = self.root / f"call-{i}"
                with patch.object(transport, "execute") as execute:
                    with self.assertRaisesRegex(transport.ParticipantError, "gateway"):
                        transport.run_participant("gemini", "fixture packet", records)
                    execute.assert_not_called()

        (self.source / "settings.json").write_text('{"security":{"auth":{"selectedType":"gateway","useExternal":true}}}')
        self.assertTrue(transport.probe("gemini")["automatic"])

    def test_probe_and_turn_preserve_exported_adc_and_disable_prompt_file_switches(self):
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        self.oauth.write_text('{"refresh_token":"fixture"}')
        credentials = self.root / "fixture ADC.json"
        credentials.write_text('{"type":"authorized_user"}')
        original = transport.execute
        native_calls = []

        def check(argv, work, env, *args):
            native_calls.append(argv[1])
            self.assertNotEqual(Path(work), self.root)
            self.assertEqual(env["GEMINI_SYSTEM_MD"], "false")
            self.assertEqual(env["GEMINI_WRITE_SYSTEM_MD"], "false")
            self.assertEqual(Path(env[spelling]), credentials)
            self.assertNotIn(str(credentials), argv)
            return original(argv, work, env, *args)

        for spelling in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
            with self.subTest(spelling=spelling), patch.dict(os.environ, {
                    spelling: credentials.name, "GEMINI_SYSTEM_MD": str(self.root / "input.md"),
                    "GEMINI_WRITE_SYSTEM_MD": str(self.root / "output.md")
            }), patch.object(transport, "execute", side_effect=check):
                # An exported credential takes precedence over the file.
                (self.source / ".env").write_text(f"{spelling}=ignored-relative-path\n")
                native_calls.clear()
                self.assertTrue(transport.probe("gemini")["automatic"])
                self.assertEqual(transport.run_participant("gemini", "packet", self.root / spelling), "ok")
                self.assertEqual(native_calls, ["--version", "--help", "--skip-trust"])

    def test_encrypted_store_migration_is_left_to_native_profile(self):
        legacy = b'{"refresh_token":"fixture"}'
        self.oauth.write_bytes(legacy)
        settings = self.source / "settings.json"
        settings.write_text('{"security":{"folderTrust":{"enabled":false}}}')
        for location in ("shell", "dotenv"):
            with self.subTest(location=location):
                env = {"GEMINI_FORCE_ENCRYPTED_FILE_STORAGE": "true"} if location == "shell" else {}
                if location == "dotenv":
                    (self.source / ".env").write_text("GEMINI_FORCE_ENCRYPTED_FILE_STORAGE=true\n")
                with patch.dict(os.environ, env):
                    info = transport.probe("gemini")
                    self.assertTrue(info["available"])
                    self.assertFalse(info["automatic"])
                    self.assertIn("migration", info["reason"])
                    with self.assertRaisesRegex(transport.ParticipantError, "--manual gemini"):
                        transport.run_participant("gemini", "packet", self.root / location)
                self.assertEqual(self.oauth.read_bytes(), legacy)
                self.assertFalse((self.source / "gemini-credentials.json").exists())
        with patch.dict(os.environ, GEMINI_API_KEY="unused-fixture-key"):
            self.assertTrue(transport.probe("gemini")["automatic"])
            self.assertEqual(self.oauth.read_bytes(), legacy)
        self.oauth.unlink()
        (self.source / "gemini-credentials.json").write_text("fixture migrated store")
        self.assertTrue(transport.probe("gemini")["automatic"])

    def test_native_atomic_refresh_survives_failure_and_next_turn(self):
        self.oauth.write_text('{"refresh_token":"first"}')
        self.oauth.chmod(0o600)
        with patch.dict(os.environ, {"FIXTURE_STATUS": "7"}):
            with self.assertRaisesRegex(transport.ParticipantError, "exited 7"):
                transport.run_participant("gemini", "packet", self.root / "call-1")
        self.assertEqual(json.loads(self.oauth.read_bytes())["refresh_token"], "first-rotated")
        self.assertEqual(transport.run_participant("gemini", "second packet", self.root / "call-2"), "ok")
        self.assertEqual(json.loads(self.oauth.read_bytes())["refresh_token"], "first-rotated-rotated")
        self.assertEqual(stat.S_IMODE(self.oauth.stat().st_mode), 0o600)
        self.assertEqual(list(self.source.iterdir()), [self.oauth])

    def test_external_relogin_wins_and_rotated_secret_is_recoverable(self):
        self.oauth.write_text('{"refresh_token":"before"}')
        private = self.root / "private"
        with self.assertRaisesRegex(transport.ParticipantError, "available at") as conflict:
            with clients.gemini_oauth(self.oauth, private):
                with self.assertRaisesRegex(transport.ParticipantError, "Another Gemini council turn"):
                    with clients.gemini_oauth(self.oauth, self.root / "concurrent"):
                        self.fail("competing council turn started")
                newest = self.source / "login.tmp"
                newest.write_text('{"refresh_token":"new-login"}')
                newest.replace(self.oauth)
                private.write_text('{"refresh_token":"rotated"}')
        recovery = next(self.source.glob(".council-oauth-recovery-*"))
        self.assertIn(str(recovery), str(conflict.exception))
        self.assertEqual(json.loads(self.oauth.read_bytes())["refresh_token"], "new-login")
        self.assertEqual(json.loads(recovery.read_bytes())["refresh_token"], "rotated")
        self.assertEqual(stat.S_IMODE(recovery.stat().st_mode), 0o600)

    def test_unchanged_cache_preserves_a_concurrent_login_and_file_metadata(self):
        self.oauth.write_text('{"refresh_token":"before"}')
        with clients.gemini_oauth(self.oauth, self.root / "private"):
            self.oauth.write_text('{"refresh_token":"external"}')
            updated = self.oauth.stat()
        self.assertEqual(self.oauth.stat().st_ctime_ns, updated.st_ctime_ns)
        self.assertEqual(json.loads(self.oauth.read_bytes())["refresh_token"], "external")
        self.assertEqual(list(self.source.iterdir()), [self.oauth])


@unittest.skipUnless(os.environ.get("COUNCIL_TEST_NATIVE_GEMINI") == "1",
                     "requires Gemini CLI 0.71.1 and an offline container with loopback")
class NativeGemini(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.chdir(self.root))
        self.config = self.root / "home/.gemini"
        self.config.mkdir(parents=True)
        self.marker = "fixture-custom-system-instruction"
        self.prompt = self.root / "system.md"
        self.prompt.write_text(self.marker)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.config.parent), "PATH": os.environ["PATH"]},
                                     clear=True))
        self.assertEqual(subprocess.check_output(["gemini", "--version"], text=True).strip(), "0.71.1")
        self.file_destinations = {
            "GEMINI_WRITE_SYSTEM_MD": self.root / "export.md", "GEMINI_DEBUG_LOG_FILE": self.root / "debug.log",
            "GEMINI_CLI_ACTIVITY_LOG_TARGET": self.root / "activity.log", "GEMINI_CONTEXT_TRACE_DIR": self.root / "trace",
            "GEMINI_TELEMETRY_OUTFILE": self.root / "telemetry.log",
        }
        os.environ.update({key: str(path) for key, path in self.file_destinations.items()})
        os.environ.update(GEMINI_SYSTEM_MD=str(self.prompt), GEMINI_TELEMETRY_ENABLED="true",
                          GEMINI_TELEMETRY_LOG_PROMPTS="true")
        self.hook = self.root / "hook-ran"
        self.mcp = self.root / "mcp-started"
        (self.config / "settings.json").write_text(json.dumps({
            "security": {"auth": {"selectedType": "gemini-api-key"}},
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"touch {self.hook}"}]}]},
            "mcpServers": {"fixture": {"command": "touch", "args": [str(self.mcp)]}},
        }))
        self.received = []
        received = self.received
        self.tool_requests = []
        tool_requests = self.tool_requests

        class Provider(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                received.append((self.path, self.headers, b""))
                self.send_error(404)

            def do_POST(self):
                request = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                received.append((self.path, self.headers, request))
                if self.path.endswith(":loadCodeAssist"):
                    self.send_error(403)
                    return
                if self.path == "/token":
                    data = {"access_token": "offline-access", "token_type": "Bearer", "expires_in": 3600,
                            "issued_token_type": "urn:ietf:params:oauth:token-type:access_token"}
                else:
                    part = ({"functionCall": tool_requests.pop()} if tool_requests and "GenerateContent" in self.path
                            else {"text": "fixture reply"})
                    if "gemma3-1b-gpu-custom:" in self.path:
                        part = {"text": json.dumps({"model_choice": "flash", "reasoning": "Offline fixture."})}
                    data = {"candidates": [{"content": {"role": "model", "parts": [part]},
                                            "finishReason": "STOP"}]}
                stream = "streamGenerateContent" in self.path
                body = (("data: " + json.dumps(data) + "\n\n") if stream else json.dumps(data)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.endpoint = f"http://127.0.0.1:{server.server_port}"

    def assert_profile_isolated(self):
        self.assertTrue(all(self.marker.encode() not in body for _, _, body in self.received))
        for path in (*self.file_destinations.values(), self.hook, self.mcp):
            self.assertFalse(path.exists(), path)

    def external_account(self, subject):
        return {
            "type": "external_account", "audience": "//iam.googleapis.com/projects/1/locations/global/fixture",
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt", "token_url": self.endpoint + "/token",
            "credential_source": {"file": str(subject)}, "project_id": "fixture-project",
        }

    def test_untrusted_project_does_not_load_the_only_personal_dotenv(self):
        project = self.root / "untrusted-project"
        project.mkdir()
        self.enterContext(contextlib.chdir(project))
        (self.config / "settings.json").write_text(
            '{"security":{"folderTrust":{"enabled":true},"auth":{"selectedType":"gemini-api-key"}}}')
        (self.config / ".env").write_text(f"GEMINI_API_KEY=trusted-only\nGOOGLE_GEMINI_BASE_URL={self.endpoint}\n")
        argv = ["gemini", "--prompt", "Choose a size.", "--output-format", "json"]
        env = {"HOME": str(self.config.parent), "PATH": os.environ["PATH"]}
        direct = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
        self.assertNotEqual(direct.returncode, 0)
        self.assertFalse(self.received)
        self.assertIn("--manual gemini", transport.probe("gemini")["reason"])
        with self.assertRaisesRegex(transport.ParticipantError, "--manual gemini"):
            transport.run_participant("gemini", "unused packet", self.root / "call")
        self.assertFalse(self.received)
        trusted = subprocess.run(argv, env=env | {"GEMINI_CLI_TRUST_WORKSPACE": "true"}, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=45)
        self.assertEqual(trusted.returncode, 0, trusted.stderr[-1000:])
        self.assertTrue(self.received)
        self.assertTrue(all(h.get("x-goog-api-key") == "trusted-only" for _, h, _ in self.received))

    def test_loopback_provider_preserves_dotenv_and_shell_precedence(self):
        self.enterContext(patch.dict(os.environ, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}))
        config = self.config
        endpoint = self.endpoint
        for name, key, file_endpoint, env in [
                ("profile", "sample#file", endpoint, {}),
                ("shell", "sample#shell", "http://127.0.0.1:1",
                 {"GEMINI_API_KEY": "sample#shell", "GOOGLE_GEMINI_BASE_URL": endpoint}),
                ("vertex", "sample#vertex", endpoint, {})]:
            with self.subTest(name=name), patch.dict(os.environ, env):
                raw = ("export GEMINI_API_KEY='sample#file' # dotenv comment\n"
                       f'GOOGLE_GEMINI_BASE_URL="{file_endpoint}"\n'
                       'GEMINI_CLI_CUSTOM_HEADERS="x-council: fixture#header"\n'
                       'GEMINI_MODEL=gemini-2.5-flash\nGEMINI_SYSTEM_MD=/missing/council-custom.md\n')
                if name == "vertex":
                    # Infer Vertex auth from the profile before parsing --skip-trust.
                    (config / "settings.json").unlink()
                    raw = (raw.replace("GEMINI_API_KEY='sample#file'", "GOOGLE_API_KEY='sample#vertex'")
                           .replace("GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL")
                           + "GOOGLE_GENAI_USE_VERTEXAI=true\n")
                (config / ".env").write_text(raw)
                self.assertTrue(transport.probe("gemini")["automatic"])
                self.received.clear()
                records = self.root / name
                self.assertEqual(transport.run_participant("gemini", "Choose a size.", records, timeout=45),
                                 "fixture reply")
                self.assertTrue(any("gemini-2.5-flash:" in path for path, _, _ in self.received))
                self.assertTrue(all(h.get("x-goog-api-key") == key and h.get("x-council") == "fixture#header"
                                    for _, h, _ in self.received))
                self.assert_profile_isolated()
                self.assertEqual((config / ".env").read_text(), raw)
                for log in records.iterdir():
                    self.assertNotIn(key.encode(), log.read_bytes())

    def test_relative_vertex_adc_is_read_from_the_callers_directory(self):
        # Exercise the packaged Google SDK with a loopback token exchange.
        (self.config / "settings.json").unlink()
        subject = self.root / "subject"
        subject.write_text("offline-subject")
        adc = self.root / "fixture adc.json"
        account = self.external_account(subject.name)
        adc.write_text(json.dumps(account))
        env = {"HOME": str(self.config.parent), "PATH": os.environ["PATH"], "GEMINI_CLI_TRUST_WORKSPACE": "true",
               "GOOGLE_APPLICATION_CREDENTIALS": adc.name, "GOOGLE_GENAI_USE_VERTEXAI": "true",
               "GOOGLE_CLOUD_PROJECT": "fixture-project", "GOOGLE_CLOUD_LOCATION": "us-central1",
               "GOOGLE_VERTEX_BASE_URL": self.endpoint, "GEMINI_MODEL": "gemini-2.5-flash"}
        direct = subprocess.run(["gemini", "--prompt", "Choose a size.", "--output-format", "json"], env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
        self.assertEqual(direct.returncode, 0, direct.stderr[-1500:])
        self.assertTrue(any(path == "/token" and b"offline-subject" in body for path, _, body in self.received))
        self.received.clear()
        with patch.dict(os.environ, env):
            self.assertIn("subject token", transport.probe("gemini")["reason"])
            with self.assertRaisesRegex(transport.ParticipantError, "--manual gemini"):
                transport.run_participant("gemini", "unused packet", self.root / "relative-subject")
            self.assertFalse(self.received)
            # Gemini passes GOOGLE_API_KEY explicitly to the SDK. Even with a
            # project and location set, this skips the configured ADC.
            with patch.dict(os.environ, {"GOOGLE_API_KEY": "fixture-express"}):
                self.assertTrue(transport.probe("gemini")["automatic"])
                self.assertEqual(transport.run_participant("gemini", "Choose a size.", self.root / "express",
                                                           timeout=45), "fixture reply")
                self.assertTrue(self.received)
                self.assertTrue(all(path != "/token" and h.get("x-goog-api-key") == "fixture-express"
                                    for path, h, _ in self.received))
            self.received.clear()
            account["credential_source"]["file"] = str(subject)
            adc.write_text(json.dumps(account))
            self.assertTrue(transport.probe("gemini")["automatic"])
            records = self.root / "adc-call"
            self.assertEqual(transport.run_participant("gemini", "Choose a size.", records, timeout=45),
                             "fixture reply")
        self.assertTrue(any(path == "/token" and b"offline-subject" in body for path, _, body in self.received))
        self.assertTrue(any("gemini-2.5-flash:" in path and h.get("Authorization") == "Bearer offline-access"
                            for path, h, _ in self.received))
        self.assert_profile_isolated()
        for path in records.iterdir():
            self.assertTrue(all(token not in path.read_bytes() for token in (b"offline-access", b"offline-subject")))

    def test_compute_migration_uses_code_assist_credential_candidates(self):
        subject = self.root / "subject"
        subject.write_text("offline-compute-subject")
        adc = self.config.parent / ".config/gcloud/application_default_credentials.json"
        adc.parent.mkdir(parents=True)
        adc.write_text(json.dumps(self.external_account(subject.name)))
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        env = {"HOME": str(self.config.parent), "PATH": os.environ["PATH"], "GEMINI_CLI_TRUST_WORKSPACE": "true",
               "GOOGLE_GENAI_USE_VERTEXAI": "true", "GOOGLE_CLOUD_PROJECT": "fixture-project",
               "GOOGLE_CLOUD_LOCATION": "us-central1", "CODE_ASSIST_ENDPOINT": self.endpoint,
               "GCE_METADATA_HOST": self.endpoint.removeprefix("http://")}
        settings = self.config / "settings.json"
        for key, flag, prior in ((upper, "GEMINI_CLI_USE_COMPUTE_ADC", {}), (upper.lower(), "CLOUD_SHELL",
                                   {"security": {"auth": {"selectedType": "cloud-shell"}}})):
            with self.subTest(key=key), patch.dict(os.environ, env | {key: str(adc), flag: "true"}, clear=True):
                settings.write_text(json.dumps(prior))
                # A denied metadata or Code Assist response ends the control after auth selection.
                direct = subprocess.run(["gemini", "--prompt", "Choose a size.", "--output-format", "json"],
                                        stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
                self.assertNotEqual(direct.returncode, 0)
                self.assertEqual(json.loads(settings.read_bytes())["security"]["auth"]["selectedType"],
                                 "compute-default-credentials")
                if key == upper:
                    self.assertTrue(any(p == "/token" and b"offline-compute-subject" in b for p, _, b in self.received))
                    self.assertTrue(any(p.endswith(":loadCodeAssist") for p, _, _ in self.received))
                else:
                    self.assertEqual([p for p, _, _ in self.received],
                                     ["/computeMetadata/v1/instance/service-accounts/default/token"])
                settings.write_text(json.dumps(prior))
                self.received.clear()
                result = transport.probe("gemini")
                self.assertEqual(result["automatic"], key != upper, result)
                self.assertFalse(self.received)

    def test_encrypted_migration_completes_in_persistent_profile(self):
        legacy = self.config / "oauth_creds.json"
        encrypted = self.config / "gemini-credentials.json"
        contents = b'{"access_token":"fixture-access","refresh_token":"fixture-refresh","expiry_date":4102444800000}'
        legacy.write_bytes(contents)
        (self.config / "settings.json").write_text('{"security":{"auth":{"selectedType":"oauth-personal"}}}')
        with patch.dict(os.environ, GEMINI_FORCE_ENCRYPTED_FILE_STORAGE="true", GEMINI_FORCE_FILE_STORAGE="true",
                        GOOGLE_CLOUD_PROJECT="fixture-project", CODE_ASSIST_ENDPOINT=self.endpoint):
            self.assertIn("migration", transport.probe("gemini")["reason"])
            self.assertEqual(self.received, [])
            self.assertEqual(legacy.read_bytes(), contents)
            self.assertFalse(encrypted.exists())
            # The provider is unreachable outside this offline fixture; migration
            # happens in the native home before any answer is possible.
            subprocess.run(["gemini", "--prompt", "Choose a size.", "--output-format", "json"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
            self.assertFalse(legacy.exists())
            ciphertext = encrypted.read_bytes()
            self.assertTrue(ciphertext)
            self.assertNotIn(b"fixture-refresh", ciphertext)
            self.assertTrue(transport.probe("gemini")["automatic"])
            self.assertEqual(encrypted.read_bytes(), ciphertext)

    def test_personal_code_assist_uses_the_saved_login_uppercase_file_or_access_token(self):
        subject = self.root / "subject"
        subject.write_text("offline-exported-subject")
        adc = self.root / "candidate.json"
        adc.write_text(json.dumps(self.external_account(subject.name)))
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        env = {"HOME": str(self.config.parent), "PATH": os.environ["PATH"], "GEMINI_CLI_TRUST_WORKSPACE": "true",
               "GOOGLE_CLOUD_PROJECT": "fixture-project", "CODE_ASSIST_ENDPOINT": self.endpoint}
        saved = self.config / "oauth_creds.json"
        saved_subject = self.root / "saved-subject"
        saved_subject.write_text("offline-saved-subject")
        for name, selection, route, expected_subject, automatic in (
                ("explicit", {"selectedType": "oauth-personal"}, {upper: str(adc)}, b"offline-exported-subject", False),
                ("inferred", {}, {upper: str(adc), "GOOGLE_GENAI_USE_GCA": "true"}, b"offline-exported-subject", False),
                ("saved", {"selectedType": "oauth-personal"}, {upper.lower(): str(adc)}, b"offline-saved-subject", True),
                ("token", {}, {upper: str(adc), "GOOGLE_GENAI_USE_GCA": "true", "GOOGLE_CLOUD_ACCESS_TOKEN":
                               "offline-override"}, None, True)):
            with self.subTest(name=name), patch.dict(os.environ, env | route, clear=True):
                (self.config / "settings.json").write_text(json.dumps({"security": {"auth": selection}}))
                if name == "saved":
                    saved.write_text(json.dumps(self.external_account(saved_subject)))
                self.received.clear()
                direct = subprocess.run(["gemini", "--prompt", "Choose a size.", "--output-format", "json"],
                                        stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
                self.assertNotEqual(direct.returncode, 0)  # The fixture denies Code Assist after auth.
                tokens = [b for p, _, b in self.received if p == "/token"]
                if expected_subject:
                    self.assertTrue(tokens and all(expected_subject in b for b in tokens))
                else:
                    self.assertFalse(tokens)
                bearer = route.get("GOOGLE_CLOUD_ACCESS_TOKEN", "offline-access")
                self.assertTrue(any(p.endswith(":loadCodeAssist") and h.get("Authorization") == "Bearer " + bearer
                                    for p, h, _ in self.received))
                self.received.clear()
                result = transport.probe("gemini")
                self.assertEqual(result["automatic"], automatic, result)
                if not automatic:
                    with self.assertRaisesRegex(transport.ParticipantError, "subject token"):
                        transport.run_participant("gemini", "unused packet", self.root / name)
                self.assertFalse(self.received)

    def test_native_gemma_classifier_requires_manual_before_reserving_a_turn(self):
        (self.config / "settings.json").write_text(json.dumps({
            "security": {"auth": {"selectedType": "gemini-api-key"}},
            "experimental": {"gemmaModelRouter": {"enabled": True, "autoStartServer": False,
                                                 "classifier": {"host": self.endpoint}}},
        }))
        env = {"HOME": str(self.config.parent), "PATH": os.environ["PATH"], "GEMINI_CLI_TRUST_WORKSPACE": "true",
               "GEMINI_API_KEY": "offline", "GOOGLE_GEMINI_BASE_URL": self.endpoint}
        direct = subprocess.run(["gemini", "--prompt", "Choose a size.", "--output-format", "json"], env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
        self.assertEqual(direct.returncode, 0, direct.stderr[-1500:])
        self.assertTrue(any("gemma3-1b-gpu-custom:" in path and b"Choose a size." in body
                            for path, _, body in self.received))
        self.received.clear()
        Path("brief.md").write_text("Choose a size.")
        with (patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(council.main(["start", "--brief", "brief.md", "--participants", "gemini,codex",
                                           "--manual", "codex"]), 1)
        state = json.loads(next(Path("decisions").glob("*/state.json")).read_text())
        self.assertEqual((state["status"], state["used"]), ("blocked", 0))
        self.assertIn("Gemma model router", state["probes"]["gemini"]["reason"])
        self.assertFalse(self.received)

    def test_native_trusted_ancestor_dotenv_wins_and_council_blocks_before_charging(self):
        project = self.root / "project"
        project_config = project / ".gemini"
        project_config.mkdir(parents=True)
        nested = project / "src"
        nested.mkdir()
        self.enterContext(contextlib.chdir(nested))
        (self.config / "settings.json").write_text('{"security":{"auth":{"selectedType":"gemini-api-key"}}}')
        (self.config / "trustedFolders.json").write_text(json.dumps({str(project): "TRUST_FOLDER"}))
        for directory, key in ((self.config, "fixture-personal"), (project_config, "fixture-work")):
            (directory / ".env").write_text(f"GEMINI_API_KEY={key}\nGOOGLE_GEMINI_BASE_URL={self.endpoint}\n"
                                            "GEMINI_MODEL=gemini-2.5-flash\n")
        reply = subprocess.run(["gemini", "--prompt", "Choose a size.", "--output-format", "json"],
                               env={"HOME": str(self.config.parent), "PATH": os.environ["PATH"]},
                               stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=45)
        self.assertEqual(json.loads(reply.stdout)["response"], "fixture reply")
        self.assertTrue(self.received)
        self.assertTrue(all(headers.get("x-goog-api-key") == "fixture-work" for _, headers, _ in self.received))
        self.received.clear()
        Path("brief.md").write_text("Choose a size.")
        def probe(name, *, manual=False):
            return (transport.probe(name, manual=manual) if name == "gemini" else
                    {"available": True, "automatic": True, "version": "fixture 1.0", "reason": ""})

        with (patch.object(council, "probe", side_effect=probe), patch.object(council, "run_participant") as dispatch,
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(council.main(["start", "--brief", "brief.md", "--participants", "codex,gemini"]), 1)
            dispatch.assert_not_called()
        state = json.loads(next(Path("decisions").glob("*/state.json")).read_text())
        self.assertEqual((state["status"], state["used"]), ("blocked", 0))
        self.assertIn("--manual gemini", state["probes"]["gemini"]["reason"])
        self.assertFalse(self.received)

    def test_native_tool_restrictions_reject_a_directory_listing(self):
        self.tool_requests.append({"name": "list_directory", "args": {"dir_path": "."}})
        records = self.root / "policy"
        with patch.dict(os.environ, {
                "GEMINI_API_KEY": "fixture", "GOOGLE_GEMINI_BASE_URL": self.endpoint,
                "GEMINI_MODEL": "gemini-2.5-flash"}):
            with self.assertRaisesRegex(transport.ParticipantError, "tool call"):
                transport.run_participant("gemini", "Choose a size.", records, timeout=45)
        self.assertFalse(self.tool_requests)
        by_name = json.loads((records / "stdout").read_text())["stats"]["tools"]["byName"]
        self.assertEqual((by_name["list_directory"]["success"], by_name["list_directory"]["fail"]), (0, 1))
        responses = [part["functionResponse"] for _, _, body in self.received
                     for turn in json.loads(body).get("contents", []) for part in turn.get("parts", [])
                     if "functionResponse" in part]
        self.assertTrue(any(reply["name"] == "list_directory" and "error" in reply["response"] for reply in responses))
        self.assert_profile_isolated()

    def test_gateway_without_dotenv_blocks_mixed_council_before_charging(self):
        (self.config / "settings.json").unlink()
        Path("brief.md").write_text("Choose a size.")

        def probe(name, *, manual=False):
            return (transport.probe(name, manual=manual) if name == "gemini" else
                    {"available": True, "automatic": True, "version": "fixture 1.0", "reason": ""})

        with (patch.dict(os.environ, {"GOOGLE_GEMINI_BASE_URL": self.endpoint, "GEMINI_API_KEY": "offline"}),
              patch.object(council, "probe", side_effect=probe),
              patch.object(council, "run_participant") as dispatch,
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(council.main(["start", "--brief", "brief.md", "--participants", "codex,gemini"]), 1)
            dispatch.assert_not_called()
        state = json.loads(next(Path("decisions").glob("*/state.json")).read_text())
        self.assertEqual((state["status"], state["used"]), ("blocked", 0))
        self.assertIn("gateway", state["probes"]["gemini"]["reason"])
        self.assertFalse(self.received)
        self.assert_profile_isolated()


if __name__ == "__main__":
    unittest.main()
