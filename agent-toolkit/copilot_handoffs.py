"""Verify serial native Copilot task handoffs for one user request."""
import argparse
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import stat
import time


MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_EVENT_BYTES = 4 * 1024 * 1024
LIVE_WAIT_SECONDS = 4.0
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
WRITERS = {"devbox-coder", "devbox-refactorer"}
REVIEWER = "devbox-reviewer"
ROLES = WRITERS | {REVIEWER}


def is_uuid(value):
    return isinstance(value, str) and UUID.fullmatch(value) is not None


class JournalPending(ValueError):
    """The expected live receipt has not reached the local journal."""


def events(stream):
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Copilot events.jsonl must be a regular file.")
    remaining = info.st_size
    if remaining > MAX_LOG_BYTES:
        raise ValueError("Copilot events.jsonl exceeds the 64 MiB verification limit.")
    line_number = 0
    while remaining:
        line = stream.readline(min(remaining, MAX_EVENT_BYTES + 1))
        line_number += 1
        if len(line) > MAX_EVENT_BYTES:
            raise ValueError(f"Copilot event at line {line_number} exceeds the 4 MiB limit.")
        if not line.endswith(b"\n"):
            raise JournalPending(f"Incomplete Copilot event at line {line_number}.")
        remaining -= len(line)
        try:
            event = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ValueError(f"Malformed Copilot event at line {line_number}.") from None
        if (not isinstance(event, dict) or not isinstance(event.get("type"), str)
                or not isinstance(event.get("data"), dict)):
            raise ValueError(f"Malformed Copilot event at line {line_number}.")
        yield line_number, event


@dataclass
class Handoff:
    role: str
    start: int
    bound: bool
    agent: str | None = None
    child_completed: bool = False
    end: int | None = None
    successful: bool = False
    invalid: bool = False

    def worker_event(self, kind, agent, name):
        if name != self.role or not is_uuid(agent) or self.end is not None:
            self.invalid = True
        elif kind == "subagent.started" and self.agent is None:
            self.agent = agent
        elif kind == "subagent.completed" and self.agent == agent and not self.child_completed:
            self.child_completed = True
        else:
            self.invalid = True

    def tool_result(self, position, success):
        if self.end is not None:
            self.invalid = True
        elif success is False or self.child_completed:
            self.end = position
            self.successful = success is True and self.child_completed
        else:
            # A successful scheduling result can precede an async worker's handoff.
            self.invalid = True

    def verified(self):
        return self.successful and not self.invalid


def live_verifier_shell(event, live_since):
    data = event["data"]
    args = data.get("arguments")
    if data.get("toolName") != "bash" or not isinstance(args, dict) or args.get("mode") == "async":
        return False
    command = args.get("command")
    if not isinstance(command, str) or "verify-copilot-handoffs" not in command:
        return False
    try:
        timestamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
        tokens = shlex.shlex(command, posix=True, punctuation_chars=True)
        tokens.whitespace_split = True
        words = list(tokens)
    except (KeyError, AttributeError, ValueError, OSError, OverflowError):
        return False
    return timestamp >= live_since and any(
        (index == 0 or words[index - 1] in ("&&", "||", ";"))
        and Path(program).name in ("devbox-toolkit", "install.py")
        and action == "verify-copilot-handoffs"
        for index, (program, action) in enumerate(zip(words, words[1:]))
    )


def request_handoffs(stream, session, selected_request, council, live_since):
    request = interaction = None
    calls = {}
    live_shells = set()
    header_seen = False
    for position, event in events(stream):
        kind, data = event["type"], event["data"]
        root = "agentId" not in event
        if kind == "session.start" or position == 1:
            if (position != 1 or kind != "session.start" or not root
                    or data.get("sessionId") != session):
                raise ValueError("Copilot session log does not match the requested session ID.")
            header_seen = True
            continue
        if kind == "user.message" and root:
            if selected_request and request:
                break
            candidate = event.get("id")
            if selected_request and candidate != selected_request:
                continue
            request, interaction = candidate, data.get("interactionId")
            if not is_uuid(request) or not is_uuid(interaction):
                raise ValueError(f"Malformed root Copilot user request at line {position}.")
            calls.clear()
            live_shells.clear()
            continue
        if request is None:
            continue
        call_id = data.get("toolCallId")
        if live_since is not None and root:
            if kind in ("assistant.turn_end", "abort", "session.resume", "session.shutdown"):
                live_shells.clear()
            elif isinstance(call_id, str) and kind == "tool.execution_complete":
                live_shells.discard(call_id)
            elif (isinstance(call_id, str) and kind == "tool.execution_start"
                  and data.get("interactionId", interaction) == interaction and live_verifier_shell(event, live_since)):
                live_shells.add(call_id)
        if root and kind == "tool.execution_start" and data.get("toolName") == "task":
            # Native task starts may omit interactionId. The worker events and
            # root completion identify which interaction actually ran the task.
            if data.get("interactionId", interaction) != interaction:
                continue
            args = data.get("arguments")
            if not isinstance(args, dict) or not isinstance(call_id, str) or not call_id:
                raise ValueError(f"Malformed root Copilot task at line {position}.")
            role = args.get("agent_type")
            if not isinstance(role, str) or role not in ROLES:
                continue
            if call_id in calls:
                raise ValueError(f"Duplicate root Copilot task at line {position}.")
            prompt = args.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError(f"Malformed root Copilot task prompt at line {position}.")
            bound = council is None or council in prompt.splitlines()
            calls[call_id] = Handoff(role, position, bound)
            continue
        if data.get("interactionId") != interaction or not isinstance(call_id, str):
            continue
        call = calls.get(call_id)
        if call is None:
            continue
        if not root and kind in ("subagent.started", "subagent.completed", "subagent.failed"):
            call.worker_event(kind, event["agentId"], data.get("agentName"))
        elif root and kind == "tool.execution_complete":
            call.tool_result(position, data.get("success"))
    if live_since is not None and not live_shells:
        raise JournalPending()
    if not header_seen:
        raise ValueError("Copilot session log is empty.")
    if request is None:
        raise ValueError("No matching root Copilot user request was found.")
    return request, list(calls.values())


