"""最小 RFC6455 实现（纯标准库）。

为什么自己写而不是用 `websockets`：
桥跑在宿主进程里（Hermes 插件线程 / CLI 进程），宿主的 Python 不保证装过
第三方 WS 库（本机 system python3 就没有，插件安装也不该要求用户 pip）。
约 400 行换来「零依赖 + 行为可测」，值得。

只实现移动伴侣真正用到的部分：
- 握手（服务端接在 BaseHTTPRequestHandler 上，客户端连回环网关）
- 文本/二进制消息、分片重组、ping/pong、close
- 单帧与整条消息的大小上限（默认 8 MiB / 16 MiB）
明确不做：扩展协商（permessage-deflate）、wss 客户端
（远程模式的 TLS 由 cloudflared 在桥外面终结）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from typing import Any, Iterable, Sequence

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# 帧操作码
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024

# 关闭码
CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL_ERROR = 1002
CLOSE_UNSUPPORTED_DATA = 1003
CLOSE_INVALID_PAYLOAD = 1007
CLOSE_POLICY_VIOLATION = 1008
CLOSE_TOO_BIG = 1009
CLOSE_INTERNAL_ERROR = 1011
CLOSE_SERVICE_RESTART = 1012


class WSError(Exception):
    """带关闭码的协议错误；调用方据此决定回什么帧。"""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class WSClosed(Exception):
    """对端（或本地）关闭了连接。"""

    def __init__(self, code: int = 1005, reason: str = "") -> None:
        super().__init__(f"closed {code} {reason}".strip())
        self.code = code
        self.reason = reason


# ---------------------------------------------------------------- 握手


def accept_key(key: str) -> str:
    digest = hashlib.sha1((key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def new_key() -> str:
    return base64.b64encode(os.urandom(16)).decode("ascii")


def _header_lines(raw: bytes) -> list[str]:
    text = raw.decode("latin-1")
    return [line for line in text.split("\r\n") if line]


def parse_headers(raw: bytes) -> dict[str, str]:
    """请求/响应头 → 小写键字典（同名多值用 ", " 合并）。"""
    out: dict[str, str] = {}
    for line in _header_lines(raw)[1:]:
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        key = name.strip().lower()
        value = value.strip()
        out[key] = f"{out[key]}, {value}" if key in out else value
    return out


def _pick_subprotocol(offered: Sequence[str], supported: Sequence[str]) -> str:
    for candidate in offered:
        if candidate in supported:
            return candidate
    return ""


def server_accept(handler: Any, *, subprotocols: Sequence[str] = ()) -> tuple["WSConnection", str]:
    """完成服务端握手。handler 是 BaseHTTPRequestHandler 实例。

    校验失败抛 WSError；调用方负责回 400/426 并断开。
    """
    headers = {k.lower(): (v or "") for k, v in handler.headers.items()}
    if "websocket" not in headers.get("upgrade", "").lower():
        raise WSError(CLOSE_PROTOCOL_ERROR, "missing Upgrade: websocket")
    if "upgrade" not in headers.get("connection", "").lower():
        raise WSError(CLOSE_PROTOCOL_ERROR, "missing Connection: Upgrade")
    if headers.get("sec-websocket-version", "") != "13":
        raise WSError(CLOSE_PROTOCOL_ERROR, "unsupported Sec-WebSocket-Version")
    key = headers.get("sec-websocket-key", "").strip()
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            raise ValueError
    except Exception as exc:  # noqa: BLE001 - 任何解码失败都算坏 key
        raise WSError(CLOSE_PROTOCOL_ERROR, "bad Sec-WebSocket-Key") from exc

    offered = [v.strip() for v in headers.get("sec-websocket-protocol", "").split(",") if v.strip()]
    negotiated = _pick_subprotocol(offered, subprotocols)

    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_key(key))
    if negotiated:
        handler.send_header("Sec-WebSocket-Protocol", negotiated)
    handler.end_headers()
    try:
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass

    conn = WSConnection(
        handler.connection, read_file=handler.rfile, write_file=handler.wfile,
        is_server=True,
    )
    return conn, negotiated


def client_connect(url: str, *, subprotocols: Sequence[str] = (), timeout: float = 8.0,
                   extra_headers: Iterable[tuple[str, str]] = ()) -> tuple["WSConnection", str]:
    """连接上游 /api/ws。

    刻意不发 Origin：Hermes 的 ws_host_origin_reason 对缺省 Origin 直接放行，
    而发一个不匹配的 Origin 会被判 origin_mismatch。Host 头必须带端口，
    否则 host_mismatch。
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("ws", "http"):
        raise WSError(CLOSE_PROTOCOL_ERROR, f"暂不支持的上游 scheme：{parsed.scheme}（wss 由隧道终结）")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/api/ws"
    if parsed.query:
        path += "?" + parsed.query

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        key = new_key()
        host_header = f"{host}:{port}" if port not in (80, 443) else host
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if subprotocols:
            lines.append("Sec-WebSocket-Protocol: " + ", ".join(subprotocols))
        for name, value in extra_headers:
            lines.append(f"{name}: {value}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))

        raw = _read_until(sock, b"\r\n\r\n")
        head, _, leftover = raw.partition(b"\r\n\r\n")
        status_line = _header_lines(head)[0]
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or parts[1] != "101":
            raise WSError(CLOSE_PROTOCOL_ERROR, f"上游拒绝升级：{status_line[:120]}")
        resp = parse_headers(head)
        if resp.get("sec-websocket-accept") != accept_key(key):
            raise WSError(CLOSE_PROTOCOL_ERROR, "Sec-WebSocket-Accept 不匹配")
        negotiated = resp.get("sec-websocket-protocol", "").strip()
        # 上游若协商出我们没请求的子协议，属于协议错误
        if negotiated and negotiated not in subprotocols:
            raise WSError(CLOSE_PROTOCOL_ERROR, f"上游协商出未请求的子协议：{negotiated}")
        reader = _PrefixedReader(leftover, sock.makefile("rb")) if leftover else sock.makefile("rb")
        conn = WSConnection(sock, read_file=reader, is_server=False)
        sock.settimeout(None)
        return conn, negotiated
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _read_until(sock: socket.socket, needle: bytes) -> bytes:
    data = b""
    while needle not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise WSError(CLOSE_PROTOCOL_ERROR, "握手期连接被对端关闭")
        data += chunk
        if len(data) > MAX_HEADER_BYTES:
            raise WSError(CLOSE_PROTOCOL_ERROR, "握手头过大")
    return data


# ---------------------------------------------------------------- 帧编解码


def encode_frame(opcode: int, payload: bytes, *, fin: bool = True, mask: bool = False) -> bytes:
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header += struct.pack("!H", length)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", length)
    if not mask:
        return bytes(header) + payload
    key = os.urandom(4)
    masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + key + masked


def build_close(code: int, reason: str = "") -> bytes:
    payload = struct.pack("!H", code) + reason.encode("utf-8")[:123]
    return payload


def parse_close(payload: bytes) -> tuple[int, str]:
    if len(payload) < 2:
        return 1005, ""
    code = struct.unpack("!H", payload[:2])[0]
    return code, payload[2:].decode("utf-8", "replace")


def _read_exact(reader: Any, size: int) -> bytes:
    data = reader.read(size)
    if data is None or len(data) != size:
        raise WSClosed(1006, "连接在帧中途结束")
    return data


def read_frame(reader: Any, *, is_server: bool, max_frame: int = MAX_FRAME_BYTES):
    head = _read_exact(reader, 2)
    b0, b1 = head[0], head[1]
    fin = bool(b0 & 0x80)
    if b0 & 0x70:
        raise WSError(CLOSE_PROTOCOL_ERROR, "RSV 位非零（未协商扩展）")
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if opcode >= 0x8:
        if not fin:
            raise WSError(CLOSE_PROTOCOL_ERROR, "控制帧不能分片")
        if length > 125:
            raise WSError(CLOSE_PROTOCOL_ERROR, "控制帧过长")
    if length == 126:
        length = struct.unpack("!H", _read_exact(reader, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(reader, 8))[0]
    if length > max_frame:
        raise WSError(CLOSE_TOO_BIG, f"帧超过上限（{length} > {max_frame}）")
    # 客户端必须掩码，服务端必须不掩码；反了就是协议错误
    if is_server and not masked:
        raise WSError(CLOSE_PROTOCOL_ERROR, "客户端帧未掩码")
    if not is_server and masked:
        raise WSError(CLOSE_PROTOCOL_ERROR, "服务端帧不应掩码")

    key = _read_exact(reader, 4) if masked else b""
    payload = _read_exact(reader, length) if length else b""
    if masked:
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


# ---------------------------------------------------------------- 连接


class _PrefixedReader:
    """先吐 prefix 剩余字节，再读真实 socket。

    为什么需要它：握手用 recv(4096) 读响应头，服务端若把 101 和第一个
    WS 帧写在同一个 TCP 段里，多读到的就是**已经属于帧流**的字节。
    直接丢掉会让客户端「连上但一帧都收不到」——Hermes 恰好是升级后
    立刻发 gateway.ready，所以这不是理论问题。
    """

    def __init__(self, prefix: bytes, reader: Any) -> None:
        self._buf = bytearray(prefix)
        self._reader = reader

    def read(self, size: int) -> bytes:
        if not self._buf:
            return self._reader.read(size)
        chunk = bytes(self._buf[:size])
        del self._buf[:size]
        if len(chunk) == size:
            return chunk
        rest = self._reader.read(size - len(chunk))
        return chunk + (rest or b"")


class WSConnection:
    """一条已建立的 WS 连接。发送线程安全，接收单线程。"""

    def __init__(self, sock: socket.socket, *, read_file: Any = None, write_file: Any = None,
                 is_server: bool = False, max_frame: int = MAX_FRAME_BYTES,
                 max_message: int = MAX_MESSAGE_BYTES) -> None:
        self.sock = sock
        self.is_server = is_server
        self.max_frame = max_frame
        self.max_message = max_message
        self._reader = read_file if read_file is not None else sock.makefile("rb")
        self._writer = write_file if write_file is not None else sock.makefile("wb")
        self._send_lock = threading.Lock()
        self._closed = False
        self.last_pong_at = time.time()
        self.bytes_in = 0
        self.bytes_out = 0

    # ---- 发送 ----
    def _write(self, opcode: int, payload: bytes) -> None:
        frame = encode_frame(opcode, payload, mask=not self.is_server)
        with self._send_lock:
            if self._closed:
                raise WSClosed(1006, "本地已关闭")
            try:
                self._writer.write(frame)
                self._writer.flush()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._closed = True
                raise WSClosed(1006, f"写失败：{exc}") from exc
            self.bytes_out += len(frame)

    def send_text(self, text: str) -> None:
        self._write(OP_TEXT, text.encode("utf-8"))

    def send_json(self, obj: Any) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def ping(self, data: bytes = b"") -> None:
        self._write(OP_PING, data)

    def pong(self, data: bytes = b"") -> None:
        self._write(OP_PONG, data)

    def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        if self._closed:
            return
        try:
            self._write(OP_CLOSE, build_close(code, reason))
        except WSClosed:
            pass
        self._closed = True

    def shutdown(self) -> None:
        """强制唤醒阻塞中的 recv（另一线程关闭时用）。"""
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def settimeout(self, value: float | None) -> None:
        try:
            self.sock.settimeout(value)
        except OSError:
            pass

    def dispose(self) -> None:
        """彻底释放：唤醒阻塞读并关闭文件对象与 socket。进程退出前用。"""
        self.shutdown()
        for handle in (self._reader, self._writer):
            try:
                handle.close()
            except Exception:  # noqa: BLE001 - 关闭路径不允许抛
                pass
        try:
            self.sock.close()
        except OSError:
            pass

    @property
    def closed(self) -> bool:
        return self._closed

    # ---- 接收 ----
    def recv_message(self) -> tuple[str, Any]:
        """返回 ("text", str) 或 ("binary", bytes)。ping/pong 自动处理。"""
        chunks: list[bytes] = []
        size = 0
        first_op: int | None = None
        while True:
            fin, opcode, payload = read_frame(self._reader, is_server=self.is_server,
                                              max_frame=self.max_frame)
            self.bytes_in += len(payload)
            if opcode == OP_CLOSE:
                code, reason = parse_close(payload)
                if not self._closed:
                    try:
                        self._write(OP_CLOSE, build_close(code or CLOSE_NORMAL, ""))
                    except WSClosed:
                        pass
                self._closed = True
                raise WSClosed(code, reason)
            if opcode == OP_PING:
                try:
                    self.pong(payload)
                except WSClosed:
                    pass
                continue
            if opcode == OP_PONG:
                self.last_pong_at = time.time()
                continue
            if opcode in (OP_TEXT, OP_BINARY):
                if first_op is not None:
                    raise WSError(CLOSE_PROTOCOL_ERROR, "分片未结束又收到新数据帧")
                first_op = opcode
                chunks = [payload]
                size = len(payload)
            elif opcode == OP_CONT:
                if first_op is None:
                    raise WSError(CLOSE_PROTOCOL_ERROR, "无起始帧的续帧")
                chunks.append(payload)
                size += len(payload)
            else:
                raise WSError(CLOSE_PROTOCOL_ERROR, f"未知操作码 {opcode}")
            if size > self.max_message:
                raise WSError(CLOSE_TOO_BIG, "消息超过上限")
            if fin:
                break

        data = b"".join(chunks)
        if first_op == OP_BINARY:
            return "binary", data
        try:
            return "text", data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WSError(CLOSE_INVALID_PAYLOAD, f"文本帧不是合法 UTF-8：{exc}") from exc
