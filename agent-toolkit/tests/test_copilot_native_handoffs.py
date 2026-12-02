"""Run with an installed Copilot CLI using:

DEVBOX_TEST_NATIVE_COPILOT=1 python3 -m unittest discover -s agent-toolkit/tests -p test_copilot_native_handoffs.py -v

The loopback provider scripts tool calls to test native dispatch and live receipts.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest


TOOLKIT = Path(__file__).resolve().parents[1]
BRIEF = "Delegate the forecast.txt edit to devbox-coder, then have devbox-reviewer inspect it."


def task(role, instruction):
    return {"agent_type": role, "name": role, "description": f"Assign {role}",
            "prompt": instruction, "mode": "sync"}


@unittest.skipUnless(os.environ.get("DEVBOX_TEST_NATIVE_COPILOT") == "1",
                     "set DEVBOX_TEST_NATIVE_COPILOT=1 to test the native CLI")
class CopilotNativeHandoffs(unittest.TestCase):
    def test_live_handoffs_bind_to_current_request_after_resume(self):
        copilot = shutil.which("copilot")
        if copilot is None:
            self.skipTest("Copilot CLI is unavailable")

        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="devbox-copilot-test-"))
        scratch = Path(temporary).resolve()
        home, project, bin_dir = (scratch / name for name in ("home", "project", "bin"))
        for directory in (home, project, bin_dir):
            directory.mkdir()
        # Use the checkout's executable under the same command name as the devbox image.
        (bin_dir / "devbox-toolkit").symlink_to(TOOLKIT / "install.py")
        config = home / ".copilot"
        env = {
            "PATH": os.pathsep.join((str(bin_dir), os.environ.get("PATH", os.defpath))),
            "HOME": str(home),
            "COPILOT_HOME": str(config),
            "COPILOT_OFFLINE": "true",
            "COPILOT_AUTO_UPDATE": "false",
            "COPILOT_DISABLE_LOGIN_SHELL_ENV": "true",
            "COPILOT_PLUGIN_DIR_ONLY": "true",
            "COPILOT_PROVIDER_API_KEY": "fixture-key",
            "COPILOT_MODEL": "gpt-4.1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "ALL_PROXY": "http://127.0.0.1:1",
            "NO_PROXY": "127.0.0.1",
            "USE_TGREP": "false",
        }
        installed = subprocess.run(
            ["devbox-toolkit", "install", "--cli", "copilot", "--home", str(home)],
            cwd=project, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)

        forecast = project / "forecast.txt"
        forecast.write_text("forecast: old\n", encoding="utf-8")
        verify_command = (
            'devbox-toolkit verify-copilot-handoffs && '
            'devbox-toolkit verify-copilot-handoffs --session "$COPILOT_AGENT_SESSION_ID" && '
            'printf "Verified from shell session %s\\n" "$COPILOT_AGENT_SESSION_ID"'
        )
        steps = [
            ("task", task("devbox-coder", "Change forecast: old to forecast: new in forecast.txt.")),
            ("edit", {"path": str(forecast), "old_str": "forecast: old", "new_str": "forecast: new"}),
            (None, "Coder changed forecast.txt."),
            ("task", task("devbox-reviewer", "Read forecast.txt and report the current forecast.")),
            ("view", {"path": str(forecast)}),
            (None, "Reviewer observed forecast: new."),
            ("bash", {"description": "Verify this request's native handoffs", "mode": "sync",
                      "command": verify_command}),
            (None, "Fixture finished."),
            ("bash", {"description": "Verify new request in the resumed session", "mode": "sync",
                      "command": "devbox-toolkit verify-copilot-handoffs"}),
            (None, "Resumed fixture finished."),
        ]
        requests = []

        class ScriptedProvider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, request))
                step = len(requests)
                tool, reply = steps[step - 1] if step <= len(steps) else (None, "Unexpected request.")
                message = {"role": "assistant", "content": reply}
                finish_reason = "stop"
                if tool:
                    message.update(content=None, tool_calls=[{
                        "id": f"call_fixture_{step}", "type": "function",
                        "function": {"name": tool, "arguments": json.dumps(reply)},
                    }])
                    finish_reason = "tool_calls"
                payload = json.dumps({
                    "id": f"fixture-{step}", "object": "chat.completion", "created": 1,
                    "model": request["model"],
                    "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 3, "total_tokens": 103},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), ScriptedProvider) as provider:
            thread = Thread(target=provider.serve_forever, daemon=True)
            thread.start()
            env["COPILOT_PROVIDER_BASE_URL"] = f"http://127.0.0.1:{provider.server_port}/v1"
            args = [copilot, "--no-auto-update", "--disable-builtin-mcps", "--disable-client-telemetry",
                    "--stream", "off", "--sync-session=off", "--output-format", "json", "--allow-all-tools"]
            try:
                run = subprocess.run(
                    [*args, "--trust-folder", "-p", BRIEF],
                    cwd=project, env=env, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                events = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
                session_id = next(event["data"]["sessionId"] for event in events if event["type"] == "session.start")
                resumed = subprocess.run(
                    [*args, "--resume", session_id, "-p", "Verify handoffs for this new request."],
                    cwd=project, env=env, capture_output=True, text=True, timeout=30,
                )
            finally:
                provider.shutdown()
                thread.join()
        diagnostic = resumed.stdout + resumed.stderr
        self.assertEqual(resumed.returncode, 0, diagnostic)
        self.assertEqual([path for path, _ in requests], ["/v1/chat/completions"] * len(steps), diagnostic)
        expected_context = {
            1: ("agent_type=devbox-coder", "agent_type=devbox-reviewer", "verify-copilot-handoffs", BRIEF),
            2: ("Read the assigned task, acceptance criteria, and relevant design contracts.",),
            4: ("Coder changed forecast.txt.",),
            5: ("Review the specified stable code snapshot against the brief, design, and acceptance criteria.",),
            6: ("forecast: new",),
            7: ("Reviewer observed forecast: new.",),
        }
        for step, snippets in expected_context.items():
            context = json.dumps(requests[step - 1][1]["messages"])
            for snippet in snippets:
                self.assertTrue(snippet in context, f"Provider request {step} did not contain {snippet!r}")
        self.assertEqual(forecast.read_text(encoding="utf-8"), "forecast: new\n")

        receipt = config / "session-state" / session_id / "events.jsonl"
        events = [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines()]
        request_id, resumed_request_id = (event["id"] for event in events
                                          if event["type"] == "user.message" and not event.get("agentId"))
        self.assertNotEqual(request_id, resumed_request_id)
        agent_ids = {event["data"]["agentName"]: event["agentId"]
                     for event in events if event["type"] == "subagent.completed"}
        self.assertEqual(set(agent_ids), {"devbox-coder", "devbox-reviewer"})
        self.assertNotEqual(agent_ids["devbox-coder"], agent_ids["devbox-reviewer"])
        completed = {event["data"]["toolCallId"]: event
                     for event in events if event["type"] == "tool.execution_complete"}
        for call, role in (("call_fixture_2", "devbox-coder"), ("call_fixture_5", "devbox-reviewer")):
            self.assertEqual(completed[call]["agentId"], agent_ids[role])
            self.assertTrue(completed[call]["data"]["success"])
        shell = completed["call_fixture_7"]
        self.assertFalse(shell.get("agentId"))
        output = shell["data"]["result"]["content"]
        self.assertIn(f"Verified from shell session {session_id}", output)
        rejected = completed["call_fixture_9"]["data"]
        denial = rejected["result"]["content"]
        self.assertEqual(rejected["shellExecution"]["exitCode"], 1, denial)
        missing_handoff = "no successful latest devbox-coder handoff"
        self.assertTrue(missing_handoff in denial or "Pending:" in denial, denial)
        self.assertNotIn("Copilot session:", denial)

        def audit(request):
            return subprocess.run(
                ["devbox-toolkit", "verify-copilot-handoffs", "--session", session_id, "--request", request],
                cwd=project, env=env, capture_output=True, text=True, timeout=30,
            )

        audited = audit(request_id)
        self.assertEqual(audited.returncode, 0, audited.stdout + audited.stderr)
        for label, identifier in {"Copilot session": session_id, "User request": request_id, **agent_ids}.items():
            line = f"{label}: {identifier}"
            self.assertEqual(output.splitlines().count(line), 2, output)
            self.assertIn(line, audited.stdout.splitlines())
        missing = audit(resumed_request_id)
        self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
        self.assertIn(missing_handoff, missing.stderr)