def verified_pair(calls):
    writers = [call for call in calls if call.role in WRITERS]
    coders = [call for call in writers if call.role == "devbox-coder"]
    if not coders or not coders[-1].verified():
        raise ValueError("The selected request has no successful latest devbox-coder handoff.")
    coder = coders[-1]
    if not coder.bound:
        raise ValueError("The latest devbox-coder task is missing the exact Council run line.")
    if any(call.end is None for call in writers) or not writers[-1].verified():
        raise ValueError("Implementation work is unresolved in the selected request.")
    if any(previous.end > current.start for previous, current in zip(writers, writers[1:])):
        raise ValueError("Implementation tasks overlap. Copilot handoff verification requires serial dispatch.")
    last_write = writers[-1].end
    writer_agents = {call.agent for call in writers}
    reviewer = next((call for call in reversed(calls)
                     if call.role == REVIEWER and call.start > last_write), None)
    if reviewer is None or not reviewer.bound or not reviewer.verified() or reviewer.agent in writer_agents:
        raise ValueError("The selected request has no successful latest independent devbox-reviewer handoff "
                         "after implementation finished with any required Council run line.")
    return coder.agent, reviewer.agent


def read_handoffs(path, session, request, council, live_since):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise JournalPending("Cannot open events.jsonl for the selected Copilot session.") from None
    except OSError:
        raise ValueError("Cannot open events.jsonl for the selected Copilot session.") from None
    with os.fdopen(fd, "rb") as stream:
        return request_handoffs(stream, session, request, council, live_since)


def main(argv=None):
    started_at = time.time()
    parser = argparse.ArgumentParser(prog="devbox-toolkit verify-copilot-handoffs", description=__doc__)
    parser.add_argument("--session", metavar="UUID", help="Copilot session ID (defaults to COPILOT_AGENT_SESSION_ID)")
    parser.add_argument("--request", metavar="UUID", help="root user event ID (defaults to the latest user request)")
    parser.add_argument("--run-dir", metavar="PATH", type=Path, help="bind both task prompts to an agreed Council run")
    args = parser.parse_args(argv)
    shell_session = os.environ.get("COPILOT_AGENT_SESSION_ID")
    session = args.session if args.session is not None else shell_session
    if not is_uuid(session):
        raise ValueError("Provide a Copilot session UUID with --session or COPILOT_AGENT_SESSION_ID.")
    if args.request is not None and not is_uuid(args.request):
        raise ValueError("Provide a root Copilot user event UUID with --request.")

    council = None
    if args.run_dir is not None:
        from workflow_state import council_reference
        try:
            run_id = council_reference(Path.cwd().resolve(), args.run_dir)["run_id"]
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise ValueError("Cannot verify the agreed Council archive for this project.") from None
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}", run_id):
            raise ValueError("The agreed Council archive has an invalid run ID.")
        council = f"Council run: {run_id}"

    home = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot").expanduser()
    event_log = home / "session-state" / session / "events.jsonl"
    live = args.request is None and session == shell_session and os.environ.get("COPILOT_CLI") == "1"
    live_since = started_at - LIVE_WAIT_SECONDS if live else None
    deadline = time.monotonic() + LIVE_WAIT_SECONDS
    while True:
        try:
            request, calls = read_handoffs(event_log, session, args.request, council, live_since)
            break
        except JournalPending:
            if not live:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Pending: could not associate this check with the current Copilot shell event. "
                                 "Run the verifier as a separate foreground command, or audit after the turn "
                                 "with --session UUID --request UUID.") from None
            time.sleep(min(0.2, remaining))
    coder, reviewer = verified_pair(calls)
    print(f"Copilot session: {session}\nUser request: {request}\ndevbox-coder: {coder}\n{REVIEWER}: {reviewer}")
    if council is not None:
        print(council)
