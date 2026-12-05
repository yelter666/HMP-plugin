"""RFC6455 编解码单测。

用 BytesIO 当读写端，不绑端口：帧层面的错一旦上线，表现是「连上但没反应」，
极难排查，所以这里把每个位都钉死。
"""
from __future__ import annotations

import io
import json
import socket
import struct
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.wsproto import (  # noqa: E402
    CLOSE_INVALID_PAYLOAD,
    CLOSE_PROTOCOL_ERROR,
    CLOSE_TOO_BIG,
    OP_BINARY,
    OP_CLOSE,
    OP_PING,
    OP_TEXT,
    WSConnection,
    WSClosed,
    WSError,
    accept_key,
    build_close,
    client_connect,
    encode_frame,
    parse_close,
    parse_headers,
    read_frame,
)


def _pair(conn_bytes: bytes, *, is_server: bool = True) -> WSConnection:
    """把一段原始字节包成 WSConnection：reader 喂字节，writer 收字节。"""
    return WSConnection(
        sock=type("S", (), {"settimeout": lambda *a: None, "shutdown": lambda *a: None,
                           "close": lambda *a: None, "fileno": lambda *a: 0})(),
        read_file=io.BytesIO(conn_bytes),
        write_file=io.BytesIO(),
        is_server=is_server,
    )


class HandshakeTest(unittest.TestCase):
    def test_accept_key_matches_rfc_vector(self):
        # RFC6455 §1.3 的官方示例
        self.assertEqual(accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
                         "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_parse_headers_merges_duplicates(self):
        raw = (b"GET /ws HTTP/1.1\r\nHost: a\r\n"
               b"Sec-WebSocket-Protocol: x\r\nSec-WebSocket-Protocol: y\r\n\r\n")
        headers = parse_headers(raw)
        self.assertEqual(headers["host"], "a")
        self.assertEqual(headers["sec-websocket-protocol"], "x, y")


class FrameTest(unittest.TestCase):
    def test_text_roundtrip_masked(self):
        frame = encode_frame(OP_TEXT, "你好".encode(), mask=True)
        conn = _pair(frame, is_server=True)
        kind, data = conn.recv_message()
        self.assertEqual(kind, "text")
        self.assertEqual(data, "你好")

    def test_binary_roundtrip(self):
        frame = encode_frame(OP_BINARY, b"\x00\x01\x02", mask=True)
        kind, data = _pair(frame).recv_message()
        self.assertEqual((kind, data), ("binary", b"\x00\x01\x02"))

    def test_server_must_reject_unmasked_client_frame(self):
        with self.assertRaises(WSError) as ctx:
            read_frame(io.BytesIO(encode_frame(OP_TEXT, b"x", mask=False)), is_server=True)
        self.assertEqual(ctx.exception.code, CLOSE_PROTOCOL_ERROR)

    def test_client_must_reject_masked_server_frame(self):
        with self.assertRaises(WSError):
            read_frame(io.BytesIO(encode_frame(OP_TEXT, b"x", mask=True)), is_server=False)

    def test_fragmented_message_is_reassembled(self):
        frag1 = encode_frame(OP_TEXT, "前半".encode(), fin=False, mask=True)
        frag2 = encode_frame(0x0, "后半".encode(), fin=True, mask=True)
        kind, data = _pair(frag1 + frag2).recv_message()
        self.assertEqual(data, "前半后半")

    def test_ping_is_answered_and_not_returned(self):
        frame = encode_frame(OP_PING, b"hi", mask=True) + encode_frame(OP_TEXT, b"ok", mask=True)
        conn = _pair(frame)
        kind, data = conn.recv_message()
        self.assertEqual((kind, data), ("text", "ok"))
        out = conn._writer.getvalue()
        self.assertEqual(out[0] & 0x0F, 0x0A, "应回一个 pong 帧")
        self.assertIn(b"hi", out)

    def test_close_frame_raises_with_code(self):
        frame = encode_frame(OP_CLOSE, build_close(4401, "revoked"), mask=True)
        conn = _pair(frame)
        with self.assertRaises(WSClosed) as ctx:
            conn.recv_message()
        self.assertEqual(ctx.exception.code, 4401)
        self.assertEqual(ctx.exception.reason, "revoked")

    def test_oversize_frame_rejected_before_allocation(self):
        header = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", 1 << 30) + b"\x00\x00\x00\x00"
        with self.assertRaises(WSError) as ctx:
            read_frame(io.BytesIO(header), is_server=True, max_frame=1024)
        self.assertEqual(ctx.exception.code, CLOSE_TOO_BIG)

    def test_invalid_utf8_text_closes_1007(self):
        frame = encode_frame(OP_TEXT, b"\xff\xfe", mask=True)
        with self.assertRaises(WSError) as ctx:
            _pair(frame).recv_message()
        self.assertEqual(ctx.exception.code, CLOSE_INVALID_PAYLOAD)

    def test_close_payload_roundtrip(self):
        self.assertEqual(parse_close(build_close(1012, "restart")), (1012, "restart"))
        self.assertEqual(parse_close(b""), (1005, ""))

    def test_new_data_frame_during_fragment_is_protocol_error(self):
        bad = (encode_frame(OP_TEXT, b"a", fin=False, mask=True)
               + encode_frame(OP_TEXT, b"b", fin=True, mask=True))
        with self.assertRaises(WSError):
            _pair(bad).recv_message()


class ClientHandshakeTest(unittest.TestCase):
    """回归：101 与首帧同包时，帧不能丢。

    Hermes 升级后立刻发 gateway.ready。若握手把多读的字节丢掉，
    手机看到的是「连上但一条消息都没有」，且没有任何错误可查。
    """

    def test_frame_coalesced_with_101_is_delivered(self):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        ready = json.dumps({"jsonrpc": "2.0", "method": "event",
                            "params": {"type": "gateway.ready"}}).encode()
        errors: list[BaseException] = []

        def serve() -> None:
            try:
                client, _ = srv.accept()
                raw = b""
                while b"\r\n\r\n" not in raw:
                    raw += client.recv(4096)
                key = ""
                for line in raw.decode("latin-1").split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept_key(key)}\r\n"
                    "Sec-WebSocket-Protocol: v1\r\n\r\n"
                ).encode("latin-1")
                # 关键：一次 sendall 把 101 和首帧打进同一个 TCP 段
                client.sendall(resp + encode_frame(OP_TEXT, ready, mask=False))
                client.recv(1024)
                client.close()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                srv.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        conn, negotiated = client_connect(f"ws://127.0.0.1:{port}/api/ws",
                                           subprotocols=["v1"], timeout=5)
        conn.settimeout(3)
        try:
            kind, data = conn.recv_message()
            self.assertEqual(negotiated, "v1")
            self.assertEqual(kind, "text")
            self.assertIn("gateway.ready", data)
        finally:
            conn.dispose()
            thread.join(timeout=2)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
