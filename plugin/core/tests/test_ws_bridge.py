"""WS 透传端到端单测：真端口、真握手、真转帧。

上游用一个假的 Hermes 网关（同样的 /api/ws 与子协议），这样能在不依赖
本机 Hermes 的情况下把每条映射都验一遍：
- 白名单外的帧不得到达上游
- 宿主的 server request 能下发、回执能上行、伪造回执被丢
- 撤销设备 / 上游 1012 / 上游不可用 三种收场方式都正确翻译给手机
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.bridge import BridgeServer, BridgeState  # noqa: E402
from hermes_companion.constants import GATEWAY_WS_PROTOCOL, WS_PROTOCOL  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.tickets import EndpointInfo, Ticket, TicketError  # noqa: E402
from hermes_companion.wsproto import (  # noqa: E402
    CLOSE_SERVICE_RESTART,
    WSClosed,
    WSError,
    client_connect,
    server_accept,
)

READY_EVENT = {"jsonrpc": "2.0", "method": "event",
               "params": {"type": "gateway.ready",
                          "payload": {"session_authority": True,
                                      "capabilities": ["session-authority-v1"],
                                      "replay_epoch": "epoch-1"}}}


def event_frame(seq: int, text: str, *, kind: str = "message.delta",
                epoch: str = "epoch-1") -> str:
    """一条带水位的事件帧：形状与真实网关一致（seq/replay_epoch 在 params 里）。"""
    return json.dumps({
        "jsonrpc": "2.0", "method": "event",
        "params": {"type": kind, "payload": {"text": text},
                   "seq": seq, "replay_epoch": epoch},
    }, ensure_ascii=False)


class _FakeHost(HostAdapter):
    kind = "test"

    def install_id(self) -> str:
        return "test-install-id"

    def host_name(self) -> str:
        return "test-host"

    def gateway_state(self) -> str:
        return "ready"


class _FakeBroker:
    """假票据代理：只提供一条指向假上游的地址。"""

    def __init__(self, api_origin: str, *, fail: bool = False) -> None:
        self.endpoint = EndpointInfo(api_origin=api_origin, capabilities=["session-authority-v1"])
        self.fail = fail
        self.minted: list[str] = []

    def ensure(self) -> EndpointInfo:
        if self.fail:
            raise TicketError("GATEWAY_UNAVAILABLE", "网关未就绪（测试注入）")
        return self.endpoint

    def mint(self, purpose: str = "native-http", *, profile: str | None = None) -> Ticket:
        self.minted.append(purpose)
        return Ticket(value="tkt-" + purpose, purpose=purpose, expires_at=time.time() + 30)


# `desktop.sessions` 的假 REST 应答故意压慢，用来验证它不堵后续本地帧。
SLOW_SESSIONS_DELAY = 0.5


def make_upstream():
    """起一个假网关，返回 (server, records)。"""
    records = {"received": [], "accepted": 0, "negotiated": "", "closed_with": None,
               "upstream_closed": []}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:
            return None

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/api/sessions"):
                time.sleep(SLOW_SESSIONS_DELAY)
                body = json.dumps({"sessions": [
                    {"id": "s1", "title": "慢会话", "message_count": 1}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            conn, negotiated = server_accept(self, subprotocols=[GATEWAY_WS_PROTOCOL])
            self.close_connection = True
            records["accepted"] += 1
            records["negotiated"] = negotiated
            conn.send_text(json.dumps(READY_EVENT))
            try:
                while True:
                    kind, data = conn.recv_message()
                    if kind != "text":
                        continue
                    msg = json.loads(data)
                    records["received"].append(msg)
                    method = msg.get("method")
                    if method == "session.list":
                        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                                   "result": {"sessions": [{"id": "s1",
                                                                            "session_id": "s1",
                                                                            "title": "测试会话"}]}}))
                        # 宿主主动下发一个审批请求，验证手机能回执
                        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 77,
                                                   "method": "approval.request",
                                                   "params": {"prompt_id": "p1"}}))
                    elif method == "session.create":
                        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {
                            "session_id": "s-new", "stored_session_id": "s-new",
                            "messages": [], "message_count": 0, "running": False,
                            "authority_epoch": 1, "replay_epoch": "epoch-1",
                            "last_sequence": 0, "subscription_id": "sub-1", "revision": 1,
                            "execution_generation": 7, "pending": [], "prompts": [],
                            "info": {"desktop_protocol": "hermes-gateway-v1",
                                     "cwd": msg["params"].get("cwd")}}}))
                    elif method == "session.interrupt":
                        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {
                            "ref": {"session_id": "s-new"}, "instance_id": "i-1",
                            "authority_epoch": 1, "revision": 1, "execution_generation": 8,
                            "execution_state": "idle"}}))
                    elif method == "session.resume":
                        conn.close(CLOSE_SERVICE_RESTART, "host restart")
                        records["closed_with"] = CLOSE_SERVICE_RESTART
                        break
                    elif method == "prompt.submit":
                        # 真实网关：先回执，再分段吐正文。第二段刻意延迟——
                        # 手机在第一段之后断开，桥必须替它把第二段留住，
                        # 否则用户看到的就是「发送失败，得手动重发」。
                        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                                   "result": {"accepted": True}}))
                        conn.send_text(event_frame(11, "第一段"))

                        def late() -> None:
                            try:
                                conn.send_text(event_frame(12, "第一段第二段",
                                                           kind="message.complete"))
                            except Exception:  # noqa: BLE001 - 测试里发不出去就算了
                                pass

                        threading.Timer(0.4, late).start()
                    elif "id" in msg:
                        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                                   "result": {"ok": True}}))
            except (WSClosed, OSError) as exc:
                records["upstream_closed"].append(getattr(exc, "code", 0))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, records


class WsBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.upstream, self.records = make_upstream()
        origin = f"http://127.0.0.1:{self.upstream.server_address[1]}"
        self.broker = _FakeBroker(origin)
        self.registry = DeviceRegistry(Path(self.tmp.name) / "devices.json", limit=2)
        self.state = BridgeState(_FakeHost(Path(self.tmp.name)), self.registry, self.broker)
        self.state.public_addr = "http://127.0.0.1:3181"
        # 宽限期压到 1 秒：默认 60 秒，一条用例就等到天荒地老。
        self.state.grace_seconds = 1.0
        self.server = BridgeServer(self.state, bind="127.0.0.1", port=0)
        self.server.start()
        self.base_ws = f"ws://127.0.0.1:{self.server.port}/ws"
        self.conns: list = []

    def tearDown(self) -> None:
        for conn in self.conns:
            conn.dispose()
        self.server.stop()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    # ---- helpers ----
    def _pair(self) -> tuple[str, str]:
        self.state.issue_pairing()
        device, token, _ = self.registry.register(name="iPhone 15")
        return device.device_id, token

    def _connect(self, token: str, *, via_protocol: bool = False):
        protocols = [WS_PROTOCOL]
        headers = []
        if via_protocol:
            protocols.append(f"hermes-companion-token.{token}")
        else:
            headers.append(("Authorization", f"Bearer {token}"))
        conn, negotiated = client_connect(self.base_ws, subprotocols=protocols,
                                          extra_headers=headers, timeout=5)
        conn.settimeout(5)
        self.conns.append(conn)
        self.assertEqual(negotiated, WS_PROTOCOL)
        return conn

    def _recv_json(self, conn) -> dict:
        kind, data = conn.recv_message()
        self.assertEqual(kind, "text")
        return json.loads(data)

    def _wait_for(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    # ---- cases ----
    def test_missing_token_is_rejected_before_upgrade(self):
        with self.assertRaises(WSError) as ctx:
            client_connect(self.base_ws, subprotocols=[WS_PROTOCOL], timeout=5)
        self.assertIn("401", ctx.exception.reason)
        self.assertEqual(self.records["accepted"], 0, "无凭据不该连到上游")

    def test_ready_event_is_forwarded_verbatim(self):
        _, token = self._pair()
        conn = self._connect(token)
        msg = self._recv_json(conn)
        self.assertEqual(msg["params"]["type"], "gateway.ready")
        self.assertEqual(msg["params"]["payload"]["replay_epoch"], "epoch-1",
                         "replay_epoch 必须原样透传——手机靠它判断能不能续接")
        self.assertEqual(self.records["negotiated"], GATEWAY_WS_PROTOCOL)

    def test_allowed_call_roundtrip(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)  # ready
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session.list",
                                   "params": {"picker": True}}))
        reply = self._recv_json(conn)
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["result"]["sessions"][0]["title"], "测试会话")

    def test_denied_method_never_reaches_upstream(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "config.write",
                                   "params": {"x": 1}}))
        err = self._recv_json(conn)
        self.assertEqual(err["id"], 2)
        self.assertEqual(err["error"]["code"], -32601)
        self.assertEqual(err["error"]["data"]["code"], "BRIDGE_METHOD_DENIED")
        self.assertFalse(any(m.get("method") == "config.write" for m in self.records["received"]),
                         "被拒的帧一个字节都不该上行")
        self.assertEqual(self.state.stats.snapshot()["denied"], 1)

    def test_workspace_list_is_answered_locally_and_never_forwards(self):
        """`workspace.list` 是桥自持方法：本地答完，一个字节都不上行。"""
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)  # ready

        # 目录必须在 home 之内（桥会拒绝越界路径），所以直接列 home。
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "workspace.list",
                                   "params": {"path": str(Path.home())}}))
        reply = self._recv_json(conn)

        self.assertEqual(reply["id"], 7)
        self.assertIn("entries", reply["result"])
        self.assertEqual(reply["result"]["home"], str(Path.home()))
        self.assertFalse(any(m.get("method") == "workspace.list" for m in self.records["received"]),
                         "桥自持方法不该转发到宿主")

    def test_workspace_list_outside_home_returns_error_frame(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)

        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 8, "method": "workspace.list",
                                   "params": {"path": "/etc"}}))
        reply = self._recv_json(conn)

        self.assertEqual(reply["id"], 8)
        self.assertEqual(reply["error"]["data"]["code"], "PATH_OUTSIDE_HOME")

    def test_workspace_artifacts_and_read_are_answered_locally(self):
        """产物两个方法同样是桥自持：真端口、真握手，一帧上行都不许有。"""
        from hermes_companion import workspace

        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)  # ready

        home = Path(tempfile.mkdtemp(prefix="hmp-home-"))
        original_home = workspace._home
        workspace._home = lambda: home.resolve()
        try:
            (home / "报告.md").write_text("# 复盘\n正文", encoding="utf-8")
            (home / "calc.py").write_text("print(1)", encoding="utf-8")
            (home / ".env").write_text("TOKEN=x", encoding="utf-8")

            conn.send_text(json.dumps({
                "jsonrpc": "2.0", "id": 11, "method": "workspace.artifacts",
                "params": {"cwd": str(home)}}))
            listing = self._recv_json(conn)
            self.assertEqual(listing["id"], 11)
            names = sorted(item["name"] for item in listing["result"]["entries"])
            self.assertEqual(names, ["calc.py", "报告.md"], "隐藏文件不该出现")

            conn.send_text(json.dumps({
                "jsonrpc": "2.0", "id": 12, "method": "workspace.read",
                "params": {"path": str(home / "报告.md")}}))
            content = self._recv_json(conn)
            self.assertEqual(content["id"], 12)
            self.assertEqual(content["result"]["encoding"], "text")
            self.assertIn("复盘", content["result"]["text"])

            conn.send_text(json.dumps({
                "jsonrpc": "2.0", "id": 13, "method": "workspace.read",
                "params": {"path": str(home / ".env")}}))
            denied = self._recv_json(conn)
            self.assertEqual(denied["error"]["data"]["code"], "PATH_DENIED")

            self.assertFalse(
                any(m.get("method", "").startswith("workspace.")
                    for m in self.records["received"]),
                "桥自持方法不该转发到宿主")
        finally:
            workspace._home = original_home

    def test_slow_desktop_call_does_not_block_later_local_frames(self):
        """慢的 `desktop.*` 代发不得堵住同一条连接上的后续帧。

        真实体感问题：桌面栏目在刷（`desktop.sessions` 等 REST 慢）时，同一连接上
        的 `workspace.*` / `session.list` 全被读循环串行挡住，界面看起来「卡住不动」。
        """
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)  # ready

        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 41, "method": "desktop.sessions",
            "params": {"name": "default", "limit": 5}}))
        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 42, "method": "workspace.list",
            "params": {"path": str(Path.home())}}))

        first = self._recv_json(conn)
        second = self._recv_json(conn)
        self.assertEqual(first["id"], 42, "慢的 desktop.sessions 不该排在快帧之前回复")
        self.assertIn("entries", first["result"])
        self.assertEqual(second["id"], 41)
        self.assertEqual(second["result"]["sessions"][0]["id"], "s1",
                         "desktop.sessions 走 REST 代发，结果照常回给手机")
        self.assertFalse(any(m.get("method") == "desktop.sessions"
                             for m in self.records["received"]),
                         "桥自持方法不得转发给上游")

    def test_server_request_round_trip_and_forged_response_dropped(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session.list"}))

        frames = [self._recv_json(conn) for _ in range(2)]
        request = next(f for f in frames if f.get("method") == "approval.request")
        self.assertEqual(request["id"], 77)

        # 伪造一个宿主没发起过的回执：必须被丢
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 999, "result": {"choice": "allow"}}))
        # 真回执：能上行
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 77,
                                   "result": {"prompt_id": "p1", "choice": "allow"}}))
        self.assertTrue(self._wait_for(lambda: any(
            m.get("id") == 77 and "result" in m for m in self.records["received"])),
            "合法回执未到达上游")
        self.assertFalse(any(m.get("id") == 999 for m in self.records["received"]),
                         "伪造回执被转发了")

    def test_revoke_closes_live_connection(self):
        device_id, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        self.assertEqual(self.state.hub.count(), 1)

        self.assertTrue(self.state.revoke_device(device_id))
        with self.assertRaises(WSClosed) as ctx:
            while True:
                conn.recv_message()
        self.assertEqual(ctx.exception.code, 4401)
        self.assertTrue(self._wait_for(lambda: self.state.hub.count() == 0))
        self.assertEqual(self.state.stats.snapshot()["ws_open"], 0)

    def test_upstream_restart_passes_1012_through(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session.resume",
                                   "params": {"session_id": "s1"}}))
        with self.assertRaises(WSClosed) as ctx:
            while True:
                conn.recv_message()
        self.assertEqual(ctx.exception.code, 1012,
                         "宿主重启必须原样透传 1012，手机据此清游标重建")

    def test_token_via_subprotocol_works(self):
        _, token = self._pair()
        conn = self._connect(token, via_protocol=True)
        self.assertEqual(self._recv_json(conn)["params"]["type"], "gateway.ready")

    # ---- 断线补帧 ----
    def _submit_and_drop(self, conn, *, text: str = "跑一下", submission_id: str = "u1") -> None:
        """发一次 prompt.submit，收到回执与第一段后就断开——模拟在途断线。"""
        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 21, "method": "prompt.submit",
            "params": {"session_id": "s1", "text": text, "submission_id": submission_id}}))
        self.assertEqual(self._recv_json(conn)["id"], 21)
        self.assertEqual(self._recv_json(conn)["params"]["seq"], 11)
        conn.dispose()
        self.conns.remove(conn)

    def _seqs(self, device_id: str) -> list[int]:
        """缓冲里已存的事件水位——给「等上游把这一轮吐完」当条件用。"""
        return [frame["params"]["seq"] for frame in
                self.state.buffers.replay(device_id, after_seq=0)["frames"]]

    def _replay(self, conn, *, epoch: str = "epoch-1", after: int = 11) -> dict:
        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 22, "method": "stream.replay",
            "params": {"session_id": "s1", "last_sequence": after,
                       "replay_epoch": epoch}}))
        reply = self._recv_json(conn)
        self.assertEqual(reply["id"], 22)
        return reply["result"]

    def test_replay_returns_the_tail_the_phone_missed(self):
        """在途断线：桥不关上游、继续排空，手机回来拿到漏掉的最后一帧。"""
        device_id, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)  # ready
        self._submit_and_drop(conn)

        self.assertTrue(self._wait_for(lambda: self._seqs(device_id) == [11, 12]),
                        "断线后上游的后续帧没有落进缓冲")
        # 「桥没在断线那一刻关掉上游」由上面这一条本身证明：关了上游，假网关的
        # 第二段 `send_text` 会直接抛，seq 12 根本不会出现在缓冲里。

        conn = self._connect(token)
        self._recv_json(conn)  # 新链路自己的 ready
        result = self._replay(conn)
        self.assertTrue(result["epoch_match"])
        self.assertEqual([frame["params"]["seq"] for frame in result["frames"]], [12])
        self.assertEqual(result["frames"][0]["params"]["type"], "message.complete")
        self.assertEqual(result["pending"], [], "这一轮已收尾，在途提交该结清了")
        self.assertFalse(result["has_more"])
        self.assertFalse(any(m.get("method") == "stream.replay"
                             for m in self.records["received"]),
                         "补帧是桥自持方法，一个字节都不上行")

        # 收尾后宽限期立刻结束：旧上游应该被关掉，而不是白占 60 秒。
        self.assertTrue(self._wait_for(lambda: bool(self.records["upstream_closed"])),
                        "这一轮跑完之后旧上游没有收工")

        # 水位对不上就不给帧：客户端据此走全量重建，而不是拿半段增量当全部。
        stale = self._replay(conn, epoch="epoch-0")
        self.assertFalse(stale["epoch_match"])
        self.assertEqual(stale["frames"], [])

    def test_replay_never_leaks_another_device_frames(self):
        """补帧按设备分区：A 的流不能出现在 B 的 replay 里。"""
        device_a, token_a = self._pair()
        _, token_b, _ = self.registry.register(name="iPad")

        conn_a = self._connect(token_a)
        self._recv_json(conn_a)
        self._submit_and_drop(conn_a)
        self.assertTrue(self._wait_for(lambda: self._seqs(device_a) == [11, 12]),
                        "A 的后续帧没有落进缓冲")

        conn_b = self._connect(token_b)
        self._recv_json(conn_b)
        result = self._replay(conn_b, after=0)
        self.assertEqual(result["frames"], [], "别的设备的帧一帧都不该借出去")
        self.assertIsNone(result["from"])

    def test_replay_reports_pending_submit_before_it_starts(self):
        """没等到任何事件帧：桥如实说「这次提交还没确认开始」。"""
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        # 只交给上游、不等它吐事件就断：pending 应该还没 started。
        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 21, "method": "prompt.submit",
            "params": {"session_id": "s1", "text": "还在排队", "submission_id": "u9"}}))
        conn.dispose()
        self.conns.remove(conn)

        conn = self._connect(token)
        self._recv_json(conn)
        result = self._replay(conn, after=0)
        self.assertEqual([p["submission_id"] for p in result["pending"]], ["u9"])
        self.assertIn("grace_s", result)
        self.assertGreater(result["grace_s"], 0)

    def test_upstream_unavailable_is_503_before_upgrade(self):
        self.broker.fail = True
        _, token = self._pair()
        with self.assertRaises(WSError) as ctx:
            client_connect(self.base_ws, subprotocols=[WS_PROTOCOL],
                           extra_headers=[("Authorization", f"Bearer {token}")], timeout=5)
        self.assertIn("503", ctx.exception.reason)

    def test_diagnostic_has_no_token(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        blob = json.dumps(self.state.health(), ensure_ascii=False)
        self.assertNotIn(token, blob)
        self.assertNotIn("token_hash", blob)
        self.assertIn("ws", json.loads(blob))

    # ---- 建任务 / 终止任务 ----
    def test_create_is_scrubbed_before_reaching_upstream(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 10, "method": "session.create",
            "params": {"cwd": "/tmp/ws", "model": "m1", "title": "手机建的",
                       "api_key": "sk-should-not-pass", "ignore_rules": True,
                       "source": "mobile", "yolo": False}}))
        reply = self._recv_json(conn)
        self.assertEqual(reply["result"]["session_id"], "s-new")

        sent = next(m for m in self.records["received"] if m.get("method") == "session.create")
        self.assertNotIn("api_key", sent["params"])
        self.assertNotIn("ignore_rules", sent["params"])
        self.assertEqual(sent["params"]["source"], "gui")
        self.assertEqual(sent["params"]["client"]["kind"], "mobile")
        # 只剥了两项：api_key 与 ignore_rules（其余都是允许的键）
        self.assertTrue(self._wait_for(
            lambda: self.state.stats.snapshot()["scrubbed"] == 2))

    def test_interrupt_carries_generation(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        conn.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 11, "method": "session.interrupt",
            "params": {"session_id": "s-new", "execution_generation": 7}}))
        reply = self._recv_json(conn)
        self.assertEqual(reply["result"]["execution_state"], "idle")
        sent = next(m for m in self.records["received"]
                    if m.get("method") == "session.interrupt")
        self.assertEqual(sent["params"]["execution_generation"], 7)

    def test_interrupt_without_generation_is_refused_locally(self):
        _, token = self._pair()
        conn = self._connect(token)
        self._recv_json(conn)
        conn.send_text(json.dumps({"jsonrpc": "2.0", "id": 12,
                                   "method": "session.interrupt",
                                   "params": {"session_id": "s-new"}}))
        err = self._recv_json(conn)
        self.assertEqual(err["id"], 12)
        self.assertEqual(err["error"]["data"]["code"], "BRIDGE_BAD_ARG")
        self.assertFalse(any(m.get("method") == "session.interrupt"
                             for m in self.records["received"]))


if __name__ == "__main__":
    unittest.main()
