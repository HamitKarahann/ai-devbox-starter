"""One Kimi Code ACP session. The council bounds the process group, stderr and wall time."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def verified_reply(session):
    # Kimi's ACP maps some failed turns to end_turn, and emits compaction
    # diagnostics as agent_message_chunk. Use the private engine journal to
    # distinguish actual assistant text and a completed inference.
    if not re.fullmatch(r"session_[0-9a-f-]{36}", session):
        raise ValueError("Unrecognized Kimi session ID")
    journals = list((Path(os.environ["KIMI_CODE_HOME"]) / "sessions").glob(f"*/{session}/agents/main/wire.jsonl"))
    if len(journals) != 1 or journals[0].stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Cannot verify Kimi's private turn record")
    chunks = []
    endings = []
    inventories = []
    finish_reasons = []
    with journals[0].open("rb") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("type") == "context.append_loop_event":
                part = event["event"]
                if part.get("type") == "content.part" and part["part"].get("type") == "text":
                    chunks.append(part["part"]["text"])
                elif part.get("type") == "step.end":
                    finish_reasons.append(part.get("finishReason"))
            elif event.get("type") == "llm.tools_snapshot":
                inventories.append(event["tools"])
            elif event.get("type") == "turn.ended":
                endings.append(event)
            elif event.get("type") in {"tool.call.started", "compaction.started"}:
                raise ValueError("Kimi attempted tool use or context compaction")
    if (len(endings) != 1 or endings[0].get("reason") != "completed"
            or len(endings[0].get("modelSteps", [])) != 1 or inventories != [[]]
            or finish_reasons != ["end_turn"] or not any(chunks)):
        raise ValueError("Kimi did not record one successful inference")
    return "".join(chunks)


def exchange(cli, *, probe):
    # Never pass the packet or a credential as a process argument.
    packet = None if probe else sys.stdin.buffer.read().decode()
    workspace = str(Path.cwd() / "workspace")
    with subprocess.Popen([cli, "acp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=workspace) as child:
        remaining = 8 * 1024 * 1024
        session = None

        def request(number, method, params):
            nonlocal remaining
            message = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
            child.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            child.stdin.flush()
            while True:
                line = child.stdout.readline(remaining + 1)
                if not line or len(line) > remaining:
                    raise ValueError("Kimi ACP output ended early or exceeded 8 MiB")
                remaining -= len(line)
                item = json.loads(line)
                if item.get("jsonrpc") != "2.0":
                    raise ValueError("Unexpected Kimi ACP protocol message")
                if item.get("id") == number and "method" not in item:
                    if "error" in item or not isinstance(item.get("result"), dict):
                        raise ValueError(f"Kimi ACP {method} failed")
                    return item["result"]
                if item.get("method") != "session/update" or "id" in item:
                    raise ValueError("Kimi requested an unexpected client operation")
                data = item["params"]
                if session is not None and data.get("sessionId") != session:
                    raise ValueError("Kimi updated another session")
                update = data["update"]
                kind = update["sessionUpdate"]
                if kind == "agent_message_chunk":
                    if method != "session/prompt" or update["content"].get("type") != "text":
                        raise ValueError("Unexpected Kimi reply content")
                elif kind not in {"agent_thought_chunk", "available_commands_update",
                                 "config_option_update", "usage_update", "session_info_update",
                                 "current_mode_update", "user_message_chunk"}:
                    raise ValueError("Kimi reported an unexpected tool, plan or session event")

        try:
            init = request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            info = init.get("agentInfo", {})
            if (init.get("protocolVersion") != 1 or info.get("name") != "Kimi Code CLI"
                    or info.get("version") != "2.8.1"):
                raise ValueError("Unverified Kimi ACP CLI version or protocol")
            opened = request(2, "session/new", {"cwd": workspace, "mcpServers": []})
            session = opened["sessionId"]
            models = [opt.get("currentValue") for opt in opened["configOptions"] if opt.get("id") == "model"]
            if not isinstance(session, str) or not session or models != [os.environ["DEVBOX_KIMI_ACP_MODEL"]]:
                raise ValueError("Kimi ACP did not select the configured model")
            if not probe:
                result = request(3, "session/prompt", {"sessionId": session,
                                 "prompt": [{"type": "text", "text": packet}]})
                if result.get("stopReason") != "end_turn":
                    raise ValueError("Kimi ACP did not complete a text turn")
                request(4, "session/close", {"sessionId": session})
                child.stdin.close()
                if child.wait(timeout=5) != 0:
                    raise ValueError("Kimi did not close the session successfully")
                sys.stdout.write(verified_reply(session))
        finally:
            child.terminate()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()


if __name__ == "__main__":
    try:
        if sys.argv[2:] not in (["acp"], ["acp", "--probe"]):
            raise ValueError("Expected Kimi ACP invocation")
        exchange(sys.argv[1], probe=sys.argv[2:] == ["acp", "--probe"])
    except (ValueError, OSError, KeyError, TypeError) as exc:
        # Malformed JSON may embed packet text or provider credentials in errors.
        print(str(exc) if type(exc) is ValueError else "Invalid Kimi ACP response or process failure", file=sys.stderr)
        sys.exit(1)
