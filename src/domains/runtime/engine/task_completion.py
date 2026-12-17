"""Task completion and failure handlers extracted from service.py."""
from __future__ import annotations

import json
from datetime import datetime, timezone


def _svc():
    from src.domains.runtime.engine import service as svc
    return svc


def complete_task(task_id, result_text, exit_code=0, usage=None,
                  revive_from_timeout_failed: bool = False, task_errors=None):
    """完成：解析结构化 output → 业务失败检测 → finalize_event_archive → update_event_complete → 终态。

    revive_from_timeout_failed（Issue #1071）：由 service.revive_timeout_task 传入，
    表示这是一次已校验过的「兜底超时判死后迟到结果」复活，允许把事件侧 failed 改判 completed。

    task_errors（Issue #5281）：worker 上报的 turn/stream 级 error 帧（一手失败证据）。
    exit!=0 判定失败时，failure_info.message 取该证据而非 result_text 的进度叙述。

    MR-2（2026-11-05）：task.finish span——从任务行 trace_context 恢复同一 trace；
    覆盖 complete 与 fail 两个终态（fail_task 单独埋同款）。未启用/坏数据 → 零影响。
    """
    _s = _svc()
    _rt_db, db_lock, log = _s._rt_db, _s.db_lock, _s.log
    TASK_BLOCKED, TASK_TIMEOUT_FAILED = _s.TASK_BLOCKED, _s.TASK_TIMEOUT_FAILED
    get_task, update_task_status = _s.get_task, _s.update_task_status
    _get_task_token, _task_errors_json = _s._get_task_token, _s._task_errors_json
    _detect_business_failure = _s._detect_business_failure
    _worker_failure_phrasing = _s._worker_failure_phrasing
    _reset_baseline_failure = _s._reset_baseline_failure
    _backfill_release_subissue_on_complete = _s._backfill_release_subissue_on_complete
    premature_end_marker = _s.premature_end_marker
    # Issue #6562：终态产出泄漏检查（所有 worker 完成路径都经过这里；只吊销泄漏的那枚）
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        _leak_out = scan_task_output(result_text, session_key=str(task_id),
                                     source="task completion")
        if _leak_out.get("hits"):
            try:
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _leak_out.get("revoked") else "unverified")
            except Exception:  # noqa: BLE001 - 指标失败不影响收尾
                pass
    except Exception as _lk:  # noqa: BLE001 - 泄漏检查失败不阻断收尾
        log.warning(f"complete_task: leak scan failed task={task_id}: {_lk}")
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {task_id} finish", {
            "task_id": task_id, "exit_code": exit_code,
            "result_len": len(result_text or ""),
            "outcome": "completed",
        }, trace_context=(get_task(task_id) or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()  # 终态判定在函数体内，span 本身即时收口
    except Exception:
        pass
    task = get_task(task_id)
    # 可见性（P1）：引擎「疑似提前结束」（模型输出后静默、无收尾记录）时任务仍算
    # completed（exit 0），但把标记显式落到 agent_tasks.errors + 事件 result 前缀，
    # 让「跑绿了但可能没干完」在任务详情/事件列表里一眼可见。
    # 只做可见性：不降 failed、不触发重跑（重跑需幂等约束，另行评估）。
    _pm = premature_end_marker()
    _premature = bool(_pm) and _pm in (result_text or "")
    # Issue #4448：信号终止原因（exit<0 强制留因口径）——函数级计算：无 event_seq
    # 的任务同样强制写 agent_tasks.errors；_output_structured 记录结构化收尾解析
    # 结果（有完整收尾 → errors 不写 cause 行，保持假失败保护语义）。
    _sig_cause = ""
    _sig_sandbox_id = ""
    if isinstance(exit_code, int) and exit_code < 0:
        from src.domains.runtime.agents.failure_info import (
            parse_term_cause, infer_term_cause)
        _sig_cause = (parse_term_cause(result_text or "")
                      or infer_term_cause(exit_code, result_text or ""))
        # Issue #5432：无证据终止只落 unknown_termination；只有采集到平台侧驱逐事件
        # （evicted/oom_killed/host_shutdown）才升级为 sandbox_evict，并带 sandbox_id。
        if _sig_cause in ("unknown_termination", "sandbox_evict"):
            # 本次 attempt 的 sandbox_id：同 task_id 跨尝试复用时会话里可能留着上一轮
            # 的驱逐事件，只有把证据收敛到当前沙箱才不会被它冒充。
            _cur_sbx = ""
            try:
                from src.kernel.owner_db import db_pair as _dp_sbx
                _sdb, _slk = _dp_sbx("runtime")
                with _slk:
                    _sr = _sdb.cursor().execute(
                        "SELECT sandbox_id FROM grape_t_cloud_sandboxes WHERE task_id=? "
                        "ORDER BY last_refresh_at DESC LIMIT 1", (task_id,)).fetchone()
                _cur_sbx = str(_sr[0] or "") if _sr else ""
            except Exception as _se:  # noqa: BLE001 - 取不到就退回按 task_id 反查
                _cur_sbx = ""
                log.debug(f"complete_task sandbox_id lookup skipped for {task_id}: {_se}")
            try:
                from src.domains.runtime.agents.sandbox.lifecycle_events import (
                    sandbox_eviction_evidence)
                _evidence = sandbox_eviction_evidence(
                    task_id=task_id, sandbox_id=_cur_sbx)
            except Exception as _ee:  # noqa: BLE001 - 证据查询失败保持 unknown_termination
                _evidence = None
                log.warning(f"complete_task sandbox eviction evidence lookup failed "
                            f"for {task_id}: {_ee}")
            if _evidence:
                _sig_cause = "sandbox_evict"
                _sig_sandbox_id = str(_evidence.get("sandbox_id") or "")
    _output_structured = None
    # 幂等保护：如果 task 已经是终态（failed/cancelled/blocked），不覆盖（防止 worker 终止后残留进程
    # 跑完调 complete 把 failed 状态覆盖成 completed，2026-08-24 seq#2488 实例）。
    # 例外：如果 result_text 包含完整结构化输出（actions+conclusion），说明任务实际已完成，
    # 即使 exit_code 非 0（如 hermes ACP 进程被 SIGTERM 清理后 proc.returncode=-15）也应覆盖为 completed。
    # Issue #4412（QA 第二轮）：blocked 是需人工修复的阻塞终态，迟到成功上报一律
    # 不改写（无结构化输出 override 例外）——覆盖回 completed 会把「修好才能继续」
    # 洗成「其实已完成」，违反 Spec「迟到上报不改写终态」。
    if task and task.get("status") == TASK_BLOCKED:
        log.info(f"Task {task_id} already blocked, skip complete_task (late report cannot "
                 f"override blocked terminal; result={result_text[:60]})")
        return
    if task and task.get("status") in ("failed", "cancelled", TASK_TIMEOUT_FAILED):
        from src.api.event_store import parse_agent_output_json
        _output = parse_agent_output_json(result_text or "")
        if _output and _output.get("actions") and _output.get("conclusion"):
            log.info(f"Task {task_id} was {task.get('status')} but has structured output, "
                     f"overriding to completed (reason=cleanup_after_structured_output)")
        else:
            log.info(f"Task {task_id} already {task.get('status')}, skip complete_task (result={result_text[:60]})")
            return
    # Issue #4440：Coding 交付核实（远程 Worker 收尾路径）——成功记录前按原需求
    # 核实托管平台关联 PR；无 PR / 查询失败改记「Coding 未交付」（exit_code=1，
    # 状态非成功 → 下游自动推进/回帖等成功钩子全部不触发）。direct 收尾路径在
    # direct_executor 同位置调用同一入口，禁止两套逻辑分叉。其他 Coding 工作流
    # （skill 未命中核实清单）applies=False 直接放行，行为零改动。
    # 两条成功通道都必须核实：#1 入口 exit_code==0；#2 exit_code!=0 但带完整
    # 结构化产出将复活为 completed（如 -15）——自述不是 PR 交付证据。
    # 无 issue_id 不再作为跳过条件（复审高：#4440 模块契约「无需求编号 → 未交付」）：
    # 命中核实清单但无需求编号同样走核实并记未交付，与瞬时通道 fail-closed 同口径。
    _dv_result = None
    try:
        from src.api.event_store import parse_agent_output_json as _parse_out
        _pre_output = _parse_out(result_text or "")
    except Exception:
        _pre_output = None
    _revive_to_success = bool(
        exit_code != 0 and _pre_output and _pre_output.get("actions")
        and _pre_output.get("conclusion"))
    # Issue #6026：账号安全策略拦截回帖——Agent 已产出结论但评论被上游 400 拒绝，
    # 进程仍可能 exit 0 / 自报 completed。命中即强制非成功，任务终态为「需人工处理」
    # （blocked），并落结构化 errors（error_code 可聚合、含原因/动作/受影响账号）。
    _asb_reason = None
    try:
        from src.kernel.account_security import (
            detect_in_task_text, find_structured_error)
        # 首选结构化信号：VCS 适配层已产出 error_code 时不再猜自由文本；
        # 文本兜底只认「评论/回帖发布被账号安全策略拦截」强句式（验收 2 回归）。
        if task and task.get("errors"):
            _asb_reason = find_structured_error(task.get("errors"))
        if not _asb_reason:
            _asb_reason = detect_in_task_text(result_text or "")
        if _asb_reason:
            exit_code = 1
            _asb_reason.setdefault("at", datetime.now(timezone.utc).isoformat())
            log.warning(f"Task {task_id}: account security blocked upstream comment "
                        f"(code={_asb_reason.get('error_code')}), forcing blocked terminal")
    except Exception as _asbe:  # noqa: BLE001 - 分类失败保持既有收尾语义
        _asb_reason = None
        log.debug(f"complete_task: account security detect skipped task={task_id}: {_asbe}")
    _dv_failed = False
    # Issue #5370：codearts 拒绝写 + 零产出（worker 侧已核实「输出含拒绝写证据 ∧ 工作区
    # 无 git 改动/commit」，随 complete 上报 write_denied）→ 不得记为纯成功。复用 #4440
    # 的 fail-closed 结构：exit_code=1 + 结构化错误码 CODEARTS_WRITE_DENIED + 原因码
    # codearts_write_denied，成功路径自动推进/回帖等钩子因非 completed 全部不触发。
    _wd_failed = False
    _wd_result = None
    # PR #2856 QA Optional-2：零产出与「Coding 未交付」两个根因可同时成立，任何一方
    # 都不得抑制另一方——这里不再以 `not _dv_failed` 为前提，两个结构化错误项并存，
    # 事件 result 前缀同时带两条原因（保留 codearts_write_denied 可判性）。
    if (isinstance(usage, dict) and usage.get("write_denied")
            and task and (task.get("agent_type") or "") == "coding"):
        from src.domains.runtime.engine.delivery_verify import (
            CODEARTS_WRITE_DENIED_CODE, codearts_write_denied_result)
        _wd_result = codearts_write_denied_result()
        _wd_failed = True
        exit_code = 1
        log.warning(f"Task {task_id}: codearts writes denied with zero output "
                    f"(code={CODEARTS_WRITE_DENIED_CODE}), overriding exit_code to 1")
    # Issue #6405：收尾结果有效性校验——exit 0 但 result 与本单编号/分支无关或为
    # 零有效交付时不得静默 completed。只对已通过交付核实/未被账号安全拦截的成功
    # 上报生效，按缺陷形态分层落 failed / blocked / empty-delivery。
    _rv_result = None
    _rv_outcome = ""
    _rv_failed = False
    # Issue #6696：信号终止归因在场时由专链判定可恢复性并幂等重派一次；
    # 升级窗口/不可恢复/重派耗尽则不重派，继续带原因判死。结构化失败（账号安全/
    # 未交付/拒绝写）已把 exit_code 抬到非负，专链内部据此自然跳过；只保留
    # `_revive_to_success`（结构化成功结论）这条语义排除。
    _term_rd = None
    if task and not _revive_to_success:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            _term_rd = _trd.handle_task_failure(
                task_id, task, exit_code=exit_code,
                task_errors=task_errors)
            if _term_rd and _term_rd.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Task {task_id}: termination redispatch "
                         f"{_term_rd.get('action')}, skip terminal write (exit={exit_code})")
                return
        except Exception as _tre:  # noqa: BLE001 - 判定失败退回既有判死链路
            log.warning(f"complete_task: termination redispatch check failed "
                        f"for {task_id}: {_tre}")
            _term_rd = None
    # Issue #6445 F2：provider 空响应若带 assistant 文本会走 complete（exit!=0 有文本），
    # 此前不经 failover 直接判死。这里接入与 fail 分支同一恢复决策（回队/续跑），
    # 预算耗尽才继续判死。放在账号安全（#6026）/ codearts 写拒绝（#5370）/ 交付核实
    # （#4440）收口之后：同一任务命中这些结构化错误码时，其终态归因优先，恢复决策只在
    # 无结构化失败证据时才接管。结构化自述复活（_revive_to_success）同样优先。
    if (exit_code != 0 and not _revive_to_success and task
            and not _asb_reason and not _dv_failed and not _wd_failed):
        _pe = "not_backend"
        try:
            from src.domains.runtime.engine import backend_failover as _bf_pe
            _pe = _bf_pe.recover_provider_empty_on_complete(
                task_id, task, exit_code, task_errors)
        except Exception as _pe_err:  # noqa: BLE001 - 恢复检查故障退回既有判死链路
            log.warning(f"complete_task: provider empty recovery check failed "
                        f"for {task_id}: {_pe_err}")
        if _pe in ("requeued", "already_requeued"):
            log.info(f"Task {task_id}: provider empty response on complete path → "
                     f"{_pe}, skip terminal write (exit={exit_code})")
            return
    # MR 3545 r7（G-1 fix）：assess_result_validity 对**所有成功收尾**生效——
    # schema 校验 + 空交付判定（zero_delivery/empty_delivery）全覆盖
    # DELIVERY_AGENT_TYPES(coding/issue/qa/sre)，不再整段跳过判定入口。
    # 身份复述校验（编号匹配）按交付事实跳过：非 A2A / 交付核实已通过 / 非应交付
    # 角色时 skip_identity=True，仅 A2A 且交付未核实时执行身份匹配——平衡 #6405
    # 需求与 #4440 / #5370 回归。
    # 与 #6445 provider 空响应恢复块按 exit_code 互斥：该块只拦失败路径，本块只
    # 核成功路径（exit_code==0），两者互不吞并。
    from src.domains.runtime.engine.delivery_verify import is_a2a_entered as _rv_is_a2a
    if (task and exit_code == 0 and not _dv_failed and not _wd_failed
            and not _asb_reason):
        from src.domains.runtime.engine.result_validity import (
            assess_result_validity, is_result_invalid)
        _rv_a2a = _rv_is_a2a(task.get("event_type"))
        _rv_agent = (task.get("agent_type") or "")
        # 交付核实已通过：coding 走了 delivery_verify 且 delivered=True。
        _rv_delivery_confirmed = bool(
            _dv_result and _dv_result.get("delivered") and not _dv_failed)
        # 身份匹配仅 A2A + issue/sre（无独立门禁角色）+ 交付未核实时执行。
        # coding 有 delivery verify 兜底，qa 有独立门禁，非 A2A 无交付义务 → 跳过。
        _rv_skip_identity = (
            not _rv_a2a
            or _rv_delivery_confirmed
            or _rv_agent not in ("issue", "sre"))
        # 分支/PR 号从任务 env 快照取（event_pipeline 派发时写入 GRAPE_WORK_BRANCH /
        # PR_NUMBER）；缺省时 assess 内部从 issue_id 伪 id 反解，保证相关性判据生效。
        _rv_env = task.get("env_extra") if isinstance(task.get("env_extra"), dict) else {}
        _rv_result = assess_result_validity(
            result_text or "", issue_id=task.get("issue_id") or "",
            pr_number=_rv_env.get("PR_NUMBER") or None,
            branch=_rv_env.get("GRAPE_WORK_BRANCH") or "",
            structured_output=_pre_output,
            agent_type=_rv_agent,
            skip_identity=_rv_skip_identity)
        if is_result_invalid(_rv_result):
            _rv_outcome = _rv_result.get("outcome") or ""
            _rv_failed = True
            exit_code = 1
            log.warning(f"Task {task_id}: result validity rejected "
                        f"(outcome={_rv_outcome} code={_rv_result.get('code')}), "
                        f"overriding exit_code to 1")
    # Issue #3928：任务成功 = 后端实际可执行 → 释放熔断/半开；须在交付核实通过后
    # 执行（#4440 Spec：成功副作用不得先于核实）。
    if task and exit_code == 0:
        try:
            from src.domains.runtime.engine import backend_health as _bh_done
            _bh_done.note_task_success(int(task.get("runtime_id") or 0))
        except Exception as _bhe:
            log.debug(f"complete_task: backend success hook failed: {_bhe}")
    # Issue #403：瞬时上游抖动自动重试（判定层收口，worker 完成上报路径）。
    # 仅拦 exit_code!=0 的失败；可重试（瞬时分类 ∧ 无写操作/结构化产出证据 ∧
    # attempts 未耗尽）则退避 requeue 并跳过本函数全部终态写入。放在 event_seq
    # 分支之外：无关联事件的任务同样适用；「exit!=0 但结构化产出」由闸门放行
    # （不重试，走既有 override-to-completed 路径）。
    # 交付核实未通过（#4440）不是上游抖动，不进瞬时重试，直接判死留痕。
    # 瞬时降级被交付核实拒绝时，retry_transient_task 通过 delivery_out 回传核实结果，
    # 调用方据此统一落 exit_code=1 + 「Coding 未交付」前缀（否则沿用原 exit_code=-1
    # 且事件 result 无前缀，与 AC 的双路径同口径不符——#4440 复审 Spec 3）。
    _dv_transient = {}
    if exit_code != 0 and not _dv_failed and not _wd_failed and not _rv_failed:
        try:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(task_id, exit_code, "",
                                    result_text=result_text or "",
                                    delivery_out=_dv_transient):
                log.info(f"Task {task_id}: transient failure scheduled for retry, "
                         f"skip terminal write (exit={exit_code})")
                return
        except Exception as _e:
            log.warning(f"complete_task: transient retry check failed for {task_id}: {_e}")
        from src.domains.runtime.engine.delivery_verify import is_delivery_unverified
        if is_delivery_unverified(_dv_transient):
            _dv_result = _dv_transient
            _dv_failed = True
            exit_code = 1
            log.warning(f"Task {task_id}: transient degrade blocked by delivery verify "
                        f"(code={_dv_result.get('code')}), overriding exit_code to 1")
    if task and task.get("event_seq"):
        try:
            from src.api.event_store import parse_agent_output_json, update_event_complete
            output = parse_agent_output_json(result_text or "")
            _output_structured = output
            # 结构化产出修复：exit_code 非 0 但有完整结构化输出（actions+conclusion）
            # → hermes ACP 进程被 SIGTERM 清理后 proc.returncode=-15，任务实际已完成
            # Issue #4440：交付核实未通过的覆盖不适用——结构化自述不是 PR 交付证据。
            if (exit_code != 0 and output and output.get("actions")
                    and output.get("conclusion") and not _dv_failed and not _wd_failed
                    and not _asb_reason and not _rv_failed):
                log.info(f"Task {task_id}: exit_code {exit_code} but has structured output, "
                         f"overriding to 0 (reason=cleanup_after_structured_output)")
                exit_code = 0
            # 业务失败检测：进程退出码=0 但业务实际失败 → 覆盖 exit_code
            if exit_code == 0 and _detect_business_failure(
                    task.get("agent_type") or "", output, result_text):
                exit_code = 1
                log.info(f"Task {task_id}: business failure detected "
                         f"(agent={task.get('agent_type')}), overriding exit_code to 1")

            # exit_code=0 但无结构化产出 → 接受 hermes 的 end_turn 结果，直接 completed
            # （旧逻辑会 requeue 最多49次，导致重复评论污染；现改为不重试；
            #  瞬时抖动场景已由函数开头的 #403 判定层收口处理）

            status = "completed" if exit_code == 0 else "failed"
            duration = None
            try:
                s = datetime.fromisoformat(task["started_at"]) if task.get("started_at") else None
                if s:
                    duration = round((datetime.now(timezone.utc) - s).total_seconds(), 1)
            except Exception:
                pass
            _conclusion = ""
            if output and output.get("conclusion"):
                _conclusion = output["conclusion"]
            _result_show = _conclusion or (result_text or "")[:200]
            if _asb_reason:
                # 事件详情直接可见：结论正文 + 失败原因 + 可执行动作 + 受影响账号
                from src.kernel.account_security import block_result_text
                _result_show = block_result_text(
                    _asb_reason, task.get("event_seq"), _result_show)
            if _premature:
                # 事件列表/详情直接看到「没走到收尾」，不必翻完整 result_text
                _result_show = f"⚠️ {_pm} 疑似提前结束（未走到收尾）：{_result_show}"
            # Issue #4440：交付核实未通过 → 事件 result 前缀「Coding 未交付」+ 原因，
            # 用户在事件列表/详情直接看到未交付结论（不翻完整 result_text）。
            if _dv_failed:
                from src.domains.runtime.engine.delivery_verify import not_delivered_message
                _result_show = f"{not_delivered_message(_dv_result)}｜{_result_show}"
            # Issue #5370：零产出 → 事件 result 前缀带原因码（用户/机器一眼可判）
            if _wd_failed:
                from src.domains.runtime.engine.delivery_verify import (
                    codearts_write_denied_message)
                _result_show = f"{codearts_write_denied_message(_wd_result)}｜{_result_show}"
            # Issue #6405：结果无效（结构损坏/疑似退化/零有效交付）→ 事件 result
            # 前缀带原因码，用户在事件列表/详情直接看到无效交付结论。
            if _rv_failed:
                from src.domains.runtime.engine.result_validity import (
                    result_validity_message)
                _result_show = f"{result_validity_message(_rv_result)}｜{_result_show}"
            # Issue #4448：exit<0（信号终止）强制留因——_sig_cause 为函数级计算值
            # （worker 前缀标签优先，无标签兜底 unknown_termination，有平台驱逐事件才升级
            # sandbox_evict）；无结构化收尾
            # （_conclusion 为空）时统一文案前置进事件 result。
            if status == "failed" and _sig_cause:
                from src.domains.runtime.agents.failure_info import build_term_cause_text
                if not _conclusion and "cause=" not in (_result_show or ""):
                    _cause_text = build_term_cause_text(
                        _sig_cause, exit_code, sandbox_id=_sig_sandbox_id,
                        include_sandbox_id=True)
                    _result_show = (f"{_cause_text} | {_result_show}"
                                    if (_result_show or "").strip() else _cause_text)
                # Issue #5432：worker 已带 cause 前缀时也补 sandbox_id（缺值显式 null）。
                if "sandbox_id=" not in (_result_show or ""):
                    _sid_show = _sig_sandbox_id or "null"
                    _result_show = (f"{_result_show} sandbox_id={_sid_show}"
                                    if (_result_show or "").strip()
                                    else f"sandbox_id={_sid_show}")
            _failure_info = None
            if status == "failed":
                # Issue #5068：耗尽判死时把分类透传给 failure_info，保证
                # retryable / suggested_action 与 result 摘要同口径。
                _fail_error_class = ""
                try:
                    from src.domains.runtime.engine.transient_retry import (
                        resolve_failure_retry_record)
                    _retry_rec = resolve_failure_retry_record(
                        _task_errors_json(task_id))
                    _fail_error_class = _retry_rec.get("error_class") or ""
                except Exception as _fce:
                    log.warning(f"complete_task: failure class lookup failed for {task_id}: {_fce}")
                _result_show = _worker_failure_phrasing(
                    task, result_text, _result_show, exit_code)
                from src.domains.runtime.agents.failure_info import failure_info_for_exit
                # Issue #5281：失败原因取一手证据（worker 上报的 turn/stream 级 error 帧），
                # result_text 仅作 progress 辅助——不得把它当失败原因复用。
                _failure_info = failure_info_for_exit(
                    None, result_text or _result_show, exit_code,
                    cause=_sig_cause, error_frames=task_errors,
                    error_class=_fail_error_class,
                    sandbox_id=_sig_sandbox_id or None)
            if _asb_reason:
                # 看板/任务表可按 error_code 聚合；详情可见结论、原因、动作与账号
                from src.kernel.account_security import block_failure_info
                _failure_info = block_failure_info(_asb_reason, exit_code)
            update_event_complete(task["event_seq"], status, exit_code=exit_code,
                                  duration=duration,
                                  completed_at=datetime.now(timezone.utc).isoformat(),
                                  result=_result_show,
                                  structured_output=output or None,
                                  failure_info=_failure_info,
                                  revive_from_timeout_failed=(
                                      revive_from_timeout_failed and status == "completed"),
                                  task_id=task_id,
                                  repo_key=task.get("repo_key") or "",
                                  issue_id=task.get("issue_id") or "")
        except Exception as e:
            log.warning(f"complete_task finalize failed: {e}")
    # 疑似提前结束：标记落到 agent_tasks.errors（任务详情可见）；状态仍是 completed。
    # 非疑似场景不传 errors，避免覆盖 fail 路径写下的真实错误信息。
    _err_items = []
    if _asb_reason:
        _err_items.append(_asb_reason)
    if _premature:
        _err_items.append(
            f"{_pm} 未检测到收尾记录（actions/conclusion），疑似提前结束；工作可能未完成")
    # Issue #4448：exit<0 信号终止且无完整结构化收尾 → errors 强制写入可区分 cause
    # （「errors 为空的纯 failed (exit_code=-15)」口径归零；有结构化收尾时 exit 已被
    # override 为 0，此处不命中，假失败保护不变）。
    if (isinstance(exit_code, int) and exit_code < 0 and _sig_cause
            and not (_output_structured and _output_structured.get("actions")
                     and _output_structured.get("conclusion"))):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        _err_items.insert(0, build_term_cause_text(
            _sig_cause, exit_code, sandbox_id=_sig_sandbox_id,
            include_sandbox_id=True))
    # Issue #6696：信号终止归因 + 重派判定落 errors（结构化、按 termination_source 可查）。
    _term_extra = []
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, extract_attribution)
        _term_attr = extract_attribution(task_errors)
        if _term_attr:
            _te = attribution_entry(_term_attr)
            if _te:
                _term_extra.append(_te)
    except Exception:  # noqa: BLE001 - 归因落库失败不阻断收尾
        pass
    if isinstance(_term_rd, dict) and _term_rd.get("entry"):
        _term_extra.append(_term_rd["entry"])
    if _term_extra:
        _err_items = _term_extra + _err_items
    # Issue #4440：交付核实未通过 → 结构化错误码 + 原因落 agent_tasks.errors，
    # 任务详情可见且机器可判（不与瞬时重试码混淆）。
    if _dv_failed:
        from src.domains.runtime.engine.delivery_verify import delivery_unverified_error_entry
        _err_items.append(delivery_unverified_error_entry(
            _dv_result, (task or {}).get("skill") or ""))
    # Issue #5370：零产出结构化错误项（机器可判，不与交付核实码混淆）
    if _wd_failed:
        from src.domains.runtime.engine.delivery_verify import (
            codearts_write_denied_error_entry)
        _err_items.append(codearts_write_denied_error_entry(
            _wd_result, (task or {}).get("skill") or ""))
    # Issue #6405：结果无效 → 结构化错误码落 agent_tasks.errors（机器可判、可聚合）。
    if _rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_error_entry)
        _err_items.append(result_validity_error_entry(
            _rv_result, (task or {}).get("skill") or ""))
    _err_kw = ({"errors": json.dumps(_err_items, ensure_ascii=False)}
               if _err_items else {})
    # Issue #6026：账号安全策略拦截 → 终态「需人工处理」(blocked)，不得为 completed；
    # 事件侧仍按 failed 归档（失败归因通道不变）。
    # Issue #6405：疑似退化输出同样转 blocked 人工复核；结构损坏/零交付按 failed。
    from src.domains.runtime.engine.result_validity import OUTCOME_BLOCKED
    _rv_blocked = _rv_failed and _rv_outcome == OUTCOME_BLOCKED
    _task_terminal_status = (
        TASK_BLOCKED if (_asb_reason or _rv_blocked)
        else ("completed" if exit_code == 0 else "failed"))
    _category_kw = {}
    if _rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_demotion)
        _category_kw["failure_category"] = (
            result_validity_demotion(_rv_result).get("failure_category") or "")
    update_task_status(task_id, _task_terminal_status,
                       exit_code=exit_code, result_text=result_text or "",
                       usage_json=json.dumps(usage or {}), **_err_kw, **_category_kw)
    # Issue #4023：任务成功完成即打断「同 issue 连续失败」链（下一轮失败重新计数）。
    if exit_code == 0 and task:
        try:
            _reset_baseline_failure(task.get("issue_id"))
        except Exception as e:
            log.debug(f"complete_task: reset baseline failure chain skipped: {e}")
    # 新会话续接指针回写——仅写回 Issue 级执行会话
    # repo 级 devops_agent_session.runtime_session_id 已废弃（无消费方），不再回写。
    # 引擎守卫（B2）：usage.engine 为本次执行引擎（worker done 事件带上），回写时
    # 连同 session_engine 一起覆盖为本次引擎（最新产出者权威），消费端守卫比对用。
    # 陈旧异构指针不跳过而是直接覆盖——跳过会让坏指针永久滞留表里。
    _new_sid = (usage or {}).get("session_id") or ""
    _done_engine = (usage or {}).get("engine") or ""
    if _new_sid:
        try:
            from src.api.session_store import update_issue_session
            if task and task.get("issue_session_id"):
                update_issue_session(task["issue_session_id"], runtime_session_id=_new_sid,
                                     session_engine=_done_engine)
        except Exception as e:
            log.warning(f"complete_task update issue session failed: {e}")
    _t_agent = (task or {}).get("agent_type", "")
    _t_repo = (task or {}).get("repo_key", "")
    _t_skill = (task or {}).get("skill", "")
    _t_issue = (task or {}).get("issue_id", "")
    # Issue #4448：失败收尾日志降 WARNING 且文案改 Task ended (failed)——失败不再以
    # INFO Task completed 呈现（exit=0 成功路径文案/级别零回归）。
    if exit_code == 0:
        log.info(f"Task completed: {task_id} agent={_t_agent} repo={_t_repo} issue={_t_issue or '-'} skill={_t_skill} exit={exit_code} outcome=completed")
    else:
        log.warning(f"Task ended (failed): {task_id} agent={_t_agent} repo={_t_repo} issue={_t_issue or '-'} skill={_t_skill} exit={exit_code} outcome=failed" + (f" cause={_sig_cause}" if _sig_cause else ""))
    # Issue #627: SRE 生产发布任务终态回填（成功/失败都要回填——deploy_failed 分支
    # 恰在 exit!=0；钩子自带 production_release 锚点判断，普通任务零影响、幂等）
    if task and (task.get("agent_type") or "") == "sre" and task.get("issue_id"):
        try:
            _backfill_release_subissue_on_complete(task, exit_code, result_text or "")
        except Exception as _se:
            log.warning(f"complete_task production_release backfill failed: {_se}")

    # remote worker 模式下 _execute_agent 不执行，系统回帖 + 会话同步在此补触发
    if (exit_code == 0 or _asb_reason) and task and task.get("issue_id"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import (
                _post_result_to_issue, _issue_num_from,
            )
            from src.kernel.repo_key import from_repo_key
            _issue_id = task["issue_id"]
            _issue_num = _issue_num_from(_issue_id)
            _repo = from_repo_key(task["repo_key"]) or task.get("account") or ""
            _token = _get_task_token(task)
            _agent_type = task.get("agent_type") or ""
            _repo_key = task["repo_key"]
            _result_text = result_text or ""
            # Issue #6026：账号安全拦截时的降级发布文案（结论 + 失败原因 + 动作）。
            _post_text = _result_text
            if _asb_reason:
                _concl = ""
                try:
                    from src.api.event_store import parse_agent_output_json as _parse_asb_out
                    _concl = ((_parse_asb_out(_result_text) or {}).get("conclusion") or "")
                except Exception:
                    _concl = ""
                from src.kernel.account_security import block_post_text
                _post_text = block_post_text(_asb_reason, _concl or _result_text)
            # 回帖、部署登记与下游推进全部由画布节点与能力模块承担
            from src.domains.runtime.pipeline.flow_orchestrator import (
                resolve_task_flow_info, run_flow_post_completion)
            _evt_pl_obj = {}
            _ev_seq_int = int(task.get("event_seq") or 0)
            if _ev_seq_int > 0:
                try:
                    import json as _json_fp
                    with db_lock:
                        _ec_fp = _rt_db.cursor()
                        _er_fp = _ec_fp.execute("SELECT payload FROM events WHERE seq=?", (_ev_seq_int,)).fetchone()
                    if _er_fp and _er_fp[0]:
                        _p_fp = _json_fp.loads(_er_fp[0])
                        if isinstance(_p_fp, dict):
                            _evt_pl_obj = _p_fp
                except Exception:
                    _evt_pl_obj = {}
            _flow_driven, _flow_graph_obj, _flow_scene_id, _flow_step_id = resolve_task_flow_info(
                _repo_key or "",
                issue_id=_issue_id or "",
                scene_id=task.get("scene_id") or "",
                flow_step_id=task.get("flow_step_id") or "",
                agent_type=_agent_type or "",
                event_payload=_evt_pl_obj,
            )
            if _flow_graph_obj and not _asb_reason:
                try:
                    run_flow_post_completion(
                        _flow_graph_obj,
                        _flow_scene_id,
                        _flow_step_id,
                        repo_key=_repo_key or "",
                        repository=_repo or _repo_key or "",
                        issue_id=_issue_id or "",
                        issue_num=_issue_num or "",
                        pr_num=task.get("pr_number") or "",
                        title=str(task.get("title") or ""),
                        account=task.get("account") or "",
                        agent_type=_agent_type or "",
                        task_id=task_id or "",
                        event_seq=int(task.get("event_seq") or 0),
                        result_text=_result_text or _post_text or "",
                        summary_text=_post_text or _result_text or "",
                        token=_token or "",
                        source_tag="complete_task",
                    )
                except Exception as _fa_err:
                    log.warning(f"complete_task flow downstream actions failed: {_fa_err}")
                    try:
                        from src.domains.runtime.pipeline.flow_orchestrator import enqueue_flow_pending_dispatch
                        enqueue_flow_pending_dispatch(
                            flow_run_id=str(_evt_pl_obj.get("flow_run_id") or (f"run_{_ev_seq_int}" if _ev_seq_int else "")),
                            repo_key=_repo_key or "",
                            scene_id=_flow_scene_id or "",
                            step_id=_flow_step_id or "",
                            event_seq=_ev_seq_int,
                            payload={
                                "_outbox_kind": "post_completion",
                                "issue_id": _issue_id or "",
                                "issue_num": str(_issue_num or ""),
                                "pr_num": str(task.get("pr_number") or ""),
                                "title": str(task.get("title") or ""),
                                "account": task.get("account") or "",
                                "repository": _repo or _repo_key or "",
                                "agent_type": _agent_type or "",
                                "task_id": task_id or "",
                                "result_text": (_result_text or _post_text or "")[:12000],
                                "summary_text": (_post_text or _result_text or "")[:4000],
                            },
                            error=str(_fa_err),
                        )
                    except Exception as _ob_err:
                        log.debug(f"complete_task flow outbox enqueue failed seq={_ev_seq_int}: {_ob_err}")
            if _issue_num and _result_text:
                try:
                    from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am
                    with _dl:
                        _c = _rt_db.cursor()
                        _c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                                   (_repo_key, _issue_num))
                        _row = _c.fetchone()
                    if _row and _row[0]:
                        _am(_row[0], "agent", f"[{_agent_type.upper()} Agent] {_result_text[:3000]}")
                except Exception as _se:
                    log.warning(f"complete_task sync to conversation failed: {_se}")
        except Exception as _pe:
            log.warning(f"complete_task post-completion hooks failed: {_pe}")
    # 可观察性埋点：任务到达终态
    try:
        from src.domains.insight.public import record_task_terminal
        _terminal = "completed" if exit_code == 0 else "failed"
        _run_s = -1
        _total_s = -1
        if task:
            _now = datetime.now(timezone.utc)
            if task.get("started_at"):
                try:
                    _run_s = (_now - datetime.fromisoformat(task["started_at"])).total_seconds()
                except Exception:
                    pass
            if task.get("created_at"):
                try:
                    _total_s = (_now - datetime.fromisoformat(task["created_at"])).total_seconds()
                except Exception:
                    pass
            record_task_terminal(task_id, task.get("event_type") or task.get("agent_type") or "other",
                                 task.get("runtime_id", 0), _terminal, _run_s, _total_s)
    except Exception:
        pass
    # 事件总线：任务完成
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event("task:completed" if exit_code == 0 else "task:failed",
                               task_id=task_id, payload={"exit_code": exit_code})
    except Exception:
        pass


