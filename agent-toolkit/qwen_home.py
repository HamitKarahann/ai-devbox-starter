"""Resolve Qwen Code's user-global profile using its launcher conventions."""
import os
from pathlib import Path
import re
import shutil
import subprocess


def qwen_config_dir(home, configured):
    if configured is None:
        # The packaged launcher checks ~/.qwen/.env before ~/.env and uses
        # Node's dotenv parser for quoting, duplicate assignments and comments.
        parser = r"""const source = require('node:fs').readFileSync(0, 'utf8').replace(/^\uFEFF/, '')
            .replace(/^(\s*(?:export\s+)?QWEN_HOME):[^\S\r\n]+/gm, '$1=');
            process.stdout.write(require('node:util').parseEnv(source).QWEN_HOME || '');"""
        for path in (home / ".qwen/.env", home / ".env"):
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if b"QWEN_HOME" not in raw:
                continue
            parsed = subprocess.run([shutil.which("node") or "node", "-e", parser], input=raw,
                                    capture_output=True, env={"PATH": os.defpath}, timeout=5, check=True)
            configured = parsed.stdout.decode()
            if configured:
                break

    if not configured:
        return home / ".qwen", False
    if configured == "~" or configured.startswith(("~/", "~\\")):
        return home.joinpath(*re.split(r"[/\\]+", configured[2:])), True
    return Path(configured).absolute(), True
