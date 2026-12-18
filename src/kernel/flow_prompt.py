from __future__ import annotations

import json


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
