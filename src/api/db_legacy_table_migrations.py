"""Frozen legacy ALTER TABLE migrations extracted from db_setup.py."""
from __future__ import annotations


def _ds():
    from src.api import db_setup as ds
    return ds


def _migrate_tables():
    """已有数据库的 schema 迁移"""
    _s = _ds()
    db, db_lock, log = _s.db, _s.db_lock, _s.log
    mgmt_mig, runtime_mig = _s.mgmt_mig, _s.runtime_mig
    _ensure_column = _s._ensure_column
    _destructive_ddl = _s._destructive_ddl
    _rename_column_if_exists = _s._rename_column_if_exists
    _alter_skill_files_if_needed = _s._alter_skill_files_if_needed
    _copy_backend_to_runtime = _s._copy_backend_to_runtime
    _drop_chat_session_repo_unique = _s._drop_chat_session_repo_unique
    _migrate_global_bot_token_to_db = _s._migrate_global_bot_token_to_db
    _rebuild_agent_runtimes_inst_key = _s._rebuild_agent_runtimes_inst_key
    _rebuild_scene_market_unique = _s._rebuild_scene_market_unique
    _seed_official_scene_market_from_pipelines = _s._seed_official_scene_market_from_pipelines
    # ===== new-version2 数据安全:迁移前自动备份(仅在有改动性迁移时触发一次)=====
    try:
        from src.kernel.session_manager import _backup_db, _db_path
        # 仅当存在旧结构(backend_* 表/列)时备份,避免无谓备份
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            _need_backup = "backend_agents" in _tables
            if not _need_backup:
                for _t in ("devops_agent_session", "agent_type", "chat_agent_session", "chat_conversations", "vod_conversations", "events"):
                    if _t in _tables:
                        _cols = [r[1] for r in c.execute(f"PRAGMA table_info({_t})").fetchall()]
                        if any(col.startswith("backend") for col in _cols):
                            _need_backup = True
                            break
            if _need_backup:
                _backup_db(_db_path, tag="pre-m0")
                # 记录已备份,避免多进程重复备份
                try:
                    c.execute(runtime_mig.INSERT_IGNORE_META)
                    db.commit()
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"Pre-migration backup skipped: {e}")
    # ===== Phase B1: tasks 表改名为 issue（结构不变，后续 B2 收编 issue_state 字段）=====
    # 幂等：已存在 issue 表则跳过（新建库直接建 issue；老库 tasks→issue）
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "issue" not in _tables and "tasks" in _tables:
                c.execute("ALTER TABLE tasks RENAME TO issue")
                db.commit()
                log.info("Migrated table tasks -> issue (Phase B1, 结构不变)")
            elif "issue" in _tables:
                log.info("issue table already exists (Phase B1 rename skipped)")
    except Exception as e:
        log.warning(f"tasks->issue rename failed: {e}")
    migrations = [
        "ALTER TABLE agent_type_config ADD COLUMN parent_agent_type TEXT DEFAULT ''",
        "ALTER TABLE user_skills ADD COLUMN agent_type TEXT DEFAULT ''",
        *runtime_mig.ALTERS_SESSION_EVENT_COLUMNS,  # 表：devops_agent_session, chat_agent_session, chat_conversations, events, agent_type, issue_state, skill,
        # skill_zip 已移除(本次需求新增,未上线,无包袱直砍--见 obs-skill-storage-design.md §5.7 v3 决策)
        # MySQL 下 skill_files 升级(SQLite 无长度限制,MODIFY 语句报错被忽略无害)
        # 2026-08-17 修复:DEFAULT '{}' 在 MySQL 上触发 metadata lock 卡启动--改为无默认;
        # 且 ALTER 仅在列非 MEDIUMTEXT 时执行(避免每次启动 DDL 触发元数据锁--启动变慢根因)
        _alter_skill_files_if_needed(),
        *runtime_mig.ALTERS_ENGINE_CREDENTIAL_COLUMNS,  # 表：runtime_credentials, agent_runtimes,
        *mgmt_mig.ALTERS_USER_AND_KNOWLEDGE_COLUMNS,  # 表：agent_shared_knowledge,
        *runtime_mig.ALTERS_SKILL_ENGINE_COLUMNS,  # 表：agent_tasks, agent_runtimes, runtime_health_scores, skill,
        *mgmt_mig.ALTERS_SCENE_COLUMNS,  # 表：devops_pipeline_scene, scene_skill_ref, scene_market,
        *runtime_mig.ALTERS_SCENE_CATEGORY_EVENT_SKIPPED,  # 表：scene_category, event_skipped,
        *mgmt_mig.ALTERS_USER_FEEDBACK_COLUMNS,  # 表：user_feedback,
    ]
    # 回填已有分类数据的 slug（幂等，仅 slug 为空时更新）
    _category_slugs = [
        ("general", "通用"), ("mobile", "移动开发"), ("cloud-native", "云原生"),
        ("iac", "IaC"), ("skill-dev", "技能开发"), ("ai", "AI应用"), ("content", "内容创作"),
    ]
    for slug, name in _category_slugs:
        try:
            with db_lock:
                db.execute(runtime_mig.UPDATE_SCENE_CATEGORY, (slug, name))
                db.commit()
        except Exception:
            pass
    for sql in migrations:
        try:
            with db_lock:
                if "DROP COLUMN" in sql or "RENAME COLUMN" in sql or "MODIFY COLUMN" in sql:
                    # Issue #536：破坏性 DDL 走唯一入口（cleanup 语义 + min_code_version 门槛）
                    _destructive_ddl(db.cursor(), sql, kind_hint="cleanup")
                else:
                    db.execute(sql)
                db.commit()
        except Exception:
            pass  # column already exists
    # ===== Issue-54: scene_market UNIQUE 约束重建（方案 A）=====
    # 旧约束 UNIQUE(name, source, source_user_id) → 新约束 UNIQUE(name, scope, source_user_id, repo_key)
    # SQLite：表重建；MySQL：DROP INDEX + ADD UNIQUE INDEX
    try:
        _rebuild_scene_market_unique()
    except Exception as e:
        log.warning(f"Scene market unique rebuild failed: {e}")
    # 迁移旧表 chat_config -> chat_agent_session(合并 user 配置)
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "chat_config" in _tables:
                c.execute("SELECT user_id, backend, skill, feishu_app_id, feishu_app_secret FROM chat_config")
                for r in c.fetchall():
                    if not r[0]:
                        continue
                    sid = f"sess-cfg-{r[0]}"
                    c.execute(runtime_mig.UPSERT_CHAT_AGENT_SESSION,
                              (sid, r[0], "", r[1] or "opencode", r[2] or ""))
                db.commit()
                log.info("Migrated chat_config -> chat_agent_session")
    except Exception as e:
        log.warning(f"Migrate chat_config failed: {e}")
    # 重建 backend_agents 表(旧结构 name 主键 -> 新结构 id+scope+owner_id)
    try:
        with db_lock:
            c = db.cursor()
            ba_cols = [r[1] for r in c.execute("PRAGMA table_info(backend_agents)").fetchall()]
            if "id" not in ba_cols or "scope" not in ba_cols:
                c.execute("ALTER TABLE backend_agents RENAME TO backend_agents_old")
                c.execute("""
                    CREATE TABLE backend_agents (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        display_name TEXT DEFAULT '',
                        installed INTEGER DEFAULT 0,
                        cli_path TEXT DEFAULT '',
                        version TEXT DEFAULT '',
                        healthy INTEGER DEFAULT 0,
                        pip_package TEXT DEFAULT '',
                        scope TEXT DEFAULT 'global',
                        owner_id TEXT DEFAULT '',
                        updated_at TEXT DEFAULT (datetime('now')),
                        UNIQUE (name, scope, owner_id)
                    )
                """)
                # 迁移旧数据
                try:
                    c.execute("SELECT name, display_name, installed, cli_path, version, healthy, pip_package, updated_at FROM backend_agents_old")
                    for r in c.fetchall():
                        c.execute("INSERT OR IGNORE INTO backend_agents (name, display_name, installed, cli_path, version, healthy, pip_package, scope, owner_id, updated_at) VALUES (?,?,?,?,?,?,?,'global','',?)",
                                  (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]))
                except Exception:
                    pass
                c.execute("DROP TABLE backend_agents_old")
                db.commit()
                log.info("Rebuilt backend_agents table (id+scope+owner_id)")
    except Exception as e:
        log.warning(f"Rebuild backend_agents failed: {e}")
    # 迁移 backend -> backend_id(引用 backend_agents.id,预置默认 backend)
    try:
        with db_lock:
            c = db.cursor()
            from src.domains.mgmt.user.db import ensure_default_backend, get_backend_id_by_name
            # 预置 opencode 默认 backend
            default_id = ensure_default_backend("opencode") or 0
            # devops_agent_session
            cols = [r[1] for r in c.execute("PRAGMA table_info(devops_agent_session)").fetchall()]
            if "backend" in cols and "backend_id" in cols:
                c.execute(runtime_mig.SELECT_DEVOPS_AGENT_SESSION)
                for r in c.fetchall():
                    bid = get_backend_id_by_name(r[0]) or ensure_default_backend(r[0]) or default_id
                    c.execute(runtime_mig.UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES_3, (bid, r[0]))
                c.execute(runtime_mig.UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES, (default_id,))
            # agent_type
            acols = [r[1] for r in c.execute("PRAGMA table_info(agent_type)").fetchall()]
            if "default_backend" in acols and "default_backend_id" in acols:
                c.execute(runtime_mig.SELECT_AGENT_TYPE)
                for r in c.fetchall():
                    bid = get_backend_id_by_name(r[0]) or ensure_default_backend(r[0]) or default_id
                    c.execute(runtime_mig.UPDATE_AGENT_TYPE__MIGRATE_TABLES, (bid, r[0]))
                c.execute(runtime_mig.UPDATE_AGENT_TYPE, (default_id,))
            # chat_agent_session
            ccols = [r[1] for r in c.execute("PRAGMA table_info(chat_agent_session)").fetchall()]
            if "backend" in ccols and "backend_id" in ccols:
                c.execute(runtime_mig.SELECT_CHAT_AGENT_SESSION)
                for r in c.fetchall():
                    bid = get_backend_id_by_name(r[0]) or ensure_default_backend(r[0]) or default_id
                    c.execute(runtime_mig.UPDATE_CHAT_AGENT_SESSION__MIGRATE_TABLES_2, (bid, r[0]))
                c.execute(runtime_mig.UPDATE_CHAT_AGENT_SESSION__MIGRATE_TABLES, (default_id,))
            db.commit()
            log.info("Migrated backend -> backend_id across agent tables")
    except Exception as e:
        log.warning(f"Migrate backend->backend_id failed: {e}")
    # skill agent_type 同步由 worker 的 _sync_skills_to_db 变更检测覆盖，init_database 不做
    # backend_agents 大小写去重(合并为小写 name,保留最小 id,更新引用)
    try:
        with db_lock:
            c = db.cursor()
            # 找大小写重复的分组
            c.execute("SELECT lower(name) AS ln FROM backend_agents GROUP BY lower(name) HAVING COUNT(*)>1")
            dup_groups = [r[0] for r in c.fetchall()]
            for ln in dup_groups:
                c.execute("SELECT id FROM backend_agents WHERE lower(name)=? ORDER BY id ASC LIMIT 1", (ln,))
                keep_id = c.fetchone()[0]
                c.execute("SELECT id, name FROM backend_agents WHERE lower(name)=? AND id!=? ORDER BY id ASC", (ln, keep_id))
                dup_rows = c.fetchall()
                for did, dname in dup_rows:
                    # 更新各表引用
                    for tbl, col in [("devops_agent_session", "backend_id"), ("agent_type", "default_backend_id"), ("chat_agent_session", "backend_id")]:
                        try:
                            c.execute(f"UPDATE {tbl} SET {col}=? WHERE {col}=?", (keep_id, did))
                        except Exception:
                            pass
                    # 合并数据后删除重复行
                    c.execute("DELETE FROM backend_agents WHERE id=?", (did,))
                    log.info(f"backend_agents dedup: merged '{dname}' (id={did}) -> id={keep_id}")
            db.commit()
    except Exception as e:
        log.warning(f"backend_agents dedup failed: {e}")
    # 清理旧表(如果存在)
    try:
        with db_lock:
            c = db.cursor()
            for tbl in ["vod_bot_config", "chat_config", "im_channels", "user_im_bindings", "agent_registry"]:
                c.execute(f"DROP TABLE IF EXISTS {tbl}")
            db.commit()
    except Exception:
        pass
    # 迁移 repo_im_group_binding 列规范化:chat_id->im_chat_id,account->im_app_id(旧 feishu_bindings 遗留)
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "repo_im_group_binding" in _tables:
                bcols = [r[1] for r in c.execute("PRAGMA table_info(repo_im_group_binding)").fetchall()]
                # account -> im_app_id(补空)
                if "account" in bcols and "im_app_id" in bcols:
                    c.execute(runtime_mig.UPDATE_REPO_IM_GROUP_BINDING)
                    _ok = _destructive_ddl(c, runtime_mig.ALTER_REPO_IM_GROUP_BINDING,
                                           kind_hint="cleanup")
                    db.commit()
                    if _ok:
                        log.info("Migrated repo_im_group_binding: account -> im_app_id (dropped account)")
                # chat_id -> im_chat_id
                bcols2 = [r[1] for r in c.execute("PRAGMA table_info(repo_im_group_binding)").fetchall()]
                if "chat_id" in bcols2 and "im_chat_id" not in bcols2:
                    _ok = _destructive_ddl(c, runtime_mig.ALTER_REPO_IM_GROUP_BINDING__MIGRATE_TABLES,
                                           kind_hint="cleanup")
                    db.commit()
                    if _ok:
                        log.info("Migrated repo_im_group_binding: chat_id -> im_chat_id")
    except Exception as e:
        log.warning(f"Migrate repo_im_group_binding columns failed: {e}")
    # 清理历史 bot_username 占位值 + 纠正跨平台回填错误
    # Issue #345: 按 repo_key 前缀分流——github: 取 github_bot_username，其余取 GitCode bot name
    try:
        from src.domains.mgmt.user.db import get_global_bot_usernames, get_global_github_bot_username
        _us = get_global_bot_usernames()
        _gitcode_bot_name = _us[0] if _us else ""
        _github_bot_name = get_global_github_bot_username()
        with db_lock:
            c = db.cursor()
            # GitCode 仓库：bot_username 为空或占位值 → 填 GitCode bot name
            if _gitcode_bot_name:
                c.execute(
                    mgmt_mig.UPDATE_MANAGED_REPOS,
                    (_gitcode_bot_name,))
                _gc_rows = c.rowcount
            else:
                _gc_rows = 0
            # GitHub 仓库：bot_username 为空或占位值 → 填 GitHub bot username
            if _github_bot_name:
                c.execute(
                    mgmt_mig.UPDATE_MANAGED_REPOS__MIGRATE_TABLES,
                    (_github_bot_name,))
                _gh_rows = c.rowcount
            else:
                _gh_rows = 0
            # 纠正历史跨平台回填错误：GitHub 仓被填成 GitCode bot name → 修正为 GitHub bot username
            if _github_bot_name and _gitcode_bot_name and _github_bot_name != _gitcode_bot_name:
                c.execute(
                    mgmt_mig.UPDATE_MANAGED_REPOS__MIGRATE_TABLES_2,
                    (_github_bot_name, _gitcode_bot_name))
                _fix_rows = c.rowcount
            else:
                _fix_rows = 0
            db.commit()
            log.info(f"Migrated bot_username: gitcode={_gc_rows}, github={_gh_rows}, cross-platform-fix={_fix_rows}")
    except Exception as e:
        log.warning(f"Migrate bot_username placeholder failed: {e}")
    # Issue #345: 全局 bot token 从文件迁移到 DB meta 表（幂等，集群安全）
    try:
        _migrate_global_bot_token_to_db()
    except Exception as e:
        log.warning(f"Issue #345: migrate global bot token to DB failed: {e}")
    # 迁移旧表 agent_sessions -> devops_agent_session(幂等)
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "agent_sessions" in _tables and "devops_agent_session" not in _tables:
                c.execute("ALTER TABLE agent_sessions RENAME TO devops_agent_session")
                db.commit()
                log.info("Migrated table agent_sessions -> devops_agent_session")
            elif "agent_sessions" in _tables and "devops_agent_session" in _tables:
                # 新表已被创建但旧表仍存在(历史库),迁移数据后删除旧表
                c.execute(runtime_mig.INSERT_IGNORE_DEVOPS_AGENT_SESSION)
                c.execute("DROP TABLE agent_sessions")
                db.commit()
                log.info(runtime_mig.SQL_DEVOPS_AGENT_SESSION)
    except Exception as e:
        log.warning(f"Migrate agent_sessions table failed: {e}")
    # 迁移 agent_type_config -> agent_type + skill(旧架构拆分)
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "agent_type_config" in _tables:
                # 1. Agent 类型(order_num>0)-> agent_type 表
                c.execute("SELECT agent_type, display_name, description, default_backend, icon, order_num, subscribe_events FROM agent_type_config WHERE order_num>0")
                for r in c.fetchall():
                    c.execute(
                        runtime_mig.INSERT_IGNORE_AGENT_TYPE__MIGRATE_TABLES,
                        (r[0], r[1], r[2] or "", r[3] or "opencode", r[4] or "", r[5] or 0, r[6] or '[]')
                    )
                # 2. 官方技能(parent_agent_type!='')-> skill 表(scope=official)
                c.execute("SELECT agent_type, display_name, description, parent_agent_type, skill_path FROM agent_type_config WHERE parent_agent_type!=''")
                for r in c.fetchall():
                    c.execute(
                        runtime_mig.INSERT_IGNORE_SKILL,
                        (r[0], r[1], r[2] or "", r[3] or "", r[4] or r[0])
                    )
                db.commit()
                log.info("Migrated agent_type_config -> agent_type + skill")
    except Exception as e:
        log.warning(f"Migrate agent_type_config failed: {e}")
    # 迁移 user_skills -> skill 表(scope=user)
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "user_skills" in _tables:
                c.execute("SELECT user_id, skill_name, agent_type, description, parent_agent_type FROM user_skills")
                for r in c.fetchall():
                    c.execute(
                        runtime_mig.INSERT_IGNORE_SKILL__MIGRATE_TABLES,
                        (r[1], r[1], r[3] or "", r[2] or "", r[1], str(r[0]))
                    )
                db.commit()
                log.info("Migrated user_skills -> skill (scope=user)")
    except Exception as e:
        log.warning(f"Migrate user_skills failed: {e}")
    # 删除旧表(agent_type_config / user_skills / repo_skill_mapping)
    try:
        with db_lock:
            c = db.cursor()
            for tbl in ["agent_type_config", "user_skills", "repo_skill_mapping"]:
                c.execute(f"DROP TABLE IF EXISTS {tbl}")
            db.commit()
            log.info("Dropped legacy tables: agent_type_config, user_skills, repo_skill_mapping")
    except Exception as e:
        log.warning(f"Drop legacy skill tables failed: {e}")
    # 迁移 devops_agent_session.oc_session_id -> backend_session_id
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(devops_agent_session)").fetchall()]
            if "oc_session_id" in cols and "backend_session_id" in cols:
                c.execute(runtime_mig.UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES_2)
                db.commit()
                log.info("Migrated devops_agent_session oc_session_id -> backend_session_id")
    except Exception as e:
        log.warning(f"Migrate devops_agent_session oc_session_id failed: {e}")
    # 迁移 vod_conversations 字段(feishu_chat_id->im_chat_id, oc_session_id->backend_session_id)
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(vod_conversations)").fetchall()]
            if "feishu_chat_id" in cols:
                _ok = _destructive_ddl(c, runtime_mig.ALTER_VOD_CONVERSATIONS,
                                       kind_hint="cleanup")
                _skipped = [] if _ok else ["feishu_chat_id->im_chat_id"]
            else:
                _ok, _skipped = True, []
            if "feishu_chat_name" in cols:
                _ok2 = _destructive_ddl(c, runtime_mig.ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES,
                                        kind_hint="cleanup")
                _ok = _ok and _ok2
                if not _ok2:
                    _skipped.append("feishu_chat_name->im_channel_name")
            if "oc_session_id" in cols:
                _ok3 = _destructive_ddl(c, runtime_mig.ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES_2,
                                        kind_hint="cleanup")
                _ok = _ok and _ok3
                if not _ok3:
                    _skipped.append("oc_session_id->backend_session_id")
            cols = [r[1] for r in c.execute("PRAGMA table_info(vod_conversations)").fetchall()]
            if "im_provider" not in cols:
                c.execute(runtime_mig.ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES_3)
            db.commit()
            if _ok:
                log.info("Migrated vod_conversations fields to im_* / backend_session_id")
            else:
                log.warning(f"vod_conversations 部分迁移被 min_code_version 门槛拦截"
                            f"（升级后自动重试）: {_skipped}")
    except Exception as e:
        log.warning(f"Migrate vod_conversations fields failed: {e}")
    # 迁移 chat_conversations.session_id -> backend_session_id
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(chat_conversations)").fetchall()]
            if "session_id" in cols and "backend_session_id" in cols:
                c.execute(runtime_mig.UPDATE_CHAT_CONVERSATIONS)
                db.commit()
                log.info("Migrated chat_conversations session_id -> backend_session_id")
    except Exception as e:
        log.warning(f"Migrate chat_conversations session_id failed: {e}")
    # 迁移 devops_agent_session / chat_agent_session:skill_name(TEXT) -> skill_id(INTEGER)
    # 按 skill_name 匹配 skill 表(official 优先)拿 id,匹配不到则保留 skill_name(兼容旧数据)
    try:
        with db_lock:
            c = db.cursor()
            for _tbl in ("devops_agent_session", "chat_agent_session"):
                _cols = [r[1] for r in c.execute(f"PRAGMA table_info({_tbl})").fetchall()]
                if "skill" not in _cols or "skill_id" not in _cols:
                    continue
                # 先构建 skill_name -> id 映射(official 优先)
                c.execute(runtime_mig.SELECT_SKILL__MIGRATE_TABLES)
                _name2id = {r[1]: r[0] for r in c.fetchall()}
                c.execute(f"SELECT id, skill FROM {_tbl} WHERE skill IS NOT NULL AND skill!='' AND (skill_id IS NULL OR skill_id=0)")
                _rows = c.fetchall()
                _updated = 0
                for _sid, _sname in _rows:
                    _sname = (_sname or "").strip()
                    _id = _name2id.get(_sname)
                    if _id:
                        c.execute(f"UPDATE {_tbl} SET skill_id=? WHERE id=?", (_id, _sid))
                        _updated += 1
                db.commit()
                if _updated:
                    log.info(f"Migrated {_tbl}.skill_name -> skill_id ({_updated} rows)")
    except Exception as e:
        log.warning(f"Migrate skill_name -> skill_id failed: {e}")
    # ===== new-version2 M0:backend_agents -> agent_runtimes(术语重构,须在所有 backend_agents 历史迁移之后)=====
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "backend_agents" in _tables and "agent_runtimes" in _tables:
                # 双表并存:老库升级时 _create_tables 已建空 agent_runtimes -> 搬迁数据后删旧表
                _copy_backend_to_runtime(c)
                c.execute("DROP TABLE backend_agents")
                db.commit()
                log.info("Migrated backend_agents -> agent_runtimes (data copied, old dropped)")
            elif "backend_agents" in _tables and "agent_runtimes" not in _tables:
                # 仅有旧表:直接 rename 保数据(理论上不发生,_create_tables 总建新表;防御分支)
                c.execute("ALTER TABLE backend_agents RENAME TO agent_runtimes")
                _ensure_column(c, "agent_runtimes", "credential_id", "INTEGER DEFAULT 0")
                _ensure_column(c, "agent_runtimes", "provider", "TEXT DEFAULT ''")
                _ensure_column(c, "agent_runtimes", "binary", "TEXT DEFAULT ''")
                _ensure_column(c, "agent_runtimes", "status", "TEXT DEFAULT 'offline'")
                _ensure_column(c, "agent_runtimes", "last_seen_at", "TEXT DEFAULT NULL")
                db.commit()
                log.info("Migrated backend_agents -> agent_runtimes (rename)")
    except Exception as e:
        log.warning(f"Migrate backend_agents -> agent_runtimes failed: {e}")
    # ===== new-version2 M0:引用列改名(SQLite 3.25+ RENAME COLUMN,幂等)=====
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            _rename_map = {
                "devops_agent_session": [("backend_id", "runtime_id"), ("backend_session_id", "runtime_session_id")],
                "agent_type": [("default_backend_id", "default_runtime_id")],
                "chat_agent_session": [("backend_id", "runtime_id"), ("backend_session_id", "runtime_session_id"), ("backend", "runtime")],
                "chat_conversations": [("backend_session_id", "runtime_session_id")],
                "vod_conversations": [("backend_session_id", "runtime_session_id")],
                "events": [("backend", "runtime")],
            }
            for tbl, cols in _rename_map.items():
                if tbl not in _tables:
                    continue
                for old, new in cols:
                    _rename_column_if_exists(c, tbl, old, new)
            db.commit()
            log.info("Renamed backend* -> runtime* columns (M0)")
    except Exception as e:
        log.warning(f"Rename backend* -> runtime* columns failed: {e}")
    # ===== new-version2:Agent 启用开关 enable(见 agent-enable-toggle-design.md)=====
    # 仅加列;存量会话对齐在 seed 之后执行(_align_agent_enable),因为对齐依赖 agent_type.enable 已由 seed 写入
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_type", "enable", "INTEGER DEFAULT 1")
            _ensure_column(c, "devops_agent_session", "enable", "INTEGER DEFAULT 1")
            db.commit()
            log.info("Added enable column to agent_type / devops_agent_session")
    except Exception as e:
        log.warning(f"Add enable column failed: {e}")
    # ===== new-version2:Agent 事件订阅(仓库级,见 agent-event-subscription-design.md)=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_agent_session", "subscribe_events", "TEXT DEFAULT '[]'")
            db.commit()
            log.info("Added subscribe_events column to devops_agent_session")
    except Exception as e:
        log.warning(f"Add subscribe_events column failed: {e}")
    # ===== new-version2:Chat 任务对话场景(见 template-onboarding-task-full-chain-design.md §5.4)=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "chat_conversations", "conv_type", "TEXT DEFAULT 'general'")
            _ensure_column(c, "chat_conversations", "issue_number", "INTEGER DEFAULT 0")
            db.commit()
            log.info("Added conv_type / issue_number to chat_conversations")
    except Exception as e:
        log.warning(f"Add chat conversation type failed: {e}")
    # ===== new-version2 多 Issue 隔离(见 multi-issue-isolation-design.md):agent_tasks 新列 + issue_agent_session 表 =====
    # 表由 _create_tables 建;此处仅幂等补列(老库升级)
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_tasks", "issue_session_id", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "project_info_files", "TEXT DEFAULT '{}'")
            _ensure_column(c, "agent_tasks", "project_info_meta", "TEXT DEFAULT '{}'")
            _ensure_column(c, "agent_tasks", "knowledge_files", "TEXT DEFAULT '{}'")
            _ensure_column(c, "agent_tasks", "skill_id", "INTEGER DEFAULT 0")
            db.commit()
            log.info("Added issue_session_id / project_info_* / knowledge_files / skill_id columns to agent_tasks")
    except Exception as e:
        log.warning(f"Add agent_tasks issue isolation columns failed: {e}")
    # ===== session 引擎守卫:issue_agent_session 加 session_engine 列(老库升级) =====
    # 指针(runtime_session_id)记引擎名,消费端校验"指针引擎==本次引擎"不一致则弃用(开新会话),
    # 防止引擎池混跑时 hermes 拿到 opencode 的会话号静默挂死(跨引擎续接无防护的历史遗留)
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue_agent_session", "session_engine", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added issue_agent_session.session_engine column")
    except Exception as e:
        log.warning(f"Add issue_agent_session.session_engine column failed: {e}")
    # ===== managed_repos 部署URL列（weekly-01 合并） =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "managed_repos", "deploy_url", "VARCHAR(512) DEFAULT ''")
            # 平台凭据列（多平台解耦后冻结为只读列：写路径已收拢到
            # grape_t_repo_credentials，但读取/回填路径仍按列名探测，冷启动库缺列会
            # OperationalError）。逐列幂等补齐。
            # F4/D106 终态（2026-11-11，S128 冷启动断言锁）：gitee/gitlab 四列不再
            # 补建——读链（token_resolver RepoBot）对卡列空平台直接短路不查列，
            # 写路径只落 rc 单表；存量库旧列由 backfill 迁入后写路径轮换置空。
            for _cred_col in ("bot_gitcode_token", "gitcode_webhook_token",
                              "bot_github_token", "github_webhook_token"):
                _ensure_column(c, "managed_repos", _cred_col, "TEXT DEFAULT ''")
            db.commit()
            log.info("Added managed_repos.deploy_url column")
    except Exception as e:
        log.warning(f"Add managed_repos.deploy_url column failed: {e}")
    # ===== managed_repos 托管状态列（issue-host-repo-429 方案 F） =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "managed_repos", "host_status", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added managed_repos.host_status column")
    except Exception as e:
        log.warning(f"Add managed_repos.host_status column failed: {e}")
    # ===== Issue #4241：managed_repos.webhook_url（实际注册 hook 地址，漂移判定基线） =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "managed_repos", "webhook_url", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added managed_repos.webhook_url column")
    except Exception as e:
        log.warning(f"Add managed_repos.webhook_url column failed: {e}")
    # ===== Issue #179: skill 表加 category_id 列（老库升级） =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "skill", "category_id", "INTEGER DEFAULT 0")
            db.commit()
            log.info("Added skill.category_id column")
    except Exception as e:
        log.warning(f"Add skill.category_id column failed: {e}")
    # ===== devops_pipeline_scene 高级选项列（场景级工作分支 + 自定义 key:value）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "advanced_options", "TEXT DEFAULT '{}'")
            _ensure_column(c, "devops_pipeline_scene", "created_by", "TEXT DEFAULT ''")
            _ensure_column(c, "devops_pipeline_scene", "icon", "TEXT DEFAULT ''")
            _ensure_column(c, "devops_pipeline_scene", "scene_type", "TEXT DEFAULT 'standard'")
            db.commit()
            log.info("Added devops_pipeline_scene.advanced_options + created_by + icon + scene_type columns")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.advanced_options/created_by/scene_type column failed: {e}")
    # ===== PR 订阅附加能力：场景级开关（替代独立 scene_type='pr_subscription'）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "pr_subscription_enabled", "INTEGER NOT NULL DEFAULT 0")
            db.commit()
            # 数据迁移：已有 pr_subscription 场景 → standard + pr_subscription_enabled=1
            c.execute(mgmt_mig.UPDATE_DEVOPS_PIPELINE_SCENE__MIGRATE_TABLES)
            _migrated = c.rowcount
            db.commit()
            if _migrated:
                log.info(f"Migrated {_migrated} pr_subscription scenes → standard + pr_subscription_enabled=1")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.pr_subscription_enabled column failed: {e}")
    # ===== Issue #242: devops_pipeline_scene 关联仓库列（跨仓库协同开发）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "linked_repos", "TEXT DEFAULT '[]'")
            db.commit()
            log.info("Added devops_pipeline_scene.linked_repos column")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.linked_repos column failed: {e}")
    # ===== Issue #461: 场景级访问地址列（项目场景详情页地球仪图标登记；与 managed_repos.deploy_url 需求中心级互不影响）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "deploy_url", "VARCHAR(512) DEFAULT ''")
            db.commit()
            log.info("Added devops_pipeline_scene.deploy_url column")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.deploy_url column failed: {e}")
    # ===== events 表补 scene_id 列（PR 订阅场景持久化）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "scene_id", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added events.scene_id column")
    except Exception as e:
        log.warning(f"Add events.scene_id column failed: {e}")
    # ===== events 表补 structured_output 列（weekly-05：结构化产出落库替代 event.json seg.output）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "structured_output", "MEDIUMTEXT DEFAULT NULL")
            db.commit()
            log.info("Added events.structured_output column")
    except Exception as e:
        log.warning(f"Add events.structured_output column failed: {e}")
    # ===== events 表补 failed_node 列（Issue #2432：失败终态落库失败节点名）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "failed_node", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added events.failed_node column")
    except Exception as e:
        log.warning(f"Add events.failed_node column failed: {e}")
    # ===== Issue #1938：events 表补级联收敛补偿归因列 =====
    # 补偿结论结构化落库（cascade_reason / report_missing / triggered_by + 原始任务终态 +
    # 最后已知事件状态），文案由字段渲染，展示层据此标注/过滤「系统补偿，原始回报丢失」。
    # 列类型用 VARCHAR + INTEGER（不用 TEXT）：MySQL 的 TEXT 列不支持 DEFAULT ''，
    # _ensure_column 的 INSTANT/INPLACE 降级路径会因此建不出列。
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "cascade_reason", "VARCHAR(64) DEFAULT ''")
            _ensure_column(c, "events", "report_missing", "INTEGER DEFAULT 0")
            _ensure_column(c, "events", "triggered_by", "VARCHAR(64) DEFAULT ''")
            _ensure_column(c, "events", "cascade_task_status", "VARCHAR(32) DEFAULT ''")
            _ensure_column(c, "events", "cascade_prev_event_status", "VARCHAR(32) DEFAULT ''")
            db.commit()
            log.info("Added events cascade compensation columns (Issue #1938)")
    except Exception as e:
        log.warning(f"Add events cascade compensation columns failed: {e}")
    # ===== agent-cluster-design.md §4.1/§4.2:引擎池数据面(池表 + 槽位列 + 任务池标记)=====
    # 老库升级:agent_runtimes 补 busy_slots/max_concurrent;agent_tasks 补 attempts/pool_agent_type/affinity_runtime_id
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_runtimes", "busy_slots", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "agent_runtimes", "max_concurrent", "INTEGER NOT NULL DEFAULT 20")
            _ensure_column(c, "agent_tasks", "attempts", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "agent_tasks", "pool_agent_type", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "affinity_runtime_id", "INTEGER DEFAULT 0")
            # Issue #537：pending_self_report 中间态的超时基准列（老库幂等补列）
            _ensure_column(c, "agent_tasks", "pending_since", "TEXT DEFAULT NULL")
            # §6.4 追踪：trace_id（任务级轨迹）+ pipeline_trace_id（同一 issue 流程共享）
            _ensure_column(c, "agent_tasks", "trace_id", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "pipeline_trace_id", "TEXT DEFAULT ''")
            # 架构守护 BLOCKED-2（2026-11-09）：MR-2 跨进程 trace 串联依赖该列。
            # 之前只在 dev 库手工加列，新库/未 ALTER 的存量库会被 _avail 列过滤静默剔除，
            # 导致 worker 取不到 traceparent、execute/finish 各自成为新根 trace。
            _ensure_column(c, "agent_tasks", "trace_context", "TEXT DEFAULT ''")
            # 告警策略层（P1-1）：规则侧节流/聚合/时段/升级 + 事件侧通知状态
            # P2-1 SLO：采样表补"在线"列（老库迁移；历史行只能为 0 = 数据不足）
            _ensure_column(c, "obs_runtime_samples", "online", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "repeat_sec", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "aggregate_mode", "TEXT NOT NULL DEFAULT 'none'")
            _ensure_column(c, "obs_alert_rules", "aggregate_window_sec", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "notify_window_json", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "obs_alert_rules", "escalate_json", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "obs_alert_events", "notify_count", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_events", "last_notified_at", "TEXT DEFAULT ''")
            _ensure_column(c, "obs_alert_events", "escalated_at", "TEXT DEFAULT ''")
            _ensure_column(c, "obs_alert_events", "notify_deferred", "INTEGER NOT NULL DEFAULT 0")
            # P1-3：数据缺失/突变 来源标记 + 规则类型
            _ensure_column(c, "obs_alert_rules", "kind", "TEXT NOT NULL DEFAULT 'metric'")
            _ensure_column(c, "obs_alert_events", "source", "TEXT NOT NULL DEFAULT 'monitor'")
            # 用量台账按"运行主体"分类型（2026-10-17 决定）：worker 任务 run_kind='task'
            # （task_id 有值、run_id 同值）；主控机内直接跑的引擎（chat/devops/im/wiki）
            # 没有 agent_tasks 行 → task_id 空串、主体放 run_id。两表都补（归档表要能接住）。
            for _t in ("obs_llm_usage", "obs_llm_usage_archive"):
                _ensure_column(c, _t, "run_id", "TEXT DEFAULT ''")
                _ensure_column(c, _t, "run_kind", "TEXT DEFAULT 'task'")
            # 索引必须建在**加列之后**：初始化里那批 CREATE INDEX 跑在列迁移之前，
            # 老库上会因为列还不存在而失败（实测：新列有了、idx_obs_llm_run 没建成）。
            try:
                c.execute("CREATE INDEX IF NOT EXISTS idx_obs_llm_run ON obs_llm_usage(run_kind, run_id)")
            except Exception as _ie:
                log.warning(f"db_setup: create idx_obs_llm_run failed: {_ie}")
            db.commit()
            log.info("Added cluster columns: agent_runtimes.busy_slots/max_concurrent, agent_tasks.attempts/pool_agent_type/affinity_runtime_id")
    except Exception as e:
        log.warning(f"Add cluster columns failed: {e}")
    # ===== worker engine local_skills 列（老库升级）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_runtimes", "local_skills", "TEXT DEFAULT '[]'")
            _ensure_column(c, "agent_runtimes", "pending_skill_scan", "INTEGER DEFAULT 0")
            _ensure_column(c, "agent_runtimes", "skill_scan_result", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_runtimes", "agent_tags", "TEXT DEFAULT '[]'")
            db.commit()
            log.info("Added local_skills / pending_skill_scan / skill_scan_result / agent_tags columns to agent_runtimes")
    except Exception as e:
        log.warning(f"Add local_skills column failed: {e}")
    # ===== 修复 chat_agent_session 陈旧 UNIQUE(repo_key) 约束(多用户 chat 配置互斥顶掉,见 session_manager 注释)=====
    try:
        with db_lock:
            c = db.cursor()
            if _drop_chat_session_repo_unique(c):
                db.commit()
                log.info("Rebuilt chat_agent_session: removed stale UNIQUE(repo_key) constraint")
    except Exception as e:
        log.warning(f"Drop chat_agent_session UNIQUE(repo_key) failed: {e}")
    # ===== multi-runtime-instance-design §7:agent_runtimes 多实例唯一键 + runtime_credentials.last_ip =====
    # 注册键 (name, scope, owner_id) -> (credential_id, name, scope, owner_id),使多 worker 同名引擎并存.
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "runtime_credentials" in _tables:
                _ensure_column(c, "runtime_credentials", "last_ip", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "owner_name", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "cpu_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "memory_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "disk_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "load_avg", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "spec", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "tmp_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "bandwidth_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "bandwidth_mbps", "REAL DEFAULT 0")
                # ⚠️ Issue #3773 的 4 个 acp_state_db_* / acp_resume_skipped_total 列**不在本段**：
                # 本段属冻结老轨（存量库已盖 legacy-stamp，启动不执行），新增列写在这里
                # 存量库永远没有该列 → 心跳 UPDATE 报 1054 Unknown column。这 4 列改走
                # 注册式迁移 202611240006（domains/runtime/migrations/acp_state_db_metrics_columns.py）。
                # 凭据名全局唯一:先清重(同名多行仅保留最小 id),再建唯一索引
                c.execute(runtime_mig.DELETE_RUNTIME_CREDENTIALS)
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_runtime_credentials_name ON runtime_credentials(name)")
                db.commit()
            if "agent_runtimes" in _tables:
                _rebuilt = _rebuild_agent_runtimes_inst_key(c)
                if _rebuilt:
                    log.info("Rebuilt agent_runtimes: unique key -> (credential_id, name, scope, owner_id)")
            db.commit()
    except Exception as e:
        log.warning(f"Migrate agent_runtimes instance unique key failed: {e}")
    # ===== 引擎标签化:agent_runtimes.tags + agent_tasks.pool_tag(event-dispatch-redesign-v2.md §2.2/§2.5)=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_runtimes", "tags", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "pool_tag", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added tags/pool_tag columns for engine tagging")
    except Exception as e:
        log.warning(f"Add engine tagging columns failed: {e}")
    # ===== Issue #49: event_action_filter.block_changes（按真实 payload 判定 assign/label 变更）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "event_action_filter", "block_changes", "TEXT DEFAULT ''")
            _ensure_column(c, "event_action_filter", "vcs_source", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added event_action_filter.block_changes + vcs_source columns")
    except Exception as e:
        log.warning(f"Add event_action_filter columns failed: {e}")
    # ===== multi-task mode: issue_state 已停用（C5），仅补 issue/chat_messages 列 =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue", "parent_issue_number", "INTEGER DEFAULT 0")
            _ensure_column(c, "issue", "is_subtask_mode", "INTEGER DEFAULT 0")
            _ensure_column(c, "chat_messages", "task_id", "TEXT")
            _ensure_column(c, "chat_messages", "generate_status", "INTEGER DEFAULT NULL")
            _ensure_column(c, "chat_messages", "deleted", "INTEGER DEFAULT 0")
            db.commit()
        log.info("Added parent_issue_number/is_subtask_mode to issue + task_id/generate_status/deleted to chat_messages")
    except Exception as e:
        log.warning(f"Add multi-task columns failed: {e}")
    # ===== Phase B2: issue 收编 issue_state 字段（新增列 + 存量数据回填）=====
    # 目标：issue 单表承载 stage/status 全量，为 C 阶段弃用 issue_state 做准备。
    # 幂等：列已存在则跳过；C5 后 issue_state 已 DROP，回填自动跳过。
    try:
        with db_lock:
            c = db.cursor()
            # 批 A：stage + owner_agent（默认 vod）
            _ensure_column(c, "issue", "stage", "TEXT DEFAULT 'vod'")
            _ensure_column(c, "issue", "owner_agent", "TEXT DEFAULT 'vod'")
            # 批 B：场景相关
            _ensure_column(c, "issue", "scene_id", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "scene_user_id", "VARCHAR(36) DEFAULT ''")
            _ensure_column(c, "issue", "allow_scene_override", "INTEGER DEFAULT 0")
            # 批 C：A2A 触发 + 子任务归属 + 更新时间
            _ensure_column(c, "issue", "a2a_seq", "INTEGER")
            _ensure_column(c, "issue", "parent_issue_id", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "updated_at", "TEXT DEFAULT ''")
            # Issue #329: cross-pipeline handoff carried context
            _ensure_column(c, "issue", "carried_context", "TEXT DEFAULT ''")
            # Issue #627 方案 C：发布子单（复用现有子任务机制）——绑定与结果字段落在子单 issue 行
            # 自身（替代 PR #799 旁路 production_release 表；零平行表、零状态机改动）。
            # release_result 三分支：deployed_success / deploy_failed / not_executed（空=未完成）。
            _ensure_column(c, "issue", "release_candidate_sha", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_target_env", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_evidence_ref", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_approved_by", "VARCHAR(36) DEFAULT ''")
            _ensure_column(c, "issue", "release_approved_at", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_result", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_failure_reason", "TEXT DEFAULT ''")
            db.commit()
    except Exception as e:
        log.warning(f"Phase B2 issue 收编字段补列失败: {e}")
    # 存量回填：从 issue_state 并入 issue（按 issue_id == "#{issue_number}"；C5 DROP 后跳过）
    try:
        with db_lock:
            c = db.cursor()
            _has_issue_state = bool(c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_state'").fetchone())
        if _has_issue_state:
            with db_lock:
                c = db.cursor()
                c.execute(
                    runtime_mig.UPDATE_ISSUE)
            _backfilled = c.rowcount
            db.commit()
        else:
            _backfilled = 0
        log.info(f"Phase B2: issue 收编 issue_state 字段完成（补列 + 回填 {_backfilled} 行）")
    except Exception as e:
        log.warning(f"Phase B2 issue 收编 issue_state 字段失败: {e}")
    # ===== event_thread: task_id + generate_status（对齐 Chat Agent 持久化查询）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "event_thread", "task_id", "TEXT DEFAULT ''")
            _ensure_column(c, "event_thread", "generate_status", "INTEGER DEFAULT NULL")
            db.commit()
        log.info("Added task_id/generate_status columns to event_thread")
    except Exception as e:
        log.warning(f"Add event_thread task_id/generate_status columns failed: {e}")
    # ===== Scene Center: agent_tasks.pool_engine_ids + 官方场景种子导入 =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_tasks", "pool_engine_ids", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "user_gitcode_token", "TEXT DEFAULT ''")
            # local-claimer 设计：pool_engine_ids 来源标记（scene=用户显式绑定 / auto=自动选择；
            # 白名单全灭时降级放行的判别依据，见 local-claimer-first-class-broadcast-design.md §3.3）
            _ensure_column(c, "agent_tasks", "pool_engine_source", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added pool_engine_ids column to agent_tasks")
    except Exception as e:
        log.warning(f"Add pool_engine_ids column failed: {e}")
    # ===== 双重标记完成（issue-219-task-complete-double-signal-design.md）：stream_ended / self_reported =====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_tasks", "stream_ended", "INTEGER DEFAULT 0")
            _ensure_column(c, "agent_tasks", "self_reported", "INTEGER DEFAULT 0")
            db.commit()
        log.info("Added stream_ended/self_reported columns to agent_tasks")
    except Exception as e:
        log.warning(f"Add stream_ended/self_reported columns failed: {e}")
    # 官方场景种子导入（从 pipelines.json → DB，仅首次）
    try:
        _seed_official_scene_market_from_pipelines()
    except Exception as e:
        log.warning(f"Scene seed import failed: {e}")
    # ===== 官方技能 OBS 同步：skill 表新增 content_hash 字段（official-skill-obs-sync-design.md §4.4）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "skill", "content_hash", "VARCHAR(256) DEFAULT ''")
            db.commit()
        log.info("Added content_hash column to skill")
    except Exception as e:
        log.warning(f"Add skill.content_hash column failed: {e}")
    # ===== Issue-76: tasks.created_by（记录任务来源 Issue 的创建者 GitCode 用户名，用于「我创建的任务」过滤）=====
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue", "created_by", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added created_by column to issue")
    except Exception as e:
        log.warning(f"Add tasks.created_by column failed: {e}")
    # ===== Scene scope downgrade 已在 _migrate_scene_table_to_repo_model 中处理（Issue-39 方案 B）=====
    # ===== Phase C5: DROP issue_state（字段已收编进 issue 单表，见 issues-api-execution-plan.md）=====
    # 安全条件：不存在「issue_state 有、issue 无」的孤儿；且两边 stage 全部一致。否则跳过并告警。
    # 当前仅 SQLite 自动执行（生产为 SQLite）；MySQL 手动执行（CAST 语法差异，避免迁移期报错）。
    # 跳过条件：测试环境（pytest）保留 issue_state（session_store 兜底 + 测试引用）。
    try:
        import sys as _sys
        _is_test = any("pytest" in _mod for _mod in (_sys.modules.keys() if _sys.modules else []))
        if _is_test:
            log.info("Phase C5: skip drop issue_state in test mode")
        else:
            from src.kernel.mysql_compat import get_db_backend
            if get_db_backend() == "mysql":
                log.info("Phase C5: MySQL 请手动执行 DROP issue_state（数据核对后）")
            else:
                with db_lock:
                    c = db.cursor()
                    _tables = [r[0] for r in c.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_state'").fetchall()]
                    if not _tables:
                        _is_dropped = True
                    else:
                        _orphan = c.execute(
                            runtime_mig.SELECT_ISSUE_STATE
                        ).fetchone()[0]
                        _mismatch = c.execute(
                            runtime_mig.SELECT_ISSUE_STATE__MIGRATE_TABLES
                        ).fetchone()[0]
                        if _orphan == 0 and _mismatch == 0:
                            c.execute(runtime_mig.DROP_ISSUE_STATE)
                            db.commit()
                            _is_dropped = True
                        else:
                            _is_dropped = False
                            log.warning(f"Phase C5: skip drop issue_state (orphan={_orphan}, mismatch={_mismatch})")
                if _is_dropped:
                    log.info("Phase C5: issue_state dropped（字段已收编进 issue 单表）")
            if _is_dropped:
                log.info("Phase C5: issue_state dropped（字段已收编进 issue 单表）")
    except Exception as e:
        log.warning(f"Phase C5 DROP issue_state failed: {e}")

