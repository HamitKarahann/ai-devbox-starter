#!/usr/bin/python3
"""Exchange decision proposals and votes between the devbox agent CLIs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
from council_transport import PARTICIPANTS, cancel_on_termination, probe


def main(argv):
    if argv and argv[0] == "guide":
        argparse.ArgumentParser(prog="devbox-council guide", description="Print the shared council skill.").parse_args(argv[1:])
        path = Path(__file__).resolve().parent / "skills/agent-council/SKILL.md"
        print(path.read_text(), end="")
        return 0
    if argv and argv[0] == "list":
        argparse.ArgumentParser(prog="devbox-council list", description="Inspect installed participant CLIs.").parse_args(argv[1:])
        with cancel_on_termination(), ThreadPoolExecutor(max_workers=3) as workers:
            for name, info in zip(PARTICIPANTS, workers.map(probe, PARTICIPANTS)):
                mode = "automatic" if info["automatic"] else "manual" if info["available"] else "unavailable"
                print(f"{name:<9} {mode:<12} {info['version'] or ''}  {info['reason']}".rstrip())
        return 0
    if not argv or argv in (["-h"], ["--help"]):
        print(__doc__)
        print("Usage: devbox-council {list,guide,start,review,vote,recheck-vote,packet,reply,finalize,block,status} ...")
        print("Use 'guide' for the decision workflow or '<command> --help' for arguments.")
        return 0
    if os.environ.get("DEVBOX_COUNCIL_PARTICIPANT") == "1":
        print("A council participant cannot coordinate another council.", file=sys.stderr)
        return 1
    from council import main as run_workflow
    return run_workflow(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
