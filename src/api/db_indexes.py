TABLE_INDEXES = (
    # verification_codes 索引
    "CREATE INDEX IF NOT EXISTS idx_vc_email_scene "
    "ON verification_codes(email, scene, used, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_vc_ip_time "
    "ON verification_codes(ip, created_at)",
    # login_failures 索引
    "CREATE INDEX IF NOT EXISTS idx_lf_identifier_time "
    "ON login_failures(identifier, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_lf_ip_time "
    "ON login_failures(ip, created_at)",

    # grape_t_credential_reveal_log 索引：高频取回按 (用户,时间) 计数
    "CREATE INDEX IF NOT EXISTS idx_crl_user_time "
    "ON grape_t_credential_reveal_log(user_id, created_at)",
    # audit_logs 索引（seq UNIQUE 约束——集群并发安全，DDL 中已有 UNIQUE，此索引兼容已有表）
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_seq "
    "ON audit_logs(seq)",
    # grape_accounts 的 email 唯一索引不在这里建（见循环后的
    # `_ensure_active_email_index`）：Issue #3469 O 起它必须是部分索引，
    # 而 MySQL 分支要走生成列等价实现，两栈共用一份建索引/复查代码。
    # obs_llm_usage 查询索引（任务/时间/模型/仓库四个下钻维度）
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_task ON obs_llm_usage(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_time ON obs_llm_usage(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_model ON obs_llm_usage(model_key, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_repo ON obs_llm_usage(repo_key, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_run ON obs_llm_usage(run_kind, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_arc_time ON obs_llm_usage_archive(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_obs_llm_arc_task ON obs_llm_usage_archive(task_id)",
    # obs_alert_events：开放事件按 (规则,维度) 查找 + 用户面按仓库/时间列表
    "CREATE INDEX IF NOT EXISTS idx_obs_alert_open ON obs_alert_events(rule_id, dim_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_obs_alert_repo ON obs_alert_events(repo_key, last_seen_at)",
    "CREATE INDEX IF NOT EXISTS idx_obs_alert_status ON obs_alert_events(status, last_seen_at)",
    # obs_runtime_samples：资源曲线按 (引擎, 时间) 取；SLO 可用率按时间扫 online
    "CREATE INDEX IF NOT EXISTS idx_obs_sample_rt ON obs_runtime_samples(runtime_id, sampled_at)",
    "CREATE INDEX IF NOT EXISTS idx_obs_sample_time ON obs_runtime_samples(sampled_at)",
    # Issue #3580：webhook 收件箱消费查询（status + 到期时间 + 租约）走索引，避免 1s 轮询全表扫
    "CREATE INDEX IF NOT EXISTS idx_webhook_inbox_claim "
    "ON grape_t_webhook_inbox(status, next_attempt_at, lease_expires_at)",
    # obs_slo / obs_slo_snapshots：燃尽曲线按 (SLO, 桶) 取
    "CREATE INDEX IF NOT EXISTS idx_obs_slo_enabled ON obs_slo(enabled, scope_type)",
    "CREATE INDEX IF NOT EXISTS idx_obs_slo_snap ON obs_slo_snapshots(slo_id, bucket_start)",
    # obs_metric_rollup：序列查询按 (指标, 分辨率, 桶) + 用户面按仓库过滤
    "CREATE INDEX IF NOT EXISTS idx_obs_rollup_metric ON obs_metric_rollup(metric, resolution, bucket_start)",
    "CREATE INDEX IF NOT EXISTS idx_obs_rollup_repo ON obs_metric_rollup(repo_key, bucket_start)",
    # obs_log：检索维度（时间/级别/来源/任务/仓库）
    "CREATE INDEX IF NOT EXISTS idx_obs_log_ts ON obs_log(ts)",
    "CREATE INDEX IF NOT EXISTS idx_obs_log_level_ts ON obs_log(level, ts)",
    "CREATE INDEX IF NOT EXISTS idx_obs_log_task ON obs_log(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_obs_log_repo_ts ON obs_log(repo_key, ts)",
)

APPLICATION_INDEXES = (
        "CREATE INDEX IF NOT EXISTS idx_events_repo_key ON events(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_events_issue_id ON events(issue_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_status ON events(status)",
        # P2-B (Issue #357): Composite index for OR-pair queries (repo_key=? AND issue_id=?)
        # Eliminates full table scan in _batch_fetch_agent_statuses / _batch_fetch_pr_issue_keys
        "CREATE INDEX IF NOT EXISTS idx_events_repo_issue ON events(repo_key, issue_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_sessions_repo ON devops_agent_session(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_event_route_config_repo ON event_route_config(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_bot_seen_messages_app_id ON bot_seen_messages(app_id)",
        "CREATE INDEX IF NOT EXISTS idx_bot_seen_messages_seen_at ON bot_seen_messages(seen_at)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_user_status ON tasks(user_id, status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_repo_issue ON issue(repo_key, issue_number)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_runtime ON agent_tasks(runtime_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_runtime_status ON agent_tasks(runtime_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_session ON agent_tasks(agent_session_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_event ON agent_tasks(event_seq)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_issue_session ON agent_tasks(issue_session_id)",
# Issue #2090: 解绑/派发拦截按 repo_key + status 查询
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_status ON agent_tasks(repo_key, status)",
        # ===== Issue #646: uid 稳定键索引（UNIQUE，NULL 多行合法——孤儿/历史行 uid=NULL 不冲突） =====
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runtimes_engine_uid ON agent_runtimes(engine_uid)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_credentials_credential_uid ON runtime_credentials(credential_uid)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_engine_uid ON agent_tasks(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_agent_type_runtime_pool_engine_uid ON agent_type_runtime_pool(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_engine_capabilities_engine_uid ON engine_capabilities(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_task_messages_engine_uid ON task_messages(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_issue_agent_session_repo ON issue_agent_session(repo_key, agent_type, issue_id)",
        "CREATE INDEX IF NOT EXISTS idx_task_messages_task ON task_messages(task_id)",
        # ===== Issue-11: DevOps 市场索引 =====
        "CREATE INDEX IF NOT EXISTS idx_scene_market_category_id ON scene_market(category_id)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_is_featured ON scene_market(is_featured)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_source ON scene_market(source)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_scope ON scene_market(scope)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_repo_key ON scene_market(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_uploaded_files_scope ON uploaded_files(scope, is_active, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_uploaded_files_ref ON uploaded_files(ref_table, ref_id, is_active)",
        "CREATE INDEX IF NOT EXISTS idx_scene_skill_ref_skill_name ON scene_skill_ref(skill_name)",
        "CREATE INDEX IF NOT EXISTS idx_skill_is_featured ON skill(is_featured)",
        "CREATE INDEX IF NOT EXISTS idx_skill_category_id ON skill(category_id)",
        "CREATE INDEX IF NOT EXISTS idx_market_scene_id ON devops_pipeline_scene(market_scene_id)",
        # ===== API 慢请求监控索引 =====
        "CREATE INDEX IF NOT EXISTS idx_latency_log_created ON api_latency_log(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_path ON api_latency_log(path)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_duration ON api_latency_log(duration_ms)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_source ON api_latency_log(source)",
        # Issue #3750: webhook 验签拒绝按**时间窗口**计数（告警求值 + 14 天留存清理都是
        # `WHERE created_at >= ?` / `< ?` 且不带 repo_key 等值，故 created_at 必须在前；
        # repo_key 作覆盖列供 GROUP BY / 反查，放第二列不参与范围裁剪。反序
        # (repo_key, created_at) 对这种查询用不上索引，只能全表扫）。
        # ⚠️ 索引本身已改注册式迁移 202611250006（PR #2157 门禁复审：写在这里的索引
        # 存量库永不执行 → 生产仍全表扫）。仅保留本注释指向迁移，不再在此建索引。
        # Issue #3751 的 (created_at, token_fp, ip) 索引同理不在老轨建：新表
        # grape_t_obs_runtime_credential_rejects 的建表 + 索引由注册式迁移
        # 202611260008/202611260009 完成（SQL 住属主域 runtime_credential_rejects）。
        # ===== Issue #103: 知识写入队列索引 =====
        "CREATE INDEX IF NOT EXISTS idx_kwq_status_retry ON knowledge_write_queue(queue_status, next_retry_at)",
        "CREATE INDEX IF NOT EXISTS idx_kwq_dim_created ON knowledge_write_queue(repo_key, scope, agent_type, issue_num, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_kwq_source_seq ON knowledge_write_queue(repo_key, source_seq)",
        # ===== Issue #150: Autopilot 索引 =====
        "CREATE INDEX IF NOT EXISTS idx_autopilot_tasks_enabled ON autopilot_tasks(enabled)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_tasks_repo ON autopilot_tasks(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_exec_task ON autopilot_executions(task_id)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_exec_status ON autopilot_executions(status)",
        # FR-16.1/FR-20.1: chat_conversations 部分唯一索引——issue 绑定的任务会话防双主并发双行
        # FR-20.1: issue_number > 0 替代 != ''（SQLite 类型亲和性使 0 != '' 为 true，误拦 general 会话）
        # FR-20.15: 补 conv_type 列，限定 conv_type='task' 只约束任务会话
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_conv_repo_issue "
        "ON chat_conversations (user_id, repo_key, issue_number, conv_type) "
        "WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task'",
        # sweeper 的 chat 目录 TTL 清理每轮都跑 SELECT id FROM chat_conversations WHERE status='active'，
        # 原先无索引=全表扫（见 docs/sweeper-lock-decoupling.md「后续可做」）。
        # 这里只写 SQLite 通用语法：MySQL 的 TEXT 列建索引必须带前缀长度，由
        # mysql_compat 在 CREATE INDEX 特判里自动补 (191)，调用方不要再写 (32)（会被剥掉，
        # 且绕过兼容层直连 MySQL 会报 1170）。
        "CREATE INDEX IF NOT EXISTS idx_chat_conv_status ON chat_conversations(status)",
    )
