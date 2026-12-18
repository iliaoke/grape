from __future__ import annotations

from src.kernel import db_registry
from src.kernel.config import log


def canonical_engine(engine_name: str | None) -> str:
    """由引擎实例名推导规范引擎键（前缀最长匹配；未知 → opencode）。"""
    from src.domains.runtime.engine.instances import canonical_engine as _impl

    return _impl(engine_name)


def usage_retry_engine(engine_name: str | None) -> bool:
    """该引擎 usage 为空时是否值得短重试一次。"""
    from src.domains.runtime.engine.instances import usage_retry_engine as _impl

    return _impl(engine_name)


def to_display(name: str) -> str:
    """API 出口统一显示名转换（内部名 → 展示名）。"""
    from src.domains.runtime.engine.instances import to_display as _impl

    return _impl(name)


def engine_mounts_to_credential(credential_id, host_name: str | None,
                                cred_device_name: str | None) -> bool:
    """引擎是否挂载到某凭据的设备（与设备视图挂载逻辑同一口径）。"""
    from src.domains.runtime.engine.instances import engine_mounts_to_credential as _impl

    return _impl(credential_id, host_name, cred_device_name)


def instance_name(engine_type: str, device_name: str, credential_id) -> str:
    """派生唯一引擎实例名（`{display}-{device_suffix}`）。"""
    from src.domains.runtime.engine.instances import instance_name as _impl

    return _impl(engine_type, device_name, credential_id)


def resolve_instance_id(engine_name: str, scope: str | None = None) -> int | None:
    """按唯一引擎名解析 agent_runtimes.id。"""
    from src.domains.runtime.engine.instances import resolve_instance_id as _impl

    return _impl(engine_name, scope)


def scope_of_runtime(rid: int) -> str | None:
    """返回 runtime 行所属 scope（user/repo/global）。"""
    from src.domains.runtime.engine.instances import scope_of_runtime as _impl

    return _impl(rid)


def known_agent_roles() -> set[str]:
    """合法节点角色集合（KNOWN_AGENT_ROLES 的可调用门面，避免再导出常量）。"""
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as _roles

    return set(_roles)


def node_agent_role(node) -> str:
    """解析节点角色名（agent_type）——id 优先、tag 兜底。"""
    from src.domains.runtime.engine.engine_select import node_agent_role as _impl

    return _impl(node)


def node_matches_agent_role(node, role) -> bool:
    """节点是否匹配指定角色——id 优先、tag 兜底。"""
    from src.domains.runtime.engine.engine_select import node_matches_agent_role as _impl

    return _impl(node, role)


def precheck_scene(scene_id: str, repo_key: str = "", user: dict | None = None,
                   explicit: bool = True,
                   skip_terminal_sre: bool = False) -> dict:
    """场景可执行性预校验（只读；供 mgmt 下派场景目录复用同一把尺子）。"""
    from src.domains.runtime.scene_precheck import precheck_scene as _impl

    return _impl(scene_id, repo_key, user=user, explicit=explicit,
                 skip_terminal_sre=skip_terminal_sre)


def selector_candidate_engines(selector: dict, agent_type: str, repo_key: str = "",
                               user_id: int = 0) -> tuple:
    """selector 候选集 + 分层排除原因（入队即时校验）。"""
    from src.domains.runtime.engine.engine_select import selector_candidate_engines as _impl

    return _impl(selector, agent_type, repo_key, user_id)


def validate_selector_tags(tags, scene_values=None) -> str:
    """保存端 L1 语法校验（服务端为权威）。"""
    from src.domains.runtime.engine.engine_select import validate_selector_tags as _impl

    return _impl(tags, scene_values)


def load_engine_selection() -> dict:
    """读引擎选择配置；缺失/损坏回默认。"""
    from src.domains.runtime.engine.engine_select import load_engine_selection as _impl

    return _impl()


def engines_by_ids(engine_ids: list[int], repo: str, cfg: dict) -> list[dict]:
    """按 runtime_id 列表查引擎详情（含 scope/priority）。"""
    from src.domains.runtime.engine.engine_select import _engines_by_ids as _impl

    return _impl(engine_ids, repo, cfg)


def norm_repo(repo_key: str) -> str:
    """仓库标识归一化为 owner/repo。"""
    from src.domains.runtime.engine.engine_select import _norm_repo as _impl

    return _impl(repo_key)


def get_scene_engine_selector(scene_id: str, agent_type: str, repo_key: str = "",
                             user_id: int = 0) -> dict | None:
    """读场景 node 的 engine_selector。"""
    from src.domains.runtime.engine.engine_select import get_scene_engine_selector as _impl

    return _impl(scene_id, agent_type, repo_key, user_id)


def get_scene_pool_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0, issue_creator: str = "",
                              source_out: dict | None = None) -> str | None:
    """限定广播引擎列表（JSON 字符串，供 pool_engine_ids 使用）。

    Issue #3790：source_out（可选出参）透传 engine_select 的来源上抛契约，
    场景未在仓内 scene pool 登记时写入 pool_engine_source=scene_missing。
    """
    from src.domains.runtime.engine.engine_select import get_scene_pool_engine_ids as _impl

    return _impl(scene_id, agent_type, repo_key, user_id, issue_creator, source_out)