def fail_task(task_id, error, exit_code=-1, error_code: str = "", task_errors=None):
    _s = _svc()
    _rt_db, db_lock, log = _s._rt_db, _s.db_lock, _s.log
    TASK_BLOCKED, TASK_TIMEOUT_FAILED = _s.TASK_BLOCKED, _s.TASK_TIMEOUT_FAILED
    _R16_ERROR_MESSAGES = _s._R16_ERROR_MESSAGES
    get_task, update_task_status = _s.get_task, _s.update_task_status
    _get_task_token, _task_errors_json = _s._get_task_token, _s._task_errors_json
    _format_failure_error = _s._format_failure_error
    _fetch_issue_comments = _s._fetch_issue_comments
    _note_capacity_failure = _s._note_capacity_failure
    _notify_terminal_failure = _s._notify_terminal_failure
    _record_baseline_failure = _s._record_baseline_failure
    _baseline_escalate_enabled = _s._baseline_escalate_enabled
    _escalate_baseline_issue = _s._escalate_baseline_issue
    _task_created_key, _task_elapsed_ms = _s._task_created_key, _s._task_elapsed_ms
    is_auth_401_error = _s.is_auth_401_error
    # MR-2（2026-11-05）：task.finish span（fail 终态，与 complete_task 同款串联）
    # Issue #4767：error_code（LLM_CRED_MISSING / ENV_ASSEMBLY_* 等机器可读失败码）
    # 回填 worker 终态——task_errors 结构化条目 + events.failure_info.error_code；
    # 旧 worker 不传则空串，既有行为完全不变。
    # Issue #6445：task_errors 为 worker 上报的一手 error 帧。无 assistant 文本的
    # 失败只有文案，provider 空响应判据（标记+指纹）可能命中不了；帧里的结构化
    # error_kind 是恢复决策与 failure_info 的权威判据。
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {task_id} finish FAIL", {
            "task_id": task_id, "exit_code": exit_code,
            "outcome": "failed", "error_head": str(error or "")[:200],
        }, trace_context=(get_task(task_id) or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:
        pass
    task = get_task(task_id)
    # 幂等保护 0（接管修复 2026-11-10）：task 已 cancelled（人工终止 / 被接管）时，
    # worker 迟到的失败上报不得再动事件。实测：接管把事件标成 takeover 后 4 秒，
    # worker 的 fail 上报把事件改写成了 failed（cancel 后 worker 必然报失败）。
    if task and task.get("status") == "cancelled":
        log.info(f"Task {task_id} already cancelled, skip fail_task (error={str(error)[:60]})")
        return
    # 幂等保护：如果 task 已经 completed，不调 fail（防止 complete→fail 竞态覆盖）
    if task and task.get("status") == "completed":
        log.info(f"Task {task_id} already completed, skip fail_task (error={error[:60]})")
        return
    # 幂等保护 2：已 failed 的 task 重复收到 fail（worker 补报重放 / 多进程重复上报）
    # 直接跳过——否则每次重放都会重跑 finalize_event_archive + update_event_complete，
    # 把人工 redispatch 已 reset 回 running 的事件再写回 failed + 旧失败原因
    # （2026-10-19 补报重放事故：重派后 180ms 被旧任务僵尸上报劫持）。
    if task and task.get("status") == "failed":
        log.info(f"Task {task_id} already failed, skip fail_task (error={str(error)[:60]})")
        return
    # Issue #537 幂等保护 3：已 timeout_failed（pending 超时兜底终态）的任务
    # 不得被迟到的 worker 失败上报覆写为 plain failed（超时说明会被洗掉）。
    if task and task.get("status") == TASK_TIMEOUT_FAILED:
        log.info(f"Task {task_id} already timeout_failed, skip fail_task (error={str(error)[:60]})")
        return
    # Issue #4412 幂等保护 4：已 blocked（阻塞终态）的任务，迟到失败上报不得改写。
    if task and task.get("status") == TASK_BLOCKED:
        log.info(f"Task {task_id} already blocked, skip fail_task (error={str(error)[:60]})")
        return
    # Issue #4888 幂等保护 5：已回队（queued）的任务收到迟到的 worker failed 上报——
    # 容量预检/沙箱资源失败回队后，worker 的旧协程仍可能补报 failed。queued 是待执行
    # 状态，不是终态，不得被这条迟到上报改写成 failed（否则回炉+判死双写）。
    if task and task.get("status") == "queued":
        log.info(f"Task {task_id} already queued, skip late failed report "
                 f"(error={str(error)[:60]})")
        return
    # 过期上报丢弃：同一 event_seq 下已存在更晚创建的任务（redispatch / recover_orphans 重跑），
    # 说明本上报属于被取代的旧执行实例 → 不得回写任务终态，更不得回写事件终态。
    if task and task.get("event_seq"):
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT id, created_at FROM agent_tasks WHERE event_seq=?",
                          (task["event_seq"],))
                _sibs = c.fetchall() or []
            _mine = task.get("id") or task_id
            _mykey = _task_created_key(task.get("created_at"))
            _newer = ""
            for _sid, _sca in _sibs:
                if _sid == _mine:
                    continue
                if _task_created_key(_sca) > _mykey:
                    _newer = _sid
                    break
            if _newer:
                log.info(f"Stale fail report discarded: task {task_id} superseded by {_newer} "
                         f"(event_seq={task['event_seq']}); task/event state left intact")
                return
        except Exception as e:
            log.warning(f"fail_task stale-report check failed: {e}")
    # Issue #6696：信号终止归因在场时由专链判定可恢复性并幂等重派一次；
    # 回队或已在队列则跳过本次判死写入；升级窗口/不可恢复/重派耗尽只是不在此处拦截，
    # 继续走下方通用恢复链（backend/session/transient/spawn）后再判死。退出码符号由
    # 专链内部判定，此处不前置复检，避免与 complete/direct 两侧守卫集合分叉。
    _term_rd = None
    if task:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            _term_rd = _trd.handle_task_failure(
                task_id, task, exit_code=exit_code, task_errors=task_errors)
            if _term_rd and _term_rd.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Task {task_id}: termination redispatch "
                         f"{_term_rd.get('action')} (source="
                         f"{_term_rd.get('entry', {}).get('termination_source')}), "
                         f"skip fail_task")
                return
        except Exception as _tre:  # noqa: BLE001 - 判定失败退回既有恢复链
            log.warning(f"fail_task: termination redispatch check failed {task_id}: {_tre}")
            _term_rd = None
    # Issue #3928：spawn 期后端不可用（缺 CLI / 启动器不存在）→ 熔断故障 runtime 并
    # requeue 到健康同类型实例；超上限才继续走判死。必须先于通用瞬时重试判定。
    try:
        from src.domains.runtime.engine import backend_failover as _bf
        _fo = _bf.handle_task_failure(
            task_id, task, error, exit_code,
            error_kind=_bf.structured_empty_kind(task_errors))
        if _fo in ("requeued", "already_requeued"):
            log.info(f"Task {task_id}: backend unavailable → failover {_fo}, "
                     f"skip fail_task (exit={exit_code})")
            return
    except Exception as _fe:
        log.warning(f"fail_task: backend failover check failed for {task_id}: {_fe}")
    # Issue #4346：session 通道失败（session/new 100s 超时 / 无 LLM provider）→
    # 分类留痕 + 换引擎重试（requeue 归池，故障引擎进 session 冷却/熔断）；
    # 重试耗尽或无其它可用引擎 → 继续走判死（回落下一跳，不原地挂起）。
    # 必须先于 #403 瞬时重试：session 超时不经瞬时分类，否则只能直接 failed。
    try:
        from src.domains.runtime.engine import session_guard as _sg
        _so = _sg.handle_task_failure(task_id, task, error, exit_code)
        if _so in ("requeued", "already_requeued"):
            log.info(f"Task {task_id}: session channel failure → retry {_so} on another "
                     f"engine, skip fail_task (exit={exit_code})")
            return
        if _so in ("observed", "exhausted"):
            log.info(f"Task {task_id}: session channel classified ({_so}), continuing fail path")
    except Exception as _se:
        log.warning(f"fail_task: session guard check failed for {task_id}: {_se}")
    # Issue #4449：云沙箱建箱失败按 reason 分流（no_more_resource / quota_exceeded 可重试）。
    # 必须在 #403 瞬时重试之前——建箱文案（"no more resource"）不在 TRANSIENT_PATTERNS
    # 覆盖面内，且本机制有自己的 5s/15s/45s 梯度与累计计数（errors 的 SANDBOX_SETUP_STATS）。
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr
        _ss = _ssr.handle_task_failure(task_id, task, error, exit_code)
        if _ss == "scheduled":
            log.info(f"Task {task_id}: sandbox setup capacity failure scheduled for retry, "
                     f"skip fail_task (exit={exit_code})")
            return
    except Exception as _sse:
        log.warning(f"fail_task: sandbox setup retry check failed for {task_id}: {_sse}")
    # Issue #4888：沙箱平台限流/资源耗尽（运行中被杀 ProcessKilled/throttled、
    # CubeMaster 130597 / no more resource）→ 结构化归类为 sandbox_resource，原地回队
    # 并跳过判死；不扣引擎健康分。判定只读 failure_info.error_type/message 与失败上报
    # 文本（不含 result_text），业务输出 "throttled" 不会被误赦免。
    try:
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        from src.domains.runtime.engine import sandbox_resource as _srf
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr_sbx
        _sr_text = str(error or "")
        # 建箱失败由 sandbox_setup_retry 专门处理（含 retry_exhausted 终态），
        # 不得被运行期资源分类二次回队。
        _is_setup_error = ("sandbox setup failed" in _sr_text.lower()
                           or bool(_ssr_sbx.parse_setup_reason(_sr_text)))
        if _is_setup_error:
            _sr = None
        else:
            _sr_info = failure_info_for_exit(
                [error] if error else None, _sr_text, exit_code)
            _sr = _srf.handle_task_failure(
                task_id, task, failure_info=_sr_info, error=_sr_text, exit_code=exit_code)
        if _sr in ("requeued", "already_requeued"):
            log.info(f"Task {task_id}: sandbox resource failure -> {_sr}, "
                     f"skip fail_task (exit={exit_code})")
            return
    except Exception as _sre:
        log.warning(f"fail_task: sandbox resource check failed for {task_id}: {_sre}")
    # Issue #403：瞬时上游抖动自动重试（判定层收口，worker 失败上报路径）。
    # 终态幂等（completed/failed 跳过）与过期上报丢弃均已通过，此处任务仍
    # running；可重试（瞬时分类 ∧ 无写操作证据 ∧ attempts 未耗尽）则退避
    # requeue 并跳过本函数全部判死写入。
    try:
        # Issue #4449/#4888：建箱失败由 sandbox_setup_retry 独占（含容量类退避与
        # retry_exhausted 终态），其错过已处理完的建箱错误不得再经瞬时重试回队。
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr_tr
        _error_text = str(error or "")
        _is_setup_error = ("sandbox setup failed" in _error_text.lower()
                           or bool(_ssr_tr.parse_setup_reason(_error_text)))
        if not _is_setup_error:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(task_id, exit_code, _error_text):
                log.info(f"Task {task_id}: transient failure scheduled for retry, "
                         f"skip fail_task (exit={exit_code})")
                return
    except Exception as _e:
        log.warning(f"fail_task: transient retry check failed for {task_id}: {_e}")
    # Issue #4412：阻塞类错误（401/403/缺配置）→ 任务终态置 blocked（而非 plain failed），
    # 便于 UI/流水线区分「慢/排队」与「故障」，并把结构化原因交给收口钩子留痕/通知。
    _terminal_status = "failed"
    try:
        from src.domains.runtime.engine.stall_observe import (
            classify_blocking_error, blocked_observe_enabled)
        if task and blocked_observe_enabled() and classify_blocking_error(
                error, exit_code=exit_code,
                phase=str(task.get("event_type") or task.get("agent_type") or ""),
                agent_type=str(task.get("agent_type") or ""),
                engine=str(task.get("engine_name_snapshot") or task.get("engine") or "")):
            _terminal_status = TASK_BLOCKED
    except Exception as _bce:
        log.warning(f"fail_task: blocked classification failed task={task_id}: {_bce}")
    # MR-2（2026-11-05）：task.finish span（fail 终态，与 complete_task 同款串联）。
    # 架构审查 P2-6：放在全部幂等判定（completed / failed / timeout_failed / 过期上报 /
    # 瞬时重试）之后——被跳过的重放调用不再产生误导性的 finish FAIL span。
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {task_id} finish FAIL", {
            "task_id": task_id, "exit_code": exit_code,
            "outcome": "failed", "error_head": str(error or "")[:200],
        }, trace_context=(task or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:
        pass
    _result_show = None  # Issue #403：耗尽判死 → 分类失败摘要（无 event_seq 时保持 None）
    # Issue #6045：仓库归档识别——写路径失败（push 403 CH.00905403 / git-repo 404
    # Project not found）归一为结构化失败，任务记录可区分「仓库状态故障」与
    # 「代码交付失败」，并留存 request-id / 失败层 / 时间点。
    _archived_hint: dict = {}
    try:
        from src.kernel.repo_archive import (
            FAILURE_LAYER_EXECUTION_WRITE,
            REASON_ARCHIVED,
            REASON_PROJECT_NOT_FOUND,
            REPO_ARCHIVED,
            archive_failure_fields,
            build_error_payload,
            classify as _archive_reason,
        )
        _arch_parts = [str(error or "")]
        _structured_archive: dict = {}
        try:
            for _e in _task_errors_json(task_id) or []:
                if isinstance(_e, dict):
                    _arch_parts.append(str(_e.get("message") or ""))
                    if (str(_e.get("error_code") or "") == REPO_ARCHIVED
                            or bool(_e.get("repo_state_fault"))):
                        _structured_archive = _structured_archive or _e
                else:
                    _arch_parts.append(str(_e or ""))
        except Exception:  # noqa: BLE001 - 历史错误读取失败不阻断归档判别
            pass
        _arch_text = "\n".join(p for p in _arch_parts if p)
        # Issue #6045：worker 显式上报 error_code=repo_archived 或结构化证据时，
        # 即使文本无 marker 也必须落仓库状态故障（保留其 reason/request-id/时间点）。
        _structured_ec = str(error_code or "").strip()
        _has_structured = bool(_structured_archive) or _structured_ec == REPO_ARCHIVED
        _arch_reason = (str(_structured_archive.get("reason") or "")
                        or _archive_reason(404, _arch_text))
        if not _arch_reason and _has_structured:
            _arch_reason = REASON_ARCHIVED
        if _arch_reason:
            _arch_status = (404 if _arch_reason == REASON_PROJECT_NOT_FOUND else 403)
            _archived_hint = build_error_payload(
                status_code=_arch_status,
                text=_arch_text, repo=(task or {}).get("repo_key") or "",
                layer=str(_structured_archive.get("failure_layer") or "")
                or FAILURE_LAYER_EXECUTION_WRITE,
                reason=_arch_reason,
                request_id=str(_structured_archive.get("request_id") or ""),
                failed_at=str(_structured_archive.get("failed_at") or ""))
            _archived_hint.update(archive_failure_fields(_archived_hint))
            try:
                from src.domains.runtime.engine.repo_archive_watch import observe_repo_archived
                observe_repo_archived(
                    (task or {}).get("repo_key") or "",
                    source="execution_fail", payload=_archived_hint,
                    evidence=f"task={task_id}")
            except Exception as _oae:  # noqa: BLE001 - 观测失败不阻断判死
                log.warning(f"fail_task: repo_archive observe failed {task_id}: {_oae}")
    except Exception as _ae:  # noqa: BLE001 - 识别失败保持既有失败语义
        log.warning(f"fail_task: repo_archive detect failed {task_id}: {_ae}")
    # Issue #4449：建箱容量类失败耗尽 → `retry_exhausted` 明确结论（带 reason/provider/次数）
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr2
        _ssx = _ssr2.exhausted_summary(task_id)
        if _ssx:
            _result_show = _ssx
    except Exception as _sxe:
        log.warning(f"fail_task: sandbox setup exhausted summary failed for {task_id}: {_sxe}")
    _fail_error_class = ""  # Issue #5068：失败分类透传给 failure_info（retryable/建议动作）
    if _archived_hint and not _result_show:
        # Issue #6045：用户可见的失败结论必须区分「仓库状态故障」并附恢复指引。
        _result_show = (
            "仓库状态故障（repo_archived）：目标仓库当前不可写，本次并非代码交付失败。"
            f"{_archived_hint.get('recovery') or ''} "
            f"request-id={_archived_hint.get('request_id') or '-'}")
    if task and task.get("event_seq"):
        try:
            from src.api.event_store import update_event_complete
            # issue #403：耗尽后判死 → 分类失败摘要写 result（区分上游抖动 vs 配置错误）
            try:
                from src.domains.runtime.engine.transient_retry import (
                    format_stream_failure_result, resolve_failure_retry_record)
                _retry_rec = resolve_failure_retry_record(
                    _task_errors_json(task_id))
                if _retry_rec:
                    _fail_error_class = _retry_rec.get("error_class") or ""
                    _mf = {}
                    _elapsed_ms = _task_elapsed_ms(task)
                    try:
                        from src.domains.runtime.engine.model_failure import (
                            classify_model_failure, log_failure)
                        _mf = classify_model_failure(
                            (_retry_rec.get("reason") or "") + " " + str(error or ""), exit_code)
                        log_failure(
                            _mf, session_id=str(task.get("agent_session_id") or task_id),
                            model=str(task.get("engine_name_snapshot") or task.get("runtime_name") or ""),
                            elapsed_ms=_elapsed_ms,
                            attempts=_retry_rec.get("attempts") or 0,
                            source="fail_task")
                    except Exception as _mfe:
                        log.warning(f"fail_task: model failure classify failed for {task_id}: {_mfe}")
                    _result_show = format_stream_failure_result(
                        _fail_error_class, _retry_rec.get("attempts") or 0,
                        _retry_rec.get("max") or 0, _retry_rec.get("reason") or "",
                        exit_code=exit_code, errors=[str(error or "")],
                        category=_mf.get("category") or "",
                        upstream_status=_mf.get("upstream_status"),
                        elapsed_ms=_elapsed_ms,
                        model=str(task.get("engine_name_snapshot") or task.get("runtime_name") or ""))
            except Exception as _fe:
                log.warning(f"fail_task: failure summary build failed for {task_id}: {_fe}")
            from src.domains.runtime.agents.failure_info import failure_info_for_exit
            # Issue #5380：只对展示用 result 截断到 200 字；阶段归因必须看完整
            # error/errors（基线 reason= 常在 200 字之外），否则工作区阶段异常
            # 会被误判成 ProcessKilled/terminated。
            _fail_full = _result_show if _result_show is not None else (error or "")
            # Issue #6500：基线错误（expected/actual/ahead/behind/reason 六要素）必须
            # 全量透出——200 字截断会把 behind=476 读成 behind=4（#6412/#6444）。
            # 其余失败仍按展示需要截断到 200 字。
            from src.domains.runtime.engine.repogit import (
                parse_baseline_error_text as _parse_bl_text,
            )
            if _parse_bl_text(str(error or "")):
                _fail_msg = str(error or "")
            else:
                _fail_msg = (_fail_full or "")[:200]
            _fail_evidence = [error] if error else []
            if error_code:
                _fail_evidence.append({
                    "error_code": str(error_code), "message": str(error or "")})
            if _archived_hint:
                # Issue #6045：归档失败证据随失败上报进入归因链（含 request-id/层/时间）。
                _fail_evidence.append({
                    **archive_failure_fields(_archived_hint),
                    "message": str(error or "")[:800],
                })
            # Issue #4767：worker 显式上报的 error_code 写入 failure_info，
            # events detail 可区分 LLM_CRED_MISSING 与 ENV_ASSEMBLY_*。
            _fail_info = failure_info_for_exit(_fail_evidence or None,
                                               _fail_full, exit_code,
                                               error_class=_fail_error_class,
                                               error_frames=task_errors)
            if error_code and not _archived_hint:
                _fail_info["error_code"] = str(error_code)[:120]
            if _archived_hint:
                # Issue #6045：归档状态故障优先，覆盖通用退出码归因。
                _fail_info.update(archive_failure_fields(_archived_hint))
                _fail_info.update({"phase": "execution", "phase_label": "执行阶段"})
            # Issue #6511：失败终态也要带上最后已知事件（状态/seq）与原始 task/event
            # 关联，与补偿路径同口径，详情可直接定位原始回报与关联记录。
            try:
                from src.domains.runtime.agents.failure_info import attach_failure_context
                with db_lock:
                    _prev_ev = _rt_db.cursor().execute(
                        "SELECT status FROM events WHERE seq=?",
                        (task["event_seq"],)).fetchone()
                attach_failure_context(
                    _fail_info,
                    last_known_event={"status": (_prev_ev[0] if _prev_ev else ""),
                                      "seq": task["event_seq"]},
                    original_task_id=task_id,
                    original_event_seq=task["event_seq"])
            except Exception as _ctx_e:  # noqa: BLE001 - 关联增强失败不阻断失败落库
                log.debug(f"fail_task: attach failure context failed {task_id}: {_ctx_e}")
            update_event_complete(
                task["event_seq"], "failed", exit_code=exit_code,
                completed_at=datetime.now(timezone.utc).isoformat(),
                result=_fail_msg, task_id=task_id,
                failure_info=_fail_info,
                repo_key=task.get("repo_key") or "",
                issue_id=task.get("issue_id") or "")
        except Exception as e:
            log.warning(f"fail_task finalize failed: {e}")
    # Issue #5206：skill_mismatch 失败收敛（worker 路径）——守卫在 `_execute_task_impl`
    # 返回 `[skill_mismatch] ...` / `_started=False` 后最终经 fail_task 判死，此处补
    # 失败评论（含缺失文件清单）+ 状态收敛（awaiting_input/failed）+ seq 留痕。
    try:
        from src.domains.runtime.engine.skill_mismatch_converge import (
            converge_skill_mismatch_failure, is_skill_mismatch_reason)
        if task and is_skill_mismatch_reason(str(error or "")):
            converge_skill_mismatch_failure(
                task.get("repo_key") or "", task.get("issue_id") or "",
                int(task.get("event_seq") or 0), str(error or ""),
                diag={"code": "skill_mismatch",
                      "agent_type": task.get("agent_type") or "",
                      "reason": str(error or "")[:300],
                      "missing_files": []},
                agent_type=task.get("agent_type") or "")
    except Exception as _cmce:
        log.warning(f"fail_task: skill_mismatch converge failed task={task_id}: {_cmce}")
    # Issue #403：耗尽判死时 errors 合并而非覆盖——上方 retry 检查已把
    # TRANSIENT_RETRY_EXHAUSTED（分类/次数/摘要）写入 errors，直接覆盖会
    # 洗掉诊断记录（部署实测 V5 抓到）。追加侧语义见 transient_retry._append_task_error
    # （append 最新记录 + errs[-5:]，无头部保护需求——与判死合并的首条保护是不同场景）。
    # Issue #4023：完整错误结构化落库（JSON 优先）——基线异常把 to_dict() 字段
    # 与错误码一并写入 errors；其他异常保持原始文本，兼容既有消费方。
    _err_log, _err_struct = _format_failure_error(error)
    _new_err = str(error) if error else ""
    if _err_struct is not None:
        _new_err = {"error_code": "WORKSPACE_BASELINE_MISMATCH",
                    "message": _err_log}
        _new_err.update(_err_struct)
    elif _archived_hint:
        # Issue #6045：仓库状态故障入库为结构化 errors 条目，区分代码交付失败。
        _new_err = {
            **archive_failure_fields(_archived_hint),
            "message": _err_log,
            "repo": _archived_hint.get("repo") or (task or {}).get("repo_key") or "",
        }
        if error_code:
            _new_err["worker_error_code"] = str(error_code)
    elif error_code:
        # Issue #4767：无结构化异常对象时，worker 显式上报的 error_code 升级为
        # 结构化 errors 条目（与 TRANSIENT_RETRY_* 同构，可按 error_code 检索）。
        _new_err = {"error_code": str(error_code), "message": _err_log}
    # Issue #6696：信号终止归因与重派判定落 agent_tasks.errors（只新增结构化条目）。
    _term_extra = []
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, extract_attribution)
        _term_attr = extract_attribution(task_errors)
        if _term_attr:
            _entry = attribution_entry(_term_attr)
            if _entry:
                _term_extra.append(_entry)
    except Exception:  # noqa: BLE001 - 归因落库失败不阻断判死
        pass
    if isinstance(_term_rd, dict) and _term_rd.get("entry"):
        _term_extra.append(_term_rd["entry"])
    _fail_errors = json.dumps((_term_extra + ([_new_err] if _new_err else [])))
    try:
        _prior = _task_errors_json(task_id)
        if _prior:
            # 保留既有结构化记录（dict 的 TRANSIENT_RETRY_* 诊断），原文去重合并
            _merged = _term_extra + ([_new_err] if _new_err else []) + [
                e for e in _prior if e != _new_err and e != str(error)][:4]
            _fail_errors = json.dumps(_merged[:5])
    except Exception:
        pass
    # 外审第 5 轮实测发现：update_task_status 写入后，下方 NO_TOKEN_AVAILABLE
    # 段的两段式追加 + [-5:] 截断会把首位的本次失败原因挤出去（5 条满载场景：
    # final = hist0-3 + NO_TOKEN，new failure 丢失）。已改为按信息价值截断
    # （首条永不挤掉），复现测试见 tests/test_transient_retry.py UC7-3。
    # 失败原因双写（chat-remote-failure-hint-design §2.1）：失败路径 result_text 此前恒空，
    # chat 远端轮询只读 result_text → 用户只见光秃秃「查询失败」。此处同步写入可读原因，
    # errors 仍保留原始排障详情（可能含结构化诊断 dict，如 TRANSIENT_RETRY_*）。
    _result_text_write = (_result_show if _result_show is not None else "") \
        or _err_log
    # Issue #6132：磁盘/容量类失败（ENOSPC/EDQUOT/EIO）→ 给失败 runtime 打容量标记，
    # 冷却期内不再被认领（复用既有熔断/认领排除，不新增派发链路）。
    try:
        _cap_parts = [str(error or ""), str(error_code or "")]
        if isinstance(_new_err, dict):
            _cap_parts.extend([str(_new_err.get("error_code") or ""),
                               str(_new_err.get("message") or "")])
        elif _new_err:
            _cap_parts.append(str(_new_err))
        for _e in _task_errors_json(task_id) or []:
            if isinstance(_e, dict):
                _cap_parts.extend([str(_e.get("error_code") or ""),
                                   str(_e.get("message") or "")])
            elif _e:
                _cap_parts.append(str(_e))
        _note_capacity_failure(
            task, error="\n".join(p for p in _cap_parts if p), error_code=error_code)
    except Exception as _cpe:  # noqa: BLE001 - 容量标记失败不阻断失败落库
        log.warning(f"fail_task: capacity probe failed {task_id}: {_cpe}")
    update_task_status(task_id, _terminal_status, exit_code=exit_code,
                       result_text=_result_text_write,
                       errors=_fail_errors)
    # Issue #372 R10/R16.1: 统一 token 过期检测（fail_task 统一入口）
    # task failed 时检查 error 是否含 401/auth 错误
    # R16.1: 按 token 来源统一分流（用户 / 全局 / 仓库级 / session），不再只针对路径 B
    # R18: 委托 TokenResolver.detect_and_mark_expired 验证 + 标记 + 返回 error_code
    # P2-2: 加 exit_code < 0 前置条件 + 按词匹配（避免 issue 号 401、耗时 401s 误报）
    _is_401 = False  # R16.6: 初始化供后续无 token 检测使用
    try:
        _err_str = str(error or "")
        # R20.19.2: 空 token 检测在 401 关键词检测之前执行（短路优先）
        # R20.19.1: task 获取 token 为空时直接写 NO_TOKEN_AVAILABLE
        _task_token = _get_task_token(task) if task else ""
        if not _task_token and task:
            _rk = task.get("repo_key") or ""
            if _rk:
                try:
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                        _row = c.fetchone()
                        _existing_errors = []
                        if _row and _row[0]:
                            try:
                                _existing_errors = json.loads(_row[0])
                                if not isinstance(_existing_errors, list):
                                    _existing_errors = [str(_existing_errors)]
                            except (json.JSONDecodeError, TypeError):
                                _existing_errors = [str(_row[0])]
                        _already_has_code = any(
                            isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE"
                            for e in _existing_errors
                        )
                        if not _already_has_code:
                            _existing_errors.append({
                                "error_code": "NO_TOKEN_AVAILABLE",
                                "message": _R16_ERROR_MESSAGES["NO_TOKEN_AVAILABLE"],
                                "rebind_url": "/#settings",
                            })
                            # 按信息价值截断：首条（本次失败原因）永不挤掉
                            # （外审第 5 轮：旧 [-5:] 在满载时把新错误截没了）
                            _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_existing_errors), task_id))
                            _rt_db.commit()
                except Exception:
                    pass
        # P2-2: 收紧 401 匹配——去掉单独 "unauthorized" 关键词（太宽泛，权限不足 403 也可能含此词）
        # R20.19.4: 扩展关键词列表——git clone/push 失败的 error 可能不含 "401 unauthorized"
        _is_401 = exit_code < 0 and is_auth_401_error(_err_str)
        if _is_401 and task:
            _rk = task.get("repo_key") or ""
            if _rk:
                # R18: 委托 TokenResolver 统一检测 + 标记
                from src.kernel.token_resolver import TokenResolver
                from src.domains.mgmt.public import create_provider_from_repo_key
                _provider = create_provider_from_repo_key(_rk)
                _resolver = TokenResolver(_provider)
                _error_code = _resolver.detect_and_mark_expired(_rk)

                if _error_code:
                    _expired_provider = _provider.provider_name  # "gitcode" / "github"
                    _issue_id = task.get("issue_id") or ""
                    _comment_token = ""

                    def _global_comment() -> str:
                        """全局 bot 令牌（D37/S57 统一入口，按 provider 派生；失败降级空串）。"""
                        try:
                            from src.domains.mgmt.public import get_global_bot_token_for

                            return get_global_bot_token_for(_expired_provider) or ""
                        except Exception as _gce:  # noqa: BLE001 - 回帖失败不阻断收尾
                            log.warning(f"fail_task: global comment token unavailable: {_gce}")
                            return ""

                    # R18.6.9: 评论 token 通过 handler.get_comment_token() 获取
                    # handler 内部按级别差异化选择评论 token（含 fallback）
                    try:
                        from src.kernel.token_resolver import create_action_handler
                        # R25.3: 回帖链用 resolve_config_level（不走过期短路），保留 best-effort 行为
                        _resolve_result = _resolver.resolve_config_level(_rk)
                        _resolve_result.issue_id = _issue_id
                        _handler = create_action_handler(_resolve_result)
                        if _handler:
                            _comment_token = _handler.get_comment_token(_resolve_result) or ""
                        else:
                            # 无 handler → 全局 bot token（统一入口，按 provider 派生）
                            _comment_token = _global_comment()
                    except Exception as _cte:
                        log.warning(f"fail_task: handler.get_comment_token failed: {_cte}")
                        # fallback：全局 bot 令牌；仍为空再用任务令牌
                        _comment_token = _global_comment()
                        if not _comment_token:
                            _comment_token = _get_task_token(task) or ""

                    # R14.18: task errors 改为 append 模式——读取已有 errors → append error_code → 写回
                    # 保留原始错误详情（如 401 响应体），dashboard 同时显示原始错误和过期提示
                    _token_expired_err = {
                        "error_code": _error_code,
                        "message": _R16_ERROR_MESSAGES.get(_error_code, "token expired or revoked"),
                        "provider": _expired_provider,
                        "rebind_url": "/#account",
                    }
                    try:
                        with db_lock:
                            c = _rt_db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                            _row = c.fetchone()
                            _existing_errors = []
                            if _row and _row[0]:
                                try:
                                    _existing_errors = json.loads(_row[0])
                                    if not isinstance(_existing_errors, list):
                                        _existing_errors = [str(_existing_errors)]
                                except (json.JSONDecodeError, TypeError):
                                    _existing_errors = [str(_row[0])]
                            # R16.1.6 幂等：已存在相同 error_code 则不重复 append
                            _already_has_code = any(
                                isinstance(e, dict) and e.get("error_code") == _error_code
                                for e in _existing_errors
                            )
                            if not _already_has_code:
                                _existing_errors.append(_token_expired_err)
                                # 限制 errors 列表长度（dashboard _errors[:3] 切片，保留最近 5 条）
                                # 首条保护式（与 NO_TOKEN 段同修，外审 P0）：本次失败原因永不挤掉，
                                # 截断只作用于历史部分
                                _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                                _err_obj = json.dumps(_existing_errors)
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_err_obj, task_id))
                                _rt_db.commit()
                    except Exception:
                        pass
                    # issue 回帖提示用户重新绑定
                    # P2-1 去重：同一 issue 多个 task 401 失败时，只发一条"Token 已过期"评论
                    if _issue_id and _comment_token:
                        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue, _issue_num_from
                        from src.kernel.repo_key import from_repo_key
                        _issue_num = _issue_num_from(_issue_id)
                        _repo = from_repo_key(_rk) or task.get("account") or ""
                        if _issue_num and _repo:
                            # S76/D51：平台展示名按 repo_key 前缀取卡 name（gitee 仓不再显示 GitCode）
                            from src.domains.runtime.vcs.platform_card import display_name_for_repo_key
                            _pName = display_name_for_repo_key(_rk)
                            _msg = (
                                f"<!-- grape-auto-comment -->\n"
                                f"⚠️ {_pName} Token 已过期或被撤销，本次任务未能完成。"
                                f"请在设置页重新绑定 {_pName} Token 后重试。"
                            )
                            # 去重：查 issue 已有评论，若已含"Token 已过期"则跳过（避免重复刷屏）
                            _already_notified = False
                            try:
                                _comments = _fetch_issue_comments(
                                    _rk, _repo, _issue_num, _comment_token
                                )
                                _already_notified = any(
                                    "Token 已过期" in (_c.get("body") or "")
                                    for _c in (_comments or [])
                                    if isinstance(_c, dict)
                                )
                            except Exception:
                                pass  # 查询失败不阻断发帖（降级为原行为：可能重复发帖）
                            if not _already_notified:
                                try:
                                    # R18.6.10: 走 handler.post_issue_comment()
                                    from src.kernel.token_resolver import create_action_handler
                                    # R25.3: 回帖链用 resolve_config_level（不走过期短路），保留 best-effort 行为
                                    _resolve_r = _resolver.resolve_config_level(_rk)
                                    _resolve_r.issue_id = _issue_id
                                    _h = create_action_handler(_resolve_r)
                                    if _h:
                                        _ok = _h.post_issue_comment(_rk, _issue_num, _msg, _resolve_r, task.get("agent_type") or "agent")
                                        if not _ok:
                                            raise RuntimeError("handler.post_issue_comment returned False")
                                    else:
                                        _post_result_to_issue(
                                            _repo, _issue_num, _msg, _comment_token,
                                            task.get("agent_type") or "", _rk,
                                            agent_result=False, task_id=task_id,
                                            seq=task.get("event_seq"),
                                        )
                                except Exception as _pe:
                                    log.warning(f"fail_task: R10 issue comment post failed: {_pe}")
                                    # R20.2.1: 回帖失败不静默——append COMMENT_POST_FAILED
                                    try:
                                        with db_lock:
                                            c = _rt_db.cursor()
                                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                                            _row2 = c.fetchone()
                                            _errs2 = []
                                            if _row2 and _row2[0]:
                                                try:
                                                    _errs2 = json.loads(_row2[0])
                                                    if not isinstance(_errs2, list):
                                                        _errs2 = [str(_errs2)]
                                                except (json.JSONDecodeError, TypeError):
                                                    _errs2 = [str(_row2[0])]
                                            _has_cpf = any(isinstance(e, dict) and e.get("error_code") == "COMMENT_POST_FAILED" for e in _errs2)
                                            if not _has_cpf:
                                                _errs2.append({
                                                    "error_code": "COMMENT_POST_FAILED",
                                                    "message": "failed to post comment to issue (token expired or no permission)",
                                                })
                                                # 首条保护式（同 UC7-3 家族）：头部诊断不被挤掉
                                                _errs2 = _errs2[:1] + _errs2[1:][-4:] if len(_errs2) > 5 else _errs2
                                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs2), task_id))
                                                _rt_db.commit()
                                    except Exception:
                                        pass
    except Exception as _e:
        log.warning(f"fail_task: R10/R16 token expiry check failed: {_e}")
    # R16.6: 无 token 检测——task 失败且无 401 时，检查是否因无 token 导致
    # 所有策略返回空（token 被短路或未配置）→ 写 NO_TOKEN_AVAILABLE error_code
    if task and not _is_401:
        try:
            _rk = task.get("repo_key") or ""
            if _rk:
                from src.kernel.token_resolver import TokenResolver
                from src.domains.mgmt.public import create_provider_from_repo_key
                _provider = create_provider_from_repo_key(_rk)
                _resolver = TokenResolver(_provider)
                _has_token = _resolver.get_token(_rk)
                if not _has_token:
                    _no_token_err = {
                        "error_code": "NO_TOKEN_AVAILABLE",
                        "message": _R16_ERROR_MESSAGES["NO_TOKEN_AVAILABLE"],
                        "rebind_url": "/#settings",
                    }
                    try:
                        with db_lock:
                            c = _rt_db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                            _row = c.fetchone()
                            _existing_errors = []
                            if _row and _row[0]:
                                try:
                                    _existing_errors = json.loads(_row[0])
                                    if not isinstance(_existing_errors, list):
                                        _existing_errors = [str(_existing_errors)]
                                except (json.JSONDecodeError, TypeError):
                                    _existing_errors = [str(_row[0])]
                            _already_has_code = any(
                                isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE"
                                for e in _existing_errors
                            )
                            if not _already_has_code:
                                _existing_errors.append(_no_token_err)
                                # 首条保护式（同 UC7-3 家族）：头部诊断不被挤掉
                                _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                                _err_obj = json.dumps(_existing_errors)
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_err_obj, task_id))
                                _rt_db.commit()
                    except Exception:
                        pass
        except Exception as _e:
            log.warning(f"fail_task: R16.6 no-token check failed: {_e}")
    # 死 session 检测（smart-session-recovery-design.md §2.3）：
    # 同一 issue_agent_session 下连续 ≥3 次 exit_code < 0（-15/-1/timeout）→ 清空 runtime_session_id
    # exit_code 由 worker fail 上报透传（超时/-1、引擎崩溃码）；不传时默认 -1；
    # exit=1（快速失败如 key/config 问题）不计入 session 故障，避免误清
    _isid = (task or {}).get("issue_session_id") or ""
    if _isid and exit_code < 0:
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute(
                    "SELECT exit_code FROM agent_tasks WHERE issue_session_id=? ORDER BY created_at DESC LIMIT 3",
                    (_isid,))
                rows = c.fetchall()
                if len(rows) >= 3 and all((r[0] or 0) < 0 for r in rows):
                    from src.api.session_store import update_issue_session
                    # 指针与引擎标记一起清，防残留 engine 标记让后续异构引擎回写被误拦
                    update_issue_session(_isid, runtime_session_id="", session_engine="")
                    log.info(f"fail_task: dead session detected (consecutive failures), cleared runtime_session_id for {_isid}")
        except Exception as e:
            log.warning(f"fail_task session check failed: {e}")
    _ft = get_task(task_id) or {}
    log.warning(f"Task failed: {task_id} agent={_ft.get('agent_type', '')} repo={_ft.get('repo_key', '')} issue={_ft.get('issue_id', '') or '-'} skill={_ft.get('skill', '')} exit={exit_code} outcome={_terminal_status} err={_err_log}")
    # Issue #4023：同 issue 同 reason 连续失败打点——达阈值升级 ERROR 并带
    # `baseline_mismatch_repeat` 标记（含次数/窗口/首次与最近发生时间/全字段）。
    if _err_struct:
        try:
            _repeat = _record_baseline_failure(
                _err_struct.get("issue"), _err_struct.get("reason"), task_id=task_id,
                repo_key=str((task or {}).get("repo_key") or ""),
                error_type="WORKSPACE_BASELINE_MISMATCH")
            if _repeat.get("triggered"):
                _first_iso = datetime.fromtimestamp(
                    _repeat["first_at"], timezone.utc).isoformat()
                _last_iso = datetime.fromtimestamp(
                    _repeat["last_at"], timezone.utc).isoformat()
                log.error(
                    "baseline_mismatch_repeat issue=#{} reason={} count={} threshold={} "
                    "window_s={:.0f} first_at={} last_at={} path={} expected_baseline={} "
                    "actual_head={} ahead={} behind={} requested_baseline={} "
                    "expected_baseline_tip={} deduped={}".format(
                        _repeat.get("issue"), _repeat.get("reason"),
                        _repeat.get("count"), _repeat.get("threshold"),
                        _repeat.get("window_seconds") or 0, _first_iso, _last_iso,
                        _err_struct.get("path", ""),
                        _err_struct.get("expected_baseline", ""),
                        _err_struct.get("actual_head", ""),
                        _err_struct.get("ahead", ""),
                        _err_struct.get("behind", ""),
                        _err_struct.get("requested_baseline", ""),
                        _err_struct.get("expected_baseline_tip", ""),
                        _repeat.get("deduped")))
            # Issue #4410：连续同因失败达升级阈值 → needs-human + im 告警 + 暂停自动重派
            #（同 task 去抖由 _record_baseline_failure 的 task_id 判据负责）。
            if _repeat.get("escalate") and _baseline_escalate_enabled():
                _esc = _escalate_baseline_issue(task, _err_struct, _repeat)
                if _esc.get("escalated"):
                    log.info(f"Task {task_id} baseline escalation applied "
                             f"issue=#{_err_struct.get('issue')} "
                             f"pause={_esc.get('pause')} label={_esc.get('label')} "
                             f"im={_esc.get('im')}")
        except Exception as _re:
            log.warning(f"fail_task: baseline repeat alert failed: {_re}")
    # 可观察性埋点：任务失败
    try:
        from src.domains.insight.public import record_task_terminal, record_task_failed
        _run_s = -1
        _total_s = -1
        if task:
            _now = datetime.now(timezone.utc)
            if task.get("started_at"):
                try:
                    _run_s = (_now - datetime.fromisoformat(task["started_at"])).total_seconds()
                except Exception:
                    pass
            if task.get("created_at"):
                try:
                    _total_s = (_now - datetime.fromisoformat(task["created_at"])).total_seconds()
                except Exception:
                    pass
            record_task_terminal(task_id, task.get("event_type") or task.get("agent_type") or "other",
                                 task.get("runtime_id", 0), _terminal_status, _run_s, _total_s)
            record_task_failed(task_id, task.get("event_type") or task.get("agent_type") or "other",
                               task.get("runtime_id", 0), str(error)[:200])
    except Exception:
        pass
    # 事件总线：任务失败
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event(f"task:{_terminal_status}", task_id=task_id,
                               payload={"exit_code": exit_code, "error": str(error)[:200]})
    except Exception:
        pass
    # Issue #4412：阻塞类错误（401/403/缺配置）→ 结构化 blocked_reason + Issue 时间线
    # 留痕 + 多级通知（含修复指引）。best-effort：观测增强不得改写失败主路径。
    try:
        from src.domains.runtime.engine.stall_observe import maybe_handle_blocked_failure
        maybe_handle_blocked_failure(task_id, task, error, exit_code)
    except Exception as _boe:
        log.warning(f"fail_task: blocked observability failed task={task_id}: {_boe}")
    # Issue #6139：失败终态自动 IM 通知（error kind）。放在所有重试阶梯/换实例判定之后
    # ——只有真正走到判死（含 dead-letter）才发，一次网络抖动不会给用户发三张卡。
    try:
        _tf = _notify_terminal_failure(task_id, _ft, error, exit_code, error_code,
                                       _terminal_status)
        if _tf.get("notified"):
            log.info(f"fail_task: terminal failure notified task={task_id} "
                     f"reason={_tf.get('reason')}")
    except Exception as _tne:
        log.warning(f"fail_task: terminal failure notify failed task={task_id}: {_tne}")

