"""Verify persisted scene pin data and list ordering."""
import os
import sqlite3
import sys
import time

import pytest
from fastapi.testclient import TestClient

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

ALICE_REPO = "gitcode:alice/repo1"
BOB_REPO = "gitcode:bob/repo2"
ALICE_SLUG = "alice/repo1"

_current_uid = {"id": 1}


def _fake_user():
    return {"id": _current_uid["id"],
            "username": f"i1735_{'alice' if _current_uid['id'] == 1 else 'bob'}",
            "auth_type": "jwt"}


@pytest.fixture(scope="module")
def client():
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _seed():
    """托管仓库 + 归属关系 + alice 仓库 3 个场景（id 升序 a/b/c，created_at 递增）。"""
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db, db_lock

    user_db.add_managed_repo(ALICE_REPO, "alice", "repo1")
    user_db.add_managed_repo(BOB_REPO, "bob", "repo2")
    user_db.mark_user_repo_join(1, ALICE_REPO, is_join=True, is_admin=True)
    user_db.mark_user_repo_join(2, BOB_REPO, is_join=True, is_admin=True)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (ALICE_REPO,))
        for sid, created in (("1735-a", "2026-01-01"),
                             ("1735-b", "2026-01-02"),
                             ("1735-c", "2026-01-03")):
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active, created_at) "
                "VALUES (?,?,?,?,1,?)",
                (sid, f"Scene {sid}", ALICE_REPO, "[]", created))
        db.commit()
    _current_uid["id"] = 1
    yield
    _current_uid["id"] = 1
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (ALICE_REPO,))
        db.commit()


def _ids(client, sort=None):
    url = f"/api/scenes?repo={ALICE_SLUG}"
    if sort:
        url += f"&sort={sort}"
    r = client.get(url)
    assert r.status_code == 200, r.text
    return [s["id"] for s in r.json()["scenes"]]


def _seed_pin(sid, pinned=True):
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        db.execute(
            "UPDATE devops_pipeline_scene SET is_pinned=?, pinned_at=? WHERE scene_id=? AND repo_key=?",
            (int(pinned), datetime.now(timezone.utc).isoformat() if pinned else "", sid, ALICE_REPO),
        )
        db.commit()


# ===== 静态基线 =====

def test_baseline_ddl_and_migration_registered():
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    with open(os.path.join(root, "src/api/db_setup.py"), encoding="utf-8") as f:
        src = f.read()
    ddl_start = src.index("_PIPELINE_SCENE_DDL")
    ddl = src[ddl_start:src.index('"""', src.index("CREATE TABLE", ddl_start))]
    assert "is_pinned" in ddl and "pinned_at" in ddl
    assert src.count('version="202611100003"') == 1
    assert 'name="scene-pin-columns"' in src


# ===== 验收 2：迁移幂等 =====

def test_migration_idempotent_on_global_db():
    from src.api.db_setup import _fn_scene_pin_columns
    from src.kernel.session_manager import db, db_lock

    _fn_scene_pin_columns()
    _fn_scene_pin_columns()
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()]
    assert cols.count("is_pinned") == 1
    assert cols.count("pinned_at") == 1


