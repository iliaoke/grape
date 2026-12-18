import json

from src.kernel.config import log

_R16_ERROR_MESSAGES = {
    "TOKEN_EXPIRED": "user token expired or revoked",
    "GLOBAL_TOKEN_EXPIRED": "global bot token expired or revoked",
    "REPO_TOKEN_EXPIRED": "repo bot token expired or revoked",
    "SESSION_TOKEN_EXPIRED": "devops agent session token expired or revoked",
    "NO_TOKEN_AVAILABLE": "no token available for this repo",
}


def _task_elapsed_ms(task) -> int | None:
    """任务 started_at → completed_at（或当前）耗时毫秒；无法解析返回 None。"""
    if not isinstance(task, dict):
        return None
    try:
        from datetime import datetime, timezone

        def _dt(v):
            if not v:
                return None
            _v = datetime.fromisoformat(str(v))
            if _v.tzinfo is None:
                _v = _v.replace(tzinfo=timezone.utc)
            return _v

        _start = _dt(task.get("started_at") or task.get("created_at"))
        if not _start:
            return None
        _end = _dt(task.get("completed_at")) or datetime.now(timezone.utc)
        _ms = max(0, int((_end - _start).total_seconds() * 1000))
        # 异常种子/跨代任务（started_at 为远古占位）不参与耗时展示与日志。
        return _ms if _ms <= 24 * 3600 * 1000 else None
    except Exception:
        return None


def _strip_task_diagnostics(errors_raw):
    """去掉 agent_tasks.errors 里 diagnostic=True 的条目（#2790 token 诊断等）。

    `errors` 既是诊断通道又是失败原因来源：诊断条目不得抢占 fail 兜底的「真实原因」。
    解析失败/非 JSON → 原样返回（保持历史兼容）。
    """
    _raw = str(errors_raw or "")
    if not _raw.lstrip().startswith("["):
        return errors_raw
    try:
        _vals = json.loads(_raw)
    except Exception:
        return errors_raw
    if not isinstance(_vals, list):
        return errors_raw
    _kept = [e for e in _vals if not (isinstance(e, dict) and e.get("diagnostic"))]
    return json.dumps(_kept, ensure_ascii=False) if _kept else ""


