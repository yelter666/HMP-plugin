"""桥的端到端单测：真实起 HTTP 服务，用 urllib 走一遍配对/鉴权。

这一组是 P1 的「不假绿」证明：不做 mock，端口真绑、请求真发。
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
from hermes_companion.tickets import TicketBroker  # noqa: E402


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


class BridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = DeviceRegistry(Path(self.tmp.name) / "devices.json", limit=2)
        self.state = BridgeState(_FakeHost(Path(self.tmp.name)), self.registry, TicketBroker())
        self.state.public_addr = "http://127.0.0.1:3181"
        self.server = BridgeServer(self.state, bind="127.0.0.1", port=0)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    # ---- helpers ----
    def _req(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    # ---- cases ----
    def test_health_is_public(self):
        status, body = self._req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["install_id"], "test-install-id")
        self.assertEqual(body["protocol"], 1)

    def test_pair_flow_returns_usable_token(self):
        self.state.issue_pairing()
        code = self.state.pool.current.code
        status, body = self._req("POST", "/v1/pair", {"code": code, "device_name": "iPhone 15"})
        self.assertEqual(status, 200)
        token = body["token"]
        self.assertTrue(token.startswith("dt_"))
        self.assertEqual(self.registry.verify(token).name, "iPhone 15")

        status, devices = self._req("GET", "/v1/devices", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(len(devices["devices"]), 1)
        self.assertNotIn("token_hash", devices["devices"][0])

    def test_pair_is_single_use(self):
        self.state.issue_pairing()
        code = self.state.pool.current.code
        self.assertEqual(self._req("POST", "/v1/pair", {"code": code})[0], 200)
        status, body = self._req("POST", "/v1/pair", {"code": code})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PAIRING_NONE")

    def test_wrong_code_rejected(self):
        self.state.issue_pairing()
        status, body = self._req("POST", "/v1/pair", {"code": "000000"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "PAIRING_CODE_MISMATCH")
        self.assertTrue(body["error"]["retryable"])

    def test_devices_require_token(self):
        status, body = self._req("GET", "/v1/devices")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "BRIDGE_DEVICE_REVOKED")

    def test_revoked_device_loses_access(self):
        self.state.issue_pairing()
        token = self._req("POST", "/v1/pair", {"code": self.state.pool.current.code})[1]["token"]
        device_id = self.registry.list()[0].device_id
        self.assertEqual(self._req("DELETE", f"/v1/devices/{device_id}", token=token)[0], 200)
        self.assertEqual(self._req("GET", "/v1/devices", token=token)[0], 401)

    def test_ws_plain_get_asks_for_upgrade(self):
        # 普通 GET 打到 /ws 是配置错误：必须明确 426，而不是挂住或 200
        status, body = self._req("GET", "/ws")
        self.assertEqual(status, 426)
        self.assertEqual(body["error"]["code"], "BRIDGE_WS_UPGRADE_REQUIRED")

    def test_unknown_path_404(self):
        status, body = self._req("GET", "/v1/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
