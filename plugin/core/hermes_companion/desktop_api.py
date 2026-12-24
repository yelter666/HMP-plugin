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
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import workspace

HEADER = "x-hermes-gateway-ticket"
USER_AGENT = "Hermes-Companion/0.1.0"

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
METHOD_LIBRARY = "desktop.library"

METHODS: tuple[str, ...] = (
    METHOD_PROFILES, METHOD_MARKET, METHOD_MARKET_SEARCH, METHOD_MARKET_TOGGLE,
    METHOD_MARKET_INSTALL, METHOD_MARKET_UNINSTALL, METHOD_ROUTINES,
    METHOD_ROUTINE_RUNS, METHOD_ROUTINE_ACTION, METHOD_ROUTINE_CREATE,
    METHOD_LIBRARY,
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
              "last_status", "last_error", "deliver", "no_agent", "profile",
              "profile_name")
BLUEPRINT_FIELDS = ("key", "title", "description", "category", "tags", "fields",
                    "schedule", "scheduleHuman", "prefill", "command", "source", "plugin")
TARGET_FIELDS = ("id", "name")
RUN_DROP = ("messages", "transcript")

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
            "data": {"code": code, "method": method, "source": "hermes-companion-bridge"},
        },
    }


HttpCall = Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any]]
MintTicket = Callable[[], str]


def urllib_call(method: str, url: str, headers: dict[str, str],
                body: bytes | None) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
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
                 http: HttpCall = urllib_call) -> None:
        self.origin = (api_origin or "").rstrip("/")
        self.mint_ticket = mint_ticket
        self.http = http
        self.profile: str | None = None

    def request(self, method: str, path: str,
                params: dict[str, Any] | None = None,
                body: dict[str, Any] | None = None,
                *, allow_404: bool = False) -> Any:
        if not self.origin:
            raise DesktopApiError("GATEWAY_UNAVAILABLE", "网关未就绪，请稍后重试")
        url = self.origin + path
        if params:
            query = {k: v for k, v in params.items() if v is not None}
            if query:
                url += "?" + urllib.parse.urlencode(query)
        headers = {HEADER: self.mint_ticket()}
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode()
        status, payload = self.http(method, url, headers, data)
        if 200 <= status < 300:
            return payload
        if allow_404 and status == 404:
            return {}
        raise DesktopApiError("UPSTREAM_REFUSED", f"主机拒绝了请求：{_detail_text(payload, status)}")

    def get(self, path: str, params: dict[str, Any] | None = None,
            *, allow_404: bool = False) -> Any:
        return self.request("GET", path, params, None, allow_404=allow_404)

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
    listing = client.get("/api/profiles")
    rows = _rows(listing, "profiles")
    active_raw = client.get("/api/profiles/active")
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
    plugins = [_pick(p, PLUGIN_FIELDS)
               for p in _rows(client.get("/api/dashboard/plugins", q), "plugins")]
    plugin_hub = [_pick(p, PLUGIN_HUB_FIELDS)
                  for p in _rows(client.get("/api/dashboard/plugins/hub", q), "plugins")]
    skills = [_pick(s, SKILL_FIELDS)
              for s in _rows(client.get("/api/skills", q), "skills")]
    skill_hub = [_pick(s, SKILL_HUB_FIELDS)
                 for s in _rows(client.get("/api/skills/hub/official", q), "skills")]
    mcp = [_pick(m, MCP_FIELDS)
           for m in _rows(client.get("/api/mcp/servers", q), "servers")]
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
    jobs = [_pick(j, JOB_FIELDS) for j in _rows(client.get("/api/cron/jobs", q), "jobs")]
    blueprints = [_pick(b, BLUEPRINT_FIELDS)
                  for b in _rows(client.get("/api/cron/blueprints", q), "blueprints")]
    targets = [_pick(t, TARGET_FIELDS)
               for t in _rows(client.get("/api/cron/delivery-targets", q), "targets")]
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
    sessions: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    truncated = False
    for row in _rows(listing, "sessions"):
        if not isinstance(row, dict):
            continue
        if row.get("archived") or row.get("hidden"):
            continue
        sid = row.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        meta = _session_meta(row)
        sessions.append(meta)
        messages_raw = client.get(
            f"/api/sessions/{urllib.parse.quote(sid, safe='')}/messages",
            {"order": "oldest", "include_compacted": "true",
             "profile": profile, "limit": LIBRARY_MESSAGE_LIMIT},
            allow_404=True,
        )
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
    METHOD_LIBRARY: library,
}


def is_desktop_method(method: Any) -> bool:
    return isinstance(method, str) and method in _HANDLERS


def dispatch(api_origin: str, mint_ticket: MintTicket, method: str,
             params: dict[str, Any] | None = None,
             *, http: HttpCall = urllib_call) -> dict[str, Any]:
    handler = _HANDLERS.get(method)
    if handler is None:
        raise DesktopApiError("UNKNOWN_METHOD", f"未知方法：{method}")
    if not api_origin:
        raise DesktopApiError("GATEWAY_UNAVAILABLE", "网关未就绪，请稍后重试")
    return handler(api_origin, mint_ticket, params or {}, http=http)