def friendly_failure_hint(task: dict | None) -> tuple[str, str]:
    """失败任务 → (发生了什么, 下一步行动) 的友好提示（chat-remote-failure-hint-design §2.2）。

    纯判定、无副作用、不写库；输入 `get_task` 的行 dict。
    输入为空 / 未命中任何分类 → 兜底「原始原因截断 + 参考任务详情/worker 日志」，
    严禁返回空文案（避免再次出现「查询失败: 」空尾）。
    """
    if not task:
        return "任务不存在或已被清理", "请重新发起对话重试"
    _errors = _strip_task_diagnostics(task.get("errors") or "")
    _result = task.get("result_text") or ""
    _stderr = task.get("stderr") or ""
    _exit = task.get("exit_code")
    # 统一检索串：errors 可能是 JSON 数组/dict/字符串，统一展平后拼接
    _haystack = " ".join(str(x) for x in [_errors, _result, _stderr])
    # token 类：先精确分 NO_TOKEN（仓库未配置凭据，比"授权失效"更贴切），再走通用映射
    # （复用既有映射；401 已由 fail_task 内 detect 处理，这里只做展示分类）
    if "NO_TOKEN_AVAILABLE" in _haystack or "no token available" in _haystack:
        return "仓库未配置可用凭据", "请检查仓库的机器人/token 配置后重试"
    for _code, _msg in _R16_ERROR_MESSAGES.items():
        if _code in _haystack:
            return "登录/授权状态失效（%s）" % _msg, "请重新授权后重试"
    # Issue #6009：公共池模型三分类（额度/上游超时/流式网络中断）优先给出专属提示；
    # 未命中三类时继续走既有引擎/超时/兜底分类。
    try:
        from src.domains.runtime.engine.model_failure import (
            CATEGORY_NETWORK, CATEGORY_QUOTA, CATEGORY_TIMEOUT,
            classify_model_failure, format_user_message, log_failure)
        _mf = classify_model_failure(_haystack, _exit, has_output=bool(_result.strip()))
        if _mf.get("category") in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
            _attempts = 0
            try:
                _parsed = json.loads(_errors) if str(_errors or "").lstrip().startswith("[") else []
                if isinstance(_parsed, list):
                    _attempts = sum(
                        1 for e in _parsed
                        if isinstance(e, dict)
                        and e.get("error_code") in ("TRANSIENT_RETRY", "TRANSIENT_RETRY_EXHAUSTED"))
            except Exception:
                _attempts = 0
            _can_resume = not any(
                _m in _haystack.lower() for _m in
                ("session not found", "retrying without session", "session lost"))
            _model = str(task.get("engine_name_snapshot") or task.get("runtime_name") or "")
            _elapsed_ms = _task_elapsed_ms(task)
            log_failure(_mf, session_id=str(task.get("agent_session_id") or task.get("id") or ""),
                        model=_model, elapsed_ms=_elapsed_ms, attempts=_attempts,
                        source="friendly_failure_hint")
            # B2 数值五源：重试上限真值 = GRAPE_TRANSIENT_RETRY_MAX（src/kernel/config.py:1096，
            # env 可覆盖，默认 3）——与 chat 瞬态重试同一来源，不再写死 3；
            # attempts>0 才展示分母，无重试记录时保持 0（不虚报上限）。
            from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX as _RETRY_MAX
            _hint = format_user_message(
                _mf, attempts=_attempts,
                max_retries=(_RETRY_MAX if _attempts else 0),
                elapsed_ms=_elapsed_ms, model=_model, can_resume=_can_resume)
            _action = {
                CATEGORY_QUOTA: "请在「自定义模型」配置自有 API-Key 后重试，或等待额度刷新",
                CATEGORY_TIMEOUT: "请稍后重试，或简化问题后重发；同一会话可继续追问",
                CATEGORY_NETWORK: "请检查网络后重试；同一会话可继续追问",
            }[_mf["category"]]
            if not _can_resume:
                _hint += "原会话上下文已失效，无法从断点续跑，已尝试开启新会话。"
                _action = "请重新发起对话；若仍失败请参考任务详情或 worker 日志排障"
            return _hint, _action
    except Exception as _mfe:
        log.warning(f"friendly_failure_hint: model failure classify failed: {_mfe}")
    # 引擎崩溃 / CLI 或数据版本不兼容（本次事故类：SQLiteError / replacement_seq 等）
    _eng_cli_markers = ("engine exit_code", "SQLiteError", "no such column", "databaseMigrations",
                        "localMigrations", "migration", "cli not found", "exit_code=")
    if any(_m in _haystack.lower() or _m in _haystack for _m in _eng_cli_markers):
        _detail = ""
        if _exit is not None:
            _detail = f"（exit_code={_exit}）"
        return (f"引擎执行异常{_detail}：本地引擎 CLI 可能损坏或与数据版本不兼容",
                "请检查所选 worker 上的引擎是否正常，或更换引擎后重试")
    # 超时
    if (_exit is not None and (str(_exit).startswith("-") or int(_exit or 0) < 0)) \
            or "timed out" in _haystack.lower() or "timeout" in _haystack.lower() \
            or "超时" in _haystack:
        return "任务执行超时", "请稍后重试，或简化问题后重发"
    # 兜底：原始原因截断（取 errors ≈ result ≈ stderr 首个非空）
    _raw = ""
    for _src in (_errors, _result, _stderr):
        if _src:
            _raw = str(_src)
            break
    _raw = " ".join(_raw.split())[:200]
    if not _raw:
        _raw = "引擎未报告具体错误信息"
    return f"执行失败：{_raw}", "请参考任务详情或 worker 日志排障"
