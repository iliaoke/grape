"""Cross-domain table ownership copy audit extracted from db_setup.py."""
from __future__ import annotations

import os

from src.kernel.config import log


def run_table_ownership_copy_audit(*, db, cleanup_gate_fn, audit_ops_fn, destructive_ddl_fn) -> None:
    from src.kernel import table_ownership as _own

    try:
        row = db.execute("SELECT DATABASE()").fetchone()
        dbname = str((row[0] if row else "") or "")
    except Exception as e:
        log.debug(f"[TABLE_OWNERSHIP_AUDIT] skip: {e}")
        return
    dom = _own._domain_from(dbname)
    if not dom:
        log.debug(f"[TABLE_OWNERSHIP_AUDIT] skip {dbname or '?'}: 判不出域，不做跨域副本审计")
        return
    try:
        items = _own.audit_foreign_copies(db, dbname, strict=True)
    except Exception as e:
        log.warning(f"[TABLE_OWNERSHIP_AUDIT] 无法审计 {dbname}（不等于干净）: {e}")
        raise
    if not items:
        log.info(f"[TABLE_OWNERSHIP_AUDIT] {dbname} (owner={dom}): clean")
        return
    empty = [i for i in items if i["kind"] == "empty_copy"]
    diverge = [i for i in items if i["kind"] == "divergent_copy"]
    unknown = [i for i in items if i["kind"] == "unknown_rows"]
    log.warning(
        f"[TABLE_OWNERSHIP_AUDIT] {dbname}: 别域副本 {len(items)} 张 "
        f"(空 {len(empty)} / 非空 {len(diverge)} / 行数未知 {len(unknown)})；"
        f"裸 SQL 会读到空表或旧数据且不报错，断言数据面请走 owner 域 public 原语"
    )
    for i in diverge:
        log.warning(
            f"[TABLE_OWNERSHIP_AUDIT] `{i['table']}` owner={i['owner']} 本库 {i['rows']} 行 "
            f"→ 非空副本，可能该部署真源在此，需人工裁决后再迁，禁止自动删"
        )
    for i in unknown:
        log.warning(
            f"[TABLE_OWNERSHIP_AUDIT] `{i['table']}` owner={i['owner']} 行数未知 "
            f"→ 不做任何自动处理（先人工确认）"
        )
    if os.environ.get("GRAPE_TABLE_COPY_CLEANUP", "").strip().lower() in ("1", "true", "on"):
        if not cleanup_gate_fn():
            raise RuntimeError(
                "cleanup gate 未过（本实例版本低于 meta.min_code_version），"
                "本次不清理副本，跳过不盖章"
            )
        failed: list[str] = []
        for i in empty:
            detail = {
                "migration": "202611210005",
                "table": i["table"],
                "owner": i["owner"],
                "rows": i["rows"],
                "db": dbname,
                "role": os.environ.get("GRAPE_PROCESS_ROLE", ""),
            }
            try:
                audit_ops_fn("table_copy_cleanup", {**detail, "phase": "before"})
                _own.drop_empty_copy(
                    db, i["table"],
                    execute_ddl=lambda ddl: destructive_ddl_fn(db, ddl, kind_hint="cleanup"),
                )
                audit_ops_fn("table_copy_cleanup", {**detail, "phase": "after"})
                log.warning(f"[TABLE_COPY_CLEANUP] dropped empty copy `{i['table']}` (owner={i['owner']})")
            except Exception as e:
                failed.append(f"{i['table']}: {e}")
                log.warning(f"[TABLE_COPY_CLEANUP] skip `{i['table']}`: {e}")
        if failed:
            raise RuntimeError("table copy cleanup incomplete: " + "; ".join(failed))