def test_ensure_column_adds_once_on_temp_sqlite():
    from src.api.db_setup import _ensure_column

    conn = sqlite3.connect(":memory:")
    c = conn.cursor()
    c.execute("CREATE TABLE devops_pipeline_scene (id INTEGER PRIMARY KEY, scene_id TEXT)")
    _ensure_column(c, "devops_pipeline_scene", "is_pinned", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(c, "devops_pipeline_scene", "is_pinned", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(c, "devops_pipeline_scene", "pinned_at", "VARCHAR(32) DEFAULT NULL")
    _ensure_column(c, "devops_pipeline_scene", "pinned_at", "VARCHAR(32) DEFAULT NULL")
    cols = [r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()]
    assert cols.count("is_pinned") == 1
    assert cols.count("pinned_at") == 1
    c.execute("INSERT INTO devops_pipeline_scene (scene_id) VALUES ('x')")
    assert c.execute("SELECT is_pinned FROM devops_pipeline_scene").fetchone()[0] == 0
    conn.close()


# ===== 验收 3：默认 sort 置顶优先 =====

def test_default_sort_pinned_first(client):
    assert _ids(client) == ["1735-a", "1735-b", "1735-c"]

    # 先置顶 a 再置顶 c：置顶组内必须按 pinned_at DESC（c 后置顶 → 排前）。
    # 若错误地按 id 排序，结果会是 a,c,b，本断言可真实暴露 pinned_at 缺失。
    _seed_pin("1735-a")
    time.sleep(0.01)
    _seed_pin("1735-c")
    assert _ids(client) == ["1735-c", "1735-a", "1735-b"]

    time.sleep(0.01)
    _seed_pin("1735-b")
    assert _ids(client) == ["1735-b", "1735-c", "1735-a"]

    _seed_pin("1735-b", False)
    _seed_pin("1735-c", False)
    _seed_pin("1735-a", False)
    assert _ids(client) == ["1735-a", "1735-b", "1735-c"]


# ===== 验收 4：sort=latest 置顶优先 =====

def test_latest_sort_pinned_first_and_unpinned_created_desc(client):
    assert _ids(client, sort="latest") == ["1735-c", "1735-b", "1735-a"]

    # 先置顶 c 再置顶 a：置顶组按 pinned_at DESC → a,c；若按 created_at DESC 则 c,a。
    _seed_pin("1735-c")
    time.sleep(0.01)
    _seed_pin("1735-a")
    assert _ids(client, sort="latest") == ["1735-a", "1735-c", "1735-b"]

    _seed_pin("1735-a", False)
    _seed_pin("1735-c", False)
    assert _ids(client, sort="latest") == ["1735-c", "1735-b", "1735-a"]


# ===== 验收 6：缺列降级 =====

def test_missing_pin_columns_degrades(monkeypatch):
    import threading
    from src.api import pipeline_config

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    c = conn.cursor()
    c.execute("CREATE TABLE devops_pipeline_scene ("
              "id INTEGER PRIMARY KEY, scene_id TEXT, name TEXT, description TEXT, "
              "nodes_json TEXT, onboarding TEXT, repo_key TEXT, is_active INTEGER)")
    for sid in ("1735-a", "1735-b", "1735-c"):
        c.execute("INSERT INTO devops_pipeline_scene "
                  "(scene_id, name, description, nodes_json, onboarding, repo_key, is_active) "
                  "VALUES (?,?,?,?,?,?,1)",
                  (sid, sid, "", "[]", "repo-onboarding", "gitcode:x/y"))
    conn.commit()
    monkeypatch.setattr(pipeline_config, "_db", lambda: (conn, threading.Lock()))
    rows = pipeline_config._query_scenes_from_db(repo_key="gitcode:x/y")
    assert [r["scene_id"] for r in rows] == ["1735-a", "1735-b", "1735-c"]
    assert all(r["is_pinned"] == 0 and r["pinned_at"] == "" for r in rows)
    conn.close()


# ===== 验收 8：接口契约 =====

def test_list_contracts_carry_pin_fields(client):
    _seed_pin("1735-b")
    r = client.get(f"/api/scenes?repo={ALICE_SLUG}")
    item = next(s for s in r.json()["scenes"] if s["id"] == "1735-b")
    assert item["is_pinned"] == 1
    assert item["pinned_at"]

    r2 = client.get(f"/api/scenes/with-pipeline?repo={ALICE_SLUG}")
    item2 = next(s for s in r2.json()["scenes"] if s["id"] == "1735-b")
    assert item2["is_pinned"] == 1
    assert item2["pinned_at"] == item["pinned_at"]
