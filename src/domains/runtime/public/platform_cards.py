from __future__ import annotations


def get_platform_card(provider: str):
    """按 provider 取平台卡快照（未注册 → None；内存缓存 TTL 300s）。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card as _impl

    return _impl(provider)


def list_vcs_platforms() -> list[str]:
    """已注册（内置默认 + 表配置）的平台 provider 列表。"""
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms as _impl

    return _impl()


def platform_gates_workflow_write(provider: str) -> bool:
    """Issue #6174：该平台是否按凭据 scope 门禁 workflow 文件写（读平台卡 workflows_write）。"""
    from src.domains.runtime.vcs.platform_card import (
        platform_gates_workflow_write as _impl,
    )

    return _impl(provider)


def invalidate_platform_card_cache() -> None:
    """主动失效平台卡内存缓存（表配置写入后调用）。"""
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache as _impl

    return _impl()


def build_platform_card(provider: str, raw: dict):
    """由原始配置构建并校验平台卡（非法配置抛 PlatformCardError）。"""
    from src.domains.runtime.vcs.platform_card import build_platform_card as _impl

    return _impl(provider, raw)


def card_field_overrides(submitted: dict, card) -> dict:
    """管理面提交值与当前生效卡的字段差异（A2 覆盖层，只记变化过的键）。"""
    from src.domains.runtime.vcs.platform_card import card_field_overrides as _impl

    return _impl(submitted, card)


def compute_card_overrides(submitted: dict, current_json: str = "") -> dict:
    """管理面保存后该记的覆盖层（契约）：{provider: 提交整卡} + 现有 meta → 新覆盖。"""
    from src.domains.runtime.vcs.card_overrides import CardOverrides
    from src.domains.runtime.vcs.platform_card import base_platform_card as _base

    # prune_stale：升级后与新基线等价的旧覆盖一并清掉（否则"改了不生效"会一直留到人工清理）
    return (CardOverrides.from_json(current_json)
            .recompute(submitted, _base)
            .prune_stale(_base)
            .by_provider)


def platform_card_overrides_meta_key() -> str:
    """覆盖层 meta 契约键（调用方不必硬编码字符串）。"""
    from src.domains.runtime.vcs.card_overrides import META_KEY

    return META_KEY


def base_platform_card(provider: str):
    """不含管理面覆盖层的卡（管理面保存时的 diff 基线）。"""
    from src.domains.runtime.vcs.platform_card import base_platform_card as _impl

    return _impl(provider)


def module_for(provider: str):
    """取 provider 对应的 VCS 后端模块（providers 注册表口径）。"""
    from src.domains.runtime.vcs.providers import module_for as _impl

    return _impl(provider)


def pr_web_path(provider: str) -> str:
    """provider 模块声明的 PR 网页路径（能力位缺失时回落 "pull"）。"""
    from src.domains.runtime.vcs.providers import _MODULES as _mods

    return getattr(_mods.get(provider), "PR_WEB_PATH", "pull") or "pull"


def hosting_full_flow_providers() -> list[str]:
    """声明支持托管全流程（HOSTING_FULL_FLOW）的 provider 列表。"""
    from src.domains.runtime.vcs.providers import _MODULES as _mods

    return sorted(p for p, m in _mods.items() if getattr(m, "HOSTING_FULL_FLOW", False))


def default_vcs_provider() -> str:
    """内置默认平台（平台卡声明序首）；不可用时返回空串。"""
    try:
        from src.domains.runtime.vcs.platform_card import _DEFAULT_CARDS_RAW as _raw

        return next(iter(_raw), "")
    except Exception:
        return ""


def native_issue_number(value):
    """issue 编号保持平台原生形态（int 平台返回 int；字符串 ident 平台返回 str）。"""
    from src.domains.runtime.vcs.api_client import _native_issue_number as _impl

    return _impl(value)


_native_issue_number = native_issue_number
