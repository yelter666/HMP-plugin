"""桥：手机唯一能碰到的入口。

为什么必须有它（P0 实测结论，不是设计偏好）：
- Hermes 拒绝绑非回环（auth gate 无 provider 时直接退出进程）；
- 插件路由在鉴权门内且另需 plugin grant，手机拿不到；
- 因此「手机 → 桥（0.0.0.0:3181）→ 回环网关」是唯一拓扑。

本文件负责：鉴权、配对、设备、健康检查，以及 WebSocket 透传（M2）。
透传是**薄**的：桥不改写任何 JSON-RPC 帧的内容，只做三件事——
换票据连上游、按白名单决定某帧过不过、把两边的关闭事件翻译给对方。
"""
from __future__ import annotations

import ipaddress
import json
import os
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import PROTOCOL_VERSION, __version__
from .buffers import (
    REPLAY_MAX,
    DeviceBuffers,
    parse_submit,
)
from .constants import (
    BRIDGE_BIND_HOST,
    BRIDGE_PORT_BASE,
    BRIDGE_PORT_SPAN,
    PROMPT_GRACE_POLL_SECONDS,
    PROMPT_GRACE_SECONDS,
    WS_CLOSE_CLIENT_TIMEOUT,
    WS_CLOSE_DEVICE_REVOKED,
    WS_CLOSE_POLICY,
    WS_CLOSE_UPSTREAM_CLOSED,
    WS_KEEPALIVE_SECONDS,
    WS_PING_TIMEOUT_SECONDS,
    WS_PROTOCOL,
    WS_TOKEN_PROTOCOL_PREFIX,
    TUNNEL_ACCESS_CLIENT_ID_ENV,
    TUNNEL_ACCESS_CLIENT_SECRET_ENV,
    TUNNEL_ACCESS_EMAIL_ENV,
    TUNNEL_ACCESS_REQUIRED_ENV,
)
from .devices import DeviceRegistry
from .provision import is_edge_request
from .hosts.base import HostAdapter
from .pairing import PairingError, PairingPool
from .proxy import ArgError, RpcPolicy, Stats, _profile_param
from .sessions import LiveSession, SessionHub
from .tickets import TicketBroker, TicketError
from . import workspace
from . import session_delete
from . import profile_ws
from . import desktop_api
from .uplink import UpstreamLink
from .wsproto import (
    CLOSE_SERVICE_RESTART,
    WSClosed,
    WSError,
    server_accept,
)

MAX_BODY = 8 * 1024

# 额外可信主机名（逗号分隔）：自建反代 / 企业域名时用。
# 默认只认回环、私网 IP、当前配对里的 LAN / 隧道主机名与 *.trycloudflare.com，
# 目的就是挡住 DNS rebinding —— 浏览器把任意域名指到 127.0.0.1 也不能操作桥。
_ALLOWED_HOST_ENV = "HERMES_COMPANION_ALLOWED_HOSTS"
_TUNNEL_HOST_SUFFIXES = (".trycloudflare.com",)


