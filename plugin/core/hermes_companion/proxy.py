"""转发策略：桥的「白名单」在这里，且只在这里。

为什么策略要能脱离 socket 单测：
这是唯一的越权边界。它的每一条判断都应该能在没有网络的情况下被举例证明——
否则「白名单」就只是口号，一旦有人加了个 `startswith` 兜底就破了。

三条规则：
1. 客户端发来的**请求**（有 method）必须在放行清单内，否则本地回 -32601，不转发；
2. 客户端发来的**响应**（有 id + result/error，无 method）只允许是被转发的
   server request 的回执，防止客户端凭空回执网关没问过的问题；
3. 其它形态一律丢弃。

字段名依据 P0/P1 实测（Hermes 0.23.5 真实方法名），不是从文档抄的：
`prompt.submit` / `approval.respond` / `session.events.since` 等都逐个核对过。
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable

# ---- 放行清单（客户端 → 宿主）----
# 分五组，新增任何一条都应该是「明确决策」，而不是顺手加的
ALLOWED_METHODS: frozenset[str] = frozenset({
    # 握手与探活
    "client.capabilities", "client.activity", "gateway.ping", "gateway.capabilities",
    # 会话读取
    "session.list", "session.resume", "session.detach", "session.events.since",
    "session.info", "session.active_list", "session.most_recent", "session.history",
    # 提示词增强：一次性模型调用，不建会话、不写历史；走手机的 interactive 授权回退到
    # legacy handler（llm.oneshot 不在 authority 屏蔽的 session./prompt./message. 命名空间）。
    "llm.oneshot",
    # 会话写入：只放行安全子集（模型 / 思考强度），由 proxy 净化 operation 与 payload；
    # 其余 operation（delete / reset / import / editor_mcp …）一律本地拒绝。
    "session.mutate",
    # 写入（允许触发执行的四条）
    "prompt.submit", "prompt.cancel", "prompt.background", "session.interrupt",
    # 删除会话：interrupt/close 走网关；session.delete 由桥本地代发 REST（见 session_delete.py），
    # 留在此表仅为让做了参数校验的调用仍判 forward —— 真正拦截发生在 bridge._serve_local。
    "session.close", "session.delete",
    # 建任务所需的只读选单（工作区 / 模型 / 工具集）
    "session.create",
    "model.options", "projects.list", "projects.get", "projects.tree", "projects.for_cwd",
    "toolsets.list", "tools.list",
    # 审批与澄清
    "approval.respond", "approval.pending", "clarify.respond",
    "request.answer", "request.cancel", "connection.respond",
})

# `session.create` 的 `source` 是 Literal['cli','tui','gui','acp','tool','oneshot']：
# 传 'mobile' 会被上游判成 invalid_params；而 'tool'/'oneshot' 在 INTERNAL_LISTING_SOURCES 里，
# 建出来的会话不进程列表。所以统一落 'gui'，移动端身份改用 `client.kind='mobile'` 声明
# （契约原文：attribution only，无策略读取它）。
CREATE_SOURCE = "gui"
CLIENT_IDENTITY = {"name": "hermes-mobile", "version": "0.1.0", "kind": "mobile"}

# `session.create` 上**允许**手机设置的键。其余一律剥掉，尤其是：
# api_key / base_url（把主机指向任意端点）、client_env（注入环境变量）、
# ignore_rules / ignore_user_config / pass_session_id（绕过主机安全策略）。
_CREATE_ALLOWED = ("request_id", "cwd", "model", "provider", "toolsets", "reasoning",
                   "max_turns", "title", "yolo", "safe_mode", "source", "client", "profile")

MAX_TEXT_FIELD = 4096

# profile（智能体）名与 desktop_api 的 PROFILE_NAME_RE 同一规则：小写字母/数字，
# 首位后允许 - 与 _。只做**名字形状**校验：目标 profile 是否被网关服务由上游
# 的 profile 解析与票据作用域（`_profile_scoped` / `profile_scope_mismatch`）兜底，
# 桥不缓存 profile 列表，避免网关刚建的智能体在手机上要等刷新才能用。
PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _profile_param(value: Any) -> str | None:
    """取一个合法的 profile 名；缺省/空串视为「主 profile」（返回 None）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ArgError("BRIDGE_BAD_ARG", "profile 必须是小写字母、数字、连字符或下划线")
    text = value.strip()
    if not text:
        return None
    if not PROFILE_NAME_RE.match(text):
        raise ArgError("BRIDGE_BAD_ARG", "profile 必须是小写字母、数字、连字符或下划线")
    return text

