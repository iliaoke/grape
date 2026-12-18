# -*- coding: utf-8 -*-
"""Flow 图模型、校验、归一化与路由决策纯函数内核（零 DB 依赖）。"""
from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any

log = logging.getLogger("devops-bot")

TRIGGER_EVENT_METADATA = (
    {"value": "issue_opened", "label": "监听 Issue", "icon": "📥"},
    {"value": "issue_comment", "label": "监听 Issue 评论", "icon": "💬"},
    {"value": "pull_request_opened", "label": "监听 PR", "icon": "🔀"},
    {"value": "note_hook_pr", "label": "监听 PR 评论", "icon": "💭"},
    {"value": "pull_request_merged", "label": "PR 合并", "icon": "🚀"},
    {"value": "a2a_message", "label": "监听跨仓 A2A", "icon": "🤝"},
    {"value": "manual", "label": "手动触发", "icon": "▶"},
)

CONTEXT_KEY_METADATA = (
    {"key": "issue.title", "label": "Issue 标题"},
    {"key": "issue.body", "label": "Issue 正文"},
    {"key": "pr.diff", "label": "PR Diff"},
    {"key": "upstream.summary", "label": "上游结论"},
    {"key": "upstream.ancestors", "label": "更早祖先摘要"},
    {"key": "upstream.artifacts", "label": "上游产物"},
    {"key": "repo.metadata", "label": "仓库元信息"},
    {"key": "a2a.source_repo", "label": "A2A 来源仓库"},
    {"key": "a2a.topic", "label": "A2A 主题"},
    {"key": "a2a.summary", "label": "A2A 摘要"},
    {"key": "a2a.payload", "label": "A2A 结构化数据"},
)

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


def normalize_flow_graph(flow_graph: dict | None, *, _allow_branch_graphs: bool = True) -> dict:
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
            if isinstance(raw_caps, list):
                caps = list(dict.fromkeys(str(c).strip() for c in raw_caps if str(c).strip()))
            else:
                caps = ["workspace"] if raw.get("needs_workspace") is True else []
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

    result: dict[str, Any] = {
        "version": int(fg.get("version") or 1),
        "mode": "flow",
        "main_agent": norm_main,
        "nodes": norm_nodes,
        "edges": norm_edges,
    }
    if _allow_branch_graphs:
        active_branch = str(fg.get("active_branch") or "").strip()
        if active_branch:
            result["active_branch"] = active_branch
        raw_bg = fg.get("branch_graphs")
        if isinstance(raw_bg, dict) and raw_bg:
            norm_bg: dict[str, dict] = {}
            for bname, bgraph in raw_bg.items():
                bk = str(bname or "").strip()
                if not bk or not isinstance(bgraph, dict) or not bgraph.get("nodes"):
                    continue
                norm_bg[bk] = normalize_flow_graph(bgraph, _allow_branch_graphs=False)
            if norm_bg:
                result["branch_graphs"] = norm_bg
    return result


def resolve_branch_flow_graph(flow_graph: dict | None, branch: str = "") -> dict:
    """按目标分支解析对应的 Flow 图；未配置分支独立画布时回落到顶层默认画布。"""
    fg = normalize_flow_graph(flow_graph)
    bk = str(branch or "").strip()
    if bk:
        bg = fg.get("branch_graphs")
        if isinstance(bg, dict) and isinstance(bg.get(bk), dict):
            resolved = copy.deepcopy(bg[bk])
            resolved["active_branch"] = bk
            return resolved
    return fg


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
        "next_agent_targets": next_agent_targets,
        "route_decision": decision,
        "context": dict(context) if isinstance(context, dict) else {},
    }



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
        if ev in ("manual", "pull_request_opened", "note_hook_pr", "pull_request_merged"):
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


