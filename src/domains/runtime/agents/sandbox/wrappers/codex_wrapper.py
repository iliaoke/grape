#!/usr/bin/env python3
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import emit_done, read_task_prompt, run_once


def convert_codex_event(raw: dict) -> dict | None:
    et = raw.get("type", "")
    if et == "thread.started":
        return {"type": "step_start", "sessionID": raw.get("thread_id", "")}
    if et == "turn.started":
        return {"type": "step_start", "sessionID": ""}
    if et == "turn.completed":
        usage = raw.get("usage") or {}
        total = (
            int(usage.get("input_tokens", 0) or 0)
            + int(usage.get("output_tokens", 0) or 0)
            + int(usage.get("reasoning_output_tokens", 0) or 0)
        )
        return {"type": "step_finish", "tokens": total}
    if et == "turn.failed":
        err = (raw.get("error") or {}).get("message", str(raw))
        return {"type": "error", "content": err}
    if et == "error":
        return {"type": "error", "content": raw.get("message", str(raw))}
    if et in ("item.started", "item.updated", "item.completed"):
        item = raw.get("item") or {}
        itype = item.get("type", "")
        done = et == "item.completed"
        if itype == "agent_message" and item.get("text"):
            return {"type": "text", "content": item["text"]}
        if itype == "reasoning" and item.get("text"):
            return {"type": "reasoning", "content": item["text"]}
        if itype == "command_execution":
            cmd = item.get("command", "")
            if done:
                out = item.get("aggregated_output", "")
                rc = item.get("exit_code")
                return {
                    "type": "tool_use",
                    "tool": "shell",
                    "input": {"command": cmd},
                    "output": out,
                    **({"exit_code": rc} if rc is not None else {}),
                }
            if cmd:
                return {"type": "tool_use", "tool": "shell", "input": {"command": cmd}}
        if itype == "mcp_tool_call":
            tool = item.get("tool", "")
            server = item.get("server", "")
            full = f"{server}.{tool}" if server else tool
            args = item.get("arguments") or {}
            if done:
                err = (item.get("error") or {}).get("message", "")
                res = item.get("result") or {}
                out = json.dumps(res, ensure_ascii=False, default=str) if res else ""
                ev = {"type": "tool_use", "tool": full, "input": args}
                if err:
                    ev["error"] = err
                elif out:
                    ev["output"] = out
                return ev
            if full:
                return {"type": "tool_use", "tool": full, "input": args}
        return None
    return {"type": et, "raw": True}


def main():
    prompt = read_task_prompt()
    if not prompt:
        sys.exit(1)

    cwd = os.environ.get("GRAPE_TASK_CWD", "")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))
    cmd = ["codex", "exec", "--json", "--sandbox", "danger-full-access", "--skip-git-repo-check", "-"]

    _exit, _stderr, _sid = run_once(
        cmd, timeout, cwd, "codex", stdin_text=prompt, event_converter=convert_codex_event
    )
    emit_done("codex", _exit, _stderr, _sid)


if __name__ == "__main__":
    main()
