"""Prompt 构建：角色定义、事件 prompt、飞书 prompt"""

import json, os, re, sys, threading, time, urllib.error, urllib.request

from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
# 能力端口：kernel 不 import src.domains，域实现在装配层 src/api/contracts_wiring.py 绑定。
from src.kernel.ports import engines as _engines
from src.kernel.ports import tokens as _tokens
from src.kernel.ports import vcs_cards as _vcs_cards
from src.kernel import business_api_probe_metrics as _probe_metrics
from src.kernel.log_dedupe import WindowDeduper

def _local_port() -> str:
    """本机服务端口。

    优先级（2026-11-07 Windows 实证：uvicorn --port 8080 而 env 未设 GRAPE_PORT
    时，GRAPE_SERVER_URL 落 3000 → 任务内 `grape` CLI 全部 502）：
      1. GRAPE_PORT env（与 config.py / db.py 统一，Issue #372 §24）
      2. GRAPE_MAIN_PORT env（向后兼容已设此变量的部署）
      3. 本进程 argv 的 --port（uvicorn 直跑时自动发现——服务自己知道自己端口，
         不应要求部署方重复声明）
      4. 3000（兼容老 devops-bot）
    """
    port = os.environ.get("GRAPE_PORT") or os.environ.get("GRAPE_MAIN_PORT")
    if port:
        return port
    try:
        argv = sys.argv
        for i, a in enumerate(argv):
            if a == "--port" and i + 1 < len(argv):
                return argv[i + 1]

            if a.startswith("--port="):
                return a.split("=", 1)[1]
    except Exception:
        pass
    return "3000"

def _vcs_module(repo_key: str):
    """repo_key → provider 模块（能力位/常量载体；未在册返回 None）。"""
    try:
        from src.kernel.repo_key import parse_repo_key
        return _vcs_cards.module_for(parse_repo_key(repo_key or "")[0])
    except Exception:
        return None

def _vcs_api_base(repo_key: str) -> str:
    """返回 VCS API 基础 URL（卡派生；无卡回退存量二分默认）。"""
    card = _vcs_card(repo_key)
    if card is not None:
        return card.api_base
    mod = _vcs_module(repo_key)
    return str(getattr(mod, "API_BASE", "") or "")


def _vcs_name(repo_key: str) -> str:
    """返回 VCS 平台名称（卡派生）。"""
    card = _vcs_card(repo_key)
    if card is not None:
        return card.name
    from src.kernel.repo_key import parse_repo_key
    return parse_repo_key(repo_key or "")[0] or ""

def _runtime_is_local(runtime_id: int = 0) -> bool | None:
    """判断 runtime 是否本机直连/本机 worker。

    判定本地：credential_id == 0（本机直连引擎）或 credential.last_ip == 127.0.0.1
    （本机 worker）。查询异常返回 None（未知），由调用方保留改造前的 localhost
    异常回退语义；未知不等于「非本地」。
    """
    if not runtime_id or runtime_id <= 0:
        return False
    try:
        row = _engines.runtime_locality(runtime_id)
        if not row:
            return False
        cid = row[0] or 0
        if cid == 0:
            return True
        # 检查是否本机 worker（last_ip == 127.0.0.1）
        return bool((row[1] or "").startswith("127."))
    except Exception:
        return None

def _resolve_server_url(runtime_id: int = 0) -> str:
    """返回 worker runtime / A2A 回连基址（RUNTIME_SERVER_URL、task.server_url 用）。

    本地引擎走 localhost 直连，避免 NAT 回环不通
    （服务端无法通过自己的公网 IP 访问自己）；
    远程 worker 走 worker 回连地址（Issue #471 E1：worker_connect_url，
    未配置回退 server_base_url）。

    判定本地：credential_id == 0（本机直连引擎）或 credential.last_ip == 127.0.0.1（本机 worker）。
    """
    try:
        public_url = _tokens.get_worker_connect_url()
        local = _runtime_is_local(runtime_id)
        if local is None:
            # DB 查询异常：保留改造前「异常回退 localhost」语义（Issue #372 §15.5）。
            raise RuntimeError("runtime locality lookup failed")
        if local:
            return f"http://127.0.0.1:{_local_port()}"

        return public_url
    except Exception:
        pass
    # Issue #372 §15.5: 异常 fallback 用 _local_port()，非硬编码 8080
    return f"http://localhost:{_local_port()}"

def _resolve_business_server_url(runtime_id: int = 0) -> str:
    """返回主控业务 API 基址（任务内 grape 业务命令用，GRAPE_SERVER_URL）。

    Issue #1577：任务派发 env 语义拆分——`GRAPE_SERVER_URL` 承载业务 API 基址
    （issues / git-repo 等全量 261 端点），worker runtime / A2A 回连基址改由
    `RUNTIME_SERVER_URL`（见 `_resolve_server_url`）独立承载。

    Issue #3766 / #6023：业务 API 注入前统一走校验+候选链——不再对「显式配置
    `task_business_api_url` / 远程 runtime」跳过探测（它们同样可能被网关转到
    admin 前端）。默认按候选链 `task_business_api_url` → 本机业务端口 →
    `server_base_url` 逐个做业务 API 可达性探测（`/api/health` 2xx 即短路 →
    `/api/issues/mine` 兜底，默认链路不依赖 `/openapi.json`），返回首个通过者；
    全部候选均不可用时返回空基址（`degraded`），由 `resolve_task_server_env` 注入空
    `GRAPE_SERVER_URL` 让下游 fail-closed，不再回退到被拒候选（Issue #6700）。失败
    日志按基址 60s 窗口去重，首次失败/升级/归因跃迁为 ERROR，其余 WARNING；
    `GRAPE_BUSINESS_API_GUARD=strict` 时直接阻断注入；`=off` 保留 Issue #1731 旧语义
    （显式配置最高优先且不探测、远程直接用对外基址）。求值异常时仍先探测本机业务
    端口再兜底。
    """
    url, _source = _resolve_business_base(runtime_id)
    return url


def _apply_server_url_placeholders(text: str, runtime_id: int = 0) -> str:
    """把 prompt 里的服务基址占位符替换成对应语义的地址（Issue #1577 / 架构审查 M3）。

    - `{{SERVER_URL}}`：业务 API 基址（与 help/api 全局约定一致，同 GRAPE_SERVER_URL）
    - `{{RUNTIME_SERVER_URL}}`：worker runtime / A2A 回连基址

    先替换长占位符：`{{SERVER_URL}}` 是 `{{RUNTIME_SERVER_URL}}` 的子串。
    """
    return (text.replace("{{RUNTIME_SERVER_URL}}", _resolve_server_url(runtime_id))
                .replace("{{SERVER_URL}}", _resolve_business_server_url(runtime_id)))

def resolve_task_server_env(runtime_id: int = 0) -> dict:
    """返回任务 env 的两项服务基址（事件/重派/对话入队共用，防漏注入）。

    - `GRAPE_SERVER_URL`：主控业务 API 基址
    - `RUNTIME_SERVER_URL`：worker runtime / A2A 回连基址

    Issue #1731：注入结果写审计日志（最终地址 + 命中来源分支，不含 token），
    便于运维定位基址错配。来源由 `_resolve_business_base` 显式返回，不再依赖
    线程内隐式通道。
    """
    business_url, business_source = _resolve_business_base(runtime_id)
    runtime_url = _resolve_server_url(runtime_id)
    env = {
        "GRAPE_SERVER_URL": business_url,
        "RUNTIME_SERVER_URL": runtime_url,
    }
    # Issue #6700：显式 degraded 标记随 env 下传，执行侧据此区分「缺失」与「已判定不可用」。
    if business_source == "degraded":
        env[SERVER_URL_DEGRADED_ENV] = "1"
    else:
        env.pop(SERVER_URL_DEGRADED_ENV, None)
    # Issue #1858：三面基址复用已解析的业务/回连基址，避免重复探测。
    env.update(_build_service_base_env(business_url, business_source, runtime_url))
    _log_safe(
        "info",
        "task server env resolved: "
        f"GRAPE_SERVER_URL={_redact_url(business_url)} "
        f"(source={business_source}); "
        f"RUNTIME_SERVER_URL={_redact_url(runtime_url)}")
    _log_safe(
        "info",
        "task service base env resolved: "
        f"GRAPE_VCS_BASE_URL={_redact_url(env['GRAPE_VCS_BASE_URL'])}; "
        f"GRAPE_ISSUE_BASE_URL={_redact_url(env['GRAPE_ISSUE_BASE_URL'])}; "
        f"GRAPE_A2A_BASE_URL={_redact_url(env['GRAPE_A2A_BASE_URL'])}; "
        f"sources={env['GRAPE_BASE_URL_SOURCES']}")
    return env

# Issue #4507：任务执行环境业务 API 基址缺失的错误码（任务侧 fail-closed 判据）。
SERVER_URL_MISSING_CODE = "server_url_missing"
# Issue #6700：业务 API 候选全部探测失败（已判定不可用，非配置缺失）。
SERVER_URL_DEGRADED_CODE = "server_url_degraded"
# Issue #6700：派发注入的显式 degraded 标记，让执行侧区分「缺失可补齐」与
# 「已探测判定不可用，禁止用任何 fallback 静默回填」。
SERVER_URL_DEGRADED_ENV = "GRAPE_SERVER_URL_DEGRADED"

def is_task_business_base_degraded(env: dict) -> bool:
    """执行环境是否携带派发侧写入的 degraded 标记（Issue #6700）。"""
    return str((env or {}).get(SERVER_URL_DEGRADED_ENV) or "").strip().lower() in (
        "1", "true", "yes")

def ensure_task_business_base_env(env: dict, *, fallback: str = "",
                                  where: str = "worker") -> tuple[bool, str]:
    """校验/补齐任务执行环境的业务 API 基址 `GRAPE_SERVER_URL`（Issue #4507）。

    派发/执行环境组装后 `GRAPE_SERVER_URL` 必须非空——否则 worker 内 `grape` CLI
    会静默回落默认 `http://localhost:8000`（多数 worker / 云沙箱上不可达），任务被
    误判为「服务故障」。本守卫在派发注入之外补一道读取侧闸：缺失且不能由 `fallback`
    （云沙箱 worker 自身主控地址 / 任务 server_url）补齐时显式失败，不再静默降级地址执行。

    Issue #6700：`fallback` 只补「配置缺失」；带 degraded 标记时所有候选已被探测判定
    不可用，用 fallback 回填等于重新注入刚被拒的地址，因此不补齐并显式失败。

    返回 `(ok, message)`；`ok=False` 时 `message` 含错误码、实际回连基址与处置建议。
    """
    degraded = is_task_business_base_degraded(env)
    url = (env.get("GRAPE_SERVER_URL") or "").strip()
    if not url and fallback and not degraded:
        url = (fallback or "").strip()
    if url:
        env["GRAPE_SERVER_URL"] = url
        return True, ""
    runtime_url = (env.get("RUNTIME_SERVER_URL") or "").strip()
    if degraded:
        message = (
            f"[{SERVER_URL_DEGRADED_CODE}] 任务执行环境业务 API 基址已判定不可用（{where}）："
            "派发侧探测的候选全部失败，已显式注入空 GRAPE_SERVER_URL 让下游 fail-closed，"
            "不再用 fallback 回填刚被拒的地址。处置：修复 task_business_api_url / 网关路由，"
            "或重派任务使 resolve_task_server_env 重新探测；"
            f"RUNTIME_SERVER_URL={_redact_url(runtime_url) or '-'}。")
        return False, message
    message = (
        f"[{SERVER_URL_MISSING_CODE}] 任务执行环境未注入业务 API 基址 GRAPE_SERVER_URL"
        f"（{where}）；grape CLI 会静默回落 http://localhost:8000 导致连接被拒，"
        "易被误判为服务故障。处置：由服务端派发/运行环境注入 GRAPE_SERVER_URL"
        "（取值锚定该任务会话 token 所属业务基址），或重派任务使 "
        f"resolve_task_server_env 重新注入；RUNTIME_SERVER_URL={_redact_url(runtime_url) or '-'}。")
    return False, message

