"""上游链路：桥代替手机去连 Hermes 的 /api/ws。

三件事必须做对，否则手机那头会表现为「连上了但一片空白」：

1. **票据走子协议**。上游要求同时声明 `hermes-gateway-v1` 与
   `hermes-gateway-ticket.<ticket>`，且票据协议只能有一个，
   否则返回 `invalid`（web_server_boundary.py:161）。
2. **不发 Origin**。Hermes 的 `ws_host_origin_reason` 对缺省 Origin 放行，
   发了不匹配的反而判 origin_mismatch。
3. **票据是一次性的**。握手失败即作废，必须重新换票，不能复用。
"""
from __future__ import annotations

from typing import Any

from .constants import (
    GATEWAY_WS_PROTOCOL,
    GATEWAY_WS_TICKET_PREFIX,
    TICKET_PURPOSE_HTTP,
    TICKET_PURPOSE_WS,
    WS_UPSTREAM_CONNECT_TIMEOUT,
)
from .tickets import TicketBroker, TicketError
from .wsproto import WSConnection, WSClosed, WSError, client_connect


class UpstreamLink:
    """一次连接一个实例。断线由上层（桥）决定要不要重连。"""

    def __init__(self, broker: TicketBroker, *, connect_timeout: float = WS_UPSTREAM_CONNECT_TIMEOUT) -> None:
        self.broker = broker
        self.connect_timeout = connect_timeout
        self.conn: WSConnection | None = None
        self.negotiated = ""
        self.purpose = ""
        self.attempts: list[str] = []

    # ---- 连接 ----
    def connect(self) -> str:
        endpoint = self.broker.ensure()
        if not endpoint.api_origin:
            raise TicketError("GATEWAY_UNAVAILABLE",
                              "取票进程没有给出 api_origin（网关未就绪）")

        # interactive 是官方为 WS 定义的用途；万一某个版本只认 native-http，退一次
        last_error = ""
        for purpose in (TICKET_PURPOSE_WS, TICKET_PURPOSE_HTTP):
            ticket = self.broker.mint(purpose)
            protocols = [GATEWAY_WS_PROTOCOL, GATEWAY_WS_TICKET_PREFIX + ticket.value]
            try:
                conn, negotiated = client_connect(
                    endpoint.ws_url, subprotocols=protocols, timeout=self.connect_timeout,
                )
            except WSError as exc:
                last_error = f"{purpose}: {exc.reason}"
                self.attempts.append(last_error)
                continue            # 票据已随握手失败作废，下一轮重新换票
            except OSError as exc:
                last_error = f"{purpose}: 连接失败 {exc}"
                self.attempts.append(last_error)
                continue
            self.conn = conn
            self.negotiated = negotiated
            self.purpose = purpose
            return negotiated

        raise TicketError(
            "GATEWAY_WS_REFUSED",
            "网关拒绝 WebSocket 升级：" + ("；".join(self.attempts[-2:]) or last_error or "未知原因"),
        )

    # ---- 转发 ----
    def recv_message(self) -> tuple[str, Any]:
        if self.conn is None:
            raise WSClosed(4503, "上游未连接")
        return self.conn.recv_message()

    def send_text(self, text: str) -> None:
        if self.conn is None:
            raise WSClosed(4500, "上游未连接")
        self.conn.send_text(text)

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self.conn is not None:
            self.conn.close(code, reason)

    def shutdown(self) -> None:
        if self.conn is not None:
            self.conn.shutdown()

    def settimeout(self, value: float | None) -> None:
        if self.conn is not None:
            self.conn.settimeout(value)

    @property
    def conn_or_none(self) -> WSConnection | None:
        return self.conn
