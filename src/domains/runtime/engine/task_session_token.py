# -*- coding: utf-8 -*-
"""任务会话 Token 快照同步、跨进程轮换锁与执行期自愈续签模块。"""
from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.runtime_db import rt_db as _rt_db


def _svc():
    from src.domains.runtime.engine import service as _s
    return _s


# ===== Issue #990：任务会话 token 快照同步（自 arch 线移植，2026-11-12）=====
# `GET /api/runtime/tasks/{id}/env` 依赖 sync_task_session_token 保证「shell 环境快照」
# 与「运行时注入值」一致；本线合并时只带进了调用方，缺实现 → 该端点 500 →
# 远端 worker 取不到 env、引擎不启动，任务被误报为 "task timed out after 3600s"。
_SESSION_TOKEN_LOCK_TIMEOUT = 10  # 秒：同任务跨进程轮换锁等待上限
# Issue #5248：执行期自愈窗口——快照 token 剩余有效期不足该秒数时，执行前同步即
# 主动轮换并回写快照，避免长任务跑到 TTL 边界后才 401。
# <undecided: 需要任务执行时长 p99 与 token TTL 的余量实测；未测值不得作线上默认，
# 故缺省关闭执行期自愈（None = 仅在 token 失效时轮换），由
# GRAPE_SESSION_TOKEN_RENEW_WINDOW=<秒> 显式启用>
_SESSION_TOKEN_RENEW_WINDOW: int | None = (
    int(os.environ["GRAPE_SESSION_TOKEN_RENEW_WINDOW"])
    if (os.environ.get("GRAPE_SESSION_TOKEN_RENEW_WINDOW") or "").strip()
    else None)


def _session_token_remaining(token: str) -> int | None:
    """返回会话 token 剩余有效秒数（无效/已过期/无法解析 → None）。"""
    if not token:
        return None
    try:
        from src.kernel.auth_sdk.auth_token import inspect_session_token
        state = inspect_session_token(token) or {}
        if state.get("status") != "valid":
            return None
        exp = int(state.get("expires_at") or 0)
        if not exp:
            return None
        return max(0, exp - int(time.time()))
    except Exception:
        return None
# Issue #990 复审：GET_LOCK 是连接级锁，连接一断就释放，因此这条专用连接可以**跨次复用**。
# guard 保证「同进程内一次只有一个线程持锁」——同一连接上对同名 GET_LOCK 会重入计数。
_lock_conn_state: dict = {"conn": None, "guard": threading.Lock()}

class _TaskTokenLockSkipped(Exception):
    """已存在未结束事务，无法取得 SQLite 写锁：本轮同步 fail-closed（不触碰调用方事务）。"""


def _locked_connection():
    """取复用的专用锁连接（失效则重建）。失败返回 None（调用方 fail-closed）。"""
    conn = _lock_conn_state.get("conn")
    if conn is not None:
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            return conn
        except Exception as e:
            log.warning(f"sync_task_session_token: lock conn unhealthy, reconnecting: {e}")
            try:
                conn.close()
            except Exception:
                pass
            _lock_conn_state["conn"] = None
    factory = getattr(db, "dedicated_connection", None)
    if factory is None:
        log.warning("sync_task_session_token: mysql backend without dedicated_connection; "
                    "cannot serialize cross-process token rotation")
        return None
    try:
        conn = factory()
    except Exception as e:
        log.warning(f"sync_task_session_token: dedicated lock conn failed: {e}")
        return None
    _lock_conn_state["conn"] = conn
    return conn


def _session_token_lock_name(task_id: str) -> str:
    """MySQL 命名锁名（≤64 字符）：按库名隔离，避免同一 MySQL 实例多环境互相排队。"""
    dbname = "default"
    try:
        from src.kernel.mysql_compat import mysql_config
        dbname = (mysql_config().get("database") or "default")
    except Exception:
        pass
    # MySQL 锁名长度上限 64；task_id 通常 < 32，库名截断兜底。
    return ("grape_sess_tk_%s_%s" % (task_id, dbname))[:64]