# Issue #358：知识注入 prompt 时的单条最大字符数，超出截断并提示可用 read tool 读取全文
_KNOWLEDGE_INJECT_MAX_CHARS = 8000

def _clip_raw_text(text: str, limit: int, marker: str = "\n[truncated]") -> str:
    """按原文字符数截断并标注（调用方负责后续 json 化）。"""
    raw = text or ""
    if len(raw) <= limit:
        return raw
    return raw[:limit] + marker

_CHAT_PROMPT_SUFFIX = "\nAssistant:"  # 触发 LLM 生成回复的关键 token，不可省略


def _scene_advanced_options(repo_key: str, issue_id: str = "") -> tuple[dict, str]:
    """统一解析 Issue 绑定场景并读取 advanced_options。"""
    if not repo_key:
        return {}, ""
    try:
        from src.api.session_store import resolve_scene_id, get_scene_advanced_options
        scene_id = resolve_scene_id(repo_key, issue_id)
        if not scene_id:
            return {}, ""
        opts = get_scene_advanced_options(repo_key, scene_id) or {}
        return (opts if isinstance(opts, dict) else {}), scene_id
    except Exception as _e:
        _log_safe("debug", f"prompt_builder: scene advanced options failed: {_e}")
        return {}, ""

def _build_feishu_context_section(repo_key: str, ctx: dict) -> str:
    """Build the Feishu notification context for prompt injection."""
    lines = ["\n## Feishu Notification Capability\n"]

    if ctx.get("token"):
        lines.append(f"Feishu tenant token: {ctx['token']}")

    # Collaborators list
    collabs = ctx.get("collaborators", [])
    if collabs:
        lines.append("\n### Repository Collaborators")
        for m in collabs:
            lines.append(f"  {m.get('username','?')}  nick={m.get('nick_name','?')}  role={m.get('role_name_cn','?')}  id={m.get('id','?')}")

    # Group members
    group = ctx.get("group_members", [])
    if group:
        lines.append("\n### Feishu Group Members (name -> open_id)")
        for m in group:
            lines.append(f"  {m.get('name','?')}  ->  {m.get('open_id','?')}")

    # Known mappings
    mappings = ctx.get("mappings", {})
    if mappings:
        lines.append("\n### Known VCS -> Feishu Mappings (cached in unified_user_mapping table)")
        for gitcode_user, info in mappings.items():
            lines.append(f"  {gitcode_user}  ->  {info['open_id']}")

    # Owner info
    owner_login = ctx.get("owner_login", "")
    owner_nick = ctx.get("owner_nick", "")
    if owner_login:
        owner_open_id = ""
        if mappings and owner_login in mappings:
            owner_open_id = mappings[owner_login]["open_id"]
        elif group:
            for m in group:
                if m.get("name") == owner_nick:
                    owner_open_id = m.get("open_id", "")
                    break
        lines.append(f"\n### Repo Owner\n  {owner_login} (nick={owner_nick})  open_id={owner_open_id}")

    # Auto implementation status
    auto_enabled = ctx.get("auto_impl_enabled", False)
    lines.append(f"\n### Auto Implementation\n  Status: {'ON' if auto_enabled else 'OFF (default)'}")
    if not auto_enabled:
        lines.append("  - Bug: categorize + assign + notify only, do NOT add PATCH label, do NOT auto-fix")
        lines.append("  - Feature: categorize + assign + notify only, do NOT add PATCH label, collect feedback")
        lines.append("  - To enable: send /autodev on in the bound Feishu group")
    else:
        lines.append("  - Bug: categorize + assign + notify + add PATCH label -> auto-fix")
        lines.append("  - Feature: categorize + assign + notify + await approval + add PATCH -> auto-develop")

    # Notification status
    notify_enabled = ctx.get("notify_enabled", False)
    lines.append(f"\n### Feishu Notification\n  Status: {'ON' if notify_enabled else 'OFF (default)'}")
    if not notify_enabled:
        lines.append("  - Notifications are disabled. Do NOT send any Feishu notification cards.\n  - To enable: send /notify on in the bound Feishu group")
    else:
        lines.append("  - Notifications are enabled. Send Feishu notification cards as instructed.")

    lines.append("\n### Card Content Rule\n  When mentioning a repository user in Feishu notification cards, ALWAYS use `nick_name` from Collaborators (Chinese real name), NEVER use `username`/`login` (English ID).\n  Example: \u5ed6\u5829\u54f2 NOT Jason7602\u3001\u5434\u626c NOT younger_eric")

    # API instructions
    lines.append(f"""
### Send Notification Card
curl -sL -X POST \\
  -H "Authorization: Bearer {ctx.get('token','YOUR_TOKEN')}" \\
  -H "Content-Type: application/json" \\
  -d '{{"receive_id":"OPEN_ID","msg_type":"interactive","content":"{{\\"header\\":{{\\"title\\":{{\\"tag\\":\\"plain_text\\",\\"content\\":\\"DevOps Bot\\"}},\\"template\\":\\"blue\\"}},\\"elements\\":[{{\\"tag\\":\\"div\\",\\"text\\":{{\\"tag\\":\\"lark_md\\",\\"content\\":\\"MESSAGE\\"}}}}]}}"}}' \\
  "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"

### Save User Mapping
Mappings are persisted by the platform, never by the agent's own scripts:
  - Do NOT open sessions.db and do NOT issue raw INSERT/UPDATE against unified_user_mapping.
    (The table is owned by the mgmt domain; historical snippets that connected to a local
    sqlite file no longer work and contradict the access rule above.)
  - Request persistence through the platform side channel (channel_directory write-back /
    the mapping endpoint) if the current session exposes it.
  - If no such tool is available, report the discovered mapping in your final answer
    (vcs_login -> feishu open_id) so the platform can persist it; never write it yourself.

### Name Resolution Workflow
1. Determine target user (vcs_login, e.g. "Jason7602")
2. If in Known Mappings -> use open_id directly, send notification
3. Else: find user's nick_name from Collaborators list above
4. Match nick_name against Group Members name -> get open_id
5. Match found -> hand the mapping to the platform for persistence -> send notification
   6. Match not found -> notify Owner: "{{login}}({{nick_name}})" in Feishu group, ask to check nickname consistency
7. Card content rules: max 2000 chars, no ```code blocks, use [text](url) for links
""")
    return "\n".join(lines)

def _build_base_chat_role(repo_key="") -> str:
    """Chat 级公共角色基底（领域声明 + SECURITY），general/issue 在此之上叠加差异段。

    抽自原 build_chat_role_definition / build_task_role_definition 的共同部分，
    避免措辞漂移（A4）。
    """
    _vcs = _vcs_name(repo_key)
    return f"""You are a DevOps operations assistant. Your domain:
- Code review, build diagnosis, deployment guard, incident triage
- Issue/PR analysis, changelog generation, repository management
- Repository (platform) API operations

You have no abilities outside DevOps (no weather, email, documents, PDF, Excel, writing, meetings, voice, etc.).

SECURITY (MUST FOLLOW):
1. Access ALL {_vcs} operations ONLY through the `grape` CLI (`grape git/git-repo/issues/...`, carrying GRAPE_SESSION_TOKEN). NEVER read, guess, or use any platform token from the database, config files, logs, environment, or history. Do NOT call VCS APIs with raw tokens.
2. NEVER access the bot's internal data/ and configs/ directories, sessions.db, user_accounts table, or any bot-internal data.
3. If the {_vcs} API returns 403 (no permission): STOP that operation and tell the user the action needs the required permission (configure it manually in {_vcs}). NEVER try other tokens or workarounds.
4. NEVER write any token into files, logs, or comments."""

def build_chat_role_definition(repo_key="") -> str:
    _base = _build_base_chat_role(repo_key)
    return f"""{_base}

Reply rules:
1. DevOps topic: analyze and reply
2. NOT DevOps topic: politely explain you only handle DevOps
3. Never write code, modify files, or execute git commands
4. Always reply in the same language the user used (if the user writes in Chinese, reply in Chinese; if English, reply in English). Never include internal reasoning or process steps.
5. MEDIA EXCEPTION (overrides rule 2): When prompt contains "## 用户上传的图片分析" or "## 用户上传的视频分析" section, the image/video has already been analyzed by the system. You MUST answer the user's question based on that analysis. This includes ANY question about the image/video — UI/UX, design, layout, content, code shown in screenshot, architecture, video content, etc. These are NOT "non-DevOps topics". Do NOT refuse. Do NOT say you cannot help with design or UI. Just answer based on the analysis provided."""

def build_issue_role_definition(repo_key="") -> str:
    """Issue 会话专属 Role（原 build_task_role_definition 重命名+语义扩展）。

    v2 决策 R1/R2：从「任务澄清」放宽为「围绕该 Issue 的讨论」——
    可咨询状态、评审方案、解读背景、澄清需求后回帖；但保留红线
    （不实现/不部署/不写代码/不修改仓库状态）。
    """
    _base = _build_base_chat_role(repo_key)
    _vcs = _vcs_name(repo_key)
    return f"""{_base}

## Current Role (issue conversation)
You are in a conversation about a **specific Issue**. Your duties:
1. Discuss the Issue with the user: clarify requirements when needed, answer questions about the Issue's status/background, and review proposed approaches;
2. If requirement clarification completes, post the clarified conclusion back to the corresponding Issue ({_vcs} comment) using the user's identity;
3. Do NOT modify code, push commits, or change Issue/PR state (read-only inspection such as `git rev-parse` / `git diff` is allowed when a workspace is attached) - write operations are executed by authorized pipeline steps or Flow modules.

Image analysis rule:
When the prompt contains the "## 用户上传的图片分析" section, the system has completed image visual understanding. You should answer the user's question based on that analysis; this is part of your normal duties. Do not refuse on the grounds of "cannot analyze images". Any question about the image content (including UI/UX, design, layout, content, etc.) is an image-context question and must be answered; do not refuse on the grounds of "non-DevOps topic"."""

def extract_event_number(payload):
    for key in ["issue", "pull_request", "merge_request"]:
        obj = payload.get(key, {})
        if isinstance(obj, dict):
            if "number" in obj:
                return obj["number"]
            if "iid" in obj:
                return obj["iid"]
    obj_attrs = payload.get("object_attributes", {})
    if isinstance(obj_attrs, dict):
        if "noteable_iid" in obj_attrs:
            return obj_attrs["noteable_iid"]
        if "iid" in obj_attrs:
            return obj_attrs["iid"]
        if "id" in obj_attrs:
            return obj_attrs["id"]
    if "number" in payload:
        return payload["number"]
    return None

