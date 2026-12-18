"""Task enqueue and claim dispatch extracted from service.py."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone


def _svc():
    from src.domains.runtime.engine import service as svc
    return svc


def enqueue_task(*, agent_session_id, runtime_id, prompt, cwd="",
                 runtime_session_id="", event_type="", account="", user_id=0,
                 repo_gitcode_token="", user_gitcode_token="", env_extra=None,
                 event_seq=None, issue_id="", repo_key="", agent_type="",
                 skill="", skill_path="", skill_id=0, server_url="", issue_session_id="",
                 project_info_files=None, project_info_meta=None, knowledge_files=None,
                 project_info_file_urls=None, knowledge_file_urls=None,
                 attachments=None, scene_id="",
                 pool_agent_type="", affinity_runtime_id=0, pool_tag="", pool_engine_ids="",
                 pool_engine_source="", pool_selector="", engine_priorities="",
                 pool_explicit=None, allow_user=True):
    """业务层入队：确定路由（D3）+ 快照 + 技能打包 + 凭据注入。返回 task_id。

    引擎池（agent-cluster-design.md §4.1/§4.2）：runtime_id=0 + pool_agent_type 非空
    → 池调度任务，由池内任意空闲引擎 claim 时领取（claim 会把 runtime_id 定为实际引擎）。
    显式 runtime_id（>0）→ 确定路由，行为与现状一致。

    knowledge_files：共享知识快照（event-conversation-design.md §3.1.1），None 时自动打包；
    远端 worker 侧 materialize 到 cwd/.knowledge 并替换 {{KNOWLEDGE_DIR}}。

    skill_id：skill 表主键，优先于 skill_name 解析（避免 user/repo scope 的 owner_id 不匹配）。
    skill_id=0 时回退 resolve_skill_id 按名字解析（向后兼容）。
    allow_user（Issue #4040）：按名解析是否允许命中 user 档。场景/自动化入队传 False
    （只认 repo→official），避免同名个人技能被自动绑定；默认 True 保持 #367 行为。

    pool_engine_source（local-claimer 设计）：pool_engine_ids 的来源标记——
    'scene' = 用户在场景里显式绑定（白名单全灭时保持 failed，Issue #253 硬约束）；
    'auto'  = 引擎自动选择/兜底产生的绑定（全灭时可降级放行全站，可审计）；
    'directed' = engine_config.runtime_id 显式定向（Issue #2791，pool 收敛为单元素）；
    'scene_missing' = 场景未在仓内 scene pool 登记（Issue #3790，跳过全局模板回退）；
    ''      = 未标记（历史任务，按 scene 对待——保守不降级）。
    """
    _s = _svc()
    _PROJECT_INFO_FILES = _s._PROJECT_INFO_FILES
    _TASK_COLUMNS_LIST = _s._TASK_COLUMNS_LIST
    _TASK_SIGNAL_COLUMNS = _s._TASK_SIGNAL_COLUMNS
    _collect_dispatch_attachments = _s._collect_dispatch_attachments
    _collect_server_env = _s._collect_server_env
    _encrypt_env_extra_for_write = _s._encrypt_env_extra_for_write
    _enqueue_explicit_pool_reachability_gate = _s._enqueue_explicit_pool_reachability_gate
    _enqueue_target_is_sandbox = _s._enqueue_target_is_sandbox
    _pack_skill_dir = _s._pack_skill_dir
    _rt_db = _s._rt_db
    _runtime_timeout_env_kv = _s._runtime_timeout_env_kv
    _table_columns = _s._table_columns
    acquire_repo_dispatch_lease = _s.acquire_repo_dispatch_lease
    collect_knowledge_files = _s.collect_knowledge_files
    db = _s.db
    db_lock = _s.db_lock
    event_seq_owned_by_other_task = _s.event_seq_owned_by_other_task
    issue_and_inject_session_token = _s.issue_and_inject_session_token
    log = _s.log
    release_lock = _s.release_lock
    if not agent_session_id:
        raise ValueError("agent_session_id is required")
    if not runtime_id and not pool_agent_type:
        raise ValueError("runtime_id or pool_agent_type is required (确定路由 D3)")
    # Issue #653 / #2791 回归复核：入队前置空候选校验——pool_engine_ids 为 JSON 空数组 "[]" 时：
    # '[]' 是 truthy 字符串但没有任何引擎能通过 claim 守卫，任务会卡死无人认领。
    # scene 来源（用户显式绑定，#253 硬约束）→ 拒绝入队（宁失败不跑飞）；
    # auto 来源（系统自动选择）→ 降级 "" 全量广播 + 告警（可审计）；
    # directed 来源（Issue #2791 显式定向，pool 恒为单元素）→ 同 scene：拒绝入队。
    _pei_653 = None
    if pool_engine_ids:
        try:
            _pei_653 = json.loads(pool_engine_ids)
        except Exception:
            _pei_653 = None  # 非 JSON 值保持原语义（历史调用方可能传其它格式）
        if isinstance(_pei_653, list) and not _pei_653:
            if (pool_engine_source or "") == "auto":
                log.warning(f"enqueue_task: empty pool_engine_ids (source=auto) degraded to "
                            f"broadcast for agent={pool_agent_type} (Issue #653)")
                pool_engine_ids = ""
            else:
                raise ValueError(
                    "pool_engine_ids resolved to an empty engine list (source="
                    f"{pool_engine_source or 'scene'}, agent={pool_agent_type}); refusing enqueue "
                    "to avoid silent global-pool fallback (Issue #653)")
    # Issue #5978：显式引擎集合标记——broadcast_enabled=0 的引擎只可认领 explicit=1 的
    # 集合任务。调用方未显式传时按来源推导（scene/directed → 1；auto/空池 → 0），
    # 推导单点在 engine_select.resolve_pool_explicit，避免各入队入口各写一套。
    try:
        from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_5978
        pool_explicit = _rpe_5978(pool_engine_ids, pool_engine_source, hint=pool_explicit)
    except Exception as _rpe_e:
        log.warning(f"enqueue_task: resolve pool_explicit failed, default 0: {_rpe_e}")
        pool_explicit = 0
    # Issue #6617：沙箱执行路径落库前校验 event_seq 属于本部署 live 序列；非 live
    # 值置 0（原值另存 sandbox_local_seq + 原因），避免任务行指向 events 表不存在
    # 的序号导致 detail 恒 404。autopilot 任务的合成 seq 不在 events 表，显式豁免。
    _orig_event_seq = None
    _seq_domain_mismatch = ""
    if event_seq not in (None, "") and str(event_type or "") != "autopilot_event":
        try:
            if _enqueue_target_is_sandbox(runtime_id, pool_engine_ids):
                from src.domains.runtime.event_store import normalize_task_event_seq
                event_seq, _orig_event_seq, _seq_domain_mismatch = \
                    normalize_task_event_seq(repo_key, event_seq)
                if _seq_domain_mismatch:
                    log.warning(
                        f"enqueue: non-live event_seq rejected task_seq={_orig_event_seq} "
                        f"repo={repo_key or '-'} agent={agent_type or '-'} "
                        f"reason={_seq_domain_mismatch}")
        except Exception as _seq_e:  # noqa: BLE001 - 校验异常不阻断入队
            log.warning(f"enqueue: event_seq domain check failed repo={repo_key}: {_seq_e}")
    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    # Issue #5030：调用方未传 event_type 时按 event_seq 从 events 回查兜底（与直派
    # _create_direct_task / _create_failed_task 的落库口径一致）。历史调用方（重派、
    # 订阅、chat 复用）里存在 event_type 缺省或空串的路径，空值会传导成 worker env 的
    # DEVOPS_EVENT_TYPE 缺失。兜底查询失败只记日志并按空值继续，不阻断入队。
    if not (event_type or "").strip() and event_seq:
        from src.domains.runtime.event_store import resolve_event_type_for_seq
        event_type, _event_type_hit = resolve_event_type_for_seq(
            event_seq, context=f"enqueue_task task={task_id}: event_type backfill")
        if _event_type_hit:
            log.info(f"enqueue_task: event_type backfilled from events "
                     f"seq={event_seq} -> {event_type} (task {task_id})")
    # 双池互斥（Issue #1208 补漏，2026-11-18）：selector 与 id/uid 池三列语义互斥，但重派
    # 终态重建路径会「重读场景 id 池 + 原样透传旧任务的 pool_selector」，使同一行同时挂两套
    # 圈池语义 —— claim 第③级 selector 守卫排除池内引擎、池过滤又排除池外引擎，任务永远
    # 抢不到引擎、事件长挂 running（实测 <task_id redacted>：池=[<runtime_id redacted>(scope:repo)] +
    # 选择器 {"tags":["scope:global"]}，每 4s 两条 skip 日志，且排队超时兜底因 selector
    # 侧仍有健康命中引擎而不判死）。
    # 入队单点收口：id 池非空即视为最新解析结果，丢弃与之冲突的 selector。
    if (pool_selector or "").strip() and (pool_engine_ids or "").strip() not in ("", "[]"):
        log.warning(f"enqueue_task: conflicting pool_engine_ids={pool_engine_ids} and "
                    f"pool_selector={pool_selector} (task {task_id}); id pool wins, "
                    f"dropping stale selector (three-column exclusivity)")
        pool_selector = ""
    skill_files = {}
    # Issue #463 P2 扩展（2026-10-27）：skill_files URL/引用单写——技能在 OBS 有原始 zip
    # （file_path 非空，99% 的技能满足），DB 里再存一份完整内容拷贝属于双写：
    # 单任务约 600KB，单周 1.7GB，agent_tasks 表因此无上限增长（生产实测 4.76GB）。
    # 消费侧降级链早已有之：claim 现签 skill_obs_url（① worker 直连 OBS）→
    # POST /tasks/{id}/skill-zip 服务端代拉（② 现查 file_path 走 zip_cache，不读本列）→
    # skill_files 文本物化（③ 仅 ①② 都失败时）。因此 ①② 可达时本列只需存引用标记：
    # {"<skill_name>": {"__obs_key__": "<对象键>"}}（~50 字节）。
    # worker 侧（agent.py）识别 __obs_key__ 后按 ② 的路径拉 zip；只有无 _okey 的
    # 本地目录技能（约 1%）仍走原样全量内联兜底。
    _skill_obs_key = ""
    # Issue #3914 B：解析出的权威 skill_id 回写任务行列——入队时把「按名解析」结果只用在
    # skill_files/路径上，列仍存调用方入参（PR 订阅传 0 → 列恒 0），direct evt 重建因此无源。
    _resolved_skill_id = 0
    if skill:
        try:
            from src.domains.mgmt.public import resolve_skill_id, get_skill_path, get_skill_object_key, get_skill_by_id
            if skill_id:
                _sk = get_skill_by_id(skill_id)
                if _sk:
                    # ① skill_id 有效：直接按主键查，跳过 resolve_skill_id 的 owner_id 匹配
                    _sid = skill_id
                    _path = get_skill_path(skill_id)  # 绝对路径（official/user/repo 三 scope 统一）
                    _okey = _sk.get("file_path") or ""
                else:
                    # ② skill_id 失效（skill 被删除/停用）→ 回退按名字解析
                    _sid = (resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                             allow_user=allow_user)
                            or resolve_skill_id(skill, allow_user=allow_user))
                    _path = get_skill_path(_sid) if _sid else (skill_path or "")
                    _okey = get_skill_object_key(_sid) if _sid else ""
            else:
                # ③ 无 skill_id → 走老逻辑（向后兼容）
                _sid = (resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                         allow_user=allow_user)
                        or resolve_skill_id(skill, allow_user=allow_user))
                _path = get_skill_path(_sid) if _sid else (skill_path or "")
                _okey = get_skill_object_key(_sid) if _sid else ""
            # Issue #3914 B：id 直查 / 名字降级的解析结果统一回写（0 保持既有降级语义）。
            # 优先级（review 确认项）：本函数解析出的**有效** id 优先于调用方显式入参——
            # 调用方 id 有效时二者相同（① 直接用它）；调用方 id 已失效（技能被删/停用）时
            # 以按名重解析的结果落列，避免任务行留一个悬空 id 让 direct evt 重建取到空路径。
            _resolved_skill_id = int(_sid or 0)
            # 本地目录存在 → 打包（仅无 OBS 键的兜底路径；有 _okey 时跳过本地打包——
            # OBS zip 是权威源且内容一致，本地再打一份就是双写）
            if _path and os.path.isdir(os.path.dirname(_path)) and not _okey:
                skill_files = _pack_skill_dir(skill, _path)
            # file_path 非空 → OBS zip 提取（user/repo 技能主要走此路径）
            if _okey and not skill_files:
                # Issue #463 P2 扩展：有 OBS 对象键 → 不再从 zip 提取内容内联（原
                # _skill_files_from_zip 双写路径），只存引用标记；worker 侧按
                # skill_obs_url / 服务端代拉获取原始 zip（内容等价且含二进制）。
                _skill_obs_key = _okey
                skill_files = {skill: {"__obs_key__": _okey}}
        except Exception as e:
            log.warning(f"enqueue: skill pack failed for {skill}: {e}")
    # 全 Skill 化：如果当前 Flow 步骤挂载了多个内置能力技能（payload.flow_skills），一并打包进 skill_files 随任务下发
    if event_seq:
        try:
            with db_lock:
                _fs_row = db.execute("SELECT payload FROM events WHERE seq=?", (int(event_seq),)).fetchone()
            if _fs_row and _fs_row[0]:
                _fs_pl = json.loads(_fs_row[0]) if isinstance(_fs_row[0], str) else (_fs_row[0] or {})
                _flow_skills = _fs_pl.get("flow_skills") if isinstance(_fs_pl, dict) else None
                if isinstance(_flow_skills, list) and _flow_skills:
                    from src.domains.runtime.pipeline.flow_modules import pack_builtin_skill_files
                    _extra_packed = pack_builtin_skill_files(_flow_skills)
                    for _esn, _efiles in _extra_packed.items():
                        if _esn not in skill_files and _efiles:
                            skill_files[_esn] = _efiles
                    # 同步打包节点多选的非内置（自定义/市场/官方，含本地目录与 OBS zip）技能
                    for _raw_sn in _flow_skills:
                        _csn = str(_raw_sn or "").strip()
                        if not _csn or _csn in skill_files:
                            continue
                        try:
                            from src.domains.mgmt.public import (
                                get_skill_object_key as _get_sk_okey,
                                get_skill_path as _get_sk_path,
                                resolve_skill_id,
                            )
                            from src.kernel.config import resolve_official_skill_path as _res_off
                            _sid = resolve_skill_id(_csn, repo_key=repo_key)
                            _sk_md = (_get_sk_path(_sid) if _sid else "") or _res_off(_csn) or ""
                            _packed_custom: dict[str, str] = {}
                            if _sk_md and os.path.isfile(_sk_md):
                                _sk_root = os.path.dirname(_sk_md)
                                for _dp, _, _fns in os.walk(_sk_root):
                                    for _fn in _fns:
                                        _fp = os.path.join(_dp, _fn)
                                        _rel = os.path.relpath(_fp, _sk_root).replace("\\", "/")
                                        try:
                                            with open(_fp, "r", encoding="utf-8") as _f:
                                                _packed_custom[_rel] = _f.read()
                                        except Exception:
                                            pass
                            if not _packed_custom and _sid:
                                _extra_okey = _get_sk_okey(_sid) or ""
                                if _extra_okey:
                                    import io as _io, zipfile as _zf
                                    from src.domains.runtime.storage import get_skill_zip_bytes
                                    _zbytes = get_skill_zip_bytes(_extra_okey, skill_name=_csn)
                                    if _zbytes:
                                        with _zf.ZipFile(_io.BytesIO(_zbytes)) as _z:
                                            for _zi in _z.infolist():
                                                if _zi.is_dir() or _zi.file_size > 512 * 1024:
                                                    continue
                                                _zn = _zi.filename.replace("\\", "/").lstrip("/")
                                                if not _zn or "__MACOSX/" in _zn or ".." in _zn.split("/"):
                                                    continue
                                                if _zn.startswith(f"{_csn}/"):
                                                    _zn = _zn[len(_csn) + 1:]
                                                if not _zn:
                                                    continue
                                                try:
                                                    _packed_custom[_zn] = _z.read(_zi).decode("utf-8")
                                                except Exception:
                                                    pass
                            if _packed_custom:
                                skill_files[_csn] = _packed_custom
                        except Exception as _cfe:
                            log.warning(f"enqueue: custom flow_skill pack failed skill={_csn}: {_cfe}")
        except Exception as _fse:
            log.warning(f"enqueue: flow_skills pack failed seq={event_seq}: {_fse}")
    # Issue #95：统一调 collect_knowledge_files 过滤知识文件（三源不交叉，过滤只做一次）
    _effective_scene_id = str(scene_id or (env_extra or {}).get("GRAPE_SCENE_ID") or "").strip()
    _collected = None
    if project_info_files is None or knowledge_files is None:
        try:
            _collected = collect_knowledge_files(
                repo_key, agent_type=agent_type, issue_id=issue_id, scene_id=_effective_scene_id)
            if project_info_files is None:
                project_info_files = {rel: v["content"] for rel, v in _collected["project_info"].items()}
                project_info_meta = _collected["meta"]
            if knowledge_files is None:
                knowledge_files = {rel: v["content"] for rel, v in _collected["knowledge"].items()}
        except Exception as e:
            log.warning(f"enqueue: collect_knowledge_files failed for {repo_key}: {e}")
            if project_info_files is None:
                project_info_files = {}
                project_info_meta = {}
            if knowledge_files is None:
                knowledge_files = {}
            _collected = {"project_info": {}, "knowledge": {}}
    # 生成 file_urls（基于已过滤结果，不查 DB；storage 为 None 时 file_urls 为空 dict，worker 用 content 兜底）
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
    except Exception:
        _storage = None
    if _storage:
        # 复用 _collected（只在上面已调用过时复用；调用方传了内容时重新调一次取 obs_key）
        if _collected is None:
            try:
                _collected = collect_knowledge_files(
                    repo_key, agent_type=agent_type, issue_id=issue_id, scene_id=_effective_scene_id)
            except Exception:
                _collected = {"project_info": {}, "knowledge": {}}
        _all_filtered = {}
        _all_filtered.update(_collected.get("project_info") or {})
        _all_filtered.update(_collected.get("knowledge") or {})
        _file_urls = _storage.generate_file_urls(_all_filtered) if _all_filtered else {}
    else:
        _file_urls = {}
    # 分离 URL：project_info_file_urls = baseline + member，knowledge_file_urls = agent
    project_info_file_urls = {k: v for k, v in _file_urls.items()
                              if k.startswith("member/") or k in _PROJECT_INFO_FILES}
    knowledge_file_urls = {k: v for k, v in _file_urls.items()
                           if not k.startswith("member/") and k not in _PROJECT_INFO_FILES}
    # Issue #463 P2：URL 优先单写——已生成 OBS URL 的文件不再内联 MEDIUMTEXT 内容（置空串）。
    # worker 端 _materialize_files 三级降级（URL → content → storage_key），置空后走
    # URL 下载 / storage_key 直连，无 URL 的键仍保留内联兜底，消除 DB 内联与 OBS 双写。
    if project_info_file_urls:
        project_info_files = {k: ("" if k in project_info_file_urls else v)
                              for k, v in (project_info_files or {}).items()}
    if knowledge_file_urls:
        knowledge_files = {k: ("" if k in knowledge_file_urls else v)
                           for k, v in (knowledge_files or {}).items()}
    # Issue #4555：附件清单随任务 payload 下发；worker/direct 在 worktree 初始化后
    # 物化到 {ws}/attachments/。调用方未显式传时按 Issue 采集（复用 _attach_list）。
    if attachments is None:
        attachments = _collect_dispatch_attachments(repo_key, issue_id, agent_type)
    if not isinstance(attachments, list):
        attachments = []
    env = dict(env_extra or {})
    # Issue #6299：任务 id 进运行时 env，worker 侧契约缺失告警可按 task_id 回溯。
    env["GRAPE_TASK_ID"] = task_id
    for k, v in _collect_server_env(user_id, account, agent_type=agent_type).items():
        env.setdefault(k, v)
    # Issue #2225：会话级唯一暂存目录——平台只下发路径，worker 侧负责创建与回退。
    # 每次任务独立 task_id 派生，避免并发会话共用固定名 /tmp/opencode/body.md。
    try:
        from src.domains.runtime.engine.session_tmpdir import inject_session_tmpdir_env
        inject_session_tmpdir_env(env, task_id)
    except Exception as _tmp_e:
        log.warning(f"enqueue: inject session tmpdir failed for {task_id}: {_tmp_e}")
    # Issue #470 / #5165：任务级超时覆盖下发。Issue #5165 起档位由 worker
    # timeout_policy 派生（standard/long/xlong/max），enqueue 不再注入全局固定
    # RUNTIME_TASK_TIMEOUT（否则会被当作显式覆盖钉死四档）；seam 保留为空 dict，
    # 用户 env_extra 显式设置仍经 setdefault 最高优先。
    for k, v in _runtime_timeout_env_kv().items():
        env.setdefault(k, v)
    # Issue #887：任务 payload 携带按 agent 绑定（仓库级/场景级）解析的 skill——
    # 执行侧一致性校验与任务日志「技能来源」标注的绑定基准值（worker 端 agent.py
    # _skill_consistency_gate 与 env 双源互校消费；与任务行 skill 字段同源）。
    # QA 修复：直接赋值（非 setdefault）——env_extra 不得预置覆盖绑定基准，
    # 否则可观测标注失真且双源互校永远一致（假阴性）。
    env["GRAPE_BOUND_SKILL"] = (skill or "").strip()
    # Issue-45 M2：签发会话级临时 token 注入 GRAPE_SESSION_TOKEN（存在即有效，删除即失效）。
    # session_key=task_id（精确失效、不误伤并发同类会话）；chat 任务绑定 USER_ID 用户身份，
    # devops 事件任务无用户概念（user_id=0，仓库身份）。
    # #2790：签发失败/派发上下文缺失不得静默降级——记为任务诊断（errors）并留显式日志。
    # 旧实现只 log.warning 后继续入队，任务日志看不到任何线索，agent 只能盲搜 .grape-sess 自救。
    # 签发失败 = error（SESSION_TOKEN_ISSUE_FAILED）；无派发上下文 = warning
    # （SESSION_TOKEN_CONTEXT_MISSING，正常任务也可能无仓库上下文，不冒充错误）。
    _tk_uid = user_id or 0
    _usr = env.get("USER_ID") or ""
    if str(_usr).isdigit():
        _tk_uid = int(str(_usr))
    _token_diag = issue_and_inject_session_token(
        env, session_key=task_id, repo_key=repo_key, agent_type=agent_type,
        user_id=_tk_uid, task_id="", scope="enqueue")
    _sandbox_server_hint = ""
    try:
        from src.domains.mgmt.public import get_server_base_url as _gsbu
        _sandbox_server_hint = (_gsbu() or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001 - 取不到就留空，worker 侧回退其它候选
        pass
    _server_url = server_url or ""
    if not _server_url:
        try:
            # Issue #471 E1：任务下发的 server_url 是 worker 回连地址
            from src.domains.mgmt.public import get_worker_connect_url
            _server_url = get_worker_connect_url()
        except Exception:
            pass
    # Issue #3564：实例绑定优先级映射随任务落库（空=未配置=旧行为）。
    # 调用方未显式传时，按任务 env 中的场景（_inject_scene_env 已注入）解析节点旁挂
    # engine_priorities；仅 pool_engine_ids 非空（确有场景绑定）时才需要。
    if not engine_priorities and pool_engine_ids and agent_type:
        try:
            _prio_scene = env.get("GRAPE_SCENE_ID") or ""
            if _prio_scene:
                from src.domains.runtime.engine.engine_select import get_scene_engine_priorities
                engine_priorities = get_scene_engine_priorities(
                    _prio_scene, agent_type, repo_key=repo_key, user_id=user_id)
        except Exception as _prio_e:
            log.warning(f"enqueue: resolve engine priorities failed for {repo_key}/{agent_type}: {_prio_e}")
    # MR-2（2026-11-05）：任务生命周期根 span "task.enqueue" + W3C trace_context 存行。
    # OTel 未启用/失败 → _task_trace_context="" 且无 span，业务零影响。
    _task_span = None
    _task_trace_context = ""
    try:
        from src.kernel.otel import start_task_span, snapshot_trace_context
        _pipeline_tid = ""
        if repo_key and issue_id:
            try:
                from src.domains.insight.public import pipeline_trace_id
                _pipeline_tid = pipeline_trace_id(repo_key, issue_id, task_id)
            except Exception:
                pass
        # span 名带业务标识（task_id + agent_type）：trace 列表的 rootTraceName 从抽象的
        # "task.enqueue" 变成可读的 "task t_xxx vod enqueue"——排查时按 SeqID/task_id 一眼定位
        _task_span, _ = start_task_span(f"task {task_id} {agent_type or 'task'} enqueue", {
            "task_id": task_id, "agent_type": agent_type, "skill": skill,
            "repo_key": repo_key, "issue_id": issue_id, "runtime_id": runtime_id,
            "pool_tag": pool_tag, "pipeline_trace_id": _pipeline_tid,
            "event_seq": event_seq, "event_type": event_type,
        })
        if _task_span is not None:
            _task_trace_context = snapshot_trace_context(_task_span)
    except Exception:
        _task_span = None
        _task_trace_context = ""
    # Issue #646：任务落库前的引擎引用快照（uid + 展示名 + pool uid 镜像；
    # 未迁移旧库/引擎已删 → (None,'','')，不阻断任务创建）
    try:
        from src.domains.mgmt.public import engine_ref_snapshot
        # Issue #1208：selector 任务两池列均空（pool_selector 承载圈池语义），
        # uid 镜像无源 → 不做快照（engine_ref_snapshot 空串入参返回空镜像）
        _snap = engine_ref_snapshot(runtime_id, pool_engine_ids or "")
        from src.kernel.otel import start_task_span, snapshot_trace_context
        _pipeline_tid = ""
        if repo_key and issue_id:
            try:
                from src.domains.insight.public import pipeline_trace_id
                _pipeline_tid = pipeline_trace_id(repo_key, issue_id, task_id)
            except Exception:
                pass
        # span 名带业务标识（task_id + agent_type）：trace 列表的 rootTraceName 从抽象的
        # "task.enqueue" 变成可读的 "task t_xxx vod enqueue"——排查时按 SeqID/task_id 一眼定位
        _task_span, _ = start_task_span(f"task {task_id} {agent_type or 'task'} enqueue", {
            "task_id": task_id, "agent_type": agent_type, "skill": skill,
            "repo_key": repo_key, "issue_id": issue_id, "runtime_id": runtime_id,
            "pool_tag": pool_tag, "pipeline_trace_id": _pipeline_tid,
            "event_seq": event_seq, "event_type": event_type,
        })
        if _task_span is not None:
            _task_trace_context = snapshot_trace_context(_task_span)
    except Exception:
        _snap = (None, "", "")
    # 组织派发租约（a85f72d33）：同仓库 enqueue 串行化，避免 dispatch 双写竞争
    # Issue #3963：等待预算与租约 TTL 对齐（不再固定 0.95s 即判 busy）——同仓并发
    # enqueue 排队等待；预算耗尽抛结构化 REPO_DISPATCH_BUSY（瞬态，调度侧重试/requeue）。
    # 复审 Required：租约获取/埋点/异常分类收口在 acquire_repo_dispatch_lease，
    # 与 direct 派发（event_pipeline._create_direct_task）共用同一口径。
    dispatch_lease_key, _ = acquire_repo_dispatch_lease(repo_key)
    try:
        with db_lock:
            c = _rt_db.cursor()
            _avail = _table_columns("agent_tasks")
            _insert_cols = [x for x in _TASK_COLUMNS_LIST if x not in _TASK_SIGNAL_COLUMNS and x in _avail]
            # Issue #6573：event_seq 归属校验——只允许指向本任务（同仓库/同 Issue/同角色）
            # 的事件。seq 已被其它逻辑任务占用时不得借号（否则按 seq 归因会把本引擎的
            # 失败记到另一台引擎），清空 event_seq 并置 event_seq_unmapped，任务仍可执行。
            _unmapped_event = None
            _unmapped_event_seq = event_seq
            if event_seq:
                _unmapped_event = event_seq_owned_by_other_task(
                    c, event_seq, repo_key=repo_key, issue_id=issue_id,
                    agent_type=agent_type)
                if _unmapped_event:
                    log.warning(
                        "enqueue_task: event_seq unmapped (seq owned by another task) "
                        f"task_id={task_id} event_seq={event_seq} "
                        f"occupied_task_id={_unmapped_event.get('task_id') or '-'} "
                        f"occupied_repo_key={_unmapped_event.get('repo_key') or '-'} "
                        f"occupied_issue_id={_unmapped_event.get('issue_id') or '-'} "
                        f"occupied_agent_type={_unmapped_event.get('agent_type') or '-'} "
                        f"task_repo_key={repo_key or '-'} task_issue_id={issue_id or '-'} "
                        f"task_agent_type={agent_type or '-'}; cleared event_seq, "
                        "set event_seq_unmapped=1 (Issue #6573)")
                    event_seq = None
            _insert_vals = {
                "id": task_id,
                "agent_session_id": agent_session_id,
                "runtime_id": runtime_id,
                "event_seq": event_seq,
                "event_seq_unmapped": 1 if _unmapped_event else 0,
                "sandbox_local_seq": _orig_event_seq,
                "seq_domain_mismatch": _seq_domain_mismatch or "",
                "issue_id": issue_id or "", "repo_key": repo_key or "",
                "agent_type": agent_type or "", "skill": skill or "",
                # Issue #3914 B：解析出的权威 id 优先落列（PR 订阅等调用方传 0 时不再恒 0）
                "skill_id": _resolved_skill_id or (skill_id or 0),
                # Issue #4040：按名解析口径随任务持久化，claim/zip 沿用同一口径
                "skill_allow_user": 1 if allow_user else 0,
                "prompt": prompt, "cwd": cwd or "", "runtime_session_id": runtime_session_id or "",
                "event_type": event_type or "", "account": account or "", "user_id": user_id or 0,
                "repo_gitcode_token": repo_gitcode_token or "", "user_gitcode_token": user_gitcode_token or "",
                "env_extra": _encrypt_env_extra_for_write(env), "skill_files": json.dumps(skill_files), "server_url": _server_url,
                # 2026-12-07（A+B）：沙箱回连地址候选的服务端提示——沙箱可能在我们
                # VPC 外（SaaS DevBox），worker 自己的回连地址它到不了；server_base_url
                # （生产=域名 / 本机=EIP）是它可用的那一条。worker 侧按候选试连并缓存。
                "sandbox_server_url": _sandbox_server_hint,
                "issue_session_id": issue_session_id or "",
                "project_info_files": json.dumps(project_info_files), "project_info_meta": json.dumps(project_info_meta),
                "knowledge_files": json.dumps(knowledge_files),
                "project_info_file_urls": json.dumps(project_info_file_urls), "knowledge_file_urls": json.dumps(knowledge_file_urls),
                "attachments": json.dumps(attachments, ensure_ascii=False),
                "attempts": 0, "pool_agent_type": pool_agent_type or "", "affinity_runtime_id": affinity_runtime_id or 0,
                "pool_tag": pool_tag or "", "pool_engine_ids": pool_engine_ids or "",
                # Issue #646：uid 引用 + 引擎展示名快照（引擎删除后历史可读；失败不阻断任务创建）
                "pool_engine_uids": _snap[2], "engine_uid": _snap[0], "engine_name_snapshot": _snap[1],
                # Issue #1208：selector 标签池（JSON {"tags":[...]}；与两池列三列语义互斥，
                # 未迁移旧库（无列）经 _avail 过滤自然降级）
                "pool_selector": pool_selector or "",
                "pool_engine_source": pool_engine_source or "",
                # Issue #5978：显式集合标记（0=广播/自动选择；列缺失时 _avail 过滤自动跳过）
                "pool_explicit": int(pool_explicit or 0),
                "engine_priorities": engine_priorities or "",
                "status": "queued", "exit_code": None, "result_text": "",
                "errors": (json.dumps(
                    ([_token_diag] if _token_diag else [])
                    + ([{"code": "EVENT_SEQ_UNMAPPED",
                         "event_seq": _unmapped_event_seq,
                         "occupied_task_id": _unmapped_event.get("task_id") or ""}]
                       if _unmapped_event else []),
                    ensure_ascii=False)
                    if (_token_diag or _unmapped_event) else ""),
                "stderr": "",
                "usage_json": "{}", "started_at": None, "completed_at": None,
                "pending_since": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            # MR-2：trace_context 已入 _TASK_COLUMNS_LIST（_avail 过滤保老库兼容），此处仅补值。
            try:
                if "trace_context" in _insert_cols and "trace_context" not in _insert_vals:
                    _insert_vals["trace_context"] = _task_trace_context
            except Exception:
                pass
            # Issue #4360：placeholder 幂等去重——同 event/agent 已有未终态占位则复用。
            # repo dispatch 租约已在上方串行化「检查 + 插入」整段，条件插入等价唯一约束。
            _reuse_placeholder_id = ""
            try:
                from src.domains.runtime.engine.takeover_window import (
                    PLACEHOLDER_EVENT_TYPE as _PH_EVENT_TYPE,
                    PLACEHOLDER_OCCUPYING_STATUSES as _PH_OCCUPYING,
                )
                if event_type == _PH_EVENT_TYPE:
                    _ph_status_sql = ",".join("?" * len(_PH_OCCUPYING))
                    _ph_row = c.execute(
                        "SELECT id FROM agent_tasks WHERE repo_key=? AND event_seq=? "
                        "AND agent_type=? AND event_type=? "
                        f"AND status IN ({_ph_status_sql}) "
                        "ORDER BY created_at ASC, id ASC LIMIT 1",
                        (repo_key or "", event_seq, agent_type or "",
                         _PH_EVENT_TYPE, *_PH_OCCUPYING)).fetchone()
                    _reuse_placeholder_id = str(_ph_row[0] or "") if _ph_row else ""
            except Exception as _phe:
                log.warning(f"enqueue_task: placeholder dedupe check failed: {_phe}")
            if _reuse_placeholder_id:
                task_id = _reuse_placeholder_id
                log.info(f"enqueue_task: reuse unfinished placeholder task={task_id} "
                         f"seq={event_seq} agent={agent_type}")
            else:
                c.execute(
                    f"INSERT INTO agent_tasks ({', '.join(_insert_cols)}) VALUES ({','.join(['?'] * len(_insert_cols))})",
                    [_insert_vals[x] for x in _insert_cols],
                )
                _rt_db.commit()
                # Issue #4443：派发前置空候选闸门——池任务（runtime_id=0 + 路由标签）在
                # 「标签匹配 ∧ scope 覆盖」后没有任何可认领引擎时立即 failed + 结构化原因，
                # 不再静默无限 queued（生产实测 sre 池滞留 2h53m、日志面零告警）。
                # 注册表冷启动 / 瞬态不可用（离线·满载·低健康分）不在此判死，交龄期扫描。
                try:
                    from src.domains.runtime.engine import queue_starve as _qs
                    # Issue #6564：显式集合/池绑定任务（runtime_id=0 + pool_engine_ids
                    # 非空）先做一次物理可达性预检，短路「出生即全灭」。全灭时由
                    # _fail_task_pool_unreachable 按 #5098 收敛（永久判死/瞬时停放），
                    # 已收敛的任务不再交给 broadcast 池闸门重复处理。
                    _explicit_gate_applied = False
                    _explicit_probe_failed = False
                    _route_tag = (pool_tag or pool_agent_type or "").strip()
                    from src.domains.runtime.engine.takeover_window import (
                        normalize_engine_ids as _normalize_engine_ids,
                    )
                    _explicit_ids = _normalize_engine_ids(_pei_653)
                    if _explicit_ids and int(runtime_id or 0) == 0:
                        _gate_result = _enqueue_explicit_pool_reachability_gate(
                            c, task_id=task_id, engine_ids=_explicit_ids,
                            pool_tag=_route_tag, repo_key=repo_key or "",
                            task_user_id=user_id or 0)
                        _explicit_gate_applied = (_gate_result == "converged")
                        _explicit_probe_failed = (_gate_result == "fail_open")
                    if (not _explicit_gate_applied and not _explicit_probe_failed
                            and _qs.should_gate(
                                runtime_id=runtime_id, pool_tag=pool_tag,
                                pool_agent_type=pool_agent_type)):
                        _probe = _qs.probe_claim_candidates(
                            c, pool_tag=pool_tag or pool_agent_type,
                            repo_key=repo_key or "", user_id=user_id or 0)
                        _qs.apply_structural_gate(
                            c, task_id=task_id, probe=_probe, commit=_rt_db.commit)
                except Exception as _qs_e:
                    # Issue #6147：闸门跳过不得只有裸 WARNING——输出可检索结构化诊断字段，
                    # 便于归因「为何该池任务未走防饿死判定」。
                    log.warning(
                        "enqueue: queue-starved gate skipped "
                        f"task={task_id} repo_key={repo_key or '-'} "
                        f"pool_tag={(pool_tag or pool_agent_type) or '-'} "
                        f"error_type={type(_qs_e).__name__} error={_qs_e}")
    finally:
        if dispatch_lease_key:
            release_lock(dispatch_lease_key)
    from src.domains.runtime.engine.instances import runtime_instance_name
    _inst = runtime_instance_name(runtime_id)
    log.info(f"Task enqueued: {task_id} agent={agent_type} repo={repo_key} issue={issue_id or '-'} skill={skill} runtime={runtime_id}({_inst}) session={agent_session_id}")
    # MR-2：enqueue span 收口（行已写入，trace_context 已存）
    if _task_span is not None:
        try:
            _task_span.end()
        except Exception:
            pass
    # 可观察性埋点：任务入队
    try:
        from src.domains.insight.public import record_task_enqueued
        record_task_enqueued(task_id, event_type or agent_type or "other", runtime_id)
    except Exception:
        pass
    # 事件总线：任务创建
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event("task:enqueued", task_id=task_id,
                               payload={"agent_type": agent_type, "runtime_id": runtime_id,
                                        "repo_key": repo_key, "skill": skill})
    except Exception:
        pass
    return task_id


def claim(runtime_id, expected_task_id=None, expected_event_seq=None, deterministic_only: bool = False) -> dict | None:
    """原子抢单 + 串行槽（见 multi-issue-isolation-design.md §3.3 / concurrency-design.md §2.3）。

    串行粒度（M2）：任务带 issue_session_id → 同 Issue 严格串行（跨 Issue 并行）；
    issue_session_id 为空（旧任务/#0 事件）→ 回退按 agent_session_id 串行（现状语义）。

    引擎池（agent-cluster-design.md §4.2）：本引擎属于某 Agent 池时，除自己的队列外，
    还可领取该池的未定任务（runtime_id=0 + pool_agent_type 匹配，领取后 runtime_id 定为
    本引擎）。affinity_runtime_id 命中本引擎的任务优先（会话亲和，§4.5）。
        deterministic_only=True（Issue #699 Phase 3，local_claimer 确定性认领用）：
    只认领 runtime_id 绑定到本引擎的定向 queued 任务，跳过 legacy 池兜底；
    默认 False，行为与历史完全一致。

    Issue #3927（审查 R5）：claim 的锁口径归因——`lock_owner("claim")` 使
    db_lock 的慢等待/持有指标可按 claim 与 complete/update_task_status 区分，
    灰度前据此确认 17–50s 排队命中的是哪把锁/哪个 owner。
    """
    _s = _svc()
    _SESSION_TOKEN_RENEW_WINDOW = _s._SESSION_TOKEN_RENEW_WINDOW
    _backfill_claim_event_type = _s._backfill_claim_event_type
    _claim_capacity_gate = _s._claim_capacity_gate
    _claim_park_fragment = _s._claim_park_fragment
    _disk_guard_blocks = _s._disk_guard_blocks
    _env_visibility_allows = _s._env_visibility_allows
    _get_task_token = _s._get_task_token
    _log_pool_skip_once = _s._log_pool_skip_once
    _pool_filter_allows_uid = _s._pool_filter_allows_uid
    _queued_baseline_clear_fragment = _s._queued_baseline_clear_fragment
    _rt_db = _s._rt_db
    _runtime_broadcast_enabled = _s._runtime_broadcast_enabled
    _selector_guard_blocks = _s._selector_guard_blocks
    _session_serial_guard_sql = _s._session_serial_guard_sql
    _sync_event_failed = _s._sync_event_failed
    _table_columns = _s._table_columns
    apply_synced_session_token = _s.apply_synced_session_token
    db = _s.db
    db_lock = _s.db_lock
    get_task = _s.get_task
    log = _s.log
    refresh_busy_snapshot = _s.refresh_busy_snapshot
    release_busy_slot = _s.release_busy_slot
    sync_task_session_token = _s.sync_task_session_token
    from src.kernel.lock_instrument import lock_owner
    with lock_owner("claim"), db_lock:
        c = _rt_db.cursor()
        try:
            # Issue #3928：runtime 级熔断 / 后端不可用 → 不参与认领（冷却后半开）。
            try:
                from src.domains.runtime.engine import backend_health as _bh_claim
                if not _bh_claim.claim_allowed(runtime_id, cursor=c):
                    return None
            except Exception as _bhe:
                log.warning(f"claim: backend health gate failed for {runtime_id}: {_bhe}")
            # Issue #6562：env 可见性闸门（复用本连接游标，只对显式 fail 生效）
            try:
                # 显式定向（许可链对号入座）/ 指定事件序号 / 本机确定性认领都算 bound：
                # 只放行其中一种形态会让另外两条链路（事件派发、local_claimer）照旧被隔离 24h。
                _bound = (expected_task_id is not None
                          or expected_event_seq is not None
                          or bool(deterministic_only))
                if not _env_visibility_allows(runtime_id, cursor=c, bound=_bound):
                    return None
            except Exception as _eve:
                log.warning(f"claim: env visibility gate failed for {runtime_id}: {_eve}")
            # Issue #5326：引擎级广播开关（fail-open）。关闭时只认领定向/绑定任务，
            # 池分支（runtime_id=0）一律跳过，定向任务不受影响。显式 bound claim
            # （expected_task_id）是许可链对号入座、不是广播抢单，仍按池骨架匹配
            # （复审 F2：与端点 description/PR 自述「bound/directed 不受影响」一致）。
            _allow_broadcast = _runtime_broadcast_enabled(c, runtime_id)
            # Issue #5978：广播关闭时，除定向任务外还放行「显式圈定集合」任务
            # （pool_explicit=1 且本引擎在 pool_engine_ids 内）。纯广播（explicit=0）
            # 与 #5326 一致，仍不认领。列缺失（未迁移旧库）→ 保持 #5326 现状。
            _has_pool_explicit = "pool_explicit" in _table_columns("agent_tasks")
            if _allow_broadcast:
                _pool_where_claim = "runtime_id=0 AND pool_agent_type != ''"
            elif _has_pool_explicit:
                # Issue #5978 复审 F1：「显式」必须与「集合非空」同时成立。a2a 定向远端
                # 入队（a2a_dispatch 远端分支）只落标记不落池；该任务一旦被 dispatched
                # 超时回收（下方 _pool_fill 会把 runtime_id 归零并回填 pool_tag/
                # pool_agent_type），就是「显式但无集合」——成员校验（_pe_row 为空直接
                # 跳过）对它失效，等于让关闭广播的引擎重新拿到无约束认领面，比 #5326 更宽。
                # 空集合（'' / NULL）一律不认领，回落 #5326 的「回收定向任务无人认领」现状。
                _pool_where_claim = ("runtime_id=0 AND pool_agent_type != '' "
                                     "AND pool_explicit=1 "
                                     "AND COALESCE(pool_engine_ids,'') != ''")
            else:
                _pool_where_claim = ""
            if expected_task_id is not None or _allow_broadcast:
                _pool_match_sql = "(runtime_id=? OR (runtime_id=0 AND pool_agent_type != ''))"
            else:
                _pool_match_sql = "runtime_id=?"
            # ---- 兜底回收（M1：dispatched 超时自动重排，防 worker 丢弃任务死循环）----
            # worker 端 max_concurrent 满时 claim 后可能丢弃任务（不 start 不释放），
            # 导致 dispatched 任务永久卡死、busy_slots 泄漏。这里在每次 claim 前
            # 将超时未 start 的任务回池重排；attempts>=3 直接置 failed。
            try:
                # 回收窗口 600s：SRE 执行 terraform apply 等长命令可达 900s，
                # 期间无事件产出→task_messages 无新增→活跃度检查失败→误回收重跑。
                # 300s 窗口会误杀执行中长任务；600s 窗口让长命令有足够时间完成。
                # worker 端 claim 后 task_start 置 running 可彻底规避；本窗口作为
                # 不依赖 worker 端的兜底（真死任务 10 分钟内恢复重排）。
                _stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
                c.execute(
                    "SELECT id, runtime_id, event_seq, attempts FROM agent_tasks "
                    "WHERE status='dispatched' AND started_at < ? AND started_at IS NOT NULL",
                    (_stale,))
                _stale_rows = c.fetchall()
                _actually_recovered = []
                for _tid, _rid, _seq, _attempts in _stale_rows:
                    # 活跃度检查（2026-08-21 修复）：task_start 失败时 status 留在 dispatched
                    # 但 agent 实际在跑（有 task_messages 产出）。查最近 600s 是否有消息，
                    # 有则跳过回收——agent 活跃说明只是 task_start 回调丢了，不该重跑。
                    # 600s 窗口兼容长命令（terraform apply 可达 900s 无事件产出）。
                    try:
                        _active_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
                        c.execute(
                            "SELECT 1 FROM task_messages WHERE task_id=? AND created_at > ? LIMIT 1",
                            (_tid, _active_cutoff))
                        if c.fetchone():
                            continue  # 最近 60s 有消息，agent 在跑，跳过回收
                    except Exception:
                        pass  # 查询失败不阻塞回收（保守：宁可误回收也不留死任务）
                    _actually_recovered.append((_tid, _rid, _seq))
                    # 杀掉旧进程：recover 重新入队后会有新 worker claim 启动新进程，
                    # 旧进程不杀会继续执行（tf-infra7 出现过 2 个进程同时跑同一 task）
                    try:
                        c.execute("SELECT cwd, runtime_id FROM agent_tasks WHERE id=?", (_tid,))
                        _old = c.fetchone()
                        if _old:
                            _backend = "opencode"
                            try:
                                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (_old[1],))
                                _rn = c.fetchone()
                                if _rn and "hermes" in (_rn[0] or "").lower():
                                    _backend = "hermes"
                                elif _rn and "codearts" in (_rn[0] or "").lower():
                                    _backend = "codearts"
                            except Exception:
                                pass
                            from src.domains.runtime.engine.agent import _kill_stale_engine
                            _kill_stale_engine({"cwd": _old[0], "id": _tid}, _backend)
                    except Exception as _ke:
                        log.warning(f"recover: kill stale engine failed for task {_tid}: {_ke}")
                    # 定向任务（pool_agent_type=''）回收归零 runtime_id 后变无主：
                    # claim 池匹配不命中、定向(runtime_id)也失配 → 永久死任务
                    # （实测 seq#264 issue#4 卡死 71 分钟）。归零时回填 agent_type
                    # 转为池任务，池内任意引擎可再领。
                    _pool_fill = ""
                    try:
                        c.execute("SELECT agent_type FROM agent_tasks WHERE id=?", (_tid,))
                        _row = c.fetchone()
                        if _row and _row[0]:
                            _pool_fill = _row[0]
                    except Exception:
                        pass
                    # 2026-10-20 MySQL attempts 语义修复（与 runtime.py recover-orphans
                    # 同款病根）：原写法 SET attempts=attempts+1 且 CASE 里 attempts+1
                    # —— MySQL 后赋值读新值（等效 +2），SQLite 读旧值，两库分叉导致
                    # 封顶轮数不一致。此处判死后有 SELECT status 复核（1058-1061 行）
                    # 所以事件不会悬空，但语义仍需统一。参数化传 _att 强制一致。
                    _att = (_attempts or 0) + 1
                    _STALE_RECOVER_MAX_ATTEMPTS = 50
                    c.execute(
                        "UPDATE agent_tasks SET attempts=?, "
                        "status=CASE WHEN ? >= ? THEN 'failed' ELSE 'queued' END, "
                        "runtime_id=CASE WHEN ? >= ? THEN runtime_id ELSE 0 END, "
                        "pool_tag=CASE WHEN ? < ? AND pool_tag='' "
                        "THEN ? ELSE pool_tag END, "
                        "pool_agent_type=CASE WHEN ? < ? AND pool_agent_type='' "
                        "THEN ? ELSE pool_agent_type END, "
                        "started_at=NULL, "
                        "result_text=CASE WHEN ? >= ? THEN '回收超限(dispatched 超时 50 次)' ELSE result_text END "
                        "WHERE id=? AND status='dispatched'",
                        (_att,
                         _att, _STALE_RECOVER_MAX_ATTEMPTS,
                         _att, _STALE_RECOVER_MAX_ATTEMPTS,
                         _att, _STALE_RECOVER_MAX_ATTEMPTS, _pool_fill,
                         _att, _STALE_RECOVER_MAX_ATTEMPTS, _pool_fill,
                         _att, _STALE_RECOVER_MAX_ATTEMPTS, _tid))
                    if c.rowcount and _rid:
                        release_busy_slot(_rid, cursor=c)
                    # 回收置 failed（attempts 超限）→ 同步事件终态，避免事件永远 running；
                    # Issue #369：完整回写事件诊断字段（result/exit_code/completed_at）
                    if c.rowcount and _seq:
                        c.execute("SELECT status FROM agent_tasks WHERE id=?", (_tid,))
                        _after = c.fetchone()
                        if _after and _after[0] == "failed":
                            _sync_event_failed(
                                _seq,
                                "回收超限：dispatched 超时回收 50 次仍无有效认领，任务判死")
                if _actually_recovered:
                    log.info(f"recover stale dispatched: {len(_actually_recovered)}/{len(_stale_rows)} tasks "
                             f"({len(_stale_rows) - len(_actually_recovered)} skipped: active messages)")
            except Exception as _e:
                log.warning(f"recover stale dispatched failed: {_e}")

            # Issue #4814：provider 容量闸（云沙箱引擎）——容量满则本轮不认领：不写
            # runtime_id、不增 attempts，任务保持 queued 由池内有容量的引擎认领。
            # 未配置 provider / 计数异常 → fail-open 放行（由执行层流控兜底）。
            # 放在兜底回收之后：容量满不应减少陈旧 dispatched 任务的回收机会。
            if _claim_capacity_gate(c, runtime_id):
                # 本段之前可能已有兜底回收写入 → 显式提交（与既有「无候选」分支同口径）
                _rt_db.commit()
                return None
            # Issue #5400：容量预检停放未到期的任务不参与 FIFO 认领（退避不占认领线程）。
            # bound claim（expected_task_id）是许可链对号入座，不走该过滤。
            _pk_sql, _pk_param = _claim_park_fragment(c)
            if expected_task_id is not None:
                # Issue #520 bound claim：expected 身份在 db_lock 临界区内原子校验。
                # 候选骨架与 FIFO 完全一致（定向 runtime_id / 共享池 / 串行槽 / queued）
                # + expected 精确匹配；未命中 → 无任务，绝不回退 FIFO 领其他任务。
                c.execute(f"""
                    SELECT id FROM agent_tasks
                    WHERE id=? AND event_seq=? AND status='queued'
                      AND {_pool_match_sql}
                      AND {_session_serial_guard_sql('agent_tasks', 'a2')}
                    LIMIT 1
                """, (expected_task_id, expected_event_seq, runtime_id))
                row = c.fetchone()
                if not row:
                    db.commit()
                    return None
                # pool_engine_ids 广播范围守卫：目标任务不含本引擎 → fail-closed（不尝试其他任务）
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (row[0],))
                _pe_row = c.fetchone()
                if _pe_row and _pe_row[0]:
                    try:
                        _allowed = json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            # Issue #1011 UC-C1：uid 池轨等价守卫（uid 在 pool_engine_uids
                            # 名单内 → 放行；ids 镜像缺失/不同步时不误杀 uid 池任务）
                            if _pool_filter_allows_uid(c, row[0], runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            db.commit()
                            return None
                    except Exception:
                        pass
                task_id = row[0]
            else:
                # 确定路由：① 定向任务（runtime_id=?）② 池任务（runtime_id=0 + pool_agent_type，
                # pool_engine_ids 为空或包含本引擎即可领；
                # 回收逻辑会把 dispatched 超时任务归零转池任务，claim 必须兼容，否则永久死任务）
                #
                # 插件模式：广播任务只能走 claim_by_tag（标签匹配），legacy claim 不认领广播任务，
                # 避免标签不匹配的机器通过兜底渠道抢到任务。
                # Issue #5400：容量预检停放未到期的任务不参与认领（退避不占认领线程）。
                c.execute(f"""
                    SELECT id FROM agent_tasks
                    WHERE runtime_id=? AND status='queued'
                      AND {_session_serial_guard_sql('agent_tasks', 'a2')}{_pk_sql}
                    ORDER BY created_at ASC LIMIT 1
                """, (runtime_id, *_pk_param))
                row = c.fetchone()
            if not row:
                _is_plugin = False
                try:
                    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
                    _is_plugin = is_plugin_mode()
                except Exception:
                    pass
                if not _is_plugin and not deterministic_only and _pool_where_claim:
                    c.execute(f"""
                        SELECT id FROM agent_tasks
                        WHERE {_pool_where_claim} AND status='queued'
                          AND {_session_serial_guard_sql('agent_tasks', 'a2')}{_pk_sql}
                        ORDER BY created_at ASC LIMIT 1
                    """, (*_pk_param,))
                    row = c.fetchone()
            if not row:
                _rt_db.commit()
                return None
            task_id = row[0]

            # pool_engine_ids 限定广播范围：非空时只有列表中的引擎能认领
            # 修复（2026-08-29）：原代码 return None 会阻塞队列——与 claim_by_tag 同一 bug。
            # 改为循环跳过不匹配的任务，继续尝试下一个。
            _tried_ids = [task_id]
            _max_tries = 20
            while True:
                if expected_task_id is not None:
                    # Issue #1208 ③：selector 守卫（bound 分支 fail-closed，与 claim_by_tag 对齐；
                    # 否则 expected 定向认领可绕过 selector 圈池）
                    if _selector_guard_blocks(c, task_id, runtime_id):
                        db.commit()
                        return None
                    # Issue #4374 ⑦：磁盘容量守卫（bound fail-closed，不尝试其他任务）
                    if _disk_guard_blocks(c, task_id, runtime_id):
                        db.commit()
                        return None
                    break  # Issue #520 bound claim：目标已原子校验（含 pool_engine_ids 守卫），不进入 FIFO 跳过循环
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (task_id,))
                _pe_row = c.fetchone()
                _skip = False
                # Issue #1208 ③：selector 守卫（同 claim_by_tag，FIFO 跳过不阻塞）
                if _selector_guard_blocks(c, task_id, runtime_id):
                    _skip = True
                # Issue #4374 ⑦：磁盘容量守卫（FIFO 跳过该任务、继续尝试下一个）
                if not _skip and _disk_guard_blocks(c, task_id, runtime_id):
                    _skip = True
                if not _skip and _pe_row and _pe_row[0]:
                    import json as _json
                    try:
                        _allowed = _json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            # Issue #1011 UC-C1：uid 池轨等价守卫（uid 在 pool_engine_uids
                            # 名单内 → 放行，ids 镜像缺失/不同步不误杀 uid 池任务）
                            if _pool_filter_allows_uid(c, task_id, runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            # 兜底：检查 pool_engine_ids 中的引擎是否全部不可达
                            # 不可达 = 离线 / 无对应 tag 能力 / scope 不匹配
                            # 全部不可达时清空 pool_engine_ids，让 task 可被任意引擎认领
                            _task_tag = ""
                            _task_repo = ""
                            _task_uid = 0
                            try:
                                c.execute("SELECT pool_tag, repo_key, user_id FROM agent_tasks WHERE id=?", (task_id,))
                                _trow = c.fetchone()
                                if _trow:
                                    _task_tag = _trow[0] or ""
                                    _task_repo = _trow[1] or ""
                                    _task_uid = _trow[2] or 0
                            except Exception:
                                pass
                            # Issue #1487 改动C：认领侧不再凭单次可达性快照判死——池内全
                            # 不可达时保持 queued，交由 _check_stale_queued_tasks 限时窗口裁决
                            # （Issue #3635：判死前还会先核查同会话串行占槽）。
                            _log_pool_skip_once(task_id, runtime_id, _allowed)
                            _skip = True
                    except Exception:
                        pass
                if not _skip:
                    break

                # 跳过当前，尝试下一个定向任务
                _tried_str = ','.join(["'"+x+"'" for x in _tried_ids])
                c.execute(
                    f"SELECT id FROM agent_tasks "
                    f"WHERE runtime_id=? AND status='queued' "
                    f"AND id NOT IN ({_tried_str}) "
                    f"AND {_session_serial_guard_sql('agent_tasks', 'a2')}{_pk_sql} "
                    f"ORDER BY created_at ASC LIMIT 1",
                    (runtime_id, *_pk_param)
                )
                row = c.fetchone()
                if not row:
                    # 定向任务都试过了，尝试池任务（非插件模式）
                    _is_plugin = False
                    try:
                        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
                        _is_plugin = is_plugin_mode()
                    except Exception:
                        pass
                    if not _is_plugin and not deterministic_only and _pool_where_claim:
                        c.execute(
                            f"SELECT id FROM agent_tasks "
                            f"WHERE {_pool_where_claim} AND status='queued' "
                            f"AND id NOT IN ({_tried_str}) "
                            f"AND {_session_serial_guard_sql('agent_tasks', 'a2')}{_pk_sql} "
                            f"ORDER BY created_at ASC LIMIT 1",
                            (*_pk_param,)
                        )
                        row = c.fetchone()
                    if not row:
                        _rt_db.commit()
                        return None
                task_id = row[0]
                _tried_ids.append(task_id)
                if len(_tried_ids) >= _max_tries:
                    _rt_db.commit()
                    return None
            # Issue #3635：claim→running 清空 900s 硬窗口计时基线，避免旧值存活。
            _qbc_sql, _qbc_param = _queued_baseline_clear_fragment()
            c.execute(
                "UPDATE agent_tasks SET status='running', runtime_id=?, started_at=?"
                + _qbc_sql + " WHERE id=? AND status='queued'",
                (runtime_id, datetime.now(timezone.utc).isoformat()) + _qbc_param + (task_id,))
            claimed = c.rowcount > 0
            if claimed:
                # Issue #6445：新执行代次认领 → 清除本进程内的 tool 进度登记。执行计数
                # 登记在 worker 进程，跨进程/重派的不继承由 checkpoint 的 attempt
                # 代次比对承担，不依赖本处清理。
                try:
                    from src.domains.runtime.engine.checkpoint import clear_tool_progress
                    clear_tool_progress(task_id)
                except Exception as _cte:
                    log.debug(f"claim: clear tool progress skipped for {task_id}: {_cte}")
                # Issue #3928：半开试探占位（冷却结束后的首次认领）
                try:
                    from src.domains.runtime.engine import backend_health as _bh_half2
                    _bh_half2.note_claim_started(c, runtime_id)
                except Exception as _bhe:
                    log.debug(f"claim: half-open mark failed for {runtime_id}: {_bhe}")
                # 方案 D：展示快照重算（真实 active）；决策点已改读 _real_active_count，本段旧对账/递增不再承担正确性。
                refresh_busy_snapshot(runtime_id, cursor=c)
                # 方案 E：真正被引擎认领才把事件置 running（入队时是 pending）
                try:
                    c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                    _evt_seq = c.fetchone()
                except Exception as _ee:
                    log.warning(f"claim: sync event running failed for task {task_id}: {_ee}")
            _rt_db.commit()
        except Exception as e:
            log.warning(f"claim failed: {e}")
            _rt_db.rollback()
            return None
        if not claimed:
            return None

        # 事件置 running：在 claim 事务之外执行（短事务，不与上报/收敛抢同一行锁）
        _ev = locals().get("_evt_seq")
        if _ev and _ev[0]:
            try:
                _rt_db.cursor().execute(
                    "UPDATE events SET status='running', completed_at='' "
                    "WHERE seq=? AND status IN ('pending','running')",
                    (_ev[0],))
                _rt_db.commit()
            except Exception as _ee:
                log.warning(f"claim: sync event running failed for task {task_id}: {_ee}")
                try:
                    _rt_db.rollback()
                except Exception:
                    pass
            try:
                from src.api.event_store import record_dispatch_receipt
                from src.domains.runtime.pipeline.dispatch_closure import (
                    RECEIPT_PICKED, RECEIPT_STARTED)
                record_dispatch_receipt(_ev[0], [RECEIPT_PICKED, RECEIPT_STARTED])
            except Exception as _re:
                log.warning(f"claim: dispatch receipt failed seq={_ev[0]}: {_re}")
        task = _backfill_claim_event_type(get_task(task_id), "claim")
        if task:
            task["status"] = "running"
            # session 引擎守卫（worker 兜底层）：任务带的续接指针若由异构引擎产出（如
            # 入队时广播模式未知引擎，或存量脏指针），claim 已确定实际引擎 → 比对
            # issue_agent_session.session_engine，跨引擎则置空指针（引擎开新会话），
            # 防 hermes resume opencode 会话号静默挂死。引擎名未知 → 放行（fail-safe）。
            try:
                _isid = task.get("issue_session_id") or ""
                _sid = task.get("runtime_session_id") or ""
                if _isid and _sid:
                    _eng_name = ""
                    with db_lock:
                        c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                        _er = c.fetchone()
                        _eng_name = (_er[0] or "") if _er else ""
                    with db_lock:
                        c.execute("SELECT session_engine FROM issue_agent_session WHERE id=?", (_isid,))
                        _sr = c.fetchone()
                    _ptr_engine = (_sr[0] or "") if _sr else ""
                    if _eng_name and _ptr_engine and _ptr_engine != _eng_name:
                        task["runtime_session_id"] = ""
                        _warned = False
                        try:
                            from src.domains.runtime.engine import backend_health as _bh_cross2
                            _warned = _bh_cross2.note_cross_engine(
                                task_id, runtime_id, _eng_name, _ptr_engine)
                        except Exception as _bhe:
                            log.debug(f"claim: cross-engine metric failed: {_bhe}")
                        if not _warned:
                            log.info(f"claim: drop cross-engine session pointer "
                                     f"(ptr={_ptr_engine} engine={_eng_name} task={task_id})")
            except Exception as e:
                log.warning(f"claim session engine guard failed: {e}")
            # 回填事件 runtime 为真实引擎实例名（pool 模式入队显示 pool:<type>，
            # claim 后展示实际执行引擎，见 #44：vod 池 hermes 执行但事件显示 opencode）
            if task.get("event_seq"):
                try:
                    from src.domains.runtime.engine.instances import runtime_instance_name as _rin
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("UPDATE events SET runtime=? WHERE seq=?",
                                  (_rin(runtime_id), task["event_seq"]))
                        _rt_db.commit()
                except Exception as e:
                    log.warning(f"claim backfill event runtime failed: {e}")
        from src.domains.runtime.engine.instances import runtime_instance_name
        log.info(f"claim: runtime_id={runtime_id}({runtime_instance_name(runtime_id)}) task={task_id}")
        # R21.12.1: 路径 A task 排队期间 token 过期窗口——claim 时检查过期标记
        # task 行 token 非空时检查 DB 过期标记（不调 VCS API，只查 DB）
        if task and (task.get("repo_gitcode_token") or ""):
            try:
                _rk = task.get("repo_key") or ""
                if _rk:
                    from src.kernel.token_resolver import TokenResolver
                    from src.domains.mgmt.public import create_provider_from_repo_key
                    _provider = create_provider_from_repo_key(_rk)
                    _resolver = TokenResolver(_provider)
                    # R21.12.6: 只查 DB 过期标记，不调 VCS API
                    for _strategy in _resolver.strategies:
                        if _strategy._fetch(_rk) and _strategy._is_expired(_rk):
                            # R21.12.2: 已过期 → 重新调 get_token → 取不到时不再短路注入空串；
                            # Issue #5248：改走可续签路径（任务 token 解析器兜底），
                            # 拿到有效凭据后再注入，避免 worker 开局即无 token。
                            _fresh_token = _resolver.get_token(_rk)
                            if not _fresh_token:
                                try:
                                    _fresh_token = _get_task_token(task) or ""
                                except Exception as _fte:
                                    log.warning(f"claim: task {task_id} token renew fallback failed: {_fte}")
                            task["repo_gitcode_token"] = _fresh_token
                            if not _fresh_token:
                                log.warning(f"claim: task {task_id} token expired and cannot be renewed → empty token injected")
                            else:
                                log.info(f"claim: task {task_id} token expired, renewed before injection")
                            break
            except Exception as _te:
                log.warning(f"claim: token freshness check failed for task {task_id}: {_te}")
        # P0-1: 路径 D × 远程 worker token 注入
        # 路径 B/D 场景 task 行 repo_gitcode_token 刻意写空（防过期 token 落库）。
        # 本地引擎运行时 _get_task_token 会实时查主控 DB 取 token——但远程 worker
        # 用的是自己的本地 sessions.db（空库），查不到 token → git worktree 全链路断裂。
        # 修复：claim 响应中服务端现取 token 注入 task dict（不落库），worker 拿到的是
        # 新鲜 token，直接用 task["repo_gitcode_token"] 即可，无需查本地 DB。
        if task and not (task.get("repo_gitcode_token") or ""):
            try:
                task["repo_gitcode_token"] = _get_task_token(task)
            except Exception as _te:
                log.warning(f"claim: inject token failed for task {task_id}: {_te}")
        # Issue #5248：claim 时执行期 token 自愈——快照 tk_ 已过期或即将过期 →
        # 主动轮换并回写 env_extra；worker 随后拉 /tasks/{id}/env 即拿到新值。
        # renew_window 内置判定，仍有效且窗口充足时不轮换（不制造无谓轮换）。
        if task:
            try:
                _tk = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
                if _tk:
                    _renew_desc = (f"{_SESSION_TOKEN_RENEW_WINDOW}s"
                                   if _SESSION_TOKEN_RENEW_WINDOW is not None else "disabled")
                    # Issue #6513：轮换会作废旧 token，claim 响应必须带上新值——
                    # get_task 在本同步之前读行，不回填就会把刚吊销的旧 token 发给执行端。
                    apply_synced_session_token(task, _tk)
                    log.info(f"claim: task {task_id} session token fresh "
                             f"(renewed if expiring within {_renew_desc})")
            except Exception as _tke:
                log.warning(f"claim: session token renew failed for task {task_id}: {_tke}")
        # 可观察性埋点：任务被 claim/dispatched
        try:
            from src.domains.insight.public import record_task_dispatched
            if task:
                _queue_wait = -1
                if task.get("created_at"):
                    try:
                        _created = datetime.fromisoformat(task["created_at"])
                        _queue_wait = (datetime.now(timezone.utc) - _created).total_seconds()
                    except Exception:
                        pass
                record_task_dispatched(task_id, task.get("event_type") or task.get("agent_type") or "other",
                                       runtime_id, _queue_wait)
        except Exception:
            pass
        return task


def claim_by_tag(tag: str, runtime_id: int, expected_task_id=None, expected_event_seq=None,
                 allow_queue: bool = False) -> dict | None:
    """按标签认领任务 + scope 隔离（event-dispatch-redesign-v2.md §2.4）

    scope=global → 可认领所有仓库的 queued 任务
    scope=repo   → 只认领 owner_id 对应仓库的 queued 任务
    scope=user   → 只认领该用户创建的任务

    Issue #4360：``allow_queue=True``（默认关）额外纳入绑定本机的 takeover
    placeholder（当前 stage queued 节点），并在认领前校验 stage/窗口/单通道；
    默认 False 时 placeholder 对 claim_by_tag 不可见（SQL 显式排除）。

    Issue #3927（审查 R5）：同 claim，lock_owner 归因 db_lock 慢等待的持有方。
    """
    _s = _svc()
    _CLAIM_CANDIDATE_LIMIT = _s._CLAIM_CANDIDATE_LIMIT
    _backfill_claim_event_type = _s._backfill_claim_event_type
    _claim_by_tag_plan = _s._claim_by_tag_plan
    _claim_candidate_sql = _s._claim_candidate_sql
    _claim_capacity_gate = _s._claim_capacity_gate
    _claim_engine_healthy = _s._claim_engine_healthy
    _claim_priority_gate = _s._claim_priority_gate
    _claim_reject_reason = _s._claim_reject_reason
    _disk_guard_blocks = _s._disk_guard_blocks
    _get_task_token = _s._get_task_token
    _has_verified_executor = _s._has_verified_executor
    _log_claim_reject_throttled = _s._log_claim_reject_throttled
    _log_pool_skip_once = _s._log_pool_skip_once
    _note_claim_gate_open = _s._note_claim_gate_open
    _pool_filter_allows_uid = _s._pool_filter_allows_uid
    _queued_baseline_clear_fragment = _s._queued_baseline_clear_fragment
    _real_active_count = _s._real_active_count
    _rt_db = _s._rt_db
    _selector_guard_blocks = _s._selector_guard_blocks
    _session_serial_holder = _s._session_serial_holder
    _takeover_placeholder_gate = _s._takeover_placeholder_gate
    db_lock = _s.db_lock
    get_task = _s.get_task
    log = _s.log
    from src.kernel.lock_instrument import lock_owner
    from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE

    # ==== 锁外阶段（2026-11-30）====
    # 能力/scope 解析、候选枚举、placeholder stage 预热全部在 db_lock 之外完成：
    # 原实现把「20 次候选重查询（每次 3.3~4.4s）+ GSB 跨节点 hop」都压在锁内，
    # 一次认领持锁 8~27s，同进程 heartbeat/上报全排死（db_lock waiting 77/84）。
    _plan = _claim_by_tag_plan(tag, runtime_id, allow_queue, expected_task_id)
    if _plan is None:
        return None
    scope = _plan["scope"]
    owner_id = _plan["owner_id"]
    owner_name = _plan["owner_name"]
    # 旧库/测试独立 schema 可能没有 event_type 列：缺列时无从排除，保持原 SQL。
    _has_event_type = _plan["has_event_type"]
    _candidate_ids = _plan["candidates"]
    # Issue #5326：引擎级广播开关（fail-open，已在 _claim_by_tag_plan 的锁外游标内读到）。
    # 关闭后不认领纯广播池任务；显式 bound claim（expected_task_id）是许可链对号入座，
    # 不属于广播抢单 → 不受开关影响（复审 F2：与端点 description/PR 自述一致）。
    # Issue #5978：显式圈定集合任务（pool_explicit=1）不受开关限制——候选枚举已按
    # explicit_only 收窄，锁内仍逐任务校验「本引擎 ∈ pool_engine_ids」。列缺失的旧库
    # 无法区分显式/广播 → 保持 #5326 的整段跳过语义。
    if (expected_task_id is None and not _plan.get("broadcast_enabled", True)
            and not _plan.get("explicit_only")):
        log.info(f"claim_by_tag: engine {runtime_id} broadcast disabled, skip pool claim")
        return None
    _ph_guard_t = "" if (allow_queue or not _has_event_type) else (
        f" AND COALESCE(t.event_type,'') <> '{PLACEHOLDER_EVENT_TYPE}'")
    _ph_guard = "" if (allow_queue or not _has_event_type) else (
        f" AND COALESCE(event_type,'') <> '{PLACEHOLDER_EVENT_TYPE}'")

    # 无候选 → 锁外直接返回（空队列轮询不进 db_lock、也不做健康判定）。
    if expected_task_id is None and not _candidate_ids:
        return None

    # 健康闸与角色集都在锁外完成（临界区只保留单行校验 + 原子 UPDATE）。
    if not _claim_engine_healthy(runtime_id):
        try:
            from src.domains.runtime.engine.instances import runtime_instance_name as _rin_h
            _eng_disp = _rin_h(runtime_id)
        except Exception:  # noqa: BLE001 - 仅用于日志展示名，取不到就退回 numeric id
            _eng_disp = runtime_id
        log.info(f"claim_by_tag: engine {runtime_id}({_eng_disp}) unhealthy "
                 f"(low score/consecutive failures), skip claiming")
        return None

    # Flow 架构适配：已移除老版固定流水线角色硬守卫（VOD/Issue/Coding/QA/SRE），
    # 引擎认领按显式绑定 / selector(engine:/scope:) / scope 隔离 / 健康闸门判定。

    with lock_owner("claim_by_tag"), db_lock:
        c = _rt_db.cursor()
        try:
            # Issue #3928：runtime 级熔断 / 后端不可用 → 不参与认领（冷却后半开）。
            _cooldown_gate_passed = False
            try:
                from src.domains.runtime.engine import backend_health as _bh_tag
                if not _bh_tag.claim_allowed(runtime_id, cursor=c):
                    return None
                _cooldown_gate_passed = True
            except Exception as _bhe:
                log.warning(f"claim_by_tag: backend health gate failed for {runtime_id}: {_bhe}")
            # 1. 标签能力/scope 已在锁外解析（见 _claim_by_tag_plan），此处不再查。

            # 幽灵引擎闸门（2026-11-06，event seq=9491 事故）：
            # 本机 CLI 探测注册出来的引擎（worker_version 为空）在探活通过之前没有执行器，
            # 一旦参与认领，任务会零输出地挂在 running 上，被 recover-orphans 反复回炉，
            # attempts 封顶后整条事件被判死（"possible self-restart loop"）。
            # 只允许「探活 ok」或「带 worker_version 的真实执行器」认领。
            # 列探测分两步做：老库/SQLite 测试 schema 可能还没有 worker_version 列，
            # 缺列时按"未知执行器"处理（只挡 pending/failed），不让整条 claim 失败。
            # 2026-12-01 db_lock 排队事故：原来对同一个 agent_runtimes 行连发 4 条单行
            # SELECT（probe/backend_status/worker_version/max_concurrent），每条都是一次
            # 锁内往返；现在优先合成一条读回全部字段。旧库/测试替身缺列时退回窄查询
            # （绝不因为缺一列就把整条闸门判成「不可信执行器」）。
            _probe_status = ""
            _cred_id, _installed, _healthy = 0, False, False
            _backend_status, _worker_version, _max_concurrent = "", "", None
            try:
                c.execute(
                    "SELECT probe_status, credential_id, installed, healthy, "
                    "COALESCE(backend_status,''), worker_version, max_concurrent "
                    "FROM agent_runtimes WHERE id=?", (runtime_id,))
                _pv = c.fetchone()
            except Exception:
                _pv = None
                try:
                    c.execute("SELECT probe_status, credential_id, installed, healthy "
                              "FROM agent_runtimes WHERE id=?", (runtime_id,))
                    _pv = c.fetchone()
                except Exception:
                    _pv = None
            if _pv:
                _probe_status = _pv[0] or ""
                _cred_id = _pv[1] or 0
                _installed = bool(_pv[2])
                _healthy = bool(_pv[3])
                _backend_status = (_pv[4] or "") if len(_pv) > 4 else ""
                _worker_version = (_pv[5] or "") if len(_pv) > 5 else ""
                _max_concurrent = _pv[6] if len(_pv) > 6 else None
            if not _has_verified_executor(_probe_status, _worker_version,
                                          credential_id=_cred_id,
                                          installed=_installed, healthy=_healthy,
                                          backend_status=_backend_status,
                                          cooldown_gate_passed=_cooldown_gate_passed):
                # Issue #4219：拒绝原因归一枚举 + 每 (runtime, reason) 每窗口 1 条 WARNING
                # （现场逐候选刷屏 3.9 条/秒）；计数进 grape_claim_rejected_total。
                _reject_reason = _claim_reject_reason(
                    _probe_status, _cred_id, _installed, _healthy,
                    _backend_status, _cooldown_gate_passed)
                try:
                    from src.kernel.claim_metrics import record_rejected as _rec_rej
                    _rec_rej(runtime_id, _reject_reason)
                except Exception:
                    pass
                _log_claim_reject_throttled(
                    runtime_id, _reject_reason,
                    detail=(f", credential_id={_cred_id}, installed={'y' if _installed else 'n'}"
                            f", healthy={'y' if _healthy else 'n'}"))
                return None
            # Issue #4219：闸门放行——清限流状态、降级放行计数、历史抑制补恢复 INFO
            try:
                _note_claim_gate_open(runtime_id, _probe_status)
            except Exception:
                pass

            # 2. 引擎级并发槽检查（方案一：标签只做路由，并发纯引擎级）
            # 废弃 engine_capabilities.max_concurrent，统一走 agent_runtimes.max_concurrent
            # 方案 D（2026-10-18）：满载判定以真实 running/dispatched COUNT 为事实源（covering 索引），
            # 不再读 busy_slots 列——busy_slots 仅为展示快照，僵尸残留不阻塞认领。
            if _max_concurrent is None:
                # 老库/测试替身缺列回退：单独取一次 max_concurrent（原口径）
                _mc_row = c.execute(
                    "SELECT max_concurrent FROM agent_runtimes WHERE id=?",
                    (runtime_id,)).fetchone()
                _max_concurrent = _mc_row[0] if _mc_row else None
            # 2026-12-01 db_lock 排队事故：真实 active 只算这一次；认领成功后 busy_slots
            # 快照直接写 _active_before+1（同一临界区同一事务，中间不可能插入别的写）。
            _active_before = _real_active_count(c, runtime_id)
            if _max_concurrent and _active_before >= int(_max_concurrent):
                return None  # 引擎已满载（真实 active >= max_concurrent）

            # Issue #4814：provider 容量闸（云沙箱引擎，与 claim() 同口径）。容量满 →
            # 本轮不认领，任务停留 queued 且 runtime_id 保持 0，由池内其它引擎认领；
            # 拒绝原因并进 claim_metrics（reason=sandbox_capacity）+ 每窗口 1 条 WARNING。
            if _claim_capacity_gate(c, runtime_id):
                # Issue #5400：闸内可能写了长排队告警幂等标记 → 显式提交，避免随
                # 早退丢失（与 claim() 容量闸分支同口径）。
                _rt_db.commit()
                return None

            # 3. 候选解析（2026-11-30：枚举已在锁外完成，锁内只做身份/守卫/原子 UPDATE）
            #    bound claim（expected_task_id）仍在锁内按 expected 身份 + 串行槽原子校验；
            #    未命中 → 无任务，绝不回退 FIFO。
            _candidate_ids = _plan["candidates"]
            if expected_task_id is not None:
                # Issue #520 bound claim（tag 版）：expected 身份 + 原有 tag/scope/串行槽
                # 条件在同一 db_lock 临界区原子校验（与 FIFO 同源 SQL，仅在 WHERE 尾部
                # 追加 expected 精确匹配）；未命中 → 无任务，绝不回退 FIFO。
                sql, params = _claim_candidate_sql(
                    tag, scope, owner_id, owner_name, c, _ph_guard_t, _ph_guard, 1,
                    uid_hint=_plan.get("uid") or 0, repos=_plan.get("repos") or ())
                c.execute(
                    sql.replace(" ORDER BY", " AND id=? AND event_seq=? ORDER BY"),
                    tuple(list(params) + [expected_task_id, expected_event_seq]))
                task_row = c.fetchone()
                if not task_row:
                    return None
                task_id = task_row[0]
                # pool_engine_ids 广播范围守卫：目标不含本引擎 → fail-closed（不尝试其他任务）
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (task_id,))
                _pe_row = c.fetchone()
                if _pe_row and _pe_row[0]:
                    try:
                        _allowed = json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            # Issue #1011 UC-C1：uid 池轨等价守卫（同 claim 处）
                            if _pool_filter_allows_uid(c, task_id, runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            return None
                    except Exception:
                        pass
                _candidate_ids = [task_id]
            elif not _candidate_ids:
                return None  # 本轮没有可认领候选（枚举已在锁外完成）

            # pool_engine_ids 限定广播范围：非空时只有列表中的引擎能认领
            # 修复（2026-08-29）：原代码 return None 会阻塞队列——队首任务如果不匹配，
            # 后面的任务永远不会被尝试。改为循环跳过不匹配的任务，继续尝试下一个。
            # pool_engine_ids 是 JSON 数组如 "[76]"，SQL 难以直接过滤，
            # 这里用 Python 循环 LIMIT N 逐个检查。
            # 角色集 _engine_roles 与健康闸已在锁外阶段完成，锁内只做单行校验 + 原子 UPDATE。
            # 4. 逐个候选校验 + 原子认领（候选已在锁外枚举好，锁内全是单行索引读/写）
            _is_bound = expected_task_id is not None
            claimed = False
            _evt_seq = None
            for task_id in _candidate_ids[:_CLAIM_CANDIDATE_LIMIT]:
                _skip = False
                if _is_bound:
                    # Issue #1208 ③：selector 守卫（bound fail-closed，不尝试其他任务）
                    if _selector_guard_blocks(c, task_id, runtime_id):
                        return None
                    # Issue #4360：bound claim 同样受 placeholder stage/窗口/单通道校验。
                    _ph_ok, _ph_why = _takeover_placeholder_gate(c, task_id, allow_queue)
                    if not _ph_ok:
                        log.info(f"claim_by_tag: bound placeholder {task_id} not claimable "
                                 f"({_ph_why}), reject")
                        return None
                    # Issue #4374 ⑦：磁盘容量守卫（bound fail-closed，不尝试其他任务）
                    if _disk_guard_blocks(c, task_id, runtime_id):
                        return None
                    # 校验通过 → 不跳过，落到下方原子 UPDATE（bound 不走 FIFO 跳段守卫）
                if not _is_bound:
                    c.execute("SELECT pool_engine_ids, pool_tag FROM agent_tasks WHERE id=?", (task_id,))
                    _pe_row = c.fetchone()
                    # Issue #1208 ③：selector 守卫（不匹配跳过该任务继续尝试下一个，不阻塞队列）
                    if not _skip and _selector_guard_blocks(c, task_id, runtime_id):
                        _skip = True
                    # Issue #4374 ⑦：磁盘容量守卫（层级在 selector③ 之后、名单④ 之前；
                    # FIFO 跳过该任务继续尝试下一个，不阻塞队列）
                    if not _skip and _disk_guard_blocks(c, task_id, runtime_id):
                        _skip = True
                    if _pe_row and _pe_row[0]:
                        import json as _json
                        try:
                            _allowed = _json.loads(_pe_row[0])
                            if _allowed and runtime_id not in _allowed:
                                # Issue #1011 UC-C1：uid 池轨等价守卫（同 claim 处）
                                if _pool_filter_allows_uid(c, task_id, runtime_id):
                                    _allowed = None
                            if _allowed and runtime_id not in _allowed:
                                # 兜底：检查 pool_engine_ids 中的引擎是否全部不可达
                                # 不可达 = 离线 / 无对应 tag 能力 / scope 不匹配
                                # 全部不可达时清空 pool_engine_ids，让 task 可被任意引擎认领
                                _task_tag = ""
                                _task_repo = ""
                                _task_uid = 0
                                try:
                                    c.execute("SELECT pool_tag, repo_key, user_id FROM agent_tasks WHERE id=?", (task_id,))
                                    _trow = c.fetchone()
                                    if _trow:
                                        _task_tag = _trow[0] or ""
                                        _task_repo = _trow[1] or ""
                                        _task_uid = _trow[2] or 0
                                except Exception:
                                    pass
                                # Issue #1487 改动C：claim_by_tag 不再凭单次可达性快照判死——
                                # 池内全不可达时保持 queued，交由 _check_stale_queued_tasks 限时窗口裁决。
                                _log_pool_skip_once(task_id, runtime_id, _allowed)
                                _skip = True
                        except Exception:
                            pass
                    if not _skip:
                        # Issue #4360：placeholder 接管校验（stage/窗口/单通道）。
                        # 仅 allow_queue=True 时会命中；非 placeholder 恒放行。
                        _ph_ok, _ph_why = _takeover_placeholder_gate(c, task_id, allow_queue)
                        if not _ph_ok:
                            log.info(f"claim_by_tag: placeholder {task_id} not claimable "
                                     f"({_ph_why}), skip")
                            _skip = True
                    if not _skip:
                        # === 优先级闸（Issue #3564，守卫链末尾 / FIFO 跳过段之前）===
                        # 池内存在更高优先级且当前可接取（可达+未满载）的引擎 → 跳过本任务，
                        # 继续尝试下一个；未配置 engine_priorities 的任务直接放行（旧行为）。
                        # 判定与认领同处 db_lock 临界区，认领仍是下方原子 UPDATE。
                        _prio_skip, _prio_log = _claim_priority_gate(c, task_id, runtime_id)
                        if _prio_log:
                            log.info(_prio_log)
                        if _prio_skip:
                            _skip = True
                if _skip:
                    continue  # 跳过当前候选，尝试下一个（候选已在锁外枚举好）

                # 锁内精检：枚举发生在 db_lock 之外，这里用 _session_serial_holder
                # 复核同会话串行槽（与 _check_stale_queued_tasks 判死核查同一把尺子），
                # 防止同一进程两个并发 claim 各认领同一 session 的两行。
                # 返回 ""=空闲；任务 id=被占；None=查询异常 → 一律 skip（fail-closed）。
                _holder = _session_serial_holder(c, task_id)
                if _holder is None or _holder:
                    log.debug(f"claim_by_tag: task {task_id} blocked by same-session "
                              f"holder {_holder}, skip")
                    continue

                # 标记 running（原 dispatched：worker 认领即开始执行，UI 长时间显示 dispatched
                # 是因为 worker 侧 task_start 回调丢失/批量消息延迟，靠 auto-fix 兜底才转 running。
                # 认领即 running 语义更准确，防 UI 卡 dispatched 窗口）
                # Issue #3635：claim→running 清空 900s 硬窗口计时基线，避免旧值存活。
                _qbc_sql, _qbc_param = _queued_baseline_clear_fragment()
                # QA CS7-10 整改（2026-12-05）：认领 UPDATE 补停放守卫——候选在锁外
                # 枚举，枚举后 requeue_task 仍可能把该行写入停放期；锁内原子
                # UPDATE 不带停放条件会照常认领，突破「停放期内不可认领」的退避
                # 保证（列缺失时片段为空，旧库行为不变）。
                from src.domains.runtime.engine.sandbox_queue import claim_park_filter as _cpf
                _qpk_sql, _qpk_param = _cpf(c, alias="", now_iso="")
                c.execute(
                    "UPDATE agent_tasks SET status='running', runtime_id=?, started_at=?"
                    + _qbc_sql + " WHERE id=? AND status='queued'" + _qpk_sql,
                    (runtime_id, datetime.now(timezone.utc).isoformat()) + _qbc_param
                    + (task_id,) + tuple(_qpk_param)
                )
                claimed = c.rowcount > 0
                if claimed:
                    # Issue #3928：冷却结束后的首次认领 = 半开试探占位（同一 runtime 仅一次）
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_half
                        _bh_half.note_claim_started(c, runtime_id)
                    except Exception as _bhe:
                        log.debug(f"claim_by_tag: half-open mark failed for {runtime_id}: {_bhe}")
                    # 方案 D：busy_slots 降级为展示快照，这里重算为真实 active 数（决策已用 _real_active_count）
                    # 2026-12-01 db_lock 排队事故：刚认领的这行必占一个槽，真实 active
                    # = 认领前计数 + 1；直接写快照，省掉锁内第二次 COUNT 往返。
                    try:
                        c.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?",
                                  (_active_before + 1, runtime_id))
                    except Exception as _bs_e:  # noqa: BLE001 - 快照刷新失败不影响认领
                        log.debug(f"claim_by_tag: busy snapshot refresh failed for {runtime_id}: {_bs_e}")
                    # 方案 E：真正被引擎认领才把事件置 running（入队时是 pending）
                    try:
                        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                        _evt_seq = c.fetchone()
                    except Exception as _ee:
                        log.warning(f"claim_by_tag: sync event running failed for task {task_id}: {_ee}")
                    break  # 认领成功，结束候选遍历
            _rt_db.commit()
        except Exception as e:
            log.warning(f"claim_by_tag failed: {e}")
            _rt_db.rollback()
            return None
    if not claimed:
        return None

    # 事件置 running：在 claim 事务之外执行（短事务，不与上报/收敛抢同一行锁）
    _ev = locals().get("_evt_seq")
    if _ev and _ev[0]:
        try:
            _rt_db.cursor().execute(
                "UPDATE events SET status='running', completed_at='' "
                "WHERE seq=? AND status IN ('pending','running')",
                (_ev[0],))
            _rt_db.commit()
        except Exception as _ee:
            log.warning(f"claim_by_tag: sync event running failed for task {task_id}: {_ee}")
            try:
                _rt_db.rollback()
            except Exception:
                pass
        try:
            from src.api.event_store import record_dispatch_receipt
            from src.domains.runtime.pipeline.dispatch_closure import (
                RECEIPT_PICKED, RECEIPT_STARTED)
            record_dispatch_receipt(_ev[0], [RECEIPT_PICKED, RECEIPT_STARTED])
        except Exception as _re:
            log.warning(f"claim_by_tag: dispatch receipt failed seq={_ev[0]}: {_re}")
    task = _backfill_claim_event_type(get_task(task_id), "claim_by_tag")
    if task:
        task["status"] = "running"
        # session 引擎守卫（worker 兜底层，与 claim() 同款）：广播任务 claim 时才确定
        # 实际引擎 → 比对 issue_agent_session.session_engine，跨引擎置空指针（引擎开新
        # 会话），防 hermes resume opencode 会话号静默挂死。引擎未知 → 放行（fail-safe）。
        try:
            _isid = task.get("issue_session_id") or ""
            _sid = task.get("runtime_session_id") or ""
            if _isid and _sid:
                _eng_name = ""
                with db_lock:
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                    _er = c.fetchone()
                    _eng_name = (_er[0] or "") if _er else ""
                with db_lock:
                    c.execute("SELECT session_engine FROM issue_agent_session WHERE id=?", (_isid,))
                    _sr = c.fetchone()
                _ptr_engine = (_sr[0] or "") if _sr else ""
                if _eng_name and _ptr_engine and _ptr_engine != _eng_name:
                    task["runtime_session_id"] = ""
                    _warned = False
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_cross
                        _warned = _bh_cross.note_cross_engine(
                            task_id, runtime_id, _eng_name, _ptr_engine)
                    except Exception as _bhe:
                        log.debug(f"claim_by_tag: cross-engine metric failed: {_bhe}")
                    if not _warned:
                        log.info(f"claim_by_tag: drop cross-engine session pointer "
                                 f"(ptr={_ptr_engine} engine={_eng_name} task={task_id})")
        except Exception as e:
            log.warning(f"claim_by_tag session engine guard failed: {e}")
        # 回填事件 runtime
        if task.get("event_seq"):
            try:
                from src.domains.runtime.engine.instances import runtime_instance_name as _rin
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("UPDATE events SET runtime=? WHERE seq=?", (_rin(runtime_id), task["event_seq"]))
                    _rt_db.commit()
            except Exception:
                pass
    from src.domains.runtime.engine.instances import runtime_instance_name
    log.info(f"claim_by_tag: tag={tag} runtime={runtime_id}({runtime_instance_name(runtime_id)}) task={task_id}")
    # Issue #372 §29: 路径 D × 远程 worker token 注入（与 claim() L1284-1286 一致）
    # 路径 B/D 场景 task 行 repo_gitcode_token 刻意写空（防过期 token 落库）。
    # 远程 worker 用本地空库查不到 token → git clone/push 失败。
    # 修复：claim_by_tag 返回前服务端现取 token 注入 task dict（不落库）。
    if task and not (task.get("repo_gitcode_token") or ""):
        try:
            task["repo_gitcode_token"] = _get_task_token(task)
        except Exception as _te:
            log.warning(f"claim_by_tag: inject token failed for task {task_id}: {_te}")
    return task

