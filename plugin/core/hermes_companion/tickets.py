"""票据代理：桥代替手机去换 Hermes 的一次性票据。

事实依据（P1 实测，本机 Hermes 0.23.5）：
- `hermes gateway tickets --serve` 走 stdin/stdout 行协议：
  · 首行 hello 带 endpoint（api_origin / capabilities / authority_epoch）
  · 之后每行 `{"id": "...", "purpose": "native-http"|"interactive"}` →
    回 `{"ok": true, "id": "...", "ticket": "<43 chars>", "expires_in": ...}`
- `hermes gateway attach --json` 一次性返回 url + ticket，票据 30s 过期。

设计原则：票据是**凭证**，只存在于桥的内存里，不给手机、不落盘、不写日志。
手机只持有自己的设备令牌。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .constants import TICKET_PURPOSE_HTTP, TICKET_PURPOSE_WS


class TicketError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class EndpointInfo:
    api_origin: str = ""
    capabilities: list[str] = field(default_factory=list)
    authority_epoch: int = 0
    supervisor: str = ""
    instance_id: str = ""
    protocol: str = ""

    @property
    def ws_url(self) -> str:
        """http(s) → ws(s)，路径固定 /api/ws。"""
        origin = self.api_origin.rstrip("/")
        if origin.startswith("https://"):
            return "wss://" + origin[len("https://"):] + "/api/ws"
        if origin.startswith("http://"):
            return "ws://" + origin[len("http://"):] + "/api/ws"
        return origin + "/api/ws"

    @property
    def is_canonical(self) -> bool:
        return "session-authority-v1" in self.capabilities


@dataclass
class Ticket:
    """带上过期时间，调用方据此决定是否提前换新。"""

    value: str
    purpose: str
    expires_at: float

    def fresh(self, margin: float = 5.0) -> bool:
        return time.time() < (self.expires_at - margin)


class TicketBroker:
    """长驻 tickets --serve 会话。线程安全，断线自动重启一次。"""

    def __init__(self, hermes_bin: str | None = None, *, profile: str | None = None) -> None:
        self.hermes_bin = hermes_bin or shutil.which("hermes") or "hermes"
        self.profile = profile
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.RLock()
        self._seq = 0
        self.endpoint = EndpointInfo()

    # ---- 生命周期 ----
    def _spawn(self) -> EndpointInfo:
        cmd = [self.hermes_bin, "gateway", "tickets", "--serve", "--json"]
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        hello = proc.stdout.readline().strip() if proc.stdout else ""
        if not hello:
            err = (proc.stderr.read() if proc.stderr else "")[-300:]
            raise TicketError("GATEWAY_UNAVAILABLE", f"取票进程未返回 hello：{err or 'no output'}")
        try:
            data = json.loads(hello)
        except json.JSONDecodeError as exc:
            raise TicketError("GATEWAY_PROTOCOL", f"hello 不是 JSON：{exc}") from exc

        endpoint = data.get("endpoint") or {}
        self.endpoint = EndpointInfo(
            api_origin=endpoint.get("api_origin", ""),
            capabilities=list(endpoint.get("capabilities") or []),
            authority_epoch=int(endpoint.get("authority_epoch") or 0),
            supervisor=str(endpoint.get("supervisor") or ""),
            instance_id=str(endpoint.get("instance_id") or ""),
            protocol=str(data.get("protocol") or ""),
        )
        self._proc = proc
        return self.endpoint

    def ensure(self) -> EndpointInfo:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return self._spawn()
            return self.endpoint

    def stop(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is None:
                return
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ---- 取票 ----
    def mint(self, purpose: str = TICKET_PURPOSE_HTTP, *,
             profile: str | None = None) -> Ticket:
        """换一张票据。票据明文只交给调用方（桥自己），不进返回值以外的任何地方。

        ``profile`` 为同网关上的另一个 profile 取票（``?profile=<name>`` 路由 /
        该 profile 的 ``/api/profiles/{name}/*``）。不传则沿用构造时的默认 profile。
        目标 profile 必须被运行中的网关服务，否则上游回 ``profile_not_served``。
        """
        with self._lock:
            self.ensure()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise TicketError("GATEWAY_UNAVAILABLE", "取票通道未就绪")

            self._seq += 1
            request_id = f"t{self._seq}"
            payload: dict = {"id": request_id, "purpose": purpose}
            target = profile or self.profile
            if target:
                payload["profile"] = target
            try:
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline().strip()
            except (BrokenPipeError, OSError) as exc:
                self._proc = None
                raise TicketError("GATEWAY_UNAVAILABLE", f"取票进程已断开：{exc}") from exc

            if not line:
                self._proc = None
                raise TicketError("GATEWAY_UNAVAILABLE", "取票进程无响应（可能没有就绪的网关）")
            try:
                data = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TicketError("GATEWAY_PROTOCOL", f"票据响应不是 JSON：{exc}") from exc
            if not data.get("ok") or not data.get("ticket"):
                raise TicketError("TICKET_REFUSED", f"网关拒绝出票：{data.get('error') or data}")

            ttl = float(data.get("expires_in") or 30)
            return Ticket(value=data["ticket"], purpose=purpose, expires_at=time.time() + ttl)

    def mint_http(self, profile: str | None = None) -> Ticket:
        return self.mint(TICKET_PURPOSE_HTTP, profile=profile)

    def mint_ws(self, profile: str | None = None) -> Ticket:
        return self.mint(TICKET_PURPOSE_WS, profile=profile)

    # ---- 便捷：attach 模式（一次性，适合 CLI 首次探测）----
    def attach(self) -> dict:
        raw = subprocess.run(
            [self.hermes_bin, "gateway", "attach", "--json"],
            capture_output=True, text=True, timeout=60,
        )
        lines = [ln for ln in raw.stdout.splitlines() if ln.startswith("{")]
        if not lines:
            raise TicketError("GATEWAY_UNAVAILABLE", f"attach 失败 rc={raw.returncode}")
        return json.loads(lines[-1])