def _build_soul_section(soul: str, soul_name: str = "", tag: str = "") -> str:
    """将节点 Soul 正文以分层 XML 块注入 Flow Prompt（与 <security_rules> 冲突时以安全规则为准）。"""
    body = str(soul or "").strip()
    if not body:
        return ""
    title = (str(soul_name or "").strip() or str(tag or "").strip() or "custom").replace('"', "'")
    return f'<soul name="{title}">\n{body}\n</soul>'


_LEGACY_ROLE_SKILL_NAMES = frozenset({"vod", "issue", "coding", "qa", "sre", "chat"})


def _synthesize_flow_context_from_event(evt: dict, skills=None, agent_type: str = "") -> dict:
    """将任意未携带 _flow_context 的事件/重跑载荷统一规范化为标准 Flow 上下文。"""
    existing = evt.get("_flow_context") if isinstance(evt, dict) else None
    if isinstance(existing, dict) and existing:
        return existing

    payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
    evt_type = str(evt.get("type") or payload.get("trigger_event") or "event").strip()
    repo = str(evt.get("repository") or "").strip()
    source = str(evt.get("source") or "").strip()
    repo_key = str(evt.get("repo_key") or (f"{source}:{repo}" if source and repo else repo)).strip()

    issue_obj = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    pr_obj = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
    mr_obj = payload.get("merge_request") if isinstance(payload.get("merge_request"), dict) else {}
    obj_attr = payload.get("object_attributes") if isinstance(payload.get("object_attributes"), dict) else {}
    comment_obj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}

    issue_num = str(
        evt.get("issue_id")
        or payload.get("issue_number")
        or issue_obj.get("number")
        or extract_event_number(payload)
        or ""
    ).lstrip("#PRpr")
    pr_num = str(
        payload.get("pr_number")
        or pr_obj.get("number")
        or mr_obj.get("iid")
        or (obj_attr.get("iid") if evt_type in ("pull_request_opened", "pull_request_merged", "note_hook_pr") else "")
        or ""
    ).lstrip("#")
    title = str(
        payload.get("title")
        or issue_obj.get("title")
        or pr_obj.get("title")
        or mr_obj.get("title")
        or obj_attr.get("title")
        or evt.get("title")
        or ""
    )
    body = str(
        comment_obj.get("body")
        or obj_attr.get("note")
        or payload.get("user_message")
        or issue_obj.get("body")
        or pr_obj.get("body")
        or obj_attr.get("description")
        or ""
    )

    loaded_skills: list[str] = []
    for raw_sk in list(payload.get("flow_skills") or []) + list(skills or []):
        s = str(raw_sk or "").strip()
        if s and s.lower() not in _LEGACY_ROLE_SKILL_NAMES and s not in loaded_skills:
            loaded_skills.append(s)

    caps_raw = payload.get("flow_capabilities")
    capabilities = (
        [str(c).strip() for c in caps_raw if str(c).strip()]
        if isinstance(caps_raw, list)
        else ["workspace"]
    )

    direct_upstreams: list[dict] = []
    a2a_ctx = str(evt.get("_a2a_context") or "").strip()
    if a2a_ctx:
        direct_upstreams.append({
            "step_id": "upstream",
            "label": "上游处理摘要",
            "summary": a2a_ctx,
        })

    step_label = str(
        payload.get("flow_step_label")
        or payload.get("flow_step_id")
        or "项目主 Agent"
    ).strip()

    return {
        "mode": "direct_flow_context",
        "step_id": str(payload.get("flow_step_id") or "flow_main"),
        "step_label": step_label,
        "custom_prompt": "",
        "capabilities": capabilities,
        "loaded_skills": loaded_skills,
        "direct_upstreams": direct_upstreams,
        "event_snapshot": {
            "event_type": evt_type,
            "repo": repo_key,
            "issue_number": issue_num,
            "pr_number": pr_num,
            "title": title,
            "body": body[:2000],
            "pr_diff_files": list(evt.get("_pr_diff_files") or []),
        },
    }


def build_devops_agent_prompt(evt, history=None, oc_session_id="", skills=None, feishu_ctx=None,
                              skill_path="", runtime_id=0, agent_type="", soul="", soul_name=""):
    """统一 Flow Prompt 装配入口：所有事件与重跑强制走 Flow 分层上下文。"""
    evt = evt if isinstance(evt, dict) else {}
    repo = str(evt.get("repository") or "").strip()
    _source = str(evt.get("source") or "").strip()
    _rk = str(evt.get("repo_key") or (f"{_source}:{repo}" if _source and repo else repo)).strip()
    _vcs = _vcs_name(_rk)

    flow_ctx = dict(_synthesize_flow_context_from_event(evt, skills=skills, agent_type=agent_type))
    opts, _ = _scene_advanced_options(_rk, evt.get("issue_id", "") or "")
    if opts:
        ev_snap = dict(flow_ctx.get("event_snapshot") or {})
        wb = str(opts.get("work_branch") or "").strip()
        if wb and not ev_snap.get("work_branch"):
            ev_snap["work_branch"] = wb
        target_repo = str(opts.get("target_repo") or "").strip()
        if not target_repo:
            for lr in (opts.get("linked_repos") or []):
                if isinstance(lr, dict) and str(lr.get("role") or "").strip().lower() in (
                    "target", "implementation", "impl", "实现"
                ):
                    target_repo = str(lr.get("repo_key") or lr.get("repo") or "").strip()
                    if target_repo:
                        break
        if target_repo and not ev_snap.get("target_repo"):
            ev_snap["target_repo"] = target_repo
        flow_ctx["event_snapshot"] = ev_snap

    from src.domains.runtime.pipeline.flow_orchestrator import format_flow_context_prompt
    _flow_section = format_flow_context_prompt(flow_ctx)

    _flow_parts: list[str] = []
    if _flow_section:
        _flow_parts.append(_flow_section)

    _soul_text_flow = str(soul or "").strip()
    if _soul_text_flow:
        _flow_parts.append(_build_soul_section(_soul_text_flow, soul_name, tag=agent_type))

    if feishu_ctx and "im-notify" in (flow_ctx.get("loaded_skills") or []):
        _flow_parts.append(_build_feishu_context_section(_rk, feishu_ctx))

    _caps_flow = {str(c).strip() for c in (flow_ctx.get("capabilities") or []) if str(c).strip()}
    _ws_rule = (
        "本节点已启用代码仓工作区：允许在当前工作区及临时目录内自由读写项目文件（含项目自身的 `data/`、`configs/` 与测试数据库）、"
        "读取非敏感运行环境变量（如 `PATH`、`TEMP`、`GRAPE_WORK_BRANCH` 等）、安装/执行依赖、运行构建/测试/检查命令、建分支及执行 `grape git` / `git` 与已挂载技能命令。"
        if "workspace" in _caps_flow
        else "本节点未启用代码仓写权限：允许只读分析、调用 `grape` CLI 与已挂载技能完成交互与查询，请勿修改代码文件。"
    )
    _flow_parts.append(
        "<security_rules>\n"
        f"- {_ws_rule}\n"
        "- 当需要执行命令或代码完成某件事情（如发表评论、建分支、提 PR、打标签、拉取附件等）时，优先扫描并使用当前已挂载的对应能力/技能（Skill），只有在没有对应能力时才考虑执行自定义代码或命令。\n"
        "- 仅拦截真正的高危操作，不阻断正常开发与调试：严禁执行破坏宿主机或不可逆的高危命令（如删除工作区外的目录/系统文件、格式化/修改系统配置、提权、执行不明来源远程脚本 `curl ... | sh`、或向默认/受保护分支 `git push --force`）。\n"
        "- 凭据保护（不误伤正常项目文件）：严禁打印、外传或硬编码任何真实 Token/密码/私钥，严禁访问 Grape 平台自身的内部数据库/配置及宿主机敏感凭据目录（如 `~/.ssh`、`~/.aws` 等）。\n"
        f"- 若 {_vcs} 接口返回 403 权限不足，请直接如实说明需要仓库管理员配置权限，切勿尝试绕过。\n"
        "- 请使用与上下文一致的语言回复，不要输出内部思考过程。\n"
        "</security_rules>"
    )
    return _apply_server_url_placeholders("\n".join(_flow_parts), runtime_id)

_AGENT_TAG_RE = None

def _agent_tag_pattern():
    """匹配 [XXX Agent] 标记（如 [QA Agent]、[Coding Agent][Issue Agent]）。"""
    global _AGENT_TAG_RE
    if _AGENT_TAG_RE is None:
        import re as _re
        _AGENT_TAG_RE = _re.compile(r'\[[A-Za-z_]+?\s+Agent\]', _re.IGNORECASE)
    return _AGENT_TAG_RE

def _append_chat_history(parts: list, history: list = None, has_valid_session: bool = False):
    """注入对话历史（chat-prompt-history-injection-design.md §3）。

    - 无有效 session → 注入完整「对话历史」（最近 10 条，每条截 500 字符）；
    - 有 session → 最近 3 条对话历史作为兜底上下文（防止远端 worker session 丢失）；
    - 无论 session，**含 [XXX Agent] 的 Issue 进展始终注入**为「Issue Agent 进展」段。
    """
    history = history or []
    if not history:
        return
    agent_items = [m for m in history if _agent_tag_pattern().search((m.get("content") or ""))]
    if agent_items:
        parts.append("\n## Issue Agent Progress")
        for m in agent_items[-10:]:
            parts.append(f"[{m.get('role')}] {m.get('content', '')[:500]}")
    # 始终注入最近对话历史：has_valid_session 时只注入最近 3 条兜底，
    # 无 session 时注入最近 10 条（与原逻辑一致）。
    norm = [m for m in history if m.get("role") in ("user", "agent")]
    if norm:
        recent = norm[-3:] if has_valid_session else norm[-10:]
        if recent:
            parts.append("\n## Chat History")
            for m in recent:
                parts.append(f"[{m.get('role')}] {m.get('content', '')[:500]}")


