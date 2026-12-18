import os
from dataclasses import dataclass
from typing import Callable, Optional

from src.kernel.config import log

MIGRATION_KINDS = ("safe", "backfill", "cleanup", "legacy-stamp")


@dataclass
class Migration:
    """一条注册进版本表执行器的迁移。"""
    version: str                       # '202611010001'（日期+序号，升序执行）
    name: str
    kind: str                          # MIGRATION_KINDS 之一
    fn: Optional[Callable[[], None]] = None   # legacy-stamp 无 fn
    # 这条迁移该由哪个域库执行（三库模式：各域进程只跑自己域的条目）。
    # 默认 mgmt = 历史行为；只碰 runtime 表的迁移必须标 ("runtime",)，否则
    # mgmt 进程会「加列被归属守卫跳过、预检又判未完成」永远不盖章。
    domains: tuple = ("mgmt",)
    # 执行后置校验（#3648）：fn 正常返回后、盖章前调用；不达标抛错 = 不盖章。
    # 同号不同名（跨分支 renumber 撞号）时也用它判定目标是否真的到位：
    # 校验通过 → 视为已执行；校验失败 → 重跑幂等 fn 再校验（禁止静默跳过）。
    # 类型放宽为 Callable：实际校验函数可带 conn=None 关键字（供测试注入）、
    # 可返回清单（如 verify_skill_classification_columns 返回列名列表），
    # Callable[[], None] 与实现不符（QA：类型声明失真）。
    post_check: Optional[Callable] = None

    def __post_init__(self):
        if self.kind not in MIGRATION_KINDS:
            raise ValueError(f"unknown migration kind: {self.kind}")
        if self.kind != "legacy-stamp" and not callable(self.fn):
            raise ValueError(f"migration {self.version} kind={self.kind} 缺 fn")


_MIGRATION_DOMAINS = ("mgmt", "runtime", "insight")


def _process_role() -> str:
    """进程角色（server / event / worker / insight）。"""
    for key in ("GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME"):
        val = (os.environ.get(key) or "").strip().lower()
        if val:
            return val
    return ""


def current_migration_domain() -> str:
    """本进程负责的迁移域（只在三库分库模式下返回非空）。

    三级判定（2026-11-21 补齐后两级）：

      ① `GRAPE_MIGRATION_OWNER` 显式声明 → 直接用（部署脚本的权威来源）；
      ② 缺省/非法 → 由本进程库名推断（`<db_runtime>` → runtime）；
      ③ 仍判不出 → 由进程角色映射（event → runtime / insight → insight / server → mgmt）。

    **为什么必须补 ② ③**：owner 为空时本函数返回空串 = 不筛域，mgmt 进程会以
    「全量迁移」形态把别域 DDL 建进自己的库，而 event/insight 的域迁移入口会直接
    return（本域库永远拿不到该有的列和台账表）。实测后果：迁移 202611200006 把
    `agent_runtimes.desired_plugins` 建进了 `<db_mgmt>`（该表 0 行），而
    `<db_runtime>` 有 19 行却缺这一列 → 引擎注册连续 500 unknown column。
    部署脚本漏一个 env 就能造成这种「盖章在错库、列没建」的假绿，必须由代码兜住。

    - 单库部署（`GRAPE_DOMAIN_LIB` 非 1）仍返回空串 = 跑全量，历史行为不变。
    - 返回空串的语义是「不筛」，调用方据此决定是否按 `Migration.domains` 过滤。
    """
    if (os.environ.get("GRAPE_DOMAIN_LIB") or "").strip() not in ("1", "true", "yes"):
        return ""
    dom = (os.environ.get("GRAPE_MIGRATION_OWNER") or "").strip().lower()
    if dom in _MIGRATION_DOMAINS:
        return dom
    # ② 库名推断（DEVOPS_DB_NAME 优先，其次角色名）
    try:
        from src.kernel import db_registry as _dbreg

        inferred = (_dbreg.current_domain() or "").strip().lower()
        if inferred in _MIGRATION_DOMAINS:
            return inferred
    except Exception as e:  # noqa: BLE001 - 推断失败继续走角色映射
        log.debug(f"current_migration_domain: db_registry 推断失败: {e}")
    # ③ 角色映射
    role = _process_role()
    if role in ("server", "mgmt", "main"):
        return "mgmt"
    if role == "event":
        return "runtime"
    if role == "insight":
        return "insight"
    return ""


def _migration_domain_allows(m: "Migration", owner: str) -> bool:
    """owner 非空时：只允许 owner 域登记过的迁移（缺省登记域=mgmt）。"""
    if not owner:
        return True
    return owner in (m.domains or ("mgmt",))
