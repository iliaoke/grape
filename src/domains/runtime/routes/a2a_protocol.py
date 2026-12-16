"""标准 A2A（Agent-to-Agent, JSON-RPC 2.0 + Agent Card）跨仓协议路由与持久化。

遵循 Google A2A 开放协议规范（v0.2.5，向下兼容 v0.1 `tasks/send`）：
- GET  /.well-known/agent.json                                平台级 Agent Card
- GET  /api/a2a/agents/{repo_key:path}/.well-known/agent.json 目标仓库主 AI 的 Agent Card（动态反射 Flow `a2a_message` 触发器）
- POST /api/a2a/rpc                                           标准 A2A JSON-RPC 2.0 统一入口
- POST /api/a2a/agents/{repo_key:path}                        仓库级 A2A JSON-RPC 2.0 入口（自动绑定 target_repo）
- GET  /api/a2a/messages                                      跨仓 A2A 任务审计查询

支持的 JSON-RPC 2.0 方法：
- `message/send` / `tasks/send`：向目标仓库主 AI 发送结构化 A2A 消息并异步触发其 `a2a_message` Flow
- `tasks/get`：查询指定 A2A Task 的实时状态与产出 Artifacts（联动 events 表状态）
- `tasks/cancel`：取消指定 A2A Task 并终止对应 Flow Run
- `agent/card`：通过 RPC 获取指定仓库或平台 Agent Card

内置防护：
- 同账号归属强校验（发/收双向 fail-closed）：仅允许同一用户本人名下的仓库互发与接收 A2A 消息，跨账号或伪造 source_repo 返回 JSON-RPC 错误 `-32003`
- 跳数防死循环：`hop_count = prev_hop + 1 > max_hops`（默认 3，上限 5）返回 JSON-RPC 错误 `-32001`
- 幂等去重：相同 `idempotency_key`（或 `message.messageId`）返回既有 Task，不重复触发 Flow
- 来源/主题过滤：支持目标仓 `a2a_message` 触发器配置 `allowed_source_repos` 与 `topics`
"""
from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.routes.pipeline import _rt_db
from src.kernel.config import log

router = APIRouter(tags=["a2a-protocol"])

A2A_PROTOCOL_VERSION = "0.2.5"
DEFAULT_MAX_HOPS = 3
HARD_MAX_HOPS = 5

_TABLE_READY = False
_A2A_DISPATCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="a2a-dispatch")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_db():
    from src.kernel.session_manager import db_lock
    return _rt_db, db_lock


def _ensure_table(db, db_lock) -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS a2a_protocol_tasks (
                    id TEXT PRIMARY KEY,
                    context_id TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    source_repo TEXT NOT NULL DEFAULT '',
                    target_repo TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    message_json TEXT NOT NULL DEFAULT '{}',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'submitted',
                    status_message TEXT NOT NULL DEFAULT '',
                    hop_count INTEGER NOT NULL DEFAULT 1,
                    max_hops INTEGER NOT NULL DEFAULT 3,
                    source_event_seq INTEGER NOT NULL DEFAULT 0,
                    source_flow_run_id TEXT NOT NULL DEFAULT '',
                    target_scene_id TEXT NOT NULL DEFAULT '',
                    target_flow_run_id TEXT NOT NULL DEFAULT '',
                    triggered_seqs_json TEXT NOT NULL DEFAULT '[]',
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            try:
                c.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_a2a_protocol_tasks_idem "
                    "ON a2a_protocol_tasks(idempotency_key) WHERE idempotency_key != ''"
                )
            except Exception:
                pass
            db.commit()
        finally:
            try:
                c.close()
            except Exception:
                pass
    _TABLE_READY = True


def _jsonrpc_ok(req_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw or "")
    except Exception:
        return default


def _extract_message_text_and_data(message: dict) -> tuple[str, dict]:
    """从标准 A2A Message.parts 提取文本与结构化 DataPart。"""
    texts: list[str] = []
    merged_data: dict[str, Any] = {}
    parts = message.get("parts") if isinstance(message, dict) else []
    if not isinstance(parts, list):
        parts = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        pkind = str(part.get("kind") or part.get("type") or "").strip().lower()
        if pkind == "text" or ("text" in part and pkind != "data"):
            t = str(part.get("text") or "").strip()
            if t:
                texts.append(t)
        elif pkind == "data" or isinstance(part.get("data"), dict):
            d = part.get("data")
            if isinstance(d, dict):
                merged_data.update(d)
    return "\n\n".join(texts).strip(), merged_data


def _norm_uid(value: Any) -> str:
    s = str(value or "").strip()
    return "" if s in ("", "0", "None", "null") else s


def _repo_candidates_cf(repo_key: str) -> set[str]:
    if not (repo_key or "").strip():
        return set()
    try:
        from src.kernel.repo_key import repo_key_candidates, repo_key_casefold, to_repo_key
        rk = to_repo_key(repo_key.strip())
        return {repo_key_casefold(c) for c in repo_key_candidates(rk) if c}
    except Exception:
        return {repo_key.strip().lower()}