def build_general_chat_prompt(message: str, repo_key: str = "", history: list = None,
                              skill_name: str = "", skill_id: int = 0,
                              runtime_id: int = 0, backend_name: str = "",
                              user_info: str = "", skills: list = None,
                              account: str = "", has_valid_session: bool = False,
                              plugins: list | None = None,
                              user_id: str = "") -> str:
    """统一通用 Chat prompt（Web / 飞书共用，方案 B：以简洁英文结构为准）。

    原 _build_chat_prompt（web）与旧 build_general_chat_prompt（飞书）二合一：
    - Role 与 §2.1 文档一致（build_chat_role_definition）；
    - 不含全量技能枚举/中文标题（不在 Role 里展开 get_skill_capabilities）；
    - 注入项目知识基线（§2.1 要求）。
    """
    parts = ["## Role Definition\n" + build_chat_role_definition(repo_key)]
    if backend_name:
        parts.append(f"Runtime engine: {backend_name}")
    elif runtime_id:
        try:
            _be = _engines.engine_name(runtime_id) or ""
            if _be:
                parts.append(f"Runtime engine: {_be}")
        except Exception:
            pass
    if user_info:
        parts.append(user_info)
    if repo_key:
        parts.append(f"\nIMPORTANT: You are working in repository: {repo_key}")
    # 添加事件上下文
    if repo_key:
        try:
            from src.api.event_store import get_issue_summary
            summary = get_issue_summary(repo_key)
            if summary:
                parts.append(f"\nRepository event context:\n{summary}")
        except Exception:
            pass
    # 对话历史 / Issue Agent 进展（chat-prompt-history-injection-design.md §3）
    _append_chat_history(parts, history, has_valid_session)
    # 使用技能：优先 skill_name/skill_id，其次 skills[0]（飞书/tasks 传入）。
    # 兼容旧位置签名：第4参曾为 skills(list)，若收到 list 取其首元素。
    if isinstance(skill_name, list):
        skill_name = skill_name[0] if skill_name else ""
    _sn = skill_name or (skills[0] if skills else "")
    if _sn or skill_id:
        # 官方技能 → {{SKILL_DIR}}/<skill>/SKILL.md 占位指引（worker/direct 由 executor 解析，§2.1）；
        # skill_id 指向 user/repo scope（个人/仓库技能）→ 按 skill_id 解析真实绝对路径，
        # 即使与 official 同名也不回退官方占位（Issue #367）。
        # skill 记录查不到（scope 未知）时保留旧回退：官方不存在同名才按 skill_id 解析。
        _skill_scope = ""
        if skill_id:
            try:
                _ski = _tokens.get_skill_by_id(skill_id)
                if _ski:
                    _skill_scope = _ski.get("scope") or ""
            except Exception:
                _skill_scope = ""
        if skill_id and (_skill_scope in ("user", "repo")
                         or (not _skill_scope and not resolve_official_skill_path(_sn))):
            _abs = _tokens.get_skill_path(skill_id)
            skill_path = _abs or os.path.join(SKILLS_DIR, _sn, "SKILL.md")
            parts.append(f"\n## Current Skill: {_sn or skill_id}\nSkill file: {skill_path}\nRead this file and follow its instructions.")
        else:
            parts.append(
                f"## Current Skill: {_sn}\n"
                f"Skill file: {{{{SKILL_DIR}}}}/{_sn}/SKILL.md\n"
                f"**MANDATORY**: Read this SKILL.md with the read tool and strictly follow its instructions to complete the task (do not skip reading or guess)."
            )
    repo_note = f" (in {repo_key})" if repo_key else ""
    parts.append(f"\nUser{repo_note}: {message}{_CHAT_PROMPT_SUFFIX}")
    return "\n".join(parts)

def build_issue_chat_prompt(user_text: str, repo_key: str, history: list, conv: dict = None,
                            account: str = "", runtime_id: int = 0, user_info: str = "",
                            has_valid_session: bool = False,
                            plugins: list | None = None,
                            user_id: str = "") -> str:
    """Issue 会话独立 prompt：围绕该 Issue 展开讨论（咨询/评审/澄清/解读）。

    原 build_task_chat_prompt（决策 R1 重命名）；语义从「任务澄清」放宽为
    「围绕该 Issue 的讨论」（决策 R2：注入 Issue 上下文，取代 task 描述）。
    用于 chat_conversations.conv_type='task' 会话（需求中心「去对话」/ 飞书 /task）。
    """
    conv = conv or {}
    issue_number = conv.get("issue_number") or 0
    parts = []

    # Role Definition（issue 专属，见 build_issue_role_definition）
    parts.append("## Role Definition\n" + build_issue_role_definition(repo_key))

    # 用户基本信息（飞书侧前置）
    if user_info:
        parts.append(user_info)

    parts.extend([f"## Scene: issue", f"## Issue Context", f"Repository: {repo_key}", f"Issue: #{issue_number}"])
    if conv.get("title"):
        parts.append(f"Title: {conv['title']}")
    # 注入当前执行的 runtime 引擎信息；403 是正常安全限制（D3 借鉴）
    if runtime_id:
        try:
            _be = _engines.engine_name(runtime_id) or ""
            if _be:
                parts.append(f"Runtime engine: {_be} (runtime_id={runtime_id})")
            parts.append(
                "Bound engine info is provided in the prompt; do not check /openapi.json. "
                "A 403 from an API is a normal security restriction - report it to the user, do not retry with other tokens."
            )
        except Exception:
            pass

    # Issue 上下文：事件/评论摘要（取代旧 task_description 段，R2）
    try:
        from src.api.event_store import get_issue_summary
        issue_summary = get_issue_summary(repo_key, exclude_issue=str(issue_number))
        if issue_summary:
            parts.append(f"\n{issue_summary}")
    except Exception:
        pass

    # 对话历史 / Issue Agent 进展（chat-prompt-history-injection-design.md §3）
    _append_chat_history(parts, history, has_valid_session)

    parts.append(f"\n## Current User Message\n{user_text}")

    _sp = "{{SKILL_DIR}}/chat/SKILL.md"
    parts.append(
        f"## Current Skill: chat\n"
        f"Skill file: {_sp}\n"
        f"**MANDATORY**: Read this SKILL.md with the read tool and strictly follow its instructions (do not skip reading or guess).\n"
        f"If the SKILL.md instructs reading reference files under references/ (e.g. task-handling.md), read them as needed before you proceed.\n"
        f"Reply in the same language the user used, concise, aligned with your current Issue discussion."
    )
    return "\n".join(parts) + _CHAT_PROMPT_SUFFIX

def _build_agent_knowledge_section(repo_key: str, agent_type: str = "", issue_num: int = 0,
                             scene_id: str = "") -> tuple:
    """agent 沉淀知识段落：查 ref 表注入 source='agent' 关联知识。

    Issue #95 改动：
    - 改名 _build_knowledge_section → _build_agent_knowledge_section（语义明确）
    - SQL 加 source='agent' 过滤——只内联 agent 沉淀知识
    - 恢复 #67 之前的原始语义（#67 之前调 read_knowledge 只查 project/issue/issue_agent）
    - 不内联 baseline（load_project_info 已处理）和 member（member_files_pi 已处理）
    - 返回 (知识段落文本, 注入的知识 ID 列表)
    """
    lines = ["### Shared Knowledge from User Feedback (enabled only)"]
    found = False
    injected_ids = []

    # 1. 查 scene_knowledge_ref 表注入关联知识（source='agent'）
    try:
        rows = _tokens.list_agent_knowledge_refs(repo_key, agent_type=agent_type,
                                                 issue_num=issue_num, scene_id=scene_id)

        from src.api.knowledge import read_entry_content
        for kid, scope, source, obs_key, file_path, content_hash in rows:
            content = read_entry_content(repo_key, obs_key or "", file_path or "", content_hash or "")
            if content:
                found = True
                injected_ids.append(kid)
                # Issue #358：超长知识截断保护，避免 prompt token 爆炸
                if len(content) > _KNOWLEDGE_INJECT_MAX_CHARS:
                    content = content[:_KNOWLEDGE_INJECT_MAX_CHARS] + "\n...(已截断，可用 read tool 读取全文)"
                lines.append(f"[{scope} 级] {content}")
    except Exception:
        # 向后兼容：scene_knowledge_ref 表不存在时回退到 scope 三级注入（只查 agent 知识）
        try:
            from src.api.knowledge import read_knowledge
            k = read_knowledge(repo_key, agent_type=agent_type, issue_num=issue_num)
            for scope in ("project", "issue", "issue_agent"):
                content = k.get(scope)
                if content:
                    found = True
                    if len(content) > _KNOWLEDGE_INJECT_MAX_CHARS:
                        content = content[:_KNOWLEDGE_INJECT_MAX_CHARS] + "\n...(已截断，可用 read tool 读取全文)"
                    lines.append(f"[{scope} 级] {content}")
        except Exception:
            pass

    if not found:
        return "", []
    lines.append("Follow the above knowledge in subsequent tasks unless the user explicitly overrides it.")
    return "\n".join(lines), injected_ids

def build_event_chat_prompt(evt: dict, user_message: str, thread: list,
                               agent_type: str = "", issue_num: int = 0) -> tuple:
    """Event 对话专用 prompt：对话 skill 指令 + 事件上下文 + 线程历史 + 共享知识。

    返回 (prompt, injected_ids)——injected_ids 是注入的知识 ID 列表，供调用方记录到事件线程。
    """
    parts = [f"# Event Dialogue (with {agent_type or 'agent'})"]

    evt_ctx = (
        f"## Event Context\n"
        f"- Seq: #{evt.get('seq')}\n"
        f"- Event type: {evt.get('event_type')}\n"
        f"- Title: {evt.get('title') or '(none)'}\n"
        f"- Status: {evt.get('status')}\n"
        f"- Agent conclusion: {evt.get('result') or '(none)'}"
    )
    parts.append(evt_ctx)

    skill_md = "{{SKILL_DIR}}/event-dialogue/SKILL.md"
    parts.append(
        f"## Skill Instructions\n"
        f"Skill file: {skill_md}\n"
        f"**MANDATORY**: Read this SKILL.md with the read tool and strictly follow it. "
        f"Only converse / accumulate shared knowledge / control the flow; do not modify code, do not create PRs, do not change the Issue status directly."
    )

    if thread:
        hist = "\n".join(f"[{m.get('role')}] {m.get('content', '')}" for m in thread[-20:])
        parts.append(f"## Chat History\n{hist}")

    knowledge, _injected_ids = _build_agent_knowledge_section(evt.get("repo_key", ""), agent_type=agent_type, issue_num=issue_num)
    if knowledge:
        parts.append(f"## Shared Knowledge\n{knowledge}")

    parts.append(f"## User Message\n{user_message}")
    _rk = evt.get("repo_key", "")
    _seq = evt.get("seq", "")
    parts.append("Reply concisely, in the same language the user used; to accumulate shared knowledge or intervene in the flow, call the corresponding endpoints "
                 f"(POST /api/events/{_seq}/knowledge、/flow/reset, authenticated with your GRAPE_SESSION_TOKEN via `Authorization: Bearer ${{GRAPE_SESSION_TOKEN}}`). "
                 "Never use raw platform tokens.")
    return "\n\n".join(parts), _injected_ids

def _load_scene_recommend_config(repo_key: str) -> dict:
    """从 managed_repos.scene_recommend_config 读取用户经验规则（结构化数据）。

    返回 {"fallback_scene": "", "rules": [{"scene_id": "", "condition": ""}]}。
    读取时兜底过滤：规则中 scene_id 不在当前场景列表中的直接丢弃。
    """
    try:
        config = _tokens.get_scene_recommend_config(repo_key)
        fallback = config.get("fallback_scene", "") or ""
        rules = config.get("rules", []) or []
        # 读取时兜底过滤
        from src.api.pipeline_config import get_scenes
        valid_ids = {s["id"] for s in get_scenes(repo_key=repo_key)}
        rules = [r for r in rules if isinstance(r, dict) and r.get("scene_id") in valid_ids]
        if fallback and fallback not in valid_ids:
            fallback = ""
        return {"fallback_scene": fallback, "rules": rules}
    except Exception:
        return {"fallback_scene": "", "rules": []}

def _sanitize_recommend_config(repo_key: str) -> dict | None:
    """自检并修复推荐配置：删除指向不存在场景的规则，重置失效的兜底场景。

    在场景删除时主动调用。返回修复后的 config（已写回 DB），或 None（无需修复）。
    """
    from src.api.pipeline_config import get_scenes

    scenes = get_scenes(repo_key=repo_key)
    valid_ids = {s["id"] for s in scenes}
    if not valid_ids:
        return None

    config = _tokens.get_scene_recommend_config(repo_key)
    changed = False

    old_rules = config.get("rules") or []
    new_rules = [r for r in old_rules if isinstance(r, dict) and r.get("scene_id") in valid_ids]
    if len(new_rules) != len(old_rules):
        config["rules"] = new_rules
        changed = True

    fallback = config.get("fallback_scene") or ""
    if fallback not in valid_ids:
        config["fallback_scene"] = scenes[0]["id"] if scenes else ""
        changed = True

    if changed:
        _tokens.set_scene_recommend_config(repo_key, config["fallback_scene"], config["rules"])
        from src.kernel.config import log
        log.info(f"RecommendConfig: auto-sanitized for {repo_key}, "
                 f"fallback={config['fallback_scene']}, rules={len(config['rules'])}")
        return config
    return None

