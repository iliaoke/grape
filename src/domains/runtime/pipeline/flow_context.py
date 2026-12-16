# -*- coding: utf-8 -*-
"""Flow 结构化步骤上下文存储、产物抽取与 XML 分层 Prompt 渲染内核。"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

from src.domains.runtime.pipeline.flow_graph import (
    DEFAULT_CONTEXT_KEYS,
    normalize_flow_graph,
)

log = logging.getLogger("devops-bot")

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

    # 5. 路由决策摘要
    if isinstance(route_decision, dict) and route_decision.get("action"):
        artifacts["route_action"] = str(route_decision.get("action"))
        if route_decision.get("reason"):
            artifacts["route_reason"] = str(route_decision.get("reason"))[:300]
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