def _same_repo_key(a: str, b: str) -> bool:
    ca = _repo_candidates_cf(a)
    cb = _repo_candidates_cf(b)
    return bool(ca and cb and (ca & cb))


def _resolve_repo_owner_uids(repo_key: str) -> set[str]:
    """解析仓库的归属用户 ID 集合（fail-closed，用于本人仓库校验）。

    合并三个权威来源：
    1. managed_repos.host_user_id（路径 B 托管用户）
    2. repo_owner_uid(repo_key)（仓库 owner 名称映射的 Grape 账号）
    3. user_repos 中 is_admin=1 或 role in ('owner','admin') 的 user_id
    """
    owners: set[str] = set()
    cands = sorted(_repo_candidates_cf(repo_key))
    if not cands:
        return owners

    # 1) repo_owner_uid (owner username -> grape_accounts.id)
    try:
        from src.api.scene_skill_scope import repo_owner_uid
        uid = _norm_uid(repo_owner_uid(repo_key))
        if uid:
            owners.add(uid)
    except Exception as exc:
        log.debug(f"A2A repo_owner_uid lookup failed repo={repo_key}: {exc}")

    # 2) managed_repos.host_user_id & 3) user_repos (owner/admin) via mgmt public contract
    try:
        from src.domains.mgmt import public as mgmt_public
        owners.update(mgmt_public.resolve_repo_owner_uids(cands))
    except Exception as exc:
        log.warning(f"A2A owner resolution failed repo={repo_key}: {exc}")

    return owners


def _same_managed_repo_owner_name(source_repo: str, target_repo: str) -> bool:
    """兜底：当双仓均无 Grape user_id（纯 Bot 托管场景）时，要求两仓均在 managed_repos 且 repo_owner 相同。"""
    src_cands = sorted(_repo_candidates_cf(source_repo))
    tgt_cands = sorted(_repo_candidates_cf(target_repo))
    if not src_cands or not tgt_cands:
        return False
    try:
        from src.domains.mgmt import public as mgmt_public
        return mgmt_public.same_managed_repo_owner_name(src_cands, tgt_cands)
    except Exception as exc:
        log.debug(f"A2A managed_repos owner-name check failed: {exc}")
        return False


def _user_owns_repo(user: dict | None, repo_key: str) -> bool:
    """判断当前已认证调用方是否拥有指定仓库（仅本人名下仓库返回 True）。"""
    if not isinstance(user, dict) or not (repo_key or "").strip():
        return False
    uid = _norm_uid(user.get("id"))
    auth_type = str(user.get("auth_type") or "jwt").strip().lower()
    target_owners = _resolve_repo_owner_uids(repo_key)

    if uid:
        return uid in target_owners

    if auth_type == "session_token":
        token_repo = str(user.get("repo_key") or "").strip()
        if not token_repo:
            return False
        if _same_repo_key(token_repo, repo_key):
            return True
        src_owners = _resolve_repo_owner_uids(token_repo)
        if src_owners and target_owners:
            return bool(src_owners & target_owners)
        if not src_owners and not target_owners:
            return _same_managed_repo_owner_name(token_repo, repo_key)
    return False


def _authorize_a2a_pair(user: dict | None, source_repo: str, target_repo: str) -> tuple[bool, str, str]:
    """发/收双向归属强校验：仅允许同一用户本人名下仓库互发与接收 A2A 消息。

    返回 `(ok, canonical_source_repo, deny_reason)`。
    """
    if not isinstance(user, dict):
        return False, source_repo, "未认证请求：跨仓 A2A 需要有效用户或会话凭据"

    auth_type = str(user.get("auth_type") or "jwt").strip().lower()
    uid = _norm_uid(user.get("id"))
    token_repo = str(user.get("repo_key") or "").strip()
    effective_source = (source_repo or "").strip()

    # session_token / takeover 强绑定来源仓库，禁止伪造 source_repo
    if auth_type in ("session_token", "takeover"):
        if not token_repo:
            return False, effective_source, "会话凭据缺少绑定的来源仓库"
        if effective_source and not _same_repo_key(effective_source, token_repo):
            return (
                False,
                effective_source,
                f"来源仓库越权：当前会话凭据仅绑定 {token_repo}，禁止伪造 source_repo={effective_source}",
            )
        effective_source = token_repo

    if not effective_source:
        return False, "", "必须提供有效的 source_repo（仅允许本人名下仓库之间互发与接收 A2A 消息）"
    if not (target_repo or "").strip():
        return False, effective_source, "必须提供有效的 target_repo"

    src_owners = _resolve_repo_owner_uids(effective_source)
    tgt_owners = _resolve_repo_owner_uids(target_repo)

    if uid:
        if uid not in src_owners:
            return False, effective_source, f"无权代表来源仓库 {effective_source} 发送 A2A 消息（仅允许本人名下仓库）"
        if uid not in tgt_owners:
            return False, effective_source, f"无权向目标仓库 {target_repo} 发送 A2A 消息（仅允许本人名下仓库接收）"
        return True, effective_source, ""

    # 无 user_id 的 webhook session_token：要求双仓归属同一拥有者
    if src_owners and tgt_owners:
        if src_owners & tgt_owners:
            return True, effective_source, ""
        return (
            False,
            effective_source,
            f"跨账号仓库禁止 A2A 通信：{effective_source} 与 {target_repo} 不属于同一拥有者",
        )
    if not src_owners and not tgt_owners and _same_managed_repo_owner_name(effective_source, target_repo):
        return True, effective_source, ""
    return (
        False,
        effective_source,
        f"无法确认来源仓库 {effective_source} 与目标仓库 {target_repo} 属于同一拥有者，已拒绝投递",
    )


