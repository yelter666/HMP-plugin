"""权限隔离矩阵：未授权 / 普通设备 / 管理面本机。

三层门，任何一层漏掉都等于把主机交出去：
1. 桥的 Host 白名单（挡 DNS rebinding）—— `host_is_trusted`
2. 设备令牌（挡未配对/已撤销设备）
3. 插件管理面只认本机（挡隧道把公网请求伪装成 127.0.0.1）

第 3 层以前只覆盖了写操作（/start、/stop、/pairing、删除设备），
读操作（/devices、/sessions、/status、/diagnostic）与 `DELETE /pairing`
是敞开的：设备名、平台、最近活跃时间与 install_id 都在里面。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.bridge import BridgeServer, BridgeState  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.pairing import PairingError  # noqa: E402
from hermes_companion.tickets import TicketBroker  # noqa: E402

PREFIX = "/api/plugins/hermes-mobile-partner"


class _FakeHost(HostAdapter):
    kind = "test"

    def install_id(self) -> str:
        return "test-install-id"

    def host_name(self) -> str:
        return "test-host"

    def ensure_gateway(self) -> None:
        return None

    def gateway_state(self) -> str:
        return "ready"


class BridgeAuthMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = DeviceRegistry(Path(self.tmp.name) / "devices.json", limit=8)
        self.state = BridgeState(_FakeHost(Path(self.tmp.name)), self.registry, TicketBroker())
        self.state.public_addr = "http://127.0.0.1:3181"
        self.state.lan_addr = "http://127.0.0.1:3181"
        self.server = BridgeServer(self.state, bind="127.0.0.1", port=0)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    # ---- helpers ----
    def _req(self, method: str, path: str, body: dict | None = None, *,
             token: str | None = None, host: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if host:
            req.add_header("Host", host)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def _pair(self, name: str = "iPhone") -> str:
        self.state.issue_pairing()
        code = self.state.pool.current.code
        status, body = self._req("POST", "/v1/pair", {"code": code, "device_name": name})
        self.assertEqual(status, 200, body)
        return body["token"]

    # ---- 第一层：Host 白名单 ----
    def test_untrusted_host_is_refused_even_with_valid_token(self):
        token = self._pair()
        status, body = self._req("GET", "/v1/devices", token=token, host="evil.example.com")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "BRIDGE_HOST_UNTRUSTED")

    def test_loopback_and_tunnel_hosts_are_trusted(self):
        token = self._pair()
        for host in ("127.0.0.1", "localhost:3181", "192.168.1.20:3181",
                     "abc-def.trycloudflare.com"):
            status, _ = self._req("GET", "/v1/devices", token=token, host=host)
            self.assertEqual(status, 200, f"Host={host} 应可信")

    def test_host_header_without_port_and_ipv6(self):
        token = self._pair()
        for host in ("[::1]:3181", "[::1]", "127.0.0.1:65535"):
            status, _ = self._req("GET", "/v1/devices", token=token, host=host)
            self.assertEqual(status, 200, f"Host={host} 应可信")

    def test_public_ip_is_not_trusted(self):
        token = self._pair()
        status, _ = self._req("GET", "/v1/devices", token=token, host="8.8.8.8")
        self.assertEqual(status, 403)

    # ---- 第二层：设备令牌 ----
    def test_health_is_the_only_public_read(self):
        status, body = self._req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertNotIn("devices_detail", body)

    def test_device_endpoints_require_a_token(self):
        for method, path in (("GET", "/v1/devices"), ("GET", "/v1/pairing"),
                             ("POST", "/v1/pairing"), ("DELETE", "/v1/devices/dev_x")):
            status, body = self._req(method, path)
            self.assertEqual(status, 401, f"{method} {path} 未授权应 401")
            self.assertEqual(body["error"]["code"], "BRIDGE_DEVICE_REVOKED")

    def test_wrong_token_is_rejected(self):
        status, body = self._req("GET", "/v1/devices", token="dt_not-a-real-token")
        self.assertEqual(status, 401)

    def test_revoked_device_loses_access_immediately(self):
        token = self._pair()
        device_id = self.registry.verify(token).device_id
        self.assertTrue(self.state.revoke_device(device_id))
        status, _ = self._req("GET", "/v1/devices", token=token)
        self.assertEqual(status, 401, "撤销后旧令牌必须立刻失效")

    def test_revoke_all_closes_every_device(self):
        first = self._pair("iPhone A")
        self.state.tunnel_addr = "https://abc.trycloudflare.com"
        self.state.issue_pairing(mode="tunnel")
        code = self.state.pool.current_for("tunnel").code
        status, body = self._req("POST", "/v1/pair", {"code": code, "device_name": "iPhone B"})
        self.assertEqual(status, 200, body)
        second = body["token"]

        self.state.revoke_all()
        for token in (first, second):
            status, _ = self._req("GET", "/v1/devices", token=token)
            self.assertEqual(status, 401)

    def test_ws_requires_token_and_upgrade(self):
        # 非升级请求先回 426（配置错误要让调用方一眼看出打错了路径）
        status, body = self._req("GET", "/ws")
        self.assertEqual(status, 426)
        self.assertEqual(body["error"]["code"], "BRIDGE_WS_UPGRADE_REQUIRED")

        # 真正的升级请求没有令牌：必须在握手前 401，不能先升级再踢
        token = self._pair()
        request = urllib.request.Request(self.base + "/ws")
        request.add_header("Upgrade", "websocket")
        request.add_header("Connection", "Upgrade")
        request.add_header("Sec-WebSocket-Key", "dGhlIHNhbXBsZSBub25jZQ==")
        request.add_header("Sec-WebSocket-Version", "13")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                code = response.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        self.assertEqual(code, 401, "无令牌的升级请求必须 401")

        # 有令牌的普通 GET 仍回 426：顺序是「先判是不是 WS，再判令牌」
        status, _ = self._req("GET", "/ws", token=token)
        self.assertEqual(status, 426)

    # ---- 配对码本身 ----
    def test_pair_code_is_single_use(self):
        self.state.issue_pairing()
        code = self.state.pool.current.code
        first, _ = self._req("POST", "/v1/pair", {"code": code})
        second, body = self._req("POST", "/v1/pair", {"code": code})
        self.assertEqual(first, 200)
        self.assertEqual(second, 409)
        self.assertEqual(body["error"]["code"], "PAIRING_NONE")

    def test_wrong_code_does_not_issue_a_token(self):
        self.state.issue_pairing()
        status, body = self._req("POST", "/v1/pair", {"code": "000000"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "PAIRING_CODE_MISMATCH")
        self.assertNotIn("token", body)

    def test_code_locks_after_max_attempts(self):
        from hermes_companion.constants import PAIRING_MAX_ATTEMPTS

        self.state.issue_pairing()
        for _ in range(PAIRING_MAX_ATTEMPTS):
            self._req("POST", "/v1/pair", {"code": "000000"})
        status, body = self._req("POST", "/v1/pair", {"code": "000000"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PAIRING_LOCKED")

    def test_host_mismatch_is_refused(self):
        self.state.issue_pairing()
        code = self.state.pool.current.code
        status, body = self._req("POST", "/v1/pair",
                                 {"code": code, "install_id": "another-host"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "HOST_MISMATCH")

    def test_expired_code_reports_expiry_not_mismatch(self):
        self.state.issue_pairing()
        offer = self.state.pool.current
        offer.created_at -= 10_000
        status, body = self._req("POST", "/v1/pair", {"code": offer.code})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PAIRING_EXPIRED")

    def test_pair_rejects_oversized_body(self):
        status, body = self._req("POST", "/v1/pair", {"code": "1" * 9000})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "BAD_REQUEST")

    def test_pairing_without_any_address_is_conflict(self):
        self.state.lan_addr = ""
        self.state.public_addr = ""
        self.state.mode = "lan"
        with self.assertRaises(Exception) as ctx:
            self.state.issue_pairing()
        self.assertEqual(getattr(ctx.exception, "code", ""), "ADDR_UNKNOWN")


class PanelApiLocalOnly(unittest.TestCase):
    """插件管理面（FastAPI）：带任何 Cloudflare 边缘头即视为非本机。"""

    def setUp(self) -> None:
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except ModuleNotFoundError:  # pragma: no cover - 无 fastapi 时跳过
            self.skipTest("需要 fastapi")
        from hermes_companion.api import build_router

        class _Registry:
            limit = 8

        class _Service:
            registry = _Registry()

            def status(self):
                return {"ok": True, "install_id": "test-install-id"}

            def devices(self):
                return [{"device_id": "dev_1", "name": "大叶的 iPhone", "platform": "ios"}]

            def sessions(self):
                return [{"device_id": "dev_1", "peer": "10.0.0.9"}]

            def diagnostic(self):
                return {"install_id": "test-install-id", "addresses": ["10.0.0.2:3181"]}

            def cancel_pairing(self, mode):
                return None

            def start(self, **kwargs):
                return {"ok": True, "running": True}

            def stop(self):
                return None

            def revoke(self, device_id):
                return False

            def revoke_all(self):
                return 0

            def tunnel_status(self):
                return {"running": False}

        app = FastAPI()
        app.include_router(build_router(_Service()), prefix=PREFIX)
        self.client = TestClient(app)

    EDGE = {"CF-Ray": "8f00-SJC", "CF-Connecting-IP": "203.0.113.9"}

    def test_edge_requests_cannot_touch_admin_surface(self):
        for method, path in (("get", "/status"), ("get", "/devices"), ("get", "/sessions"),
                             ("get", "/diagnostic"), ("delete", "/pairing"),
                             ("post", "/start"), ("post", "/stop"), ("post", "/pairing"),
                             ("delete", "/devices"), ("delete", "/devices/dev_1")):
            response = getattr(self.client, method)(PREFIX + path, headers=self.EDGE)
            self.assertEqual(response.status_code, 403,
                             f"{method.upper()} {path} 从隧道进来必须 403，实际 {response.status_code}")
            self.assertEqual(response.json()["detail"]["code"], "NOT_LOCAL")

    def test_local_requests_still_work(self):
        self.assertEqual(self.client.get(PREFIX + "/status").status_code, 200)
        body = self.client.get(PREFIX + "/devices").json()
        self.assertEqual(body["limit"], 8)
        self.assertEqual(body["devices"][0]["name"], "大叶的 iPhone")

    def test_only_one_edge_header_is_enough(self):
        """CF 头可能只透一个（Access 场景）；命中任意一个就按公网处理。"""
        for name in ("CF-Ray", "CF-Connecting-IP", "CF-Visitor", "CF-IPCountry"):
            response = self.client.get(PREFIX + "/devices", headers={name: "x"})
            self.assertEqual(response.status_code, 403, f"只带 {name} 也要挡")

    def test_empty_edge_header_value_is_not_a_bypass(self):
        """`CF-Ray: ""` 不是有效边缘请求，但也说明有人在前置代理里改过包；
        当前语义是「只看有值的头」，这里钉住现状，避免以后改成 `in headers` 时静默放行。"""
        response = self.client.get(PREFIX + "/devices", headers={"CF-Ray": ""})
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
