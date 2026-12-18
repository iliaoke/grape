from __future__ import annotations


def get_storage():
    """取对象存储后端（未配置返回 None）。"""
    from src.domains.runtime.storage import get_storage as _impl

    return _impl()


def get_skill_storage():
    """取技能包对象存储后端（未配置返回 None）。"""
    from src.domains.runtime.storage import get_skill_storage as _impl

    return _impl()


def sanitize_storage_error_text(text, limit: int = 300) -> str:
    """Issue #4413 S5：存储错误文本脱敏（剔除 AK/SK/Signature/securityToken）+ 截断。"""
    from src.domains.runtime.storage import sanitize_error_text as _impl

    return _impl(text, limit=limit)


def storage_error_diagnostics(exc, limit: int = 300):
    """Issue #4413 S5：StorageError → 脱敏白名单诊断 dict（非 StorageError → None）。"""
    from src.domains.runtime.storage import storage_error_payload as _impl

    return _impl(exc, limit=limit)


def skill_key(scope: str, owner: str, skill_name: str, version: int | None = None,
              rand8: str | None = None) -> str:
    """生成技能 zip 对象键（与 storage 同一口径）。"""
    from src.domains.runtime.storage import skill_key as _impl

    return _impl(scope, owner, skill_name, version, rand8)


def zip_cache_get(object_key: str):
    """读磁盘 zip 缓存字节（未命中返回 None）。"""
    from src.domains.runtime.storage import zip_cache_get as _impl

    return _impl(object_key)


def zip_cache_get_with_hash(object_key: str):
    """读磁盘 zip 缓存字节 + 内容哈希 + skill_id（未命中返回 None）。"""
    from src.domains.runtime.storage import zip_cache_get_with_hash as _impl

    return _impl(object_key)


def zip_cache_put(object_key: str, data: bytes, content_hash: str = "",
                  skill_id: int = 0) -> None:
    """写入磁盘 zip 缓存（原子替换 + LRU 清理）。"""
    from src.domains.runtime.storage import zip_cache_put as _impl

    return _impl(object_key, data, content_hash, skill_id)


def mem_cache_invalidate(key: str) -> None:
    """失效单个内存缓存项。"""
    from src.domains.runtime.storage import mem_cache_invalidate as _impl

    return _impl(key)


def invalidate_skill_caches(object_key: str) -> None:
    """失效某个技能对象键相关的内存缓存。"""
    from src.domains.runtime.storage import invalidate_skill_caches as _impl

    return _impl(object_key)


def get_skill_zip_bytes(object_key: str, skill_name: str = ""):
    """取技能 zip 字节（缓存优先，回源后端）。"""
    from src.domains.runtime.storage import get_skill_zip_bytes as _impl

    return _impl(object_key, skill_name)


def skill_md_content(object_key: str, skill_name: str):
    """读技能包内 SKILL.md 文本（不存在返回 None）。"""
    from src.domains.runtime.storage import skill_md_content as _impl

    return _impl(object_key, skill_name)


def list_zip_sub_skills(zip_bytes: bytes, skill_name: str) -> list:
    """列出技能 zip 内的子技能。"""
    from src.domains.runtime.storage import list_zip_sub_skills as _impl

    return _impl(zip_bytes, skill_name)


def read_zip_sub_skill(zip_bytes: bytes, skill_name: str, sub_name: str):
    """读技能 zip 内指定子技能（不存在返回 None）。"""
    from src.domains.runtime.storage import read_zip_sub_skill as _impl

    return _impl(zip_bytes, skill_name, sub_name)


def rebuild_scene_skill_ref(market_id: int, nodes: list, scene_name: str = "",
                           repo_key: str = ""):
    """重建 scene_skill_ref（DELETE + INSERT）。"""
    from src.domains.runtime.storage.scene_sync import _rebuild_scene_skill_ref as _impl

    return _impl(market_id, nodes, scene_name, repo_key)


_rebuild_scene_skill_ref = rebuild_scene_skill_ref
