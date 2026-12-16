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
    sweep_pending_flow_dispatches,
)

log = logging.getLogger("devops-bot")

def resolve_flow_graph_for_scene(repo_key: str, scene_id: str) -> dict | None:
    """按 scene_id 加载规范化后的 Flow 图（兼容 builtin 内置图与自定义画布）。"""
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
        return normalize_flow_graph(sc_cfg.get("flow_graph"))
    return None


def find_active_repo_flow_scene(repo_key: str, event_type: str) -> tuple[str, dict | None]:
    """查询仓库下匹配指定触发事件的 Flow 场景；仅在仓库无任何自定义画布时回落内置 Flow 图。"""
    if not repo_key or not event_type:
        return "", None
    sid, fg, has_custom = _find_custom_repo_flow_scene(repo_key, event_type)
    if fg:
        return sid, fg
    if has_custom:
        return "", None
    builtin = build_builtin_flow_graph()
    if any(n.get("kind") == "trigger" and n.get("event_type") == event_type for n in builtin["nodes"]):
        return BUILTIN_FLOW_SCENE_ID, builtin
    return "", None


def _find_custom_repo_flow_scene(repo_key: str, event_type: str) -> tuple[str, dict | None, bool]:
    import json
    has_custom = False
    try:
        from src.domains.mgmt.pipeline_config import _db as _pc_db, _get_scene_columns as _pc_cols
        cols = _pc_cols()
        if "flow_graph_json" not in cols:
            return "", None, False
        order_sql = "ORDER BY is_pinned DESC, updated_at DESC" if "is_pinned" in cols else "ORDER BY id DESC"
        fdb, flock = _pc_db()
        with flock:
            cur = fdb.cursor()
            cur.execute(
                f"SELECT scene_id, flow_graph_json FROM devops_pipeline_scene "
                f"WHERE repo_key=? AND is_active=1 AND flow_graph_json != '' {order_sql}",
                (repo_key,),
            )
            rows = cur.fetchall()
        for sid, raw_fg in rows:
            try:
                parsed = json.loads(raw_fg) if isinstance(raw_fg, str) else raw_fg
                if not isinstance(parsed, dict) or not parsed.get("nodes"):
                    continue
                fg = normalize_flow_graph(parsed)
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

        # 兼容历史未入主表的事件：按 repo_key 最近 200 条有界扫描，避免全表 LIKE
        with db_lock:
            c = db.cursor()
            try:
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
) -> dict:
    """从上次失败或暂停审批的 Flow 节点断点续跑（优先使用触发时固化的画布快照，与后续画布修改/删除隔离）。"""
    if not repo_key or not step_id:
        return {"ok": False, "error": "missing repo_key or step_id"}

    # 优先从参数 / ref_seq / flow_run_id 恢复原 Run 的 flow_run_id 与不可变画布快照
    _resume_run_id = str(flow_run_id or "").strip()
    _snap_fg = normalize_flow_graph(flow_graph_snapshot) if isinstance(flow_graph_snapshot, dict) and flow_graph_snapshot.get("nodes") else None
    _snap_scene_name = ""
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
        except Exception:
            pass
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
        allow_queue=False,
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
                return True, sc_cfg.get("flow_graph"), sid, step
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
    if event_seq and repo_key:
        try:
            from src.api.event_store import find_event_by_seq as _find_ev_early
            _ev_early = _find_ev_early(repo_key, int(event_seq))
            if _ev_early:
                _early_pl = _parse_ev_payload(_ev_early.get("payload"))
                _early_run_id = str(_early_pl.get("flow_run_id") or "").strip()
        except Exception:
            pass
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
            _raw_downstream = resolve_downstream_steps(flow_graph, str(step_id or ""))
            _has_unexecuted_downstream = any(
                (x.get("step") or {}).get("enabled") is not False
                and (x.get("step") or {}).get("kind") == "agent_step"
                for x in _raw_downstream
            )
            _is_early_stop = _has_unexecuted_downstream or (
                _route_dec.get("action") == "stop" and bool(_raw_downstream)
            )
            _target_status = "stopped" if _is_early_stop else "completed"
            _target_reason = "flow_stopped" if _is_early_stop else "flow_completed"
            _target_stage = "stopped" if _is_early_stop else "done"
            has_other_running = False
            _ensure_flow_state_tables(_sm_db, _sm_lock)
            with _sm_lock:
                _c = _sm_db.cursor()
                try:
                    if clean_issue:
                        _r = _c.execute(
                            f"SELECT COUNT(1) FROM events WHERE repo_key IN ({_rk_ph}) AND issue_id IN (?,?) "
                            f"AND status IN ('running','pending','queued','dispatched') AND seq != ?",
                            (*_rk_cands, clean_issue, iid_norm, int(event_seq or 0)),
                        ).fetchone()
                        has_other_running = bool(_r and _r[0] > 0)
                    elif _parent_run_id:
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
                        "AND NOT (status='pending_review' AND ?='completed')",
                        (mapped_st, norm_rk, inum, mapped_st, mapped_st),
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
            eff_sid, fg_found = find_active_repo_flow_scene(rk, trig_ev)
            if fg_found:
                fg_cache[(rk, eff_sid)] = fg_found
                return eff_sid, fg_found
        key = (rk, eff_sid or BUILTIN_FLOW_SCENE_ID)
        if key not in fg_cache:
            fg = resolve_flow_graph_for_scene(rk, eff_sid) if eff_sid else None
            if not fg and rk and trig_ev:
                _s2, _fg2 = find_active_repo_flow_scene(rk, trig_ev)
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
