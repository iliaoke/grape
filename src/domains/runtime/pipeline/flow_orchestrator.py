# -*- coding: utf-8 -*-
"""单项目主 Agent Flow 编排与结构化上下文直传模块。

提供向后兼容的 Flow 图模型（事件触发节点 -> 共享主 Agent 的多分支处理步骤节点），
支持：
- 老场景线性 nodes 自动投影为 Flow 图；
- 新 Flow 图保存时自动同步投影回兼容 nodes_json（保留既有 API 与校验）；
- 事件触发 1 对多并行扇出解析；
- 步骤间结构化上下文直接落库与注入，替代通过 GitHub 历史评论传递上下文。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("devops-bot")

TRIGGER_EVENT_TYPES = (
    ("issue_opened", "收到 Issue"),
    ("issue_comment", "Issue 评论"),
    ("pull_request_opened", "收到 PR"),
    ("note_hook_pr", "PR 评论"),
    ("pull_request_merged", "PR 合并"),
    ("a2a_message", "收到跨仓 A2A 消息"),
    ("manual", "手动触发"),
)
_TRIGGER_LABELS = dict(TRIGGER_EVENT_TYPES)

DEFAULT_CONTEXT_KEYS = ["issue.title", "issue.body", "upstream.summary"]
FLOW_DISPATCH_EVENT_TYPE = "a2a_event"
FLOW_MAIN_AGENT_TYPE = "coding"


def normalize_flow_graph(flow_graph: dict | None) -> dict:
    """校验并规范化 Flow 图；缺失时返回内置默认 Flow 图。"""
    if not isinstance(flow_graph, dict) or not flow_graph.get("nodes"):
        return build_builtin_flow_graph()

    fg = copy.deepcopy(flow_graph)
    main_agent = fg.get("main_agent") if isinstance(fg.get("main_agent"), dict) else {}
    norm_main = {
        "name": str(main_agent.get("name") or "项目主 Agent"),
        "engine_runtime_ids": list(main_agent.get("engine_runtime_ids") or []),
        "engine_runtime_uids": list(main_agent.get("engine_runtime_uids") or []),
        "engine_selector": dict(main_agent.get("engine_selector") or {}),
        "shared_skills": [str(s) for s in (main_agent.get("shared_skills") or []) if s],
        "shared_plugins": [str(p) for p in (main_agent.get("shared_plugins") or []) if p],
    }

    norm_nodes: list[dict] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(fg.get("nodes") or []):
        if not isinstance(raw, dict):
            continue
        nid = str(raw.get("id") or f"node_{idx + 1}").strip()
        if not nid or nid in seen_ids:
            continue
        seen_ids.add(nid)
        kind = str(raw.get("kind") or "agent_step").strip()
        x = int(raw.get("x") if raw.get("x") is not None else 60 + idx * 260)
        y = int(raw.get("y") if raw.get("y") is not None else 120)

        if kind == "trigger":
            ev = str(raw.get("event_type") or "issue_opened").strip()
            trig_node: dict[str, Any] = {
                "id": nid,
                "kind": "trigger",
                "event_type": ev,
                "label": str(raw.get("label") or _TRIGGER_LABELS.get(ev, ev)),
                "x": x,
                "y": y,
            }
            if isinstance(raw.get("allowed_source_repos"), list):
                trig_node["allowed_source_repos"] = [
                    str(s).strip() for s in raw["allowed_source_repos"] if str(s).strip()
                ]
            if isinstance(raw.get("topics"), list):
                trig_node["topics"] = [
                    str(t).strip() for t in raw["topics"] if str(t).strip()
                ]
            norm_nodes.append(trig_node)
        elif kind == "action":
            continue
        else:
            raw_caps = raw.get("capabilities")
            caps = list(dict.fromkeys(str(c).strip() for c in raw_caps if str(c).strip())) if isinstance(raw_caps, list) else []
            needs_ws = "workspace" in caps
            raw_cap_cfgs = raw.get("capability_configs")
            cap_cfgs = {
                str(k): dict(v)
                for k, v in raw_cap_cfgs.items()
                if isinstance(v, dict)
            } if isinstance(raw_cap_cfgs, dict) else {}
            norm_nodes.append({
                "id": nid,
                "kind": "agent_step",
                "label": str(raw.get("label") or "项目主 Agent"),
                "custom_prompt": str(raw.get("custom_prompt") or ""),
                "capabilities": caps,
                "capability_configs": cap_cfgs,
                "enabled": raw.get("enabled") is not False,
                "needs_workspace": needs_ws,
                "skill": str(raw.get("skill") or ""),
                "skills": [str(x).strip() for x in (raw.get("skills") or []) if str(x).strip()],
                "skill_id": int(raw.get("skill_id") or 0),
                "skill_display_name": str(raw.get("skill_display_name") or ""),
                "soul": str(raw.get("soul") or ""),
                "soul_name": str(raw.get("soul_name") or ""),
                "plugins": [str(p) for p in (raw.get("plugins") or []) if p],
                "plugin_pending": list(raw.get("plugin_pending") or []),
                "plugin_user_confirmed": list(raw.get("plugin_user_confirmed") or []),
                "inherit_main_engine": True,
                "engine_runtime_ids": [],
                "engine_runtime_uids": [],
                "engine_selector": {},
                "context_mode": str(raw.get("context_mode") or "structured"),
                "context_budget": dict(raw.get("context_budget") or {}) if isinstance(raw.get("context_budget"), dict) else {},
                "x": x,
                "y": y,
            })

    def _default_edge_context_keys(src_node: dict | None) -> list[str]:
        """按起点节点类型生成合理的默认传递上下文，避免触发器边错误携带 upstream.summary。"""
        if isinstance(src_node, dict) and src_node.get("kind") == "trigger":
            ev = str(src_node.get("event_type") or src_node.get("event") or "")
            if ev.startswith("pull_request") or ev == "note_hook_pr":
                return ["pr.diff", "repo.metadata"]
            if ev == "a2a_message":
                return ["a2a.source_repo", "a2a.topic", "a2a.summary", "a2a.payload"]
            return ["issue.title", "issue.body"]
        return ["upstream.summary", "upstream.artifacts"]


    norm_node_map = {n["id"]: n for n in norm_nodes}
    norm_edges: list[dict] = []
    seen_edges: set[tuple[str, str]] = set()
    for idx, raw_e in enumerate(fg.get("edges") or []):
        if not isinstance(raw_e, dict):
            continue
        src = str(raw_e.get("from") or "").strip()
        dst = str(raw_e.get("to") or "").strip()
        if not src or not dst or src == dst:
            continue
        if src not in seen_ids or dst not in seen_ids or (src, dst) in seen_edges:
            continue
        seen_edges.add((src, dst))
        raw_ctx = raw_e.get("pass_context")
        ctx_keys = (
            [str(k).strip() for k in raw_ctx if str(k).strip()]
            if isinstance(raw_ctx, list)
            else _default_edge_context_keys(norm_node_map.get(src))
        )
        rmode = (
            "agent_decide"
            if (norm_node_map.get(src) or {}).get("kind") == "agent_step"
            and str(raw_e.get("route_mode") or "") == "agent_decide"
            else "always"
        )
        norm_edges.append({
            "id": str(raw_e.get("id") or f"e_{src}_{dst}_{idx}"),
            "from": src,
            "to": dst,
            "pass_context": ctx_keys,
            "route_mode": rmode,
            "condition": str(raw_e.get("condition") or "").strip() if rmode == "agent_decide" else "",
            "label": str(raw_e.get("label") or "上下文"),
        })

    return {
        "version": int(fg.get("version") or 1),
        "mode": "flow",
        "main_agent": norm_main,
        "nodes": norm_nodes,
        "edges": norm_edges,
    }


def resolve_flow_targets_for_event(flow_graph: dict, event_type: str) -> list[dict]:
    """按事件类型沿 Flow 图扇出所有直连且启用的处理步骤（支持 1 对多并行）。"""
    fg = normalize_flow_graph(flow_graph)
    node_map = {n["id"]: n for n in fg.get("nodes") or []}
    main_agent = fg.get("main_agent") or {}
    trigger_ids = {
        n["id"] for n in fg.get("nodes") or []
        if n.get("kind") == "trigger" and n.get("event_type") == event_type
    }
    if not trigger_ids:
        return []

    targets: list[dict] = []
    for edge in fg.get("edges") or []:
        if edge.get("from") not in trigger_ids:
            continue
        dst = node_map.get(edge.get("to") or "")
        if not dst or dst.get("kind") != "agent_step" or dst.get("enabled") is False:
            continue
        targets.append({
            "step": dst,
            "edge": edge,
            "main_agent": main_agent,
        })
    return targets


def resolve_downstream_steps(flow_graph: dict, source_step_id: str) -> list[dict]:
    """查找上游节点完成后应触发的所有下游 Agent 节点。"""
    fg = normalize_flow_graph(flow_graph)
    node_map = {n["id"]: n for n in fg.get("nodes") or []}
    main_agent = fg.get("main_agent") or {}
    out: list[dict] = []
    for edge in fg.get("edges") or []:
        if edge.get("from") != source_step_id:
            continue
        dst = node_map.get(edge.get("to") or "")
        if not dst or dst.get("kind") != "agent_step" or dst.get("enabled") is False:
            continue
        out.append({
            "step": dst,
            "edge": edge,
            "main_agent": main_agent,
        })
    return out


def has_custom_flow_graph(scene_cfg: dict | None) -> bool:
    """判断场景是否启用了自定义 Flow 编排图（包含显式 flow_graph 节点与连线）。"""
    if not isinstance(scene_cfg, dict):
        return False
    fg = scene_cfg.get("flow_graph")
    return isinstance(fg, dict) and fg.get("mode") == "flow" and bool(fg.get("nodes"))


def describe_downstream_candidates(flow_graph: dict, source_node_id: str) -> list[dict]:
    """返回指定节点直连的所有下游候选节点元数据（供 Agent 自主路由决策）。"""
    out: list[dict] = []
    for item in resolve_downstream_steps(flow_graph, source_node_id):
        step = item.get("step") or {}
        edge = item.get("edge") or {}
        out.append({
            "id": str(step.get("id") or ""),
            "label": str(step.get("label") or step.get("id") or ""),
            "kind": str(step.get("kind") or "agent_step"),
            "route_mode": str(edge.get("route_mode") or "always"),
            "condition": str(edge.get("condition") or ""),
        })
    return out


def parse_agent_route_decision(result_text: str, candidates: list[dict] | None = None) -> dict | None:
    """从主 Agent 最终回复中解析动态路由决策块（支持 stop / select / parallel / all）。"""
    import json
    import re

    text = str(result_text or "")
    if not text:
        return None
    raw_obj = None
    # 优先匹配 ```flow_route ... ``` / ```flow_result ... ``` 代码块，其次匹配含 "flow_route" / "route" / "targets" 的末尾 JSON 块
    blocks = re.findall(r"```(?:flow_route|flow_result|json)?\s*(\{[\s\S]*?\})\s*```", text, re.IGNORECASE)
    for blk in reversed(blocks):
        try:
            obj = json.loads(blk)
            if isinstance(obj, dict):
                if isinstance(obj.get("route"), dict):
                    raw_obj = obj["route"]
                    break
                if isinstance(obj.get("flow_route"), dict):
                    raw_obj = obj["flow_route"]
                    break
                if "action" in obj or "targets" in obj:
                    raw_obj = obj
                    break
        except Exception:
            continue
    if not isinstance(raw_obj, dict):
        return None

    action = str(raw_obj.get("action") or "").strip().lower()
    raw_targets = raw_obj.get("targets")
    if not isinstance(raw_targets, list):
        raw_targets = raw_obj.get("next_targets") if isinstance(raw_obj.get("next_targets"), list) else []
    reason = str(raw_obj.get("reason") or "").strip()[:500]

    cand_list = candidates or []
    id_set = {str(c.get("id") or ""): str(c.get("id") or "") for c in cand_list if c.get("id")}
    label_map = {str(c.get("label") or "").strip().lower(): str(c.get("id") or "") for c in cand_list if c.get("label") and c.get("id")}

    resolved: list[str] = []
    for t in raw_targets:
        ts = str(t or "").strip()
        if not ts:
            continue
        if ts in id_set:
            hit = id_set[ts]
        else:
            hit = label_map.get(ts.lower(), "")
        if hit and hit not in resolved:
            resolved.append(hit)

    if action in ("stop", "none", "end", "halt"):
        return {"action": "stop", "targets": [], "reason": reason}
    if action == "all":
        return {"action": "all", "targets": list(id_set.keys()), "reason": reason}
    if action in ("select", "parallel", "route") or resolved:
        eff_action = "parallel" if len(resolved) > 1 else ("select" if len(resolved) == 1 else "stop")
        return {"action": eff_action, "targets": resolved, "reason": reason}
    return None


def run_flow_downstream_actions(
    flow_graph: dict,
    source_node_id: str,
    context: dict | None = None,
    *,
    result_text: str = "",
    repo_key: str = "",
    issue_num: str = "",
    pr_num: str = "",
    token: str = "",
    max_hops: int = 20,
) -> dict:
    """按连线路由模式（自动 / Agent 自主决策）筛选下游 agent_step 节点。"""
    fg = normalize_flow_graph(flow_graph)
    direct_items = resolve_downstream_steps(fg, source_node_id)
    candidates = describe_downstream_candidates(fg, source_node_id)
    decision = parse_agent_route_decision(result_text, candidates) if direct_items else None
    explicit_stop = bool(decision and decision.get("action") == "stop")

    next_agent_targets: list[dict] = []
    visited: set[str] = {source_node_id}
    for item in direct_items:
        step = item.get("step") or {}
        edge = item.get("edge") or {}
        sid = str(step.get("id") or "")
        if not sid or sid in visited:
            continue
        if explicit_stop:
            continue
        if edge.get("route_mode") == "agent_decide":
            if not decision:
                continue
            if decision.get("action") != "all" and sid not in (decision.get("targets") or []):
                continue
        visited.add(sid)
        if step.get("kind") == "agent_step":
            next_agent_targets.append(item)

    return {
        "action_results": [],
        "next_agent_targets": next_agent_targets,
        "route_decision": decision,
        "context": dict(context) if isinstance(context, dict) else {},
    }


_FLOW_CTX_TABLE_READY = False


def _ensure_flow_run_context_table(db, db_lock) -> None:
    """确保 flow_run_context 表存在（按 run_id + step_id 行级存储，支持并发写入与非 Issue 触发）。"""
    global _FLOW_CTX_TABLE_READY
    if _FLOW_CTX_TABLE_READY:
        return
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "CREATE TABLE IF NOT EXISTS flow_run_context ("
                "run_id TEXT NOT NULL, "
                "step_id TEXT NOT NULL, "
                "repo_key TEXT NOT NULL DEFAULT '', "
                "issue_number TEXT NOT NULL DEFAULT '', "
                "role TEXT NOT NULL DEFAULT '', "
                "label TEXT NOT NULL DEFAULT '', "
                "summary TEXT NOT NULL DEFAULT '', "
                "full_output TEXT NOT NULL DEFAULT '', "
                "output_file TEXT NOT NULL DEFAULT '', "
                "artifacts_json TEXT NOT NULL DEFAULT '{}', "
                "extra_json TEXT NOT NULL DEFAULT '{}', "
                "event_seq INTEGER NOT NULL DEFAULT 0, "
                "completed_at TEXT NOT NULL DEFAULT '', "
                "PRIMARY KEY (run_id, step_id))"
            )
            db.commit()
        _FLOW_CTX_TABLE_READY = True
    except Exception as exc:
        log.debug(f"ensure flow_run_context table skipped: {exc}")


def _smart_condense_output(text: str, max_chars: int = 3000) -> tuple[str, bool]:
    """智能压缩长输出：超出上限时保留首尾关键段落（结论常在末尾），避免粗暴腰斩。"""
    s = str(text or "").strip()
    if len(s) <= max_chars:
        return s, False
    head_len = int(max_chars * 0.46)
    tail_len = int(max_chars * 0.46)
    omitted = len(s) - head_len - tail_len
    return (
        f"{s[:head_len].rstrip()}\n\n... [中间省略 {omitted} 字符] ...\n\n{s[-tail_len:].lstrip()}",
        True,
    )


def extract_step_artifacts(
    result_text: str,
    *,
    repo_key: str = "",
    issue_num: str = "",
    pr_num: str = "",
    route_decision: dict | None = None,
    action_results: list | None = None,
    event_seq: int = 0,
) -> dict:
    """从步骤产出与执行元数据中自动提取结构化 artifacts，避免下游靠猜。"""
    import json as _json
    artifacts: dict = {}
    text = str(result_text or "")

    # 1. 优先解析 Agent 显式输出的最后一个 ```flow_result``` 或 ```flow_artifacts``` JSON 块（与路由解析同口径）
    res_blocks = re.findall(r"```flow_result\s*(\{[\s\S]*?\})\s*```", text, flags=re.IGNORECASE)
    for raw_block in reversed(res_blocks):
        try:
            parsed_res = _json.loads(raw_block.strip())
            if isinstance(parsed_res, dict):
                art_src = parsed_res.get("artifacts") if isinstance(parsed_res.get("artifacts"), dict) else parsed_res
                for k, v in art_src.items():
                    if k in ("route", "action", "targets", "reason", "flow_route"):
                        continue
                    if v not in (None, "", [], {}):
                        artifacts[str(k)] = v
                break
        except Exception:
            continue
    art_blocks = re.findall(r"```flow_artifacts\s*(\{[\s\S]*?\})\s*```", text, flags=re.IGNORECASE)
    for raw_art in reversed(art_blocks):
        try:
            parsed = _json.loads(raw_art.strip())
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if v not in (None, "", [], {}):
                        artifacts[str(k)] = v
                break
        except Exception:
            continue

    # 2. 基础标识字段
    clean_issue = str(issue_num or "").lstrip("#").strip()
    clean_pr = str(pr_num or "").lstrip("#").strip()
    if clean_issue and "issue_number" not in artifacts:
        artifacts["issue_number"] = clean_issue
    if not clean_pr:
        m_pr = re.search(r"(?:PR\s*#|/pull/)(\d+)", text, flags=re.IGNORECASE)
        if m_pr:
            clean_pr = m_pr.group(1)
    if clean_pr and "pr_number" not in artifacts:
        artifacts["pr_number"] = clean_pr

    # 3. 分支名与 Commit SHA（仅提取显式标注的）
    if "branch" not in artifacts:
        m_br = re.search(r"(?:branch|分支)\s*[:：]\s*`?([A-Za-z0-9._/-]{2,100})`?", text, flags=re.IGNORECASE)
        if m_br:
            artifacts["branch"] = m_br.group(1)
    if "head_sha" not in artifacts:
        m_sha = re.search(r"(?:head_sha|commit(?:\s+sha)?|提交)\s*[:：]\s*`?([0-9a-f]{7,40})`?", text, flags=re.IGNORECASE)
        if m_sha:
            artifacts["head_sha"] = m_sha.group(1)[:12]

    # 4. 改动文件列表（最多 15 个）
    if "changed_files" not in artifacts:
        found_files = re.findall(
            r"`([A-Za-z0-9_./-]+\.(?:py|js|ts|tsx|vue|go|rs|java|json|yaml|yml|md|sql|css|html|sh|ps1))`",
            text,
        )
        uniq_files = list(dict.fromkeys(f for f in found_files if "/" in f or "\\" in f))[:15]
        if uniq_files:
            artifacts["changed_files"] = uniq_files

    # 5. 路由决策与后置动作摘要
    if isinstance(route_decision, dict) and route_decision.get("action"):
        artifacts["route_action"] = str(route_decision.get("action"))
        if route_decision.get("reason"):
            artifacts["route_reason"] = str(route_decision.get("reason"))[:300]
    if action_results:
        artifacts["actions_executed"] = [
            {
                "action": str(ar.get("action_type") or ar.get("node_id") or ""),
                "ok": bool((ar.get("result") or {}).get("ok")) if isinstance(ar.get("result"), dict) else True,
            }
            for ar in action_results
            if isinstance(ar, dict)
        ]
    if event_seq:
        artifacts["event_seq"] = int(event_seq)

    return artifacts


def _load_flow_run_steps(
    repo_key: str,
    issue_number: int | str = 0,
    flow_run_id: str = "",
    *,
    db=None,
    db_lock=None,
) -> dict[str, dict]:
    """按 flow_run_id 读取本轮 Flow 的全部步骤产出；无 run_id 或表为空时回退 issue.carried_context。"""
    import json as _json
    rid = str(flow_run_id or "").strip()
    clean_num = str(issue_number or "").lstrip("#").strip()
    steps: dict[str, dict] = {}

    if rid:
        try:
            if db is None or db_lock is None:
                from src.kernel.session_manager import db as _sm_db, db_lock as _sm_lock
                db, db_lock = _sm_db, _sm_lock
            _ensure_flow_run_context_table(db, db_lock)
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT step_id, role, label, summary, full_output, "
                    "artifacts_json, extra_json, event_seq, completed_at "
                    "FROM flow_run_context WHERE run_id=? ORDER BY completed_at ASC",
                    (rid,),
                )
                rows = c.fetchall()
            for r in rows:
                try:
                    art_obj = _json.loads(r[5]) if r[5] else {}
                except Exception:
                    art_obj = {}
                try:
                    ext_obj = _json.loads(r[6]) if r[6] else {}
                except Exception:
                    ext_obj = {}
                steps[str(r[0])] = {
                    "step_id": str(r[0]),
                    "role": str(r[1] or ""),
                    "label": str(r[2] or r[1] or r[0]),
                    "summary": str(r[3] or ""),
                    "full_output": str(r[4] or ""),
                    "artifacts": art_obj if isinstance(art_obj, dict) else {},
                    "extra": ext_obj if isinstance(ext_obj, dict) else {},
                    "event_seq": int(r[7] or 0),
                    "completed_at": str(r[8] or ""),
                }
        except Exception as exc:
            log.debug(f"load flow_run_context failed run={rid}: {exc}")

    return steps


_FLOW_STATE_TABLES_READY = False
FLOW_MAX_STEPS_PER_RUN = 50


def _flow_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _get_runtime_flow_db():
    from src.kernel.session_manager import db_lock
    try:
        from src.domains.runtime.routes.pipeline import _rt_db
        return _rt_db, db_lock
    except Exception:
        from src.kernel.session_manager import db
        return db, db_lock


def _ensure_flow_state_tables(db=None, db_lock=None) -> None:
    global _FLOW_STATE_TABLES_READY
    if _FLOW_STATE_TABLES_READY:
        return
    if db is None or db_lock is None:
        db, db_lock = _get_runtime_flow_db()
    with db_lock:
        c = db.cursor()
        try:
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
            db.commit()
        finally:
            try:
                c.close()
            except Exception:
                pass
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
    import json as _json
    rid = str(run_id or "").strip()
    if not rid:
        return
    if db is None or db_lock is None:
        db, db_lock = _get_runtime_flow_db()
    try:
        _ensure_flow_state_tables(db, db_lock)
        now = _flow_now_iso()
        snap_json = ""
        if isinstance(flow_graph, dict) and flow_graph.get("nodes"):
            snap_json = _json.dumps(flow_graph, ensure_ascii=False)
        stopped_at = now if status == "stopped" else ""
        with db_lock:
            c = db.cursor()
            try:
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
                    # stopped 状态不可被普通 running 覆盖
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
                db.commit()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
    except Exception as exc:
        log.debug(f"record_flow_run_meta skipped run={rid}: {exc}")


def _load_flow_run_steps_batch(run_ids: list[str], *, db=None, db_lock=None) -> dict[str, dict[str, dict]]:
    """批量加载多个 Flow Run 的步骤产出，避免列表页 N+1 查询。"""
    import json as _json
    clean_ids = list(dict.fromkeys(str(r).strip() for r in (run_ids or []) if str(r or "").strip()))
    if not clean_ids:
        return {}
    out: dict[str, dict[str, dict]] = {}
    try:
        if db is None or db_lock is None:
            db, db_lock = _get_runtime_flow_db()
        _ensure_flow_run_context_table(db, db_lock)
        ph = ",".join("?" * len(clean_ids))
        with db_lock:
            c = db.cursor()
            try:
                rows = c.execute(
                    f"SELECT run_id, step_id, role, label, summary, full_output, "
                    f"artifacts_json, extra_json, event_seq, completed_at "
                    f"FROM flow_run_context WHERE run_id IN ({ph}) ORDER BY completed_at ASC",
                    tuple(clean_ids),
                ).fetchall()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        for r in rows or []:
            rid = str(r[0] or "")
            sid = str(r[1] or "")
            if not rid or not sid:
                continue
            try:
                art_obj = _json.loads(r[6]) if r[6] else {}
            except Exception:
                art_obj = {}
            try:
                ext_obj = _json.loads(r[7]) if r[7] else {}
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
        log.debug(f"_load_flow_run_steps_batch failed: {exc}")
    return out


def _check_fanin_ready_and_claim(
    flow_graph: dict,
    run_id: str,
    dst_id: str,
    *,
    completed_step_id: str = "",
    db=None,
    db_lock=None,
) -> tuple[bool, str]:
    """Fan-in Join Barrier + 单次 Run 步数硬上限 + (run_id, dst_id) 原子抢占。

    返回 (can_dispatch, reason)。
    """
    rid = str(run_id or "").strip()
    target = str(dst_id or "").strip()
    if not rid or not target:
        return True, ""

    # 1) 收集指向 dst_id 的所有启用上游 agent_step
    node_map = {
        str(n.get("id") or ""): n
        for n in ((flow_graph or {}).get("nodes") or [])
        if isinstance(n, dict) and n.get("id")
    }
    required_upstreams: list[str] = []
    for ed in ((flow_graph or {}).get("edges") or []):
        if not isinstance(ed, dict):
            continue
        if str(ed.get("to") or "").strip() != target:
            continue
        src = str(ed.get("from") or "").strip()
        src_node = node_map.get(src)
        if not src_node or src_node.get("kind") != "agent_step" or src_node.get("enabled") is False:
            continue
        # 仅无条件自动边计入必需汇合上游；条件/agent_decide 互斥分支不要求全部到达
        if str(ed.get("route_mode") or "always") in ("always", "auto") and not str(ed.get("condition") or "").strip():
            if src not in required_upstreams:
                required_upstreams.append(src)

    if db is None or db_lock is None:
        db, db_lock = _get_runtime_flow_db()
    _ensure_flow_state_tables(db, db_lock)
    _ensure_flow_run_context_table(db, db_lock)

    with db_lock:
        c = db.cursor()
        try:
            # 2) 单次 Run 步数硬上限防隐式循环
            cnt_row = c.execute(
                "SELECT COUNT(1) FROM flow_step_executions WHERE run_id=?",
                (rid,),
            ).fetchone()
            if cnt_row and int(cnt_row[0] or 0) >= FLOW_MAX_STEPS_PER_RUN:
                return False, f"max_steps_exceeded({FLOW_MAX_STEPS_PER_RUN})"

            # 3) 多入边 Fan-in Barrier：所有必需上游均已有输出才放行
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

            # 4) 原子抢占 (run_id, dst_id) 派发权
            try:
                c.execute(
                    "INSERT INTO flow_step_executions (run_id, step_id, status, event_seq, created_at) "
                    "VALUES (?, ?, 'dispatched', 0, ?)",
                    (rid, target, _flow_now_iso()),
                )
                db.commit()
                return True, ""
            except Exception as ins_exc:
                err_s = str(ins_exc).lower()
                if "unique" in err_s or "primary" in err_s or "duplicate" in err_s or "1062" in err_s:
                    return False, "already_claimed"
                raise
        finally:
            try:
                c.close()
            except Exception:
                pass


def enqueue_flow_pending_dispatch(
    *,
    flow_run_id: str,
    repo_key: str,
    scene_id: str,
    step_id: str,
    event_seq: int = 0,
    payload: dict | None = None,
    error: str = "",
) -> str:
    """将扇出失败的 Flow 续跑请求落入 Outbox 表，供后台补偿重试。"""
    import json as _json
    import uuid as _uuid
    from datetime import datetime, timedelta, timezone
    db, db_lock = _get_runtime_flow_db()
    _ensure_flow_state_tables(db, db_lock)
    oid = f"fpd_{_uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    next_retry = (now + timedelta(seconds=15)).isoformat()
    with db_lock:
        c = db.cursor()
        try:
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
                    _json.dumps(payload or {}, ensure_ascii=False),
                    str(error or "")[:1000],
                    next_retry,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            db.commit()
        finally:
            try:
                c.close()
            except Exception:
                pass
    return oid


def sweep_pending_flow_dispatches(limit: int = 20) -> dict:
    """补偿扫描 Outbox 表，对失败的下游派发执行指数退避重试。"""
    import json as _json
    from datetime import datetime, timedelta, timezone
    db, db_lock = _get_runtime_flow_db()
    _ensure_flow_state_tables(db, db_lock)
    now_iso = _flow_now_iso()
    with db_lock:
        c = db.cursor()
        try:
            rows = c.execute(
                "SELECT id, flow_run_id, repo_key, scene_id, step_id, event_seq, payload_json, attempts "
                "FROM flow_pending_dispatches "
                "WHERE status='pending' AND (next_retry_at='' OR next_retry_at <= ?) "
                "ORDER BY created_at ASC LIMIT ?",
                (now_iso, max(1, int(limit or 20))),
            ).fetchall()
        finally:
            try:
                c.close()
            except Exception:
                pass
    retried = 0
    succeeded = 0
    dead = 0
    for r in rows or []:
        oid, rid, rk, sid, step_id, ev_seq, pl_raw, attempts = r
        attempts = int(attempts or 0)
        if is_flow_run_stopped(str(rid or ""), event_seq=int(ev_seq or 0), repo_key=str(rk or "")):
            with db_lock:
                c = db.cursor()
                try:
                    c.execute(
                        "UPDATE flow_pending_dispatches SET status='cancelled', updated_at=? WHERE id=?",
                        (_flow_now_iso(), oid),
                    )
                    db.commit()
                finally:
                    try:
                        c.close()
                    except Exception:
                        pass
            continue
        retried += 1
        try:
            pl = _json.loads(pl_raw or "{}") if isinstance(pl_raw, str) else {}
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
                with db_lock:
                    c = db.cursor()
                    try:
                        c.execute(
                            "UPDATE flow_pending_dispatches SET status='done', updated_at=? WHERE id=?",
                            (_flow_now_iso(), oid),
                        )
                        db.commit()
                    finally:
                        try:
                            c.close()
                        except Exception:
                            pass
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
        with db_lock:
            c = db.cursor()
            try:
                c.execute(
                    "UPDATE flow_pending_dispatches SET status=?, attempts=?, last_error=?, "
                    "next_retry_at=?, updated_at=? WHERE id=?",
                    (next_status, next_attempts, err_msg[:1000], next_at, _flow_now_iso(), oid),
                )
                db.commit()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
    return {"retried": retried, "succeeded": succeeded, "dead": dead}


def record_flow_step_output(repo_key: str, issue_number: int | str, step_id: str,
                            role: str, label: str, summary: str,
                            artifacts: dict | None = None,
                            extra: dict | None = None,
                            *,
                            flow_run_id: str = "",
                            full_output: str = "",
                            event_seq: int = 0,
                            db=None,
                            db_lock=None) -> dict:
    """将步骤的结构化产出按 (run_id, step_id) 行级写入 flow_run_context（唯一事实源）。"""
    import json as _json

    clean_num = str(issue_number or "").lstrip("#").strip()
    rid = str(flow_run_id or "").strip() or (f"issue:{repo_key}:{clean_num}" if (repo_key and clean_num) else "")
    full_text = str(full_output or summary or "").strip()
    condensed_summary, _ = _smart_condense_output(summary or full_text, max_chars=4000)
    art_dict = dict(artifacts or {})
    ext_dict = dict(extra or {})
    now_iso = datetime.now(timezone.utc).isoformat()

    entry = {
        "step_id": step_id,
        "role": role,
        "label": label or role,
        "summary": condensed_summary,
        "artifacts": art_dict,
        "extra": ext_dict,
        "event_seq": int(event_seq or 0),
        "completed_at": now_iso,
    }

    if rid:
        try:
            if db is None or db_lock is None:
                from src.kernel.session_manager import db as _sm_db, db_lock as _sm_lock
                db, db_lock = _sm_db, _sm_lock
            _ensure_flow_run_context_table(db, db_lock)
            with db_lock:
                c = db.cursor()
                c.execute(
                    "DELETE FROM flow_run_context WHERE run_id=? AND step_id=?",
                    (rid, str(step_id)),
                )
                c.execute(
                    "INSERT INTO flow_run_context "
                    "(run_id, step_id, repo_key, issue_number, role, label, summary, full_output, "
                    "output_file, artifacts_json, extra_json, event_seq, completed_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rid,
                        str(step_id),
                        str(repo_key or ""),
                        clean_num,
                        str(role or ""),
                        str(label or role or ""),
                        condensed_summary,
                        full_text[:60000],
                        "",
                        _json.dumps(art_dict, ensure_ascii=False),
                        _json.dumps(ext_dict, ensure_ascii=False),
                        int(event_seq or 0),
                        now_iso,
                    ),
                )
                db.commit()
        except Exception as exc:
            log.warning(f"record flow_run_context failed run={rid} step={step_id}: {exc}")

    return entry


def build_direct_flow_context(repo_key: str, issue_number: int | str,
                              target_step: dict, incoming_edge: dict | None = None,
                              event_snapshot: dict | None = None,
                              *,
                              flow_run_id: str = "",
                              flow_graph: dict | None = None,
                              db=None,
                              db_lock=None) -> dict:
    """为目标步骤拼装分层结构化上下文（run_id 隔离 + 多入边汇合 + 祖先链摘要 + 结构化 artifacts）。"""
    flow_steps = _load_flow_run_steps(
        repo_key,
        issue_number,
        flow_run_id=flow_run_id,
        db=db,
        db_lock=db_lock,
    )

    target_id = str(target_step.get("id") or "")
    upstream_id = str((incoming_edge or {}).get("from") or "")

    # 1. 收集所有已完成的直接上游（支持多分支 Fan-in 汇合）
    direct_upstream_ids: list[str] = []
    if upstream_id:
        direct_upstream_ids.append(upstream_id)
    if isinstance(flow_graph, dict) and target_id:
        for e in (flow_graph.get("edges") or []):
            if str(e.get("to") or "") == target_id:
                src_id = str(e.get("from") or "")
                if src_id and src_id not in direct_upstream_ids:
                    direct_upstream_ids.append(src_id)

    direct_upstreams: list[dict] = []
    for uid in direct_upstream_ids:
        item = flow_steps.get(uid)
        if isinstance(item, dict):
            direct_upstreams.append(item)

    # 2. 收集更早的祖先步骤精简摘要（保留多跳链路全局视野）
    direct_set = set(direct_upstream_ids)
    ancestor_steps: list[dict] = []
    for sid, item in flow_steps.items():
        if sid in direct_set or sid == target_id or not isinstance(item, dict):
            continue
        anc_summary, _ = _smart_condense_output(item.get("summary") or "", max_chars=450)
        ancestor_steps.append({
            "step_id": sid,
            "label": str(item.get("label") or sid),
            "summary": anc_summary,
            "artifacts": dict(item.get("artifacts") or {}),
            "event_seq": int(item.get("event_seq") or 0),
        })

    # 3. 合并上游确定性 artifacts（列表字段如 changed_files 去重并集，标量字段后完成覆盖）
    merged_artifacts: dict = {}
    for item in ancestor_steps + direct_upstreams:
        for k, v in (item.get("artifacts") or {}).items():
            if v in (None, "", [], {}):
                continue
            if isinstance(v, list) and isinstance(merged_artifacts.get(k), list):
                combined = list(merged_artifacts[k])
                for elem in v:
                    if elem not in combined:
                        combined.append(elem)
                merged_artifacts[k] = combined[:30]
            else:
                merged_artifacts[k] = copy.deepcopy(v) if isinstance(v, (list, dict)) else v

    mounted_skills: list[str] = []
    for _sk in list(target_step.get("skills") or []):
        _s = str(_sk or "").strip()
        if _s and _s not in mounted_skills:
            mounted_skills.append(_s)
    _primary_sk = str(target_step.get("skill") or "").strip()
    if _primary_sk and _primary_sk not in mounted_skills:
        mounted_skills.insert(0, _primary_sk)

    raw_pass_ctx = (incoming_edge or {}).get("pass_context")
    pass_context = (
        [str(k).strip() for k in raw_pass_ctx if str(k).strip()]
        if isinstance(raw_pass_ctx, list)
        else None
    )
    ev_snap = dict(event_snapshot or {})
    if repo_key and not ev_snap.get("repo"):
        ev_snap["repo"] = str(repo_key)

    def _budget_int(key: str, default_val: int) -> int:
        raw_b = (target_step.get("context_budget") or {}).get(key)
        if raw_b is None and isinstance(incoming_edge, dict):
            raw_b = incoming_edge.get(key)
        if raw_b is None:
            raw_b = os.environ.get(f"GRAPE_FLOW_{key.upper()}")
        try:
            v = int(raw_b)
            return max(200, min(v, 50000))
        except (TypeError, ValueError):
            return default_val

    context_budget = {
        "max_prompt_chars": _budget_int("max_prompt_chars", 8000),
        "max_body_chars": _budget_int("max_body_chars", 4000),
        "max_upstream_chars": _budget_int("max_upstream_chars", 6000),
        "max_artifacts_chars": _budget_int("max_artifacts_chars", 3000),
    }

    return {
        "mode": "direct_flow_context",
        "flow_run_id": str(flow_run_id or ""),
        "step_id": target_id,
        "step_label": str(target_step.get("label") or "项目主 Agent"),
        "custom_prompt": str(target_step.get("custom_prompt") or ""),
        "capabilities": list(target_step.get("capabilities") or []),
        "loaded_skill": _primary_sk,
        "loaded_skills": mounted_skills,
        "pass_context": pass_context,
        "context_budget": context_budget,
        "upstream_step_id": upstream_id,
        "direct_upstreams": direct_upstreams,
        "ancestor_steps": ancestor_steps,
        "merged_artifacts": merged_artifacts,
        "event_snapshot": ev_snap,
        "all_completed_steps": list(flow_steps.keys()),
    }


def _resolve_skill_description(skill_name: str) -> str:
    """获取技能的一句话摘要：优先查内置目录，再回退读取 SKILL.md frontmatter description。"""
    name = str(skill_name or "").strip()
    if not name:
        return ""
    try:
        from src.domains.runtime.pipeline.flow_modules import BUILTIN_CAPABILITY_SKILLS
        for item in BUILTIN_CAPABILITY_SKILLS:
            if item.get("id") == name and item.get("description"):
                return str(item["description"]).strip()
    except Exception:
        pass
    try:
        from src.kernel.config import SKILLS_DIR
        md_path = os.path.join(SKILLS_DIR, name, "SKILL.md")
        if os.path.isfile(md_path):
            with open(md_path, "r", encoding="utf-8") as f:
                head = f.read(1024)
            m = re.search(r"(?m)^description:\s*(.+)$", head)
            if m:
                return m.group(1).strip().strip("'\"")
    except Exception:
        pass
    return ""


def format_flow_context_prompt(flow_ctx: dict) -> str:
    """将结构化 Flow 上下文渲染为精简、分层的 XML Prompt 段落（指令 / 技能 / 数据隔离）。"""
    if not isinstance(flow_ctx, dict) or not flow_ctx:
        return ""

    blocks: list[str] = []
    budget = flow_ctx.get("context_budget") if isinstance(flow_ctx.get("context_budget"), dict) else {}
    max_prompt_chars = int(budget.get("max_prompt_chars") or 8000)
    max_body_chars = int(budget.get("max_body_chars") or 4000)
    max_upstream_chars = int(budget.get("max_upstream_chars") or 6000)
    max_artifacts_chars = int(budget.get("max_artifacts_chars") or 3000)
    has_workspace = "workspace" in (flow_ctx.get("capabilities") or [])

    # 1. 指令层（可信任务指令；技能发现完全交给引擎原生 .skills 扫描，不在 Prompt 重复注入目录）
    step_label = flow_ctx.get("step_label") or flow_ctx.get("step_id") or "项目主 Agent"
    inst_lines = [f"节点：{step_label}"]
    if flow_ctx.get("custom_prompt"):
        inst_lines.append(str(flow_ctx["custom_prompt"]).strip()[:max_prompt_chars])
    blocks.append("<task_instructions>\n" + "\n".join(inst_lines) + "\n</task_instructions>")

    raw_pass = flow_ctx.get("pass_context")
    pass_set = (
        {str(k).strip() for k in raw_pass if str(k).strip()}
        if isinstance(raw_pass, list)
        else None
    )

    def _allow_ctx(key: str) -> bool:
        return pass_set is None or key in pass_set

    # 2. 触发事件数据层（外部输入隔离，按 pass_context 白名单及 workspace 能力过滤）
    ev = flow_ctx.get("event_snapshot") or {}
    if ev:
        meta_parts: list[str] = []
        if ev.get("event_type"):
            meta_parts.append(f"type: {ev['event_type']}")
        if _allow_ctx("repo.metadata") and ev.get("repo"):
            meta_parts.append(f"repo: {ev['repo']}")
        if ev.get("issue_number"):
            meta_parts.append(f"issue: #{str(ev['issue_number']).lstrip('#')}")
        if ev.get("pr_number"):
            meta_parts.append(f"pr: #{str(ev['pr_number']).lstrip('#')}")
        if has_workspace and _allow_ctx("repo.metadata"):
            if ev.get("base_branch"):
                meta_parts.append(f"base_branch: {ev['base_branch']}")
            if ev.get("work_branch"):
                meta_parts.append(f"work_branch: {ev['work_branch']}")
            if ev.get("target_repo"):
                meta_parts.append(f"target_repo: {ev['target_repo']}")
            if ev.get("head_sha"):
                meta_parts.append(f"head_sha: {str(ev['head_sha'])[:12]}")
        ev_lines: list[str] = []
        if meta_parts:
            ev_lines.append(" | ".join(meta_parts))
        if _allow_ctx("issue.title") and ev.get("title"):
            ev_lines.append(f"title: {str(ev['title'])[:500]}")
        if _allow_ctx("issue.body") and ev.get("body"):
            ev_lines.append("body: |\n  " + str(ev["body"])[:max_body_chars].replace("\n", "\n  "))
        if _allow_ctx("pr.diff") and ev.get("pr_diff_files"):
            diff_files = [str(f) for f in (ev.get("pr_diff_files") or []) if f][:100]
            if diff_files:
                ev_lines.append("pr_diff_files:\n  - " + "\n  - ".join(diff_files))
        a2a_info = ev.get("a2a") if isinstance(ev.get("a2a"), dict) else None
        if a2a_info:
            if _allow_ctx("a2a.source_repo") and a2a_info.get("source_repo"):
                ev_lines.append(f"a2a_source_repo: {a2a_info['source_repo']}")
            if _allow_ctx("a2a.topic") and a2a_info.get("topic"):
                ev_lines.append(f"a2a_topic: {a2a_info['topic']}")
            if a2a_info.get("task_id"):
                ev_lines.append(f"a2a_task_id: {a2a_info['task_id']}")
            if a2a_info.get("correlation_id"):
                ev_lines.append(f"a2a_correlation_id: {a2a_info['correlation_id']} (hop={a2a_info.get('hop_count', 1)})")
            if _allow_ctx("a2a.summary") and a2a_info.get("summary"):
                ev_lines.append(f"a2a_summary: {str(a2a_info['summary'])[:500]}")
            if a2a_info.get("message"):
                ev_lines.append("a2a_message: |\n  " + str(a2a_info["message"])[:max_body_chars].replace("\n", "\n  "))
            if _allow_ctx("a2a.payload") and isinstance(a2a_info.get("payload"), dict) and a2a_info["payload"]:
                try:
                    a2a_pl_txt = json.dumps(a2a_info["payload"], ensure_ascii=False, indent=2)
                except Exception:
                    a2a_pl_txt = str(a2a_info["payload"])
                ev_lines.append("a2a_payload: |\n  " + a2a_pl_txt[:max_artifacts_chars].replace("\n", "\n  "))
        if ev_lines:
            blocks.append("<event_data>\n" + "\n".join(ev_lines) + "\n</event_data>")

    # 3. 上游结构化交付物层（确定性元数据与自然语言解耦）
    merged_art = flow_ctx.get("merged_artifacts") if _allow_ctx("upstream.artifacts") else None
    if isinstance(merged_art, dict) and merged_art:
        try:
            art_txt = json.dumps(merged_art, ensure_ascii=False, indent=2)
        except Exception:
            art_txt = str(merged_art)
        blocks.append("<upstream_artifacts>\n" + art_txt[:max_artifacts_chars] + "\n</upstream_artifacts>")

    # 4. 更早祖先步骤摘要层（仅在连线显式勾选 upstream.ancestors 时注入，避免多跳冗余膨胀）
    ancestors = (flow_ctx.get("ancestor_steps") or []) if (isinstance(pass_set, set) and "upstream.ancestors" in pass_set) else []
    if ancestors:
        anc_lines: list[str] = []
        for anc in ancestors:
            if not isinstance(anc, dict):
                continue
            a_lbl = str(anc.get("label") or anc.get("step_id") or "step")
            a_seq = f" (event #{anc['event_seq']})" if anc.get("event_seq") else ""
            a_sum = str(anc.get("summary") or "").strip()
            if a_sum:
                anc_lines.append(f"- **{a_lbl}**{a_seq}：{a_sum}")
        if anc_lines:
            blocks.append("<ancestor_context>\n" + "\n".join(anc_lines) + "\n</ancestor_context>")

    # 5. 直接上游产出层（支持单上游及多分支 Fan-in 汇合，采用首尾智能压缩 + 完整文件引用）
    direct_ups = (
        (flow_ctx.get("direct_upstreams") or [])
        if (_allow_ctx("upstream.summary") or _allow_ctx("upstream.artifacts"))
        else []
    )
    for up in direct_ups:
        if not isinstance(up, dict):
            continue
        up_lines: list[str] = []
        raw_sum = str(up.get("summary") or "").strip() if _allow_ctx("upstream.summary") else ""
        if raw_sum:
            condensed, was_trimmed = _smart_condense_output(raw_sum, max_chars=max_upstream_chars)
            up_lines.append(condensed)
            if was_trimmed and up.get("event_seq"):
                up_lines.append(f"（完整未截断产出已归档于事件 #{up['event_seq']}）")
        if _allow_ctx("upstream.artifacts") and up.get("artifacts") and not merged_art:
            up_lines.append(f"artifacts: {up['artifacts']}")
        if up_lines:
            up_from = str(up.get("label") or up.get("step_id") or "upstream").replace('"', "'")
            blocks.append(f'<upstream_output from="{up_from}">\n' + "\n".join(up_lines) + "\n</upstream_output>")

    # 6. 合并后的下游交接 / 路由协议（去掉正文排版指令，仅在需要时注入单一结构化尾部块）
    cands = flow_ctx.get("downstream_candidates") or []
    decide_cands = [
        c for c in cands
        if isinstance(c, dict) and c.get("route_mode") == "agent_decide"
    ]
    boundary = build_flow_boundary_prompt(
        has_downstream_agent=bool(cands),
        decide_candidates=decide_cands,
        has_auto_edge=any(isinstance(c, dict) and c.get("route_mode") != "agent_decide" for c in cands),
    )
    if boundary:
        blocks.append(boundary)

    return "\n" + "\n\n".join(blocks) + "\n"


def build_flow_boundary_prompt(
    has_downstream_agent: bool = False,
    decide_candidates: list[dict] | None = None,
    has_auto_edge: bool = False,
) -> str:
    """生成精简的下游交接/路由协议（不限制正文格式，合并尾部 JSON 块）。"""
    decide_list = [c for c in (decide_candidates or []) if isinstance(c, dict)]
    if not has_downstream_agent and not decide_list:
        return ""
    lines = ["<flow_output_contract>"]
    if decide_list:
        lead = (
            "可选条件分支（自动分支将照常流转；可设为 stop / select / parallel / all）："
            if has_auto_edge
            else "请决策下游流转方向（action 可选 stop / select / parallel / all）："
        )
        lines.append(lead)
        for c in decide_list:
            cond = f"（条件：{c['condition']}）" if c.get("condition") else ""
            lines.append(f'- `id="{c.get("id")}"` · {c.get("label")}{cond}')
        lines.append(
            "请在回复末尾附加单个 ```flow_result 代码块（不需要的字段可省略）：\n"
            "- 继续流转：`{\"route\": {\"action\": \"select\", \"targets\": [\"目标节点id\"], \"reason\": \"决策理由\"}, \"artifacts\": {\"verdict\": \"关键结论\", \"branch\": \"...\", \"pr_number\": \"...\"}}`\n"
            "- 决定不继续执行并终止流程：`{\"route\": {\"action\": \"stop\", \"targets\": [], \"reason\": \"终止理由\"}, \"artifacts\": {\"verdict\": \"不执行原因\"}}`\n"
            "```flow_result\n"
            "{\"route\": {\"action\": \"select\", \"targets\": [\"目标节点id\"], \"reason\": \"决策理由\"}, "
            "\"artifacts\": {\"verdict\": \"关键结论\", \"branch\": \"...\", \"pr_number\": \"...\"}}\n```"
        )
    else:
        lines.append(
            "如需向下游透传结构化交付物（如分支名、PR 号、评审结论），可在回复末尾附加：\n"
            '```flow_result\n{"artifacts": {"verdict": "关键结论", "branch": "...", "pr_number": "..."}}\n```\n'
            '若判定当前任务不应继续流转，可显式附加 `"route": {"action": "stop", "targets": [], "reason": "终止理由"}` 终止后续节点。'
        )
    lines.append("</flow_output_contract>")
    return "\n".join(lines)


def validate_flow_edge(src: dict, dst: dict, edges: list[dict] | None = None) -> tuple[bool, str]:
    """严格校验两点之间是否允许建立连线（触发器不可为目标 + 有向无环图检测）。"""
    if not isinstance(src, dict) or not isinstance(dst, dict):
        return False, "节点不存在"
    sid = str(src.get("id") or "")
    did = str(dst.get("id") or "")
    if not sid or not did or sid == did:
        return False, "不能连接节点自身"

    if dst.get("kind") == "trigger":
        return False, "事件监听节点只能作为流程起点，不能作为连线目标"

    # 环路检测（若传入现有 edges，检查添加 sid -> did 后是否成环）
    if edges:
        adj: dict[str, list[str]] = {}
        for e in edges:
            u = str(e.get("from") or "")
            v = str(e.get("to") or "")
            if u and v:
                adj.setdefault(u, []).append(v)
        # 从 did 出发 BFS 看能否回到 sid
        seen: set[str] = {did}
        q = [did]
        while q:
            cur = q.pop(0)
            for nxt in adj.get(cur) or []:
                if nxt == sid:
                    return False, "不允许形成循环连线（工作流必须为无环图）"
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)

    return True, ""


def validate_flow_graph(flow_graph: dict) -> tuple[bool, list[str]]:
    """整图校验：检查所有连线均满足连线契约且整图无环。"""
    fg = normalize_flow_graph(flow_graph)
    node_map = {n["id"]: n for n in fg.get("nodes") or []}
    errors: list[str] = []
    edges = list(fg.get("edges") or [])
    checked: list[dict] = []
    for e in edges:
        src = node_map.get(str(e.get("from") or ""))
        dst = node_map.get(str(e.get("to") or ""))
        if not src or not dst:
            continue
        ok, reason = validate_flow_edge(src, dst, checked)
        if not ok:
            errors.append(f"{src.get('label') or src['id']} → {dst.get('label') or dst['id']}：{reason}")
        else:
            checked.append(e)
    return (len(errors) == 0), errors


BUILTIN_FLOW_SCENE_ID = "builtin"


def build_builtin_flow_graph() -> dict:
    """仓库未自定义画布时使用的内置 Flow 图：收到事件 → 项目主 Agent（挂载内置 VCS Skills）。"""
    nodes: list[dict] = []
    edges: list[dict] = []
    for idx, (ev, _label) in enumerate(TRIGGER_EVENT_TYPES):
        if ev == "manual":
            continue
        tid = f"trigger_{ev}"
        nodes.append({"id": tid, "kind": "trigger", "event_type": ev, "x": 40, "y": 60 + idx * 110})
        edges.append({"id": f"e_{tid}_main", "from": tid, "to": "main_agent"})
    nodes.append({
        "id": "main_agent",
        "kind": "agent_step",
        "label": "项目主 Agent",
        "capabilities": ["workspace"],
        "skills": ["vcs-fetch-attachments", "vcs-create-branch", "vcs-create-pr", "vcs-comment"],
        "x": 320,
        "y": 160,
    })
    return normalize_flow_graph({"version": 1, "mode": "flow", "nodes": nodes, "edges": edges})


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
            all_actions.extend(res.get("action_results") or [])
            ctx = res.get("context") or ctx
            for item in res.get("next_agent_targets") or []:
                sid = str((item.get("step") or {}).get("id") or "")
                if sid and sid not in seen_agents:
                    seen_agents.add(sid)
                    all_agents.append(item)
    return {
        "action_results": all_actions,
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
            "cap_results": [],
            "action_results": [],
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
            _executed_action_ids = {
                str(a.get("step_id") or a.get("node_id") or "")
                for a in (flow_res.get("action_results") or [])
                if isinstance(a, dict)
            }
            _has_unexecuted_downstream = any(
                (x.get("step") or {}).get("enabled") is not False
                and (
                    (x.get("step") or {}).get("kind") == "agent_step"
                    or str((x.get("step") or {}).get("id") or "") not in _executed_action_ids
                )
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
        "cap_results": [],
        "action_results": flow_res.get("action_results") or [],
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


def mark_flow_run_stopped(run_id: str, *, actor: str = "", repo_key: str = "", root_seq: int = 0) -> None:
    """持久化标记指定 Flow Run 已人工终止，确保跨进程阻止并发收尾继续扇出下游节点。"""
    rid = str(run_id or "").strip()
    if not rid:
        return
    record_flow_run_meta(
        rid,
        repo_key=repo_key,
        root_seq=root_seq,
        status="stopped",
        stopped_by=actor,
    )


def _is_run_stopped_in_db(run_id: str) -> bool:
    rid = str(run_id or "").strip()
    if not rid:
        return False
    try:
        db, db_lock = _get_runtime_flow_db()
        _ensure_flow_state_tables(db, db_lock)
        with db_lock:
            c = db.cursor()
            try:
                row = c.execute(
                    "SELECT status FROM flow_runs WHERE run_id=? LIMIT 1",
                    (rid,),
                ).fetchone()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        if row and str(row[0] or "").strip().lower() in ("stopped", "cancelled"):
            return True
    except Exception:
        pass
    return False


def is_flow_run_stopped(run_id: str = "", *, event_seq: int = 0, repo_key: str = "") -> bool:
    """跨进程检查指定 Flow Run（或事件）是否已被人工终止。"""
    rid = str(run_id or "").strip()
    if rid and _is_run_stopped_in_db(rid):
        return True
    if event_seq:
        try:
            ev = None
            if repo_key:
                from src.api.event_store import find_event_by_seq as _find_ev
                ev = _find_ev(repo_key, int(event_seq))
            else:
                db, db_lock = _get_runtime_flow_db()
                with db_lock:
                    c = db.cursor()
                    try:
                        _row = c.execute(
                            "SELECT status, payload FROM events WHERE seq=? LIMIT 1",
                            (int(event_seq),),
                        ).fetchone()
                    finally:
                        try:
                            c.close()
                        except Exception:
                            pass
                if _row:
                    ev = {"status": _row[0] or "", "payload": _row[1] or ""}
            if ev:
                st = str(ev.get("status") or "").strip().lower()
                if st in ("stopped", "cancelled"):
                    return True
                pl = _parse_ev_payload(ev.get("payload"))
                if pl.get("flow_stopped") is True:
                    return True
                ev_rid = str(pl.get("flow_run_id") or "").strip()
                if ev_rid and ev_rid != rid and _is_run_stopped_in_db(ev_rid):
                    return True
        except Exception:
            pass
    return False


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

        # 再处理 action 节点（优先读取真实 flow_action 执行记录，不再仅凭上游完成假报已完成）
        for n in fg_nodes:
            if n.get("kind") != "action":
                continue
            nid = str(n.get("id") or "")
            enabled = n.get("enabled") is not False
            label = str(n.get("label") or nid)
            act_type = str(n.get("action_type") or "")
            if enabled:
                steps_total += 1
            act_pair = ev_by_step_id.get(nid)
            if act_pair:
                a_ev, a_pl = act_pair
                a_seq = int(a_ev.get("seq") or 0)
                st_code = _map_ev_status_to_code(a_ev.get("status"))
                if st_code == 2 and enabled:
                    steps_completed += 1
                elif st_code == 3 and enabled:
                    has_failed = True
                    steps_failed += 1
                ar_obj = a_pl.get("action_result") if isinstance(a_pl.get("action_result"), dict) else {}
                step_states[nid] = {
                    "id": nid,
                    "kind": "action",
                    "action_type": act_type,
                    "label": label,
                    "status": st_code,
                    "seq": a_seq,
                    "started_at": a_ev.get("created_at") or "",
                    "completed_at": a_ev.get("completed_at") or a_ev.get("created_at") or "",
                    "duration": a_ev.get("duration"),
                    "summary": str(a_ev.get("summary") or ("执行成功" if st_code == 2 else "执行失败")),
                    "result": str(a_ev.get("result") or "")[:3000],
                    "error": str(ar_obj.get("error") or ""),
                }
            else:
                in_edges = [e for e in fg_edges if str(e.get("to") or "") == nid]
                upstream_done = any(
                    (step_states.get(str(e.get("from") or "")) or {}).get("status") == 2
                    for e in in_edges
                )
                step_states[nid] = {
                    "id": nid,
                    "kind": "action",
                    "action_type": act_type,
                    "label": label,
                    "status": 0,
                    "seq": 0,
                    "started_at": "",
                    "completed_at": "",
                    "duration": None,
                    "summary": "未记录插件执行结果（请查看最新一次运行）" if upstream_done else "等待上游完成",
                    "result": "",
                    "error": "",
                }

        if not current_step_label:
            current_step_label = first_agent_label or "项目主 Agent"

        enabled_node_ids = {
            str(n.get("id") or "")
            for n in fg_nodes
            if n.get("kind") in ("agent_step", "action") and n.get("enabled") is not False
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
