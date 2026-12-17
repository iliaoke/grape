"""Git bundle archive & restore helpers extracted from repogit.py."""
from __future__ import annotations

import os


def bundle_create(wt_dir: str, bundle_path: str, token: str = "", *, run_git=None, timeout: int = 120) -> tuple:
    if run_git is None:
        from src.domains.runtime.engine.repogit import _run_git
        run_git = _run_git
    r = run_git(["-C", wt_dir, "bundle", "create", bundle_path, "HEAD"], token=token, timeout=timeout)
    if r is None:
        return False, "git exec failed"
    if r.returncode != 0:
        return False, (r.stderr or "")[:300]
    return True, ""


def bundle_verify(wt_dir: str, bundle_path: str, token: str = "", *, run_git=None) -> bool:
    if run_git is None:
        from src.domains.runtime.engine.repogit import _run_git
        run_git = _run_git
    r = run_git(["-C", wt_dir, "bundle", "verify", bundle_path], token=token)
    return r is not None and r.returncode == 0


def fetch_from_bundle(wt_dir: str, bundle_path: str, token: str = "", *, run_git=None, timeout: int = 120) -> tuple:
    if run_git is None:
        from src.domains.runtime.engine.repogit import _run_git
        run_git = _run_git
    r = run_git(["-C", wt_dir, "fetch", bundle_path], token=token, timeout=timeout)
    if r is None:
        return False, "git exec failed"
    if r.returncode != 0:
        return False, (r.stderr or "")[:300]
    return True, ""


def latest_archived_bundle(repo_key: str, issue_num, agent_type: str = "", *, log=None) -> str:
    try:
        from src.domains.runtime.engine.worktree_guard import (
            BUNDLE_NAME,
            load_reset_record,
            reset_archive_root,
        )
        cands = []
        rec = load_reset_record(repo_key, issue_num, agent_type) if agent_type else None
        if rec and rec.get("bundle_path"):
            p = rec["bundle_path"]
            if os.path.isfile(p):
                cands.append((os.path.getmtime(p), p))
        if agent_type:
            root = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
            if os.path.isdir(root):
                for name in os.listdir(root):
                    p = os.path.join(root, name, BUNDLE_NAME)
                    if os.path.isfile(p):
                        cands.append((os.path.getmtime(p), p))
        return max(cands)[1] if cands else ""
    except Exception as e:
        if log is not None:
            log.debug(f"latest_archived_bundle failed ({repo_key}#{issue_num}): {e}")
        return ""
