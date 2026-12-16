#!/usr/bin/env python3
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import emit_done, read_task_prompt, run_once


def convert_dsh_event(raw: dict) -> dict | None:
    et = raw.get("type", "")
    if et == "session":
        return {"type": "step_start", "sessionID": raw.get("sessionId", "")}
    if et == "thinking" and raw.get("text"):
        return {"type": "reasoning", "content": str(raw["text"])}
    if et == "text" and raw.get("text"):
        return {"type": "text", "content": str(raw["text"])}
    if et == "tool_call":
        inp = raw.get("input")
        if not isinstance(inp, dict):
            inp = {"raw": inp} if inp is not None else {}
        return {"type": "tool_use", "tool": raw.get("tool", ""), "input": inp}
    if et == "tool_result":
        res = raw.get("result", "")
        if not isinstance(res, str):
            res = json.dumps(res, ensure_ascii=False, default=str) if res is not None else ""
        if raw.get("status") == "error":
            return {"type": "tool_use", "tool": raw.get("tool", ""), "input": {}, "error": res}
        return {"type": "tool_use", "tool": raw.get("tool", ""), "input": {}, "output": res}
    if et == "status":
        phase = raw.get("phase", "")
        if phase == "step_end":
            usage = raw.get("usage") or {}
            total = int(usage.get("totalTokens", 0) or 0) or (
                int(usage.get("inputTokens", 0) or 0) + int(usage.get("outputTokens", 0) or 0)
            )
            return {"type": "step_finish", "tokens": total}
        if phase == "turn_end":
            reason = raw.get("reason") or {}
            if isinstance(reason, dict) and reason.get("kind") == "error":
                err = reason.get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                return {"type": "error", "content": msg or str(reason)}
        return None
    if et == "error":
        err = raw.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or json.dumps(err, ensure_ascii=False)
            return {"type": "error", "content": str(msg)}
        return {"type": "error", "content": str(raw.get("message") or raw)}
    if et == "final":
        return None
    return {"type": et, "raw": True}


def main():
    prompt = read_task_prompt()
    if not prompt:
        sys.exit(1)

    cwd = os.environ.get("GRAPE_TASK_CWD", "")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))
    session_id = os.environ.get("GRAPE_TASK_SESSION", "")

    cmd = ["dsh", "headless", "--json"]
    if session_id:
        cmd.extend(["--session-id", session_id])
    cmd.append("-")

    _exit, _stderr, _sid = run_once(
        cmd, timeout, cwd, "dsh", stdin_text=prompt, event_converter=convert_dsh_event
    )
    emit_done("dsh", _exit, _stderr, _sid)


if __name__ == "__main__":
    main()