def _acquire_task_token_lock(task_id: str):
    """在复用的池外专用连接上获取 MySQL 服务器级命名锁（跨进程串行化）。

    为什么不用 ``SELECT ... FOR UPDATE``：``src/mysql_compat.py`` 对任何 SELECT
    执行后立即 ``commit()``，行锁随即释放，多 worker 仍可并发轮换互相作废旧 token。
    GET_LOCK 是连接级、服务器级互斥，且锁连接独立于业务连接，可稳定覆盖读+轮换+回写
    整个临界区（对应 QA 建议的「分布式锁」方案）。

    返回 (locked_conn, lock_name)；获取失败返回 (None, "")，调用方必须 fail-closed。
    进程内的 guard 先串行化（同一连接重入计数会漏释放），再用 GET_LOCK 跨进程互斥。
    """
    guard = _lock_conn_state["guard"]
    if not guard.acquire(timeout=_SESSION_TOKEN_LOCK_TIMEOUT):
        log.warning("sync_task_session_token: in-process token lock busy; fail closed without rotating")
        return None, ""
    try:
        dconn = _locked_connection()
        if dconn is None:
            guard.release()
            return None, ""
        lock_name = _session_token_lock_name(task_id)
        try:
            cur = dconn.cursor()
            cur.execute("SELECT GET_LOCK(%s, %s)", (lock_name, _SESSION_TOKEN_LOCK_TIMEOUT))
            row = cur.fetchone()
            if not row or row[0] != 1:
                log.warning(f"sync_task_session_token: mysql named lock not acquired ({lock_name}); "
                            "fail closed without rotating")
                guard.release()
                return None, ""
            return dconn, lock_name
        except Exception as e:
            log.warning(f"sync_task_session_token: mysql named lock error ({lock_name}): {e}")
            _drop_locked_connection()
            guard.release()
            return None, ""
    except Exception:
        guard.release()
        raise


def apply_synced_session_token(task: dict, token: str) -> bool:
    """把 claim 时同步出的有效 token 回填到返回给执行端的任务 env 快照（Issue #6513）。

    ``claim`` 在读取任务行之后才调用 ``sync_task_session_token``；轮换会把旧 token 立即
    作废并只回写 DB，若不回填 ``task["env_extra"]``，claim 响应里仍是刚被吊销的旧值，
    执行端据此注入 shell 即报 ``Session token was revoked``。``token`` 为空（同步失败）
    时不改动，避免抹掉可能仍有效的快照值。返回是否写入。
    """
    if not isinstance(task, dict) or not token:
        return False
    env = task.get("env_extra")
    if not isinstance(env, dict):
        return False
    env["GRAPE_SESSION_TOKEN"] = token
    return True


