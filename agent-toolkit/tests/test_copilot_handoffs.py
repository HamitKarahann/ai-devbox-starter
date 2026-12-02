"""Exercise the Copilot receipt command using the native JSONL event shapes."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from uuid import UUID


INSTALL = Path(__file__).resolve().parents[1] / "install.py"
SESSION = str(UUID(int=1))
REQUEST = str(UUID(int=2))
INTERACTION = str(UUID(int=3))
CODER = str(UUID(int=4))
REVIEWER = str(UUID(int=5))
FOLLOWUP = str(UUID(int=6))
FOLLOWUP_INTERACTION = str(UUID(int=7))
RUN = "20261202T024517Z-3f2be7a59ed3"
SECRET = "fixture private text"


def event(kind, *, agent=None, event_id=None, **data):
    result = {"type": kind, "data": data}
    if agent is not None:
        result["agentId"] = agent
    if event_id is not None:
        result["id"] = event_id
    return result


def request(event_id=REQUEST, interaction=INTERACTION, *, agent=None):
    return event("user.message", agent=agent, event_id=event_id,
                 interactionId=interaction, content=SECRET)


def handoff(role, agent, call_id, *, prompt=SECRET, interaction=INTERACTION):
    worker = {"toolCallId": call_id, "agentName": role, "interactionId": interaction}
    return [
        event("tool.execution_start", toolCallId=call_id, toolName="task",
              arguments={"agent_type": role, "name": role, "mode": "sync", "prompt": prompt}),
        event("subagent.selected", toolCallId=call_id, agentName=role),
        event("subagent.started", agent=agent, **worker),
        request(str(UUID(int=8)), interaction, agent=agent),
        event("subagent.completed", agent=agent, **worker),
        event("tool.execution_complete", toolCallId=call_id, interactionId=interaction,
              success=True, result={"content": SECRET}),
    ]


class CopilotHandoffs(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = dict(os.environ, HOME=str(self.root), COPILOT_HOME=str(self.root / "copilot config"),
                        COPILOT_AGENT_SESSION_ID=SESSION)
        self.env.pop("COPILOT_CLI", None)
        self.log = Path(self.env["COPILOT_HOME"]) / "session-state" / SESSION / "events.jsonl"
        self.log.parent.mkdir(parents=True)
        self.coder = handoff("devbox-coder", CODER, "call_coder")
        self.reviewer = handoff("devbox-reviewer", REVIEWER, "call_reviewer")
        self.header = [event("session.start", sessionId=SESSION), request()]

    def write_log(self, *events):
        self.log.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")

    def verify(self, *arguments, succeeds=True):
        result = subprocess.run([str(INSTALL), "verify-copilot-handoffs", *arguments],
                                cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0 if succeeds else 1, result.stdout + result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.assertFalse(result.stderr if succeeds else result.stdout)
        return result.stdout if succeeds else result.stderr

    def test_current_request_receipt_is_read_only(self):
        self.write_log(*self.header, *self.coder, *self.reviewer)
        before = self.log.read_bytes()
        output = self.verify()
        self.assertEqual(output.splitlines(), [
            f"Copilot session: {SESSION}",
            f"User request: {REQUEST}",
            f"devbox-coder: {CODER}",
            f"devbox-reviewer: {REVIEWER}",
        ])
        self.assertEqual(self.log.read_bytes(), before)
        self.assertFalse((self.root / ".local").exists())

    def test_explicit_request_allows_audit_after_a_follow_up(self):
        self.write_log(*self.header, *self.coder, *self.reviewer, request(FOLLOWUP, FOLLOWUP_INTERACTION))
        self.assertIn("latest devbox-coder", self.verify(succeeds=False))
        self.env["COPILOT_AGENT_SESSION_ID"] = str(UUID(int=99))
        self.assertIn(f"User request: {REQUEST}", self.verify("--session", SESSION, "--request", REQUEST))
        missing = self.verify("--session", SESSION, "--request", CODER, succeeds=False)
        self.assertIn("No matching root Copilot user request", missing)

    def test_review_from_follow_up_does_not_finish_explicit_request(self):
        review = handoff("devbox-reviewer", REVIEWER, "call_review", interaction=FOLLOWUP_INTERACTION)
        self.write_log(*self.header, *self.coder, request(FOLLOWUP, FOLLOWUP_INTERACTION), *review)
        self.assertIn("independent devbox-reviewer", self.verify("--request", REQUEST, succeeds=False))

    def test_no_session_discovery_or_log_mismatch(self):
        self.write_log(*self.header, *self.coder, *self.reviewer)
        del self.env["COPILOT_AGENT_SESSION_ID"]
        self.assertIn("Provide a Copilot session UUID", self.verify(succeeds=False))
        self.assertIn("Provide a Copilot session UUID", self.verify("--session", "../other", succeeds=False))
        self.assertIn("Cannot open events.jsonl", self.verify("--session", CODER, succeeds=False))
        self.write_log(event("session.start", sessionId=CODER), *self.header[1:], *self.coder, *self.reviewer)
        self.assertIn("does not match", self.verify("--session", SESSION, succeeds=False))

    def test_rejects_bad_or_oversized_event(self):
        self.write_log(*self.header, *self.coder, *self.reviewer)
        before = self.log.read_bytes()
        for suffix, diagnostic in (
                ((SECRET + "\n").encode(), "Malformed Copilot event"),
                (b'{"type": "other", "data": {}}', "Incomplete Copilot event"),
                (b"x" * (4 * 1024 * 1024 + 1) + b"\n", "exceeds the 4 MiB limit")):
            with self.subTest(diagnostic=diagnostic):
                self.log.write_bytes(before + suffix)
                self.assertIn(diagnostic, self.verify(succeeds=False))

    def test_rejects_selection_failure_wrong_role_and_nested_task(self):
        for issue in ("selection only", "tool failed", "different completion agent", "wrong worker",
                      "nested task", "stale interaction"):
            with self.subTest(issue=issue):
                coder = handoff("devbox-coder", CODER, "call_coder")
                if issue == "selection only":
                    coder = coder[:2] + coder[-1:]
                elif issue == "tool failed":
                    coder[-1]["data"]["success"] = False
                elif issue == "different completion agent":
                    coder[-2]["agentId"] = REVIEWER
                elif issue == "wrong worker":
                    coder[2]["data"]["agentName"] = "general-purpose"
                    coder[-2]["data"]["agentName"] = "general-purpose"
                elif issue == "nested task":
                    coder[0]["agentId"] = REVIEWER
                else:
                    for row in coder[2:]:
                        row["data"]["interactionId"] = FOLLOWUP_INTERACTION
                self.write_log(*self.header, *coder, *self.reviewer)
                self.assertIn("latest devbox-coder", self.verify(succeeds=False))

    def test_rejects_overlap_same_worker_and_older_review(self):
        same_worker = handoff("devbox-reviewer", CODER, "call_same_worker")
        fix = handoff("devbox-coder", str(UUID(int=9)), "call_fix")
        refactor = handoff("devbox-refactorer", str(UUID(int=10)), "call_refactor")
        for timeline in (
                self.coder[:-1] + self.reviewer[:1] + self.coder[-1:] + self.reviewer[1:],
                self.coder + same_worker,
                self.coder + self.reviewer + fix,
                self.coder + self.reviewer + refactor):
            with self.subTest(call_count=len(timeline)):
                self.write_log(*self.header, *timeline)
                self.assertIn("independent devbox-reviewer", self.verify(succeeds=False))

    def test_failed_fix_cannot_reuse_earlier_receipt_and_successful_retry_can(self):
        failed = handoff("devbox-coder", str(UUID(int=9)), "call_failed")
        failed[-1]["data"]["success"] = False
        self.write_log(*self.header, *self.coder, *self.reviewer, *failed)
        self.assertIn("latest devbox-coder", self.verify(succeeds=False))
        fix_agent = str(UUID(int=10))
        retry = handoff("devbox-coder", fix_agent, "call_retry")
        review_agent = str(UUID(int=11))
        recheck = handoff("devbox-reviewer", review_agent, "call_recheck")
        self.write_log(*self.header, *self.coder, *self.reviewer, *failed, *retry, *recheck)
        output = self.verify()
        self.assertIn(f"devbox-coder: {fix_agent}", output)
        self.assertIn(f"devbox-reviewer: {review_agent}", output)

    def test_latest_reviewer_failure_or_pending_blocks_earlier_success(self):
        new_review = handoff("devbox-reviewer", str(UUID(int=9)), "call_recheck")
        new_review[-1]["data"]["success"] = False
        for timeline in (new_review, new_review[:3]):
            with self.subTest(reviewer_finished=len(timeline) == len(new_review)):
                self.write_log(*self.header, *self.coder, *self.reviewer, *timeline)
                self.assertIn("latest independent devbox-reviewer", self.verify(succeeds=False))

    def live_shell(self, call_id, age_seconds=0):
        launch = event("tool.execution_start", toolCallId=call_id, toolName="bash",
                       arguments={"command": "pwd && devbox-toolkit verify-copilot-handoffs", "mode": "sync"})
        launch["timestamp"] = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        return launch

    def test_live_shell_uses_open_verifier_in_current_request(self):
        self.env["COPILOT_CLI"] = "1"
        self.write_log(*self.header, *self.coder, *self.reviewer, self.live_shell("call_live"))
        self.assertIn(f"User request: {REQUEST}", self.verify())
        self.write_log(*self.header, *self.coder, *self.reviewer,
                       request(FOLLOWUP, FOLLOWUP_INTERACTION), self.live_shell("call_live"))
        self.assertIn("latest devbox-coder", self.verify(succeeds=False))

    def test_live_shell_rejects_completed_verifier_from_prior_request(self):
        self.env["COPILOT_CLI"] = "1"
        self.write_log(*self.header, *self.coder, *self.reviewer, self.live_shell("call_previous"),
                       event("tool.execution_complete", toolCallId="call_previous",
                             interactionId=INTERACTION, success=True))
        self.assertIn("could not associate this check with the current Copilot shell event",
                      self.verify(succeeds=False))
        self.assertIn(f"User request: {REQUEST}", self.verify("--session", SESSION, "--request", REQUEST))

    def test_live_shell_reports_pending_when_open_verifier_event_is_old(self):
        self.env["COPILOT_CLI"] = "1"
        self.write_log(*self.header, *self.coder, *self.reviewer,
                       self.live_shell("call_old", age_seconds=30))
        output = self.verify(succeeds=False)
        self.assertIn("could not associate this check with the current Copilot shell event", output)
        self.assertIn("separate foreground command", output)
        self.assertIn("--session UUID --request UUID", output)

    def agreed_run(self):
        archive = self.root / "decisions" / RUN
        archive.mkdir(parents=True)
        participants = ["codex", "claude"]
        artifacts = {"brief.md": b"brief", "candidate-v1.md": b"candidate", "decision.md": b"report"}
        candidate_hash = hashlib.sha256(artifacts["candidate-v1.md"]).hexdigest()
        for participant in participants:
            artifacts[f"{participant}-vote.json"] = json.dumps({
                "participant": participant,
                "candidate_id": f"{RUN}/candidate-v1@sha256:{candidate_hash}",
                "verdict": "accept",
                "reason": SECRET,
                "blocking_objections": [],
            }).encode()
        for name, data in artifacts.items():
            (archive / name).write_bytes(data)
        (archive / "state.json").write_text(json.dumps({
            "version": 1, "project": str(self.root), "run_id": RUN, "status": "agreed",
            "participants": participants, "artifacts": {
                name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()
            }, "transport_files": {},
        }), encoding="utf-8")
        return archive

    def test_agreed_council_binding_checks_both_exact_prompt_lines(self):
        archive = self.agreed_run()
        line = f"Council run: {RUN}"
        coder = handoff("devbox-coder", CODER, "call_coder", prompt=f"{SECRET}\n{line}\n")
        reviewer = handoff("devbox-reviewer", REVIEWER, "call_reviewer", prompt=f"{line}\n{SECRET}")
        self.write_log(*self.header, *coder, *reviewer)
        snapshot = {path.name: path.read_bytes() for path in archive.iterdir()}
        self.assertIn(line, self.verify("--run-dir", str(archive.relative_to(self.root))))
        self.assertEqual(snapshot, {path.name: path.read_bytes() for path in archive.iterdir()})
        missing_line = handoff("devbox-coder", CODER, "call_unbound", prompt="Prefix " + line)
        self.write_log(*self.header, *missing_line, *reviewer)
        self.assertIn("latest devbox-coder task", self.verify("--run-dir", str(archive), succeeds=False))
        self.write_log(*self.header, *coder, *self.reviewer)
        self.assertIn("independent devbox-reviewer", self.verify("--run-dir", str(archive), succeeds=False))
        self.write_log(*self.header, *coder, *reviewer)
        (archive / "decision.md").write_text("Changed report", encoding="utf-8")
        self.assertIn("Cannot verify the agreed Council archive",
                      self.verify("--run-dir", str(archive), succeeds=False))

    def test_latest_reviewer_without_council_marker_blocks_earlier_bound_review(self):
        archive = self.agreed_run()
        line = f"Council run: {RUN}"
        coder = handoff("devbox-coder", CODER, "call_coder", prompt=line)
        reviewer = handoff("devbox-reviewer", REVIEWER, "call_reviewer", prompt=line)
        for state in ("pending", "failed", "successful"):
            with self.subTest(state=state):
                later = handoff("devbox-reviewer", str(UUID(int=9)), "call_unbound")
                if state == "pending":
                    later = later[:3]
                elif state == "failed":
                    later[-1]["data"]["success"] = False
                self.write_log(*self.header, *coder, *reviewer, *later)
                self.assertIn("Council run line", self.verify("--run-dir", str(archive), succeeds=False))

    def test_overlapping_implementation_handoffs_block_serial_receipt(self):
        archive = self.agreed_run()
        line = f"Council run: {RUN}"
        coder = handoff("devbox-coder", CODER, "call_coder", prompt=line)
        reviewer = handoff("devbox-reviewer", REVIEWER, "call_reviewer", prompt=line)
        for state, role, prompt in (
                ("fails after later coder completes", "devbox-coder", line),
                ("unbound refactorer completes", "devbox-refactorer", SECRET),
                ("bound coder completes", "devbox-coder", line)):
            with self.subTest(state=state):
                earlier = handoff(role, str(UUID(int=9)), "call_earlier", prompt=prompt)
                if state == "fails after later coder completes":
                    earlier[-1]["data"]["success"] = False
                self.write_log(*self.header, *earlier[:-2], *coder, *earlier[-2:], *reviewer)
                self.assertIn("Implementation tasks overlap", self.verify("--run-dir", str(archive), succeeds=False))


if __name__ == "__main__":
    unittest.main()
