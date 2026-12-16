"""VCS 来源仓归档拉取（GitCode / GitHub）。"""
from __future__ import annotations

import urllib.parse

from src.kernel.config import log

_GITCODE_API_TIMEOUT_SEC = 30
_GITHUB_API_TIMEOUT_SEC = 30
_ARCHIVE_TIMEOUT_SEC = 60
_MIN_ARCHIVE_BYTES = 100


def _gitcode_v5_get(path: str, token: str) -> dict:
    import requests
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(
        f"https://gitcode.com/api/v5{path}",
        headers=headers,
        timeout=_GITCODE_API_TIMEOUT_SEC,
    )
    if resp.status_code >= 400:
        log.warning(f"gitcode v5 GET {path} 失败: HTTP {resp.status_code}")
        raise RuntimeError(f"GitCode API GET {path} 失败（{resp.status_code}）")
    return resp.json() if resp.text.strip() else {}


def _gitcode_branch_tip(repo_path: str, branch: str, token: str) -> str:
    br = _gitcode_v5_get(
        f"{repo_path}/branches/{urllib.parse.quote(branch, safe='')}", token
    )
    head_sha = str(((br.get("commit") or {}).get("sha")) or "").strip()
    if not head_sha:
        raise RuntimeError(f"读取来源仓 HEAD sha 失败（分支 {branch}）")
    return head_sha


def _download_gitcode_archive(owner: str, repo: str, branch: str, token: str) -> bytes:
    import requests
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    url = (
        f"https://raw.gitcode.com/{urllib.parse.quote(owner, safe='')}"
        f"/{urllib.parse.quote(repo, safe='')}"
        f"/archive/refs/heads/{urllib.parse.quote(branch, safe='')}.zip"
    )
    resp = requests.get(url, headers=headers, timeout=_ARCHIVE_TIMEOUT_SEC, allow_redirects=True)
    if resp.status_code >= 400:
        raise RuntimeError(f"下载来源仓归档失败（{resp.status_code}）: {url}")
    if len(resp.content or b"") < _MIN_ARCHIVE_BYTES:
        raise RuntimeError("来源仓归档为空或过小")
    return resp.content


def _gitcode_snapshot(owner: str, repo: str, branch: str, token: str, attempts: int = 2) -> tuple:
    repo_path = (
        f"/repos/{urllib.parse.quote(owner, safe='')}"
        f"/{urllib.parse.quote(repo, safe='')}"
    )
    if branch:
        branch_used = branch
    else:
        info = _gitcode_v5_get(repo_path, token)
        branch_used = str(info.get("default_branch") or "").strip() or "main"
    for _ in range(max(1, attempts)):
        sha_a = _gitcode_branch_tip(repo_path, branch_used, token)
        archive = _download_gitcode_archive(owner, repo, branch_used, token)
        sha_b = _gitcode_branch_tip(repo_path, branch_used, token)
        if sha_a == sha_b:
            return branch_used, sha_a, archive
    raise RuntimeError(f"来源仓分支 {branch_used} 在快照读取期间持续推进，请稍后重试")


def _github_head(owner: str, repo: str, token: str, branch: str = "") -> tuple:
    import requests
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = (
        f"https://api.github.com/repos/{urllib.parse.quote(owner, safe='')}"
        f"/{urllib.parse.quote(repo, safe='')}"
    )
    if branch:
        _branch = branch
    else:
        resp = requests.get(base, headers=headers, timeout=_GITHUB_API_TIMEOUT_SEC)
        if resp.status_code >= 400:
            raise RuntimeError(f"GitHub API 读取仓库信息失败（{resp.status_code}）")
        _branch = str(resp.json().get("default_branch") or "").strip() or "main"
    resp = requests.get(
        f"{base}/commits/{urllib.parse.quote(_branch, safe='')}",
        headers=headers,
        timeout=_GITHUB_API_TIMEOUT_SEC,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"GitHub API 读取 HEAD sha 失败（{resp.status_code}）")
    head_sha = str((resp.json().get("sha")) or "").strip()
    if not head_sha:
        raise RuntimeError(f"读取来源仓 HEAD sha 失败（分支 {_branch}）")
    return _branch, head_sha


def _download_github_archive(owner: str, repo: str, ref: str, token: str) -> bytes:
    import requests
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = (
        f"https://api.github.com/repos/{urllib.parse.quote(owner, safe='')}"
        f"/{urllib.parse.quote(repo, safe='')}"
        f"/zipball/{urllib.parse.quote(ref, safe='')}"
    )
    resp = requests.get(url, headers=headers, timeout=_ARCHIVE_TIMEOUT_SEC, allow_redirects=True)
    if resp.status_code >= 400:
        raise RuntimeError(f"下载来源仓归档失败（{resp.status_code}）: {url}")
    if len(resp.content or b"") < _MIN_ARCHIVE_BYTES:
        raise RuntimeError("来源仓归档为空或过小")
    return resp.content