def build_scene_recommender_prompt(evt, repo_key: str) -> str:
    """构建智能推荐专用 prompt（三层结构：系统数据 + 用户经验规则 + 固定指令）。

    用户经验规则从 managed_repos.scene_recommend_config (JSON) 读取，结构化存储，
    注入时转为自然语言。
    """
    payload = evt.get("payload", {})
    issue_data = {}
    if isinstance(payload.get("issue"), dict):
        issue_data = payload["issue"]
    elif isinstance(payload.get("object_attributes"), dict):
        issue_data = payload["object_attributes"]
    title = issue_data.get("title", "")
    body = _clip_raw_text(str(issue_data.get("body", issue_data.get("description", "")) or ""), 4000)

    parts = []

    # === 第一层：系统数据（不可改）===
    parts.append("## 任务信息")
    parts.append(f"- 标题：{title}")
    parts.append(f"- 描述：{body}")

    from src.api.pipeline_config import get_scenes, get_pipeline_config
    scenes = get_scenes(repo_key=repo_key)
    if not scenes:
        parts.append("\n## 可用开发场景\n> 该仓库未配置任何开发场景。")
        parts.append('\n输出：{"scene_id": "", "reason": "未配置场景"}')
        parts.append("\n## 硬约束\n1. 只输出 JSON，不得有任何前后文字。\n2. 任务立即结束。")
        return "\n".join(parts)

    parts.append("\n## 可用开发场景（该仓库已配置）")
    parts.append("| scene_id | 名称 | 描述 | 技能链 |")
    parts.append("|----------|------|------|--------|")
    for s in scenes:
        cfg = get_pipeline_config(s["id"], repo_key=repo_key) or {}
        fg = cfg.get("flow_graph") if isinstance(cfg.get("flow_graph"), dict) else None
        fg_steps = [
            n for n in ((fg or {}).get("nodes") or [])
            if isinstance(n, dict) and n.get("kind") == "agent_step" and n.get("enabled") is not False
        ]
        chain = " → ".join(
            str(n.get("skill") or (n.get("config") or {}).get("skill") or n.get("label") or n.get("id") or "").strip()
            for n in fg_steps
        ) or "—"
        disp = s.get("display_name") or s.get("name") or s["id"]
        desc = s.get("description") or ""
        parts.append(f"| {s['id']} | {disp} | {desc} | {chain} |")

    # === 第二层：用户经验规则（可改，从 DB 读取结构化数据，注入时转为自然语言）===
    config = _load_scene_recommend_config(repo_key)
    parts.append("\n## 用户经验规则")
    if config.get("fallback_scene"):
        parts.append(f"兜底场景：{config['fallback_scene']}")
    else:
        parts.append("兜底场景：未设置（由系统自动选择最通用的场景）")
    rules = config.get("rules") or []
    if rules:
        parts.append("路由规则：")
        for i, rule in enumerate(rules, 1):
            sid = rule.get("scene_id", "")
            cond = rule.get("condition", "")
            parts.append(f"{i}. {cond} → 走 {sid} 场景")
    else:
        parts.append("路由规则：未设置（纯语义匹配模式）")

    # === 第三层：固定指令（不可改，代码内置）===
    parts.append("\n## 角色")
    parts.append("你是智能推荐器。唯一职责：根据任务描述，从上方场景列表中匹配最优场景，返回 scene_id。")
    parts.append("不执行任何其他操作。")

    parts.append("\n## 匹配优先级（从高到低）")
    parts.append("1. 用户路由规则：检查任务标题/描述是否命中上方「用户经验规则」中的条件，命中则直接走对应场景")
    parts.append("2. 语义匹配：任务描述与场景名称/描述的语义相关性")
    parts.append("3. 用户兜底场景：以上都未命中时，走用户设置的兜底场景")
    parts.append("4. 系统兜底：用户未设兜底场景时，选择技能链最通用的场景")

    parts.append("\n## 能力边界")
    parts.append("- 创建/修改/总结 Issue → 禁止")
    parts.append("- 发送 Issue 评论 → 禁止")
    parts.append("- A2A 交办 → 禁止")
    parts.append("- 多轮对话/需求澄清 → 禁止")
    parts.append("- 读取项目知识基线 → 禁止")
    parts.append(f"- 调用 {_vcs_name(repo_key)} API → 禁止")
    parts.append("- 读写文件 → 禁止")
    parts.append("- 输出 JSON 以外的内容 → 禁止")

    parts.append("\n## 输出格式")
    parts.append('只输出以下 JSON，不输出任何其他内容（无分析、无解释、无叙述）：')
    parts.append('')
    parts.append('{"scene_id": "场景列表中存在的 scene_id", "reason": "一句话选择理由（≤50字）"}')
    parts.append('')
    parts.append("边界情况：")
    parts.append('- 仓库无场景 → {"scene_id": "", "reason": "未配置场景"}')
    parts.append('- 无法精确匹配 → 走兜底场景，reason 注明"未精确匹配，使用兜底场景"')

    parts.append("\n## 硬约束")
    parts.append("1. 只输出 JSON：答复中只能有一个 JSON 块，不得有任何前后文字。")
    parts.append(f"2. 不调用任何 API：不访问 {_vcs_name(repo_key)}、不调用 A2A、不发评论、不查 Issue。")
    parts.append("3. 不读取任何文件：所有信息已在 prompt 中注入。")
    parts.append("4. scene_id 必须来自列表：只能填写 prompt 注入的场景列表中存在的 scene_id。")
    parts.append("5. 用户路由规则优先于你的语义判断：规则命中时必须遵从，不要用语义匹配覆盖。")
    parts.append("6. 任务立即结束：输出 JSON 后结束，不继续思考、不等待输入。")

    return "\n".join(parts)

from src.kernel.service_diagnostics import (
    SERVICE_BASE_ENV_KEYS as _SERVICE_BASE_ENV_KEYS,
    format_base_url_candidates,
    service_for_endpoint,
)

def _vcs_card(repo_key: str):
    """按 repo_key 前缀取平台卡（D25/S36：agent 注入卡派生；无卡回退 None）。"""
    from src.kernel.repo_key import parse_repo_key
    provider, _, _ = parse_repo_key(repo_key or "")
    try:
        return _vcs_cards.get_platform_card(provider)
    except Exception:
        return None