def _hostname(value: str) -> str:
    """从 Host 头或完整 URL 里取主机名；IPv6 方括号与端口一并处理。"""
    raw = (value or "").strip()
    if not raw:
        return ""
    target = raw if "://" in raw else "//" + raw
    try:
        return (urlsplit(target).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def host_is_trusted(host_header: str, state: "BridgeState") -> bool:
    """Host 白名单：回环 / 私网 / 当前通道地址 / 显式白名单。"""
    host = _hostname(host_header)
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True
    except ValueError:
        pass
    extra = {name.strip().lower().rstrip(".")
             for name in os.environ.get(_ALLOWED_HOST_ENV, "").split(",") if name.strip()}
    if host in extra:
        return True
    current = {_hostname(addr) for addr in (state.lan_addr, state.public_addr, state.tunnel_addr)}
    current.discard("")
    if host in current:
        return True
    return any(host.endswith(suffix) for suffix in _TUNNEL_HOST_SUFFIXES)


# 桥自持的方法表：不经过网关，本进程直接答完。
# 新增一条就加进这里，别塞 ALLOWED_METHODS —— 转发到上游只会被判「未知方法」。
# mkdir/put 是本表里仅有的两个**写**操作：安全边界收在 workspace 模块内部
# （home 之内、白名单扩展名、体积上限、同名避让），调用方不得绕过。
_LOCAL_METHODS: dict[str, Any] = {
    workspace.METHOD: workspace.list_directories,
    workspace.ARTIFACTS_METHOD: workspace.list_artifacts,
    workspace.READ_METHOD: workspace.read_file,
    workspace.MKDIR_METHOD: workspace.create_directory,
    workspace.PUT_METHOD: workspace.write_file,
}

# 本地方法（`desktop.*` REST 代发 / `session.delete` / workspace 文件 IO）的并发上限。
# 手机→上游那条读循环只该做转发、策略判定与补帧这类微秒级的事：一旦把一次 REST
# 代发（例如 `desktop.sessions` 要等网关 `GET /api/sessions`）放在读线程里同步做，
# 同一条连接上排在它后面的帧全部干等——实测就是「桌面栏目在刷、会话列表却不动」。
# 所以这些慢方法一律丢给后台线程答，回帧靠 `WsConn` 自带的写锁保证不交错。
# 上限只挡线程数；满了之后退回读线程同步答（宁可这一条慢，也不无限起线程）。
_LOCAL_OFFLOAD_WORKERS = 8


@dataclass
class BridgeConfig:
    mode: str = "lan"           # lan | tunnel
    public_addr: str = ""       # 手机该连的地址（隧道域名或局域网 IP）
    lan_addr: str = ""          # 局域网兜底地址
    tunnel_url: str = ""


class BridgeState:
    """桥的全部可变状态。一个桥实例一份，线程间共享。"""

    def __init__(self, host: HostAdapter, registry: DeviceRegistry,
                 broker: TicketBroker, *, mode: str = "lan") -> None:
        self.host = host
        self.registry = registry
        self.broker = broker
        self.pool = PairingPool()
        self.hub = SessionHub()
        self.stats = Stats()
        # 断线补帧缓冲（按设备分区、有界、只在内存）。桥先记账再发帧：
        # 手机断在「上游已发、还没送到」的那一瞬间，这一帧才不会凭空消失。
        self.buffers = DeviceBuffers()
        # 在途提交的宽限期。写成实例字段而不是直接读常量：单测要把它压到毫秒级，
        # 否则一条用例就要等 60 秒。
        self.grace_seconds = PROMPT_GRACE_SECONDS
        self.ws_enabled = True
        self.mode = mode
        # 手机端「完全放行」档位默认关闭：误触一次等于关掉全部审批
        self.allow_yolo = False
        self.port: int | None = None
        self.public_addr = ""
        self.lan_addr = ""
        # 远程地址与局域网地址并存：双码面板要给两条通道各出一张二维码，
        # 不能再用 public_addr 同时表示「当前主地址」和「隧道地址」。
        self.tunnel_addr = ""
        self.started_at = time.time()
        self.lock = threading.RLock()
        # 慢本地方法的并发名额（见 _LOCAL_OFFLOAD_WORKERS）。
        self.local_slots = threading.BoundedSemaphore(_LOCAL_OFFLOAD_WORKERS)
        self._last_flush = time.time()
        # 降级码的取值口。桥自己不知道隧道/上游的状态，由 CompanionService
        # 注入；未注入时（单测直接构造 BridgeState）不影响 health 的其余字段。
        self.degraded_provider: Callable[[], list[str]] | None = None

    @property
    def install_id(self) -> str:
        return self.host.install_id()

    def health(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "service": "hermes-mobile-partner-bridge",
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "install_id": self.install_id,
            "host_name": self.host.host_name(),
            "mode": self.mode,
            "port": self.port,
            "host_kind": self.host.kind,
            "gateway_state": self.host.gateway_state(),
            "devices": self.registry.count(),
            "sessions": self.hub.count(),
            "ws": self.stats.snapshot(),
            "uptime": int(time.time() - self.started_at),
        }
        # 降级码随 /health 一起下发：手机连上第一件事就是打这个接口拿插件版本，
        # 顺手就能知道「主机那边有哪几项能力在缩水」，不用再多一个往返。
        if self.degraded_provider is not None:
            try:
                payload["degraded"] = self.degraded_provider()
            except Exception:  # noqa: BLE001 - 诊断字段失败不该让探活变失败
                payload["degraded"] = []
        return payload

    # ---- 设备撤销：HTTP 与 WS 都要立刻失效 ----
    def revoke_device(self, device_id: str) -> bool:
        removed = self.registry.revoke(device_id)
        if removed:
            self.hub.close_device(device_id, WS_CLOSE_DEVICE_REVOKED, "设备已被移除")
        return removed

    def revoke_all(self) -> int:
        count = self.registry.revoke_all()
        self.hub.close_all(WS_CLOSE_DEVICE_REVOKED, "全部设备已被移除")
        return count

    def maybe_flush(self) -> None:
        """每 60s 落一次 last_seen，避免每个请求都写盘。"""
        now = time.time()
        if now - self._last_flush > 60:
            self._last_flush = now
            self.registry.flush()

    def issue_pairing(self, mode: str | None = None) -> dict[str, Any]:
        """按通道出码；不传 mode 时沿用当前主通道（兼容旧调用）。

        两张码必须各自带对地址：局域网码只写 LAN 地址，远程码主地址写隧道域名、
        同时把 LAN 放进 `lan=` 供 App 在隧道失效时兜底。
        """
        target = mode or self.mode
        if target not in ("lan", "tunnel"):
            raise TicketError("MODE_UNKNOWN", f"未知连接方式：{target}")
        if target == "lan":
            # 兼容旧调用方：只设过 public_addr 且主通道是 LAN 时，它就是 LAN 地址。
            addr = self.lan_addr or (self.public_addr if self.mode == "lan" else "")
            lan = None
        else:
            addr = self.tunnel_addr or (self.public_addr if self.mode == "tunnel" else "")
            lan = self.lan_addr or None
        if not addr:
            hint = "局域网" if target == "lan" else "远程隧道"
            raise TicketError("ADDR_UNKNOWN", f"{hint}还没有可用地址：请先在面板里开启连接")
        offer = self.pool.issue(
            mode=target, addr=addr, install_id=self.install_id,
            lan=lan, host_name=self.host.host_name(),
        )
        return {
            "code": offer.code,
            "payload": offer.payload(),
            "expires_in": offer.remaining,
            "mode": offer.mode,
            "addr": offer.addr,
        }


class _Handler(BaseHTTPRequestHandler):
    server_version = f"HermesCompanion/{__version__}"
    protocol_version = "HTTP/1.1"   # WS 升级要求 1.1；普通响应已带 Content-Length
    state: BridgeState  # 由 BridgeServer 注入

    # ---- 基础 ----
    def log_message(self, fmt: str, *args) -> None:
        # 默认会往 stderr 打访问日志（含路径）；这里只保留方法+状态，不记 query/头
        return None

    def _send(self, status: int, payload: dict[str, Any],
              headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, code: str, message: str, retryable: bool = False,
               headers: dict[str, str] | None = None) -> None:
        self._send(status, {"ok": False, "error": {"code": code, "message": message,
                                                  "retryable": retryable}}, headers=headers)

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid json: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def _device(self):
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            return None
        return self.state.registry.verify(auth[7:].strip())

    def _require_device(self):
        device = self._device()
        if device is None:
            self._error(HTTPStatus.UNAUTHORIZED, "BRIDGE_DEVICE_REVOKED",
                        "设备未授权或已被移除，请重新扫码", retryable=False)
            return None
        self.state.registry.touch(device.device_id)
        self.state.maybe_flush()
        return device

    # ---- 路由 ----
    def _host_ok(self) -> bool:
        """Host 白名单先于任何路由：未命中直接 403，避免 DNS rebinding。"""
        if host_is_trusted(self.headers.get("Host") or "", self.state):
            return True
        self._error(HTTPStatus.FORBIDDEN, "BRIDGE_HOST_UNTRUSTED",
                    "Host 不在可信名单中；请通过配对地址访问")
        return False

    def _access_ok(self) -> bool:
        """可选 Cloudflare Access 前置校验：只挡远程，不影响 LAN 本机使用。

        默认关闭；配置 HERMES_TUNNEL_REQUIRE_ACCESS=1 后，必须看到 Cloudflare
        边缘注入的 Access 身份头。LAN 请求没有 CF 边缘头，直接放行——Access
        是远程域名的额外一层，不能把本机扫码也挡住。
        """
        if not os.environ.get(TUNNEL_ACCESS_REQUIRED_ENV):
            return True
        if not is_edge_request(self.headers):
            return True
        email = (self.headers.get("CF-Access-Authenticated-User-Email") or "").strip().lower()
        expected = os.environ.get(TUNNEL_ACCESS_EMAIL_ENV, "").strip().lower()
        if expected and email == expected:
            return True
        client_id = (self.headers.get("CF-Access-Client-Id") or "").strip()
        client_secret = (self.headers.get("CF-Access-Client-Secret") or "").strip()
        if (client_id and client_secret
                and client_id == os.environ.get(TUNNEL_ACCESS_CLIENT_ID_ENV, "").strip()
                and client_secret == os.environ.get(TUNNEL_ACCESS_CLIENT_SECRET_ENV, "").strip()):
            return True
        self._error(HTTPStatus.FORBIDDEN, "BRIDGE_ACCESS_DENIED",
                    "远程访问未通过 Cloudflare Access 认证")
        return False

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok() or not self._access_ok():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"

        if path in ("/health", "/v1/health"):
            self._send(HTTPStatus.OK, self.state.health())
            return

        if path == "/v1/devices":
            if self._require_device() is None:
                return
            self._send(HTTPStatus.OK, {"ok": True, "devices": [d.to_public() for d in self.state.registry.list()]})
            return

        if path == "/v1/pairing":
            if self._require_device() is None:
                return
            try:
                self._send(HTTPStatus.OK, {"ok": True, **self.state.issue_pairing()})
            except TicketError as exc:
                self._error(HTTPStatus.CONFLICT, exc.code, exc.message, retryable=True)
            return

        if path in ("/ws", "/v1/ws"):
            self._handle_ws()
            return

        if path == "/v1/artifact":
            self._serve_artifact()
            return

        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"未知路径 {path}")

    def _serve_artifact(self) -> None:
        """HTTP 下载产物原始字节，绕开 WS 的 8 MiB 单帧上限。

        `workspace.read` 把整份文件 base64 塞进单个 WS 文本帧，大字版 PDF
        超限后连接被掐断，手机端只看到「连接已关闭」。这条 HTTP 通道走设备
        令牌鉴权 + workspace 原有的路径白名单校验，直接回原始字节，不受帧限制。
        只回 `X-*` 元信息头，不进 JSON 包装。
        """
        if self._require_device() is None:
            return
        query = parse_qs(urlsplit(self.path).query)
        raw = query.get("path", [""])[0]
        # parse_qs 已做一次百分号解码；再 unquote 一次兼容手机侧主动编码的路径。
        path_value = unquote(raw)
        try:
            encoding, payload, meta = workspace.read_raw({"path": path_value})
        except workspace.WorkspaceError as exc:
            status = HTTPStatus.BAD_REQUEST if exc.code in (
                "PATH_REQUIRED", "PATH_NOT_ABSOLUTE", "EXT_NOT_ALLOWED", "FILE_TOO_LARGE"
            ) else HTTPStatus.FORBIDDEN
            self._error(status, exc.code, exc.message)
            return

        mime = {
            "pdf": "application/pdf",
            "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "gif": "image/gif", "webp": "image/webp", "heic": "image/heic",
            "bmp": "image/bmp", "tiff": "image/tiff",
            "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
            "svg": "image/svg+xml",
        }.get(meta["ext"], "application/octet-stream")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Artifact-Encoding", encoding)
        # 文件名放在响应头里要防 CRLF 注入：只保留可打印 ASCII，非 ASCII 用
        # RFC 5987 风格的 percent 编码，避免中文名把头写坏或被塞入额外头。
        from urllib.parse import quote as _quote
        safe_name = _quote(meta["name"], safe="")
        self.send_header("X-Artifact-Name", safe_name)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok() or not self._access_ok():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"

        if path == "/v1/pair":
            try:
                body = self._body()
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, "BAD_REQUEST", str(exc))
                return
            code = str(body.get("code") or "").strip()
            try:
                self.state.pool.consume(code, install_id=body.get("install_id") or None)
            except PairingError as exc:
                status = HTTPStatus.UNAUTHORIZED if exc.code in (
                    "PAIRING_CODE_MISMATCH", "HOST_MISMATCH") else HTTPStatus.CONFLICT
                self._error(status, exc.code, exc.message, retryable=exc.retryable)
                return

            device, token, evicted = self.state.registry.register(
                name=str(body.get("device_name") or "iPhone"),
                platform=str(body.get("platform") or ""),
                app_version=str(body.get("app_version") or ""),
                client_id=str(body.get("client_id") or ""),
            )
            self._send(HTTPStatus.OK, {
                "ok": True,
                "token": token,  # 唯一一次明文返回
                "device": device.to_public(),
                "host": {"install_id": self.state.install_id, "name": self.state.host.host_name(),
                         "mode": self.state.mode},
                "evicted": evicted,
            })
            return

        if path == "/v1/pairing":
            if self._require_device() is None:
                return
            try:
                self._send(HTTPStatus.OK, {"ok": True, **self.state.issue_pairing()})
            except TicketError as exc:
                self._error(HTTPStatus.CONFLICT, exc.code, exc.message, retryable=True)
            return

        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"未知路径 {path}")

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._host_ok() or not self._access_ok():
            return
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.startswith("/v1/devices/"):
            if self._require_device() is None:
                return
            device_id = path.rsplit("/", 1)[-1]
            if self.state.revoke_device(device_id):
                self._send(HTTPStatus.OK, {"ok": True, "revoked": device_id})
            else:
                self._error(HTTPStatus.NOT_FOUND, "DEVICE_NOT_FOUND", "设备不存在")
            return
        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"未知路径 {path}")

    # ---- WebSocket 透传 ----
    def _ws_token(self) -> str:
        """令牌来源：优先 Authorization 头；兼容不能自定义头的客户端走子协议。

        子协议同时承担两件事：协商版本（hermes-companion-v1）与兜底携带令牌
        （hermes-companion-token.<dt_…>），和上游 hermes-gateway-ticket.<…> 同构。
        """
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        for proto in (self.headers.get("Sec-WebSocket-Protocol") or "").split(","):
            proto = proto.strip()
            if proto.startswith(WS_TOKEN_PROTOCOL_PREFIX):
                return proto[len(WS_TOKEN_PROTOCOL_PREFIX):].strip()
        return ""

    def _handle_ws(self) -> None:
        state = self.state
        if not state.ws_enabled:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "BRIDGE_WS_DISABLED",
                        "WebSocket 已在面板中关闭", retryable=True)
            return

        if "websocket" not in (self.headers.get("Upgrade") or "").lower():
            # 普通 GET 打过来是配置错误：明确 426，而不是当成 WS 用
            self._error(HTTPStatus.UPGRADE_REQUIRED, "BRIDGE_WS_UPGRADE_REQUIRED",
                        "该路径只接受 WebSocket 升级请求", retryable=False,
                        headers={"Upgrade": "websocket"})
            return

        device = state.registry.verify(self._ws_token())
        if device is None:
            # 升级之前就拒：手机拿到的是 HTTP 401，能直接区分「令牌失效」与「网络问题」
            self._error(HTTPStatus.UNAUTHORIZED, "BRIDGE_DEVICE_REVOKED",
                        "设备未授权或已被移除，请重新扫码", retryable=False)
            return

        link = UpstreamLink(state.broker)
        try:
            link.connect()
        except TicketError as exc:
            # 先连上游再升级：网关不可用时手机看到 503，而不是「连上就被踢」
            state.stats.inc("upstream_errors")
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, exc.code, exc.message, retryable=True)
            return

        try:
            conn, _negotiated = server_accept(self, subprotocols=[WS_PROTOCOL])
        except WSError as exc:
            link.shutdown()
            self._error(HTTPStatus.BAD_REQUEST, "BRIDGE_WS_HANDSHAKE", exc.reason)
            return

        self.close_connection = True
        state.registry.touch(device.device_id)
        state.stats.inc("ws_total")
        state.stats.inc("ws_open")
        session = state.hub.register(device.device_id, conn,
                                     device_name=device.name,
                                     peer=self.client_address[0] if self.client_address else "")
        try:
            self._pump(link, conn, session)
        finally:
            state.stats.dec("ws_open")
            state.hub.unregister(session)
            link.shutdown()
            state.maybe_flush()

    def _serve_local(self, raw: str, conn, session: LiveSession, state: BridgeState) -> bool:
        """桥自持的方法：本地答完，不问上游。

        workspace 五条（挑目录 / 列产物 / 读文件 / 建目录 / 写附件）走 `_LOCAL_METHODS`；
        `stream.replay` 返回本设备断线期间桥替它留住的帧；
        另有一条 `session.delete`：它确实要打到上游，但**不能**走 WS 透传——
        手机协商的是 canonical 子协议，authority 路由没有 `session.delete`
        （legacy 同名 handler 被有意屏蔽），转发必然 -32601。桌面 UI 删除走的是
        REST `DELETE /api/sessions/{id}`，这里用一次性 native-http 票据代发同一条。
        桌面四栏目的 `desktop.*`（智能体 / Hermes Market / 资源库 / 例行任务）同理，
        全部走 REST 代发（见 `desktop_api.py`）。

        除 `stream.replay` 外都交给后台线程答（`_serve_offloaded`）：它们要么打 REST、
        要么读盘，留在读循环里会把后续帧全堵住。

        返回 True 表示这一帧已经处理完毕（无论成功还是报错），调用方跳过转发。
        非本地方法原样返回 False，交给策略层。
        """
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return False
        if not isinstance(msg, dict):
            return False
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "stream.replay":
            # 补帧只读内存里的缓冲，必须原地答：它是断线重连后的第一帧，
            # 排队等后台线程反而把恢复时间拖长。
            return self._serve_stream_replay(msg_id, params, conn, session, state)

        if method == "session.delete":
            return self._serve_offloaded(
                state, conn, lambda: self._serve_session_delete(msg_id, params, conn, state))

        if desktop_api.is_desktop_method(method):
            return self._serve_offloaded(
                state, conn,
                lambda: self._serve_desktop(msg_id, method, params, conn, state))

        handler = _LOCAL_METHODS.get(method)
        if handler is None:
            return False

        def answer_local() -> None:
            try:
                frame = {"jsonrpc": "2.0", "id": msg_id, "result": handler(params)}
            except workspace.WorkspaceError as exc:
                frame = workspace.error_frame(msg_id, exc, method)
                state.stats.inc("denied")
            except Exception:  # noqa: BLE001 - 读文件失败不该拖垮整条连接
                frame = workspace.error_frame(
                    msg_id, workspace.WorkspaceError("PATH_UNREADABLE", "文件读取失败"), method)
            conn.send_text(json.dumps(frame, ensure_ascii=False))

        return self._serve_offloaded(state, conn, answer_local)

    def _serve_offloaded(self, state: BridgeState, conn, work: Callable[[], None]) -> bool:
        """把一条本地方法交给后台线程答（名额满时退回当前线程同步答）。

        工作线程里发送失败的异常（手机已经走了）在这里吞掉：那是常态，不是错误，
        也不该以堆栈形式污染 `hermes-gateway` 的日志。
        """
        if not state.local_slots.acquire(blocking=False):
            try:
                work()
            except (WSClosed, WSError, OSError, ValueError):
                pass
            return True

        def run() -> None:
            try:
                work()
            except (WSClosed, WSError, OSError, ValueError):
                pass
            finally:
                state.local_slots.release()

        threading.Thread(target=run, name="hc-local", daemon=True).start()
        return True

    def _serve_stream_replay(self, msg_id, params: dict[str, Any], conn,
                             session: LiveSession, state: BridgeState) -> bool:
        """把本设备断线期间桥留住的帧回给手机。

        参数与上游 `session.events.since` 同名同义（`last_sequence` / `replay_epoch`），
        客户端已有的水位直接拿来用，不必多维护一套游标。

        只回**本设备**分区里的帧：缓冲表按 device_id 隔离，这里不接受任何
        「指定设备」参数，避免配对设备互相读对方的数据流。
        """
        epoch = params.get("replay_epoch")
        epoch = epoch if isinstance(epoch, str) else ""
        after = params.get("last_sequence")
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            after = 0
        limit = params.get("limit")
        limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else REPLAY_MAX

        result = state.buffers.replay(session.device_id, epoch=epoch,
                                      after_seq=after, limit=limit)
        session_id = params.get("session_id")
        result["session_id"] = session_id if isinstance(session_id, str) else ""
        result["grace_s"] = state.grace_seconds if state.buffers.has_pending(
            session.device_id) else 0
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result},
                                  ensure_ascii=False))
        return True

    def _serve_session_delete(self, msg_id, params: dict[str, Any], conn,
                              state: BridgeState) -> bool:
        """用 native-http 票据代发 REST 删除；任何失败都回 JSON-RPC error 而非透传。"""
        session_id = params.get("session_id")
        # 与 proxy 的净化一致：profile 只接受形状合法的名字（非默认智能体的会话
        # 在独立会话库里，必须带 profile 才找得到）；sessions_dir 等一律不透给 REST。
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            conn.send_text(json.dumps(session_delete.error_frame(
                msg_id, "BRIDGE_BAD_ARG", "session_id 无效", "session.delete"), ensure_ascii=False))
            state.stats.inc("denied")
            return True
        try:
            profile = _profile_param(params.get("profile"))
        except ArgError as exc:
            conn.send_text(json.dumps(session_delete.error_frame(
                msg_id, exc.code, exc.message, "session.delete"), ensure_ascii=False))
            state.stats.inc("denied")
            return True
        try:
            endpoint = state.broker.ensure()
            result = session_delete.delete_session(
                endpoint.api_origin,
                lambda p: state.broker.mint_http(p).value,
                session_id,
                profile=profile)
            frame: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except session_delete.SessionDeleteError as exc:
            frame = session_delete.error_frame(msg_id, exc.code, exc.message, "session.delete")
            state.stats.inc("denied")
        except Exception:  # noqa: BLE001 - 取票/网络异常不该拖垮连接
            frame = session_delete.error_frame(
                msg_id, "DELETE_FAILED", "删除会话失败，请稍后重试", "session.delete")
            state.stats.inc("denied")
        conn.send_text(json.dumps(frame, ensure_ascii=False))
        return True

    def _serve_desktop(self, msg_id, method: str, params: dict[str, Any], conn,
                       state: BridgeState) -> bool:
        """桌面四栏目（智能体 / Market / 资源库 / 例行任务）：桥用一次性票据代发 REST。"""
        try:
            endpoint = state.broker.ensure()
            result = desktop_api.dispatch(
                endpoint.api_origin,
                lambda: state.broker.mint_http().value,
                method, params,
                # 读其它 profile 的属性要按目标 profile 取票（native-http 票据的
                # profile 作用域）；创建用 native-profile-create，删除用
                # native-profile-registry（桥内 mint(purpose, profile=…)）。
                mint_scoped=lambda profile, purpose="native-http": state.broker.mint(
                    purpose, profile=profile).value,
                # 显示名称/颜色落在 profile.yaml 的 ui_meta，只有 WS `profiles.configure`
                # 能写；每次新开一条短 WS 连接（见 profile_ws.py）。
                configure=lambda name, ui_meta: profile_ws.configure_profile(
                    endpoint.ws_url,
                    lambda: state.broker.mint("interactive").value,
                    name, ui_meta))
            frame: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except desktop_api.DesktopApiError as exc:
            frame = desktop_api.error_frame(msg_id, exc.code, exc.message, method)
            state.stats.inc("denied")
        except TicketError as exc:
            frame = desktop_api.error_frame(
                msg_id, "GATEWAY_UNAVAILABLE", f"网关未就绪：{exc.message}", method)
            state.stats.inc("denied")
        except Exception:  # noqa: BLE001 - 取票/网络异常不该拖垮连接
            frame = desktop_api.error_frame(
                msg_id, "DESKTOP_FAILED", "读取桌面数据失败，请稍后重试", method)
            state.stats.inc("denied")
        conn.send_text(json.dumps(frame, ensure_ascii=False))
        return True

    def _pump(self, link: UpstreamLink, conn, session: LiveSession) -> None:
        """双向透传。宿主→手机在子线程，手机→宿主留在本线程。

        与「薄透传」的两处偏离，都是为了让断线不丢东西：
        1. 上游帧**先记进补帧缓冲再发给手机**——连同这一行的原子性一起，
           保证「上游发了、手机没收到」的那个瞬间有据可查；
        2. 手机断开时若有在途提交，上游不立刻关：留 `grace_seconds` 让这一轮
           跑完（关掉等于告诉网关「客户端没了」，用户看到的就是发送失败）。
        """
        state = self.state
        device_id = session.device_id
        policy = RpcPolicy(state.stats, allow_yolo=state.allow_yolo)
        stop = threading.Event()
        # 手机侧已断、但上游还在替它跑：只收不发，帧全部落进缓冲。
        detached = threading.Event()

        def upstream_to_phone() -> None:
            code, reason = WS_CLOSE_UPSTREAM_CLOSED, "上游连接结束"
            try:
                while not stop.is_set():
                    kind, data = link.recv_message()
                    if kind != "text":
                        continue                      # 手机侧只消费文本 JSON
                    if not policy.inspect_server(data).forward:
                        continue
                    state.buffers.record(device_id, data)
                    if detached.is_set():
                        continue                      # 手机不在：留住就行
                    try:
                        conn.send_text(data)
                        session.frames_out += 1
                    except (WSClosed, WSError, OSError):
                        # 发送失败就是手机那头断了。没有在途提交时照旧收工；
                        # 有的话留在这里继续排空，否则这一轮的尾巴直接没了。
                        if not state.buffers.has_pending(device_id):
                            raise
                        detached.set()
            except WSClosed as exc:
                reason = f"上游关闭 {exc.code} {exc.reason}".strip()
                # 1012 = 宿主重启：原样透传，手机据此清游标重建，而不是退避重试
                code = CLOSE_SERVICE_RESTART if exc.code == CLOSE_SERVICE_RESTART else WS_CLOSE_UPSTREAM_CLOSED
            except WSError as exc:
                code, reason = WS_CLOSE_UPSTREAM_CLOSED, exc.reason
            except (OSError, ValueError) as exc:
                code, reason = WS_CLOSE_UPSTREAM_CLOSED, f"上游 IO 错误：{exc}"
            finally:
                stop.set()
                # 走 session.close 而不是 conn.close：只有这条漏斗会把
                # 「谁断的、什么码、活多久」记进诊断表（sessions.py）。
                session.close(code, reason[:100])

        def keepalive() -> None:
            while not stop.wait(WS_KEEPALIVE_SECONDS):
                if conn.closed:
                    return
                if time.time() - conn.last_pong_at > WS_PING_TIMEOUT_SECONDS:
                    # 手机侧已失联（120s 无 pong）：主动收尸，避免线程堆积
                    session.close(WS_CLOSE_CLIENT_TIMEOUT, "心跳超时")
                    return
                try:
                    conn.ping(b"hc")
                except WSClosed:
                    return

        worker = threading.Thread(target=upstream_to_phone, name="hc-upstream", daemon=True)
        worker.start()
        heartbeat = threading.Thread(target=keepalive, name="hc-keepalive", daemon=True)
        heartbeat.start()

        try:
            while not stop.is_set():
                if detached.is_set():
                    # 手机已断、上游还在跑：本线程不再读手机，交给 worker 排空。
                    # 等宽限期到或这一轮结束（worker 关上游 → stop）。
                    self._wait_grace(session, stop)
                    break
                kind, data = conn.recv_message()
                if kind != "text":
                    continue
                if self._serve_local(data, conn, session, state):
                    session.frames_in += 1
                    continue
                submit = parse_submit(data)
                if submit is not None:
                    # 记账要早于转发：上游可能同一帧就吐了第一个事件。
                    state.buffers.note_submit(device_id, submit[0], submit[1])
                verdict = policy.inspect_client(data)
                if verdict.forward:
                    link.send_text(verdict.outbound or data)
                    session.frames_in += 1
                elif verdict.action == "deny" and verdict.frame is not None:
                    conn.send_text(json.dumps(verdict.frame, ensure_ascii=False))
        except WSClosed as exc:
            # 手机主动断开，或桥自己（撤销/心跳）已关：通知上游收工
            reason = "设备已撤销" if exc.code == WS_CLOSE_DEVICE_REVOKED else "客户端关闭"
            if exc.code != WS_CLOSE_DEVICE_REVOKED and state.buffers.has_pending(device_id):
                self._wait_grace(session, stop)
            link.close(1000, reason)
        except WSError as exc:
            session.close(WS_CLOSE_POLICY, exc.reason[:100])
            link.close(1000, "策略关闭")
        except (OSError, ValueError):
            link.close(1000, "客户端 IO 断开")
        finally:
            stop.set()
            link.shutdown()
            worker.join(timeout=2)
            heartbeat.join(timeout=1)

    def _wait_grace(self, session: LiveSession, stop: threading.Event) -> None:
        """等这一轮跑完（或宽限期到）。**不关上游**——关掉等于中止任务。

        宽度由 `state.grace_seconds` 决定（单测里压到百毫秒级）。循环而不是
        一次性 sleep：这一轮的最后一个事件到了就能立刻收工，不必空等满。
        """
        deadline = time.time() + self.state.grace_seconds
        while time.time() < deadline and not stop.is_set():
            if not self.state.buffers.has_pending(session.device_id):
                break
            time.sleep(max(0.01, PROMPT_GRACE_POLL_SECONDS))



