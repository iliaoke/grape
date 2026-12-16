"""Runtime 域统一数据库访问层（代理连接 + 自动关游标事务上下文）。

集中承载 `_DomainDbProxy` 与 `runtime_cursor()`，供 runtime 路由与 Flow 编排共用，
避免各模块直连 `session_manager.db` 导致三库部署查错库或遗漏 `cursor.close()`。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from src.kernel.config import log


class _OwnedCursor:
    """自带独立连接的游标：close 时同步释放连接。"""

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as exc:
                log.debug(f"runtime_db cursor close failed: {exc}")


class DomainDbProxy:
    """把 cursor()/commit()/rollback() 代理到 runtime 域连接。"""

    def cursor(self, *args, **kwargs):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*args, **kwargs)
        if db_registry.uses_own_dsn("runtime"):
            conn = db_registry.new_connection("runtime")
            return _OwnedCursor(conn, conn.cursor(*args, **kwargs))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*args, **kwargs)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("runtime"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
        if db_registry.uses_own_dsn("runtime"):
            try:
                db_registry.domain_db("runtime").rollback()
            except Exception as exc:
                log.debug(f"runtime_db domain rollback failed: {exc}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


rt_db = DomainDbProxy()


def get_runtime_db():
    from src.kernel.session_manager import db_lock
    return rt_db, db_lock


@contextmanager
def runtime_cursor(*, db=None, db_lock=None, commit: bool = False) -> Iterator:
    """在 db_lock 保护下获取 runtime 游标，退出时自动提交/回滚并关闭游标。"""
    if db is None or db_lock is None:
        db, db_lock = get_runtime_db()
    with db_lock:
        cur = db.cursor()
        try:
            yield cur
            if commit:
                db.commit()
        except Exception:
            if commit:
                try:
                    db.rollback()
                except Exception:
                    pass
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass
