"""Stale runtime & task recovery helpers extracted from service.py."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from src.kernel.config import log


def parse_reap_task_env(raw, task_id: str = "") -> dict | None:
    if isinstance(raw, dict):
        return raw or None
    if not raw or not isinstance(raw, str):
        return None
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        env = decrypt_env_extra(raw, task_id=task_id, plaintext_policy="report")
        return env if isinstance(env, dict) and env else None
    except Exception as e:
        log.warning(f"reap_stale_runtimes: decrypt env_extra failed task={task_id}: {e}")
        return None


def recover_cutoff_for_agent(
    agent_type: str,
    task_env: dict | None = None,
    *,
    recover_stale_seconds: float,
    worker_task_timeout_default: float,
) -> str:
    grace = max(recover_stale_seconds - worker_task_timeout_default, 0)
    try:
        from src.domains.runtime.engine.timeout_policy import resolve_policy
        at = (agent_type or "").strip().lower()
        task: dict = {"agent_type": at, "skill": at}
        if isinstance(task_env, dict) and task_env:
            task["env"] = {str(k): str(v) for k, v in task_env.items() if v is not None}
        policy = resolve_policy(task=task)
        to = float(policy["task_timeout"])
        return (datetime.now(timezone.utc) - timedelta(seconds=to + grace)).isoformat()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(seconds=recover_stale_seconds)).isoformat()


def remote_runtime_ready(
    runtime_id: int,
    *,
    db,
    db_lock,
    runtime_stale_seconds: float,
) -> bool:
    try:
        from src.domains.runtime.engine.health import parse_dt
        now = time.time()
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, last_seen_at, credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        if not row:
            return False
        engine_status, last_seen_at, cid = row
        if (engine_status or "") != "online":
            return False
        ts = parse_dt(last_seen_at)
        if ts is not None and now - ts > runtime_stale_seconds:
            return False
        if cid:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT status FROM runtime_credentials WHERE id=?", (cid,))
                cred = c.fetchone()
            if cred and cred[0] != "active":
                return False
        return True
    except Exception as e:
        log.warning(f"runtime_execution_kind: health check failed: {e}")
        return False
