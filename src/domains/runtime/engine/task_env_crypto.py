"""env_extra encryption, plaintext backfill/sweep, and running session token extension."""
from __future__ import annotations

import json as _json
import os
import time

from src.domains.runtime.engine.env_extra_security import (
    encrypt_env_extra,
    record_env_extra_plaintext,
    runtime_agent_tasks_write,
)
from src.kernel.config import log

ENV_EXTRA_REENCRYPT_BATCH_SIZE = 1000
ENV_EXTRA_REENCRYPT_MAX_BATCHES = 10
_ENV_EXTRA_FAILED_IDS_LOG_LIMIT = 20

_ENV_EXTRA_PLAINTEXT_WHERE = (
    "env_extra IS NOT NULL AND env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'"
)


def _encrypt_env_extra_for_write(env: dict) -> str:
    return encrypt_env_extra(env)


def _reencrypt_env_extra_batch(*, limit: int = ENV_EXTRA_REENCRYPT_BATCH_SIZE,
                               last_id: str = "") -> dict:
    healed, skipped, failed, failed_ids = 0, 0, 0, []
    rows: list = []
    with runtime_agent_tasks_write() as db:
        c = db.cursor()
        c.execute(
            "SELECT id, env_extra FROM agent_tasks WHERE " + _ENV_EXTRA_PLAINTEXT_WHERE +
            " AND id > ? ORDER BY id LIMIT ?",
            (last_id, int(limit)),
        )
        rows = c.fetchall()
        for row_id, raw in rows:
            try:
                env = _json.loads(raw)
                if not isinstance(env, dict):
                    raise ValueError("env_extra 不是 JSON 对象")
                sealed = encrypt_env_extra(env)
                # CAS against original plaintext so concurrent token rotation is never overwritten.
                c.execute(
                    "UPDATE agent_tasks SET env_extra=? WHERE id=? "
                    "AND env_extra IS NOT NULL AND env_extra<>'' "
                    "AND env_extra NOT LIKE 'enc:v1:%' AND env_extra=?",
                    (sealed, row_id, raw),
                )
                changed = (getattr(c, "rowcount", 0) or 0) > 0
            except Exception:
                failed += 1
                record_env_extra_plaintext("heal_failed")
                if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                    failed_ids.append(str(row_id))
                continue
            if changed:
                healed += 1
                record_env_extra_plaintext("healed")
            else:
                skipped += 1
                record_env_extra_plaintext("heal_skipped")
        db.commit()
    return {
        "rows": len(rows),
        "healed": healed,
        "skipped": skipped,
        "failed": failed,
        "failed_ids": failed_ids,
        "last_id": str(rows[-1][0]) if rows else last_id,
    }


def _count_env_extra_plaintext_rows() -> int:
    with runtime_agent_tasks_write() as db:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE " + _ENV_EXTRA_PLAINTEXT_WHERE
        ).fetchone()
    return int(row[0] or 0) if row else 0


def sweep_extend_running_session_tokens(*, ttl: int | None = None,
                                         limit: int = 500,
                                         window_factor: int = 2) -> dict:
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_TTL, extend_session_token
    from src.kernel.ports import tokens as _tokens

    _ = limit
    _ttl = SESSION_TOKEN_TTL if ttl is None else int(ttl)
    _now0 = int(time.time())
    try:
        _interval = int(float(os.environ.get("GRAPE_TOKEN_EXTEND_INTERVAL_SECONDS", "") or 600))
        if _interval <= 0:
            _interval = 600
    except (TypeError, ValueError):
        _interval = 600
    threshold = _now0 + max(60, int(window_factor) * _interval)
    try:
        with runtime_agent_tasks_write() as db:
            cur = db.cursor()
            cur.execute("SELECT id FROM agent_tasks WHERE status IN ('running','dispatched')")
            running = [str(r[0]) for r in cur.fetchall() if r and r[0] is not None]
    except Exception as _re:
        log.warning(f"session token extend sweep: running set read failed: {_re}")
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    if not running:
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    targets: list[str] = []
    _seen: set[str] = set()
    try:
        for _i in range(0, len(running), 200):
            _part = running[_i:_i + 200]
            for _row in _tokens.session_token_list_expiring_for_keys(_part, threshold, now=_now0):
                _k = str(_row[0])
                if _k not in _seen:
                    _seen.add(_k)
                    targets.append(_k)
    except Exception as _le:
        log.warning(f"session token extend sweep: list expiring for keys failed: {_le}")
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    extended = failed = 0
    for _key in targets:
        try:
            if extend_session_token(_key, ttl=_ttl):
                extended += 1
            else:
                failed += 1
        except Exception as _e:
            failed += 1
            log.warning(f"session token extend failed for session {_key}: {_e}")
    return {"tasks": len(targets), "extended": extended, "failed": failed, "ttl": _ttl}


def sweep_env_extra_plaintext_rows(
        *, batch_size: int = ENV_EXTRA_REENCRYPT_BATCH_SIZE,
        max_batches: int = ENV_EXTRA_REENCRYPT_MAX_BATCHES) -> dict:
    healed, skipped, failed, batches = 0, 0, 0, 0
    failed_ids: list[str] = []
    last_id = ""
    for _ in range(max(1, int(max_batches))):
        batch = _reencrypt_env_extra_batch(limit=batch_size, last_id=last_id)
        batches += 1
        healed += batch["healed"]
        skipped += batch.get("skipped", 0)
        failed += batch["failed"]
        for _fid in batch["failed_ids"]:
            if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                failed_ids.append(_fid)
        if not batch["rows"]:
            break
        last_id = batch["last_id"]
    remaining = _count_env_extra_plaintext_rows()
    try:
        from src.domains.insight.observability import set_env_extra_plaintext_rows
        set_env_extra_plaintext_rows(remaining)
    except Exception as _obs_e:
        log.debug(f"sweep_env_extra_plaintext_rows: 指标刷新失败: {_obs_e}")
    if healed or skipped or failed or remaining:
        log.info(f"[4444-sweep] env_extra re-encrypt: healed={healed} heal_skipped={skipped} "
                 f"kept_failed={failed} batches={batches} remaining={remaining} "
                 f"failed_rows={failed_ids}")
    if failed:
        log.warning(f"[4444-sweep] env_extra 加密失败 {failed} 行，已保留原值（未置 NULL）: "
                    f"rows={failed_ids} —— 需人工介入（密钥/脏值），修好后下周期自动重试")
    return {"batches": batches, "healed": healed, "skipped": skipped, "failed": failed,
            "failed_ids": failed_ids, "remaining": remaining}


def _fn_migrate_env_extra_encryption() -> None:
    done, batches, failures = 0, 0, 0
    failed_ids: list[str] = []
    last_id = ""
    while True:
        batch = _reencrypt_env_extra_batch(limit=ENV_EXTRA_REENCRYPT_BATCH_SIZE,
                                           last_id=last_id)
        if not batch["rows"]:
            break
        done += batch["healed"]
        failures += batch["failed"]
        for _fid in batch["failed_ids"]:
            if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                failed_ids.append(_fid)
        batches += 1
        last_id = batch["last_id"]
    if done or failures:
        log.info(f"[3770-migrate] env_extra encryption backfill: encrypted={done} "
                 f"kept_failed={failures} batches={batches}")
    if failures:
        log.warning(f"[3770-migrate] env_extra 加密失败 {failures} 行，已保留原值（未置 NULL）: "
                    f"rows={failed_ids} —— 需人工介入（密钥/脏值），修好后重跑 202611220003")
