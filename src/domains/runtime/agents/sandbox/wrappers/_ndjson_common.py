#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys


def read_task_prompt() -> str:
    prompt_file = os.environ.get("GRAPE_TASK_PROMPT_FILE", "")
    if prompt_file and os.path.isfile(prompt_file):
        with open(prompt_file, encoding="utf-8") as fh:
            return fh.read()
    return os.environ.get("GRAPE_TASK_PROMPT", "")


def emit(event: dict):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def convert_event(raw: dict) -> dict | None:
    etype = raw.get("type", "")
    part = raw.get("part", {}) or {}

    if etype == "text":
        return {"type": "text", "content": part.get("text", "")}
    elif etype == "reasoning":
        return {"type": "reasoning", "content": part.get("text", "")}
    elif etype == "tool_use":
        state = part.get("state") or {}
        if not isinstance(state, dict):
            state = {}
        res = {"type": "tool_use", "tool": part.get("tool", ""),
               "input": part.get("input", state.get("input", {}))}
        call_id = part.get("callID") or part.get("call_id") or ""
        if call_id:
            res["tool_call_id"] = str(call_id)
        status = str(state.get("status") or "")
        if status:
            res["status"] = status
        out = state.get("output")
        err = state.get("error")
        if out is not None and out != "":
            res["output"] = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
        if err is not None and err != "":
            res["error"] = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False, default=str)
        meta = state.get("metadata")
        if isinstance(meta, dict) and meta.get("exit") is not None:
            res["exit_code"] = meta.get("exit")
        return res
    elif etype == "step_start":
        return {"type": "step_start", "sessionID": part.get("sessionID", raw.get("sessionID", ""))}
    elif etype == "step_finish":
        tokens = part.get("tokens", {})
        return {"type": "step_finish", "tokens": tokens.get("total", 0)}
    elif etype == "error":
        err = raw.get("error", {})
        return {"type": "error", "content": err.get("data", {}).get("message", str(err))}
    else:
        return {"type": etype, "raw": True}


def run_once(cmd: list[str], timeout: int, cwd: str, engine_name: str,
             *, stdin_text: str | None = None,
             event_converter=None,
             ) -> tuple[int, str, str]:
    _cwd = os.path.expanduser(cwd) if cwd else None
    _converter = event_converter or convert_event

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=_cwd if _cwd and os.path.isdir(_cwd) else None,
            bufsize=0,
            start_new_session=True,
        )
    except FileNotFoundError:
        sys.stderr.write(f"[{engine_name}_wrapper] {cmd[0]} not found\n")
        sys.exit(127)

    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass

    _session_id = ""
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            try:
                raw = json.loads(line_str)
                if not _session_id:
                    _session_id = (
                        raw.get("sessionID", "")
                        or raw.get("sessionId", "")
                        or raw.get("session_id", "")
                        or raw.get("thread_id", "")
                        or (raw.get("part") or {}).get("sessionID", "")
                    )
                converted = _converter(raw)
                if converted:
                    if not _session_id and isinstance(converted, dict):
                        _session_id = converted.get("sessionID", "") or ""
                    emit(converted)
            except json.JSONDecodeError:
                pass
        proc.wait(timeout=timeout)
        _exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        proc.wait()
        emit({"type": "done", "exit_code": 1, "session_id": _session_id,
              "errors": [f"timeout after {timeout}s"]})
        sys.exit(1)

    _stderr_text = ""
    try:
        if proc.stderr:
            _stderr_text = proc.stderr.read().decode("utf-8", errors="replace")[:2000]
    except Exception:
        pass

    return (_exit_code, _stderr_text, _session_id)


def emit_done(engine_name: str, exit_code: int, stderr_text: str, session_id: str):
    _errors = []
    if exit_code != 0:
        _errors.append(f"{engine_name} exit_code={exit_code}")
        if stderr_text:
            _errors.append(f"stderr: {stderr_text[:500]}")
    emit({"type": "done", "exit_code": exit_code, "session_id": session_id,
          "errors": _errors, "stderr": stderr_text})
    sys.exit(exit_code)