def _trigger_matches(node: dict, source_repo: str, topic: str) -> bool:
    """检查目标仓库的 a2a_message 触发器节点是否匹配来源仓库与主题过滤条件。"""
    allowed = node.get("allowed_source_repos")
    if isinstance(allowed, list):
        clean_allowed = [str(x).strip() for x in allowed if str(x).strip()]
        if clean_allowed and "*" not in clean_allowed:
            if not source_repo or not any(_same_repo_key(source_repo, a) for a in clean_allowed):
                return False
    topics = node.get("topics")
    if isinstance(topics, list):
        clean_topics = [str(x).strip() for x in topics if str(x).strip()]
        if clean_topics and "*" not in clean_topics:
            if not topic or topic not in clean_topics:
                return False
    return True


def _build_agent_card(base_url: str, repo_key: str = "") -> dict:
    """构造标准 A2A Agent Card（v0.2.5）。"""
    base = base_url.rstrip("/")
    skills: list[dict[str, Any]] = []
    if repo_key:
        try:
            from src.domains.runtime.pipeline.flow_orchestrator import (
                find_active_repo_flow_scene,
                resolve_downstream_steps,
            )
            scene_id, fg = find_active_repo_flow_scene(repo_key, "a2a_message")
            if scene_id and fg:
                for n in fg.get("nodes") or []:
                    if n.get("kind") == "trigger" and n.get("event_type") == "a2a_message":
                        topics = n.get("topics") if isinstance(n.get("topics"), list) else []
                        downstream = resolve_downstream_steps(fg, str(n.get("id") or ""))
                        step_names = [str((d.get("step") or {}).get("label") or "") for d in downstream]
                        skills.append({
                            "id": str(n.get("id") or "a2a_message"),
                            "name": str(n.get("label") or "跨仓 A2A 消息监听"),
                            "description": (
                                f"触发场景 {scene_id}，下游步骤: {', '.join(s for s in step_names if s) or '主 AI 处理'}"
                            ),
                            "tags": ["a2a", "cross-repo"] + [str(t) for t in topics if t],
                            "inputModes": ["text/plain", "application/json"],
                            "outputModes": ["text/plain", "application/json"],
                        })
        except Exception as exc:
            log.warning(f"A2A agent card build failed for {repo_key}: {exc}")

        return {
            "name": f"Grape Main AI ({repo_key})",
            "description": f"仓库 {repo_key} 的项目主 AI（支持标准 A2A 跨仓协作触发 Flow）",
            "url": f"{base}/api/a2a/agents/{repo_key}",
            "version": "1.0.0",
            "protocolVersion": A2A_PROTOCOL_VERSION,
            "capabilities": {
                "streaming": False,
                "pushNotifications": False,
                "stateTransitionHistory": True,
            },
            "defaultInputModes": ["text/plain", "application/json"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": skills,
            "metadata": {"repo_key": repo_key, "accepts_a2a_message": bool(skills)},
        }

    return {
        "name": "Grape A2A Hub",
        "description": "Grape 跨仓库主 AI 标准 A2A（Agent-to-Agent）协议网关",
        "url": f"{base}/api/a2a/rpc",
        "version": "1.0.0",
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [
            {
                "id": "cross-repo-flow-dispatch",
                "name": "跨仓库主 AI 协作调度",
                "description": "通过标准 A2A message/send 将结构化消息投递给目标仓库主 AI 并触发其 Flow",
                "tags": ["a2a", "cross-repo", "flow"],
                "inputModes": ["text/plain", "application/json"],
                "outputModes": ["text/plain", "application/json"],
            }
        ],
    }


def _row_to_a2a_task(row, *, sync_live: bool = False) -> dict:
    """将数据库行转换为标准 A2A Task 对象。"""
    task_id = str(row[0] or "")
    context_id = str(row[1] or "")
    source_repo = str(row[3] or "")
    target_repo = str(row[4] or "")
    topic = str(row[5] or "")
    summary = str(row[6] or "")
    status = str(row[9] or "submitted")
    status_msg = str(row[10] or "")
    hop_count = int(row[11] or 1)
    max_hops = int(row[12] or DEFAULT_MAX_HOPS)
    source_event_seq = int(row[13] or 0)
    source_flow_run_id = str(row[14] or "")
    target_scene_id = str(row[15] or "")
    target_flow_run_id = str(row[16] or "")
    triggered_seqs = _safe_json_loads(row[17], [])
    artifacts = _safe_json_loads(row[18], [])
    created_at = str(row[19] or "")
    updated_at = str(row[20] or "")

    # 实时联动目标仓库事件状态
    if sync_live and triggered_seqs and status in ("submitted", "working"):
        try:
            from src.api.event_store import find_event_by_seq
            states = []
            live_artifacts = []
            for seq in triggered_seqs:
                ev = find_event_by_seq(target_repo, int(seq))
                if not ev:
                    continue
                st = str(ev.get("status") or "").lower()
                states.append(st)
                if st in ("completed", "done"):
                    ev_pl = _safe_json_loads(ev.get("payload"), {})
                    step_label = str(ev_pl.get("flow_step_label") or ev_pl.get("flow_step_id") or f"event#{seq}")
                    res_text = str(ev.get("result") or ev.get("summary") or "").strip()
                    if res_text:
                        live_artifacts.append({
                            "artifactId": f"art_{seq}",
                            "name": step_label,
                            "parts": [{"kind": "text", "text": res_text[:4000]}],
                            "metadata": {"event_seq": int(seq)},
                        })
            if states:
                if any(s in ("running", "queued", "pending", "processing") for s in states):
                    status = "working"
                elif all(s in ("completed", "done") for s in states):
                    status = "completed"
                    status_msg = "目标仓库 Flow 已执行完成"
                elif any(s == "cancelled" for s in states):
                    status = "canceled"
                    status_msg = "目标仓库 Flow 已取消"
                elif any(s in ("failed", "error") for s in states):
                    status = "failed"
                    status_msg = "目标仓库 Flow 执行失败"
                if live_artifacts:
                    artifacts = live_artifacts
                db, db_lock = _get_db()
                with db_lock:
                    c = db.cursor()
                    try:
                        c.execute(
                            "UPDATE a2a_protocol_tasks SET status=?, status_message=?, artifacts_json=?, updated_at=? WHERE id=?",
                            (status, status_msg, json.dumps(artifacts, ensure_ascii=False), _now_iso(), task_id),
                        )
                        db.commit()
                    finally:
                        try:
                            c.close()
                        except Exception:
                            pass
        except Exception as exc:
            log.warning(f"A2A tasks/get live sync failed task_id={task_id}: {exc}")

    return {
        "kind": "task",
        "id": task_id,
        "contextId": context_id,
        "status": {
            "state": status,
            "timestamp": updated_at or created_at,
            "message": {
                "kind": "message",
                "role": "agent",
                "parts": [{"kind": "text", "text": status_msg or summary or status}],
            },
        },
        "artifacts": artifacts if isinstance(artifacts, list) else [],
        "metadata": {
            "source_repo": source_repo,
            "target_repo": target_repo,
            "topic": topic,
            "summary": summary,
            "hop_count": hop_count,
            "max_hops": max_hops,
            "source_event_seq": source_event_seq,
            "source_flow_run_id": source_flow_run_id,
            "target_scene_id": target_scene_id,
            "target_flow_run_id": target_flow_run_id,
            "triggered_seqs": triggered_seqs if isinstance(triggered_seqs, list) else [],
            "created_at": created_at,
        },
    }


_SELECT_TASK_COLS = (
    "id, context_id, idempotency_key, source_repo, target_repo, topic, summary, "
    "message_json, payload_json, status, status_message, hop_count, max_hops, "
    "source_event_seq, source_flow_run_id, target_scene_id, target_flow_run_id, "
    "triggered_seqs_json, artifacts_json, created_at, updated_at"
)


def _dispatch_target_flow_async(
    *,
    task_id: str,
    context_id: str,
    source_repo: str,
    target_repo: str,
    topic: str,
    summary: str,
    message_text: str,
    structured_payload: dict,
    hop_count: int,
    source_event_seq: int,
    source_flow_run_id: str,
    scene_id: str,
    flow_graph: dict,
    matched_targets: list[dict],
) -> tuple[str, list[int]]:
    """为目标仓库创建 Flow Run 事件并异步派发主 AI 节点。"""
    from src.api.event_store import append_event
    from src.domains.runtime.pipeline.flow_orchestrator import (
        build_direct_flow_context,
        describe_downstream_candidates,
    )

    flow_run_id = f"run_{uuid.uuid4().hex[:10]}"
    scene_name = ""
    try:
        from src.domains.runtime.scene_name_resolve import resolve_scene_name
        scene_name, _ = resolve_scene_name(scene_id, repo_key=target_repo)
    except Exception:
        scene_name = scene_id

    a2a_snapshot = {
        "task_id": task_id,
        "correlation_id": context_id,
        "source_repo": source_repo,
        "target_repo": target_repo,
        "topic": topic,
        "summary": summary,
        "message": message_text[:4000],
        "payload": structured_payload,
        "hop_count": hop_count,
        "source_event_seq": source_event_seq,
        "source_flow_run_id": source_flow_run_id,
    }
    title = summary or f"[A2A] {topic or '跨仓协作'} ← {source_repo or 'external'}"
    body = message_text or (json.dumps(structured_payload, ensure_ascii=False, indent=2) if structured_payload else summary)

    triggered_seqs: list[int] = []
    dispatch_jobs: list[tuple[int, dict]] = []

    for item in matched_targets:
        dst_step = item.get("step") or {}
        dst_edge = item.get("edge") or {}
        dst_id = str(dst_step.get("id") or "")
        if not dst_id:
            continue
        dst_label = str(dst_step.get("label") or "项目主 Agent")
        d_ctx = build_direct_flow_context(
            repo_key=target_repo,
            issue_number=0,
            target_step=dst_step,
            incoming_edge=dst_edge,
            event_snapshot={
                "event_type": "a2a_message",
                "repo": target_repo,
                "title": title,
                "body": body[:4000],
                "a2a": a2a_snapshot,
            },
            flow_run_id=flow_run_id,
            flow_graph=flow_graph,
        )
        dst_cands = describe_downstream_candidates(flow_graph, dst_id)
        dst_has_decide = any(c.get("route_mode") == "agent_decide" for c in dst_cands if isinstance(c, dict))
        d_ctx["downstream_candidates"] = dst_cands

        ev_payload = {
            "issue_number": "",
            "pr_number": "",
            "title": title,
            "scene_id": scene_id,
            "flow_run_id": flow_run_id,
            "flow_step_id": dst_id,
            "flow_step_label": dst_label,
            "flow_skills": list(dst_step.get("skills") or []),
            "flow_capabilities": list(dst_step.get("capabilities") or []),
            "flow_routing_mode": "agent_decide" if dst_has_decide else "auto",
            "trigger_event": "a2a_message",
            "flow_graph_snapshot": flow_graph,
            "scene_name_snapshot": scene_name or scene_id,
            "a2a_task_id": task_id,
            "a2a_correlation_id": context_id,
            "a2a_source_repo": source_repo,
            "a2a_topic": topic,
            "a2a_hop_count": hop_count,
            "a2a_source_event_seq": source_event_seq,
            "a2a_source_flow_run_id": source_flow_run_id,
            "a2a_payload": structured_payload,
        }
        seq = append_event(
            repo_key=target_repo,
            event_type="a2a_message",
            title=title,
            issue_id="",
            source="a2a",
            agent_type="coding",
            actor=source_repo or "a2a-agent",
            summary=f"跨仓 A2A 触发: {source_repo or 'external'} ({topic or 'general'}) → {dst_label}",
            payload=ev_payload,
            status="running",
            idempotency_key=f"a2a:{task_id}:{dst_id}"[:128],
        )
        triggered_seqs.append(int(seq))
        fan_evt = {
            "type": "a2a_message",
            "repository": target_repo,
            "account": "",
            "issue_id": "",
            "issue_number": "",
            "scene_id": scene_id,
            "flow_step_id": dst_id,
            "_flow_driven": True,
            "_flow_context": d_ctx,
            "payload": ev_payload,
        }
        dispatch_jobs.append((int(seq), fan_evt))

    def _bg_dispatch() -> None:
        try:
            from src.api.a2a_dispatch import run_a2a_dispatch
            for seq_num, f_evt in dispatch_jobs:
                try:
                    run_a2a_dispatch(
                        repo_key=target_repo,
                        seq=seq_num,
                        agent_name="coding",
                        evt=f_evt,
                        repository=target_repo,
                    )
                except Exception as exc:
                    log.warning(f"A2A cross-repo dispatch failed repo={target_repo} seq={seq_num}: {exc}")
        except Exception as exc:
            log.warning(f"A2A background dispatcher error task_id={task_id}: {exc}")

    if triggered_seqs:
        try:
            from src.domains.runtime.pipeline.flow_orchestrator import record_flow_run_meta
            record_flow_run_meta(
                flow_run_id,
                repo_key=target_repo,
                root_seq=int(triggered_seqs[0]),
                scene_id=scene_id,
                scene_name=scene_name or scene_id,
                status="running",
                flow_graph=flow_graph,
            )
        except Exception:
            pass

    if dispatch_jobs:
        _A2A_DISPATCH_POOL.submit(_bg_dispatch)

    return flow_run_id, triggered_seqs


def _handle_message_send(req_id: Any, params: dict, *, user: dict, path_target_repo: str = "") -> dict:
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)

    meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
    message = params.get("message") if isinstance(params.get("message"), dict) else {}
    msg_meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    merged_meta = {**msg_meta, **meta}

    target_repo = str(path_target_repo or merged_meta.get("target_repo") or params.get("target_repo") or "").strip()
    if not target_repo:
        return _jsonrpc_error(req_id, -32602, "Invalid params: metadata.target_repo is required")

    raw_source_repo = str(merged_meta.get("source_repo") or "").strip()
    allowed_own, source_repo, deny_reason = _authorize_a2a_pair(user, raw_source_repo, target_repo)
    if not allowed_own:
        return _jsonrpc_error(
            req_id,
            -32003,
            deny_reason,
            {
                "code": "A2A_OWNERSHIP_DENIED",
                "source_repo": source_repo or raw_source_repo,
                "target_repo": target_repo,
            },
        )

    topic = str(merged_meta.get("topic") or merged_meta.get("intent") or "general").strip()
    message_text, data_part = _extract_message_text_and_data(message)
    summary = str(merged_meta.get("summary") or (message_text.splitlines()[0][:160] if message_text else "") or topic).strip()

    extra_payload = merged_meta.get("payload") if isinstance(merged_meta.get("payload"), dict) else {}
    structured_payload = {**extra_payload, **data_part}

    try:
        prev_hop = int(merged_meta.get("hop_count") or 0)
    except Exception:
        prev_hop = 0
    try:
        max_hops = min(HARD_MAX_HOPS, max(1, int(merged_meta.get("max_hops") or DEFAULT_MAX_HOPS)))
    except Exception:
        max_hops = DEFAULT_MAX_HOPS
    hop_count = prev_hop + 1

    if hop_count > max_hops:
        return _jsonrpc_error(
            req_id,
            -32001,
            f"A2A loop guard triggered: hop_count={hop_count} exceeds max_hops={max_hops}",
            {"code": "A2A_MAX_HOPS_EXCEEDED", "hop_count": hop_count, "max_hops": max_hops},
        )
    if source_repo and _same_repo_key(source_repo, target_repo) and hop_count >= 2:
        return _jsonrpc_error(
            req_id,
            -32001,
            f"A2A self-loop guard triggered: source_repo == target_repo ({target_repo}) at hop {hop_count}",
            {"code": "A2A_SELF_LOOP", "repo_key": target_repo, "hop_count": hop_count},
        )

    context_id = str(
        params.get("contextId")
        or merged_meta.get("correlation_id")
        or f"corr_{uuid.uuid4().hex[:12]}"
    ).strip()
    idempotency_key = str(
        merged_meta.get("idempotency_key")
        or message.get("messageId")
        or ""
    ).strip()[:128]

    task_id = str(params.get("id") or f"a2a_{uuid.uuid4().hex[:14]}").strip()
    try:
        source_event_seq = int(merged_meta.get("source_event_seq") or 0)
    except Exception:
        source_event_seq = 0
    source_flow_run_id = str(merged_meta.get("source_flow_run_id") or "").strip()

    now = _now_iso()
    # 原子占位防并发 TOCTOU：先持锁检查并 INSERT 占位行，再执行目标仓异步派发
    with db_lock:
        c = db.cursor()
        try:
            if idempotency_key:
                existing = c.execute(
                    f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks WHERE idempotency_key=? LIMIT 1",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    return _jsonrpc_ok(req_id, _row_to_a2a_task(existing, sync_live=True))
            try:
                c.execute(
                    """
                    INSERT INTO a2a_protocol_tasks (
                        id, context_id, idempotency_key, source_repo, target_repo, topic, summary,
                        message_json, payload_json, status, status_message, hop_count, max_hops,
                        source_event_seq, source_flow_run_id, target_scene_id, target_flow_run_id,
                        triggered_seqs_json, artifacts_json, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        task_id,
                        context_id,
                        idempotency_key,
                        source_repo,
                        target_repo,
                        topic,
                        summary,
                        json.dumps(message, ensure_ascii=False),
                        json.dumps(structured_payload, ensure_ascii=False),
                        "submitted",
                        "正在匹配目标仓库 A2A 监听流程",
                        hop_count,
                        max_hops,
                        source_event_seq,
                        source_flow_run_id,
                        "",
                        "",
                        "[]",
                        "[]",
                        now,
                        now,
                    ),
                )
                db.commit()
            except Exception as ins_exc:
                err_s = str(ins_exc).lower()
                if idempotency_key and ("unique" in err_s or "duplicate" in err_s or "1062" in err_s):
                    existing = c.execute(
                        f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks WHERE idempotency_key=? LIMIT 1",
                        (idempotency_key,),
                    ).fetchone()
                    if existing:
                        return _jsonrpc_ok(req_id, _row_to_a2a_task(existing, sync_live=True))
                raise
        finally:
            try:
                c.close()
            except Exception:
                pass

    # 查找目标仓库匹配的 a2a_message Flow 场景与触发器节点
    from src.domains.runtime.pipeline.flow_orchestrator import (
        find_active_repo_flow_scene,
        normalize_flow_graph,
        resolve_downstream_steps,
    )

    scene_id, fg = find_active_repo_flow_scene(target_repo, "a2a_message")
    matched_targets: list[dict] = []
    if scene_id and fg:
        fg = normalize_flow_graph(fg)
        seen_steps: set[str] = set()
        for node in fg.get("nodes") or []:
            if node.get("kind") != "trigger" or node.get("event_type") != "a2a_message":
                continue
            if not _trigger_matches(node, source_repo, topic):
                continue
            for item in resolve_downstream_steps(fg, str(node.get("id") or "")):
                sid = str((item.get("step") or {}).get("id") or "")
                if sid and sid not in seen_steps:
                    seen_steps.add(sid)
                    matched_targets.append(item)

    if not matched_targets:
        status = "rejected"
        status_msg = f"目标仓库 {target_repo} 未配置匹配 topic={topic} / source={source_repo or '*'} 的跨仓 A2A 监听流程"
        flow_run_id = ""
        triggered_seqs: list[int] = []
    else:
        flow_run_id, triggered_seqs = _dispatch_target_flow_async(
            task_id=task_id,
            context_id=context_id,
            source_repo=source_repo,
            target_repo=target_repo,
            topic=topic,
            summary=summary,
            message_text=message_text,
            structured_payload=structured_payload,
            hop_count=hop_count,
            source_event_seq=source_event_seq,
            source_flow_run_id=source_flow_run_id,
            scene_id=scene_id,
            flow_graph=fg,
            matched_targets=matched_targets,
        )
        status = "submitted"
        status_msg = f"已触发目标仓库 {target_repo} 场景 {scene_id}（{len(triggered_seqs)} 个入口节点）"

    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "UPDATE a2a_protocol_tasks SET status=?, status_message=?, target_scene_id=?, "
                "target_flow_run_id=?, triggered_seqs_json=?, updated_at=? WHERE id=?",
                (
                    status,
                    status_msg,
                    scene_id or "",
                    flow_run_id,
                    json.dumps(triggered_seqs, ensure_ascii=False),
                    _now_iso(),
                    task_id,
                ),
            )
            db.commit()
            row = c.execute(f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            try:
                c.close()
            except Exception:
                pass

    return _jsonrpc_ok(req_id, _row_to_a2a_task(row, sync_live=False))


def _handle_tasks_get(req_id: Any, params: dict, *, user: dict) -> dict:
    task_id = str((params or {}).get("id") or "").strip()
    if not task_id:
        return _jsonrpc_error(req_id, -32602, "Invalid params: id is required")
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute(f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            try:
                c.close()
            except Exception:
                pass
    if not row:
        return _jsonrpc_error(req_id, -32004, f"Task not found: {task_id}")
    src_repo = str(row[3] or "")
    tgt_repo = str(row[4] or "")
    if not _user_owns_repo(user, tgt_repo) or (src_repo and not _user_owns_repo(user, src_repo)):
        return _jsonrpc_error(
            req_id,
            -32003,
            "无权查询他人仓库的 A2A 任务（仅允许本人名下仓库）",
            {"code": "A2A_OWNERSHIP_DENIED"},
        )
    return _jsonrpc_ok(req_id, _row_to_a2a_task(row, sync_live=True))


def _handle_tasks_cancel(req_id: Any, params: dict, *, user: dict) -> dict:
    task_id = str((params or {}).get("id") or "").strip()
    if not task_id:
        return _jsonrpc_error(req_id, -32602, "Invalid params: id is required")
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute(f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            try:
                c.close()
            except Exception:
                pass
    if not row:
        return _jsonrpc_error(req_id, -32004, f"Task not found: {task_id}")

    source_repo = str(row[3] or "")
    target_repo = str(row[4] or "")
    if not _user_owns_repo(user, target_repo) or (source_repo and not _user_owns_repo(user, source_repo)):
        return _jsonrpc_error(
            req_id,
            -32003,
            "无权取消他人仓库的 A2A 任务（仅允许本人名下仓库）",
            {"code": "A2A_OWNERSHIP_DENIED"},
        )
    target_flow_run_id = str(row[16] or "")
    if target_repo and target_flow_run_id:
        try:
            from src.domains.runtime.pipeline.flow_orchestrator import stop_flow_run
            stop_flow_run(db, db_lock, [target_repo], target_flow_run_id, actor="a2a-cancel")
        except Exception as exc:
            log.warning(f"A2A tasks/cancel stop_flow_run failed task_id={task_id}: {exc}")

    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "UPDATE a2a_protocol_tasks SET status=?, status_message=?, updated_at=? WHERE id=?",
                ("canceled", "已通过 A2A tasks/cancel 取消", _now_iso(), task_id),
            )
            db.commit()
            row2 = c.execute(f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            try:
                c.close()
            except Exception:
                pass
    return _jsonrpc_ok(req_id, _row_to_a2a_task(row2, sync_live=False))


def _dispatch_jsonrpc(request: Request, body: dict, *, user: dict, path_target_repo: str = "") -> dict:
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not body.get("method"):
        return _jsonrpc_error(
            body.get("id") if isinstance(body, dict) else None,
            -32600,
            "Invalid Request: expected JSON-RPC 2.0 object with method",
        )
    req_id = body.get("id")
    method = str(body.get("method") or "").strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    if method in ("message/send", "tasks/send"):
        return _handle_message_send(req_id, params, user=user, path_target_repo=path_target_repo)
    if method == "tasks/get":
        return _handle_tasks_get(req_id, params, user=user)
    if method == "tasks/cancel":
        return _handle_tasks_cancel(req_id, params, user=user)
    if method == "agent/card":
        repo = str(path_target_repo or params.get("repo_key") or "").strip()
        if repo and not _user_owns_repo(user, repo):
            return _jsonrpc_error(
                req_id,
                -32003,
                f"无权查看目标仓库 {repo} 的 Agent Card（仅允许本人名下仓库）",
                {"code": "A2A_OWNERSHIP_DENIED", "repo_key": repo},
            )
        return _jsonrpc_ok(req_id, _build_agent_card(str(request.base_url), repo_key=repo))
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


@router.get("/.well-known/agent.json")
def get_platform_agent_card(request: Request):
    """标准 A2A 平台级 Agent Card。"""
    return _build_agent_card(str(request.base_url))


@router.get("/api/a2a/agents/{repo_key:path}/.well-known/agent.json")
def get_repo_agent_card(
    repo_key: str,
    request: Request,
    user: dict = Depends(get_current_user_or_api_key),
):
    """标准 A2A 仓库级主 AI Agent Card（仅允许本人名下仓库访问）。"""
    clean_repo = repo_key.strip("/")
    if not _user_owns_repo(user, clean_repo):
        raise HTTPException(
            status_code=403,
            detail={
                "code": 403,
                "error_code": "A2A_OWNERSHIP_DENIED",
                "message": "仅允许查看本人名下仓库的 A2A Agent Card",
            },
        )
    return _build_agent_card(str(request.base_url), repo_key=clean_repo)


@router.post("/api/a2a/rpc")
def a2a_jsonrpc_endpoint(
    request: Request,
    body: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    """标准 A2A JSON-RPC 2.0 统一入口（message/send、tasks/send、tasks/get、tasks/cancel）。"""
    return _dispatch_jsonrpc(request, body, user=user)


@router.post("/api/a2a/agents/{repo_key:path}")
def a2a_repo_jsonrpc_endpoint(
    repo_key: str,
    request: Request,
    body: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    """标准 A2A 仓库级 JSON-RPC 2.0 入口（自动绑定 target_repo，仅允许本人名下仓库）。"""
    return _dispatch_jsonrpc(request, body, user=user, path_target_repo=repo_key.strip("/"))


@router.get("/api/a2a/messages")
def list_a2a_messages(
    target_repo: str = Query(""),
    source_repo: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user_or_api_key),
):
    """查询跨仓 A2A 任务历史（仅返回当前用户本人名下仓库的记录）。"""
    t_repo = target_repo.strip()
    s_repo = source_repo.strip()
    if t_repo and not _user_owns_repo(user, t_repo):
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "error_code": "A2A_OWNERSHIP_DENIED", "message": "仅允许查询本人名下仓库的 A2A 记录"},
        )
    if s_repo and not _user_owns_repo(user, s_repo):
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "error_code": "A2A_OWNERSHIP_DENIED", "message": "仅允许查询本人名下仓库的 A2A 记录"},
        )
    db, db_lock = _get_db()
    _ensure_table(db, db_lock)
    where: list[str] = []
    args: list[Any] = []
    if t_repo:
        cands = sorted(_repo_candidates_cf(t_repo))
        where.append(f"LOWER(target_repo) IN ({','.join('?' * len(cands))})")
        args.extend(cands)
    if s_repo:
        cands = sorted(_repo_candidates_cf(s_repo))
        where.append(f"LOWER(source_repo) IN ({','.join('?' * len(cands))})")
        args.extend(cands)
    if not t_repo and not s_repo:
        # 下推用户归属仓库集合到 SQL，避免全库取前 N 条导致跨租户空页与 N+1 鉴权查询
        owned_cands: set[str] = set()
        uid = _norm_uid(user.get("id"))
        if uid:
            try:
                from src.domains.mgmt import public as mgmt_public
                for rk in mgmt_public.get_user_owned_repo_keys(uid):
                    owned_cands.update(_repo_candidates_cf(rk))
            except Exception:
                pass
        elif str(user.get("auth_type") or "").strip().lower() == "session_token":
            token_repo = str(user.get("repo_key") or "").strip()
            if token_repo:
                owned_cands.update(_repo_candidates_cf(token_repo))
        if not owned_cands:
            return {"ok": True, "tasks": []}
        owned_list = sorted(owned_cands)
        ph = ",".join("?" * len(owned_list))
        where.append(f"LOWER(target_repo) IN ({ph}) AND (source_repo = '' OR LOWER(source_repo) IN ({ph}))")
        args.extend(owned_list)
        args.extend(owned_list)
    sql = f"SELECT {_SELECT_TASK_COLS} FROM a2a_protocol_tasks"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with db_lock:
        c = db.cursor()
        try:
            rows = c.execute(sql, tuple(args)).fetchall()
        finally:
            try:
                c.close()
            except Exception:
                pass
    visible = [_row_to_a2a_task(r, sync_live=False) for r in (rows or [])]
    return {"ok": True, "tasks": visible}
