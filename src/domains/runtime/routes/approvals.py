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
from fastapi import APIRouter, Body, HTTPException, Query, Request

from src.kernel.config import log

router = APIRouter(prefix="/api/approvals", tags=["approvals"])

_TABLE_READY = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _ensure_table(db, db_lock) -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    with db_lock:
        c = db.cursor()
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
        db.commit()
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


def _resolve_actor(request: Request, body_actor: str = "") -> str:
    if body_actor:
        return body_actor
    try:
        from src.api.deps import get_optional_user
        user = get_optional_user(request)
        if isinstance(user, dict):
            return str(user.get("username") or user.get("display_name") or user.get("id") or "").strip()
    except Exception:
        pass
    return "user"


@router.post("")
def create_approval(body: dict = Body(...)):
    title = str((body or {}).get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")

    mode = str((body or {}).get("mode") or "block").strip().lower()
    if mode not in ("block", "pause"):
        mode = "block"

    apr_id = f"apr_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    record = {
        "id": apr_id,
        "repo_key": str((body or {}).get("repo_key") or "").strip(),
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
):
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    rk = (repo_key or "").strip()
    st = (status or "pending").strip().lower()

    where: list[str] = []
    params: list = []
    if rk:
        where.append("repo_key = ?")
        params.append(rk)
    if st in ("pending", "approved", "rejected"):
        where.append("status = ?")
        params.append(st)

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    cnt_where = " WHERE status = 'pending'" + (" AND repo_key = ?" if rk else "")
    cnt_params = [rk] if rk else []

    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT COUNT(*) FROM flow_approvals{cnt_where}", tuple(cnt_params))
        pending_count = int((c.fetchone() or [0])[0] or 0)
        c.execute(
            f"SELECT {_SELECT_COLS} FROM flow_approvals{where_sql} "
            "ORDER BY created_at DESC LIMIT ?",
            tuple(params + [limit]),
        )
        rows = c.fetchall() or []

    return {
        "ok": True,
        "pending_count": pending_count,
        "approvals": [_row_to_dict(r) for r in rows],
    }


@router.get("/{approval_id}")
def get_approval(approval_id: str):
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT {_SELECT_COLS} FROM flow_approvals WHERE id = ?", (approval_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="approval not found")
    return {"ok": True, "approval": _row_to_dict(row)}


@router.post("/{approval_id}/decide")
def decide_approval(approval_id: str, request: Request, body: dict = Body(...)):
    decision = str((body or {}).get("decision") or "").strip().lower()
    if decision not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail="decision must be 'approved' or 'rejected'")
    comment = str((body or {}).get("comment") or "").strip()[:4000]
    actor = _resolve_actor(request, str((body or {}).get("actor") or "").strip())

    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    now = _now_iso()
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT {_SELECT_COLS} FROM flow_approvals WHERE id = ?", (approval_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="approval not found")
        cur = _row_to_dict(row)
        if cur["status"] != "pending":
            return {"ok": True, "already_decided": True, "approval": cur}
        c.execute(
            "UPDATE flow_approvals SET status = ?, decision_comment = ?, decided_by = ?, decided_at = ? WHERE id = ?",
            (decision, comment, actor, now, approval_id),
        )
        db.commit()
        cur["status"] = decision
        cur["decision_comment"] = comment
        cur["decided_by"] = actor
        cur["decided_at"] = now

    resumed = None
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