class _BridgeHTTPServer(ThreadingHTTPServer):
    """手机侧掉线是常态（切网、锁屏、隧道抖动），不要刷一屏堆栈。"""

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # noqa: D102
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class BridgeServer:
    """ThreadingHTTPServer 外壳；start() 非阻塞，stop() 幂等。"""

    def __init__(self, state: BridgeState, *, bind: str = BRIDGE_BIND_HOST,
                 port: int | None = None) -> None:
        self.state = state
        handler = type("BoundHandler", (_Handler,), {"state": state})

        # 从 3181 起顺延：先由适配器挑，再真绑；探测与绑定之间有竞态，
        # 所以绑定失败时继续往后试，而不是直接抛。
        candidates = ([port] if port is not None
                      else list(range(BRIDGE_PORT_BASE, BRIDGE_PORT_BASE + BRIDGE_PORT_SPAN)))
        last_error: Exception | None = None
        httpd = None
        for candidate in candidates:
            try:
                httpd = _BridgeHTTPServer((bind, candidate), handler)
                break
            except OSError as exc:
                last_error = exc
        if httpd is None:
            raise RuntimeError(f"{bind} 上无可用端口：{last_error}")

        self._httpd = httpd
        self._httpd.daemon_threads = True
        state.port = self._httpd.server_address[1]
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self.state.port or 0)

    def start(self) -> int:
        if self._thread and self._thread.is_alive():
            return self.port
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="hermes-mobile-partner-bridge", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        self._thread = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())