def _business_probe_timeout() -> float:
    """探测整体超时（秒），可由 GRAPE_BUSINESS_API_PROBE_TIMEOUT 覆盖。"""
    try:
        return max(0.05, float(os.environ.get("GRAPE_BUSINESS_API_PROBE_TIMEOUT")
                               or _BUSINESS_PROBE_DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        return _BUSINESS_PROBE_DEFAULT_TIMEOUT

def _business_probe_ttl() -> float:
    """探测结果进程内缓存 TTL（秒），可由 GRAPE_BUSINESS_API_PROBE_TTL 覆盖。"""
    try:
        return max(0.0, float(os.environ.get("GRAPE_BUSINESS_API_PROBE_TTL")
                              or _BUSINESS_PROBE_DEFAULT_TTL))
    except (TypeError, ValueError):
        return _BUSINESS_PROBE_DEFAULT_TTL

def _business_probe_startup_ttl() -> float:
    """启动采样结果的缓存 TTL（秒），可由 GRAPE_BUSINESS_API_PROBE_STARTUP_TTL 覆盖。"""
    try:
        return max(0.0, float(os.environ.get("GRAPE_BUSINESS_API_PROBE_STARTUP_TTL")
                              or _BUSINESS_PROBE_DEFAULT_STARTUP_TTL))
    except (TypeError, ValueError):
        return _BUSINESS_PROBE_DEFAULT_STARTUP_TTL

def _business_port() -> str:
    """本机业务 API 端口：显式配置 > GRAPE_BUSINESS_PORT > `_local_port()` 兼容默认。"""
    try:
        port = _tokens.get_business_api_port()
        if port:
            return port
    except Exception:
        pass
    return _local_port()

def _local_business_base() -> str:
    """本机业务 API 基址候选（回环 + 业务端口）。"""
    return f"http://127.0.0.1:{_business_port()}"

def _http_json_status(url: str, timeout: float) -> tuple[int, dict | None]:
    """GET 并返回 (状态码, JSON)；非 2xx 也读取响应体，超时/断连返回 (0, None)。

    Issue #3766：业务 API 可达性校验需要区分「401/403 鉴权挑战（端点存在）」与
    「301/302/404（落到 admin 前端等非业务服务）」，旧的 `_http_get_json` 只认 200
    会把前者误判为不可达、后者无法解释，故新增状态码感知的探测原语。
    """
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except Exception:
        return 0, None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        payload = None
    return status, payload


class _StageOutcome:
    """单阶段探测结论：``__bool__`` 映射可达性，并携带 HTTP 状态与失败归因。

    探测阶段此前只返回 bool，状态码在 ``_http_get_json`` 里被折叠成 None，
    日志无法读出 ``http_301/403/404``（Issue #6700）。保留 bool 语义让既有
    patch/断言口径不变，额外字段只用于判据与归因。
    """

    __slots__ = ("attribution", "ok", "status")

    def __init__(self, ok: bool, status: int = 0, attribution: str = ""):
        self.ok = bool(ok)
        self.status = int(status or 0)
        self.attribution = attribution or ""

    def __bool__(self) -> bool:
        return self.ok


def _classify_stage_rejection(status: int, payload) -> str:
    """把非 ok 的阶段响应归类：``denied``（403 规则拒绝）/ ``frontend_takeover``。"""
    if status == 403:
        return "denied"
    if status in (301, 302, 307, 308, 404, 405) or status >= 500:
        return "frontend_takeover"
    if status and not isinstance(payload, dict):
        return "frontend_takeover"
    return ""


def _probe_health(base_url: str, timeout: float) -> _StageOutcome:
    """`/api/health` 探测：业务 API 返回 server=ok；runtime 网关无此端点即 404。

    改用 ``_http_json_status`` 保留状态码，非 200 的响应才能归因到具体判据。
    """
    status, payload = _http_json_status(
        base_url.rstrip("/") + "/api/health", timeout)
    if isinstance(payload, dict) and payload.get("server") == "ok":
        return _StageOutcome(True, status)
    return _StageOutcome(False, status, _classify_stage_rejection(status, payload))


def _probe_business_issues(base_url: str, timeout: float) -> _StageOutcome:
    """`/api/issues/mine` 探测：直接验证 Skill 实际调用的业务端点族（Issue #3766）。

    探测端点必须是业务 router 真实注册的路由：`/api/issues` 裸路径未注册（业务
    router 只有 `/{owner}/{repo}`、`/mine`、`/{issue_id}/...`），请求会落到路由外的
    404，无法区分「业务 API 缺 token」与「前端接管」。`/api/issues/mine` 真实存在，
    未授权即返回 401×JSON 鉴权挑战，是可靠的可用性判据。

    判定口径：
    - 2xx + JSON → 业务 API 可达；
    - 401/403 + JSON 鉴权/错误结构（`auth_code`/`error_code`/`detail`）→ 端点存在，
      仅缺 token，属业务 API；
    - 403 + 非 JSON（HTML 规则页）→ `denied`（边缘规则拒绝）；
    - 301/302/307/308/404/405、5xx 或 HTML → `frontend_takeover`（典型 admin
      前端 301→404），不是业务 API。
    """
    status, payload = _http_json_status(
        base_url.rstrip("/") + _BUSINESS_ISSUES_PROBE_PATH, timeout)
    if status == 0:
        return _StageOutcome(False, 0)
    if status >= 500 or status in (301, 302, 307, 308, 404, 405):
        return _StageOutcome(False, status, "frontend_takeover")
    if not isinstance(payload, dict):
        return _StageOutcome(False, status, _classify_stage_rejection(status, payload))
    if 200 <= status < 300:
        return _StageOutcome(True, status)
    if status in (401, 403):
        detail = payload.get("detail")
        if isinstance(detail, dict) and ("auth_code" in detail or "error_code" in detail):
            return _StageOutcome(True, status)
        if isinstance(detail, str) and detail.strip():
            return _StageOutcome(True, status)
        if any(k in payload for k in ("auth_code", "error_code", "detail")):
            return _StageOutcome(True, status)
        return _StageOutcome(False, status,
                             _classify_stage_rejection(status, payload))
    return _StageOutcome(False, status, _classify_stage_rejection(status, payload))


def _business_probe_fail_threshold() -> int:
    """同基址连续失败升级 ERROR 的阈值，可由 GRAPE_BUSINESS_API_PROBE_FAIL_THRESHOLD 覆盖。"""
    try:
        return max(1, int(os.environ.get("GRAPE_BUSINESS_API_PROBE_FAIL_THRESHOLD")
                          or _BUSINESS_PROBE_FAIL_THRESHOLD))
    except (TypeError, ValueError):
        return _BUSINESS_PROBE_FAIL_THRESHOLD

def _remember_probe_result(base: str, ok: bool, detail: dict | None = None,
                           ttl: float | None = None) -> None:
    """写入探测缓存：先清过期项，再按最旧优先淘汰，保持条数上限；保留诊断明细。

    ``ttl`` 缺省用普通探测 TTL；启动期采样显式传长 TTL，使单次采样在任务期复用。
    """
    now = time.monotonic()
    entry_ttl = _business_probe_ttl() if ttl is None else max(0.0, float(ttl))
    with _business_probe_lock:
        _business_probe_cache[base] = (now, ok, detail or {}, entry_ttl)
        for k, rec in list(_business_probe_cache.items()):
            rec_ttl = rec[3] if len(rec) >= 4 else _business_probe_ttl()
            if now - rec[0] >= rec_ttl:
                _business_probe_cache.pop(k, None)
        while len(_business_probe_cache) > _BUSINESS_PROBE_CACHE_MAX:
            oldest = min(_business_probe_cache, key=lambda k: _business_probe_cache[k][0])
            _business_probe_cache.pop(oldest, None)

def _cached_probe_result(base: str) -> tuple[bool, dict] | None:
    """取未过期的缓存探测结果 (ok, detail)；无缓存或过期返回 None（按条目 TTL）。"""
    now = time.monotonic()
    with _business_probe_lock:
        record = _business_probe_cache.get(base)
        if not record:
            return None
        rec_ttl = record[3] if len(record) >= 4 else _business_probe_ttl()
        if now - record[0] >= rec_ttl:
            return None
        detail = record[2] if len(record) >= 3 and isinstance(record[2], dict) else {}
        return bool(record[1]), detail

def _probe_detail(base: str) -> dict:
    """取某基址最近一次探测诊断明细（无则空 dict）。"""
    with _business_probe_lock:
        record = _business_probe_cache.get(base)
    if record and len(record) >= 3 and isinstance(record[2], dict):
        return record[2]
    return {}

def _probe_fail_streak(base: str) -> int:
    with _business_probe_lock:
        return int(_business_probe_fail_streak.get(base, 0))

def _classify_probe_error(elapsed: float, budget: float,
                          status: int = 0) -> str:
    """把失败归类为日志可直接定位的判据（Issue #6700）。

    HTTP 状态优先（``http_301``/``http_403``/``http_404`` 等）；无状态码说明
    网络层未拿到响应，按耗时区分 ``timeout``（预算耗尽）与 ``connect_error``
    （快速拒绝/断连）。旧实现只给 ``timeout``/``unreachable``，把 3xx/4xx 与
    连接失败混成同一类，排查方向被引向网络层（#6672 实为 403、#3766 为 301→404）。
    """
    if status:
        return f"http_{int(status)}"
    if budget > 0 and elapsed >= max(budget - 0.05, budget * 0.9):
        return "timeout"
    return "connect_error"

def _probe_business_api(base_url: str) -> bool:
    """探测候选基址是否承载业务 API（health → `/api/issues/mine`）。

    Issue #3766：health 不可用时，再用业务 router 真实注册的 `/api/issues/mine`
    端点确认（未授权 401 视为业务 API，301/404/HTML 视为前端接管）。
    Issue #6023：默认链路移除 `/openapi.json`（公网返回 403 HTML，误判不可达）；
    `/api/health` 2xx 即短路判可达，整体预算默认 3s 以覆盖慢 TLS/网关往返。
    结果按基址进程内缓存（TTL 默认 60s），同一任务/多次派发不重复探测；
    每次真实失败累计连续失败次数，驱动日志分级。
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return False
    cached = _cached_probe_result(base)
    if cached is not None:
        return cached[0]
    now = time.monotonic()
    budget = _business_probe_timeout()
    deadline = now + budget
    stages: list[dict] = []
    ok = False
    for stage_name, stage_fn in (("health", _probe_health),
                                 ("issues", _probe_business_issues)):
        remaining = deadline - time.monotonic()
        if remaining < 0.05:
            stages.append({"stage": stage_name, "ok": False, "skipped": True,
                           "elapsed_ms": 0.0, "status": 0,
                           "error_type": "budget_exhausted", "attribution": ""})
            continue
        started = time.monotonic()
        try:
            result = stage_fn(base, remaining)
            ok = bool(result)
            status = int(getattr(result, "status", 0) or 0)
            attribution = getattr(result, "attribution", "")
            error_type = "" if ok else _classify_probe_error(
                time.monotonic() - started, remaining, status=status)
        except Exception as exc:  # noqa: BLE001 - 单阶段异常降级为不可达
            ok = False
            status = 0
            attribution = ""
            error_type = type(exc).__name__
        stages.append({
            "stage": stage_name, "ok": ok, "skipped": False,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "status": status, "error_type": error_type,
            "attribution": attribution,
        })
        if ok:
            break
    detail = {
        "base": base,
        "stages": stages,
        "elapsed_ms": round((time.monotonic() - now) * 1000, 1),
    }
    # 候选级归因（仅整体失败时落 detail）：denied 优先于 frontend_takeover。
    attribution = ""
    for stage in stages:
        stage_attr = stage.get("attribution") or ""
        if stage_attr == "denied":
            attribution = "denied"
            break
        if stage_attr:
            attribution = stage_attr
    if attribution and not ok:
        detail["attribution"] = attribution
    _remember_probe_result(base, ok, detail)
    with _business_probe_lock:
        if ok:
            _business_probe_fail_streak.pop(base, None)
        else:
            _business_probe_fail_streak[base] = _business_probe_fail_streak.get(base, 0) + 1
    return ok

def _should_log_probe_failure(base: str) -> bool:
    """guard 失败日志按基址 60s 固定窗口采样（Issue #6700）。

    键只有基址，不含 trace/runtime：旧键 ``(trace_key, base)`` 的 trace_key 由
    调用点传 runtime_id，每笔任务都是新键，跨任务去重恒失效（1 小时 80 条）。
    复用 ``log_dedupe.WindowDeduper``，与探测结果缓存同窗口，不另造去重机制。
    """
    return _guard_log_deduper.note(f"guard-failed:{base}").emit_full


def _probe_log_level(base: str, streak: int, attribution: str) -> str:
    """失败日志级别：首次失败与升级/归因跃迁为 ERROR，其余折叠为 WARNING。

    去重已把同基址压到每窗口一条，若仍按 ``streak >= 阈值`` 分级，长故障会每窗口
    继续打 ERROR。这里只在首次失败、跨过升级阈值一次、归因改变时升 ERROR，
    持续同一故障保持 WARNING（Issue #6700）。
    """
    threshold = _business_probe_fail_threshold()
    # 与 `_probe_business_api` 的清理路径共用同一锁，避免并发任务下升级/归因状态竞态。
    with _business_probe_lock:
        last_attr = _business_probe_last_attribution.get(base)
        _business_probe_last_attribution[base] = attribution
        if streak <= 1:
            return "error"
        if streak >= threshold and base not in _business_probe_error_announced:
            _business_probe_error_announced.add(base)
            return "error"
    if attribution and last_attr and attribution != last_attr:
        return "error"
    return "warning"


def _format_probe_stages(detail: dict) -> str:
    """把单候选探测明细压成 `stage=result(elapsed)` 串，供结构化日志。

    result 取具体判据（``http_403``/``connect_error``/``timeout``），归因存在时
    并列 ``http_403/denied``，让日志直接读出被拒原因而非泛化 failure。
    """
    stages = detail.get("stages") or []
    if not stages:
        return "stage_detail=unavailable"
    parts = []
    for stage in stages:
        if stage.get("ok"):
            result = "ok"
        elif stage.get("skipped"):
            result = f"skipped:{stage.get('error_type') or 'budget_exhausted'}"
        else:
            result = stage.get("error_type") or "fail"
            if stage.get("attribution"):
                result += f"/{stage['attribution']}"
        parts.append(f"{stage.get('stage')}={result}({stage.get('elapsed_ms', 0)}ms)")
    return "stages=[" + ", ".join(parts) + f"], total={detail.get('elapsed_ms', '?')}ms"


def startup_sample_business_probe(runtime_id: int = 0) -> int:
    """启动期对业务 API 候选链采样一次，可达结果按长 TTL 缓存供任务期复用。

    逐候选探测到首个可达即短路（与任务期判定一致）。可达候选按
    ``GRAPE_BUSINESS_API_PROBE_STARTUP_TTL`` 缓存；不可达候选保留普通 TTL，
    避免一次瞬时失败被固化成长窗口不可达。``GRAPE_BUSINESS_API_GUARD=off``
    或该 TTL 为 0 时不探测、返回 0。返回采样候选数。
    """
    if _business_api_guard_mode() == "off":
        return 0
    ttl = _business_probe_startup_ttl()
    if ttl <= 0:
        return 0
    try:
        explicit = _norm_business_base(_tokens.get_business_api_url_explicit())
        server_url = _norm_business_base(_tokens.get_server_base_url())
        candidates, _local = _business_candidate_chain(runtime_id, explicit, server_url)
    except Exception:
        return 0
    sampled = 0
    for url, source in candidates:
        if not url:
            continue
        ok = _probe_business_api(url)
        if ok:
            cached = _cached_probe_result(url)
            detail = cached[1] if cached else _probe_detail(url)
            _remember_probe_result(url, ok, detail, ttl=ttl)
        _probe_metrics.observe_probe(
            _probe_metrics.OUTCOME_REACHABLE if ok else _probe_metrics.OUTCOME_UNREACHABLE,
            source)
        sampled += 1
        if ok:
            break
    return sampled

def _log_safe(level: str, message: str) -> None:
    """审计/诊断日志尽力而为，不因日志依赖异常影响基址解析。"""
    try:
        from src.kernel.config import log as _log
        getattr(_log, level)(message)
    except Exception:
        pass

def _redact_url(url: str) -> str:
    """日志脱敏：抹掉 userinfo 与 query（可能含 token/密码），保留 scheme+host+path。"""
    if not url:
        return ""
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(url)
        if not parts.netloc:
            # 无 scheme 的显式基址（如 `user:secret@host/api?token=tk`）无法安全
            # 结构化脱敏，整体掩码，避免 userinfo/query 落审计日志。
            return "***"
        host = parts.hostname or ""
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, "***" if parts.query else "", ""))
    except Exception:
        return "***"

_BUSINESS_API_GUARD_ENV = "GRAPE_BUSINESS_API_GUARD"
_BUSINESS_API_GUARD_OFF_VALUES = ("off", "0", "false", "no", "disabled")
_BUSINESS_API_GUARD_STRICT_VALUES = ("strict", "block")


class BusinessApiGuardError(RuntimeError):
    """严格模式下注入地址未通过业务 API 可达性校验（Issue #3766）。"""


def _business_api_guard_mode() -> str:
    """业务 API 注入守护模式：warn（默认，探测+回退+告警）/ off / strict（阻断）。

    Issue #3766：注入地址可能被网关转到 admin 前端（`/api/issues` 301→404）。
    默认 `warn` 优先回退到可验证的候选并告警，避免静默坏地址；`strict` 在无可用
    候选时直接抛错阻断注入（高风险环境显式启用）；`off` 保留 Issue #1731 旧行为。
    """
    value = (os.environ.get(_BUSINESS_API_GUARD_ENV) or "").strip().lower()
    if value in _BUSINESS_API_GUARD_OFF_VALUES:
        return "off"
    if value in _BUSINESS_API_GUARD_STRICT_VALUES:
        return "strict"
    return "warn"


def _norm_business_base(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _url_origin(url: str) -> str:
    """取 URL 的 scheme://host[:port]，用于按唯一 origin 折叠候选（Issue #6700）。"""
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(url or "")
        if not parts.netloc:
            return (url or "").strip()
        return f"{parts.scheme}://{parts.netloc}"
    except Exception:
        return (url or "").strip()


def _business_chain_key(candidates: list[tuple[str, str]]) -> str:
    """候选链的稳定标识：失败日志去重与升级/归因状态共用同一键。

    键取整条候选链（按基址排序），而非本次失败子集——链恢复（任一候选可达）时能用
    同一键清理升级状态，避免恢复后残留键压掉同链二次升级（Issue #6700 QA 复审）。
    """
    return "chain:" + "|".join(sorted(url for url, _source in candidates))


def _select_local_business_base(public_url: str) -> tuple[str, str]:
    """本机/未知 locality 的候选链求值：本机业务端口 → server_base_url → 兜底。

    返回 (基址, 命中来源)；探测失败的候选不认领来源标签，避免审计失真。
    """
    local_base = _local_business_base()
    local_ok = _probe_business_api(local_base)
    _probe_metrics.observe_probe(
        _probe_metrics.OUTCOME_REACHABLE if local_ok else _probe_metrics.OUTCOME_UNREACHABLE,
        "local_business_port")
    if local_ok:
        return local_base, "local_business_port"
    _log_safe(
        "debug",
        "prompt_builder: local business API candidate unreachable "
        f"({_redact_url(local_base)}); falling back to server_base_url")
    public_ok = bool(public_url) and _probe_business_api(public_url)
    if public_url:
        _probe_metrics.observe_probe(
            _probe_metrics.OUTCOME_REACHABLE if public_ok else _probe_metrics.OUTCOME_UNREACHABLE,
            "server_base_url")
    if public_ok:
        return public_url, "server_base_url"
    _log_safe(
        "debug",
        "prompt_builder: no reachable business API candidate "
        f"(local={_redact_url(local_base)}, "
        f"server_base_url={_redact_url(public_url) or '-'}); "
        "falling back to best-effort base")
    # 没有任何候选通过探测：优先保留 server_base_url（运维显式声明），否则用本机业务端口。
    if public_url:
        return public_url, "unreachable_fallback"
    return local_base, "unreachable_fallback"


def _business_candidate_chain(runtime_id: int, explicit: str,
                              server_url: str) -> tuple[list[tuple[str, str]], bool | None]:
    """业务 API 候选链（有序、去重）：显式配置 → 本机业务端口 → server_base_url → 回连地址。

    Issue #3766：`server_base_url` 候选必须取自独立的 `get_server_base_url()`，
    不能用 `get_business_api_url()`——后者在显式 `task_business_api_url` 存在时
    直接返回显式值，会让真正的 server_base_url 被去重丢弃，显式误配为 admin
    前端时永远无法回退到可达的对外基址。

    远程 runtime 只信任显式配置与对外基址（含回连地址），绝不注入本机回环；
    本机/未知 locality 才追加本机业务端口候选。
    """
    local = _runtime_is_local(runtime_id)
    chain = []
    if explicit:
        chain.append((_norm_business_base(explicit), "explicit_config"))
    if local is not False:
        chain.append((_norm_business_base(_local_business_base()), "local_business_port"))
    if server_url:
        chain.append((_norm_business_base(server_url), "server_base_url"))
    try:
        worker_url = _norm_business_base(_tokens.get_worker_connect_url())
        # 仅在显式配置了 worker_connect_url（与 server_base_url 不同）时追加候选；
        # 未配置时 getter 回退 server_base_url，不重复探测。
        if worker_url and worker_url != _norm_business_base(server_url):
            chain.append((worker_url, "worker_connect_url"))
    except Exception as e:  # noqa: BLE001 - 取不到回连地址只丢该候选
        _log_safe("debug", f"business candidate worker_connect_url skipped: {e}")
    seen = set()
    deduped = []
    for url, source in chain:
        if not url or url in seen:
            continue
        seen.add(url)
        deduped.append((url, source))
    return deduped, local


def _resolve_business_base(runtime_id: int = 0) -> tuple[str, str]:
    """求值业务 API 基址并返回 (基址, 命中来源分支)。

    Issue #3766：不再对「显式配置 / 远程 runtime」跳过校验——它们同样可能被
    网关转到 admin 前端。默认按候选链逐个做业务 API 可达性探测，返回首个通过者。
    Issue #6700：全部候选失败时返回 ``("", "degraded")`` 并在日志中告警
    （strict 模式直接阻断）——不再回退到刚被拒绝的候选，那会让调用方误以为注入成功。
    """
    mode = _business_api_guard_mode()
    try:
        explicit = _norm_business_base(_tokens.get_business_api_url_explicit())
        public_url = _norm_business_base(_tokens.get_business_api_url())
        # server_base_url 候选必须独立取值：get_business_api_url 在显式配置存在时
        # 返回显式值，若复用之会丢掉真正的对外基址（Issue #3766 QA 复审）。
        server_url = _norm_business_base(_tokens.get_server_base_url())
        candidates, local = _business_candidate_chain(runtime_id, explicit, server_url)
        if mode == "off":
            # Issue #1731 旧行为：显式配置最高优先且不探测；远程直接使用对外基址。
            if explicit:
                _probe_metrics.observe_probe(_probe_metrics.OUTCOME_GUARD_OFF, "explicit_config")
                return explicit, "explicit_config"
            if local is False:
                _probe_metrics.observe_probe(_probe_metrics.OUTCOME_GUARD_OFF, "server_base_url")
                return public_url, "server_base_url"
            chosen, chosen_source = _select_local_business_base(public_url)
            _probe_metrics.observe_probe(_probe_metrics.OUTCOME_GUARD_OFF, chosen_source)
            return chosen, chosen_source
        failed: list[tuple[str, str, dict]] = []
        max_streak = 0
        attribution = ""
        chain_key = _business_chain_key(candidates)
        # 配置切换产生新链键后旧链键不会被恢复路径回收；每次解析只保留当前链的
        # 升级/归因状态，避免长驻进程随链组合累积，也避免切回旧链时残留的
        # ``announced`` 压掉同链二次升级（Issue #6700 QA 复审）。
        with _business_probe_lock:
            for stale_chain in list(_business_probe_error_announced):
                if stale_chain != chain_key:
                    _business_probe_error_announced.discard(stale_chain)
            for stale_chain in list(_business_probe_last_attribution):
                if stale_chain != chain_key:
                    _business_probe_last_attribution.pop(stale_chain, None)
        for idx, (url, source) in enumerate(candidates):
            ok = _probe_business_api(url)
            _probe_metrics.observe_probe(
                _probe_metrics.OUTCOME_REACHABLE if ok else _probe_metrics.OUTCOME_UNREACHABLE,
                source)
            if ok:
                for _u, _s in candidates[idx + 1:]:
                    _probe_metrics.observe_probe(_probe_metrics.OUTCOME_SKIPPED, _s)
                # 链恢复：清掉该链的升级/归因状态（与 _probe_log_level 同键、同锁），
                # 使同链下一次连续失败到阈值能再次升级 ERROR（Issue #6700 QA 复审）。
                with _business_probe_lock:
                    _business_probe_error_announced.discard(chain_key)
                    _business_probe_last_attribution.pop(chain_key, None)
                return url, source
            detail = _probe_detail(url)
            failed.append((url, source, detail))
            if detail.get("attribution") == "denied":
                attribution = "denied"
            elif not attribution and detail.get("attribution"):
                attribution = detail["attribution"]
            max_streak = max(max_streak, _probe_fail_streak(url))
        if candidates:
            # 全部候选都被本次探测拒绝：不再回退到其中任何一个（那是 no-op，
            # 调用方会以为注入成功）。返回显式 degraded、不注入基址（Issue #6700）。
            stage_detail = " | ".join(
                f"{_redact_url(u)}({s}) {_format_probe_stages(d)}"
                for u, s, d in failed
            ) or "stage_detail=unavailable"
            # checked 段按唯一 origin 打印：同一 origin 的不同 path 只列一次，
            # 避免同一网关换 path 被当成多个独立拒绝点（Issue #6700 QA 复审）。
            _checked_parts = []
            _checked_origins = set()
            for u, s, d in failed:
                origin = _url_origin(u)
                if origin in _checked_origins:
                    continue
                _checked_origins.add(origin)
                _checked_parts.append(
                    f"{_redact_url(origin)}({s}"
                    f"{', ' + d['attribution'] if d.get('attribution') else ''})")
            checked = ", ".join(_checked_parts)
            message = (
                "prompt_builder: business API injection guard failed — no reachable "
                "business API candidate (checked: " + checked
                + f"; {stage_detail}; fail_streak={max_streak}/"
                f"{_business_probe_fail_threshold()}). "
                "No business API base injected (degraded): every candidate was probed "
                "and rejected. Fix task_business_api_url / gateway routing so "
                "/api/issues/mine no longer returns 301→404 (Issue #3766) or "
                "403 access forbidden by rule (Issue #6672)."
            )
            if mode == "strict":
                _probe_metrics.observe_fallback(_probe_metrics.REASON_STRICT_BLOCKED)
                raise BusinessApiGuardError(message)
            # 采样键与升级/归因状态共用整条候选链的稳定标识，使去重窗口与日志聚合
            # 范围一致（Issue #6700 QA 复审）。
            if _should_log_probe_failure(chain_key):
                _log_safe(_probe_log_level(chain_key, max_streak, attribution), message)
            _probe_metrics.observe_fallback(_probe_metrics.REASON_DEGRADED)
            return "", "degraded"
        # 无任何候选（极端配置缺失）：远程 runtime 不得注入本机回环。
        if local is False:
            _probe_metrics.observe_fallback(_probe_metrics.REASON_NO_CANDIDATE)
            return "", "degraded"
        _probe_metrics.observe_fallback(_probe_metrics.REASON_NO_CANDIDATE)
        return "", "degraded"
    except BusinessApiGuardError:
        raise
    except Exception:
        pass
    # 求值异常时仍先探测本机业务端口，避免直接落到 runtime 网关（Issue #1731）。
    try:
        chosen, chosen_source = _select_local_business_base("")
        _probe_metrics.observe_fallback(_probe_metrics.REASON_EXCEPTION_FALLBACK)
        return chosen, chosen_source
    except Exception:
        pass
    # Issue #372 §15.5: 异常 fallback 用 _local_port()，非硬编码 8080
    _probe_metrics.observe_fallback(_probe_metrics.REASON_EXCEPTION_FALLBACK)
    return f"http://localhost:{_local_port()}", "exception_fallback"

def _join_base_prefix(base_url: str, prefix: str) -> str:
    """拼接聚合网关基址与服务前缀（去重斜杠）。"""
    return (base_url or "").rstrip("/") + "/" + (prefix or "").lstrip("/")

def _resolve_service_base(service: str, business_url: str, business_source: str,
                          runtime_url: str, *, gateway: str = "",
                          explicit: str = "") -> tuple[str, str]:
    """解析单服务基址，返回 (url, source)。

    优先级：显式 `task_<service>_api_url` > 聚合网关前缀 > 业务/回连基址回退。
    - vcs / issue 回退业务 API 基址（与 GRAPE_SERVER_URL 同值，但来源单独记录）；
    - a2a 回退 worker 回连基址（RUNTIME_SERVER_URL，控制面语义），不与业务基址混用。
    显式配置不探测、不改写，避免按服务路由被其它基址冒充。网关/显式配置由调用方
    一次解析后透传，避免同一请求重复读取配置。
    """
    if explicit:
        return explicit, f"explicit_{service}_api_url"
    if gateway:
        return (_join_base_prefix(gateway, _SERVICE_GATEWAY_PREFIXES.get(service, "/" + service)),
                f"gateway_prefix_{service}")
    if service == "a2a":
        return (runtime_url or "").rstrip("/"), "runtime_server_url_fallback"
    return (business_url or "").rstrip("/"), f"business_api_fallback:{business_source}"

def _build_service_base_env(business_url: str, business_source: str,
                            runtime_url: str) -> dict:
    """由已解析的业务/回连基址构建三面基址 env（网关只解析一次）。"""
    gateway = ""
    explicit_by_service: dict = {}
    try:
        gateway = _tokens.get_task_gateway_base_url() or ""
    except Exception:
        gateway = ""
    try:
        explicit_by_service = {
            service: (_tokens.get_task_service_api_url_explicit(service) or "")
            for service in _SERVICE_BASE_ENV_KEYS
        }
    except Exception:
        explicit_by_service = {}
    env: dict = {}
    sources: dict = {"business": business_source}
    for service, env_key in _SERVICE_BASE_ENV_KEYS.items():
        url, source = _resolve_service_base(
            service, business_url, business_source, runtime_url,
            gateway=gateway, explicit=explicit_by_service.get(service, ""))
        env[env_key] = url
        sources[service] = source
    if gateway:
        env["GRAPE_GATEWAY_BASE_URL"] = gateway
        sources["gateway"] = "explicit_task_gateway_base_url"
    env["GRAPE_BASE_URL_SOURCES"] = json.dumps(sources, ensure_ascii=False, sort_keys=True)
    return env

def resolve_service_base_env(runtime_id: int = 0) -> dict:
    """解析三面任务基址 env（独立入口，供 worker env 重拉/诊断复用）。"""
    business_url, business_source = _resolve_business_base(runtime_id)
    runtime_url = _resolve_server_url(runtime_id)
    return _build_service_base_env(business_url, business_source, runtime_url)

def resolve_a2a_base_with_source(runtime_id: int = 0) -> tuple[str, str]:
    """A2A 控制面基址及命中来源（Issue #1858 / #3910）。

    与 ``resolve_a2a_base`` 同源，额外返回来源标签，供派发方判断可信度：
    - ``explicit_a2a_api_url`` / ``gateway_prefix_a2a``：运维显式配置或网关前缀，
      可信任，无需可达性探测；
    - ``runtime_server_url_fallback``：回退 ``RUNTIME_SERVER_URL``，四进程下可能落在
      本进程（如 mgmt 38081）而非 A2A 所在进程，派发方必须再做 health + POST /api/a2a
      双重校验。Issue #4345 起 takeover finish 与人工「重派」共用
      ``a2a_dispatch.resolve_a2a_dispatch_target``（候选探测 + 结果分类的单一来源），
      不再各自内联解析后直接 POST。
    回退顺序与 ``source`` 标签保持不变；本函数只做解析，不触发任何网络探测。
    """
    try:
        explicit = _tokens.get_task_service_api_url_explicit("a2a")
        if explicit:
            return explicit.rstrip("/"), "explicit_a2a_api_url"
        gateway = _tokens.get_task_gateway_base_url()
        if gateway:
            return (_join_base_prefix(gateway, _SERVICE_GATEWAY_PREFIXES["a2a"]),
                    "gateway_prefix_a2a")
    except Exception:
        pass
    return (_resolve_server_url(runtime_id) or "").rstrip("/"), "runtime_server_url_fallback"


def resolve_a2a_base(runtime_id: int = 0) -> str:
    """A2A 控制面基址（平台侧 handoff/status 自调用用，Issue #1858）。

    仅解析 A2A 显式配置 > 聚合网关 `/a2a` 前缀 > `RUNTIME_SERVER_URL` 回退，
    不触发业务 API 可达性探测——重派/续办的诊断路径无需业务端点在线。
    """
    return resolve_a2a_base_with_source(runtime_id)[0]



# ===== Issue #1731 / #6023：业务 API 基址可用性探测 =====
# 本机 runtime 场景下 GRAPE_PORT 可能指向 runtime 网关（如 8083），直接把它当作
# 业务基址会让 issues/knowledge/repos 全量 404。返回回环候选前先探测业务端点，
# 失败即跳过并回退 server_base_url。
# 取值依据（Issue #6023 公网实测口径）：
# - 3.0s：公网 TLS 握手 + 网关往返在更小预算下会截断 health 探针并误判不可达。
#   3s 覆盖慢链路，同时仍把最坏等待限制在派发可接受量级。
# - 60s：与仓库内其它事件级缓存（PR 存在性、媒体注入）同量级，覆盖一次派发风暴内复用，
#   又能在端口修好后一分钟内自愈。
# - 64：按「单部署最多几十个候选基址（本机口 + server_base_url + 少数多地址）」取整，
#   超出按最旧淘汰，避免长驻进程无界增长。
# - 3：同一基址连续 3 次真实探测失败才把日志从 WARNING 升为 ERROR（strict 仍直接阻断）。
_BUSINESS_PROBE_DEFAULT_TIMEOUT = 3.0   # 秒；整体探测预算（health → issues 共享）

_BUSINESS_PROBE_DEFAULT_TTL = 60.0      # 秒；同一候选基址的进程内探测结果缓存

_BUSINESS_PROBE_CACHE_MAX = 64          # 缓存条数上限（长驻进程防无界增长）

_BUSINESS_PROBE_FAIL_THRESHOLD = 3      # 同基址连续真实失败次数，达到即升 ERROR

# 启动期采样的长 TTL：可达候选在任务期复用该缓存，过期后才重新探测；
# 每条目自带 TTL，普通探测与启动采样结果共存于同一缓存（Issue #6536）。
# 五源：Spec=暂用值声明（任务期复用窗口，需覆盖典型任务生命周期）；
#       实测=<undecided: 启动采样结果在任务期内的有效时长实测>；
#       推导=600s 覆盖多数任务执行窗口（10min），过期重探测代价低；
#       默认=0.0（关闭——实测缺位，禁止生产路径静默采用未测量默认值）；
#       覆盖=GRAPE_BUSINESS_API_PROBE_STARTUP_TTL（env 可覆盖；设 >0 开启采样）。
_BUSINESS_PROBE_DEFAULT_STARTUP_TTL = 0.0  # 秒；0=关闭启动采样，须 env 显式开启

_business_probe_cache: dict = {}        # base -> (ts, ok, detail, ttl)

_business_probe_fail_streak: dict = {}  # base -> 连续真实探测失败次数

# Issue #6700：guard 失败日志按基址 60s 固定窗口采样（复用 log_dedupe.WindowDeduper）。
# QA B2（Issue #6583）：当前为临时工作值，定案需实测收敛。
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：本批新增（Issue #6700 guard 失败日志去重），非既有配置迁移
#   2. 上游约束：无——本服务自管；不复用 _business_probe_ttl()（其 TTL 可被
#      GRAPE_BUSINESS_PROBE_TTL 覆盖，独立成源，避免去重窗口随探测配置漂移）
#   3. 影响面：guard 失败日志按基址的去重窗口（窗口内同基址重复失败只采样一次）
#   4. 回退路径：无 env 覆盖——模块导入期构造，改值须发版
#   5. 定案证据：<undecided: 需要 guard 失败按基址的触发频率分布测量来收敛窗口
#      （过短→同一基址重复采样丢失降噪收益，过长→新基址失败被误去重）>
_guard_log_deduper = WindowDeduper(window_seconds=60.0)  # <undecided: pending-values>

# Issue #6700：升级告警只在跨过阈值时发一次；归因变化也算状态跃迁。
_business_probe_error_announced: set = set()
_business_probe_last_attribution: dict = {}  # chain_key -> 上次记录的失败归因

_business_probe_lock = threading.Lock()

# 业务 API 可用性探测端点（Issue #3766）：必须是业务 router 真实注册的路径。
# 裸 `/api/issues` 未注册（只有 `/{owner}/{repo}`、`/mine`、`/{issue_id}/...`），
# 会返回路由外 404；`/mine` 未授权返回 401×JSON，可稳定区分业务 API 与前端接管。
_BUSINESS_ISSUES_PROBE_PATH = "/api/issues/mine"

# ===== Issue #1858：按服务基址（业务 VCS/Issue 与控制面 A2A）=====
# 默认按服务注入；可选聚合网关按前缀路由。三面来源均单独记录，不借用
# GRAPE_SERVER_URL 的标签冒充，任务 env 中通过 GRAPE_BASE_URL_SOURCES 可追溯。
_SERVICE_GATEWAY_PREFIXES = {"vcs": "/vcs", "issue": "/issue", "a2a": "/a2a"}

# A2A 派发可信任来源（运维显式配置/网关前缀）；其余来源（runtime_server_url_fallback）
# 需在派发侧做 health + POST /api/a2a 双重校验（Issue #3910）。
A2A_TRUSTED_BASE_SOURCES = ("explicit_a2a_api_url", "gateway_prefix_a2a")
