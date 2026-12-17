"""Flow 持久化状态与分布式可靠性内核。

承载四项与画布渲染解耦的持久化能力：
- `flow_runs`：跨进程终止态与画布快照 O(1) 主表
- `flow_step_executions`：Fan-in Join Barrier + 单次 Run 步数硬上限 + 唯一键原子抢占
- `flow_pending_dispatches`：扇出失败 Outbox 持久化与后台指数退避 Sweeper
- `flow_run_context` 批量读取（消除列表页 N+1 查询）
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from src.domains.runtime.runtime_db import get_runtime_db, runtime_cursor
from src.kernel.config import log

FLOW_MAX_STEPS_PER_RUN = 50
_FLOW_STATE_TABLES_READY = False


def flow_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_flow_state_tables(db=None, db_lock=None) -> None:
    global _FLOW_STATE_TABLES_READY
    if _FLOW_STATE_TABLES_READY:
        return
    with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS flow_runs ("
            "  run_id TEXT PRIMARY KEY,"
            "  repo_key TEXT NOT NULL DEFAULT '',"
            "  root_seq INTEGER NOT NULL DEFAULT 0,"
            "  scene_id TEXT NOT NULL DEFAULT '',"
            "  scene_name TEXT NOT NULL DEFAULT '',"
            "  status TEXT NOT NULL DEFAULT 'running',"
            "  stopped_by TEXT NOT NULL DEFAULT '',"
            "  stopped_at TEXT NOT NULL DEFAULT '',"
            "  flow_graph_snapshot TEXT NOT NULL DEFAULT '',"
            "  updated_at TEXT NOT NULL DEFAULT ''"
            ")"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS flow_step_executions ("
            "  run_id TEXT NOT NULL,"
            "  step_id TEXT NOT NULL,"
            "  status TEXT NOT NULL DEFAULT 'dispatched',"
            "  event_seq INTEGER NOT NULL DEFAULT 0,"
            "  created_at TEXT NOT NULL DEFAULT '',"
            "  PRIMARY KEY (run_id, step_id)"
            ")"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS flow_pending_dispatches ("
            "  id TEXT PRIMARY KEY,"
            "  flow_run_id TEXT NOT NULL DEFAULT '',"
            "  repo_key TEXT NOT NULL DEFAULT '',"
            "  scene_id TEXT NOT NULL DEFAULT '',"
            "  step_id TEXT NOT NULL DEFAULT '',"
            "  event_seq INTEGER NOT NULL DEFAULT 0,"
            "  payload_json TEXT NOT NULL DEFAULT '{}',"
            "  status TEXT NOT NULL DEFAULT 'pending',"
            "  attempts INTEGER NOT NULL DEFAULT 0,"
            "  last_error TEXT NOT NULL DEFAULT '',"
            "  next_retry_at TEXT NOT NULL DEFAULT '',"
            "  created_at TEXT NOT NULL DEFAULT '',"
            "  updated_at TEXT NOT NULL DEFAULT ''"
            ")"
        )
    _FLOW_STATE_TABLES_READY = True


def record_flow_run_meta(
    run_id: str,
    *,
    repo_key: str = "",
    root_seq: int = 0,
    scene_id: str = "",
    scene_name: str = "",
    status: str = "running",
    stopped_by: str = "",
    flow_graph: dict | None = None,
    db=None,
    db_lock=None,
) -> None:
    """持久化 Flow Run 主表元数据（跨进程终止态与画布快照 O(1) 查询真源）。"""
    rid = str(run_id or "").strip()
    if not rid:
        return
    try:
        ensure_flow_state_tables(db=db, db_lock=db_lock)
        now = flow_now_iso()
        snap_json = ""
        if isinstance(flow_graph, dict) and flow_graph.get("nodes"):
            snap_json = json.dumps(flow_graph, ensure_ascii=False)
        stopped_at = now if status == "stopped" else ""
        with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
            row = c.execute(
                "SELECT root_seq, status, flow_graph_snapshot, scene_name FROM flow_runs WHERE run_id=?",
                (rid,),
            ).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO flow_runs "
                    "(run_id, repo_key, root_seq, scene_id, scene_name, status, stopped_by, stopped_at, flow_graph_snapshot, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rid, repo_key or "", int(root_seq or 0), scene_id or "",
                        scene_name or "", status or "running", stopped_by or "",
                        stopped_at, snap_json, now,
                    ),
                )
            else:
                cur_root = int(row[0] or 0)
                cur_status = str(row[1] or "running")
                cur_snap = str(row[2] or "")
                cur_sname = str(row[3] or "")
                new_status = "stopped" if (cur_status == "stopped" or status == "stopped") else (status or cur_status)
                new_root = cur_root or int(root_seq or 0)
                new_snap = cur_snap or snap_json
                new_sname = cur_sname or scene_name or ""
                if new_status == "stopped" and cur_status != "stopped":
                    c.execute(
                        "UPDATE flow_runs SET status='stopped', stopped_by=?, stopped_at=?, "
                        "root_seq=?, flow_graph_snapshot=?, scene_name=?, updated_at=? WHERE run_id=?",
                        (stopped_by or "", now, new_root, new_snap, new_sname, now, rid),
                    )
                else:
                    c.execute(
                        "UPDATE flow_runs SET status=?, root_seq=?, flow_graph_snapshot=?, "
                        "scene_name=?, updated_at=? WHERE run_id=?",
                        (new_status, new_root, new_snap, new_sname, now, rid),
                    )
    except Exception as exc:
        log.debug(f"record_flow_run_meta skipped run={rid}: {exc}")


def mark_flow_run_stopped(
    run_id: str,
    *,
    actor: str = "",
    repo_key: str = "",
    root_seq: int = 0,
    db=None,
    db_lock=None,
) -> None:
    """持久化标记指定 Flow Run 已人工终止，跨进程阻止并发收尾继续扇出下游节点。"""
    rid = str(run_id or "").strip()
    if not rid:
        return
    record_flow_run_meta(
        rid,
        repo_key=repo_key,
        root_seq=root_seq,
        status="stopped",
        stopped_by=actor,
        db=db,
        db_lock=db_lock,
    )


def _reachable_steps_from(flow_graph: dict | None, start_step_id: str) -> list[str]:
    start = str(start_step_id or "").strip()
    if not start:
        return []
    adj: dict[str, list[str]] = {}
    for ed in ((flow_graph or {}).get("edges") or []):
        if not isinstance(ed, dict):
            continue
        src = str(ed.get("from") or "").strip()
        dst = str(ed.get("to") or "").strip()
        if src and dst:
            adj.setdefault(src, []).append(dst)
    visited: list[str] = []
    seen: set[str] = set()
    queue = [start]
    while queue:
        cur = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        visited.append(cur)
        for nxt in adj.get(cur, ()):
            if nxt not in seen:
                queue.append(nxt)
    return visited


def reset_flow_run_for_resume(
    run_id: str,
    step_id: str,
    flow_graph: dict | None = None,
    *,
    reopen_stopped: bool = False,
    db=None,
    db_lock=None,
) -> list[str]:
    """Clear stale claims and outputs for `step_id` and its downstream nodes on retry,
    preserving completed upstream outputs. Optionally reopens a stopped run."""
    rid = str(run_id or "").strip()
    if not rid:
        return []
    cleared_steps = _reachable_steps_from(flow_graph, step_id)
    try:
        if db is None or db_lock is None:
            db, db_lock = get_runtime_db()
        ensure_flow_state_tables(db=db, db_lock=db_lock)
        with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
            if reopen_stopped:
                c.execute(
                    "UPDATE flow_runs SET status='running', stopped_by='', stopped_at='', updated_at=? "
                    "WHERE run_id=? AND status IN ('stopped', 'cancelled', 'failed')",
                    (flow_now_iso(), rid),
                )
            if cleared_steps:
                ph = ",".join("?" * len(cleared_steps))
                c.execute(
                    f"DELETE FROM flow_step_executions WHERE run_id=? AND step_id IN ({ph})",
                    (rid, *cleared_steps),
                )
                try:
                    c.execute(
                        f"DELETE FROM flow_run_context WHERE run_id=? AND step_id IN ({ph})",
                        (rid, *cleared_steps),
                    )
                except Exception:
                    pass
    except Exception as exc:
        log.warning(f"reset_flow_run_for_resume failed run={rid} step={step_id}: {exc}")
    return cleared_steps


def is_run_stopped_in_db(run_id: str, *, db=None, db_lock=None) -> bool:
    rid = str(run_id or "").strip()
    if not rid:
        return False
    try:
        ensure_flow_state_tables(db=db, db_lock=db_lock)
        with runtime_cursor(db=db, db_lock=db_lock) as c:
            row = c.execute(
                "SELECT status FROM flow_runs WHERE run_id=? LIMIT 1",
                (rid,),
            ).fetchone()
        if row and str(row[0] or "").strip().lower() in ("stopped", "cancelled"):
            return True
    except Exception:
        pass
    return False


def is_flow_run_stopped(run_id: str = "", *, event_seq: int = 0, repo_key: str = "", db=None, db_lock=None) -> bool:
    """跨进程检查指定 Flow Run（或事件）是否已被人工终止。"""
    rid = str(run_id or "").strip()
    if rid and is_run_stopped_in_db(rid, db=db, db_lock=db_lock):
        return True
    if event_seq:
        try:
            ev = None
            if repo_key:
                from src.api.event_store import find_event_by_seq as _find_ev
                ev = _find_ev(repo_key, int(event_seq))
            else:
                with runtime_cursor(db=db, db_lock=db_lock) as c:
                    row = c.execute(
                        "SELECT status, payload FROM events WHERE seq=? LIMIT 1",
                        (int(event_seq),),
                    ).fetchone()
                if row:
                    ev = {"status": row[0] or "", "payload": row[1] or ""}
            if ev:
                st = str(ev.get("status") or "").strip().lower()
                if st in ("stopped", "cancelled"):
                    return True
                raw_pl = ev.get("payload")
                pl = raw_pl if isinstance(raw_pl, dict) else (json.loads(raw_pl) if isinstance(raw_pl, str) and raw_pl.strip() else {})
                if isinstance(pl, dict):
                    if pl.get("flow_stopped") is True:
                        return True
                    ev_rid = str(pl.get("flow_run_id") or "").strip()
                    if ev_rid and ev_rid != rid and is_run_stopped_in_db(ev_rid, db=db, db_lock=db_lock):
                        return True
        except Exception:
            pass
    return False


def load_flow_run_steps_batch(run_ids: list[str], *, db=None, db_lock=None) -> dict[str, dict[str, dict]]:
    """批量加载多个 Flow Run 的步骤产出，避免列表页 N+1 查询。"""
    clean_ids = list(dict.fromkeys(str(r).strip() for r in (run_ids or []) if str(r or "").strip()))
    if not clean_ids:
        return {}
    out: dict[str, dict[str, dict]] = {}
    try:
        from src.domains.runtime.pipeline.flow_orchestrator import _ensure_flow_run_context_table
        if db is None or db_lock is None:
            db, db_lock = get_runtime_db()
        _ensure_flow_run_context_table(db, db_lock)
        ph = ",".join("?" * len(clean_ids))
        with runtime_cursor(db=db, db_lock=db_lock) as c:
            rows = c.execute(
                f"SELECT run_id, step_id, role, label, summary, full_output, "
                f"artifacts_json, extra_json, event_seq, completed_at "
                f"FROM flow_run_context WHERE run_id IN ({ph}) ORDER BY completed_at ASC",
                tuple(clean_ids),
            ).fetchall()
        for r in rows or []:
            rid = str(r[0] or "")
            sid = str(r[1] or "")
            if not rid or not sid:
                continue
            try:
                art_obj = json.loads(r[6]) if r[6] else {}
            except Exception:
                art_obj = {}
            try:
                ext_obj = json.loads(r[7]) if r[7] else {}
            except Exception:
                ext_obj = {}
            out.setdefault(rid, {})[sid] = {
                "step_id": sid,
                "role": str(r[2] or ""),
                "label": str(r[3] or r[2] or sid),
                "summary": str(r[4] or ""),
                "full_output": str(r[5] or ""),
                "artifacts": art_obj if isinstance(art_obj, dict) else {},
                "extra": ext_obj if isinstance(ext_obj, dict) else {},
                "event_seq": int(r[8] or 0),
                "completed_at": str(r[9] or ""),
            }
    except Exception as exc:
        log.debug(f"load_flow_run_steps_batch failed: {exc}")
    return out


def check_fanin_ready_and_claim(
    flow_graph: dict,
    run_id: str,
    dst_id: str,
    *,
    completed_step_id: str = "",
    db=None,
    db_lock=None,
) -> tuple[bool, str]:
    """Fan-in Join Barrier + 单次 Run 步数硬上限 + (run_id, dst_id) 原子抢占。"""
    rid = str(run_id or "").strip()
    target = str(dst_id or "").strip()
    if not rid or not target:
        return True, ""

    node_map = {
        str(n.get("id") or ""): n
        for n in ((flow_graph or {}).get("nodes") or [])
        if isinstance(n, dict) and n.get("id")
    }
    required_upstreams: list[str] = []
    for ed in ((flow_graph or {}).get("edges") or []):
        if not isinstance(ed, dict) or str(ed.get("to") or "").strip() != target:
            continue
        src = str(ed.get("from") or "").strip()
        src_node = node_map.get(src)
        if not src_node or src_node.get("kind") != "agent_step" or src_node.get("enabled") is False:
            continue
        if str(ed.get("route_mode") or "always") in ("always", "auto") and not str(ed.get("condition") or "").strip():
            if src not in required_upstreams:
                required_upstreams.append(src)

    if db is None or db_lock is None:
        db, db_lock = get_runtime_db()
    ensure_flow_state_tables(db=db, db_lock=db_lock)
    from src.domains.runtime.pipeline.flow_orchestrator import _ensure_flow_run_context_table
    _ensure_flow_run_context_table(db, db_lock)

    with runtime_cursor(db=db, db_lock=db_lock) as c:
        cnt_row = c.execute(
            "SELECT COUNT(1) FROM flow_step_executions WHERE run_id=?",
            (rid,),
        ).fetchone()
        if cnt_row and int(cnt_row[0] or 0) >= FLOW_MAX_STEPS_PER_RUN:
            return False, f"max_steps_exceeded({FLOW_MAX_STEPS_PER_RUN})"

        if len(required_upstreams) > 1:
            ph = ",".join("?" * len(required_upstreams))
            done_rows = c.execute(
                f"SELECT step_id FROM flow_run_context WHERE run_id=? AND step_id IN ({ph})",
                (rid, *required_upstreams),
            ).fetchall()
            done_set = {str(r[0]) for r in (done_rows or []) if r and r[0]}
            if completed_step_id:
                done_set.add(str(completed_step_id))
            missing = [u for u in required_upstreams if u not in done_set]
            if missing:
                return False, f"waiting_fanin_upstreams({','.join(missing)})"

        try:
            c.execute(
                "INSERT INTO flow_step_executions (run_id, step_id, status, event_seq, created_at) "
                "VALUES (?, ?, 'dispatched', 0, ?)",
                (rid, target, flow_now_iso()),
            )
            db.commit()
            return True, ""
        except Exception as ins_exc:
            err_s = str(ins_exc).lower()
            if "unique" in err_s or "primary" in err_s or "duplicate" in err_s or "1062" in err_s:
                return False, "already_claimed"
            raise


def enqueue_flow_pending_dispatch(
    *,
    flow_run_id: str,
    repo_key: str,
    scene_id: str,
    step_id: str,
    event_seq: int = 0,
    payload: dict | None = None,
    error: str = "",
    db=None,
    db_lock=None,
) -> str:
    """将扇出失败的 Flow 续跑请求落入 Outbox 表，供后台补偿重试。"""
    ensure_flow_state_tables(db=db, db_lock=db_lock)
    oid = f"fpd_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    next_retry = (now + timedelta(seconds=15)).isoformat()
    with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
        c.execute(
            "INSERT INTO flow_pending_dispatches "
            "(id, flow_run_id, repo_key, scene_id, step_id, event_seq, payload_json, status, attempts, last_error, next_retry_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)",
            (
                oid,
                str(flow_run_id or ""),
                str(repo_key or ""),
                str(scene_id or ""),
                str(step_id or ""),
                int(event_seq or 0),
                json.dumps(payload or {}, ensure_ascii=False),
                str(error or "")[:1000],
                next_retry,
                now.isoformat(),
                now.isoformat(),
            ),
        )
    return oid


def sweep_pending_flow_dispatches(limit: int = 20, *, db=None, db_lock=None) -> dict:
    """补偿扫描 Outbox 表，对失败的下游派发执行指数退避重试。"""
    from src.domains.runtime.pipeline.flow_orchestrator import resume_flow_from_step

    ensure_flow_state_tables(db=db, db_lock=db_lock)
    now_iso = flow_now_iso()
    with runtime_cursor(db=db, db_lock=db_lock) as c:
        rows = c.execute(
            "SELECT id, flow_run_id, repo_key, scene_id, step_id, event_seq, payload_json, attempts "
            "FROM flow_pending_dispatches "
            "WHERE status='pending' AND (next_retry_at='' OR next_retry_at <= ?) "
            "ORDER BY created_at ASC LIMIT ?",
            (now_iso, max(1, int(limit or 20))),
        ).fetchall()

    retried = 0
    succeeded = 0
    dead = 0
    for r in rows or []:
        oid, rid, rk, sid, step_id, ev_seq, pl_raw, attempts = r
        attempts = int(attempts or 0)
        if is_flow_run_stopped(str(rid or ""), event_seq=int(ev_seq or 0), repo_key=str(rk or ""), db=db, db_lock=db_lock):
            with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
                c.execute(
                    "UPDATE flow_pending_dispatches SET status='cancelled', updated_at=? WHERE id=?",
                    (flow_now_iso(), oid),
                )
            continue
        retried += 1
        try:
            pl = json.loads(pl_raw or "{}") if isinstance(pl_raw, str) else {}
            if pl.get("_outbox_kind") == "post_completion":
                from src.domains.runtime.pipeline.flow_orchestrator import (
                    resolve_task_flow_info,
                    run_flow_post_completion,
                )
                _, fg, resolved_sid, resolved_step = resolve_task_flow_info(
                    str(rk or ""),
                    issue_id=str(pl.get("issue_id") or ""),
                    scene_id=str(sid or ""),
                    flow_step_id=str(step_id or ""),
                    agent_type=str(pl.get("agent_type") or ""),
                    event_payload={"flow_run_id": str(rid or ""), "scene_id": str(sid or ""), "flow_step_id": str(step_id or "")},
                )
                if not fg:
                    res = {"ok": False, "error": f"flow_graph not found for scene={sid}"}
                else:
                    run_flow_post_completion(
                        fg,
                        resolved_sid or str(sid or ""),
                        resolved_step or str(step_id or ""),
                        repo_key=str(rk or ""),
                        repository=str(pl.get("repository") or rk or ""),
                        issue_id=str(pl.get("issue_id") or ""),
                        issue_num=str(pl.get("issue_num") or ""),
                        pr_num=str(pl.get("pr_num") or ""),
                        title=str(pl.get("title") or ""),
                        account=str(pl.get("account") or ""),
                        agent_type=str(pl.get("agent_type") or ""),
                        task_id=str(pl.get("task_id") or ""),
                        event_seq=int(ev_seq or 0),
                        result_text=str(pl.get("result_text") or ""),
                        summary_text=str(pl.get("summary_text") or ""),
                        source_tag="flow-outbox-sweeper",
                    )
                    res = {"ok": True}
            else:
                res = resume_flow_from_step(
                    str(rk or ""),
                    str(sid or ""),
                    str(step_id or ""),
                    issue_id=str(pl.get("issue_id") or ""),
                    issue_num=str(pl.get("issue_num") or ""),
                    pr_num=str(pl.get("pr_num") or ""),
                    title=str(pl.get("title") or ""),
                    account=str(pl.get("account") or ""),
                    actor="flow-outbox-sweeper",
                    ref_seq=int(ev_seq or 0),
                    repository=str(pl.get("repository") or rk or ""),
                    flow_run_id=str(rid or ""),
                )
            if isinstance(res, dict) and res.get("ok"):
                succeeded += 1
                with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
                    c.execute(
                        "UPDATE flow_pending_dispatches SET status='done', updated_at=? WHERE id=?",
                        (flow_now_iso(), oid),
                    )
                continue
            err_msg = str((res or {}).get("error") or "resume_failed")
        except Exception as exc:
            err_msg = str(exc)
        next_attempts = attempts + 1
        next_status = "dead" if next_attempts >= 5 else "pending"
        if next_status == "dead":
            dead += 1
        backoff_sec = min(300, 15 * (2 ** attempts))
        next_at = (datetime.now(timezone.utc) + timedelta(seconds=backoff_sec)).isoformat()
        with runtime_cursor(db=db, db_lock=db_lock, commit=True) as c:
            c.execute(
                "UPDATE flow_pending_dispatches SET status=?, attempts=?, last_error=?, "
                "next_retry_at=?, updated_at=? WHERE id=?",
                (next_status, next_attempts, err_msg[:1000], next_at, flow_now_iso(), oid),
            )
    return {"retried": retried, "succeeded": succeeded, "dead": dead}
