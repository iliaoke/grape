"""Flow 内置能力 Skill 目录与打包器（全 Skill 化架构）。

所有外部平台动作与节点能力统一通过标准 Skill（.grape/skills/<id>/SKILL.md + scripts/run.py）
挂载到主 Agent 节点，由引擎随任务物化到工作区供 AI 自主调用。
"""
from __future__ import annotations

import json
import os
from typing import Any

# 内置能力 Skill 目录（挂载在主 Agent 节点的 skills 列表中，由引擎物化到 .skills/<id>/ 供 AI 自主调用）
BUILTIN_CAPABILITY_SKILLS: list[dict[str, Any]] = [
    {"id": "vcs-comment", "label": "发表评论", "icon": "💬", "category": "vcs", "description": "给 Issue / PR 发表 Markdown 评论"},
    {"id": "vcs-label", "label": "打标签", "icon": "🏷️", "category": "vcs", "description": "给 Issue / PR 添加标签"},
    {"id": "vcs-fetch-comments", "label": "读评论", "icon": "📥", "category": "vcs", "description": "拉取 Issue / PR 历史评论"},
    {"id": "vcs-fetch-attachments", "label": "读附件", "icon": "📎", "category": "vcs", "description": "提取 Issue 正文与评论附件链接"},
    {"id": "vcs-create-branch", "label": "建分支", "icon": "🌿", "category": "vcs", "description": "创建并切换到新开发分支"},
    {"id": "vcs-create-pr", "label": "提 PR", "icon": "🔀", "category": "vcs", "description": "推送分支并创建 Pull Request"},
    {"id": "vcs-merge-pr", "label": "合并 PR", "icon": "✅", "category": "vcs", "description": "合并指定 Pull Request"},
    {"id": "vcs-create-issue", "label": "创建 Issue", "icon": "📝", "category": "vcs", "description": "在当前仓库创建跟进 Issue"},
    {"id": "http-post", "label": "HTTP POST", "icon": "📡", "category": "integration", "description": "向外部 Webhook 发送 HTTP POST 通知"},
    {"id": "register-deploy-url", "label": "登记部署", "icon": "🌐", "category": "deploy", "description": "登记预览或生产部署地址"},
    {"id": "manual-approval", "label": "手动批准", "icon": "✋", "category": "approval", "description": "发起人工批准请求并等待在需求中心批准或拒绝"},
    {"id": "a2a-send", "label": "跨仓 A2A", "icon": "🤝", "category": "integration", "description": "通过标准 A2A (JSON-RPC 2.0) 协议向其他仓库主 AI 发送消息并触发其流程"},
]

# 仅保留底层环境开关（代码仓工作区）；其余能力统一由 BUILTIN_CAPABILITY_SKILLS 提供
AGENT_CAPABILITY_MODULES: list[dict[str, Any]] = [
    {"id": "workspace", "label": "代码仓库", "icon": "📂", "phase": "env"},
]


def list_builtin_capability_skills() -> list[dict[str, Any]]:
    """返回所有内置能力 Skill 元数据列表。"""
    return json.loads(json.dumps(BUILTIN_CAPABILITY_SKILLS, ensure_ascii=False))


def list_agent_capabilities() -> list[dict[str, Any]]:
    """返回可挂载到主 Agent 节点的运行环境开关列表。"""
    return json.loads(json.dumps(AGENT_CAPABILITY_MODULES, ensure_ascii=False))


def pack_builtin_skill_files(skill_names: list[str] | None) -> dict[str, dict[str, str]]:
    """从本地 SKILLS_DIR 读取指定技能包的全部文本文件（SKILL.md + scripts/*.py 等），用于随任务下发物化。"""
    from src.kernel.config import SKILLS_DIR

    packed: dict[str, dict[str, str]] = {}
    if not skill_names:
        return packed
    seen: set[str] = set()
    for raw in skill_names:
        name = str(raw or "").strip()
        if not name or name in seen or "/" in name or "\\" in name or ".." in name:
            continue
        seen.add(name)
        sdir = os.path.join(SKILLS_DIR, name)
        if not os.path.isdir(sdir):
            continue
        files: dict[str, str] = {}
        for root, dirs, names in os.walk(sdir):
            dirs[:] = [d for d in dirs if d != "__pycache__" and not d.startswith(".")]
            for fn in names:
                if fn.endswith((".pyc", ".pyo")):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, sdir).replace("\\", "/")
                try:
                    with open(full, "r", encoding="utf-8") as f:
                        files[rel] = f.read()
                except Exception:
                    pass
        if files:
            packed[name] = files
    return packed