def resolve_default_engine(repo_key: str, agent_type: str = "") -> int | None:
    """托管默认选择：专属 → 全局 → 本机直连。"""
    from src.domains.runtime.engine.engine_select import resolve_default_engine as _impl

    return _impl(repo_key, agent_type)


def query_engines(repo_key: str, scope: str, agent_type: str = "",
                  username: str = "", user_id: int | str = 0) -> list[dict]:
    """某仓库在某档位的候选引擎（repo/global/local/user）。

    user scope：user_id 非空时按 owner_id 精确过滤（2026-11-20），
    owner_id 为空的存量行用 username 兜底。
    兼容旧行为：底层读失败吞异常返回空集。需要区分「查询失败/真空引擎」的
    调用方（#3857 口径）改用 query_engines_status。
    """
    from src.domains.runtime.engine.engine_select import query_engines as _impl

    return _impl(repo_key, scope, agent_type, username, user_id)


def query_engines_status(repo_key: str, scope: str, agent_type: str = "",
                         username: str = "", user_id: int | str = 0) -> dict:
    """query_engines 的结构化变体（PR #2865 QA round-6 F1，#3857 口径）。

    返回 ``{"engines": [...], "degraded": bool, "reason": str}``：
    底层 DB 读失败**上抛**并转为 degraded=True（reason=query_failed 或
    runtime_domain_unavailable），不再吞成空集——调用方（/chat/config）
    的降级置位对真实故障可达。engines 为该档候选列表。
    """
    from src.domains.runtime.engine import engine_select as _es

    try:
        engines = _es.query_engines(repo_key, scope, agent_type=agent_type,
                                    username=username, user_id=user_id,
                                    _raise_on_failure=True)
        return {"engines": engines, "degraded": False, "reason": ""}
    except Exception as _exc:
        reason = "query_failed"
        try:
            db_registry.route_of("runtime")
        except db_registry.DomainUnavailable:
            reason = "runtime_domain_unavailable"
        except Exception:  # noqa: BLE001 - 仅分档探测，失败保持 query_failed
            pass
        # PR #2865 QA round-8 O2（降级留痕）：单档读失败必须有服务端 trace——
        # 旧行为底层至少有一条 warning，上抛改造后不得变静默。
        log.warning(f"query_engines_status({scope}) degraded ({reason}): {_exc}")
        return {"engines": [], "degraded": True, "reason": reason}


def cleanup_scene_engine_bindings(rid_list: list, commit: bool = True) -> int:
    """从所有活跃场景 nodes_json 中移除对 rid_list 引擎的绑定。"""
    from src.domains.runtime.engine.engine_select import cleanup_scene_engine_bindings as _impl

    return _impl(rid_list, commit)


def get_detached_engine_hints(scene_row_id: int = 0, runtime_ids: list | None = None,
                              repo_key: str = "") -> dict:
    """查询场景/引擎的被解绑提示信息（Issue #3909：返回 {hints, degraded, reason}）。

    表归 runtime 域，本包装层只做转发；实现内部按域取连接（`cursor_for("runtime")`），
    失败显式降级，不再把「查询失败」吞成空列表。
    """
    from src.domains.runtime.engine.engine_select import get_detached_engine_hints as _impl

    return _impl(scene_row_id, runtime_ids, repo_key)


def explain_engine_selection(repo_key: str, agent_type: str, scene_id: str = "",
                             user_id: int = 0, issue_creator: str = "") -> dict:
    """解释某 (repo, agent_type, scene) 的引擎候选与过滤全景。"""
    from src.domains.runtime.engine.engine_select import explain_engine_selection as _impl

    return _impl(repo_key, agent_type, scene_id, user_id, issue_creator)


def engine_health_ok(credential_id, status, healthy, installed, last_seen_at,
                     stale_seconds: int | None = None) -> bool:
    """引擎可达性判定的唯一真源（供 mgmt 只读消费，Issue #3508）。"""
    from src.domains.runtime.engine.health import engine_health_ok as _impl

    return _impl(credential_id, status, healthy, installed, last_seen_at, stale_seconds)


def derive_runtime_health(status: str, last_seen_at: str | None,
                          now: float | None = None) -> str:
    """在线态派生的唯一入口（status 为 agent_runtimes 在线态真源）。"""
    from src.domains.runtime.engine.health import derive_runtime_health as _impl

    return _impl(status, last_seen_at, now)


def probe_blocks_backend(engine_name: str, probe_status: str, error: str = "") -> bool:
    """探活结果是否表明引擎后端不可用（Issue #4228，复用 #3928 四态判定）。

    唯一判据在 ``backend_capability.status_from_probe``：``degraded``（spawn/模型
    不可达）与 ``unavailable``（命令缺失/自述未安装）属 :data:`BLOCKING_STATUSES`，
    即「引擎跑不了活」；``ok``/``pending``/``unknown``（未纳管引擎、探针自身异常）
    不阻断——不把「没探过」画成「离线」。dashboard 汇总改用本判据，禁止在
    insight 侧另抄一份 probe 状态黑名单（#1487 各拿一把尺子的根因）。
    """
    from src.domains.runtime.engine.backend_capability import (
        BLOCKING_STATUSES,
        status_from_probe,
    )

    return status_from_probe(engine_name, probe_status, error) in BLOCKING_STATUSES


_engines_by_ids = engines_by_ids
_norm_repo = norm_repo
