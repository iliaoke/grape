"""Stale runtime & task recovery helpers extracted from service.py."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from src.kernel.config import log


def parse_reap_task_env(raw, task_id: str = "") -> dict | None:
    if isinstance(raw, dict):
        return raw or None
    if not raw or not isinstance(raw, str):
        return None
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        env = decrypt_env_extra(raw, task_id=task_id, plaintext_policy="report")
        return env if isinstance(env, dict) and env else None
    except Exception as e:
        log.warning(f"reap_stale_runtimes: decrypt env_extra failed task={task_id}: {e}")
        return None


def recover_cutoff_for_agent(
    agent_type: str,
    task_env: dict | None = None,
    *,
    recover_stale_seconds: float,
    worker_task_timeout_default: float,
) -> str:
    grace = max(recover_stale_seconds - worker_task_timeout_default, 0)
    try:
        from src.domains.runtime.engine.timeout_policy import resolve_policy
        at = (agent_type or "").strip().lower()
        task: dict = {"agent_type": at, "skill": at}
        if isinstance(task_env, dict) and task_env:
            task["env"] = {str(k): str(v) for k, v in task_env.items() if v is not None}
        policy = resolve_policy(task=task)
        to = float(policy["task_timeout"])
        return (datetime.now(timezone.utc) - timedelta(seconds=to + grace)).isoformat()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(seconds=recover_stale_seconds)).isoformat()


def remote_runtime_ready(
    runtime_id: int,
    *,
    db,
    db_lock,
    runtime_stale_seconds: float,
) -> bool:
    try:
        from src.domains.runtime.engine.health import parse_dt
        now = time.time()
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, last_seen_at, credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        if not row:
            return False
        engine_status, last_seen_at, cid = row
        if (engine_status or "") != "online":
            return False
        ts = parse_dt(last_seen_at)
        if ts is not None and now - ts > runtime_stale_seconds:
            return False
        if cid:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT status FROM runtime_credentials WHERE id=?", (cid,))
                cred = c.fetchone()
            if cred and cred[0] != "active":
                return False
        return True
    except Exception as e:
        log.warning(f"runtime_execution_kind: health check failed: {e}")
        return False


def reap_stale_runtimes() -> dict:
    """清理僵尸 runtime：把 last_seen_at 过期（> _RUNTIME_STALE_SECONDS）的远端引擎标 offline，
    并把绑定到这些 runtime 上的 dispatched 任务回收为 queued（防任务永久卡死）。

    场景：AI DevSpace 被删后 runtime 行残留 status=online 但 worker 不再心跳。
    由 main.py 每 60 秒调用一次（_reap_stale_loop）。
    """
    from src.domains.runtime.engine import service as _s
    _rt_db, db_lock = _s._rt_db, _s.db_lock
    _RUNTIME_STALE_SECONDS = _s._RUNTIME_STALE_SECONDS
    _TASK_RECOVER_STALE_SECONDS = _s._TASK_RECOVER_STALE_SECONDS
    _WORKER_TASK_TIMEOUT_DEFAULT = _s._WORKER_TASK_TIMEOUT_DEFAULT
    _get_recover_stale_cfg = _s._get_recover_stale_cfg
    _queued_baseline_set_fragment = _s._queued_baseline_set_fragment
    _parse_reap_task_env = _s._parse_reap_task_env
    _recover_cutoff_for_agent = _s._recover_cutoff_for_agent
    task_recently_active = _s.task_recently_active
    _check_stale_queued_tasks = _s._check_stale_queued_tasks
    _release_capacity_pinned_tasks = _s._release_capacity_pinned_tasks
    from src.domains.runtime.engine.health import parse_dt
    now = time.time()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=_RUNTIME_STALE_SECONDS)).isoformat()
    # Issue #259：回收分级——running 任务的对齐 worker 本地超时（Issue #516 起按 agent
    # 配置化对齐，见 _recover_cutoff_for_agent），防假死 worker（断连但任务还在本地跑）
    # 的服务端重派与本地执行重叠造成双跑。dispatched 任务从未开始执行，无双跑风险，
    # 跟心跳阈值走（100s）。
    # Issue #470 后续：回收阈值实时取值（env > meta runtime_task_timeout），
    # 管理台改 runtime_task_timeout 后回收循环下一轮（≤60s）即跟随，无需重启。
    _recover_cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=_get_recover_stale_cfg())).isoformat()
    reaped = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            # 查找远端引擎（credential_id>0）status=online 但心跳过期的行
            # Issue #259：去掉 last_seen_at IS NOT NULL——NULL（从未心跳）但 status=online 的
            # 幽灵行也算过期，一起标 offline（原查询会永久漏掉它们）
            c.execute(
                "SELECT id, name, credential_id, last_seen_at FROM agent_runtimes "
                "WHERE status='online' AND credential_id > 0 "
                "AND (last_seen_at IS NULL OR last_seen_at='' OR last_seen_at < ?)",
                (cutoff_iso,)
            )
            stale = c.fetchall()
            for row in stale:
                rid, rname, cid = row[0], row[1], row[2]
                # 标记 offline
                c.execute(
                    "UPDATE agent_runtimes SET status='offline' WHERE id=?",
                    (rid,)
                )
                # 回收该 runtime 上的 dispatched 任务 → queued（从未开始，零双跑风险，100s）
                # runtime_id 置 0（NOT NULL 列不能置 NULL；0 = 无主池任务，可被任意引擎 claim）
                # Issue #3635：回收回 queued 同步刷新 900s 硬窗口计时基线。
                _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                c.execute(
                    "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, attempts=attempts+1"
                    + _qbs_sql + " WHERE runtime_id=? AND status='dispatched'",
                    _qbs_param + (rid,)
                )
                recovered = c.rowcount
                # 回收 running 任务 → queued（可能还在假死 worker 本地执行，阈值对齐 worker
                # 本地超时——worker 本地到点自杀后才重派，双跑窗口=0）。
                # Issue #516：阈值按 agent_type 超时配置化对齐（coding 默认 7200s），
                # 防服务端在 worker 仍在本地执行长任务时重派双跑。宽口径预筛（PR #722
                # 审查修复：取各 agent 超时的**最小值**作为最宽回收窗口——原取最大值
                # 会把短超时 agent（如 vod 3600s）已到回收点、但未满最大阈值 7200s 的
                # running 任务永久漏掉）后逐任务按各自 agent 的 cutoff 精确判定。
                try:
                    from src.domains.runtime.engine.task_timeout import (AGENT_TIMEOUT_DEFAULTS,
                                                          DEFAULT_TASK_TIMEOUT, load_timeout_config)
                    _cfg_ad = load_timeout_config().get("agent_defaults") or {}
                    _min_to = min([DEFAULT_TASK_TIMEOUT,
                                   _WORKER_TASK_TIMEOUT_DEFAULT] +
                                  [float(v) for v in AGENT_TIMEOUT_DEFAULTS.values()] +
                                  [float(v) for v in _cfg_ad.values()
                                   if isinstance(v, (int, float)) and float(v) > 0])
                except Exception:
                    _min_to = float(_TASK_RECOVER_STALE_SECONDS)
                _wide_cutoff = (datetime.now(timezone.utc) - timedelta(
                    seconds=min(_min_to, _TASK_RECOVER_STALE_SECONDS))).isoformat()
                c.execute(
                    "SELECT id, agent_type, started_at, env_extra FROM agent_tasks"
                    " WHERE runtime_id=? AND status='running'"
                    "   AND (started_at IS NULL OR started_at='' OR started_at < ?)",
                    (rid, _wide_cutoff)
                )
                for _task_id, _agent_t, _started_at, _task_env_raw in c.fetchall():
                    # Issue #5165 C-1：任务级 env 参与回收阈值解析。autopilot 注入
                    # RUNTIME_TIMEOUT_TIER=max 后 worker 本地 7200s，只看 agent_type
                    # 会在 3600s 回炉，与仍在跑的本地进程双跑。env_extra 是 enc:v1
                    # 信封（#2423），必须经解密入口回读，json.loads 会静默失败。
                    _task_env = _parse_reap_task_env(_task_env_raw, _task_id)
                    _cut = _recover_cutoff_for_agent(_agent_t or "", _task_env)
                    if _started_at and _cut and _started_at >= _cut:
                        continue  # 该 agent 超时更宽（如 coding 7200s），未到其回收点
                    # Issue #1071（P3）：回炉前查活性。引擎心跳断 ≠ 任务死——worker 还在
                    # 写 task_messages 就说明它活着。不回炉的理由同上：回炉会把 started_at
                    # 改写成新的认领时刻，老 worker 的 run_token 立刻失效 → 409 stale 永败。
                    try:
                        if task_recently_active(_task_id):
                            log.info(f"reap_stale_runtimes: skip requeue task {_task_id} "
                                     f"(recent task_messages activity, runtime offline)")
                            continue
                    except Exception as _ae:
                        log.warning(f"reap_stale_runtimes: activity guard failed for "
                                    f"task {_task_id}: {_ae}")
                    # Issue #3635：回收回 queued 同步刷新 900s 硬窗口计时基线。
                    _qbs_sql2, _qbs_param2 = _queued_baseline_set_fragment()
                    c.execute(
                        "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0,"
                        " attempts=attempts+1"
                        + _qbs_sql2 + " WHERE id=? AND status='running'",
                        _qbs_param2 + (_task_id,)
                    )
                    # PR #722 审查：rowcount 必须在每次 UPDATE 后立即累计（放循环外只会
                    # 计入最后一条，且循环零次时残留 SELECT 的 -1，导致 recovered 为负）
                    recovered += c.rowcount
                if recovered > 0:
                    c.execute(
                        "UPDATE agent_runtimes SET busy_slots=0 WHERE id=?",
                        (rid,)
                    )
                reaped.append({"runtime_id": rid, "name": rname, "recovered_tasks": recovered})
            if stale:
                _rt_db.commit()
        except Exception as e:
            log.warning(f"reap_stale_runtimes failed: {e}")
            try:
                _rt_db.rollback()
            except Exception:
                pass

    # Issue #134 扩展：queued 任务超时降级——防饿死机制
    # 当所有候选引擎健康分过低时，任务会一直 queued 没人认领。
    # 超过 _STALE_QUEUED_THRESHOLD 秒后清空 pool_engine_ids 放行，让任意在线引擎认领。
    try:
        _check_stale_queued_tasks()
    except Exception as _sqe:
        log.warning(f"reap_stale_runtimes: _check_stale_queued_tasks failed: {_sqe}")

    # Issue #4814 C：绑定引擎 provider 容量满且等待超阈值的定向任务释放回池
    # （清 runtime_id，任务保持 queued / 事件保持 pending）。
    try:
        _rel = _release_capacity_pinned_tasks()
        if _rel.get("released"):
            log.info(f"reap_stale_runtimes: released {_rel['released']} capacity-pinned "
                     f"task(s) to pool (scanned={_rel.get('scanned')})")
    except Exception as _rce:
        log.warning(f"reap_stale_runtimes: _release_capacity_pinned_tasks failed: {_rce}")

    # Issue #4814 B：云引擎 max_concurrent 由 provider max_sandboxes 派生（10min 一次 =
    # 启动首轮 + 周期存量校正；fail-open，读不到 provider 配置不改动）。
    # CS7-02（QA 双轨第 9 轮 Required）：不再 `with db_lock:` 包整个 reconcile——
    # reconcile 内部自管 cursor_for("runtime") 短临界区（批量扫描/逐行写回），
    # provider 配置读在锁外按 provider 缓存；探活循环不再长期持进程锁。
    try:
        from src.domains.runtime.engine.sandbox_capacity import reconcile_cloud_max_concurrent
        reconcile_cloud_max_concurrent()
    except Exception as _ce:
        log.warning(f"reap_stale_runtimes: cloud max_concurrent reconcile failed: {_ce}")

    # Issue #5512：场景引擎绑定健康周期巡检——绑定实例全部解析不到即产出可观测告警，
    # 与 engine-status 的 unbound_nodes 同源。只读 + 告警（节流 600s），不改绑定。
    try:
        from src.domains.runtime.engine.binding_health import sweep_scene_binding_health
        _bh = sweep_scene_binding_health()
        if not _bh.get("skipped") and (_bh.get("unbound") or _bh.get("error")):
            log.info(f"reap_stale_runtimes: binding health sweep {_bh}")
    except Exception as _bh_e:
        log.warning(f"reap_stale_runtimes: binding health sweep failed: {_bh_e}")

    # 引擎绑定真实性同步：离线超阈值（默认 8h）的引擎，真实清理场景绑定 + 审计留痕。
    # 设计文档 docs/weekly-06/engine-binding-truth-sync-design.md §4.2。
    try:
        from src.domains.runtime.engine.engine_select import _detach_dead_engine_bindings
        _detach_dead_engine_bindings()
    except Exception as _de:
        log.warning(f"reap_stale_runtimes: _detach_dead_engine_bindings failed: {_de}")

    return {"reaped": reaped}

