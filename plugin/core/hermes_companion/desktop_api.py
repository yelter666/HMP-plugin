"""桌面四栏目（智能体 / Hermes Market / 资源库 / 例行任务）REST 代发。

为什么需要这一段（2026-12 实测 Hermes 1.1.0 网关）：
- 手机连的是 canonical WS 子协议，自持方法表里只有 workspace.* 那几条；
  桌面端新版的四个栏目（simplified agents IA：agents / market / library / routines）
  全部走网关的 **REST** `/api/*`，WS RPC 没有对应方法。
- 网关 `/api/*` 认的是 `x-hermes-gateway-ticket`（一次性 `native-http` 票据，
  见 `dashboard_auth/native_http.py`），手机没有、也不该有票据；
  桥在主机用户态，可以每次现换一张、用完即弃（与 `session.delete` 同一先例）。
- 资源库（Library / Artifacts）桌面端**没有**独立 REST：`ArtifactsView` 是拉最近
  一批会话、再逐个会话拉消息，在客户端本地索引产物。这里把同样的聚合搬进桥：
  按最近会话拉消息 → 从转录里刮候选路径（与 iOS `ArtifactCandidates` 同一套规则）
  → 交给 `workspace.list_artifacts(paths=…)` 核存在性/白名单/体积/时间。

安全边界：
- 方法名与每个方法的 query/body 都走白名单；job_id / skill 名等做长度与字符校验，
  不接受调用方给任意 URL 或任意 profile 以外的路径。
- profile 由桥自己从 `/api/profiles/active` 解析；cron 系接口必须显式带 `profile`
  （native-http 票据的 profile 作用域校验，缺了会 403 profile_scope_mismatch）。
- 票据一次性、30s 过期：**每个 HTTP 请求各自取一张**，绝不复用。
- 读操作全部只读；写操作只开放「技能开关/安装/卸载」与「例行任务的
  暂停/恢复/触发/取消/删除/新建」——与移动端四个栏目界面上能点的按钮一一对应。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from . import __version__, workspace

HEADER = "x-hermes-gateway-ticket"
USER_AGENT = f"Hermes-Mobile-Partner/{__version__}"

# 一次桌面调用里多个互不依赖的只读 GET 并发发，把「串行 N 个往返」压成 1 个。
# 每个请求仍各自取票（一次性票据，见模块头「安全边界」）；池是进程级的，
# 只跑这些短命读请求，写操作一律保持串行（部分失败要能按顺序上报）。
_PARALLEL_WORKERS = 8
_POOL_LOCK = threading.Lock()
_POOL: ThreadPoolExecutor | None = None


def _executor() -> ThreadPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadPoolExecutor(max_workers=_PARALLEL_WORKERS,
                                       thread_name_prefix="hc-desktop")
        return _POOL


def _gather(*thunks: Callable[[], Any]) -> list[Any]:
    """并发跑若干个独立 GET，按**传入顺序**返回结果。

    失败时抛出「按传入顺序最早那个」异常：与串行调用看到的错误一致，
    不会因为线程调度把后一个请求的错误抢先报出来。
    """
    if not thunks:
        return []
    if len(thunks) == 1:
        return [thunks[0]()]
    futures = [_executor().submit(fn) for fn in thunks]
    results: list[Any] = []
    error: BaseException | None = None
    for future in futures:
        try:
            results.append(future.result())
        except Exception as exc:  # noqa: BLE001 - 按顺序回抛第一个错误
            results.append(None)
            if error is None:
                error = exc
    if error is not None:
        raise error
    return results

# ---- JSON-RPC 方法名（桥自持）----
METHOD_PROFILES = "desktop.profiles"
METHOD_MARKET = "desktop.market"
METHOD_MARKET_SEARCH = "desktop.market.search"
METHOD_MARKET_TOGGLE = "desktop.market.toggle"
METHOD_MARKET_INSTALL = "desktop.market.install"
METHOD_MARKET_UNINSTALL = "desktop.market.uninstall"
METHOD_ROUTINES = "desktop.routines"
METHOD_ROUTINE_RUNS = "desktop.routine.runs"
METHOD_ROUTINE_ACTION = "desktop.routine.action"
METHOD_ROUTINE_CREATE = "desktop.routine.create"
METHOD_ROUTINE_UPDATE = "desktop.routine.update"
METHOD_LIBRARY = "desktop.library"
METHOD_PROFILE = "desktop.profile"
METHOD_PROFILE_CREATE = "desktop.profile.create"
METHOD_PROFILE_UPDATE = "desktop.profile.update"
METHOD_PROFILE_DELETE = "desktop.profile.delete"
METHOD_PROFILE_SKILL = "desktop.profile.skill"
METHOD_PROFILE_TOOLSET = "desktop.profile.toolset"
# 按智能体列会话（REST `/api/sessions?profile=…`）：多智能体后移动端任务列表的
# stored 来源。WS `session.list` 的 stored 作用域对非默认 profile 实测恒为空。
METHOD_SESSIONS = "desktop.sessions"

METHODS: tuple[str, ...] = (
    METHOD_PROFILES, METHOD_MARKET, METHOD_MARKET_SEARCH, METHOD_MARKET_TOGGLE,
    METHOD_MARKET_INSTALL, METHOD_MARKET_UNINSTALL, METHOD_ROUTINES,
    METHOD_ROUTINE_RUNS, METHOD_ROUTINE_ACTION, METHOD_ROUTINE_CREATE,
    METHOD_ROUTINE_UPDATE,
    METHOD_LIBRARY, METHOD_PROFILE, METHOD_PROFILE_CREATE, METHOD_PROFILE_UPDATE,
    METHOD_PROFILE_DELETE, METHOD_PROFILE_SKILL, METHOD_PROFILE_TOOLSET,
    METHOD_SESSIONS,
)

# 资源库一次最多看多少条会话 / 最终回多少条产物。
LIBRARY_DEFAULT_SESSIONS = 10
LIBRARY_MAX_SESSIONS = 30
LIBRARY_MAX_ITEMS = 120
LIBRARY_MESSAGE_LIMIT = 500

# 字段白名单：只把手机界面要用的字段带出去，别把整个上游对象（几十 KB/条）塞进 WS 帧。
PLUGIN_FIELDS = ("name", "label", "description", "icon", "version", "source", "has_api", "tab")
PLUGIN_HUB_FIELDS = ("name", "version", "description", "source", "runtime_status",
                     "can_remove", "user_hidden", "auth_required", "removed_reason")
SKILL_FIELDS = ("name", "description", "category", "locked", "enabled", "usage", "provenance")
SKILL_HUB_FIELDS = ("name", "description", "source", "identifier", "trust_level",
                    "repo", "category", "installed", "tags")
MCP_FIELDS = ("name", "description", "enabled", "transport", "url", "command",
              "source", "plugin")
JOB_FIELDS = ("id", "name", "prompt", "skills", "model", "provider", "schedule",
              "schedule_display", "repeat", "enabled", "state", "paused_at",
              "paused_reason", "created_at", "next_run_at", "last_run_at",
              "last_status", "last_error", "deliver", "no_agent", "script",
              "profile", "profile_name", "catch_up", "context_from")
# 例行任务编辑窗允许写入的字段（对应桌面端编辑抽屉；其余字段一律拒绝）。
ROUTINE_UPDATE_FIELDS = frozenset({
    "name", "prompt", "schedule", "deliver", "model", "provider",
    "catch_up", "repeat", "context_from",
})
BLUEPRINT_FIELDS = ("key", "title", "description", "category", "tags", "fields",
                    "schedule", "scheduleHuman", "prefill", "command", "source", "plugin")
TARGET_FIELDS = ("id", "name")
RUN_DROP = ("messages", "transcript")
# 会话列表行只带移动端列表要用的字段（REST 行有 60+ 列，整行塞进 WS 帧太重）。
SESSION_LIST_FIELDS = ("id", "title", "display_name", "preview", "model", "cwd", "source",
                       "message_count", "started_at", "last_activity_at", "last_active",
                       "updated_at", "archived", "hidden", "pinned", "profile_name",
                       "runtime_revision", "runtime_generation")
# 智能体属性（详情页）用的裁剪字段：与桌面端「它是谁 / 它如何思考 / 它能用什么 / 它如何自主工作」对齐。
TOOLSET_FIELDS = ("name", "label", "description", "enabled", "available", "configured", "tools")
AGENT_JOB_FIELDS = ("id", "name", "schedule", "schedule_display", "enabled", "state",
                    "next_run_at", "last_run_at", "last_status", "last_error", "deliver")
PLATFORM_FIELDS = ("id", "name", "enabled", "configured", "home_channel", "state")
MODEL_PROVIDER_FIELDS = ("slug", "name", "is_current", "authenticated", "models")
USAGE_FIELDS = ("total_input", "total_output", "total_cache_read", "total_reasoning",
                "total_estimated_cost", "total_actual_cost", "total_sessions", "total_api_calls")
PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
# 全新 profile 的创建会让网关预置默认插件（网关侧超时 120s），HTTP 客户端不能按 15s 掐断。
PROFILE_CREATE_TIMEOUT = 180.0
PROFILE_DELETE_TIMEOUT = 30.0
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

ROUTINE_ACTIONS = {
    "pause": "POST",
    "resume": "POST",
    "trigger": "POST",
    "cancel": "POST",
    "delete": "DELETE",
}


class DesktopApiError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def error_frame(msg_id: Any, code: str, message: str, method: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": message,
            "data": {"code": code, "method": method, "source": "hermes-mobile-partner-bridge"},
        },
    }


HttpCall = Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any]]
MintTicket = Callable[[], str]
# mint_scoped(profile | None, purpose) -> ticket：按目标 profile / 用途取票（native-http /
# native-profile-create / native-profile-registry）。桥在 bridge.py 里接 TicketBroker.mint。
ProfileMint = Callable[[str | None, str], str]
ConfigureFn = Callable[[str, dict[str, Any]], Any]


def urllib_call(method: str, url: str, headers: dict[str, str],
                body: bytes | None, timeout: float = 15.0) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, (json.loads(raw) if raw else {})
        except ValueError:
            return exc.code, {"detail": raw[:300]}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DesktopApiError("GATEWAY_UNREACHABLE", f"连接主机网关失败：{exc}") from exc


def _detail_text(payload: Any, status: int) -> str:
    text = ""
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, dict):
            text = str(detail.get("message") or detail.get("code") or detail)
        elif isinstance(detail, str):
            text = detail
        if not text:
            error = payload.get("error")
            if isinstance(error, dict):
                text = str(error.get("message") or error.get("code") or "")
            elif isinstance(error, str):
                text = error
            if not text:
                text = str(payload.get("message") or "")
    if not text:
        text = f"HTTP {status}"
    return text[:200]


class _Client:
    """一次操作一个客户端：现取票、现发请求，票据不跨请求复用。"""

    def __init__(self, api_origin: str, mint_ticket: MintTicket,
                 http: HttpCall = urllib_call, *,
                 mint_scoped: "ProfileMint | None" = None) -> None:
        self.origin = (api_origin or "").rstrip("/")
        self.mint_ticket = mint_ticket
        self.http = http
        self.mint_scoped = mint_scoped
        self.profile: str | None = None

    def _ticket(self, scope: str | None, purpose: str) -> str:
        if self.mint_scoped is not None:
            return self.mint_scoped(scope, purpose)
        return self.mint_ticket()

    def request(self, method: str, path: str,
                params: dict[str, Any] | None = None,
                body: dict[str, Any] | None = None,
                *, allow_404: bool = False,
                scope: str | None = None, purpose: str = "native-http",
                timeout: float | None = None) -> Any:
        if not self.origin:
            raise DesktopApiError("GATEWAY_UNAVAILABLE", "网关未就绪，请稍后重试")
        url = self.origin + path
        if params:
            query = {k: v for k, v in params.items() if v is not None}
            if query:
                url += "?" + urllib.parse.urlencode(query)
        headers = {HEADER: self._ticket(scope, purpose)}
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode()
        if timeout is not None:
            try:
                status, payload = self.http(method, url, headers, data, timeout=timeout)
            except TypeError:
                # 测试替身只实现 4 参调用：退回默认超时，不影响断言语义。
                status, payload = self.http(method, url, headers, data)
        else:
            status, payload = self.http(method, url, headers, data)
        if 200 <= status < 300:
            return payload
        if allow_404 and status == 404:
            return {}
        raise DesktopApiError("UPSTREAM_REFUSED", f"主机拒绝了请求：{_detail_text(payload, status)}")

    def get(self, path: str, params: dict[str, Any] | None = None,
            *, allow_404: bool = False, scope: str | None = None) -> Any:
        return self.request("GET", path, params, None, allow_404=allow_404, scope=scope)

    def resolve_profile(self, explicit: Any = None) -> str:
        if isinstance(explicit, str) and explicit.strip() and len(explicit.strip()) <= 64:
            self.profile = explicit.strip()
            return self.profile
        if self.profile:
            return self.profile
        data = self.get("/api/profiles/active")
        name = ""
        if isinstance(data, dict):
            for key in ("active", "current", "profile", "name"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    name = value.strip()
                    break
        self.profile = name or "default"
        return self.profile


def _pick(obj: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(obj, dict):
        return {}
    return {key: obj[key] for key in fields if key in obj}


def _rows(raw: Any, key: str) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get(key), list):
        return raw[key]
    return []


def _clean_name(value: Any, field: str, *, max_len: int = 128) -> str:
    if not isinstance(value, str):
        raise DesktopApiError("BAD_ARG", f"缺少 {field}")
    text = value.strip()
    if not text or len(text) > max_len or any(ch in text for ch in "/\\?#\n\r"):
        raise DesktopApiError("BAD_ARG", f"{field} 无效")
    return text


def _clean_text(value: Any, field: str, *, max_len: int, required: bool = False) -> str:
    if value is None:
        if required:
            raise DesktopApiError("BAD_ARG", f"缺少 {field}")
        return ""
    if not isinstance(value, str):
        raise DesktopApiError("BAD_ARG", f"{field} 必须是文本")
    text = value.strip()
    if required and not text:
        raise DesktopApiError("BAD_ARG", f"{field} 不能为空")
    if len(text) > max_len:
        raise DesktopApiError("BAD_ARG", f"{field} 过长")
    return text


# ---------------------------------------------------------------- 智能体（Agents）
def profiles(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
             *, http: HttpCall = urllib_call) -> dict[str, Any]:
    """`GET /api/profiles` + 活动 profile + SOUL 摘要。

    桌面端「智能体」页是 profile 视图：列出所有 profile（模型/技能数/网关状态），
    点进去看它的 SOUL 与委派路由。这里一次把三样一起带回，页面打开只发一次请求。
    """
    client = _Client(api_origin, mint_ticket, http)
    # 列表与「当前活动 profile」互不依赖：并发取，省一个往返（第三个 soul 依赖 active）。
    listing, active_raw = _gather(
        lambda: client.get("/api/profiles"),
        lambda: client.get("/api/profiles/active"),
    )
    rows = _rows(listing, "profiles")
    active = ""
    if isinstance(active_raw, dict):
        for key in ("active", "current"):
            value = active_raw.get(key)
            if isinstance(value, str) and value.strip():
                active = value.strip()
                break
    if not active:
        for row in rows:
            if isinstance(row, dict) and row.get("is_default"):
                active = str(row.get("name") or "")
                break
    soul: dict[str, Any] = {"name": active, "content": "", "exists": False}
    if active:
        raw_soul = client.get(f"/api/profiles/{urllib.parse.quote(active, safe='')}/soul")
        if isinstance(raw_soul, dict):
            soul = {
                "name": active,
                "content": str(raw_soul.get("content") or ""),
                "exists": bool(raw_soul.get("exists")),
            }
    return {"profiles": rows, "active": active, "soul": soul}


# ---------------------------------------------------------------- Hermes Market
def market(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
           *, http: HttpCall = urllib_call) -> dict[str, Any]:
    """插件 / 技能 / MCP 三块一次拿全（对应桌面端 Hermes Market 页）。"""
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    q = {"profile": profile}
    # 五块内容互不依赖：并发取（原来串行 5 个往返，页面要等 5 个 RTT 才满）。
    plugins_raw, plugin_hub_raw, skills_raw, skill_hub_raw, mcp_raw = _gather(
        lambda: client.get("/api/dashboard/plugins", q),
        lambda: client.get("/api/dashboard/plugins/hub", q),
        lambda: client.get("/api/skills", q),
        lambda: client.get("/api/skills/hub/official", q),
        lambda: client.get("/api/mcp/servers", q),
    )
    plugins = [_pick(p, PLUGIN_FIELDS) for p in _rows(plugins_raw, "plugins")]
    plugin_hub = [_pick(p, PLUGIN_HUB_FIELDS) for p in _rows(plugin_hub_raw, "plugins")]
    skills = [_pick(s, SKILL_FIELDS) for s in _rows(skills_raw, "skills")]
    skill_hub = [_pick(s, SKILL_HUB_FIELDS) for s in _rows(skill_hub_raw, "skills")]
    mcp = [_pick(m, MCP_FIELDS) for m in _rows(mcp_raw, "servers")]
    return {
        "profile": profile,
        "plugins": plugins,
        "plugin_hub": plugin_hub,
        "skills": skills,
        "skill_hub": skill_hub,
        "mcp_servers": mcp,
    }


def market_search(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                  *, http: HttpCall = urllib_call) -> dict[str, Any]:
    params = params or {}
    query = _clean_text(params.get("q"), "q", max_len=80, required=True)
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    raw = client.get("/api/skills/hub/search", {"q": query, "profile": profile})
    results = [_pick(r, SKILL_HUB_FIELDS) for r in _rows(raw, "results")]
    body = raw if isinstance(raw, dict) else {}
    return {
        "q": query,
        "profile": profile,
        "results": results,
        "source_counts": body.get("source_counts") or {},
        "timed_out": bool(body.get("timed_out")),
    }


def market_toggle(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                  *, http: HttpCall = urllib_call) -> dict[str, Any]:
    params = params or {}
    name = _clean_name(params.get("name"), "name")
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise DesktopApiError("BAD_ARG", "enabled 必须是布尔值")
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    raw = client.request("PUT", "/api/skills/toggle", {"profile": profile},
                         {"name": name, "enabled": enabled})
    result = dict(raw) if isinstance(raw, dict) else {}
    result.setdefault("ok", True)
    result["name"] = name
    result["enabled"] = enabled
    return result


def market_install(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                   *, http: HttpCall = urllib_call) -> dict[str, Any]:
    params = params or {}
    identifier = _clean_text(params.get("identifier"), "identifier", max_len=200, required=True)
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    raw = client.request("POST", "/api/skills/hub/install", {"profile": profile},
                         {"identifier": identifier})
    result = dict(raw) if isinstance(raw, dict) else {}
    result.setdefault("ok", True)
    result["identifier"] = identifier
    return result


def market_uninstall(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                     *, http: HttpCall = urllib_call) -> dict[str, Any]:
    params = params or {}
    name = _clean_name(params.get("name"), "name")
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    raw = client.request("POST", "/api/skills/hub/uninstall", {"profile": profile},
                         {"name": name})
    result = dict(raw) if isinstance(raw, dict) else {}
    result.setdefault("ok", True)
    result["name"] = name
    return result


# ---------------------------------------------------------------- 例行任务（Routines）
def routines(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
             *, http: HttpCall = urllib_call) -> dict[str, Any]:
    """任务列表 + 蓝图 + 投递目标。cron 系接口必须显式带 profile。"""
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    q = {"profile": profile}
    jobs_raw, blueprints_raw, targets_raw = _gather(
        lambda: client.get("/api/cron/jobs", q),
        lambda: client.get("/api/cron/blueprints", q),
        lambda: client.get("/api/cron/delivery-targets", q),
    )
    jobs = [_job_row(j) for j in _rows(jobs_raw, "jobs")]
    blueprints = [_pick(b, BLUEPRINT_FIELDS) for b in _rows(blueprints_raw, "blueprints")]
    targets = [_pick(t, TARGET_FIELDS) for t in _rows(targets_raw, "targets")]
    return {
        "profile": profile,
        "jobs": jobs,
        "blueprints": blueprints,
        "targets": targets,
    }


def routine_runs(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                 *, http: HttpCall = urllib_call) -> dict[str, Any]:
    params = params or {}
    job_id = _clean_name(params.get("job_id"), "job_id")
    raw_limit = params.get("limit")
    limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 10
    limit = max(1, min(limit, 50))
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    raw = client.get(f"/api/cron/jobs/{urllib.parse.quote(job_id, safe='')}/runs",
                     {"profile": profile, "limit": limit})
    body = raw if isinstance(raw, dict) else {}
    runs = []
    for run in _rows(body, "runs"):
        if isinstance(run, dict):
            runs.append({k: v for k, v in run.items() if k not in RUN_DROP})
    return {"job_id": job_id, "runs": runs, "limit": limit}


def routine_action(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                   *, http: HttpCall = urllib_call) -> dict[str, Any]:
    params = params or {}
    job_id = _clean_name(params.get("job_id"), "job_id")
    action = params.get("action")
    method = ROUTINE_ACTIONS.get(action) if isinstance(action, str) else None
    if method is None:
        raise DesktopApiError("BAD_ARG", f"不支持的任务操作：{action}")
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    path = f"/api/cron/jobs/{urllib.parse.quote(job_id, safe='')}"
    if action != "delete":
        path += f"/{action}"
    client.request(method, path, {"profile": profile})
    return {"ok": True, "action": action, "job_id": job_id}


def _job_row(job: Any) -> dict[str, Any]:
    """任务行白名单裁剪 + 派生「是否正在运行」（桌面端 isLive 同规则）。

    网关的任务 JSON 里 `state` 是生命周期（scheduled/paused/completed），运行中的
    事实在 `latest_execution.status`（claimed/running）或 `live_execution` 上；只把
    这两个大对象裁成一个布尔值 `live`，不把执行记录整段塞进帧。
    """
    picked = _pick(job, JOB_FIELDS)
    latest = job.get("latest_execution") if isinstance(job, dict) else None
    status = latest.get("status") if isinstance(latest, dict) else ""
    picked["live"] = status in ("claimed", "running") or bool(
        job.get("live_execution") if isinstance(job, dict) else None)
    return picked


def _routine_updates(raw: Any) -> dict[str, Any]:
    """校验编辑窗提交的 `updates`：只收白名单字段，类型不对当场拒绝。"""
    if not isinstance(raw, dict) or not raw:
        raise DesktopApiError("BAD_ARG", "updates 必须是非空对象")
    unknown = sorted(set(raw) - ROUTINE_UPDATE_FIELDS)
    if unknown:
        raise DesktopApiError("BAD_ARG", f"不允许更新的字段：{', '.join(unknown)}")
    out: dict[str, Any] = {}
    if "name" in raw:
        out["name"] = _clean_text(raw.get("name"), "name", max_len=200)
    if "prompt" in raw:
        prompt = _clean_text(raw.get("prompt"), "prompt", max_len=20000)
        if not prompt:
            raise DesktopApiError("BAD_ARG", "prompt 不能为空")
        out["prompt"] = prompt
    if "schedule" in raw:
        out["schedule"] = _clean_text(raw.get("schedule"), "schedule", max_len=200, required=True)
    if "deliver" in raw:
        out["deliver"] = _clean_text(raw.get("deliver"), "deliver", max_len=100) or "local"
    if "model" in raw:
        out["model"] = _clean_text(raw.get("model"), "model", max_len=120) or None
    if "provider" in raw:
        out["provider"] = _clean_text(raw.get("provider"), "provider", max_len=80) or None
    if "catch_up" in raw:
        catch_up = raw.get("catch_up")
        if catch_up is not None and not isinstance(catch_up, bool):
            raise DesktopApiError("BAD_ARG", "catch_up 必须是布尔值或 null")
        out["catch_up"] = catch_up
    if "repeat" in raw:
        repeat = raw.get("repeat")
        if repeat is not None and (
            isinstance(repeat, bool) or not isinstance(repeat, int) or repeat <= 0
        ):
            raise DesktopApiError("BAD_ARG", "repeat 必须是正整数或 null")
        out["repeat"] = repeat
    if "context_from" in raw:
        context = raw.get("context_from")
        if context is None:
            out["context_from"] = None
        elif (isinstance(context, list) and len(context) <= 10
              and all(isinstance(item, str) for item in context)):
            out["context_from"] = [item.strip() for item in context if item.strip()]
        else:
            raise DesktopApiError("BAD_ARG", "context_from 必须是字符串数组")
    return out


def routine_update(api_origin: str, mint_ticket: MintTicket,
                   params: dict[str, Any] | None = None, *,
                   http: HttpCall = urllib_call) -> dict[str, Any]:
    """编辑例行任务：`PUT /api/cron/jobs/{job_id}?profile=<profile>`。"""
    params = params or {}
    job_id = _clean_name(params.get("job_id"), "job_id")
    updates = _routine_updates(params.get("updates"))
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    raw = client.request("PUT", f"/api/cron/jobs/{urllib.parse.quote(job_id, safe='')}",
                         {"profile": profile}, {"updates": updates})
    job = raw.get("job", raw) if isinstance(raw, dict) else raw
    return {
        "ok": True,
        "job_id": job_id,
        "updated": sorted(updates.keys()),
        "job": _job_row(job) if isinstance(job, dict) else {},
    }


def routine_create(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
                   *, http: HttpCall = urllib_call) -> dict[str, Any]:
    """从蓝图实例化（`blueprint` + `values`）或直接建一条任务（字段白名单）。"""
    params = params or {}
    q: dict[str, Any] = {}
    blueprint: str | None = None
    values: dict[str, Any] = {}
    body: dict[str, Any] = {}
    if params.get("blueprint") is not None:
        blueprint = _clean_name(params.get("blueprint"), "blueprint")
        raw_values = params.get("values")
        if raw_values is None:
            raw_values = {}
        if not isinstance(raw_values, dict):
            raise DesktopApiError("BAD_ARG", "values 必须是对象")
        if len(json.dumps(raw_values, ensure_ascii=False)) > 8000:
            raise DesktopApiError("BAD_ARG", "values 过大")
        values = raw_values
    else:
        body = {
            "schedule": _clean_text(params.get("schedule"), "schedule", max_len=200, required=True),
            "prompt": _clean_text(params.get("prompt"), "prompt", max_len=20000),
            "name": _clean_text(params.get("name"), "name", max_len=200),
        }
        if params.get("deliver") is not None:
            body["deliver"] = _clean_text(params.get("deliver"), "deliver", max_len=100) or "local"
        if params.get("model") is not None:
            model = _clean_text(params.get("model"), "model", max_len=120)
            if model:
                body["model"] = model
        if params.get("timezone") is not None:
            tz = _clean_text(params.get("timezone"), "timezone", max_len=80)
            if tz:
                body["timezone"] = tz
        if params.get("repeat") is not None:
            repeat = params.get("repeat")
            if isinstance(repeat, bool) or not isinstance(repeat, (int, str)):
                raise DesktopApiError("BAD_ARG", "repeat 必须是数字或文本")
            body["repeat"] = repeat
        if params.get("skills") is not None:
            skills = params.get("skills")
            if not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
                raise DesktopApiError("BAD_ARG", "skills 必须是字符串数组")
            body["skills"] = [s.strip() for s in skills if s.strip()][:20]
        if params.get("paused") is not None:
            paused = params.get("paused")
            if not isinstance(paused, bool):
                raise DesktopApiError("BAD_ARG", "paused 必须是布尔值")
            body["paused"] = paused

    # 参数全部校验完才碰网络：坏参数不该白发一次 profile 查询。
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    q = {"profile": profile}
    if blueprint is not None:
        raw = client.request("POST", "/api/cron/blueprints/instantiate", q,
                             {"blueprint": blueprint, "values": values})
        job = raw.get("job", raw) if isinstance(raw, dict) else raw
        return {"ok": True, "job": job, "blueprint": blueprint}
    raw = client.request("POST", "/api/cron/jobs", q, body)
    return {"ok": True, "job": raw}


# ---------------------------------------------------------------- 资源库（Library）
# 与 iOS `ArtifactCandidates` / `MediaMarkers` 同一套规则：只做「提名」，是否真实
# 存在 / 白名单 / 在 home 内一律交给 workspace.list_artifacts(paths=…) 核。
_PATH_RE = re.compile(r"(?:~/|/)[^\s\"'`<>|()\[\]，。；：、（）【】]+")
_MEDIA_RE = re.compile(r"MEDIA:(\S+)", re.IGNORECASE)
_EDGE = " \t\n\"'`,;)]}"
_TRAILING = "。，、；：！？…—,.!?;:)]}）】》」』\"'"
MAX_CANDIDATES = 200


def _consider(raw: str, found: list[str], seen: set[str]) -> None:
    if len(found) >= MAX_CANDIDATES:
        return
    text = raw.strip(_EDGE)
    if len(text) <= 2 or len(text) >= 1024:
        return
    if "//" in text or "..." in text:
        return
    ext = text.rsplit(".", 1)[-1].lower() if "." in text.rsplit("/", 1)[-1] else ""
    if ext not in workspace.ARTIFACT_EXTS:
        return
    if text in seen:
        return
    seen.add(text)
    found.append(text)


def _strings_in(value: Any, depth: int = 0) -> list[str]:
    if depth >= 6:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_strings_in(item, depth + 1))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_strings_in(item, depth + 1))
        return out
    return []


def extract_candidates(messages: Any) -> list[str]:
    """从一批会话消息里刮出产物候选路径（顺序稳定：MEDIA 优先、工具参数随后）。"""
    found: list[str] = []
    seen: set[str] = set()
    if not isinstance(messages, list):
        return found
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        texts: list[str] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
        if message.get("text") and isinstance(message.get("text"), str):
            texts.append(message["text"])

        # 1) 正文里的 MEDIA: 附件标记（作者显式交付）
        for text in texts:
            if "MEDIA:" not in text and "media:" not in text.lower():
                continue
            for match in _MEDIA_RE.finditer(text):
                raw = match.group(1).rstrip(_TRAILING)
                _consider(raw, found, seen)

        # 2) 工具调用参数 / 工具消息参数里的路径
        tool_like = (message.get("role") == "tool"
                     or message.get("display_kind") == "tool"
                     or bool(message.get("tool_name") or message.get("name")))
        args_values: list[Any] = []
        if tool_like:
            if message.get("args") is not None:
                args_values.append(message.get("args"))
            if message.get("tool_calls") is not None:
                args_values.append(message.get("tool_calls"))
            if isinstance(message.get("tool_name"), str) or message.get("role") == "tool":
                # 工具结果正文里也常带写入路径（例如「Saved to …」）；只扫工具行。
                args_values.extend(texts)
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                args_values.append(fn.get("arguments") if isinstance(fn, dict) else None)
        for value in args_values:
            if value is None:
                continue
            if isinstance(value, str):
                parsed: Any = value
                stripped = value.strip()
                if stripped.startswith("{") or stripped.startswith("["):
                    try:
                        parsed = json.loads(stripped)
                    except ValueError:
                        parsed = value
                strings = [value] if isinstance(parsed, str) else _strings_in(parsed)
            else:
                strings = _strings_in(value)
            for text in strings:
                if "/" not in text:
                    continue
                for match in _PATH_RE.finditer(text):
                    _consider(match.group(0), found, seen)
    return found


def _visible_artifact_path(path: Any) -> bool:
    """资源库要的是「交付物」：路径里只要有一段隐藏目录（.hermes/.config/.cache…）
    就跳过——配置、凭据、日志与缓存不是用户在资源库里想翻的东西。"""
    if not isinstance(path, str) or not path:
        return False
    parts = path.split("/")
    # 绝对路径首段为空串；文件名（最后一段）由 workspace 的隐藏文件规则管。
    return not any(part.startswith(".") for part in parts[1:-1])


def _session_meta(row: dict[str, Any]) -> dict[str, Any]:
    sid = row.get("id")
    title = row.get("title") or row.get("display_name") or row.get("preview") or ""
    if not isinstance(title, str):
        title = ""
    updated = row.get("last_active") or row.get("last_activity_at") or row.get("updated_at")
    if not isinstance(updated, (int, float)) or isinstance(updated, bool):
        updated = 0.0
    return {
        "id": sid,
        "title": title.strip()[:120] or "未命名会话",
        "updated_at": float(updated),
        "message_count": row.get("message_count") if isinstance(row.get("message_count"), int) else 0,
        "model": row.get("model") if isinstance(row.get("model"), str) else "",
    }


def library(api_origin: str, mint_ticket: MintTicket, params: dict[str, Any] | None = None,
            *, http: HttpCall = urllib_call) -> dict[str, Any]:
    """按最近会话聚合产物（桌面端 `ArtifactsView` 同款做法，在桥里做）。"""
    params = params or {}
    raw_limit = params.get("limit")
    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool):
        sessions_limit = max(1, min(raw_limit, LIBRARY_MAX_SESSIONS))
    else:
        sessions_limit = LIBRARY_DEFAULT_SESSIONS
    client = _Client(api_origin, mint_ticket, http)
    profile = client.resolve_profile()
    listing = client.get("/api/sessions", {
        "limit": sessions_limit, "order": "recent", "profile": profile,
    })
    eligible: list[tuple[str, dict[str, Any]]] = []
    for row in _rows(listing, "sessions"):
        if not isinstance(row, dict):
            continue
        if row.get("archived") or row.get("hidden"):
            continue
        sid = row.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        eligible.append((sid, row))
    # 每个会话的消息都要各自一个 GET：原来串行 N 个往返（默认 10、最多 30），
    # 现在一次并发取回；候选提取、去重与截断仍按原顺序走，结果与串行完全一致。
    message_raws = _gather(*[
        (lambda sid=sid: client.get(
            f"/api/sessions/{urllib.parse.quote(sid, safe='')}/messages",
            {"order": "oldest", "include_compacted": "true",
             "profile": profile, "limit": LIBRARY_MESSAGE_LIMIT},
            allow_404=True))
        for sid, _row in eligible
    ])
    sessions: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    truncated = False
    for (sid, row), messages_raw in zip(eligible, message_raws):
        meta = _session_meta(row)
        sessions.append(meta)
        messages = messages_raw.get("messages") if isinstance(messages_raw, dict) else []
        candidates = [c for c in extract_candidates(messages) if c not in seen_paths]
        if not candidates:
            continue
        checked = workspace.list_artifacts({"paths": candidates, "limit": 60})
        for entry in checked.get("entries", []):
            path = entry.get("path")
            if not isinstance(path, str) or path in seen_paths:
                continue
            if not _visible_artifact_path(path):
                continue
            seen_paths.add(path)
            item = dict(entry)
            item["session_id"] = sid
            item["session_title"] = meta["title"]
            item["session_updated_at"] = meta["updated_at"]
            items.append(item)
            if len(items) >= LIBRARY_MAX_ITEMS:
                truncated = True
                break
        if truncated:
            break
    items.sort(key=lambda row: row.get("mtime") or 0, reverse=True)
    return {
        "profile": profile,
        "sessions": sessions,
        "items": items,
        "count": len(items),
        "truncated": truncated,
    }


# ---------------------------------------------------------------- 智能体详情 / 新建 / 编辑 / 删除
def _profile_name(value: Any, field: str = "name") -> str:
    if not isinstance(value, str):
        raise DesktopApiError("BAD_ARG", f"缺少 {field}")
    text = value.strip()
    if not PROFILE_NAME_RE.match(text):
        raise DesktopApiError("BAD_ARG", f"{field} 只能用小写字母、数字、连字符或下划线")
    return text


def _clean_color(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DesktopApiError("BAD_ARG", "color 必须是 #RRGGBB")
    text = value.strip()
    if not text:
        return ""
    if not COLOR_RE.match(text):
        raise DesktopApiError("BAD_ARG", "color 必须是 #RRGGBB")
    return text.lower()


def _bool_param(params: dict[str, Any], key: str, default: bool = False) -> bool:
    value = params.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise DesktopApiError("BAD_ARG", f"{key} 必须是布尔值")
    return value


def _has(params: dict[str, Any], key: str) -> bool:
    return key in params and params.get(key) is not None


def _clean_multiline(value: Any, field: str, *, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DesktopApiError("BAD_ARG", f"{field} 必须是文本")
    if len(value) > max_len:
        raise DesktopApiError("BAD_ARG", f"{field} 过长")
    return value


def _find_profile_row(client: _Client, name: str) -> dict[str, Any]:
    listing = client.get("/api/profiles")
    for row in _rows(listing, "profiles"):
        if isinstance(row, dict) and row.get("name") == name:
            return row
    raise DesktopApiError("NOT_FOUND", f"智能体 {name} 不存在")


def _bots_meta(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    ui_meta = row.get("ui_meta")
    bots = ui_meta.get("hermes-bots") if isinstance(ui_meta, dict) else None
    return dict(bots) if isinstance(bots, dict) else {}


def _merge_bots(existing: dict[str, Any], display_name: str | None,
                color: str | None) -> dict[str, Any]:
    """合并桌面端 ``ui_meta.hermes-bots``：显示名称 -> title，颜色 -> color。

    桌面端把头像/颜色/显示名存成同一个 map（shape/color/imageKind/title/created），
    整块覆盖写。这里先读现有值再合并，避免把桌面端已有的头像字段冲掉。
    """
    bots = dict(existing or {})
    if display_name is not None:
        title = display_name.strip()
        if title:
            bots["title"] = title
        else:
            bots.pop("title", None)
    if color is not None:
        if color:
            bots["color"] = color
            bots.setdefault("shape", "circle")
            bots.setdefault("imageKind", "shape")
        else:
            bots.pop("color", None)
    bots.setdefault("created", int(time.time() * 1000))
    return bots


def _configure_ui(configure: ConfigureFn | None, name: str,
                  bots: dict[str, Any]) -> None:
    if configure is None:
        raise DesktopApiError("GATEWAY_UNAVAILABLE", "主机不支持写入显示名称/颜色")
    configure(name, {"hermes-bots": bots})


def profile_detail(api_origin: str, mint_ticket: MintTicket,
                   params: dict[str, Any] | None = None, *,
                   http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                   configure: ConfigureFn | None = None) -> dict[str, Any]:
    """一个智能体的全部属性（`desktop.profile`）。"""
    params = params or {}
    name = _profile_name(params.get("name"))
    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    row = _find_profile_row(client, name)
    quoted = urllib.parse.quote(name, safe="")
    q = {"profile": name}
    # 十块属性互不依赖：并发取（原来串行 10 个往返，智能体详情页要等满 10 个 RTT）。
    (soul_raw, skills_raw, toolsets_raw, mcp_raw, plugins_raw, routines_raw,
     memory_raw, usage_raw, platforms_raw, models_raw) = _gather(
        lambda: client.get(f"/api/profiles/{quoted}/soul", scope=name),
        lambda: client.get("/api/skills", q, scope=name),
        lambda: client.get("/api/tools/toolsets", q, scope=name),
        lambda: client.get("/api/mcp/servers", q, scope=name),
        lambda: client.get("/api/dashboard/plugins", q, scope=name),
        lambda: client.get("/api/cron/jobs", q, scope=name),
        lambda: client.get("/api/memory", q, scope=name),
        lambda: client.get("/api/analytics/usage", q, scope=name),
        lambda: client.get("/api/messaging/platforms", q, scope=name),
        lambda: client.get("/api/model/options", q, scope=name),
    )
    soul = {
        "name": name,
        "content": str(soul_raw.get("content") or "") if isinstance(soul_raw, dict) else "",
        "exists": bool(soul_raw.get("exists")) if isinstance(soul_raw, dict) else False,
    }
    skills = [_pick(s, SKILL_FIELDS) for s in _rows(skills_raw, "skills")]
    toolsets = [_pick(t, TOOLSET_FIELDS) for t in _rows(toolsets_raw, "toolsets")]
    mcp = [_pick(m, MCP_FIELDS) for m in _rows(mcp_raw, "servers")]
    plugins = [_pick(p, PLUGIN_FIELDS) for p in _rows(plugins_raw, "plugins")]
    routines = [_pick(j, AGENT_JOB_FIELDS) for j in _rows(routines_raw, "jobs")]
    memory: dict[str, Any] = {}
    if isinstance(memory_raw, dict):
        memory = _pick(memory_raw, ("active", "builtin_files"))
        memory["providers"] = [
            str(p.get("name") or p.get("id"))
            for p in (memory_raw.get("providers") or [])
            if isinstance(p, dict) and (p.get("name") or p.get("id"))
        ]
    totals_raw = usage_raw.get("totals") if isinstance(usage_raw, dict) else {}
    usage = {
        "totals": _pick(totals_raw if isinstance(totals_raw, dict) else {}, USAGE_FIELDS),
        "period_days": usage_raw.get("period_days") if isinstance(usage_raw, dict) else None,
    }
    platforms = [_pick(p, PLATFORM_FIELDS) for p in _rows(platforms_raw, "platforms")]
    providers = [_pick(p, MODEL_PROVIDER_FIELDS) for p in _rows(models_raw, "providers")]
    return {
        "profile": row,
        "soul": soul,
        "skills": skills,
        "toolsets": toolsets,
        "mcp_servers": mcp,
        "plugins": plugins,
        "routines": routines,
        "memory": memory,
        "usage": usage,
        "platforms": platforms,
        "models": {"providers": providers},
    }


def profile_create(api_origin: str, mint_ticket: MintTicket,
                   params: dict[str, Any] | None = None, *,
                   http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                   configure: ConfigureFn | None = None) -> dict[str, Any]:
    """新建智能体：`POST /api/profiles`（native-profile-create 票）。"""
    params = params or {}
    name = _profile_name(params.get("name"))
    description = _clean_text(params.get("description"), "description", max_len=600)
    display_name = _clean_text(params.get("display_name"), "display_name", max_len=64)
    color = _clean_color(params.get("color"))
    clone_raw = params.get("clone_from")
    clone_from = (_profile_name(clone_raw, "clone_from")
                  if isinstance(clone_raw, str) and clone_raw.strip() else None)
    no_skills = _bool_param(params, "no_skills", False)
    share_auth = _bool_param(params, "share_auth", True)
    soul = _clean_multiline(params.get("soul"), "soul", max_len=20000)
    provider = _clean_text(params.get("provider"), "provider", max_len=120)
    model = _clean_text(params.get("model"), "model", max_len=200)
    if bool(provider) != bool(model):
        raise DesktopApiError("BAD_ARG", "provider 与 model 需要同时填写，或都留空以继承启动时的智能体")
    body: dict[str, Any] = {"name": name, "no_skills": no_skills, "share_auth": share_auth}
    if description:
        body["description"] = description
    if clone_from:
        body["clone_from"] = clone_from
    if soul:
        body["soul"] = soul
    if provider and model:
        body["provider"] = provider
        body["model"] = model
    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    raw = client.request("POST", "/api/profiles", None, body,
                         purpose="native-profile-create",
                         timeout=PROFILE_CREATE_TIMEOUT)
    result: dict[str, Any] = {
        "ok": True,
        "name": name,
        "warnings": list(raw.get("warnings") or []) if isinstance(raw, dict) else [],
        "model_set": bool(raw.get("model_set")) if isinstance(raw, dict) else False,
        "ui_meta_applied": False,
        "ui_meta_error": "",
    }
    if display_name or color:
        bots = _merge_bots({}, display_name, color)
        try:
            _configure_ui(configure, name, bots)
            result["ui_meta_applied"] = True
        except Exception as exc:  # noqa: BLE001 - 已创建的 profile 不因标题/颜色失败而回滚
            result["ui_meta_error"] = getattr(exc, "message", None) or str(exc) or "写入显示名称/颜色失败"
    return result


def profile_update(api_origin: str, mint_ticket: MintTicket,
                   params: dict[str, Any] | None = None, *,
                   http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                   configure: ConfigureFn | None = None) -> dict[str, Any]:
    """更新一个智能体的属性：显示名称/颜色/描述/SOUL/模型。"""
    params = params or {}
    name = _profile_name(params.get("name"))
    display_name = (_clean_text(params.get("display_name"), "display_name", max_len=64)
                    if _has(params, "display_name") else None)
    color = _clean_color(params.get("color")) if _has(params, "color") else None
    description = (_clean_text(params.get("description"), "description", max_len=600)
                   if _has(params, "description") else None)
    soul = (_clean_multiline(params.get("soul"), "soul", max_len=20000)
            if _has(params, "soul") else None)
    provider = (_clean_text(params.get("provider"), "provider", max_len=120)
                if _has(params, "provider") else None)
    model = _clean_text(params.get("model"), "model", max_len=200) if _has(params, "model") else None
    model_change = _has(params, "provider") or _has(params, "model")
    if model_change and not (provider and model):
        raise DesktopApiError("BAD_ARG", "provider 与 model 需要同时填写")
    if (display_name is None and color is None and description is None
            and soul is None and not model_change):
        raise DesktopApiError("BAD_ARG", "没有需要更新的字段")

    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    quoted = urllib.parse.quote(name, safe="")
    updated: list[str] = []
    errors: dict[str, str] = {}
    if display_name is not None or color is not None:
        try:
            row = _find_profile_row(client, name)
            bots = _merge_bots(_bots_meta(row), display_name, color)
            _configure_ui(configure, name, bots)
            updated.append("ui_meta")
        except Exception as exc:  # noqa: BLE001 - 逐项应用，单项失败不拖累其它字段
            errors["ui_meta"] = getattr(exc, "message", None) or str(exc) or "写入显示名称/颜色失败"
    if description is not None:
        try:
            client.request("PUT", f"/api/profiles/{quoted}/description", None,
                           {"description": description}, scope=name)
            updated.append("description")
        except DesktopApiError as exc:
            errors["description"] = exc.message
    if soul is not None:
        try:
            client.request("PUT", f"/api/profiles/{quoted}/soul", None,
                           {"content": soul}, scope=name)
            updated.append("soul")
        except DesktopApiError as exc:
            errors["soul"] = exc.message
    if model_change:
        try:
            client.request("PUT", f"/api/profiles/{quoted}/model", None,
                           {"provider": provider, "model": model}, scope=name)
            updated.append("model")
        except DesktopApiError as exc:
            errors["model"] = exc.message
    return {"ok": not errors, "name": name, "updated": updated, "errors": errors}


def profile_delete(api_origin: str, mint_ticket: MintTicket,
                   params: dict[str, Any] | None = None, *,
                   http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                   configure: ConfigureFn | None = None) -> dict[str, Any]:
    """删除智能体：`DELETE /api/profiles/{name}`（native-profile-registry 票，按目标 profile 绑定）。"""
    params = params or {}
    name = _profile_name(params.get("name"))
    if name == "default":
        raise DesktopApiError("BAD_ARG", "默认智能体（default）不能删除")
    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    raw = client.request("DELETE", f"/api/profiles/{urllib.parse.quote(name, safe='')}",
                         None, None, scope=name, purpose="native-profile-registry",
                         timeout=PROFILE_DELETE_TIMEOUT)
    body = raw if isinstance(raw, dict) else {}
    result: dict[str, Any] = {"ok": True, "name": name}
    if body.get("settlement_pending"):
        result["settlement_pending"] = True
    return result


def profile_skill(api_origin: str, mint_ticket: MintTicket,
                  params: dict[str, Any] | None = None, *,
                  http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                  configure: ConfigureFn | None = None) -> dict[str, Any]:
    """开关某个智能体的技能：`PUT /api/skills/toggle?profile=<name>`。"""
    params = params or {}
    name = _profile_name(params.get("name"))
    skill = _clean_name(params.get("skill"), "skill")
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise DesktopApiError("BAD_ARG", "enabled 必须是布尔值")
    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    client.request("PUT", "/api/skills/toggle", {"profile": name},
                   {"name": skill, "enabled": enabled}, scope=name)
    return {"ok": True, "name": name, "skill": skill, "enabled": enabled}


def profile_sessions(api_origin: str, mint_ticket: MintTicket,
                     params: dict[str, Any] | None = None, *,
                     http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                     configure: ConfigureFn | None = None) -> dict[str, Any]:
    """按智能体列出会话：`GET /api/sessions?profile=<name>&order=recent`。

    桌面端侧栏（以及资源库）读的是同一条 REST。不用 WS `session.list` 的 stored
    作用域：实测网关 0.23.5 对非默认 profile 查 stored 恒返回空列表（live 只有
    运行时还挂着的会话），冷启动后手机就看不到该智能体的历史会话；REST 与桌面端
    一致。这里只做裁剪转发，`running` 仍由客户端用 WS live 合并。
    """
    params = params or {}
    name = _profile_name(params.get("name") or params.get("profile"))
    raw_limit = params.get("limit")
    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool):
        limit = max(1, min(raw_limit, 200))
    else:
        limit = 60
    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    listing = client.get("/api/sessions",
                         {"limit": limit, "order": "recent", "profile": name},
                         scope=name)
    rows: list[dict[str, Any]] = []
    for row in _rows(listing, "sessions"):
        if not isinstance(row, dict) or row.get("archived") or row.get("hidden"):
            continue
        item = _pick(row, SESSION_LIST_FIELDS)
        item["profile_name"] = item.get("profile_name") or name
        rows.append(item)
    return {"profile": name, "sessions": rows}


def profile_toolset(api_origin: str, mint_ticket: MintTicket,
                    params: dict[str, Any] | None = None, *,
                    http: HttpCall = urllib_call, mint_scoped: ProfileMint | None = None,
                    configure: ConfigureFn | None = None) -> dict[str, Any]:
    """开关某个智能体的工具集（动作）：`PUT /api/tools/toolsets/{name}?profile=<profile>`。"""
    params = params or {}
    name = _profile_name(params.get("name"))
    toolset = _clean_name(params.get("toolset"), "toolset")
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise DesktopApiError("BAD_ARG", "enabled 必须是布尔值")
    client = _Client(api_origin, mint_ticket, http, mint_scoped=mint_scoped)
    client.request("PUT", f"/api/tools/toolsets/{urllib.parse.quote(toolset, safe='')}",
                   {"profile": name}, {"enabled": enabled}, scope=name)
    return {"ok": True, "name": name, "toolset": toolset, "enabled": enabled}


# ---------------------------------------------------------------- 分发
_HANDLERS: dict[str, Callable[[str, MintTicket, dict[str, Any] | None], dict[str, Any]]] = {
    METHOD_PROFILES: profiles,
    METHOD_MARKET: market,
    METHOD_MARKET_SEARCH: market_search,
    METHOD_MARKET_TOGGLE: market_toggle,
    METHOD_MARKET_INSTALL: market_install,
    METHOD_MARKET_UNINSTALL: market_uninstall,
    METHOD_ROUTINES: routines,
    METHOD_ROUTINE_RUNS: routine_runs,
    METHOD_ROUTINE_ACTION: routine_action,
    METHOD_ROUTINE_CREATE: routine_create,
    METHOD_ROUTINE_UPDATE: routine_update,
    METHOD_LIBRARY: library,
}

# 需要按目标 profile 取票（native-http 票据的 profile 作用域）或专用票据用途的方法。
_SCOPED_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    METHOD_PROFILE: profile_detail,
    METHOD_PROFILE_CREATE: profile_create,
    METHOD_PROFILE_UPDATE: profile_update,
    METHOD_PROFILE_DELETE: profile_delete,
    METHOD_PROFILE_SKILL: profile_skill,
    METHOD_PROFILE_TOOLSET: profile_toolset,
    METHOD_SESSIONS: profile_sessions,
}


def is_desktop_method(method: Any) -> bool:
    return isinstance(method, str) and (method in _HANDLERS or method in _SCOPED_HANDLERS)


def dispatch(api_origin: str, mint_ticket: MintTicket, method: str,
             params: dict[str, Any] | None = None,
             *, http: HttpCall = urllib_call,
             mint_scoped: ProfileMint | None = None,
             configure: ConfigureFn | None = None) -> dict[str, Any]:
    handler = _HANDLERS.get(method)
    scoped = _SCOPED_HANDLERS.get(method)
    if handler is None and scoped is None:
        raise DesktopApiError("UNKNOWN_METHOD", f"未知方法：{method}")
    if not api_origin:
        raise DesktopApiError("GATEWAY_UNAVAILABLE", "网关未就绪，请稍后重试")
    if scoped is not None:
        return scoped(api_origin, mint_ticket, params or {}, http=http,
                      mint_scoped=mint_scoped, configure=configure)
    return handler(api_origin, mint_ticket, params or {}, http=http)
