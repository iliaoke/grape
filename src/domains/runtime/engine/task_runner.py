"""Unified TaskRunner core shared by direct, remote, and cloud execution paths.

Consolidates the three historically duplicated execution stages into one
authoritative contract:
1. `prepare_task_env`: injects skill/VCS/Flow/A2A/secret env vars consistently
   across direct, remote, and cloud modes.
2. `finalize_flow_completion`: runs Flow post-completion and persists failed
   completions to the `flow_pending_dispatches` outbox with `_outbox_kind="post_completion"`.
3. `run_stream`: unified execution facade over `executor.stream_agent`.
"""
from __future__ import annotations

import json
import os
from typing import Any

from src.kernel.config import log

_FLOW_A2A_ENV_MAP = (
    ("flow_run_id", "GRAPE_FLOW_RUN_ID"),
    ("flow_step_id", "GRAPE_FLOW_STEP_ID"),
    ("scene_id", "GRAPE_SCENE_ID"),
    ("a2a_correlation_id", "GRAPE_A2A_CORRELATION_ID"),
    ("a2a_hop_count", "GRAPE_A2A_HOP_COUNT"),
    ("a2a_task_id", "GRAPE_A2A_TASK_ID"),
    ("a2a_source_repo", "GRAPE_A2A_SOURCE_REPO"),
)


