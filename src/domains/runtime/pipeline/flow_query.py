# -*- coding: utf-8 -*-
"""Flow 运行聚合查询、看板叠加层与人工启停/删除控制模块。"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from src.domains.runtime.pipeline.flow_graph import (
    BUILTIN_FLOW_SCENE_ID,
    FLOW_DISPATCH_EVENT_TYPE,
    _TRIGGER_LABELS,
    build_builtin_flow_graph,
    normalize_flow_graph,
    parse_agent_route_decision,
)
from src.domains.runtime.pipeline.flow_state import (
    ensure_flow_state_tables as _ensure_flow_state_tables,
    flow_now_iso as _flow_now_iso,
    load_flow_run_steps_batch as _load_flow_run_steps_batch,
    mark_flow_run_stopped,
)

log = logging.getLogger("devops-bot")


def _extract_graph_snapshot(payload: dict | None) -> dict | None:
    if not isinstance(payload, dict):
        return None
    snap = payload.get("flow_graph_snapshot")
    if isinstance(snap, dict) and isinstance(snap.get("nodes"), list) and snap.get("nodes"):
        return normalize_flow_graph(snap)
    return None


def _resolve_flow_graph_for_scene(repo_key: str, scene_id: str) -> dict | None:
    from src.domains.runtime.pipeline.flow_orchestrator import resolve_flow_graph_for_scene
    return resolve_flow_graph_for_scene(repo_key, scene_id)


def _find_active_repo_flow_scene(repo_key: str, event_type: str = "") -> tuple[str, dict | None]:
    from src.domains.runtime.pipeline.flow_orchestrator import find_active_repo_flow_scene
    return find_active_repo_flow_scene(repo_key, event_type)


NOISE_EVENT_TYPES = frozenset({
    "takeover",
    "admin_action",
    "runtime_stalled",
    "runtime_blocked",
    "runtime_retry",
    "issue_closed",
})

FLOW_TRIGGER_TYPES = frozenset({
    "issue_opened",
    "issue_comment",
    "note_hook_pr",
    "pull_request_opened",
    "pull_request_merged",
    "a2a_message",
    "manual",
})


def _parse_ev_payload(raw_payload) -> dict:
    import json
    if isinstance(raw_payload, dict):
        return raw_payload
    if isinstance(raw_payload, str) and raw_payload.strip():
        try:
            obj = json.loads(raw_payload)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def _map_ev_status_to_code(status_str: str) -> int:
    s = str(status_str or "").strip().lower()
    if s in ("running", "pending", "queued", "dispatched", "processing", "active"):
        return 1
    if s in ("completed", "done", "ok", "success", "succeeded"):
        return 2
    if s in ("stopped", "cancelled"):
        return 4
    if s in ("failed", "error", "timeout", "terminated"):
        return 3
    return 0


def _group_flow_event_buckets(repo_key: str, events: list[dict]) -> list[dict]:
    """将事件列表按与 build_flow_runs_from_events 相同的规则分组为 Flow Run 桶。"""
    ordered = sorted(events, key=lambda x: int(x.get("seq") or 0))
    runs_buckets: list[dict] = []
    bucket_by_run_id: dict[str, dict] = {}
    last_bucket_by_issue: dict[str, dict] = {}

    for ev in ordered:
        etype = str(ev.get("event_type") or "").strip().lower()
        src = str(ev.get("source") or "").strip().lower()
        iid = str(ev.get("issue_id") or "").strip()
        if etype in NOISE_EVENT_TYPES:
            continue
        pl = _parse_ev_payload(ev.get("payload"))
        step_id = str(pl.get("flow_step_id") or ev.get("flow_step_id") or "").strip()
        run_id = str(pl.get("flow_run_id") or ev.get("flow_run_id") or "").strip()
        is_flow_ev = (
            src in ("flow", "flow_resume", "a2a")
            or etype in FLOW_TRIGGER_TYPES
            or bool(step_id)
            or bool(run_id)
            or etype == FLOW_DISPATCH_EVENT_TYPE
        )
        if not is_flow_ev:
            continue
        if iid in ("", "#0") and not (
            src in ("flow", "flow_resume", "a2a")
            or etype == "a2a_message"
            or bool(step_id)
            or bool(run_id)
        ):
            continue

        ev_rk = str(ev.get("repo_key") or repo_key or "").strip()
        ev_sid = str(pl.get("scene_id") or ev.get("scene_id") or "").strip()
        trig_ev = str(pl.get("trigger_event") or ev.get("trigger_event") or (etype if etype in FLOW_TRIGGER_TYPES else "")).strip()

        bucket = None
        if run_id and run_id in bucket_by_run_id:
            bucket = bucket_by_run_id[run_id]
        elif not run_id and etype not in FLOW_TRIGGER_TYPES and iid not in ("", "#0"):
            bucket = last_bucket_by_issue.get(iid)

        if bucket is None:
            root_seq = int(ev.get("seq") or 0)
            eff_run_id = run_id or f"run_{root_seq}"
            bucket = {
                "run_id": eff_run_id,
                "root_seq": root_seq,
                "repo_key": ev_rk,
                "issue_id": iid,
                "scene_id": ev_sid,
                "trigger_event": trig_ev or "issue_opened",
                "title": str(ev.get("title") or pl.get("title") or iid or eff_run_id),
                "actor": str(ev.get("actor") or ""),
                "events": [],
            }
            runs_buckets.append(bucket)
            bucket_by_run_id[eff_run_id] = bucket
            if iid not in ("", "#0"):
                last_bucket_by_issue[iid] = bucket
        else:
            if ev_sid and not bucket["scene_id"]:
                bucket["scene_id"] = ev_sid
            if not bucket["title"] or bucket["title"] == iid:
                cand_t = str(ev.get("title") or pl.get("title") or "").strip()
                if cand_t:
                    bucket["title"] = cand_t

        bucket["events"].append((ev, pl))

    return runs_buckets


def _load_repo_flow_events_for_run(db, db_lock, repo_keys: list[str], run_id: str) -> dict | None:
    """按 repo_keys 和 run_id 有界定位目标 Flow Run 桶（支持无 issue_id 的跨仓 A2A Flow）。"""
    rid = str(run_id or "").strip()
    if not rid or not repo_keys:
        return None
    _ph = ",".join("?" * len(repo_keys))
    hint_root_seq = 0
    if rid.startswith("run_") and rid[4:].isdigit():
        hint_root_seq = int(rid[4:])
    else:
        try:
            _ensure_flow_state_tables(db, db_lock)
            with db_lock:
                c = db.cursor()
                try:
                    row = c.execute(
                        "SELECT root_seq FROM flow_runs WHERE run_id=? LIMIT 1",
                        (rid,),
                    ).fetchone()
                    if row and row[0]:
                        hint_root_seq = int(row[0])
                finally:
                    try:
                        c.close()
                    except Exception:
                        pass
        except Exception:
            pass

    with db_lock:
        c = db.cursor()
        try:
            # 优先走 (repo_key, flow_run_id, seq) 复合索引直查（O(log N) 精准命中）
            rows = []
            try:
                c.execute(
                    f"SELECT seq, issue_id, event_type, agent_type, title, summary, status, "
                    f"created_at, actor, duration, repo_key, scene_id, completed_at, payload, source "
                    f"FROM events WHERE repo_key IN ({_ph}) AND flow_run_id = ? "
                    f"AND event_type <> 'admin_action' ORDER BY seq ASC LIMIT 500",
                    (*repo_keys, rid),
                )
                rows = c.fetchall() or []
            except Exception:
                rows = []
            if not rows:
                if hint_root_seq > 0:
                    c.execute(
                        f"SELECT seq, issue_id, event_type, agent_type, title, summary, status, "
                        f"created_at, actor, duration, repo_key, scene_id, completed_at, payload, source "
                        f"FROM events WHERE repo_key IN ({_ph}) AND seq >= ? "
                        f"AND event_type <> 'admin_action' ORDER BY seq ASC LIMIT 500",
                        (*repo_keys, hint_root_seq),
                    )
                    rows = c.fetchall()
                else:
                    c.execute(
                        f"SELECT seq, issue_id, event_type, agent_type, title, summary, status, "
                        f"created_at, actor, duration, repo_key, scene_id, completed_at, payload, source "
                        f"FROM events WHERE repo_key IN ({_ph}) "
                        f"AND event_type <> 'admin_action' ORDER BY seq DESC LIMIT 500",
                        tuple(repo_keys),
                    )
                    rows = list(reversed(c.fetchall()))
        finally:
            try:
                c.close()
            except Exception:
                pass
    events = [
        {
            "seq": r[0], "issue_id": r[1] or "", "event_type": r[2], "agent_type": r[3] or "",
            "title": r[4], "summary": r[5] or "", "status": r[6],
            "created_at": r[7] or "", "actor": r[8] or "", "duration": r[9],
            "repo_key": r[10] or repo_keys[0], "scene_id": r[11] or "",
            "completed_at": r[12] or "", "payload": r[13] or "", "source": r[14] or "",
        }
        for r in rows
    ]
    buckets = _group_flow_event_buckets(repo_keys[0], events)
    for b in buckets:
        if b["run_id"] == rid or f"run_{b['root_seq']}" == rid:
            return b
    return None


def stop_flow_run(db, db_lock, repo_keys: list[str], run_id: str, *, actor: str = "") -> dict | None:
    """随时终止指定工作流运行：取消全部关联 Agent 任务、杀死直连子进程、标记事件已中止并阻断后续扇出。"""
    import json as _json
    bucket = _load_repo_flow_events_for_run(db, db_lock, repo_keys, run_id)
    if bucket is None:
        return None

    eff_run_id = bucket["run_id"]
    root_seq = int(bucket["root_seq"] or 0)
    rk_bucket = str(bucket.get("repo_key") or (repo_keys[0] if repo_keys else ""))
    mark_flow_run_stopped(eff_run_id, actor=actor, repo_key=rk_bucket, root_seq=root_seq)
    if root_seq and f"run_{root_seq}" != eff_run_id:
        mark_flow_run_stopped(f"run_{root_seq}", actor=actor, repo_key=rk_bucket, root_seq=root_seq)

    seqs = [int(ev.get("seq") or 0) for ev, _ in bucket["events"] if ev.get("seq")]
    cancelled_tasks = 0
    stopped_events = 0

    if seqs:
        _sph = ",".join("?" * len(seqs))
        # 1. 查找并取消所有关联的运行中/排队中 agent_tasks
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, event_seq FROM agent_tasks "
                f"WHERE event_seq IN ({_sph}) AND status IN ('pending','queued','dispatched','running')",
                seqs,
            )
            active_tasks = c.fetchall()

        for task_id, ev_seq in active_tasks:
            try:
                from src.domains.runtime.engine.service import cancel_task as _cancel_agent_task
                _cancel_agent_task(task_id)
            except Exception as exc:
                log.warning(f"[flow_stop] cancel_task failed task={task_id}: {exc}")
            cancelled_tasks += 1

        for seq in seqs:
            try:
                from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
                if cancel_direct_task(seq):
                    cancelled_tasks = max(cancelled_tasks, 1)
            except Exception as exc:
                log.debug(f"[flow_stop] cancel_direct_task seq={seq}: {exc}")

        # 2. 更新数据库中的 agent_tasks 与 events 状态，并在根事件 payload 写入 flow_stopped 标记
        now_iso = _flow_now_iso()
        with db_lock:
            c = db.cursor()
            try:
                c.execute(
                    f"UPDATE agent_tasks SET status='cancelled' "
                    f"WHERE event_seq IN ({_sph}) AND status IN ('pending','queued','dispatched','running')",
                    seqs,
                )
                active_ev_rows = c.execute(
                    f"SELECT seq, summary, completed_at FROM events "
                    f"WHERE seq IN ({_sph}) AND status IN ('running','pending','queued','dispatched','processing','active')",
                    seqs,
                ).fetchall()
                for ev_s, ev_sum, ev_comp in active_ev_rows or []:
                    new_sum = f"{ev_sum}（已手动终止）" if (ev_sum or "").strip() else "工作流已手动终止"
                    new_comp = ev_comp if (ev_comp or "").strip() else now_iso
                    c.execute(
                        "UPDATE events SET status='stopped', completed_at=?, summary=? WHERE seq=?",
                        (new_comp, new_sum, ev_s),
                    )
                    stopped_events += 1

                # 在根事件 payload 写入 flow_stopped=True，确保即使所有前置步骤已完成或尚未启动也能反映已中止状态
                if root_seq:
                    c.execute("SELECT payload FROM events WHERE seq=?", (root_seq,))
                    pr = c.fetchone()
                    if pr is not None:
                        pl_obj = _parse_ev_payload(pr[0])
                        pl_obj["flow_stopped"] = True
                        if actor:
                            pl_obj["flow_stopped_by"] = actor
                        c.execute(
                            "UPDATE events SET payload=? WHERE seq=?",
                            (_json.dumps(pl_obj, ensure_ascii=False), root_seq),
                        )

                # 若该 issue 无其他运行中事件，同步把 issue 状态收口为 stopped
                iid = str(bucket.get("issue_id") or "").strip()
                clean_num = iid.lstrip("#")
                if clean_num.isdigit():
                    _rph = ",".join("?" * len(repo_keys))
                    _rem = c.execute(
                        f"SELECT COUNT(1) FROM events WHERE repo_key IN ({_rph}) AND issue_id IN (?,?) "
                        f"AND status IN ('running','pending','queued','dispatched')",
                        (*repo_keys, clean_num, iid),
                    ).fetchone()
                    if not (_rem and _rem[0] > 0):
                        c.execute(
                            f"UPDATE issue SET status='stopped', completed_reason='user_stopped', "
                            f"completed_at=? "
                            f"WHERE repo_key IN ({_rph}) AND issue_number=? "
                            f"AND status NOT IN ('completed','cancelled','failed','stopped')",
                            (now_iso, *repo_keys, int(clean_num)),
                        )
                db.commit()
            finally:
                try:
                    c.close()
                except Exception:
                    pass

    log.info(
        f"[flow_stop] run={eff_run_id} repo={bucket.get('repo_key')} "
        f"cancelled_tasks={cancelled_tasks} stopped_events={stopped_events} seqs={seqs}"
    )
    return {
        "ok": True,
        "run_id": eff_run_id,
        "status": "stopped",
        "cancelled_tasks": cancelled_tasks,
        "stopped_events": stopped_events,
        "event_seqs": seqs,
    }


def delete_flow_run(db, db_lock, repo_keys: list[str], run_id: str, *, actor: str = "") -> dict | None:
    """删除指定工作流运行记录（仅允许已完成、已中止或失败的终态工作流删除，运行中/等待中拒绝删除）。"""
    bucket = _load_repo_flow_events_for_run(db, db_lock, repo_keys, run_id)
    if bucket is None:
        return None

    eff_run_id = bucket["run_id"]
    seqs = [int(ev.get("seq") or 0) for ev, _ in bucket["events"] if ev.get("seq")]
    has_active_ev = any(
        _map_ev_status_to_code(ev.get("status")) == 1
        for ev, _ in bucket["events"]
    )
    has_active_task = False
    if seqs:
        _sph = ",".join("?" * len(seqs))
        with db_lock:
            c = db.cursor()
            _row = c.execute(
                f"SELECT COUNT(1) FROM agent_tasks "
                f"WHERE event_seq IN ({_sph}) AND status IN ('pending','queued','dispatched','running')",
                seqs,
            ).fetchone()
            has_active_task = bool(_row and _row[0] > 0)

    if has_active_ev or has_active_task:
        return {
            "ok": False,
            "error": "flow_still_active",
            "message": "工作流尚未结束，请先终止工作流或等待完成后再删除",
        }

    # 检查是否存在已完成的终态判定（防止 pending 尚未开始的空壳记录被误删）
    has_terminal_ev = any(
        _map_ev_status_to_code(ev.get("status")) in (2, 3, 4) or pl.get("flow_stopped") is True
        for ev, pl in bucket["events"]
    )
    if not has_terminal_ev:
        return {
            "ok": False,
            "error": "flow_still_active",
            "message": "工作流尚未结束，请先终止工作流或等待完成后再删除",
        }

    mark_flow_run_stopped(eff_run_id)
    if bucket.get("root_seq"):
        mark_flow_run_stopped(f"run_{bucket['root_seq']}")

    deleted_events = 0
    if seqs:
        _sph = ",".join("?" * len(seqs))
        with db_lock:
            c = db.cursor()
            for aux_table, col in (("event_logs", "event_seq"), ("agent_tasks", "event_seq")):
                try:
                    c.execute(f"DELETE FROM {aux_table} WHERE {col} IN ({_sph})", seqs)
                except Exception:
                    pass
            try:
                c.execute("DELETE FROM flow_run_context WHERE run_id=?", (eff_run_id,))
            except Exception:
                pass
            c.execute(f"DELETE FROM events WHERE seq IN ({_sph})", seqs)
            deleted_events = c.rowcount if c.rowcount and c.rowcount > 0 else len(seqs)

            # 删除工作流后，若该 issue 已无任何运行中事件且 issue 表仍停留在 processing，
            # 必须同步收口为 stopped，避免主页需求看板永久卡在「执行中」且无法删除。
            iid = str(bucket.get("issue_id") or "").strip()
            clean_num = iid.lstrip("#").strip()
            if clean_num.isdigit():
                _rph = ",".join("?" * len(repo_keys))
                _rem = c.execute(
                    f"SELECT COUNT(1) FROM events WHERE repo_key IN ({_rph}) AND issue_id IN (?,?) "
                    f"AND status IN ('running','pending','queued','dispatched','takeover')",
                    (*repo_keys, clean_num, f"#{clean_num}"),
                ).fetchone()
                if not (_rem and _rem[0] > 0):
                    c.execute(
                        f"UPDATE issue SET status='stopped', "
                        f"completed_reason=COALESCE(NULLIF(completed_reason, ''), 'flow_deleted'), "
                        f"completed_at=COALESCE(completed_at, datetime('now')) "
                        f"WHERE repo_key IN ({_rph}) AND issue_number=? AND status='processing'",
                        (*repo_keys, int(clean_num)),
                    )
            db.commit()

    log.info(
        f"[flow_delete] run={eff_run_id} repo={bucket.get('repo_key')} "
        f"deleted_events={deleted_events}"
    )
    return {
        "ok": True,
        "run_id": eff_run_id,
        "deleted_events": deleted_events,
    }


def sync_issue_status_from_flow(
    repo_key: str,
    issue_number: int | str,
    *,
    status: str,
    stage: str = "",
    completed_reason: str = "",
    source_tag: str = "[flow]",
) -> None:
    """将工作流整体状态/当前步骤实时同步到 issue 表与 issue_state，确保需求中心看板、列表与 Flow Run 状态全局一致。"""
    clean_num = str(issue_number or "").lstrip("#PRpr").strip()
    if not repo_key or not clean_num.isdigit():
        return
    try:
        from src.kernel.session_manager import db as _sm_db, db_lock as _sm_lock
        from src.kernel.repo_key import to_repo_key as _to_rk
        from src.api.session_store import set_issue_stage

        _rk_norm = _to_rk(repo_key) or repo_key
        _rk_cands = list(dict.fromkeys([x for x in (repo_key, _rk_norm) if x]))
        _rk_ph = ",".join("?" * len(_rk_cands))
        iid_norm = f"#{clean_num}"
        inum = int(clean_num)
        st = str(status or "").strip().lower()

        with _sm_lock:
            _c = _sm_db.cursor()
            if st == "processing":
                _c.execute(
                    f"UPDATE issue SET status='processing' "
                    f"WHERE repo_key IN ({_rk_ph}) AND issue_number=? "
                    f"AND status IN ('active','pending','awaiting_input','failed','stopped')",
                    (*_rk_cands, inum),
                )
            elif st in ("awaiting_input", "failed", "stopped", "completed"):
                if st in ("completed", "stopped", "failed"):
                    _c.execute(
                        f"UPDATE issue SET status=?, completed_reason=COALESCE(NULLIF(?, ''), completed_reason), "
                        f"completed_at=CASE WHEN ?='completed' THEN datetime('now') ELSE completed_at END "
                        f"WHERE repo_key IN ({_rk_ph}) AND issue_number=? AND status != 'cancelled'",
                        (st, completed_reason, st, *_rk_cands, inum),
                    )
                else:
                    _c.execute(
                        f"UPDATE issue SET status=? "
                        f"WHERE repo_key IN ({_rk_ph}) AND issue_number=? "
                        f"AND status NOT IN ('completed','cancelled','stopped')",
                        (st, *_rk_cands, inum),
                    )
            _sm_db.commit()
        if stage:
            set_issue_stage(_rk_norm, iid_norm, stage, "flow")
    except Exception as exc:
        log.debug(f"{source_tag} sync_issue_status_from_flow skipped issue=#{clean_num}: {exc}")


def load_flow_runtime_overlays(
    db,
    db_lock,
    repo_keys: list[str],
    seqs: list[int] | None = None,
) -> tuple[set[int], dict[int, str], dict[int, str], list[dict]]:
    """统一加载 agent_tasks 实时状态与 flow_approvals 待审批记录，作为 build_flow_runs_from_events 的权威实时叠加层。

    返回: (running_seqs, task_status_map, task_id_by_seq, pending_approvals)
    """
    running_seqs: set[int] = set()
    task_status_map: dict[int, str] = {}
    task_id_by_seq: dict[int, str] = {}
    pending_approvals: list[dict] = []
    if not repo_keys and not seqs:
        return running_seqs, task_status_map, task_id_by_seq, pending_approvals

    try:
        with db_lock:
            c = db.cursor()
            if seqs:
                clean_seqs = [int(s) for s in seqs if s]
                if clean_seqs:
                    ph = ",".join("?" * len(clean_seqs))
                    c.execute(
                        f"SELECT event_seq, id, status FROM agent_tasks WHERE event_seq IN ({ph}) ORDER BY id ASC",
                        clean_seqs,
                    )
                    for tsq, tid, tst in c.fetchall():
                        if tsq:
                            sq = int(tsq)
                            st = str(tst or "").strip().lower()
                            task_id_by_seq[sq] = str(tid or "")
                            task_status_map[sq] = st
                            if st in ("pending", "running", "queued", "dispatched"):
                                running_seqs.add(sq)
            elif repo_keys:
                rph = ",".join("?" * len(repo_keys))
                c.execute(
                    f"SELECT event_seq, id, status FROM agent_tasks "
                    f"WHERE repo_key IN ({rph}) AND event_seq > 0 ORDER BY id DESC LIMIT 400",
                    repo_keys,
                )
                for tsq, tid, tst in reversed(c.fetchall()):
                    if tsq:
                        sq = int(tsq)
                        st = str(tst or "").strip().lower()
                        task_id_by_seq[sq] = str(tid or "")
                        task_status_map[sq] = st
                        if st in ("pending", "running", "queued", "dispatched"):
                            running_seqs.add(sq)

            # 同步读取待审批单（flow_approvals 表若尚未建表则静默跳过）
            try:
                if repo_keys:
                    rph = ",".join("?" * len(repo_keys))
                    c.execute(
                        f"SELECT id, repo_key, issue_number, flow_run_id, step_id, title, mode, status "
                        f"FROM flow_approvals WHERE status='pending' AND repo_key IN ({rph})",
                        repo_keys,
                    )
                else:
                    c.execute(
                        "SELECT id, repo_key, issue_number, flow_run_id, step_id, title, mode, status "
                        "FROM flow_approvals WHERE status='pending'"
                    )
                for row in c.fetchall():
                    pending_approvals.append({
                        "id": str(row[0] or ""),
                        "repo_key": str(row[1] or ""),
                        "issue_number": int(row[2] or 0),
                        "flow_run_id": str(row[3] or ""),
                        "flow_step_id": str(row[4] or ""),
                        "title": str(row[5] or ""),
                        "mode": str(row[6] or "block"),
                        "status": str(row[7] or "pending"),
                    })
            except Exception:
                pending_approvals = []
    except Exception:
        pass
    return running_seqs, task_status_map, task_id_by_seq, pending_approvals


def flow_status_to_issue_status(flow_status: str) -> str:
    """将 Flow Run 实时状态统一映射为需求卡片状态（单一事实来源）。"""
    st = str(flow_status or "").strip().lower()
    if st in ("running", "pending"):
        return "processing"
    if st == "awaiting_approval":
        return "awaiting_input"
    if st in ("completed", "failed", "stopped"):
        return st
    return ""


def load_flow_runs_for_repo(
    db,
    db_lock,
    repo_key: str,
    *,
    scene_id: str = "",
    run_id: str = "",
    limit: int = 200,
) -> list[dict]:
    """按 repo_key 统一读取最新事件并构建共享 Flow Runs（供统一 /api/pipeline/flow-runs 与看板对账共用）。"""
    import json as _json
    from src.api.event_store import normalize_event_time
    from src.kernel.repo_key import to_repo_key, repo_key_candidates

    rk = str(repo_key or "").strip()
    if not rk:
        return []
    bare = rk.split(":", 1)[1] if ":" in rk else rk
    rk_cands = list(dict.fromkeys([x for x in (rk, to_repo_key(rk), *repo_key_candidates(bare)) if x]))
    rph = ",".join("?" * len(rk_cands))

    with db_lock:
        c = db.cursor()
        c.execute(
            f"SELECT seq, repo_key, issue_id, event_type, source, agent_type, title, actor, "
            f"summary, payload, status, created_at, started_at, completed_at, duration, "
            f"result, structured_output, scene_id "
            f"FROM events WHERE repo_key IN ({rph}) "
            f"AND ((issue_id != '' AND issue_id != '#0') OR event_type = 'a2a_message' OR source IN ('flow', 'flow_resume', 'a2a')) "
            f"ORDER BY seq DESC LIMIT ?",
            (*rk_cands, max(50, int(limit or 200))),
        )
        rows = list(reversed(c.fetchall()))

    if not rows:
        return []
    seqs = [int(r[0]) for r in rows if r and r[0]]
    running_seqs, task_status_map, task_id_by_seq, pending_approvals = load_flow_runtime_overlays(
        db, db_lock, rk_cands, seqs=seqs
    )

    ev_list: list[dict] = []
    for r in rows:
        s_seq = int(r[0] or 0)
        so = None
        if r[16]:
            try:
                so_p = _json.loads(r[16])
                if isinstance(so_p, dict):
                    so = so_p
            except Exception:
                so = None
        ev_list.append({
            "seq": s_seq,
            "repo_key": r[1] or "",
            "issue_id": r[2] or "",
            "event_type": r[3] or "",
            "source": r[4] or "",
            "agent_type": r[5] or "",
            "title": r[6] or "",
            "actor": r[7] or "",
            "summary": r[8] or "",
            "payload": r[9] or "",
            "status": r[10] or "",
            "created_at": normalize_event_time(r[11]),
            "started_at": normalize_event_time(r[12] or ""),
            "completed_at": normalize_event_time(r[13] or ""),
            "duration": r[14],
            "result": r[15] or "",
            "structured_output": so,
            "scene_id": r[17] or "",
            "task_id": task_id_by_seq.get(s_seq, ""),
        })

    runs = build_flow_runs_from_events(
        rk,
        ev_list,
        running_seqs=running_seqs,
        task_status_map=task_status_map,
        pending_approvals=pending_approvals,
    )
    if scene_id:
        runs = [fr for fr in runs if str(fr.get("scene_id") or "") == str(scene_id)]
    if run_id:
        runs = [fr for fr in runs if str(fr.get("run_id") or "") == str(run_id)]
    return runs


def sync_live_flow_runs_to_issues(
    db,
    db_lock,
    repo_keys: list[str],
) -> dict[tuple[str, str], dict]:
    """用实时 Flow Run 状态统一校准 issue 表状态，并返回 (repo_key, '#num') -> latest flow_run 映射。

    确保需求中心看板/列表、需求详情、流水线总览、场景页看到的永远是同一份实时状态。
    """
    from src.kernel.repo_key import to_repo_key

    out: dict[tuple[str, str], dict] = {}
    seen_rks: set[str] = set()
    updates: list[tuple[str, str, int]] = []
    for raw_rk in (repo_keys or []):
        rk = str(raw_rk or "").strip()
        if not rk or "/" not in rk:
            continue
        norm_rk = to_repo_key(rk) or rk
        if norm_rk in seen_rks:
            continue
        seen_rks.add(norm_rk)
        try:
            runs = load_flow_runs_for_repo(db, db_lock, norm_rk, limit=200)
        except Exception:
            runs = []
        for fr in runs:
            iid_raw = str(fr.get("issue_id") or "").strip()
            clean_num = iid_raw.lstrip("#").strip()
            if not clean_num or clean_num == "0":
                continue
            iid_key = f"#{clean_num}"
            # runs 已按最新在前排序，保留每个 issue 最新一条 Flow Run
            for k_rk in (norm_rk, rk):
                if (k_rk, iid_key) not in out:
                    out[(k_rk, iid_key)] = fr
            if clean_num.isdigit():
                mapped_st = flow_status_to_issue_status(str(fr.get("status") or ""))
                if mapped_st:
                    updates.append((mapped_st, norm_rk, int(clean_num)))

    if updates:
        try:
            with db_lock:
                c = db.cursor()
                for mapped_st, norm_rk, inum in updates:
                    c.execute(
                        "UPDATE issue SET status=? "
                        "WHERE repo_key=? AND issue_number=? "
                        "AND status NOT IN ('cancelled', ?) "
                        "AND NOT (status='pending_review' AND ?='completed') "
                        "AND NOT (status='processing' AND (stage IS NULL OR stage='') AND ?='completed')",
                        (mapped_st, norm_rk, inum, mapped_st, mapped_st, mapped_st),
                    )
                db.commit()
        except Exception as _sync_err:
            log.debug(f"sync_live_flow_runs_to_issues db heal skipped: {_sync_err}")
    return out


def load_flow_runs_for_issue(
    db,
    db_lock,
    repo_key: str,
    issue_id: str,
    *,
    limit: int = 120,
) -> list[dict]:
    """按 (repo_key, issue_id) 统一读取最新事件并构建共享 Flow Runs（修复 ORDER BY seq ASC LIMIT 漏最新事件与多路由口径漂移）。"""
    import json as _json
    from src.api.event_store import normalize_event_time
    from src.kernel.repo_key import to_repo_key, repo_key_candidates

    rk = str(repo_key or "").strip()
    iid = str(issue_id or "").strip()
    if not rk or not iid or iid == "#0":
        return []
    bare = rk.split(":", 1)[1] if ":" in rk else rk
    rk_cands = list(dict.fromkeys([x for x in (rk, to_repo_key(rk), *repo_key_candidates(bare)) if x]))
    rph = ",".join("?" * len(rk_cands))
    clean_num = iid.lstrip("#")
    iid_cands = list(dict.fromkeys([x for x in (iid, clean_num, f"#{clean_num}") if x]))
    iph = ",".join("?" * len(iid_cands))

    rows = []
    with db_lock:
        c = db.cursor()
        c.execute(
            f"SELECT seq, repo_key, issue_id, event_type, source, agent_type, title, actor, "
            f"summary, payload, status, created_at, started_at, completed_at, duration, "
            f"result, structured_output, scene_id "
            f"FROM events WHERE repo_key IN ({rph}) AND issue_id IN ({iph}) "
            f"ORDER BY seq DESC LIMIT ?",
            (*rk_cands, *iid_cands, max(20, int(limit or 120))),
        )
        rows = list(reversed(c.fetchall()))

    if not rows:
        return []
    seqs = [int(r[0]) for r in rows if r and r[0]]
    running_seqs, task_status_map, task_id_by_seq, pending_approvals = load_flow_runtime_overlays(
        db, db_lock, rk_cands, seqs=seqs
    )

    ev_list: list[dict] = []
    for r in rows:
        s_seq = int(r[0] or 0)
        so = None
        if r[16]:
            try:
                so_p = _json.loads(r[16])
                if isinstance(so_p, dict):
                    so = so_p
            except Exception:
                so = None
        ev_list.append({
            "seq": s_seq,
            "repo_key": r[1] or "",
            "issue_id": r[2] or "",
            "event_type": r[3] or "",
            "source": r[4] or "",
            "agent_type": r[5] or "",
            "title": r[6] or "",
            "actor": r[7] or "",
            "summary": r[8] or "",
            "payload": r[9] or "",
            "status": r[10] or "",
            "created_at": normalize_event_time(r[11]),
            "started_at": normalize_event_time(r[12] or ""),
            "completed_at": normalize_event_time(r[13] or ""),
            "duration": r[14],
            "result": r[15] or "",
            "structured_output": so,
            "scene_id": r[17] or "",
            "task_id": task_id_by_seq.get(s_seq, ""),
        })

    return build_flow_runs_from_events(
        rk,
        ev_list,
        running_seqs=running_seqs,
        task_status_map=task_status_map,
        pending_approvals=pending_approvals,
    )


def build_flow_runs_from_events(
    repo_key: str,
    events: list[dict],
    *,
    scene_cache: dict | None = None,
    scene_name_cache: dict | None = None,
    running_seqs: set[int] | None = None,
    task_status_map: dict[int, str] | None = None,
    pending_approvals: list[dict] | None = None,
) -> list[dict]:
    """将底层事件流按「每一次 Flow 触发（Flow Run）」聚合成整体。

    - 彻底过滤系统噪音事件（takeover / admin_action / runtime_stalled / runtime_blocked / runtime_retry 等）
      以及无关联 Issue 的杂项事件（issue_id 为空或 #0）。
    - 每一次触发的 Flow 图对应一条 FlowRun，携带完整 flow_graph 与各步骤实时状态 step_states。
    """
    if not events:
        return []

    fg_cache = scene_cache if scene_cache is not None else {}
    sn_cache = scene_name_cache if scene_name_cache is not None else {}
    active_seqs = running_seqs or set()
    t_status_map = task_status_map or {}
    ap_list = pending_approvals or []

    def _get_fg(rk: str, sid: str, trig_ev: str) -> tuple[str, dict | None]:
        eff_sid = str(sid or "").strip()
        if not eff_sid and rk and trig_ev:
            eff_sid, fg_found = _find_active_repo_flow_scene(rk, trig_ev)
            if fg_found:
                fg_cache[(rk, eff_sid)] = fg_found
                return eff_sid, fg_found
        key = (rk, eff_sid or BUILTIN_FLOW_SCENE_ID)
        if key not in fg_cache:
            fg = _resolve_flow_graph_for_scene(rk, eff_sid) if eff_sid else None
            if not fg and rk and trig_ev:
                _s2, _fg2 = _find_active_repo_flow_scene(rk, trig_ev)
                if _fg2:
                    eff_sid, fg = _s2, _fg2
            if not fg:
                fg = build_builtin_flow_graph()
                eff_sid = eff_sid or BUILTIN_FLOW_SCENE_ID
            fg_cache[key] = fg
        return eff_sid or BUILTIN_FLOW_SCENE_ID, fg_cache.get(key)

    def _get_scene_name(rk: str, sid: str) -> str:
        if not sid or sid == BUILTIN_FLOW_SCENE_ID:
            return "默认 Flow"
        ck = (rk, sid)
        if ck in sn_cache:
            return sn_cache[ck]
        name = sid
        try:
            from src.domains.runtime.scene_name_resolve import resolve_scene_name
            rname, _ = resolve_scene_name(sid, repo_key=rk)
            if rname:
                name = rname
        except Exception:
            pass
        sn_cache[ck] = name
        return name

    # 1. 过滤有效 Flow 事件并按触发聚合成组（按 seq 升序遍历）
    runs_buckets = _group_flow_event_buckets(repo_key, events)

    # 批量加载全部 Flow Run 的步骤产出，消除 N+1 查询
    all_run_ids = [str(b.get("run_id") or "").strip() for b in runs_buckets if b.get("run_id")]
    steps_batch_map = _load_flow_run_steps_batch(all_run_ids)

    # 2. 为每个 Flow Run 构建完整节点状态与进度
    results: list[dict] = []
    for b in runs_buckets:
        ev_pairs = b["events"]
        if not ev_pairs:
            continue
        rk = b["repo_key"]
        trig_ev = b["trigger_event"]
        # 优先使用本次触发固化的不可变画布快照，防止画布后续编辑/删除破坏运行中或历史记录
        snap_fg = None
        snap_scene_name = ""
        for _ev_i, _pl_i in ev_pairs:
            if snap_fg is None:
                snap_fg = _extract_graph_snapshot(_pl_i)
            if not snap_scene_name and isinstance(_pl_i, dict):
                snap_scene_name = str(_pl_i.get("scene_name_snapshot") or "").strip()
            if snap_fg is not None and snap_scene_name:
                break
        if snap_fg is not None:
            eff_sid = str(b["scene_id"] or "").strip() or BUILTIN_FLOW_SCENE_ID
            fg = snap_fg
        else:
            eff_sid, fg = _get_fg(rk, b["scene_id"], trig_ev)
        fg_nodes = (fg or {}).get("nodes") or []
        fg_edges = (fg or {}).get("edges") or []

        # 收集事件到 step_id 的映射（后发事件覆盖早先事件，反映断点续跑最新态）
        ev_by_step_id: dict[str, tuple[dict, dict]] = {}
        for ev, pl in ev_pairs:
            sid_hit = str(pl.get("flow_step_id") or ev.get("flow_step_id") or "").strip()
            if sid_hit:
                ev_by_step_id[sid_hit] = (ev, pl)

        step_states: dict[str, dict] = {}
        first_agent_label = ""
        current_step_id = ""
        current_step_label = ""
        steps_total = 0
        steps_completed = 0
        steps_failed = 0
        has_running = False
        has_failed = False
        has_awaiting_approval = False
        has_stopped = any(
            str(ev.get("status") or "").strip().lower() in ("stopped", "cancelled")
            or pl.get("flow_stopped") is True
            for ev, pl in ev_pairs
        )
        run_id_str = str(b.get("run_id") or "")
        clean_issue_str = str(b.get("issue_id") or "").lstrip("#PRpr").strip()
        run_step_artifacts = steps_batch_map.get(run_id_str, {})
        node_label_map = {
            str(x.get("id") or ""): str(x.get("label") or x.get("id") or "")
            for x in fg_nodes
            if x.get("id")
        }
        # 匹配属于本 Flow Run 的待审批单（按 flow_run_id 优先，回退同 issue + step_id）
        pending_ap_by_step: dict[str, dict] = {}
        for _ap in ap_list:
            if str(_ap.get("status") or "") != "pending":
                continue
            _ap_rid = str(_ap.get("flow_run_id") or "").strip()
            _ap_sid = str(_ap.get("flow_step_id") or "").strip()
            _ap_inum = str(_ap.get("issue_number") or "").strip()
            if _ap_rid and _ap_rid == run_id_str:
                pending_ap_by_step[_ap_sid or "__run__"] = _ap
            elif not _ap_rid and clean_issue_str and _ap_inum == clean_issue_str:
                pending_ap_by_step[_ap_sid or "__run__"] = _ap

        # 先处理 trigger 与 agent_step
        for n in fg_nodes:
            nid = str(n.get("id") or "")
            kind = str(n.get("kind") or "agent_step")
            enabled = n.get("enabled") is not False
            label = str(n.get("label") or nid)
            if kind == "trigger":
                matched_trig = (str(n.get("event_type") or "") == trig_ev)
                root_ev = ev_pairs[0][0]
                root_pl = ev_pairs[0][1]
                trig_log_lines = []
                if matched_trig:
                    trig_log_lines = [
                        f"触发器: {label} ({n.get('event_type') or trig_ev})",
                        f"状态: 已触发",
                        f"仓库: {rk or '—'}",
                        f"关联单号: {b['issue_id'] or '—'}",
                        f"标题: {b['title'] or '—'}",
                        f"触发人: {b['actor'] or root_ev.get('actor') or '—'}",
                        f"触发时间: {root_ev.get('created_at') or '—'}",
                        f"Flow Run: {b['run_id']}",
                        f"匹配场景: {_get_scene_name(rk, eff_sid)} ({eff_sid})",
                    ]
                    if root_pl.get("context"):
                        trig_log_lines.append(f"触发上下文:\n{str(root_pl.get('context'))[:1500]}")
                step_states[nid] = {
                    "id": nid,
                    "kind": "trigger",
                    "label": label,
                    "event_type": n.get("event_type") or trig_ev,
                    "status": 2 if matched_trig else 0,
                    "seq": int(root_ev.get("seq") or 0) if matched_trig else 0,
                    "started_at": root_ev.get("created_at") or "" if matched_trig else "",
                    "completed_at": root_ev.get("created_at") or "" if matched_trig else "",
                    "duration": 0,
                    "summary": f"事件 {trig_ev} 已触发" if matched_trig else "未触发",
                    "result": "\n".join(trig_log_lines),
                }
            elif kind == "agent_step":
                if not first_agent_label and enabled:
                    first_agent_label = label
                if enabled:
                    steps_total += 1
                pair = ev_by_step_id.get(nid)
                if not pair and not ev_by_step_id and len([x for x in fg_nodes if x.get("kind") == "agent_step"]) == 1:
                    pair = ev_pairs[-1] if ev_pairs else None

                if pair:
                    ev, pl = pair
                    seq = int(ev.get("seq") or 0)
                    st_code = _map_ev_status_to_code(ev.get("status"))
                    t_st = str(t_status_map.get(seq) or "").strip().lower()
                    if seq in active_seqs or t_st in ("pending", "running", "queued", "dispatched"):
                        st_code = 1
                    elif st_code == 1 and t_st in ("failed", "timeout"):
                        st_code = 3
                    elif st_code == 1 and t_st in ("cancelled", "stopped"):
                        st_code = 4
                    step_ap = pending_ap_by_step.get(nid)
                    if step_ap:
                        has_awaiting_approval = True
                        current_step_id = nid
                        current_step_label = label
                    if st_code == 1:
                        has_running = True
                        current_step_id = nid
                        current_step_label = label
                    elif st_code == 2 and enabled:
                        steps_completed += 1
                        if not current_step_id:
                            current_step_id = nid
                            current_step_label = label
                    elif st_code == 3 and enabled:
                        has_failed = True
                        steps_failed += 1
                        current_step_id = nid
                        current_step_label = label
                    elif st_code == 4:
                        has_stopped = True
                        current_step_id = nid
                        current_step_label = label
                    step_art_rec = run_step_artifacts.get(nid) if isinstance(run_step_artifacts, dict) else None
                    step_art = dict(step_art_rec.get("artifacts") or {}) if isinstance(step_art_rec, dict) else {}
                    out_edges = [e for e in fg_edges if str(e.get("from") or "") == nid]
                    routing_mode = "agent_decide" if any(e.get("route_mode") == "agent_decide" for e in out_edges) else "auto"
                    cands = [
                        {"id": str(e.get("to") or ""), "label": node_label_map.get(str(e.get("to") or ""), str(e.get("to") or ""))}
                        for e in out_edges
                        if e.get("to")
                    ]
                    rd = parse_agent_route_decision(ev.get("result") or "", cands)
                    if not rd and step_art.get("route_action"):
                        rd = {
                            "action": str(step_art.get("route_action") or ""),
                            "targets": [],
                            "reason": str(step_art.get("route_reason") or ""),
                        }
                    if isinstance(rd, dict):
                        rd = dict(rd)
                        rd["target_labels"] = [node_label_map.get(tid, tid) for tid in (rd.get("targets") or [])]
                        if step_ap or st_code == 1 or st_code == 0:
                            rd["passed"] = None
                        elif st_code in (3, 4) or rd.get("action") == "stop":
                            rd["passed"] = False
                        else:
                            rd["passed"] = True
                    elif routing_mode == "agent_decide":
                        rd = {
                            "action": "stop" if st_code in (2, 3, 4) else "",
                            "targets": [],
                            "target_labels": [],
                            "reason": "未输出路由决策，默认终止" if st_code == 2 else "",
                            "passed": (False if st_code in (2, 3, 4) else None),
                        }
                    # 上下文单一事实源：从 flow_run_context 按入边实时拼装本步输入（仅无记录时兼容旧快照）
                    _in_edges = [e for e in fg_edges if str(e.get("to") or "") == nid]
                    _direct_ups = []
                    _merged_art = {}
                    for _ie in _in_edges:
                        _src_id = str(_ie.get("from") or "")
                        _src_rec = run_step_artifacts.get(_src_id) if isinstance(run_step_artifacts, dict) else None
                        if isinstance(_src_rec, dict):
                            _src_art = dict(_src_rec.get("artifacts") or {})
                            _direct_ups.append({
                                "step_id": _src_id,
                                "label": str(_src_rec.get("label") or node_label_map.get(_src_id, _src_id)),
                                "summary": str(_src_rec.get("summary") or "").strip(),
                                "artifacts": _src_art,
                                "event_seq": int(_src_rec.get("event_seq") or 0),
                            })
                            for _ak, _av in _src_art.items():
                                if _av not in (None, "", [], {}):
                                    _merged_art[_ak] = _av
                    _resolved_input_ctx = (
                        {
                            "direct_upstreams": _direct_ups,
                            "merged_artifacts": _merged_art,
                        }
                        if (_direct_ups or _merged_art)
                        else None
                    )
                    step_states[nid] = {
                        "id": nid,
                        "kind": "agent_step",
                        "label": label,
                        "status": st_code,
                        "seq": seq,
                        "started_at": ev.get("started_at") or ev.get("created_at") or "",
                        "completed_at": ev.get("completed_at") or "",
                        "duration": ev.get("duration"),
                        "summary": (f"✋ 等待人工批准: {step_ap.get('title') or ''}" if step_ap else str(ev.get("summary") or ev.get("result") or "")),
                        "result": str(ev.get("result") or "")[:3000],
                        "structured_output": ev.get("structured_output"),
                        "input_context": _resolved_input_ctx,
                        "output_context": {
                            "summary": str(step_art_rec.get("summary") or "").strip(),
                            "artifacts": step_art,
                        } if isinstance(step_art_rec, dict) else None,
                        "artifacts": step_art,
                        "routing_mode": routing_mode,
                        "route_decision": rd,
                        "candidates": cands,
                        "task_id": str(ev.get("task_id") or ""),
                        "skill": str(n.get("skill_display_name") or n.get("skill") or ""),
                        "awaiting_approval": bool(step_ap),
                        "approval_id": str(step_ap.get("id") or "") if step_ap else "",
                    }
                else:
                    step_states[nid] = {
                        "id": nid,
                        "kind": "agent_step",
                        "label": label,
                        "status": 0,
                        "seq": 0,
                        "started_at": "",
                        "completed_at": "",
                        "duration": None,
                        "summary": "等待执行",
                        "skill": str(n.get("skill_display_name") or n.get("skill") or ""),
                    }

        if not current_step_label:
            current_step_label = first_agent_label or "项目主 Agent"

        enabled_node_ids = {
            str(n.get("id") or "")
            for n in fg_nodes
            if n.get("kind") == "agent_step" and n.get("enabled") is not False
        }
        nodes_with_enabled_downstream = {
            str(e.get("from") or "")
            for e in fg_edges
            if str(e.get("to") or "") in enabled_node_ids
        }
        reached_terminal = any(
            (step_states.get(nid) or {}).get("status") == 2
            and nid not in nodes_with_enabled_downstream
            for nid in enabled_node_ids
        )

        if pending_ap_by_step.get("__run__"):
            has_awaiting_approval = True

        if has_awaiting_approval:
            overall_status = "awaiting_approval"
        elif has_running:
            overall_status = "running"
        elif has_stopped:
            overall_status = "stopped"
        elif has_failed:
            overall_status = "failed"
        elif steps_total > 0 and steps_completed >= steps_total:
            overall_status = "completed"
        elif reached_terminal:
            overall_status = "completed"
        elif steps_completed > 0:
            overall_status = "stopped"
        else:
            overall_status = "pending"

        first_ev = ev_pairs[0][0]
        last_ev = ev_pairs[-1][0]
        total_dur = sum(float(ev.get("duration") or 0) for ev, _ in ev_pairs)
        clean_num = str(b["issue_id"]).lstrip("#PRpr")

        results.append({
            "run_id": b["run_id"],
            "root_seq": b["root_seq"],
            "repo_key": rk,
            "issue_id": b["issue_id"],
            "issue_number": clean_num,
            "title": b["title"],
            "scene_id": eff_sid,
            "scene_name": snap_scene_name or _get_scene_name(rk, eff_sid),
            "graph_snapshot": snap_fg is not None,
            "trigger_event": trig_ev,
            "trigger_label": _TRIGGER_LABELS.get(trig_ev, trig_ev),
            "status": overall_status,
            "current_step_id": current_step_id,
            "current_step_label": current_step_label,
            "steps_total": steps_total,
            "steps_completed": steps_completed,
            "steps_failed": steps_failed,
            "actor": b["actor"] or str(last_ev.get("actor") or ""),
            "created_at": first_ev.get("created_at") or "",
            "completed_at": last_ev.get("completed_at") or "",
            "duration": round(total_dur, 2) if total_dur else None,
            "flow_graph": fg,
            "step_states": step_states,
        })

    results.sort(key=lambda r: r["root_seq"], reverse=True)
    return results
