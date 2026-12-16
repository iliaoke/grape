#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import emit_done, read_task_prompt, run_once


def _probe_help(binary: str = "atomcode") -> str:
    try:
        proc = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL
        )
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception:
        return ""


def convert_atomcode_event(raw: dict) -> dict | None:
    kind = raw.get("type", "")
    if kind == "run.started":
        return {"type": "step_start", "sessionID": raw.get("session_id") or ""}
    if kind == "message.delta" and isinstance(raw.get("text"), str) and raw["text"]:
        return {"type": "text", "content": raw["text"]}
    if kind == "reasoning.delta" and isinstance(raw.get("text"), str) and raw["text"]:
        return {"type": "reasoning", "content": raw["text"]}
    if kind == "tool.started":
        args = raw.get("arguments", "{}")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        if not isinstance(args, dict):
            args = {"raw": args}
        return {"type": "tool_use", "tool": raw.get("name", ""), "input": args}
    if kind == "tool.completed":
        content = str(raw.get("content") or "")
        if raw.get("is_error"):
            return {"type": "tool_use", "tool": raw.get("name", ""), "input": {}, "error": content}
        return {"type": "tool_use", "tool": raw.get("name", ""), "input": {}, "output": content}
    if kind == "usage":
        total = (
            int(raw.get("input_tokens", 0) or 0)
            + int(raw.get("output_tokens", 0) or 0)
            + int(raw.get("cached_input_tokens", 0) or 0)
        )
        return {"type": "step_finish", "tokens": total}
    if kind in ("error", "run.failed"):
        return {"type": "error", "content": str(raw.get("message") or kind)}
    if kind == "turn.completed":
        if raw.get("exit_code") != 0 or raw.get("snapshot_error"):
            msg = str(
                raw.get("snapshot_error")
                or f"AtomCode turn failed: {raw.get('stop_reason')} (exit={raw.get('exit_code')})"
            )
            return {"type": "error", "content": msg}
        return None
    return {"type": kind, "raw": True}


def main():
    prompt_file = os.environ.get("GRAPE_TASK_PROMPT_FILE", "")
    cleanup_file = ""
    if not prompt_file or not os.path.isfile(prompt_file):
        prompt = read_task_prompt()
        if not prompt:
            sys.exit(1)
        fd, cleanup_file = tempfile.mkstemp(prefix="grape-atomcode-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(prompt)
        prompt_file = cleanup_file

    cwd = os.environ.get("GRAPE_TASK_CWD", "")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))
    session_id = os.environ.get("GRAPE_TASK_SESSION", "")

    help_text = _probe_help("atomcode")
    cmd = ["atomcode", "--prompt-file", prompt_file]
    if not help_text or "--output-format" in help_text:
        cmd.extend(["--output-format", "jsonl"])
    if not help_text or "--dangerously-skip-permissions" in help_text:
        cmd.append("--dangerously-skip-permissions")
    if session_id:
        cmd.extend(["--resume", session_id])

    try:
        _exit, _stderr, _sid = run_once(
            cmd, timeout, cwd, "atomcode", event_converter=convert_atomcode_event
        )
    finally:
        if cleanup_file:
            try:
                os.unlink(cleanup_file)
            except OSError:
                pass
    emit_done("atomcode", _exit, _stderr, _sid)


if __name__ == "__main__":
    main()
