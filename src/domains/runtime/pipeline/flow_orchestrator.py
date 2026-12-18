# -*- coding: utf-8 -*-
"""单项目主 Agent Flow 编排调度与运行视图查询模块。

图模型/校验归 `flow_graph.py`，上下文存储/Prompt 渲染归 `flow_context.py`，
持久化状态/Fan-in Barrier/Outbox 归 `flow_state.py`；本模块聚焦调度编排、
生命周期控制与看板运行聚合，并统一 re-export 上述内核符号以保持调用方兼容。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

from src.domains.runtime.runtime_db import get_runtime_db as _get_runtime_flow_db
from src.domains.runtime.pipeline.flow_graph import (
    BUILTIN_FLOW_SCENE_ID,
    CONTEXT_KEY_METADATA,
    DEFAULT_CONTEXT_KEYS,
    FLOW_DISPATCH_EVENT_TYPE,
    FLOW_MAIN_AGENT_TYPE,
    TRIGGER_EVENT_METADATA,
    TRIGGER_EVENT_TYPES,
    _TRIGGER_LABELS,
    build_builtin_flow_graph,
    describe_downstream_candidates,
    has_custom_flow_graph,
    normalize_flow_graph,
    parse_agent_route_decision,
    resolve_branch_flow_graph,
    resolve_downstream_steps,
    resolve_flow_targets_for_event,
    run_flow_downstream_actions,
    validate_flow_edge,
    validate_flow_graph,
)
from src.domains.runtime.pipeline.flow_context import (
    _FLOW_CTX_TABLE_READY,
    _ensure_flow_run_context_table,
    _load_flow_run_steps,
    _smart_condense_output,
    build_direct_flow_context,
    build_flow_boundary_prompt,
    extract_step_artifacts,
    format_flow_context_prompt,
    record_flow_step_output,
)
from src.domains.runtime.pipeline.flow_state import (
    FLOW_MAX_STEPS_PER_RUN,
    check_fanin_ready_and_claim as _check_fanin_ready_and_claim,
    enqueue_flow_pending_dispatch,
    ensure_flow_state_tables as _ensure_flow_state_tables,
    flow_now_iso as _flow_now_iso,
    is_flow_run_stopped,
    is_run_stopped_in_db as _is_run_stopped_in_db,
    load_flow_run_steps_batch as _load_flow_run_steps_batch,
    mark_flow_run_stopped,
    record_flow_run_meta,
    reset_flow_run_for_resume,
    sweep_pending_flow_dispatches,
)

log = logging.getLogger("devops-bot")

def resolve_flow_graph_for_scene(repo_key: str, scene_id: str, branch: str = "") -> dict | None:
    """按 scene_id（及可选分支）加载规范化后的 Flow 图（兼容 builtin 内置图与自定义画布）。"""
    sid = str(scene_id or "").strip()
    if not sid:
        return None
    if sid == BUILTIN_FLOW_SCENE_ID:
        return build_builtin_flow_graph()
    if not repo_key:
        return None
    from src.domains.mgmt.pipeline_config import get_pipeline_config

    sc_cfg = get_pipeline_config(sid, repo_key=repo_key)
    if has_custom_flow_graph(sc_cfg):
        target_branch = str(branch or sc_cfg.get("work_branch") or "").strip()
        return resolve_branch_flow_graph(sc_cfg.get("flow_graph"), branch=target_branch)
    return None


def find_active_repo_flow_scene(repo_key: str, event_type: str, branch: str = "") -> tuple[str, dict | None]:
    """查询仓库下匹配指定触发事件的 Flow 场景；仅在仓库无任何自定义画布时回落内置 Flow 图。"""
    if not repo_key or not event_type:
        return "", None
    sid, fg, has_custom = _find_custom_repo_flow_scene(repo_key, event_type, branch=branch)
    if fg:
        return sid, fg
    if has_custom:
        return "", None
    builtin = build_builtin_flow_graph()
    if any(n.get("kind") == "trigger" and n.get("event_type") == event_type for n in builtin["nodes"]):
        return BUILTIN_FLOW_SCENE_ID, builtin
    return "", None


def _find_custom_repo_flow_scene(repo_key: str, event_type: str, branch: str = "") -> tuple[str, dict | None, bool]:
    import json
    has_custom = False
    try:
        from src.domains.mgmt.pipeline_config import _db as _pc_db, _get_scene_columns as _pc_cols
        cols = _pc_cols()
        if "flow_graph_json" not in cols:
            return "", None, False
        order_sql = "ORDER BY is_pinned DESC, updated_at DESC" if "is_pinned" in cols else "ORDER BY id DESC"
        work_branch_col = ", work_branch" if "work_branch" in cols else ""
        fdb, flock = _pc_db()
        with flock:
            cur = fdb.cursor()
            cur.execute(
                f"SELECT scene_id, flow_graph_json{work_branch_col} FROM devops_pipeline_scene "
                f"WHERE repo_key=? AND is_active=1 AND flow_graph_json != '' {order_sql}",
                (repo_key,),
            )
            rows = cur.fetchall()
        for row in rows:
            sid = row[0]
            raw_fg = row[1]
            row_branch = str(row[2] or "").strip() if len(row) > 2 else ""
            try:
                parsed = json.loads(raw_fg) if isinstance(raw_fg, str) else raw_fg
                if not isinstance(parsed, dict) or not parsed.get("nodes"):
                    continue
                target_branch = str(branch or row_branch or "").strip()
                fg = resolve_branch_flow_graph(parsed, branch=target_branch)
                has_custom = True
            except Exception:
                continue
            has_trig = any(
                n.get("kind") == "trigger" and n.get("event_type") == event_type
                for n in (fg.get("nodes") or [])
            )
            if has_trig:
                return str(sid), fg, True
    except Exception:
        return "", None, has_custom
    return "", None, has_custom


def _extract_graph_snapshot(payload: dict | None) -> dict | None:
    """从事件 payload 中提取触发时固化的 flow_graph_snapshot（不可变快照）。"""
    if not isinstance(payload, dict):
        return None
    snap = payload.get("flow_graph_snapshot")
    if isinstance(snap, dict) and isinstance(snap.get("nodes"), list) and snap.get("nodes"):
        return normalize_flow_graph(snap)
    return None


def _lookup_flow_graph_snapshot(repo_key: str, flow_run_id: str) -> tuple[dict | None, str]:
    """按 flow_run_id 查回固化的 flow_graph_snapshot 与 scene_name_snapshot。

    优先按主键 O(1) 查询 flow_runs 表；历史未入主表的旧 run 回落按 repo_key 最近窗口扫描。
    """
    rid = str(flow_run_id or "").strip()
    if not rid:
        return None, ""
    try:
        db, db_lock = _get_runtime_flow_db()
        _ensure_flow_state_tables(db, db_lock)
        with db_lock:
            c = db.cursor()
            try:
                row = c.execute(
                    "SELECT flow_graph_snapshot, scene_name FROM flow_runs WHERE run_id=? LIMIT 1",
                    (rid,),
                ).fetchone()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        if row and row[0]:
            snap_obj = _parse_ev_payload(row[0])
            if isinstance(snap_obj, dict) and isinstance(snap_obj.get("nodes"), list) and snap_obj.get("nodes"):
                return normalize_flow_graph(snap_obj), str(row[1] or "").strip()

        # Prefer indexed flow_run_id lookup; fall back to bounded repo scan on legacy schemas.
        rows = []
        with db_lock:
            c = db.cursor()
            try:
                try:
                    rows = c.execute(
                        "SELECT payload FROM events WHERE flow_run_id=? ORDER BY seq ASC LIMIT 10",
                        (rid,),
                    ).fetchall()
                except Exception:
                    rows = []
                if not rows:
                    if repo_key:
                        rows = c.execute(
                            "SELECT payload FROM events WHERE repo_key=? ORDER BY seq DESC LIMIT 200",
                            (repo_key,),
                        ).fetchall()
                    else:
                        rows = c.execute(
                            "SELECT payload FROM events ORDER BY seq DESC LIMIT 200",
                        ).fetchall()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        for (raw_pl,) in rows or []:
            pl = _parse_ev_payload(raw_pl)
            if str(pl.get("flow_run_id") or "").strip() != rid:
                continue
            snap = _extract_graph_snapshot(pl)
            if snap:
                return snap, str(pl.get("scene_name_snapshot") or "").strip()
    except Exception:
        pass
    return None, ""


def resume_flow_from_step(
    repo_key: str,
    scene_id: str,
    step_id: str,
    *,
    issue_id: str = "",
    issue_num: str = "",
    pr_num: str = "",
    title: str = "",
    account: str = "",
    actor: str = "",
    ref_seq: int = 0,
    repository: str = "",
    flow_run_id: str = "",
    flow_graph_snapshot: dict | None = None,
    allow_stopped: bool = False,
) -> dict:
    """从上次失败或暂停审批的 Flow 节点断点续跑（优先使用触发时固化的画布快照，与后续画布修改/删除隔离）。"""
    if not repo_key or not step_id:
        return {"ok": False, "error": "missing repo_key or step_id"}

    # 优先从参数 / ref_seq / flow_run_id 恢复原 Run 的 flow_run_id 与不可变画布快照
    _resume_run_id = str(flow_run_id or "").strip()
    _snap_fg = normalize_flow_graph(flow_graph_snapshot) if isinstance(flow_graph_snapshot, dict) and flow_graph_snapshot.get("nodes") else None
    _snap_scene_name = ""
    _snap_trigger_ev = ""
    if ref_seq:
        try:
            from src.api.event_store import find_event_by_seq as _find_ref_ev
            _rev = _find_ref_ev(repo_key, int(ref_seq))
            if _rev:
                _rpl = _parse_ev_payload(_rev.get("payload"))
                if not _resume_run_id:
                    _resume_run_id = str(_rpl.get("flow_run_id") or "").strip()
                if not _snap_fg:
                    _snap_fg = _extract_graph_snapshot(_rpl)
                if not _snap_scene_name:
                    _snap_scene_name = str(_rpl.get("scene_name_snapshot") or "").strip()
                if not _snap_trigger_ev:
                    _snap_trigger_ev = str(_rpl.get("trigger_event") or "").strip()
        except Exception:
            pass
    if not allow_stopped and is_flow_run_stopped(_resume_run_id, event_seq=int(ref_seq or 0), repo_key=repo_key):
        return {"ok": False, "error": "flow run already stopped", "stopped": True}
    if not _snap_fg and _resume_run_id:
        _snap_fg, _s_name = _lookup_flow_graph_snapshot(repo_key, _resume_run_id)
        if _s_name and not _snap_scene_name:
            _snap_scene_name = _s_name

    fg = _snap_fg or (resolve_flow_graph_for_scene(repo_key, scene_id) if scene_id else None)
    if not fg:
        return {"ok": False, "error": f"scene '{scene_id}' has no flow_graph"}
    node_map = {n["id"]: n for n in fg.get("nodes") or []}
    target = node_map.get(step_id)
    if not target:
        return {"ok": False, "error": f"flow step '{step_id}' not found in scene '{scene_id}'"}

    clean_num = str(issue_num or issue_id or "").lstrip("#PRpr")
    if target.get("kind") != "agent_step":
        return {"ok": False, "error": f"cannot resume from node kind '{target.get('kind')}'"}

    if _resume_run_id:
        reset_flow_run_for_resume(
            _resume_run_id,
            step_id,
            fg,
            reopen_stopped=bool(allow_stopped),
        )

    incoming_edge = next((e for e in (fg.get("edges") or []) if e.get("to") == step_id), None)
    direct_ctx = build_direct_flow_context(
        repo_key=repo_key,
        issue_number=clean_num or 0,
        target_step=target,
        incoming_edge=incoming_edge,
        event_snapshot={
            "event_type": "flow_resume",
            "title": title,
            "pr_number": str(pr_num or "").lstrip("#"),
        },
        flow_run_id=_resume_run_id,
        flow_graph=fg,
    )
    _cands = describe_downstream_candidates(fg, step_id)
    _has_decide = any(c.get("route_mode") == "agent_decide" for c in _cands if isinstance(c, dict))
    direct_ctx["downstream_candidates"] = _cands
    direct_ctx["resumed_from_step"] = step_id

    step_label = str(target.get("label") or step_id)
    role = FLOW_MAIN_AGENT_TYPE
    ev_payload = {
        "issue_number": clean_num,
        "pr_number": str(pr_num or "").lstrip("#"),
        "title": title or f"Flow 续跑: {step_label}",
        "scene_id": scene_id,
        "flow_step_id": step_id,
        "flow_step_label": step_label,
        "flow_skills": list(target.get("skills") or []),
        "flow_capabilities": list(target.get("capabilities") or []),
        "flow_routing_mode": "agent_decide" if _has_decide else "auto",
        "resumed_from_seq": int(ref_seq or 0),
    }
    if _resume_run_id:
        ev_payload["flow_run_id"] = _resume_run_id
    if fg:
        ev_payload["flow_graph_snapshot"] = fg
    if _snap_scene_name:
        ev_payload["scene_name_snapshot"] = _snap_scene_name
    if _snap_trigger_ev:
        ev_payload["trigger_event"] = _snap_trigger_ev
    fan_evt = {
        "type": FLOW_DISPATCH_EVENT_TYPE,
        "repository": repository or repo_key,
        "account": account or "",
        "issue_id": issue_id or (f"#{clean_num}" if clean_num else ""),
        "issue_number": clean_num,
        "scene_id": scene_id,
        "flow_step_id": step_id,
        "_flow_driven": True,
        "_flow_context": direct_ctx,
        "_reissue": True,
        "payload": ev_payload,
    }

    from src.api.event_store import append_event
    from src.api.a2a_dispatch import run_a2a_dispatch

    new_seq = append_event(
        repo_key=repo_key,
        event_type=FLOW_DISPATCH_EVENT_TYPE,
        title=ev_payload["title"],
        issue_id=fan_evt["issue_id"],
        source="flow_resume",
        agent_type=role,
        actor=actor or "",
        summary=f"Flow 断点续跑: {step_label}",
        payload=ev_payload,
        status="running",
    )
    if not new_seq or new_seq <= 0:
        return {"ok": False, "error": "append_event failed"}
    if clean_num:
        sync_issue_status_from_flow(
            repo_key,
            clean_num,
            status="processing",
            stage=step_label,
            source_tag="[flow_resume]",
        )
    disp_res = run_a2a_dispatch(
        repo_key,
        new_seq,
        role,
        fan_evt,
        skill_name=str(target.get("skill") or ""),
        skill_id=int(target.get("skill_id") or 0),
        issue_number=clean_num or 0,
        repository=repository or repo_key,
        ref_seq=int(ref_seq or 0),
        reissue=True,
        force=True,
        allow_queue=True,
    )
    return {
        "ok": True,
        "kind": "agent_step",
        "new_seq": new_seq,
        "step_id": step_id,
        "step_label": step_label,
        "dispatch": disp_res,
    }


def run_flow_from_trigger(
    flow_graph: dict,
    event_type: str,
    context: dict | None = None,
    *,
    repo_key: str = "",
    issue_num: str = "",
    pr_num: str = "",
    token: str = "",
) -> dict:
    """从指定事件触发器进入 Flow：自动执行所有前置动作模块并汇总待派发的主 Agent 节点。"""
    fg = normalize_flow_graph(flow_graph)
    ctx = dict(context) if isinstance(context, dict) else {}
    all_actions: list[dict] = []
    all_agents: list[dict] = []
    seen_agents: set[str] = set()
    for n in fg.get("nodes") or []:
        if n.get("kind") == "trigger" and n.get("event_type") == event_type:
            res = run_flow_downstream_actions(
                fg,
                n["id"],
                ctx,
                repo_key=repo_key,
                issue_num=issue_num,
                pr_num=pr_num,
                token=token,
            )
            ctx = res.get("context") or ctx
            for item in res.get("next_agent_targets") or []:
                sid = str((item.get("step") or {}).get("id") or "")
                if sid and sid not in seen_agents:
                    seen_agents.add(sid)
                    all_agents.append(item)
    return {
        "next_agent_targets": all_agents,
        "context": ctx,
    }


def resolve_task_flow_info(
    repo_key: str,
    *,
    issue_id: str = "",
    scene_id: str = "",
    flow_step_id: str = "",
    agent_type: str = "",
    event_payload: dict | None = None,
) -> tuple[bool, dict | None, str, str]:
    """解析当前任务是否属于 Flow 画布驱动，返回 (flow_driven, flow_graph, scene_id, step_id)。

    优先读取本次触发固化的 flow_graph_snapshot（隔离运行中对画布的编辑/删除），
    无快照时才回退到当前场景配置与内置默认图。
    """
    payload = event_payload if isinstance(event_payload, dict) else {}
    sid = str(scene_id or payload.get("scene_id") or "").strip()
    step = str(flow_step_id or payload.get("flow_step_id") or agent_type or "").strip()
    try:
        # 1. 优先使用事件自带的不可变画布快照
        snap_fg = _extract_graph_snapshot(payload)
        if snap_fg:
            return True, snap_fg, sid or BUILTIN_FLOW_SCENE_ID, step
        # 2. 回查同 flow_run_id 根事件保存的不可变画布快照
        run_id = str(payload.get("flow_run_id") or "").strip()
        if run_id:
            snap_fg, _ = _lookup_flow_graph_snapshot(repo_key, run_id)
            if snap_fg:
                return True, snap_fg, sid or BUILTIN_FLOW_SCENE_ID, step
        # 3. 历史无快照任务回退读取现行场景配置
        if not sid and repo_key and issue_id:
            from src.api.session_store import get_issue_scene
            sc_val = get_issue_scene(repo_key, issue_id)
            sid = str((sc_val[0] if isinstance(sc_val, (tuple, list)) and sc_val else sc_val) or "").strip()
        if sid and repo_key and sid != BUILTIN_FLOW_SCENE_ID:
            from src.domains.mgmt.pipeline_config import get_pipeline_config
            sc_cfg = get_pipeline_config(sid, repo_key=repo_key)
            if has_custom_flow_graph(sc_cfg):
                target_branch = str(payload.get("branch") or payload.get("target_branch") or sc_cfg.get("work_branch") or "").strip()
                return True, resolve_branch_flow_graph(sc_cfg.get("flow_graph"), branch=target_branch), sid, step
    except Exception as exc:
        log.debug(f"resolve_task_flow_info skipped: {exc}")
    return True, build_builtin_flow_graph(), BUILTIN_FLOW_SCENE_ID, step


def _clean_agent_output_for_publish(raw_text: str) -> str:
    """清理 Agent 最终答复正文：去掉 [Role Agent] 前缀以及末尾供系统解析的 JSON / flow_route 块。"""
    import re
    text = str(raw_text or "").strip()
    if not text:
        return ""
    # 去掉开头的 [Role Agent] / [Main Agent] 等标记
    text = re.sub(r"^\s*\[(?:Role|Main|Coding|Issue|PR|QA|SRE)\s*Agent\]\s*\n*", "", text, flags=re.IGNORECASE)
    # 去掉所有 ```flow_route ... ``` / ```flow_result ... ``` / ```flow_artifacts ... ``` 块
    text = re.sub(r"\n*```(?:flow_route|flow_result|flow_artifacts)\s*[\s\S]*?```\s*", "\n", text, flags=re.IGNORECASE)
    # 去掉末尾的结构化产出 ```json ... ``` 块（仅当包含 actions/conclusion/issue_summary/next_step 时剥离）
    def _strip_tail_struct_json(s: str) -> str:
        m = re.search(r"\n*```json\s*(\{[\s\S]*?\})\s*```\s*$", s, flags=re.IGNORECASE)
        if not m:
            return s
        body = m.group(1)
        if any(k in body for k in ('"conclusion"', '"issue_summary"', '"actions"', '"next_step"')):
            return s[:m.start()].rstrip()
        return s
    text = _strip_tail_struct_json(text)
    return text.strip()


def _load_full_text_from_event_logs(event_seq: int) -> str:
    """当 result_text 仅含单行 conclusion 时，从 grape_t_event_agent_logs 找回最后一条完整 text 输出。"""
    if not event_seq or int(event_seq) <= 0:
        return ""
    try:
        import json as _json
        from src.domains.runtime.engine import service as _svc
        with _svc.db_lock:
            row = _svc.db.execute(
                "SELECT data FROM grape_t_event_agent_logs "
                "WHERE event_seq=? AND type='text' ORDER BY idx DESC LIMIT 1",
                (int(event_seq),),
            ).fetchone()
        if not row or not row[0]:
            return ""
        raw = row[0]
        if isinstance(raw, str):
            try:
                parsed = _json.loads(raw)
                if isinstance(parsed, str):
                    return parsed
                if isinstance(parsed, dict):
                    return str(parsed.get("text") or parsed.get("content") or "")
            except Exception:
                return raw
        return str(raw)
    except Exception:
        return ""


def run_flow_post_completion(
    flow_graph: dict,
    scene_id: str,
    step_id: str,
    *,
    repo_key: str,
    repository: str = "",
    issue_id: str = "",
    issue_num: str | int = "",
    pr_num: str | int = "",
    title: str = "",
    account: str = "",
    agent_type: str = "",
    task_id: str = "",
    event_seq: int = 0,
    result_text: str = "",
    summary_text: str = "",
    token: str = "",
    source_tag: str = "flow",
) -> dict:
    """Flow 主 Agent 节点完成后的统一收尾：记录上下文、执行后置能力、评估路由并扇出下游节点。"""
    # 若该 Flow Run 已被人工终止，立即中止收尾，不再执行后置动作或扇出下游节点
    _early_run_id = ""
    _early_pl: dict = {}
    _early_actor = ""
    if event_seq and repo_key:
        try:
            from src.api.event_store import find_event_by_seq as _find_ev_early
            _ev_early = _find_ev_early(repo_key, int(event_seq))
            if _ev_early:
                _early_pl = _parse_ev_payload(_ev_early.get("payload"))
                _early_run_id = str(_early_pl.get("flow_run_id") or "").strip()
                _early_actor = str(_ev_early.get("actor") or "").strip()
        except Exception:
            pass
    if not account:
        account = str(_early_pl.get("account") or _early_actor or "").strip()
    if is_flow_run_stopped(_early_run_id, event_seq=int(event_seq or 0), repo_key=repo_key):
        log.info(
            f"{source_tag} flow post-completion skipped (stopped): "
            f"run={_early_run_id or event_seq} step={step_id}"
        )
        return {
            "route_decision": {"action": "stop", "reason": "user_stopped"},
            "dispatched": [],
            "stopped": True,
        }

    clean_issue = str(issue_num or "").lstrip("#").strip()
    clean_pr = str(pr_num or "").lstrip("#").strip()
    short_summary = (summary_text or result_text or "").strip()[:3000]
    raw_full = (result_text or "").strip()
    if event_seq and (not raw_full or raw_full == short_summary):
        _logged_full = _load_full_text_from_event_logs(int(event_seq))
        if _logged_full and len(_logged_full.strip()) > len(raw_full):
            raw_full = _logged_full.strip()
    cleaned_full = _clean_agent_output_for_publish(raw_full)
    # 优先使用清理后的完整正文（保留中文 Markdown 方案，去掉内部 JSON/flow_route），无正文时回退短结论
    publish_text = (cleaned_full or short_summary)[:12000]
    summary, _ = _smart_condense_output(publish_text, max_chars=4000)

    runtime_ctx = {
        "issue": {
            "number": clean_issue,
            "title": str(title or ""),
        },
        "pr": {
            "number": clean_pr or clean_issue,
        },
        "upstream": {
            "summary": publish_text,
            "content": publish_text,
            "conclusion": short_summary,
            "role": agent_type or "",
        },
        "repo": {
            "key": repo_key or "",
        },
    }

    # result_text 需保留完整原文以便解析 ```flow_route``` 路由指令
    flow_res = run_flow_downstream_actions(
        flow_graph,
        str(step_id or ""),
        runtime_ctx,
        result_text=result_text or summary_text or "",
        repo_key=repo_key or "",
        issue_num=clean_issue,
        pr_num=clean_pr,
        token=token or "",
    )
    if flow_res.get("route_decision"):
        log.info(f"{source_tag} flow route decision: step={step_id} decision={flow_res['route_decision']}")

    # 读取当前事件的 flow_run_id，确保上下文存储与下游扇出归入同一次 Flow Run
    _parent_run_id = _early_run_id
    if not _parent_run_id and event_seq:
        _parent_run_id = f"run_{int(event_seq)}"

    # 自动抽取结构化 artifacts 并按 (run_id, step_id) 行级持久化（不再局限于数字 issue_number）
    _step_node_cur = next(
        (n for n in (flow_graph.get("nodes") or []) if str(n.get("id") or "") == str(step_id or "")),
        {},
    )
    _step_label_cur = str(_step_node_cur.get("label") or agent_type or step_id or "step")
    _step_artifacts = extract_step_artifacts(
        result_text or summary_text or "",
        repo_key=repo_key or "",
        issue_num=clean_issue,
        pr_num=clean_pr,
        route_decision=flow_res.get("route_decision"),
        action_results=[],
        event_seq=int(event_seq or 0),
    )
    if summary or _step_artifacts:
        try:
            record_flow_step_output(
                repo_key=repo_key,
                issue_number=clean_issue or 0,
                step_id=str(step_id or "step"),
                role=agent_type or "",
                label=_step_label_cur,
                summary=summary,
                artifacts=_step_artifacts,
                flow_run_id=_parent_run_id,
                full_output=publish_text,
                event_seq=int(event_seq or 0),
            )
        except Exception as exc:
            log.debug(f"{source_tag} flow_ctx record skipped: {exc}")

    # 持久化 Flow Run 主表元数据（画布快照与终止态的跨进程 O(1) 真源）
    if _parent_run_id:
        record_flow_run_meta(
            _parent_run_id,
            repo_key=repo_key or "",
            root_seq=int(event_seq or 0),
            scene_id=scene_id or "",
            scene_name=str((_early_pl or {}).get("scene_name_snapshot") or ""),
            status="running",
            flow_graph=flow_graph,
        )

    dispatched: list[dict] = []
    waiting_fanin = False
    next_agents = flow_res.get("next_agent_targets") or []
    if next_agents:
        from src.api.event_store import append_event
        from src.api.a2a_dispatch import run_a2a_dispatch
        idem_seed = str(task_id or f"seq{event_seq}")
        issue_int = int(clean_issue) if clean_issue.isdigit() else 0
        for na in next_agents:
            dst_step = na.get("step") or {}
            dst_edge = na.get("edge") or {}
            dst_id = str(dst_step.get("id") or "")
            dst_role = FLOW_MAIN_AGENT_TYPE
            can_go, skip_reason = _check_fanin_ready_and_claim(
                flow_graph,
                _parent_run_id,
                dst_id,
                completed_step_id=str(step_id or ""),
            )
            if not can_go:
                if skip_reason.startswith("waiting_fanin_upstreams"):
                    waiting_fanin = True
                log.info(
                    f"{source_tag} flow fanout deferred/skipped: run={_parent_run_id} "
                    f"from={step_id} to={dst_id} reason={skip_reason}"
                )
                continue
            direct_ctx = build_direct_flow_context(
                repo_key=repo_key or "",
                issue_number=issue_int or clean_issue,
                target_step=dst_step,
                incoming_edge=dst_edge,
                event_snapshot={
                    "event_type": "flow_handoff",
                    "title": str(title or ""),
                    "pr_number": clean_pr,
                },
                flow_run_id=_parent_run_id,
                flow_graph=flow_graph,
            )
            _dst_cands = describe_downstream_candidates(flow_graph, dst_id)
            _dst_has_decide = any(c.get("route_mode") == "agent_decide" for c in _dst_cands if isinstance(c, dict))
            direct_ctx["downstream_candidates"] = _dst_cands
            fan_payload = {
                "issue_number": issue_int or clean_issue,
                "title": str(title or f"Flow: {dst_step.get('label') or dst_id}"),
                "scene_id": scene_id,
                "flow_step_id": dst_id,
                "flow_step_label": str(dst_step.get("label") or dst_id),
                "flow_skills": list(dst_step.get("skills") or []),
                "flow_capabilities": list(dst_step.get("capabilities") or []),
                "flow_routing_mode": "agent_decide" if _dst_has_decide else "auto",
            }
            if account:
                fan_payload["account"] = account
            if _parent_run_id:
                fan_payload["flow_run_id"] = _parent_run_id
            if isinstance(flow_graph, dict) and flow_graph.get("nodes"):
                fan_payload["flow_graph_snapshot"] = flow_graph
            _p_sname = str((_early_pl or {}).get("scene_name_snapshot") or "").strip()
            if _p_sname:
                fan_payload["scene_name_snapshot"] = _p_sname
            fan_evt = {
                "type": FLOW_DISPATCH_EVENT_TYPE,
                "repository": repository or repo_key,
                "account": account or "",
                "issue_id": issue_id or (f"#{clean_issue}" if clean_issue else ""),
                "issue_number": issue_int or clean_issue,
                "scene_id": scene_id,
                "flow_step_id": dst_id,
                "_flow_driven": True,
                "_flow_context": direct_ctx,
                "payload": fan_payload,
            }
            fan_idem = f"flow:{idem_seed}:{dst_id}"[:128]
            try:
                fan_seq = append_event(
                    repo_key=repo_key or "",
                    event_type=FLOW_DISPATCH_EVENT_TYPE,
                    title=fan_payload["title"],
                    issue_id=fan_evt["issue_id"],
                    source="flow",
                    agent_type=dst_role,
                    actor="",
                    summary=f"Flow: {step_id} → {dst_step.get('label') or dst_id}",
                    payload=fan_payload,
                    status="running",
                    idempotency_key=fan_idem,
                )
                if fan_seq and fan_seq > 0:
                    sync_issue_status_from_flow(
                        repo_key or "",
                        clean_issue,
                        status="processing",
                        stage=str(dst_step.get("label") or dst_id),
                        source_tag=source_tag,
                    )
                    run_a2a_dispatch(
                        repo_key or "",
                        fan_seq,
                        dst_role,
                        fan_evt,
                        skill_name=str(dst_step.get("skill") or ""),
                        skill_id=int(dst_step.get("skill_id") or 0),
                        issue_number=issue_int,
                        repository=repository or repo_key or "",
                        ref_seq=int(event_seq or 0),
                        allow_queue=True,
                    )
                    dispatched.append({"step_id": dst_id, "role": dst_role, "seq": fan_seq})
                    log.info(f"{source_tag} flow fanout dispatched: from={step_id} to={dst_id}({dst_role}) seq={fan_seq}")
            except Exception as disp_exc:
                log.warning(f"{source_tag} flow fanout failed to={dst_id}, enqueuing outbox: {disp_exc}")
                enqueue_flow_pending_dispatch(
                    flow_run_id=_parent_run_id,
                    repo_key=repo_key or "",
                    scene_id=scene_id or "",
                    step_id=dst_id,
                    event_seq=int(event_seq or 0),
                    payload={
                        "issue_id": fan_evt["issue_id"],
                        "issue_num": clean_issue,
                        "pr_num": clean_pr,
                        "title": fan_payload["title"],
                        "account": account or "",
                        "repository": repository or repo_key or "",
                    },
                    error=str(disp_exc),
                )

    if not dispatched and not waiting_fanin and repo_key and (clean_issue or _parent_run_id):
        try:
            _sm_db, _sm_lock = _get_runtime_flow_db()
            from src.kernel.repo_key import to_repo_key as _to_rk
            from src.api.session_store import set_issue_stage
            _rk_norm = _to_rk(repo_key) or repo_key
            _rk_cands = list(dict.fromkeys([x for x in (repo_key, _rk_norm) if x]))
            _rk_ph = ",".join("?" * len(_rk_cands))
            iid_norm = (f"#{clean_issue}" if not clean_issue.startswith("#") else clean_issue) if clean_issue else ""
            issue_num_val = int(clean_issue) if clean_issue.isdigit() else clean_issue
            _route_dec = flow_res.get("route_decision") or {}
            _is_early_stop = (
                _route_dec.get("action") == "stop"
                and str(_route_dec.get("reason") or "") == "user_stopped"
            )
            _target_status = "stopped" if _is_early_stop else "completed"
            _target_reason = "flow_stopped" if _is_early_stop else "flow_completed"
            _target_stage = "stopped" if _is_early_stop else "done"
            has_other_running = False
            _ensure_flow_state_tables(_sm_db, _sm_lock)
            with _sm_lock:
                _c = _sm_db.cursor()
                try:
                    if _parent_run_id:
                        try:
                            _r_run = _c.execute(
                                "SELECT COUNT(1) FROM events WHERE flow_run_id=? "
                                "AND status IN ('running','pending','queued','dispatched') AND seq != ?",
                                (_parent_run_id, int(event_seq or 0)),
                            ).fetchone()
                            has_other_running = bool(_r_run and _r_run[0] > 0)
                        except Exception:
                            _rows_run = _c.execute(
                                f"SELECT seq, payload FROM events WHERE repo_key IN ({_rk_ph}) "
                                f"AND status IN ('running','pending','queued','dispatched') AND seq != ? "
                                f"ORDER BY seq DESC LIMIT 100",
                                (*_rk_cands, int(event_seq or 0)),
                            ).fetchall()
                            has_other_running = any(
                                str(_parse_ev_payload(_rp).get("flow_run_id") or "").strip() == _parent_run_id
                                for _, _rp in (_rows_run or [])
                            )
                    elif clean_issue:
                        _r = _c.execute(
                            f"SELECT COUNT(1) FROM events WHERE repo_key IN ({_rk_ph}) AND issue_id IN (?,?) "
                            f"AND status IN ('running','pending','queued','dispatched') AND seq != ?",
                            (*_rk_cands, clean_issue, iid_norm, int(event_seq or 0)),
                        ).fetchone()
                        has_other_running = bool(_r and _r[0] > 0)
                    if not has_other_running:
                        try:
                            if _parent_run_id:
                                _apr = _c.execute(
                                    "SELECT COUNT(1) FROM flow_approvals WHERE flow_run_id=? AND status='pending'",
                                    (_parent_run_id,),
                                ).fetchone()
                            elif clean_issue:
                                _apr = _c.execute(
                                    f"SELECT COUNT(1) FROM flow_approvals WHERE repo_key IN ({_rk_ph}) "
                                    f"AND issue_number=? AND status='pending'",
                                    (*_rk_cands, clean_issue),
                                ).fetchone()
                            else:
                                _apr = None
                            if _apr and _apr[0] > 0:
                                has_other_running = True
                        except Exception:
                            pass
                    if not has_other_running and _parent_run_id:
                        try:
                            _pdr = _c.execute(
                                "SELECT COUNT(1) FROM flow_pending_dispatches WHERE flow_run_id=? AND status='pending'",
                                (_parent_run_id,),
                            ).fetchone()
                            if _pdr and _pdr[0] > 0:
                                has_other_running = True
                        except Exception:
                            pass
                    if not has_other_running and clean_issue:
                        _c.execute(
                            f"UPDATE issue SET status=?, completed_reason=?, "
                            f"completed_at=? "
                            f"WHERE repo_key IN ({_rk_ph}) AND issue_number=? "
                            f"AND status NOT IN ('completed','cancelled','failed','stopped')",
                            (_target_status, _target_reason, _flow_now_iso(), *_rk_cands, issue_num_val),
                        )
                        _sm_db.commit()
                finally:
                    try:
                        _c.close()
                    except Exception:
                        pass
            if not has_other_running:
                if _parent_run_id:
                    record_flow_run_meta(_parent_run_id, status=_target_status)
                if clean_issue and iid_norm:
                    set_issue_stage(_rk_norm, iid_norm, _target_stage, "flow")
                    log.info(
                        f"{source_tag} flow terminal: marked issue {iid_norm} "
                        f"{_target_status} (reason={_target_reason}, stage={_target_stage})"
                    )
        except Exception as exc:
            log.warning(f"{source_tag} flow mark issue terminal skipped: {exc}")

    return {
        "route_decision": flow_res.get("route_decision"),
        "dispatched": dispatched,
    }


# Re-export query & lifecycle view helpers for backward compatibility
from src.domains.runtime.pipeline.flow_query import (  # noqa: E402
    FLOW_TRIGGER_TYPES,
    NOISE_EVENT_TYPES,
    _group_flow_event_buckets,
    _load_repo_flow_events_for_run,
    _map_ev_status_to_code,
    _parse_ev_payload,
    build_flow_runs_from_events,
    delete_flow_run,
    flow_status_to_issue_status,
    load_flow_runs_for_issue,
    load_flow_runs_for_repo,
    load_flow_runtime_overlays,
    stop_flow_run,
    sync_issue_status_from_flow,
    sync_live_flow_runs_to_issues,
)
