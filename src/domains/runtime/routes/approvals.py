"""手动批准（Manual Approval）路由与持久化存储。

提供给 `manual-approval` 能力 Skill 与「需求中心 → 待批准」界面共用：
- POST   /api/approvals              发起人工批准请求
- GET    /api/approvals              查询待批准 / 历史批准列表与待处理计数
- GET    /api/approvals/{id}         查询单条批准状态（供 Skill 轮询）
- POST   /api/approvals/{id}/decide  人工批准或拒绝（支持附带审批意见）
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, Body, Depends, HTTPException, Query

from src.api.deps import (
    check_repo_access,
    get_current_user_or_api_key,
    require_no_session_token,
)
from src.domains.runtime.runtime_db import get_runtime_db as _get_db
from src.kernel.config import log
from src.kernel.mysql_compat import get_db_backend

router = APIRouter(prefix="/api/approvals", tags=["approvals"])

_TABLE_READY = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_table(db, db_lock) -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS flow_approvals (
                    id TEXT PRIMARY KEY,
                    repo_key TEXT NOT NULL DEFAULT '',
                    issue_number TEXT NOT NULL DEFAULT '',
                    pr_number TEXT NOT NULL DEFAULT '',
                    flow_run_id TEXT NOT NULL DEFAULT '',
                    step_id TEXT NOT NULL DEFAULT '',
                    scene_id TEXT NOT NULL DEFAULT '',
                    event_seq INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'block',
                    title TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    decision_comment TEXT NOT NULL DEFAULT '',
                    decided_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    decided_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            if get_db_backend() == "sqlite":
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_flow_approvals_repo_status_created "
                    "ON flow_approvals(LOWER(repo_key), status, created_at DESC)"
                )
            db.commit()
        finally:
            c.close()
    _TABLE_READY = True


def _row_to_dict(row) -> dict:
    return {
        "id": str(row[0] or ""),
        "repo_key": str(row[1] or ""),
        "issue_number": str(row[2] or ""),
        "pr_number": str(row[3] or ""),
        "flow_run_id": str(row[4] or ""),
        "step_id": str(row[5] or ""),
        "scene_id": str(row[6] or ""),
        "event_seq": int(row[7] or 0),
        "task_id": str(row[8] or ""),
        "mode": str(row[9] or "block"),
        "title": str(row[10] or ""),
        "summary": str(row[11] or ""),
        "details": str(row[12] or ""),
        "status": str(row[13] or "pending"),
        "decision_comment": str(row[14] or ""),
        "decided_by": str(row[15] or ""),
        "created_at": str(row[16] or ""),
        "decided_at": str(row[17] or ""),
    }


_SELECT_COLS = (
    "id, repo_key, issue_number, pr_number, flow_run_id, step_id, scene_id, "
    "event_seq, task_id, mode, title, summary, details, status, "
    "decision_comment, decided_by, created_at, decided_at"
)


def _repo_candidates_cf(repo_key: str) -> set[str]:
    if not (repo_key or "").strip():
        return set()
    try:
        from src.kernel.repo_key import repo_key_candidates, repo_key_casefold, to_repo_key
        rk = to_repo_key(repo_key.strip())
        return {repo_key_casefold(c) for c in repo_key_candidates(rk) if c}
    except Exception:
        return {repo_key.strip().lower()}


def _same_repo(a: str, b: str) -> bool:
    ca = _repo_candidates_cf(a)
    cb = _repo_candidates_cf(b)
    return bool(ca and cb and (ca & cb))


def _require_approval_repo_access(user: dict, repo_key: str) -> None:
    """校验调用方是否有权操作目标仓库的审批记录。"""
    rk = (repo_key or "").strip()
    if not rk:
        raise HTTPException(status_code=400, detail="repo_key is required")
    auth_type = str(user.get("auth_type") or "jwt").strip().lower()
    if auth_type == "session_token":
        token_repo = str(user.get("repo_key") or "").strip()
        if not token_repo or not _same_repo(token_repo, rk):
            raise HTTPException(status_code=403, detail="No permission to access this repository approval")
        return
    check_repo_access(user, rk)


def _visible_repo_keys_for_user(user: dict) -> list[str]:
    """返回当前调用方可见的仓库键集合（含多前缀候选以便精确匹配存储值）。"""
    auth_type = str(user.get("auth_type") or "jwt").strip().lower()
    if auth_type == "session_token":
        token_repo = str(user.get("repo_key") or "").strip()
        return sorted(_repo_candidates_cf(token_repo)) if token_repo else []
    uid = str(user.get("id") or "").strip()
    if not uid:
        return []
    try:
        from src.domains.mgmt import public as mgmt_public
        repos = mgmt_public.get_managed_repos(uid) or []
    except Exception:
        try:
            from src.domains.mgmt.user import db as user_db
            repos = user_db.get_managed_repos(uid) or []
        except Exception:
            repos = []
    out: set[str] = set()
    for r in repos:
        rk = str((r or {}).get("repo_key") or "").strip()
        if rk:
            out.add(rk)
            out.update(_repo_candidates_cf(rk))
    return sorted(out)


def _actor_from_user(user: dict) -> str:
    return (
        str(user.get("username") or user.get("display_name") or user.get("id") or "").strip()
        or "authenticated-user"
    )


@router.post("")
def create_approval(
    body: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    title = str((body or {}).get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")

    auth_type = str(user.get("auth_type") or "jwt").strip().lower()
    rk = str((body or {}).get("repo_key") or "").strip()
    if not rk and auth_type == "session_token":
        rk = str(user.get("repo_key") or "").strip()
    _require_approval_repo_access(user, rk)

    mode = str((body or {}).get("mode") or "block").strip().lower()
    if mode not in ("block", "pause"):
        mode = "block"

    apr_id = f"apr_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    record = {
        "id": apr_id,
        "repo_key": rk,
        "issue_number": str((body or {}).get("issue_number") or "").lstrip("#").strip(),
        "pr_number": str((body or {}).get("pr_number") or "").lstrip("#").strip(),
        "flow_run_id": str((body or {}).get("flow_run_id") or "").strip(),
        "step_id": str((body or {}).get("step_id") or "").strip(),
        "scene_id": str((body or {}).get("scene_id") or "").strip(),
        "event_seq": int((body or {}).get("event_seq") or 0),
        "task_id": str((body or {}).get("task_id") or "").strip(),
        "mode": mode,
        "title": title[:500],
        "summary": str((body or {}).get("summary") or "")[:4000],
        "details": str((body or {}).get("details") or "")[:20000],
        "status": "pending",
        "decision_comment": "",
        "decided_by": "",
        "created_at": now,
        "decided_at": "",
    }

    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                f"INSERT INTO flow_approvals ({_SELECT_COLS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["id"], record["repo_key"], record["issue_number"], record["pr_number"],
                    record["flow_run_id"], record["step_id"], record["scene_id"],
                    record["event_seq"], record["task_id"], record["mode"],
                    record["title"], record["summary"], record["details"], record["status"],
                    record["decision_comment"], record["decided_by"],
                    record["created_at"], record["decided_at"],
                ),
            )
            db.commit()
        finally:
            c.close()

    if record["repo_key"] and record["issue_number"]:
        from src.domains.runtime.pipeline.flow_orchestrator import sync_issue_status_from_flow
        sync_issue_status_from_flow(
            record["repo_key"],
            record["issue_number"],
            status="awaiting_input",
            stage="等待人工批准",
            source_tag="[approvals]",
        )

    return {"ok": True, "approval_id": apr_id, "approval": record}


@router.get("")
def list_approvals(
    repo_key: str = Query(default="", description="Optional repo_key filter"),
    status: str = Query(default="pending", description="pending | approved | rejected | all"),
    limit: int = Query(default=50, ge=1, le=200),
    user: dict = Depends(get_current_user_or_api_key),
):
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    rk = (repo_key or "").strip()
    st = (status or "pending").strip().lower()

    where: list[str] = []
    params: list = []
    cnt_where_parts: list[str] = ["status = 'pending'"]
    cnt_params: list = []

    if rk:
        _require_approval_repo_access(user, rk)
        cands = sorted(_repo_candidates_cf(rk))
        ph = ",".join("?" * len(cands))
        where.append(f"LOWER(repo_key) IN ({ph})")
        params.extend(cands)
        cnt_where_parts.append(f"LOWER(repo_key) IN ({ph})")
        cnt_params.extend(cands)
    else:
        visible_repos = _visible_repo_keys_for_user(user)
        if not visible_repos:
            return {"ok": True, "pending_count": 0, "approvals": []}
        lower_repos = sorted({r.lower() for r in visible_repos if r})
        ph = ",".join("?" * len(lower_repos))
        where.append(f"LOWER(repo_key) IN ({ph})")
        params.extend(lower_repos)
        cnt_where_parts.append(f"LOWER(repo_key) IN ({ph})")
        cnt_params.extend(lower_repos)

    if st in ("pending", "approved", "rejected"):
        where.append("status = ?")
        params.append(st)

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    cnt_where_sql = " WHERE " + " AND ".join(cnt_where_parts)

    with db_lock:
        c = db.cursor()
        try:
            c.execute(f"SELECT COUNT(*) FROM flow_approvals{cnt_where_sql}", tuple(cnt_params))
            pending_count = int((c.fetchone() or [0])[0] or 0)
            c.execute(
                f"SELECT {_SELECT_COLS} FROM flow_approvals{where_sql} "
                "ORDER BY created_at DESC LIMIT ?",
                tuple(params + [limit]),
            )
            rows = c.fetchall() or []
        finally:
            c.close()

    return {
        "ok": True,
        "pending_count": pending_count,
        "approvals": [_row_to_dict(r) for r in rows],
    }


@router.get("/{approval_id}")
def get_approval(
    approval_id: str,
    user: dict = Depends(get_current_user_or_api_key),
):
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    with db_lock:
        c = db.cursor()
        try:
            c.execute(f"SELECT {_SELECT_COLS} FROM flow_approvals WHERE id = ?", (approval_id,))
            row = c.fetchone()
        finally:
            c.close()
    if not row:
        raise HTTPException(status_code=404, detail="approval not found")
    item = _row_to_dict(row)
    _require_approval_repo_access(user, item["repo_key"])
    return {"ok": True, "approval": item}


@router.post("/{approval_id}/decide")
def decide_approval(
    approval_id: str,
    body: dict = Body(...),
    user: dict = Depends(require_no_session_token),
):
    decision = str((body or {}).get("decision") or "").strip().lower()
    if decision not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail="decision must be 'approved' or 'rejected'")
    comment = str((body or {}).get("comment") or "").strip()[:4000]
    actor = _actor_from_user(user)

    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    now = _now_iso()
    with db_lock:
        c = db.cursor()
        try:
            c.execute(f"SELECT {_SELECT_COLS} FROM flow_approvals WHERE id = ?", (approval_id,))
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="approval not found")
            cur = _row_to_dict(row)
            _require_approval_repo_access(user, cur["repo_key"])
            if cur["status"] != "pending":
                raise HTTPException(
                    status_code=409,
                    detail={"message": "approval already decided", "status": cur["status"]},
                )
            c.execute(
                "UPDATE flow_approvals SET status = ?, decision_comment = ?, decided_by = ?, decided_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (decision, comment, actor, now, approval_id),
            )
            if not c.rowcount or c.rowcount != 1:
                db.rollback()
                raise HTTPException(status_code=409, detail="approval already decided concurrently")
            db.commit()
            cur["status"] = decision
            cur["decision_comment"] = comment
            cur["decided_by"] = actor
            cur["decided_at"] = now
        finally:
            c.close()

    resumed = None
    if decision != "approved" and cur.get("flow_run_id"):
        try:
            from src.domains.runtime.pipeline.flow_orchestrator import mark_flow_run_stopped
            mark_flow_run_stopped(
                cur["flow_run_id"],
                actor=actor,
                repo_key=cur["repo_key"],
                root_seq=int(cur.get("event_seq") or 0),
            )
        except Exception as _ms_exc:
            log.warning(f"approvals: mark_flow_run_stopped failed for {approval_id}: {_ms_exc}")
    if cur["repo_key"] and cur["issue_number"]:
        from src.domains.runtime.pipeline.flow_orchestrator import sync_issue_status_from_flow
        sync_issue_status_from_flow(
            cur["repo_key"],
            cur["issue_number"],
            status="processing" if decision == "approved" else "stopped",
            stage="审批已通过" if decision == "approved" else "审批已拒绝",
            completed_reason="" if decision == "approved" else "approval_rejected",
            source_tag="[approvals]",
        )
    if cur["mode"] == "pause" and decision == "approved" and cur["repo_key"] and cur["scene_id"] and cur["step_id"]:
        try:
            from src.domains.runtime.pipeline.flow_orchestrator import resume_flow_from_step
            resumed = resume_flow_from_step(
                cur["repo_key"],
                cur["scene_id"],
                cur["step_id"],
                issue_id=f"#{cur['issue_number']}" if cur["issue_number"] else "",
                issue_num=cur["issue_number"],
                pr_num=cur["pr_number"],
                title=cur["title"],
                actor=actor,
                ref_seq=cur["event_seq"],
                repository=cur["repo_key"],
                flow_run_id=cur["flow_run_id"],
            )
        except Exception as exc:
            log.warning(f"approvals: resume_flow_from_step failed for {approval_id}: {exc}")

    return {"ok": True, "approval": cur, "resumed": resumed}
