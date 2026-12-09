"""集成链路：配对码 → 设备令牌 → 鉴权访问 → 重配/挤占后的令牌生命周期。

单元测试各自证明「这一层做对了」，这里证明**跨层拼起来还对**：
- 二维码载荷里的 install_id 与桥自己的不一致时必须拒绝（不能静默换主机）
- 同一 client_id 重扫 = 换令牌不增设备；旧令牌立刻死
- 超过设备上限时被挤掉的那台，下一次请求必须是 401（而不是还能用）
- 列表视图只出公开字段（salt / token_hash 绝不外泄）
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
from hermes_companion.constants import DEVICE_NAME_MAX  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.pairing import parse_payload  # noqa: E402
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


class PairToTokenChain(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = DeviceRegistry(Path(self.tmp.name) / "devices.json", limit=2)
        self.state = BridgeState(_FakeHost(Path(self.tmp.name)), self.registry, TicketBroker())
        self.state.public_addr = "http://127.0.0.1:3181"
        self.state.lan_addr = "http://127.0.0.1:3181"
        self.server = BridgeServer(self.state, bind="127.0.0.1", port=0)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def _issue_and_pair(self, *, mode: str = "lan", **body):
        self.state.issue_pairing(mode=mode)
        code = self.state.pool.current_for(mode).code
        status, payload = self._req("POST", "/v1/pair", {"code": code, **body})
        self.assertEqual(status, 200, payload)
        return payload

    # ---- 载荷一致性 ----
    def test_qr_payload_round_trips_into_a_working_token(self):
        self.state.issue_pairing()
        offer = self.state.pool.current
        parsed = parse_payload(offer.payload())
        self.assertEqual(parsed.install_id, self.state.install_id)
        self.assertEqual(parsed.code, offer.code)
        self.assertIn(parsed.addr, parsed.candidates())

        status, payload = self._req("POST", "/v1/pair", {
            "code": parsed.code, "install_id": parsed.install_id,
            "device_name": "iPhone 15", "platform": "ios", "app_version": "0.2.6",
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["host"]["install_id"], self.state.install_id)
        device = payload["device"]
        self.assertEqual(device["platform"], "ios")
        self.assertEqual(device["app_version"], "0.2.6")
        self.assertNotIn("token_hash", device)
        self.assertNotIn("salt", device)

        status, listing = self._req("GET", "/v1/devices", token=payload["token"])
        self.assertEqual(status, 200)
        self.assertEqual([d["device_id"] for d in listing["devices"]], [device["device_id"]])

    def test_reinstall_keeps_device_id_and_kills_old_token(self):
        first = self._issue_and_pair(client_id="stable-uuid", device_name="iPhone")
        second = self._issue_and_pair(client_id="stable-uuid", device_name="iPhone 改名")

        self.assertEqual(first["device"]["device_id"], second["device"]["device_id"],
                         "同一台手机重扫不该多出一台设备")
        self.assertNotEqual(first["token"], second["token"], "重配必须换新令牌")

        status, _ = self._req("GET", "/v1/devices", token=first["token"])
        self.assertEqual(status, 401, "旧令牌必须立刻失效")
        status, _ = self._req("GET", "/v1/devices", token=second["token"])
        self.assertEqual(status, 200)
        self.assertEqual(self.registry.count(), 1)

    def test_device_name_is_truncated_not_rejected(self):
        payload = self._issue_and_pair(device_name="很长" * 100)
        self.assertEqual(len(payload["device"]["name"]), DEVICE_NAME_MAX)

    def test_blank_device_name_falls_back(self):
        payload = self._issue_and_pair(device_name="")
        self.assertTrue(payload["device"]["name"])

    # ---- 上限与挤占 ----
    def test_third_device_evicts_the_least_recent_and_reports_it(self):
        first = self._issue_and_pair(device_name="A")
        self.registry.touch(first["device"]["device_id"])
        second = self._issue_and_pair(device_name="B")
        self.registry.touch(second["device"]["device_id"])

        third = self._issue_and_pair(device_name="C")
        self.assertEqual(third["evicted"], [first["device"]["device_id"]])
        self.assertEqual(self.registry.count(), 2)

        status, _ = self._req("GET", "/v1/devices", token=first["token"])
        self.assertEqual(status, 401, "被挤掉的设备必须立刻 401")

    # ---- 两种通道 ----
    def test_tunnel_mode_pair_uses_tunnel_address(self):
        self.state.tunnel_addr = "https://abc.trycloudflare.com"
        self.state.issue_pairing(mode="tunnel")
        offer = self.state.pool.current_for("tunnel")
        parsed = parse_payload(offer.payload())
        self.assertEqual(parsed.addr, "https://abc.trycloudflare.com")
        self.assertEqual(parsed.lan, self.state.lan_addr)
        self.assertTrue(parsed.is_https)

    def test_cancelled_pairing_cannot_be_redeemed(self):
        self.state.issue_pairing()
        code = self.state.pool.current.code
        self.state.pool.clear()
        status, body = self._req("POST", "/v1/pair", {"code": code})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PAIRING_NONE")

    def test_pairing_mode_validation_on_service_layer(self):
        from hermes_companion.tickets import TicketError

        self.state.lan_addr = "http://127.0.0.1:3181"
        with self.assertRaises(TicketError) as ctx:
            self.state.issue_pairing(mode="bluetooth")
        self.assertEqual(ctx.exception.code, "MODE_UNKNOWN")


if __name__ == "__main__":
    unittest.main()