def _as_dict(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


class TaskRunner:
    """Single execution runner facade unifying direct, remote, and cloud modes."""

    def __init__(self, mode: str = "direct") -> None:
        self.mode = mode

    @staticmethod
    def prepare_task_env(
        env: dict,
        *,
        mode: str = "direct",
        workspace: str = "",
        engine_name: str = "",
        repo_key: str = "",
        issue_id: str | int = "",
        pr_number: str | int = "",
        event_type: str = "",
        vcs_token: str = "",
        server_url: str = "",
        task_id: str = "",
        event_seq: str | int = "",
        task: dict | None = None,
        evt: dict | None = None,
        load_local_secrets: bool = True,
    ) -> dict:
        """Populate canonical GRAPE_* / skill / Flow / A2A / secret env vars in-place."""
        if not isinstance(env, dict):
            return {}
        task_obj = task if isinstance(task, dict) else {}
        evt_obj = evt if isinstance(evt, dict) else {}
        evt_payload = _as_dict(evt_obj.get("payload"))
        task_ee = _as_dict(task_obj.get("env_extra"))

        if workspace:
            try:
                from src.domains.runtime.engine.skill_materialize import (
                    _normalize_engine_key,
                    resolve_external_opencode_config_dir,
                    resolve_workspace_skill_dir,
                )
                eng = str(engine_name or "").strip()
                skill_dir = resolve_workspace_skill_dir(workspace, eng)
                if not os.path.isdir(skill_dir):
                    fallback_sd = os.path.join(workspace, ".skills")
                    if os.path.isdir(fallback_sd):
                        skill_dir = fallback_sd
                if os.path.isdir(skill_dir):
                    env.setdefault("DEVOPS_SKILLS_DIR", skill_dir)
                if _normalize_engine_key(eng) == "opencode":
                    ext_oc_dir = resolve_external_opencode_config_dir(workspace)
                    if ext_oc_dir and os.path.isdir(ext_oc_dir):
                        env["OPENCODE_CONFIG_DIR"] = ext_oc_dir
            except Exception as exc:
                log.debug(f"TaskRunner[{mode}]: workspace skill env skipped: {exc}")

        rk = str(repo_key or task_obj.get("repo_key") or env.get("REPO_FULL_NAME") or "").strip()
        if rk:
            env.setdefault("GRAPE_REPO_KEY", rk)

        inum = str(issue_id or task_obj.get("issue_id") or "").lstrip("#").strip()
        if inum.isdigit() and inum != "0":
            env.setdefault("GRAPE_ISSUE_NUMBER", inum)

        pnum = str(pr_number or "").lstrip("#").strip()
        if not pnum:
            try:
                from src.kernel.pr_scope import normalize_pr_number, pr_number_from_env_extra
                pnum = (
                    normalize_pr_number(task_obj.get("pr_number"))
                    or pr_number_from_env_extra(env)
                    or pr_number_from_env_extra(task_obj.get("env_extra"))
                    or ""
                )
            except Exception:
                pnum = ""
        if pnum and pnum != "0":
            env.setdefault("GRAPE_PR_NUMBER", pnum)

        ev_type = str(
            event_type
            or evt_obj.get("type")
            or task_obj.get("event_type")
            or env.get("DEVOPS_EVENT_TYPE")
            or ""
        ).strip().lower()
        if (
            "pull_request" in ev_type
            or "merge_request" in ev_type
            or ev_type.startswith("pr")
            or "_pr_" in ev_type
            or (pnum and pnum != "0" and not (inum.isdigit() and inum != "0"))
        ):
            env.setdefault("GRAPE_TARGET_TYPE", "pr")
        elif inum.isdigit() and inum != "0":
            env.setdefault("GRAPE_TARGET_TYPE", "issue")

        tok = str(
            vcs_token
            or task_obj.get("repo_gitcode_token")
            or task_obj.get("user_gitcode_token")
            or ""
        ).strip()
        if tok:
            env.setdefault("GRAPE_VCS_TOKEN", tok)

        srv = str(
            server_url
            or task_obj.get("server_url")
            or env.get("GRAPE_SERVER_URL")
            or os.environ.get("RUNTIME_SERVER_URL")
            or ("http://127.0.0.1:3000" if mode == "direct" else "")
        ).strip()
        if srv:
            env.setdefault("GRAPE_SERVER_URL", srv)

        tid = str(task_id or task_obj.get("id") or "").strip()
        if tid:
            env.setdefault("GRAPE_TASK_ID", tid)

        eseq = str(event_seq or task_obj.get("event_seq") or "").strip()
        if eseq and eseq != "0":
            env.setdefault("GRAPE_EVENT_SEQ", eseq)

        for fk, ek in _FLOW_A2A_ENV_MAP:
            fv = str(
                evt_obj.get(fk)
                or evt_payload.get(fk)
                or task_obj.get(fk)
                or task_ee.get(ek)
                or env.get(ek)
                or ""
            ).strip()
            if fv:
                env.setdefault(ek, fv)

        if load_local_secrets and rk:
            try:
                from src.domains.mgmt.routes.settings import load_repo_secrets
                for sk, sv in (load_repo_secrets(rk) or {}).items():
                    if sk and sv:
                        env.setdefault(sk, sv)
            except Exception:
                pass

        return env

    @staticmethod
    def finalize_flow_completion(
        flow_graph: dict | None,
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
        flow_run_id: str = "",
        source_tag: str = "task_runner",
    ) -> dict | None:
        """Run Flow post-completion; enqueue outbox retry on transient failure."""
        if not flow_graph:
            return None
        try:
            from src.domains.runtime.pipeline.flow_orchestrator import run_flow_post_completion
            return run_flow_post_completion(
                flow_graph,
                scene_id,
                step_id,
                repo_key=repo_key or "",
                repository=repository or repo_key or "",
                issue_id=issue_id or "",
                issue_num=issue_num or "",
                pr_num=pr_num or "",
                title=title or "",
                account=account or "",
                agent_type=agent_type or "",
                task_id=task_id or "",
                event_seq=int(event_seq or 0),
                result_text=result_text or "",
                summary_text=summary_text or "",
                token=token or "",
                source_tag=source_tag,
            )
        except Exception as exc:
            log.warning(f"{source_tag}: flow post-completion failed seq={event_seq}: {exc}")
            try:
                from src.domains.runtime.pipeline.flow_orchestrator import enqueue_flow_pending_dispatch
                enqueue_flow_pending_dispatch(
                    flow_run_id=str(flow_run_id or (f"run_{event_seq}" if event_seq else "")),
                    repo_key=repo_key or "",
                    scene_id=scene_id or "",
                    step_id=step_id or "",
                    event_seq=int(event_seq or 0),
                    payload={
                        "_outbox_kind": "post_completion",
                        "issue_id": issue_id or "",
                        "issue_num": str(issue_num or ""),
                        "pr_num": str(pr_num or ""),
                        "title": title or "",
                        "account": account or "",
                        "repository": repository or repo_key or "",
                        "agent_type": agent_type or "",
                        "task_id": task_id or "",
                        "result_text": (result_text or "")[:12000],
                        "summary_text": (summary_text or "")[:4000],
                    },
                    error=str(exc),
                )
            except Exception as ob_err:
                log.debug(f"{source_tag}: flow outbox enqueue failed seq={event_seq}: {ob_err}")
            return None

    def run_stream(self, *args, **kwargs):
        from src.domains.runtime.agents.executor import stream_agent
        return stream_agent(*args, **kwargs)
