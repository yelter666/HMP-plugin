"""经上游 WebSocket 调 `profiles.configure`：写 profile 的显示名称 / 头像颜色。

为什么单独走 WS：显示名称（``ui_meta.hermes-bots.title``）与头像颜色
（``ui_meta.hermes-bots.color``）在网关只有 JSON-RPC ``profiles.configure`` 能写，
没有对应的 REST 端点（``PUT /api/profiles/{name}/description`` 只写描述、
``PATCH /api/profiles/{name}`` 对非 default 是真重命名并移动目录）。
桌面端新建/编辑智能体时也是用这一步把标题和色板值写进 ``profile.yaml``。

做法：每次现取一张 ``interactive`` 票，开一条短连接，发一帧请求，
读回同 id 的 result 后立即关闭；不复用连接、不落票据。
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from .constants import GATEWAY_WS_PROTOCOL, GATEWAY_WS_TICKET_PREFIX
from .wsproto import WSClosed, WSError, client_connect


class ProfileWsError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


Connect = Callable[[str, str, float], Any]


def _default_connect(ws_url: str, ticket: str, timeout: float) -> Any:
    conn, _negotiated = client_connect(
        ws_url,
        subprotocols=[GATEWAY_WS_PROTOCOL, GATEWAY_WS_TICKET_PREFIX + ticket],
        timeout=timeout,
    )
    return conn


def configure_profile(ws_url: str, mint_ticket: Callable[[], str], name: str,
                      ui_meta: dict[str, Any], *, timeout: float = 12.0,
                      connect: Connect | None = None) -> dict[str, Any]:
    """写 ``ui_meta`` 到指定 profile；返回网关的 result（含 ``applied``）。"""
    connector = connect or _default_connect
    conn = None
    try:
        ticket = mint_ticket()
        conn = connector(ws_url, ticket, timeout)
        request = {"jsonrpc": "2.0", "id": 1, "method": "profiles.configure",
                   "params": {"name": name, "ui_meta": ui_meta}}
        conn.send_text(json.dumps(request, ensure_ascii=False))
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise ProfileWsError("GATEWAY_WS_TIMEOUT", "等待网关确认超时")
            try:
                conn.settimeout(remaining)
            except OSError:
                pass
            kind, data = conn.recv_message()
            if kind != "text":
                continue
            try:
                message = json.loads(data)
            except (TypeError, ValueError):
                continue
            if not isinstance(message, dict) or message.get("id") != 1:
                continue          # gateway.ready 等事件帧或无关回包
            error = message.get("error")
            if isinstance(error, dict):
                text = str(error.get("message") or error.get("code") or "网关拒绝了请求")
                raise ProfileWsError("UPSTREAM_REFUSED", text)
            result = message.get("result")
            return result if isinstance(result, dict) else {}
    except ProfileWsError:
        raise
    except WSClosed as exc:
        raise ProfileWsError("GATEWAY_WS_REFUSED", f"网关关闭了连接：{exc.reason or exc.code}") from exc
    except WSError as exc:
        raise ProfileWsError("GATEWAY_WS_REFUSED", f"网关拒绝 WebSocket：{exc.reason}") from exc
    except (OSError, TimeoutError, ValueError) as exc:
        raise ProfileWsError("GATEWAY_WS_FAILED", f"连接网关失败：{exc}") from exc
    finally:
        if conn is not None:
            try:
                conn.close(1000, "done")
            except Exception:  # noqa: BLE001 - 收尾失败不影响结果
                pass
            try:
                conn.shutdown()
            except Exception:  # noqa: BLE001
                pass
