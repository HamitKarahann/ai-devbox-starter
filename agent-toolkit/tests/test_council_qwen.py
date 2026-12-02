from contextlib import chdir
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_transport as transport


class QwenCapabilities(unittest.TestCase):
    def test_only_the_sdk_vertex_key_notice_can_precede_a_successful_json_result(self):
        notice = ("The user provided Vertex AI API key will take precedence over the project/location "
                  "from the environment variables.\n")
        result = {"type": "result", "subtype": "success", "is_error": False, "result": "answer"}
        payload = json.dumps([result])
        decode = transport.adapter_for("qwen").decode
        self.assertEqual(decode(notice + payload, None), "answer")
        for invalid in ("debug output\n" + payload, notice + "unparsed\n" + payload, notice + "[",
                        notice + json.dumps([result | {"is_error": True}]), notice + payload + "\nmore"):
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, transport.ParticipantError)):
                decode(invalid, None)

    def test_vertex_dotenv_paths_follow_home_file_and_native_key_precedence(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home, profile, project = root / "home", root / "custom profile", root / "project"
        legacy = home / ".qwen"
        legacy.mkdir(parents=True)
        profile.mkdir()
        project.mkdir()
        self.enterContext(chdir(project))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "QWEN_HOME": str(profile)}, clear=True))
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        lower = upper.lower()
        settings = {"$version": 4, "security": {"auth": {"selectedType": "vertex-ai"}}}
        (profile / "settings.json").write_text(json.dumps(settings))
        stable = project / "exported.json"
        stable.write_text('{"type":"authorized_user"}')
        adapter = transport.adapter_for("qwen")
        for directory in (profile, legacy, home):
            for key in (upper, lower):
                with self.subTest(directory=directory, key=key):
                    path = directory / ".env"
                    content = f'{key}=/earlier.json\nexport {key}: "relative account.json" # active\n'
                    path.write_text(content)
                    for inspect in (adapter.check_automatic, lambda w: adapter.prepare("packet", w)):
                        with tempfile.TemporaryDirectory() as work:
                            with self.assertRaisesRegex(transport.ParticipantError, "--manual qwen"):
                                inspect(Path(work))
                            self.assertEqual(list(Path(work).iterdir()), [])
                    with patch.dict(os.environ, {upper: "exported.json"}):
                        with tempfile.TemporaryDirectory() as work:
                            inv = adapter.prepare("packet", Path(work))
                            self.assertEqual(inv.env[upper], str(project / "exported.json"))
                    self.assertEqual(path.read_text(), content)
                    path.unlink()
        # A lower-priority relative path cannot displace the active absolute credential.
        (profile / ".env").write_text(f"{upper}={stable}\n")
        (legacy / ".env").write_text(f"{upper}=inactive\n")
        (home / ".env").write_text(f"{lower}=inactive\n")
        adapter.check_automatic(root)
        (profile / ".env").write_text(f"{upper}=\n")
        with patch.dict(os.environ, {lower: "/exported.json"}):
            with self.assertRaisesRegex(transport.ParticipantError, "--manual qwen"):
                adapter.check_automatic(root)
        # Native loads settings.env after dotenv. The SDK then picks uppercase first.
        (legacy / ".env").unlink()
        (profile / "settings.json").write_text(json.dumps(settings | {"env": {upper: str(stable)}}))
        adapter.check_automatic(root)
        (profile / "settings.json").write_text(json.dumps(settings | {"env": {upper: "relative.json"}}))
        with self.assertRaisesRegex(transport.ParticipantError, "--manual qwen"):
            adapter.prepare("packet", root)

    def test_active_vertex_subject_checked_for_adc_sources_and_api_key_overrides(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile, project = root / "home/.qwen", root / "repo"
        profile.mkdir(parents=True)
        project.mkdir()
        self.enterContext(chdir(project))
        self.enterContext(patch.dict(os.environ, {"HOME": str(profile.parent)}, clear=True))
        adapter = transport.adapter_for("qwen")
        subject = {"type": "external_account", "credential_source": {"file": "project-token"}}
        account = {"type": "impersonated_service_account", "source_credentials": subject}
        adc = profile.parent / ".config/gcloud/application_default_credentials.json"
        adc.parent.mkdir(parents=True)
        adc.write_text(json.dumps(account))
        settings = {"$version": 4, "security": {"auth": {"selectedType": "vertex-ai"}}, "model": {"name": "chosen"}}
        (profile / "settings.json").write_text(json.dumps(settings))
        for key in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
            for layer in ("default", "shell", "dotenv", "settings"):
                with self.subTest(key=key, layer=layer):
                    path = project / "profile.json"
                    path.write_text(json.dumps(account))
                    active = settings | ({"env": {key: str(path)}} if layer == "settings" else {})
                    (profile / "settings.json").write_text(json.dumps(active))
                    (profile / ".env").write_text(f"{key}={path}\n" if layer == "dotenv" else "")
                    with patch.dict(os.environ, {key: path.name} if layer == "shell" else {}):
                        for inspect in (adapter.check_automatic, lambda work: adapter.prepare("packet", work)):
                            with self.assertRaisesRegex(transport.ParticipantError, "subject token.*--manual qwen"):
                                inspect(root)
                    path.unlink()
        (profile / ".env").write_text("GOOGLE_CLOUD_PROJECT=fixture\nGOOGLE_MODEL=chosen\n")
        (profile / "settings.json").write_text('{"$version":4}')
        with self.assertRaisesRegex(transport.ParticipantError, "subject token"):
            adapter.check_automatic(root)
        for env in ({"GOOGLE_API_KEY": "fixture"}, {"GEMINI_API_KEY": "fixture", "GEMINI_MODEL": "other"},
                    {"OPENAI_API_KEY": "fixture", "OPENAI_MODEL": "other", "OPENAI_BASE_URL": "local"}):
            with patch.dict(os.environ, env):
                adapter.check_automatic(root)
        for auth in ({"selectedType": "openai"}, {"selectedType": "vertex-ai", "apiKey": "fixture"}):
            (profile / "settings.json").write_text(json.dumps(settings | {"security": {"auth": auth}}))
            adapter.check_automatic(root)
        (profile / "settings.json").write_text(json.dumps(settings | {"modelProviders": {
            "work": [{"id": "chosen", "envKey": "FIXTURE_KEY"}]}, "providerProtocol": {"work": "vertex-ai"}}))
        with patch.dict(os.environ, FIXTURE_KEY="fixture"):
            adapter.check_automatic(root)
        subject["credential_source"]["file"] = str(project / "absolute-token")
        adc.write_text(json.dumps(account))
        (profile / "settings.json").write_text(json.dumps(settings))
        adapter.check_automatic(root)

    def test_workspace_settings_and_trusted_dotenv_search_from_original_cwd(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "home"
        repository = home / "repo"
        nested = repository / "nested"
        nested.mkdir(parents=True)
        self.enterContext(chdir(nested))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}, clear=True))
        adapter = transport.adapter_for("qwen")
        (repository / ".git").mkdir()
        (repository / ".qwen").mkdir()
        (nested / ".qwen").mkdir()
        # Workspace settings are cwd-only, and the dotenv walk stops at HOME.
        (repository / ".qwen/settings.json").write_text('{"model":{"name":"ancestor"}}')
        (root / ".env").write_text("TEST_KEY=above-home")
        adapter.check_automatic(root)
        for path in (nested / ".qwen/settings.json", nested / ".env", nested / ".qwen/.env",
                     repository / ".env", repository / ".qwen/.env"):
            path.write_text('{"model":{"name":"fixture"}}' if path.suffix == ".json" else "ANY_PROVIDER_KEY=fixture")
            for inspect in (adapter.check_automatic, lambda w: adapter.prepare("packet", w)):
                with self.subTest(path=path), tempfile.TemporaryDirectory(dir=root) as tmp:
                    with self.assertRaisesRegex(transport.ParticipantError, "--manual qwen"):
                        inspect(Path(tmp))
                    self.assertEqual(list(Path(tmp).iterdir()), [])
            path.unlink()
        outside = root / "other" / "repo"
        outside.mkdir(parents=True)
        (outside / ".git").mkdir()
        with chdir(outside), self.assertRaisesRegex(transport.ParticipantError, "ancestor .env"):
            adapter.check_automatic(root)

    def test_vertex_probe_and_turn_resolve_exported_credentials_from_project(self):
        project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        credentials = {"GOOGLE_APPLICATION_CREDENTIALS": "Account One.json",
                       "google_application_credentials": "Account Two.json"}
        adapter = transport.adapter_for("qwen")
        with chdir(project), patch.dict(os.environ, {"HOME": str(project), **credentials}, clear=True):
            for name in credentials.values():
                (project / name).write_text(name)
            probe_work = Path(self.enterContext(tempfile.TemporaryDirectory()))
            probe = adapter.probe_env(probe_work)
            turn = adapter.prepare("packet", work)
            with chdir(work):
                for key, name in credentials.items():
                    self.assertEqual(Path(probe[key]).read_text(), name)
                    self.assertEqual(Path(turn.env[key]).read_text(), name)

    def test_only_managed_settings_that_need_a_migration_block_dispatch(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = root / "project"
        project.mkdir()
        self.enterContext(chdir(project))
        profile = root / "active"
        profile.mkdir()
        unused = root / ".qwen"
        unused.mkdir()
        (unused / "settings.json").write_text("{}")
        system = root / "admin.json"
        layers = (profile / "settings.json", system, root / "system-defaults.json")
        adapter = transport.adapter_for("qwen")
        with patch.dict(os.environ, {"HOME": str(root), "QWEN_HOME": str(profile),
                                     "QWEN_CODE_SYSTEM_SETTINGS_PATH": str(system)}, clear=True):
            for path in layers:
                path.write_text('{/* current schema */ "$version": 4}', encoding="utf-8-sig")
            adapter.check_automatic(root)
            for path in layers[1:]:
                for content in ("{}", '{"$version":3}', '{"$version":5}'):
                    with self.subTest(path=path, content=content):
                        path.write_text(content)
                        with self.assertRaisesRegex(transport.ParticipantError, "would migrate"):
                            adapter.prepare("packet", root)
                        self.assertEqual(path.read_text(), content)
                path.write_text('{"$version":4}')

    def test_an_installed_cli_without_logging_controls_requires_manual_exchange(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        binary = root / "qwen"
        flags = transport.adapter_for("qwen").required_flags
        with patch.dict(os.environ, {"PATH": str(root), "QWEN_USAGE_STATISTICS_ENABLED": "true"}, clear=True):
            for missing in ("--telemetry", "--telemetry-log-prompts", "--openai-logging", "--openai-logging-dir"):
                with self.subTest(missing=missing):
                    help_text = " ".join(flag for flag in flags if flag != missing)
                    binary.write_text("#!/usr/bin/python3\nimport os, sys\nfrom pathlib import Path\n"
                                      "assert Path('.env').read_bytes() == b''\n"
                                      "assert Path('.env').stat().st_mode & 0o777 == 0o600\n"
                                      "assert os.environ['QWEN_USAGE_STATISTICS_ENABLED'] == 'false'\n"
                                      "assert os.environ['QWEN_TELEMETRY_ENABLED'] == 'false'\n"
                                      f"print('0.29.1' if '--version' in sys.argv else {help_text!r})\n")
                    binary.chmod(0o755)
                    probe = transport.probe("qwen")
                    self.assertTrue(probe["available"], probe)
                    self.assertFalse(probe["automatic"], probe)
                    self.assertIn(missing, probe["reason"])


@unittest.skipUnless(os.environ.get("COUNCIL_TEST_NATIVE_QWEN") == "1",
                     "requires packaged Qwen 0.29.1 in an offline container with loopback")
class NativeQwen(unittest.TestCase):
    def test_vertex_subject_and_express_key_reach_the_selected_loopback_provider(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile, project = root / "home/.qwen", root / "repo"
        profile.mkdir(parents=True)
        project.mkdir()
        self.enterContext(chdir(project))
        calls = []

        class Vertex(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/sts":
                    calls.append(("sts", parse_qs(body.decode())["subject_token"][0]))
                    data = json.dumps({"token_type": "Bearer", "access_token": "fixture-bearer", "expires_in": 3600,
                                       "issued_token_type": "urn:ietf:params:oauth:token-type:access_token"})
                    mime = "application/json"
                else:
                    calls.append(("model", self.headers.get("Authorization"), self.headers.get("x-goog-api-key")))
                    message = {"candidates": [{"content": {"role": "model", "parts": [{"text": "local reply"}]},
                                               "finishReason": "STOP"}]}
                    data = "data: " + json.dumps(message) + "\n\n"
                    mime = "text/event-stream"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data.encode())

        server = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Vertex))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        (profile / "settings.json").write_text(json.dumps({"$version": 4, "security": {"auth": {"selectedType": "vertex-ai"}},
            "model": {"name": "fixture"}, "modelProviders": {"vertex-ai": [{"id": "fixture", "baseUrl": url}]}}))
        self.enterContext(patch.dict(os.environ, {"HOME": str(profile.parent), "PATH": os.environ["PATH"],
            "GOOGLE_CLOUD_PROJECT": "fixture", "GOOGLE_CLOUD_LOCATION": "us-central1",
            "QWEN_CODE_SKIP_UPDATE_CHECK_ONCE": "true"}, clear=True))
        token = project / "subject"
        token.write_text("fixture-subject")
        adc = profile.parent / ".config/gcloud/application_default_credentials.json"
        adc.parent.mkdir(parents=True)
        account = {"type": "external_account", "token_url": url + "/sts", "credential_source": {"file": str(token)},
                   "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                   "audience": "//iam.googleapis.com/projects/123/locations/global/workloadIdentityPools/p/providers/p"}
        adc.write_text(json.dumps(account))
        self.assertEqual(transport.run_participant("qwen", "fixture", root / "absolute", 45), "local reply")
        self.assertEqual(calls, [("sts", "fixture-subject"), ("model", "Bearer fixture-bearer", None)])
        calls.clear()
        account["credential_source"]["file"] = token.name
        adc.write_text(json.dumps(account))
        self.assertIn("subject token", transport.probe("qwen")["reason"])
        with self.assertRaisesRegex(transport.ParticipantError, "subject token"):
            transport.run_participant("qwen", "fixture", root / "relative", 45)
        self.assertEqual(calls, [])
        account["credential_source"] = {"executable": {"command": "/usr/bin/false", "output_file": "cached.json"}}
        adc.write_text(json.dumps(account))
        os.environ["GOOGLE_EXTERNAL_ACCOUNT_ALLOW_EXECUTABLES"] = "1"
        self.assertIn("executable", transport.probe("qwen")["reason"])
        with self.assertRaisesRegex(transport.ParticipantError, "executable.*--manual qwen"):
            transport.run_participant("qwen", "fixture", root / "helper", 45, before_dispatch=self.fail)
        self.assertEqual(calls, [])
        with patch.dict(os.environ, GOOGLE_API_KEY="fixture-key"):
            self.assertEqual(transport.run_participant("qwen", "fixture", root / "express", 45), "local reply")
        self.assertEqual(calls, [("model", None, "fixture-key")])

    def test_file_backed_login_in_the_dotenv_selected_profile_stays_manual(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "home"
        (home / ".qwen").mkdir(parents=True)
        profile = root / "saved profile"
        profile.mkdir()
        settings = profile / "settings.json"
        (home / ".env").write_text(f'export QWEN_HOME="{profile}"\n')
        with patch.dict(os.environ, {"PATH": os.environ["PATH"], "HOME": str(home)}, clear=True):
            for method, filename in (("qwen-oauth", "oauth_creds.json"),
                                     ("qwen-subscription", "subscription_credentials.json")):
                with self.subTest(method=method):
                    original = json.dumps({"$version": 2, "security": {"auth": {"selectedType": method}}})
                    settings.write_text(original)
                    (profile / filename).write_text("synthetic-login-data")
                    probe = transport.probe("qwen")
                    self.assertTrue(probe["available"], probe)
                    self.assertFalse(probe["automatic"], probe)
                    self.assertIn("--manual qwen", probe["reason"])
                    with self.assertRaisesRegex(transport.ParticipantError, "private home"):
                        transport.run_participant("qwen", "unused packet", root / method)
                    self.assertEqual(list((root / method).iterdir()), [])
                    self.assertEqual((profile / filename).read_text(), "synthetic-login-data")
                    self.assertEqual(settings.read_text(), original)

    def loopback_provider(self):
        received = []

        class Provider(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers.get("Authorization"), request))
                base = {"id": "fixture-id", "created": 1, "model": request["model"]}
                message = {"role": "assistant", "content": "fixture reply"}
                if request.get("stream"):
                    chunks = [
                        {"index": 0, "delta": message, "finish_reason": None},
                        {"index": 0, "delta": {}, "finish_reason": "stop"},
                    ]
                    body = "".join("data: " + json.dumps(base | {"object": "chat.completion.chunk",
                                                                  "choices": [chunk]}) + "\n\n" for chunk in chunks)
                    body += "data: [DONE]\n\n"
                    content_type = "text/event-stream"
                else:
                    body = json.dumps(base | {"object": "chat.completion", "choices": [
                        {"index": 0, "message": message, "finish_reason": "stop"}]})
                    content_type = "application/json"
                data = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/v1", received

    def test_scratch_ancestor_dotenv_cannot_override_home_provider(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project, home, scratch = root / "project", root / "home", root / "scratch"
        project.mkdir()
        profile = home / ".qwen"
        profile.mkdir(parents=True)
        unguarded = scratch / "unguarded"
        unguarded.mkdir(parents=True)
        endpoint, received = self.loopback_provider()
        settings = {"$version": 4, "security": {"folderTrust": {"enabled": False},
                                                "auth": {"selectedType": "openai"}},
                    "model": {"name": "fixture"}, "modelProviders": {"openai": [
                        {"id": "fixture", "envKey": "FIXTURE_ROUTE_KEY", "baseUrl": endpoint}]}}
        (profile / "settings.json").write_text(json.dumps(settings))
        (profile / ".env").write_text("FIXTURE_ROUTE_KEY=home-key\n")
        (scratch / ".env").write_text("FIXTURE_ROUTE_KEY=scratch-key\n")
        self.enterContext(chdir(project))
        self.enterContext(patch.dict(os.environ, {"PATH": os.environ["PATH"], "HOME": str(home),
                                                 "QWEN_CODE_SKIP_UPDATE_CHECK_ONCE": "true"}, clear=True))

        def assert_route(key):
            self.assertTrue(received)
            self.assertEqual({(auth, body["model"]) for _, auth, body in received}, {("Bearer " + key, "fixture")})
            received.clear()

        for directory, key in ((project, "home-key"), (unguarded, "scratch-key")):
            native = subprocess.run(["qwen", "--safe-mode", "--max-tool-calls", "0", "--advisor", "off",
                                     "--chat-recording=false", "--output-format", "json", "--prompt", "Fixture."],
                                    cwd=directory, capture_output=True, timeout=45)
            self.assertEqual(native.returncode, 0, native.stderr[-1200:])
            assert_route(key)

        with patch.object(transport, "scratch_directory",
                          lambda prefix: tempfile.TemporaryDirectory(dir=scratch, prefix=prefix)):
            probe = transport.probe("qwen")
            self.assertTrue(probe["automatic"], probe)
            self.assertEqual(received, [])
            self.assertEqual(transport.run_participant("qwen", "fixture", root / "records", timeout=45), "fixture reply")
        assert_route("home-key")

    def test_native_project_selection_enters_manual_before_any_council_call(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "home"
        profile = home / ".qwen"
        profile.mkdir(parents=True)
        endpoint, received = self.loopback_provider()
        settings = {"$version": 4, "security": {"auth": {"selectedType": "openai"}},
                    "model": {"name": "home-model"}, "modelProviders": {"openai": [
                        {"id": model, "baseUrl": endpoint, "envKey": "FIXTURE_ROUTE_KEY"}
                        for model in ("home-model", "project-model")]}}
        (profile / "settings.json").write_text(json.dumps(settings))
        (profile / ".env").write_text("FIXTURE_ROUTE_KEY=home-account\n")
        repository = root / "repo"
        nested = repository / "nested"
        (nested / ".qwen").mkdir(parents=True)
        (nested / ".git").mkdir()
        self.enterContext(chdir(nested))
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "PATH": os.environ["PATH"],
                                                 "QWEN_CODE_SKIP_UPDATE_CHECK_ONCE": "true"}, clear=True))
        for path, content, key, model in (
                (repository / ".env", "FIXTURE_ROUTE_KEY=project-account\n", "project-account", "home-model"),
                (nested / ".qwen/settings.json", '{"$version":4,"model":{"name":"project-model"}}',
                 "home-account", "project-model")):
            with self.subTest(path=path):
                path.write_text(content)
                control = subprocess.run(["qwen", "--safe-mode", "--max-tool-calls", "0", "--advisor", "off",
                                          "--chat-recording=false", "--output-format", "json", "--prompt", "Fixture."],
                                         capture_output=True, timeout=45)
                self.assertEqual(control.returncode, 0, control.stderr[-1200:])
                self.assertTrue(received)
                self.assertTrue(all(auth == "Bearer " + key and body["model"] == model
                                    for _, auth, body in received))
                received.clear()
                probe = transport.probe("qwen")
                self.assertTrue(probe["available"], probe)
                self.assertIn("--manual qwen", probe["reason"])
                with self.assertRaisesRegex(transport.ParticipantError, "--manual qwen"):
                    transport.run_participant("qwen", "unused packet", root / (model + "-attempt"))
                self.assertEqual(received, [])
                self.assertEqual(path.read_text(), content)
                path.unlink()

    def test_user_logging_settings_and_inherited_opt_ins(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        endpoint, received = self.loopback_provider()
        packet = "council-packet-fixture-731"
        personal = "personal-system-instruction-fixture-522"
        for scenario in ("control", "logging-disabled", "council"):
            with self.subTest(scenario=scenario):
                protected = scenario == "council"
                run = root / scenario
                profile = run / "selected-profile"
                profile.mkdir(parents=True)
                home = run / "home"
                home.mkdir()
                prompt = run / "personal.md"
                prompt.write_text(personal)
                export = run / "output.md"
                trace = run / "telemetry.log"
                request_logs = run / "request-logs"
                request_logs.mkdir()
                expired = request_logs / "openai-2000-01-01T00-00-00.000Z-abcdefab.json"
                expired.write_text("archived request")
                runtime = run / "runtime"
                settings = profile / "settings.json"
                content = json.dumps({
                    "$version": 2 if protected else 4,
                    "security": {"auth": {"selectedType": "openai"}},
                    "privacy": {"usageStatisticsEnabled": True},
                    "telemetry": {"enabled": True, "logPrompts": True, "outfile": str(trace)},
                    "model": {"name": "fixture-model", "enableOpenAILogging": True,
                              "openAILoggingDir": str(request_logs)},
                    "modelProviders": {"openai": [{"id": "fixture-model", "envKey": "FIXTURE_API_KEY",
                                                   "baseUrl": endpoint}]},
                })
                content = "\ufeff" + content.replace("{", "{/* Qwen test profile */", 1)
                settings.write_text(content, encoding="utf-8")
                (profile / ".env").write_text("FIXTURE_API_KEY=synthetic-profile-key\n")
                (profile / "oauth_creds.json").write_text('{"unused":"synthetic cached login"}')
                original_files = {p.name: p.read_bytes() for p in profile.iterdir()}
                env = {"PATH": os.environ["PATH"], "HOME": str(home), "QWEN_HOME": str(profile),
                       "QWEN_RUNTIME_DIR": str(runtime),
                       "QWEN_SYSTEM_MD": str(prompt), "QWEN_SYSTEM_IDENTITY_MD": str(prompt),
                       "QWEN_WRITE_SYSTEM_MD": str(export), "QWEN_TELEMETRY_OUTFILE": str(trace),
                       "QWEN_USAGE_STATISTICS_ENABLED": "true" if protected else "false",
                       "QWEN_TELEMETRY_ENABLED": "true", "QWEN_TELEMETRY_LOG_PROMPTS": "true",
                       "QWEN_TELEMETRY_INCLUDE_SENSITIVE_SPAN_ATTRIBUTES": "true", "QWEN_DEBUG_LOG_FILE": "1",
                       "OPENAI_LOG": "debug", "QWEN_CODE_SKIP_UPDATE_CHECK_ONCE": "true"}
                if protected:
                    env["QWEN_CODE_RELAUNCH_ARGS"] = '["--version"]'
                received.clear()
                with patch.dict(os.environ, env, clear=True):
                    if protected:
                        probe = transport.probe("qwen")
                        self.assertTrue(probe["automatic"], probe)
                        self.assertEqual(probe["version"], "0.29.1")
                        self.assertEqual(received, [])
                        records = run / "records"
                        self.assertEqual(transport.run_participant("qwen", packet, records, timeout=45), "fixture reply")
                        self.assertNotIn(packet, (records / "stderr").read_text())
                    else:
                        flags = ["--openai-logging=false"] if scenario == "logging-disabled" else []
                        call = subprocess.run(["qwen", "--safe-mode", "--max-tool-calls", "0", "--advisor", "off",
                                               *flags,
                                               "--chat-recording=false", "--output-format", "json", "--prompt", "Reply."],
                                              cwd=run, input=packet, capture_output=True, text=True, timeout=45)
                        self.assertEqual(call.returncode, 0, call.stderr[-1200:])
                        # The unprotected OpenAI SDK mixes HTTP debug output into stdout.
                        self.assertIn("fixture reply", call.stdout)
                self.assertTrue(received)
                for path, auth, request in received:
                    self.assertEqual((path, auth, request["model"]),
                                     ("/v1/chat/completions", "Bearer synthetic-profile-key", "fixture-model"))
                requests = json.dumps(received)
                self.assertIn(packet, requests)
                if protected:
                    self.assertNotIn(personal, requests)
                    for path in (trace, runtime, export):
                        self.assertFalse(path.exists(), path)
                    self.assertEqual(list(request_logs.iterdir()), [expired])
                    self.assertEqual(expired.read_text(), "archived request")
                    self.assertEqual({p.name: p.read_bytes() for p in profile.iterdir()}, original_files)
                else:
                    self.assertFalse(expired.exists())
                    if scenario == "control":
                        self.assertTrue(any(packet in file.read_text() for file in request_logs.rglob("*.json")))
                    else:
                        self.assertEqual(list(request_logs.iterdir()), [])
                    self.assertIn(packet, trace.read_text())
                    self.assertIn(personal, requests)


if __name__ == "__main__":
    unittest.main()