# 仅用于给用户更准确的拒绝理由，不参与放行判断（放行永远以 ALLOWED_METHODS 为准）
_DENY_HINTS: tuple[tuple[str, str], ...] = (
    ("config.", "修改主机配置"),
    ("env.", "修改环境变量"),
    ("plugins.", "插件管理"),
    ("terminal.", "终端会话"),
    ("cli.", "执行命令行"),
    ("cron.", "定时任务"),
    ("billing.", "账户计费"),
    ("gateway.restart", "重启主机"),
    ("session.prune", "清理会话"),
    ("session.archive", "归档会话"),
    ("browser.", "浏览器控制"),
    ("display.", "屏幕与显示控制"),
    ("groups.", "群组与附件"),
    ("file.attach", "上传文件"),
)

MAX_PENDING_SERVER_REQUESTS = 256


class ArgError(Exception):
    """参数被拒：带一个稳定的桥自有错误码，供客户端做文案映射。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _as_text(value: Any, field: str, *, limit: int = MAX_TEXT_FIELD) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ArgError("BRIDGE_BAD_ARG", f"{field} 必须是非空字符串")
    if len(value) > limit:
        raise ArgError("BRIDGE_BAD_ARG", f"{field} 过长")
    return value


def _sanitize_create(params: dict[str, Any], *, allow_yolo: bool) -> tuple[dict[str, Any], list[str]]:
    """只留手机真正需要的建任务字段，其余剥掉；危险组合直接拒。

    这是「能建任务」和「能改主机」之间的那条线：手机可以选工作区、模型、工具集、
    权限档位，但不能写入 provider 密钥/自定义端点，也不能绕过主机安全策略。
    """
    clean: dict[str, Any] = {}
    dropped = [k for k in params if k not in _CREATE_ALLOWED]

    cwd = params.get("cwd")
    if cwd is not None:
        text = _as_text(cwd, "cwd")
        if not text.startswith("/") or ".." in text.split("/"):
            raise ArgError("BRIDGE_BAD_CWD", "工作区必须是绝对路径")
        clean["cwd"] = text

    for key in ("model", "provider", "reasoning", "title", "request_id"):
        if params.get(key) is not None:
            clean[key] = _as_text(params[key], key, limit=256)

    # 目标智能体（profile）：不传 = 网关默认 profile（兼容旧客户端）。
    profile = _profile_param(params.get("profile"))
    if profile is not None:
        clean["profile"] = profile

    toolsets = params.get("toolsets")
    if toolsets is not None:
        if not isinstance(toolsets, list) or len(toolsets) > 64:
            raise ArgError("BRIDGE_BAD_ARG", "toolsets 必须是列表且不超过 64 项")
        clean["toolsets"] = [_as_text(item, "toolsets[]", limit=128) for item in toolsets]

    max_turns = params.get("max_turns")
    if max_turns is not None:
        if isinstance(max_turns, bool):
            raise ArgError("BRIDGE_BAD_ARG", "max_turns 必须是整数")
        if isinstance(max_turns, str):
            # 上游对 string 一律判 4001 invalid_params，手机只看到「请求失败」。
            # 数字串（桌面端确实会传 "12"）转成本地 int；其余当场拒。
            text = max_turns.strip()
            if not text.isdigit():
                raise ArgError("BRIDGE_BAD_ARG", "max_turns 必须是整数")
            max_turns = int(text)
        if not isinstance(max_turns, int):
            raise ArgError("BRIDGE_BAD_ARG", "max_turns 必须是整数")
        clean["max_turns"] = max_turns

    # 权限档位：safe_mode 收紧，yolo 全放行。后者默认由桥关掉——
    # 手机上误触一次就等于关掉全部审批，代价与收益不对等。
    if params.get("safe_mode") is True:
        clean["safe_mode"] = True
        clean["yolo"] = False
    elif params.get("yolo") is True:
        if not allow_yolo:
            raise ArgError("BRIDGE_YOLO_DISABLED", "主机未允许移动端开启完全放行")
        clean["yolo"] = True
    else:
        clean["yolo"] = False

    # source 与 client 由桥决定，客户端传什么都不采纳
    clean["source"] = CREATE_SOURCE
    clean["client"] = dict(CLIENT_IDENTITY)
    return clean, dropped


def _sanitize_interrupt(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """终止任务：只接受 session_id + execution_generation。

    `resume=true` 被剥掉：那是「暂停后由调用方接着跑」，手机端没有这个能力，
    传了会让任务看起来被停掉、其实还在等一个永远不会来的续跑。
    """
    dropped = [k for k in params if k not in ("session_id", "execution_generation", "profile")]
    generation = params.get("execution_generation")
    if isinstance(generation, bool) or not isinstance(generation, int):
        raise ArgError("BRIDGE_BAD_ARG", "execution_generation 必须是整数")
    clean: dict[str, Any] = {
        "session_id": _as_text(params.get("session_id"), "session_id", limit=128),
        "execution_generation": generation,
    }
    # 非默认智能体的会话要带 profile 才能被对账到正确的会话库。
    profile = _profile_param(params.get("profile"))
    if profile is not None:
        clean["profile"] = profile
    return clean, dropped


def _sanitize_session_id_only(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """`session.close` / `session.delete`：只接受 session_id 与可选的 profile。

    网关的 `SessionParams` 允许 `profile`（多智能体后会话按 profile 分库，
    非默认智能体的会话必须带 profile 才找得到）；`session.delete` 另有
    `sessions_dir` 等参数，手机端一律剥掉。profile 只放行形状合法的名字：
    是否被网关服务由上游与票据作用域兜底，配对的设备能操作的仍只是这台主机上
    已被网关服务的智能体，指不到任意目录。
    """
    dropped = [k for k in params if k not in ("session_id", "profile")]
    clean: dict[str, Any] = {
        "session_id": _as_text(params.get("session_id"), "session_id", limit=128),
    }
    profile = _profile_param(params.get("profile"))
    if profile is not None:
        clean["profile"] = profile
    return clean, dropped


# `session.mutate` 是网关上「按 revision/generation 围栏提交会话修改」的统一入口，
# operation 覆盖 delete / reset / import / branch / editor_mcp 等危险操作。
# 手机端只放行「切换当前会话模型」这一个安全子集：其余 operation 本地拒绝，
# payload 走封闭白名单（与网关 `_parse_model` 的键集一致），拒绝夹带端点/密钥字段。
_MUTATE_ALLOWED_OPS = frozenset({"model"})
_MUTATE_MODEL_PAYLOAD_KEYS = frozenset({"model", "provider", "confirm", "reasoning"})
_MUTATE_ALLOWED = ("session_id", "request_id", "expected_revision", "expected_generation",
                   "operation", "payload", "profile")


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ArgError("BRIDGE_BAD_ARG", f"{field} 必须是整数")
    return value


def _sanitize_session_mutate(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """`session.mutate`：只接受改当前会话模型（`operation="model"`）。

    为什么只放 model：`session.mutate` 一条 RPC 就能删会话、重置转录、导入整段历史、
    改 ACP 编辑策略（`editor_mcp` 还带服务端凭据）——这些都不是手机端该有的能力。
    切换模型是手机「模型胶囊」真正需要的唯一操作，所以按 operation 白名单只放它。

    围栏（`expected_revision` / `expected_generation`）与 `request_id` 都是必需整数/字符串：
    网关对 model 强制要求 generation，缺了会 4001；本地先拒能给出可读的桥错误码。
    """
    dropped = [k for k in params if k not in _MUTATE_ALLOWED]

    operation = params.get("operation")
    if not isinstance(operation, str) or operation not in _MUTATE_ALLOWED_OPS:
        raise ArgError("BRIDGE_BAD_ARG", "桥只允许通过 session.mutate 切换当前会话的模型")

    payload = params.get("payload")
    if not isinstance(payload, dict):
        raise ArgError("BRIDGE_BAD_ARG", "payload 必须是对象")
    clean_payload: dict[str, Any] = {}
    for key in ("model", "provider", "confirm", "reasoning"):
        value = payload.get(key)
        if value is not None:
            clean_payload[key] = _as_text(value, f"payload.{key}", limit=256)
    dropped.extend(f"payload.{key}" for key in payload if key not in _MUTATE_MODEL_PAYLOAD_KEYS)
    if "model" not in clean_payload:
        raise ArgError("BRIDGE_BAD_ARG", "payload.model 必须是非空字符串")

    clean: dict[str, Any] = {
        "session_id": _as_text(params.get("session_id"), "session_id", limit=128),
        "request_id": _as_text(params.get("request_id"), "request_id", limit=128),
        "expected_revision": _require_int(params.get("expected_revision"), "expected_revision"),
        "expected_generation": _require_int(params.get("expected_generation"),
                                            "expected_generation"),
        "operation": operation,
        "payload": clean_payload,
    }
    # 非默认智能体的会话按 profile 分库；形状校验同其它会话方法，是否可服务由网关兜底。
    profile = _profile_param(params.get("profile"))
    if profile is not None:
        clean["profile"] = profile
    return clean, dropped


# ---- 参数兼容层 ----
# 网关对不认识的参数不是「忽略」，而是整帧判 4001 invalid_params 并把字段名回在
# `data.fields` 里。实测（0.23.5，两处都复现过）：
#   session.resume 拒 inline_images / lazy；session.list 缺省 scope=live。
# 旧客户端因此表现为「点任务报错」和「任务列表永远是空的」。在这里做最小归一，
# 让旧包不必重装也能用；新客户端本就发合法参数，等于空操作。
_RESUME_REJECTED_FIELDS = ("inline_images", "lazy")

# session.list 缺省只列「活着的运行时会话」，桌面没在跑任务时必然是 0 条。
# 移动端要的是历史会话列表 = stored。
DEFAULT_LIST_SCOPE = "stored"


def _normalize_session_resume(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    key = _as_text(params.get("session_id"), "session_id", limit=128)
    clean = {k: v for k, v in params.items() if k not in _RESUME_REJECTED_FIELDS}
    clean["session_id"] = key
    dropped = [k for k in params if k in _RESUME_REJECTED_FIELDS]
    return clean, dropped


def _normalize_session_list(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    clean = dict(params)
    changed: list[str] = []
    if not clean.get("scope"):
        clean["scope"] = DEFAULT_LIST_SCOPE
        changed.append("scope")
    if "limit" in clean:
        limit = clean["limit"]
        # 上限由桥兜住：列表行极重，旧客户端可能传个巨大的 limit。
        if isinstance(limit, bool) or not isinstance(limit, int):
            clean["limit"] = 60
            changed.append("limit")
        elif limit <= 0 or limit > 200:
            clean["limit"] = 60
            changed.append("limit")
    if "profile" in clean:
        profile = _profile_param(clean.get("profile"))
        if profile is None:
            clean.pop("profile", None)
            changed.append("profile")
        else:
            clean["profile"] = profile
    return clean, changed



class Stats:
    """桥的计数器。给面板与诊断用，刻意只存整数，不存任何帧内容。"""

    KEYS = ("ws_open", "ws_total", "frames_in", "frames_out", "denied", "dropped",
            "server_requests", "upstream_errors", "scrubbed")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data = {key: 0 for key in self.KEYS}

    def inc(self, key: str, amount: int = 1) -> None:
        with self._lock:
            self._data[key] = self._data.get(key, 0) + amount

    def dec(self, key: str, amount: int = 1) -> None:
        self.inc(key, -amount)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._data)


@dataclass(frozen=True)
class Verdict:
    action: str                  # forward | deny | drop
    frame: dict[str, Any] | None = None      # deny 时回给客户端的错误帧
    reason: str = ""
    outbound: str | None = None              # forward 时真正发给上游的文本（可能已被净化）

    @property
    def forward(self) -> bool:
        return self.action == "forward"


_SANITIZERS: dict[str, str] = {
    "session.create": "_sanitize_create_call",
    "session.interrupt": "_sanitize_interrupt_call",
    "session.close": "_sanitize_session_id_only_call",
    "session.delete": "_sanitize_session_id_only_call",
    "session.mutate": "_sanitize_session_mutate_call",
    "session.resume": "_normalize_session_resume_call",
    "session.list": "_normalize_session_list_call",
}


def _error_frame(msg_id: Any, message: str, code: str, method: str = "") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": message,
            "data": {"code": code, "method": method, "source": "hermes-mobile-partner-bridge"},
        },
    }


class RpcPolicy:
    """每条 WS 连接一个实例（pending 表是连接级的）。"""

    def __init__(self, stats: Stats | None = None,
                 allowed: Iterable[str] | None = None,
                 on_deny: Callable[[str], None] | None = None,
                 *,
                 allow_yolo: bool = False) -> None:
        self.allowed = frozenset(allowed) if allowed is not None else ALLOWED_METHODS
        self.stats = stats
        self.on_deny = on_deny
        self.allow_yolo = allow_yolo
        self._pending: dict[str, None] = {}   # 有序集合：超出上限时丢最旧的
        self._lock = threading.Lock()

    # ---- 客户端 → 宿主 ----
    def inspect_client(self, raw: str) -> Verdict:
        msg = _loads(raw)
        if not isinstance(msg, dict):
            self._count("dropped")
            return Verdict("drop", reason="不是 JSON 对象")

        method = msg.get("method")
        if isinstance(method, str):
            if method in self.allowed:
                rewritten = self._scrub(method, msg)
                if rewritten is None:
                    return Verdict("drop", reason=f"净化失败 {method}")
                if isinstance(rewritten, Verdict):
                    return rewritten
                self._count("frames_in")
                return Verdict("forward", outbound=rewritten)
            hint = next((text for prefix, text in _DENY_HINTS if method.startswith(prefix)), "")
            message = f"移动伴侣不放行该操作：{hint}" if hint else "移动伴侣不放行该方法"
            if self.on_deny:
                try:
                    self.on_deny(method)
                except Exception:  # noqa: BLE001 - 统计回调不能影响转发判断
                    pass
            self._count("denied")
            if "id" not in msg:
                # 通知类没有回执通道，直接丢弃（计数已反映）
                return Verdict("drop", reason=f"拒绝通知 {method}")
            return Verdict("deny", frame=_error_frame(msg.get("id"), message,
                                                      "BRIDGE_METHOD_DENIED", method))

        msg_id = msg.get("id")
        if msg_id is not None and ("result" in msg or "error" in msg):
            key = _id_key(msg_id)
            with self._lock:
                known = key in self._pending
                if known:
                    self._pending.pop(key, None)
            if known:
                self._count("frames_in")
                return Verdict("forward")
            self._count("dropped")
            return Verdict("drop", reason="回执的请求 ID 未被宿主发起过")

        self._count("dropped")
        return Verdict("drop", reason="无法识别的帧形态")

    # ---- 宿主 → 客户端 ----
    def inspect_server(self, raw: str) -> Verdict:
        msg = _loads(raw)
        if not isinstance(msg, dict):
            self._count("dropped")
            return Verdict("drop", reason="宿主发来非 JSON 对象")
        if isinstance(msg.get("method"), str) and "id" in msg:
            self._track_pending(_id_key(msg["id"]))
            self._count("server_requests")
        self._count("frames_out")
        return Verdict("forward")

    # ---- 内部 ----
    def _scrub(self, method: str, msg: dict[str, Any]) -> str | None | Verdict:
        """按方法净化参数；无净化规则的原样转发。

        返回 str=改写后的文本，Verdict=拒绝，None=放弃转发。
        """
        if method not in _SANITIZERS:
            return json.dumps(msg, ensure_ascii=False)

        params = msg.get("params")
        # `session.list` 常被无参调用（旧客户端连 params 都不发）：那是合法的，
        # 当成空对象交给兼容层补 scope。其余方法缺 params 一律按参数错拒掉。
        if params is None and method == "session.list":
            params = {}
        if not isinstance(params, dict):
            return self._arg_error(msg, "BRIDGE_BAD_ARG", "params 必须是对象")

        try:
            if method == "session.create":
                clean, dropped = _sanitize_create(params, allow_yolo=self.allow_yolo)
            elif method == "session.interrupt":
                clean, dropped = _sanitize_interrupt(params)
            elif method in ("session.close", "session.delete"):
                clean, dropped = _sanitize_session_id_only(params)
            elif method == "session.mutate":
                clean, dropped = _sanitize_session_mutate(params)
            elif method == "session.resume":
                clean, dropped = _normalize_session_resume(params)
            else:
                clean, dropped = _normalize_session_list(params)
        except ArgError as exc:
            return self._arg_error(msg, exc.code, exc.message)

        if dropped:
            # 计数只记「剥掉了几项」，不记键名内容，避免诊断里出现用户参数
            self._count("scrubbed", len(dropped))
        rewritten = dict(msg)
        rewritten["params"] = clean
        return json.dumps(rewritten, ensure_ascii=False)

    def _arg_error(self, msg: dict[str, Any], code: str, message: str) -> Verdict:
        self._count("denied")
        method = str(msg.get("method", ""))
        if self.on_deny:
            try:
                self.on_deny(method)
            except Exception:  # noqa: BLE001
                pass
        return Verdict("deny", frame=_error_frame(msg.get("id"), message, code, method))

    def _track_pending(self, key: str) -> None:
        with self._lock:
            self._pending[key] = None
            while len(self._pending) > MAX_PENDING_SERVER_REQUESTS:
                self._pending.pop(next(iter(self._pending)))

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def _count(self, key: str, amount: int = 1) -> None:
        if self.stats is not None:
            self.stats.inc(key, amount)


def _id_key(value: Any) -> str:
    return f"{type(value).__name__}:{value}"


def _loads(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
