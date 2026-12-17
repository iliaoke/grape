"""Repo credential backfill & verification helpers extracted from db_setup.py."""
from __future__ import annotations

from src.kernel.config import log

REPO_BOT_BACKFILL_VERSION = "202611220001"
REPO_BOT_BACKFILL_NAME = "backfill-repo-bot-token-columns-to-rc"

_REPO_BOT_TOKEN_COLS = (
    "bot_gitcode_token", "bot_github_token",
    "bot_gitee_token", "bot_gitlab_token",
)

_REPO_CRED_COLS = (
    "bot_gitcode_token", "gitcode_webhook_token",
    "bot_github_token", "github_webhook_token",
    "bot_gitee_token", "gitee_webhook_token",
    "bot_gitlab_token", "gitlab_webhook_token",
)


def managed_repos_columns_probe(c) -> "tuple[set[str], str]":
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = bool(_is_mysql_backend())
    except Exception:
        is_mysql = False
    if is_mysql:
        try:
            rows = c.execute(
                "SELECT COLUMN_NAME FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='managed_repos'"
            ).fetchall()
            return {r[0] for r in rows}, ""
        except Exception as e:
            msg = f"managed_repos column probe failed: {e}"
            log.warning(msg)
            return set(), msg
    try:
        return {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}, ""
    except Exception as e:
        msg = f"managed_repos column probe failed: {e}"
        log.warning(msg)
        return set(), msg


def managed_repos_columns(c) -> "set[str]":
    cols, _error = managed_repos_columns_probe(c)
    return cols


def _rc_bot_repo_keys() -> "set[str]":
    try:
        from src.domains.insight import public as _insight_public
        rows = _insight_public.list_repo_credential_rows()
    except Exception as e:
        log.warning(f"rc bot rows read failed: {e}")
        return set()
    return {r[1] for r in rows if len(r) > 4 and r[2] == "bot" and (r[3] or "")}


def backfill_repo_credentials_from_columns(*, db, db_lock, mgmt_mig, insight_mig) -> int:
    from src.kernel.id_gen import uuid7_str

    n = 0
    per_col: dict = {}
    with db_lock:
        c = db.cursor()
        cols = managed_repos_columns(c)
        if not cols:
            return 0
        for col in _REPO_CRED_COLS:
            if col not in cols:
                per_col[col] = 0
                continue
            cred_type = "bot" if col.startswith("bot_") else "webhook"
            rows = c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall()
            k = 0
            for repo_key, val in rows:
                cur = c.execute(
                    insight_mig.INSERT_IGNORE_GRAPE_T_REPO_CREDENTIALS,
                    (uuid7_str(), repo_key, cred_type, val or ""),
                )
                k += int(getattr(cur, "rowcount", 0) or 0)
            per_col[col] = k
            n += k
        db.commit()
    if n:
        log.info(f"grape_t_repo_credentials backfill of repo-registry columns: {per_col} (rows filled={n})")
    return n


def backfill_repo_bot_token_columns_to_rc(
    dry_run: bool = False, *, db, db_lock, mgmt_mig, insight_mig
) -> dict:
    from src.kernel.id_gen import uuid7_str

    report: dict = {
        "dry_run": bool(dry_run),
        "scanned": 0,
        "would_fill": 0,
        "filled": 0,
        "per_column": {},
        "missing": [],
        "probe_ok": True,
        "error": "",
    }
    try:
        from src.domains.mgmt.user.db import _decrypt_repo_secret, _encrypt_repo_secret
    except Exception as e:
        log.warning(f"bot backfill: crypto import failed, skip: {e}")
        return report

    missing: list[str] = []
    seen_missing: set = set()
    rc_bot = _rc_bot_repo_keys()
    with db_lock:
        c = db.cursor()
        cols, probe_error = managed_repos_columns_probe(c)
        if probe_error:
            report["probe_ok"] = False
            report["error"] = probe_error
            return report
        if not cols:
            return report
        for col in _REPO_BOT_TOKEN_COLS:
            filled_col = 0
            report["per_column"][col] = 0
            if col not in cols:
                continue
            for repo_key, val in c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall():
                report["scanned"] += 1
                if repo_key in rc_bot:
                    continue
                first_seen = repo_key not in seen_missing
                if first_seen:
                    seen_missing.add(repo_key)
                    missing.append(repo_key)
                    report["would_fill"] += 1
                if dry_run or not first_seen:
                    continue
                try:
                    _norm = _encrypt_repo_secret(_decrypt_repo_secret(val or ""))
                except Exception as _de:
                    log.warning(f"bot backfill: decrypt failed for {repo_key}.{col}, raw copy: {_de}")
                    _norm = val or ""
                cur = c.execute(
                    insight_mig.INSERT_IGNORE_GRAPE_T_REPO_CREDENTIALS,
                    (uuid7_str(), repo_key, "bot", _norm),
                )
                wrote = int(getattr(cur, "rowcount", 0) or 0)
                filled_col += wrote
                report["filled"] += wrote
            report["per_column"][col] = filled_col
        if not dry_run:
            db.commit()
        else:
            db.rollback()
    report["missing"] = missing
    if report["filled"]:
        log.info(f"bot credential backfill -> grape_t_repo_credentials: {report['per_column']} (rows filled={report['filled']})")
    return report


def verify_repo_bot_credential_backfill(*, db, db_lock, mgmt_mig) -> dict:
    report: dict = {
        "legacy_repos": 0, "rc_bot_rows": 0, "missing": [],
        "coverage": 1.0, "per_column": {}, "probe_ok": True, "error": "",
    }
    rc_bot = _rc_bot_repo_keys()
    with db_lock:
        c = db.cursor()
        cols, probe_error = managed_repos_columns_probe(c)
        if probe_error:
            report["probe_ok"] = False
            report["error"] = probe_error
            report["coverage"] = 0.0
            return report
        if not cols:
            return report
        report["rc_bot_rows"] = len(rc_bot)
        legacy: set = set()
        for col in _REPO_BOT_TOKEN_COLS:
            if col not in cols:
                report["per_column"][col] = 0
                continue
            keys = {r[0] for r in c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall()}
            report["per_column"][col] = len(keys)
            legacy |= keys
        report["legacy_repos"] = len(legacy)
        report["missing"] = sorted(legacy - rc_bot)
    if report["legacy_repos"]:
        report["coverage"] = round(1.0 - len(report["missing"]) / float(report["legacy_repos"]), 4)
    return report


def stamp_repo_bot_credential_backfill(*, db, db_lock, mgmt_mig, now_iso_fn, checksum_fn, target_fn) -> dict:
    stamped_at = now_iso_fn()
    with db_lock:
        c = db.cursor()
        existing = c.execute(
            mgmt_mig.SELECT_GRAPE_T_SCHEMA_MIGRATIONS + " WHERE version=?",
            (REPO_BOT_BACKFILL_VERSION,),
        ).fetchone()
        already = existing is not None
        if not already:
            c.execute(
                mgmt_mig.UPSERT_GRAPE_T_SCHEMA_MIGRATIONS,
                (REPO_BOT_BACKFILL_VERSION, REPO_BOT_BACKFILL_NAME, "backfill",
                 stamped_at, 0, checksum_fn(target_fn)),
            )
        db.commit()
    return {
        "version": REPO_BOT_BACKFILL_VERSION,
        "name": REPO_BOT_BACKFILL_NAME,
        "stamped_at": stamped_at,
        "already": already,
    }
