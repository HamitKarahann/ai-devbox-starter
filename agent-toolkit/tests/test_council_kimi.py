import contextlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_other
from council_kimi_acp import verified_reply
from council_transport import ParticipantError, probe, run_participant


class KimiCouncilTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.kimi = self.home / '.kimi-code'
        self.kimi.mkdir()
        self.turn = self.home / 'turn'
        self.turn.mkdir()
        project = self.home / 'project'
        project.mkdir()
        self.enterContext(contextlib.chdir(project))
        env = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'KIMI_CODE_NO_AUTO_UPDATE': '1',
               'KIMI_DISABLE_TELEMETRY': '1', 'NO_PROXY': 'localhost,127.0.0.1', 'HTTP_PROXY': 'http://127.0.0.1:1',
               'HTTPS_PROXY': 'http://127.0.0.1:1'}
        e = patch.dict(os.environ, env, clear=True)
        e.start()
        self.addCleanup(e.stop)

    def test_unconfigured_and_oauth_profiles_are_identified_before_dispatch(self):
        with self.assertRaisesRegex(ParticipantError, 'Select a Kimi default model'):
            council_other.kimi("packet", self.turn)
        (self.kimi / "config.toml").write_text('default_model="m"\n[models.m]\nmodel="m"\nprovider="p"\n'
                                              '[providers.p]\ntype="kimi"\n[providers.p.oauth]\nstorage="file"\n')
        with self.assertRaisesRegex(ParticipantError, "--manual kimi"):
            council_other.kimi("packet", self.turn)
        self.assertEqual(list(self.turn.iterdir()), [])

    def test_unrelated_fallback_key_missing_export_and_runtime_override_are_manual(self):
        for credential in ('api_key_env="UNSET_COUNCIL_KIMI_KEY"', '[providers.p.env]\nKIMI_API_KEY="other-provider"'):
            (self.kimi / "config.toml").write_text(
                'default_model="m"\n[models.m]\nprovider="p"\nmodel="x"\n[providers.p]\ntype="openai"\n'
                + credential)
            with self.assertRaisesRegex(ParticipantError, "nonempty API key"):
                council_other.kimi("secret packet", self.turn)
        os.environ["KIMI_CODE_FLOW_CONFIG"] = "other-project.json"
        with self.assertRaisesRegex(ParticipantError, "startup overrides"):
            council_other.kimi("secret packet", self.turn)
        self.assertEqual(list(self.turn.iterdir()), [])

    def test_an_acp_end_turn_with_partial_text_and_failed_engine_record_is_rejected(self):
        session = "session_00000000-0000-0000-0000-000000000000"
        folder = self.kimi / "sessions" / "work" / session / "agents" / "main"
        folder.mkdir(parents=True)
        records = [{"type": "context.append_loop_event", "event": {"type": "content.part",
                    "part": {"type": "text", "text": "partial"}}},
                   {"type": "llm.tools_snapshot", "tools": []},
                   {"type": "context.append_loop_event", "event": {"type": "step.end", "finishReason": "end_turn"}},
                   {"type": "turn.ended", "reason": "failed", "modelSteps": [{}]}]
        (folder / "wire.jsonl").write_text("\n".join(map(json.dumps, records)))
        with patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.kimi)}):
            with self.assertRaisesRegex(ValueError, "successful inference"):
                verified_reply(session)

    @unittest.skipUnless(shutil.which("kimi"), "Kimi Code CLI is not installed")
    def test_native_acp_turn_sends_only_the_packet_to_selected_loopback_model(self):
        import subprocess
        version = subprocess.check_output(["kimi", "--version"], text=True).strip()
        if version != "2.8.1":
            self.skipTest(f"ACP transport is verified for Kimi 2.8.1, installed {version}")
        records = []
        final_text = "Kimi vote\n" + "e" * 40_000
        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                records.append((body, self.headers.get('Authorization')))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for delta, reason in (({"role": "assistant", "content": final_text}, None), ({}, "stop")):
                    event = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 10,
                             "model": "fixture-model", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                    self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                config_path = self.kimi / "config.toml"
                config = (
                    'default_model="chosen"\n[models.chosen]\nprovider="local"\nmodel="fixture-model"\n'
                    'max_context_size=65536\ncapabilities=["tool_use"]\n[providers.local]\ntype="openai"\n'
                    f'base_url="http://127.0.0.1:{server.server_port}/v1"\napi_key_env="FIXTURE_PROVIDER_KEY"\n')
                config_path.write_text(config)
                (self.kimi / "AGENTS.md").write_text("PRIVATE_NATIVE_INSTRUCTION")
                os.environ['FIXTURE_PROVIDER_KEY'] = 'synthetic-only'
                state = probe("kimi")
                self.assertTrue(state["automatic"], state)
                self.assertEqual(records, [])
                packet = 'Discuss this literal evidence.\n@reference\n' + 'z' * 135_000
                try:
                    reply = run_participant("kimi", packet, self.turn / 'record', timeout=15)
                except ParticipantError:
                    self.fail((self.turn / "record/stderr").read_text())
                self.assertEqual(reply, final_text)
                self.assertEqual(len(records), 1)
                body, auth = records[0]
                self.assertEqual((body['model'], auth), ('fixture-model', 'Bearer synthetic-only'))
                self.assertEqual(body.get("tools", []), [])
                self.assertNotIn("PRIVATE_NATIVE_INSTRUCTION", json.dumps(body))
                self.assertEqual([m['content'] for m in body['messages'] if m['role'] == 'system'],
                                 ['Discuss only the supplied council packet.'])
                self.assertIn(packet, [m['content'] for m in body['messages'] if m['role'] == 'user'])
                self.assertFalse((self.kimi / 'sessions').exists())

                for index, ref in enumerate(('provider_id="local"', 'provider_id="local"\nprovider="older"')):
                    with self.subTest(reference=ref):
                        canonical = config.replace('provider="local"', ref).replace(
                            'model="fixture-model"', 'name="canonical-model"')
                        config_path.write_text(canonical + '\n[providers.older]\ntype="openai"\n'
                                               f'base_url="http://127.0.0.1:{server.server_port}/v1"\napi_key="old-key"\n')
                        reply = run_participant("kimi", "Check canonical fields", self.turn / f"canonical-{index}")
                        self.assertEqual(reply, final_text)
                        self.assertEqual((records[-1][0]["model"], records[-1][1]),
                                         ("canonical-model", "Bearer synthetic-only"))

                # The native KIMI_MODEL_* overlay takes priority over the configured
                # alias. The setup probe opens a real session but sends no prompt.
                os.environ.update(KIMI_MODEL_NAME="environment-model", KIMI_MODEL_API_KEY="fixture-env-key",
                                  KIMI_MODEL_PROVIDER_TYPE="openai", KIMI_MODEL_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1")
                state = probe("kimi")
                self.assertTrue(state["automatic"], state)
                self.assertEqual(len(records), 3)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
