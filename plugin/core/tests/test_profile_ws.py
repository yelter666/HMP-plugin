"""profile_ws.configure_profile 的契约测试：一次短 WS 连接写 ui_meta，读回同 id 响应。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_companion import profile_ws  # noqa: E402


class FakeConn:
    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.closed = None
        self.shut = False
        self.timeouts = []

    def send_text(self, text):
        self.sent.append(text)

    def recv_message(self):
        if not self.frames:
            raise OSError("no more frames")
        return self.frames.pop(0)

    def settimeout(self, value):
        self.timeouts.append(value)

    def close(self, code, reason):
        self.closed = (code, reason)

    def shutdown(self):
        self.shut = True


class ConfigureProfileTests(unittest.TestCase):
    def test_sends_request_and_returns_result(self):
        conn = FakeConn([
            ("text", json.dumps({"jsonrpc": "2.0", "method": "event",
                                 "params": {"type": "gateway.ready"}})),
            ("text", json.dumps({"jsonrpc": "2.0", "id": 1,
                                 "result": {"ok": True, "applied": {"ui_meta": True}}})),
        ])
        seen = []

        def connect(ws_url, ticket, timeout):
            seen.append((ws_url, ticket, timeout))
            return conn

        result = profile_ws.configure_profile(
            "ws://127.0.0.1:1/api/ws", lambda: "ws-ticket", "work",
            {"hermes-bots": {"title": "工作", "color": "#4f7cff"}},
            connect=connect)
        self.assertEqual(result["applied"]["ui_meta"], True)
        self.assertEqual(seen, [("ws://127.0.0.1:1/api/ws", "ws-ticket", 12.0)])
        sent = json.loads(conn.sent[0])
        self.assertEqual(sent["method"], "profiles.configure")
        self.assertEqual(sent["params"]["name"], "work")
        self.assertEqual(sent["params"]["ui_meta"]["hermes-bots"]["title"], "工作")
        self.assertEqual(conn.closed, (1000, "done"))
        self.assertTrue(conn.shut)

    def test_upstream_error_becomes_typed_error(self):
        conn = FakeConn([
            ("text", json.dumps({"jsonrpc": "2.0", "id": 1,
                                 "error": {"code": 5064, "message": "config ignored"}})),
        ])
        with self.assertRaises(profile_ws.ProfileWsError) as ctx:
            profile_ws.configure_profile("ws://h/api/ws", lambda: "t", "work", {},
                                         connect=lambda *a: conn)
        self.assertEqual(ctx.exception.code, "UPSTREAM_REFUSED")
        self.assertIn("config ignored", ctx.exception.message)
        self.assertEqual(conn.closed, (1000, "done"))

    def test_connect_failure_becomes_typed_error(self):
        def boom(*args):
            raise OSError("connection refused")

        with self.assertRaises(profile_ws.ProfileWsError) as ctx:
            profile_ws.configure_profile("ws://h/api/ws", lambda: "t", "work", {},
                                         connect=boom)
        self.assertEqual(ctx.exception.code, "GATEWAY_WS_FAILED")


if __name__ == "__main__":
    unittest.main()
