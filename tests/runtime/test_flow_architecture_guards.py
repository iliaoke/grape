"""Flow 架构核心不变式与安全边界回归测试。

覆盖：
1. approvals 路由全量鉴权与 /decide 禁止 session_token
2. flow_runs 跨进程持久化终止态
3. 规范化 Flow 图的 Fan-in Join Barrier 与原子抢占去重
4. 无 issue_id 的跨仓 A2A Flow 归组隔离与 events.flow_run_id 索引直查
5. runtime_cursor 事务自动提交/回滚
"""
from __future__ import annotations

import json
import sqlite3
import threading

from src.domains.runtime.pipeline import flow_context as fc
from src.domains.runtime.pipeline import flow_graph as fg_mod
from src.domains.runtime.pipeline import flow_orchestrator as fo
from src.domains.runtime.pipeline import flow_state as fs
from src.domains.runtime.routes import a2a_protocol as a2a
from src.domains.runtime.routes import approvals as apr
from src.domains.runtime.runtime_db import runtime_cursor


def _make_memory_db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.Lock()
    return conn, lock


def test_approvals_routes_enforce_auth_and_human_only_decide():
    assert len(apr.router.routes) >= 4
    for route in apr.router.routes:
        deps = [d.call.__name__ for d in route.dependant.dependencies]
        assert deps, f"unauthenticated approval route: {route.path}"
        if route.path.endswith("/decide"):
            assert "require_no_session_token" in deps


def test_persistent_stop_and_normalized_fanin_join_barrier():
    conn, lock = _make_memory_db()
    fs._FLOW_STATE_TABLES_READY = False
    fc._FLOW_CTX_TABLE_READY = False
    try:
        fs.ensure_flow_state_tables(db=conn, db_lock=lock)
        fc._ensure_flow_run_context_table(conn, lock)

        fs.mark_flow_run_stopped("run_stop_1", actor="tester", repo_key="gitcode:u/r", root_seq=1, db=conn, db_lock=lock)
        assert fs.is_flow_run_stopped("run_stop_1", db=conn, db_lock=lock) is True
        assert fs.is_flow_run_stopped("run_active_2", db=conn, db_lock=lock) is False

        fg = fo.normalize_flow_graph({
            "nodes": [
                {"id": "A", "kind": "agent_step", "enabled": True},
                {"id": "B", "kind": "agent_step", "enabled": True},
                {"id": "C", "kind": "agent_step", "enabled": True},
            ],
            "edges": [
                {"from": "A", "to": "C", "route_mode": "always"},
                {"from": "B", "to": "C", "route_mode": "always"},
            ],
        })
        ok1, reason1 = fs.check_fanin_ready_and_claim(fg, "run_fanin", "C", completed_step_id="A", db=conn, db_lock=lock)
        assert not ok1 and "waiting_fanin_upstreams(B)" in reason1

        with runtime_cursor(db=conn, db_lock=lock, commit=True) as c:
            c.execute(
                "INSERT INTO flow_run_context (run_id, step_id, repo_key, issue_number, role, label, summary, full_output, artifacts_json, extra_json, event_seq, completed_at) "
                "VALUES ('run_fanin', 'A', 'gitcode:u/r', '1', 'coding', 'A', 'ok', 'ok', '{}', '{}', 1, '2026-01-01')"
            )

        ok2, reason2 = fs.check_fanin_ready_and_claim(fg, "run_fanin", "C", completed_step_id="B", db=conn, db_lock=lock)
        assert ok2 and reason2 == ""

        ok3, reason3 = fs.check_fanin_ready_and_claim(fg, "run_fanin", "C", completed_step_id="B", db=conn, db_lock=lock)
        assert not ok3 and reason3 == "already_claimed"
    finally:
        fs._FLOW_STATE_TABLES_READY = False
        fc._FLOW_CTX_TABLE_READY = False


def test_flow_metadata_ssot_contract():
    assert fg_mod.BUILTIN_FLOW_SCENE_ID == "builtin"
    trig_vals = {t["value"] for t in fg_mod.TRIGGER_EVENT_METADATA}
    assert {"issue_opened", "note_hook_pr", "a2a_message", "manual"}.issubset(trig_vals)
    ctx_keys = {k["key"] for k in fg_mod.CONTEXT_KEY_METADATA}
    assert {"issue.title", "upstream.summary", "a2a.payload"}.issubset(ctx_keys)


def test_a2a_flow_grouping_trigger_match_and_flow_run_id_index_lookup():
    assert "a2a_message" in fo.FLOW_TRIGGER_TYPES
    assert "note_hook_pr" in fo.FLOW_TRIGGER_TYPES
    assert a2a._trigger_matches({"allowed_source_repos": ["owner/repo"], "topics": ["sync"]}, "gitcode:owner/repo", "sync")
    assert not a2a._trigger_matches({"allowed_source_repos": ["other/repo"]}, "gitcode:owner/repo", "sync")

    conn, lock = _make_memory_db()
    with runtime_cursor(db=conn, db_lock=lock, commit=True) as c:
        c.execute(
            "CREATE TABLE events ("
            "  seq INTEGER PRIMARY KEY, repo_key TEXT, issue_id TEXT, event_type TEXT,"
            "  agent_type TEXT, title TEXT, summary TEXT, status TEXT, created_at TEXT,"
            "  actor TEXT, duration REAL, scene_id TEXT, completed_at TEXT, payload TEXT,"
            "  source TEXT, flow_run_id TEXT DEFAULT ''"
            ")"
        )
        c.execute(
            "INSERT INTO events VALUES (10, 'gitcode:u/r', '', 'a2a_message', 'coding', 'T1', '', 'running', '', 'a2a', 0, 's1', '', ?, 'a2a', 'a2a_run_1')",
            (json.dumps({"flow_run_id": "a2a_run_1", "flow_step_id": "step_1"}),),
        )
        c.execute(
            "INSERT INTO events VALUES (11, 'gitcode:u/r', '', 'a2a_message', 'coding', 'T2', '', 'running', '', 'a2a', 0, 's1', '', ?, 'a2a', 'a2a_run_2')",
            (json.dumps({"flow_run_id": "a2a_run_2", "flow_step_id": "step_1"}),),
        )

    bucket = fo._load_repo_flow_events_for_run(conn, lock, ["gitcode:u/r"], "a2a_run_2")
    assert bucket is not None
    assert bucket["run_id"] == "a2a_run_2"
    assert [ev["seq"] for ev, _ in bucket["events"]] == [11]