def sync_task_session_token(task_id: str, force: bool = False,
                            renew_window: int | None = 0) -> str:
    """同步任务的会话 token：保证 shell 环境快照与运行时注入值一致（Issue #990）。

    `agent_tasks.env_extra` 是任务创建时的 shell 环境快照；运行时进程执行前会经
    `GET /tasks/{id}/env` 刷新 env。若两端各自签发 token，快照会保留旧值 → Agent 用
    旧 token 调 grape 全量 401。

    规则：
    - 快照 token 有效（session_key / repo_key / agent_type 匹配且未过期）→ 原样返回，不轮换；
    - 失效或作用域不匹配 → 在同一事务内作废旧 token、签发新 token 并回写
    - ``force=True``（人工重派）：即使快照 token 仍有效也强制轮换。重派要重新拉起
      任务，旧进程手里的 token 必须立刻失效，否则「重派成功但还用着旧 token」的
      现象会继续存在；force 只挂在重派路径上，普通执行前同步仍按有效即复用。
    - ``renew_window>0``（Issue #5248 执行期自愈）：有效但剩余 TTL 不足该秒数时主动
      轮换并回写，避免任务执行到 TTL 边界后 CLI/API 全量 401；window=0 保持旧语义。
      `agent_tasks.env_extra`，使快照与运行时注入值保持一致。

    跨进程原子性：SQLite 用 ``BEGIN IMMEDIATE`` 取库级写锁；MySQL 用池外专用连接上的
    ``GET_LOCK`` 命名锁串行化（服务端多 worker 运行，线程级 ``db_lock`` 不足以覆盖跨进程
    竞争；兼容层的 ``FOR UPDATE`` 会被 SELECT 后自动 commit 提前放锁，故不可用）。锁不可
    获取时 fail-closed 返回空串。过期、签发、快照回写共享同一事务；任一步失败即回滚并
    返回空串，绝不返回未落库的新 token。

    返回同步后的 token；任务不存在、无仓库/agent 上下文、取锁失败或持久化失败时返回空串。
    """
    if not task_id:
        return ""
    from src.kernel.auth_sdk.auth_token import verify_session_token, rotate_session_token
    from src.kernel.session_manager import _is_mysql_backend
    is_mysql = _is_mysql_backend()
    lock_conn, lock_name = (None, "")
    if is_mysql:
        lock_conn, lock_name = _acquire_task_token_lock(task_id)
        if lock_conn is None:
            return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            try:
                if is_mysql:
                    # 已持有服务器级命名锁 → 临界区内普通 SELECT 即可（无需 FOR UPDATE）。
                    row = c.execute(
                        "SELECT repo_key, agent_type, user_id, env_extra FROM agent_tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                else:
                    try:
                        c.execute("BEGIN IMMEDIATE")
                    except Exception as e:
                        if "within a transaction" in str(e).lower():
                            # 已有未结束事务：无法取得写锁，fail-closed；不回滚调用方事务。
                            raise _TaskTokenLockSkipped(str(e))
                        raise
                    row = c.execute(
                        "SELECT repo_key, agent_type, user_id, env_extra FROM agent_tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                if not row:
                    _rt_db.commit()
                    return ""
                repo_key, agent_type = (row[0] or ""), (row[1] or "")
                try:
                    user_id = int(row[2] or 0)
                except (TypeError, ValueError):
                    user_id = 0
                # #3649：env_extra 落库已是 enc:v1 信封（#2423 M1 加密），必须走
                # decrypt_env_extra。历史实现直接 json.loads → 解信封必抛 JSONDecodeError
                # → env 被当成空字典 → 回写只剩 GRAPE_SESSION_TOKEN，把场景/仓库/凭据变量
                # 整片抹平（现场表现：任务执行时 shell 里缺少场景自定义变量与 PR 上下文）。
                _raw_env = row[3]
                try:
                    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
                    # #3770：这里不自愈（plaintext_policy="report"）——本函数在下面会以加密态
                    # 整行回写，嵌套写反而把 open 事务/owner 连接搞得更复杂；明文行按
                    # (host, 行类型) 节流计数 + 告警，由本次加密回写或读侧自愈收敛。
                    env = (decrypt_env_extra(
                        _raw_env, task_id=task_id, plaintext_policy="report",
                        agent_type=agent_type)
                           if _raw_env else {})
                except Exception as _env_e:
                    log.error(f"sync_task_session_token: env_extra 解析失败 task={task_id}: {_env_e}")
                    env = {}
                if not isinstance(env, dict):
                    env = {}
                if _raw_env and not env:
                    # fail-closed：快照读不出来时绝不回写，否则一次解密失败就永久抹平任务环境
                    log.error("sync_task_session_token: env_extra 不可读（信封解密为空），"
                              f"task={task_id} 拒绝回写以免抹平任务环境快照")
                    _rt_db.commit()
                    return ""
                if not repo_key or not agent_type:
                    _rt_db.commit()
                    return ""

                snapshot_token = str(env.get("GRAPE_SESSION_TOKEN") or "")
                info = verify_session_token(snapshot_token) if snapshot_token else None
                from src.kernel.repo_key import same_repo_key as _same_rk_sync
                token_ok = bool(
                    info
                    and info.get("session_key") == task_id
                    and info.get("repo_key")
                    and _same_rk_sync(info.get("repo_key"), repo_key)
                    and info.get("agent_type") == agent_type
                )
                if token_ok and not force:
                    # Issue #5248：剩余 TTL 不足续签窗口 → 视为「即将过期」，主动轮换
                    # 并回写快照；remaining=None（无法解析）按不安全处理也要轮换。
                    if renew_window and renew_window > 0:
                        _remain = _session_token_remaining(snapshot_token)
                        if _remain is not None and _remain >= int(renew_window):
                            _rt_db.commit()
                            return snapshot_token
                        log.info(f"sync_task_session_token: task {task_id} token "
                                 f"expiring in {_remain}s (< {renew_window}s), rotate")
                    else:
                        _rt_db.commit()
                        return snapshot_token

                # 顺序依赖（三库独立后）：rotate 在 mgmt 库自提交（旧 token 立即作废 + 新 token 落库），
                # 下面的 env_extra 回写属于 runtime 库，已不在同一事务内。因此必须「先 rotate 再回写」——
                # 回写失败时新 token 已有效，下次 sync 会再轮换一次即收敛；不要调换这两步。
                new_token = rotate_session_token(
                    session_key=task_id, repo_key=repo_key,
                    agent_type=agent_type, user_id=user_id, commit=False)
                env["GRAPE_SESSION_TOKEN"] = new_token
                # Issue #3770：回写必须走 enc:v1 信封——明文回写（旧实现的 json.dumps）
                # 正是「迁移跑过后重启仍持续再生明文行」的根因（每次 token 轮换新增一条 C3 行）。
                # 加密失败即任务失败（fail-closed）：既不写明文、也不回写半截 env。
                try:
                    from src.domains.runtime.engine.env_extra_security import (
                        record_env_extra_write_refused)
                    _sealed_env = _svc()._encrypt_env_extra_for_write(env)
                except Exception as _enc_e:
                    try:
                        record_env_extra_write_refused()
                    except Exception:
                        pass
                    try:
                        _rt_db.rollback()
                    except Exception:
                        pass
                    # #3770 审查（Optional）：rotate 已在 mgmt 库自提交，新 token 此刻有效
                    # 但永远进不了 env 快照（违反「绝不制造未落库 token」）——按 session_key
                    # 撤销（宽限期后失效），下次 sync 再轮换即收敛；撤销失败也绝不回明文。
                    try:
                        from src.kernel.auth_sdk.auth_token import revoke_session_token
                        revoke_session_token(task_id)
                    except Exception as _rvk_e:
                        log.debug(f"sync_task_session_token: 撤销新签发 token 失败 task={task_id}: {_rvk_e}")
                    log.error("sync_task_session_token: env_extra 加密失败，拒绝明文回写并判定任务失败"
                              f"（已撤销本次轮换签发的 token） task={task_id}: {_enc_e}")
                    return ""
                c.execute(
                    "UPDATE agent_tasks SET env_extra=? WHERE id=?",
                    (_sealed_env, task_id),
                )
                _rt_db.commit()
                return new_token
            except _TaskTokenLockSkipped as e:
                log.warning(f"sync_task_session_token: sqlite write lock unavailable for {task_id}: {e}")
                return ""
            except Exception as e:
                try:
                    _rt_db.rollback()
                except Exception:
                    pass
                log.warning(f"sync_task_session_token: sync failed for {task_id}: {e}")
                return ""
    finally:
        if lock_conn is not None:
            _release_task_token_lock(lock_conn, lock_name)


def renew_task_session_token(task_id: str, *, force: bool = True,
                             renew_window: int | None = _SESSION_TOKEN_RENEW_WINDOW) -> dict:
    """执行期续签入口（Issue #5248）：轮换任务级 tk_ 并回写 env_extra 快照。

    返回 ``{ok, task_id, token, expires_at, status}``：
    - ``ok=False`` 表示任务不存在/无仓库上下文/取锁失败/持久化失败，token 为空；
    - ``force=True``（默认）总是轮换，保证主动续签拿到新凭据；
    - ``force=False`` 时仅当快照 token 缺失/失效/剩余 TTL < ``renew_window`` 才轮换，
      仍有效则返回原快照 token（不制造未落库 token）。
    只轮换 token，不改变任务状态（续签不是重派，不重跑本节点）。
    """
    if not task_id:
        return {"ok": False, "task_id": "", "token": "", "expires_at": 0,
                "status": "", "reason": "missing_task_id"}
    token = sync_task_session_token(task_id, force=force, renew_window=renew_window)
    if not token:
        return {"ok": False, "task_id": task_id, "token": "", "expires_at": 0,
                "status": "", "reason": "sync_failed"}
    from src.kernel.auth_sdk.auth_token import inspect_session_token
    state = inspect_session_token(token) or {}
    return {"ok": True, "task_id": task_id, "token": token,
            "expires_at": int(state.get("expires_at") or 0),
            "status": str(state.get("status") or "")}


def session_token_for_execution(task_id: str, *, session_key_fallback: str,
                                repo_key: str, agent_type: str,
                                user_id: int = 0) -> str:
    """direct 执行前的 token 解析：优先复用/同步任务快照，绝不制造未落库 token。

    - 有任务行：走 ``sync_task_session_token``，失败时返回空串（不另签未回写快照的 token，
      否则运行时注入值与 shell 环境快照再次漂移，正是 #990 的症状）；
    - 无任务行（如纯 direct 会话）：按 ``session_key_fallback`` 新签。
    """
    if task_id:
        token = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
        if token:
            return token
        if _svc().get_task(task_id) is not None:
            log.warning(f"session_token_for_execution: task {task_id} snapshot sync failed; "
                        "skip issuing an unpersisted token")
            return ""
        session_key = task_id
    else:
        session_key = session_key_fallback
    from src.kernel.auth_sdk.auth_token import issue_session_token
    return issue_session_token(
        session_key=session_key, repo_key=repo_key,
        agent_type=agent_type, user_id=user_id)


def reuse_or_issue_session_token(env, *, session_key, repo_key, agent_type,
                                 user_id=0, task_id="", scope="dispatch",
                                 context_log_level="warning"):
    """派发/执行前的 token 注入：#990 口径 —— 复用任务快照，不新签未落库 token。

    ``issue_and_inject_session_token`` 是「每次新签一枚」的上游口径（建任务时用）；
    派发链必须走这里：``session_token_for_execution`` 先读 ``agent_tasks.env_extra``
    快照，有效即复用、失效才在同一事务内轮换**并回写快照**。

    为什么不能继续用 issue_session_token：每次派发都把入队那枚覆盖成新 token，
    快照里留下 stale 值，靠后续 ``sync_task_session_token`` 轮换回写才能收敛，
    中间存在 401 窗口 —— 正是 #990 记录的症状（"绝不制造未落库 token"）。

    返回 None（成功注入）或诊断条目（上下文缺失 / 快照同步失败 / 签发失败）。
    """
    if not (repo_key and agent_type):
        _reason = (f"session token not issued: missing dispatch context "
                   f"(repo_key={'set' if repo_key else 'empty'}, "
                   f"agent_type={'set' if agent_type else 'empty'})")
        _entry = _svc()._token_diag_entry(_svc().SESSION_TOKEN_CONTEXT_MISSING, _reason)
        _svc()._persist_task_diagnostic(task_id, _entry)
        _log = log.error if context_log_level == "error" else log.warning
        _log(f"{scope}: {_reason} (task={task_id or '-'}); continuing without "
             "GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry
    try:
        _uid = int(user_id or 0)
    except (TypeError, ValueError):
        _uid = 0
    try:
        _token = session_token_for_execution(
            task_id, session_key_fallback=session_key, repo_key=repo_key,
            agent_type=agent_type, user_id=_uid)
    except Exception as e:
        _reason = f"session token snapshot sync failed: {type(e).__name__}: {e}"
        _entry = _svc()._token_diag_entry(_svc().SESSION_TOKEN_ISSUE_FAILED, _reason)
        _svc()._persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason} (task={task_id or '-'} repo={repo_key} "
                  f"agent={agent_type}); continuing without GRAPE_SESSION_TOKEN")
        return _entry
    if not _token:
        _reason = ("session token snapshot sync returned empty "
                   f"(task={task_id or '-'} repo={repo_key} agent={agent_type})")
        _entry = _svc()._token_diag_entry(_svc().SESSION_TOKEN_ISSUE_FAILED, _reason)
        _svc()._persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason}; continuing without GRAPE_SESSION_TOKEN")
        return _entry
    env["GRAPE_SESSION_TOKEN"] = _token
    env["GRAPE_CLI_MODE"] = "WORKER"
    return None


def reuse_or_issue_session_token_safe(env, *, log_scope, **kwargs):
    """派发链兜底封装：诊断钩子自身异常不得阻断派发（#2790 同口径）。"""
    try:
        return reuse_or_issue_session_token(env, **kwargs)
    except Exception as e:
        log.error(f"{log_scope}: session token reuse hook failed: {e}")
        return None


def _release_task_token_lock(dconn, lock_name: str):
    """释放命名锁并归还进程内 guard（连接保留复用；断链时下次自动重建）。"""
    try:
        cur = dconn.cursor()
        cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
        cur.fetchone()
    except Exception as e:
        log.warning(f"sync_task_session_token: release lock {lock_name} failed (conn drop will release): {e}")
        _drop_locked_connection()
    finally:
        try:
            _lock_conn_state["guard"].release()
        except RuntimeError:
            # 未持锁（异常路径已释放）：无需处理
            pass


def _drop_locked_connection():
    """连接出错/断链时丢弃，下次重建（连接断开即释放其上的命名锁）。"""
    conn = _lock_conn_state.get("conn")
    _lock_conn_state["conn"] = None
    if conn is not None:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"service: locked connection close failed on discard: {_e}")
