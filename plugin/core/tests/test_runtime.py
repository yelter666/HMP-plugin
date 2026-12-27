"""单机单桥：桌面插件与 CLI 不能各起一个桥。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.constants import PAIRING_MAX_ATTEMPTS  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.pairing import PairingError  # noqa: E402
from hermes_companion.runtime import CompanionService  # noqa: E402
from hermes_companion.tickets import TicketError  # noqa: E402


class _Host(HostAdapter):
    kind = "test"

    def install_id(self) -> str:
        return "test-id"

    def host_name(self) -> str:
        return "test-host"


class SingleBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_second_start_is_refused(self):
        first = CompanionService(_Host(self.home), hermes_home=self.home)
        second = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            first.start(mode="lan", port=0)
            with self.assertRaises(TicketError) as ctx:
                second.start(mode="lan", port=0)
            self.assertEqual(ctx.exception.code, "BRIDGE_ALREADY_RUNNING")
            self.assertIn(str(first.state.port), ctx.exception.message)
        finally:
            first.stop()

    def test_start_does_not_auto_issue_and_manual_code_survives_start(self):
        """2026-12-08 起 start 不再自动出码：码必须手动签发。

        同时钉住「手动出的码不会被重复 start 悄悄换掉」——手机正扫着呢，
        面板再点一次连接方式不能让旧码失效。
        """
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            first = service.start(mode="lan", port=0)
            # start 后双通道都不该有码：出码权在用户手上。
            self.assertIsNone(first["pairings"]["lan"])
            self.assertIsNone(first["pairing"])

            manual = service.issue_pairing(mode="lan")
            self.assertEqual(len(manual["code"]), 6)
            self.assertTrue(manual["code"].isdigit())
            self.assertTrue(manual["payload"].startswith("hermes://pair?"))

            second = service.start(mode="lan", port=0)
            self.assertEqual(second["pairings"]["lan"]["code"], manual["code"])
        finally:
            service.stop()

    def test_locked_code_is_no_longer_current(self):
        """输错次数用尽后锁死的码不能再展示；显式出码会换一把新的。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            service.start(mode="lan", port=0)
            old = service.issue_pairing(mode="lan")["code"]
            for _ in range(PAIRING_MAX_ATTEMPTS):
                with self.assertRaises(PairingError):
                    service.state.pool.consume("000000")
            self.assertIsNone(service.status()["pairing"])

            fresh = service.issue_pairing()
            self.assertNotEqual(fresh["code"], old)
            self.assertEqual(service.status()["pairing"]["code"], fresh["code"])
        finally:
            service.stop()

    def test_tunnel_issue_uses_tunnel_addr(self):
        """桥已运行时切远程：手动出码必须指向隧道地址，不能停在局域网地址上。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            service.start(mode="lan", port=0)
            lan_addr = service.state.public_addr
            status = service.start(mode="tunnel", public_addr="https://tunnel.example")
            self.assertTrue(status["running"])
            self.assertEqual(status["mode"], "tunnel")
            self.assertEqual(status["public_addr"], "https://tunnel.example")
            # 切通道不再自动出码；手动签发时地址必须已是隧道地址。
            self.assertIsNone(status["pairing"])
            pairing = service.issue_pairing(mode="tunnel")
            self.assertEqual(pairing["addr"], "https://tunnel.example")
            self.assertEqual(pairing["mode"], "tunnel")
            self.assertNotEqual(pairing["addr"], lan_addr)
        finally:
            service.stop()

    def test_stop_clears_registration(self):
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        service.start(mode="lan", port=0)
        port_file = self.home / "companion" / "bridge.json"
        self.assertTrue(port_file.exists())
        service.stop()
        self.assertFalse(port_file.exists())

    def test_stale_registration_is_ignored(self):
        """上一个进程被杀留下的登记不该永久挡住启动。"""
        companion = self.home / "companion"
        companion.mkdir(parents=True)
        (companion / "bridge.json").write_text(json.dumps({
            "pid": 999_999, "port": 1, "mode": "lan", "host_kind": "test", "started_at": 0,
        }))

        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            status = service.start(mode="lan", port=0)
            self.assertTrue(status["running"])
        finally:
            service.stop()

    def test_provision_works_before_the_bridge_is_up(self):
        """面板是「先点连接方式、再起桥」：桥没起也要能分配固定地址。

        真故障现场：provision 曾要求已绑定端口，桥没跑时直接 409 BRIDGE_STOPPED，
        用户点「远程」只看到报错。端口在这里只是「写进 ingress 的目标」，
        落到基准端口即可，真正绑定时端口漂移分支会重写 ingress。
        """
        from hermes_companion.constants import BRIDGE_PORT_BASE

        seen = {}

        def _fake_provision(port, *, http=None):
            seen["port"] = port
            return {"hostname": "hermes-deadbeef00.aimobile.top",
                    "url": "https://hermes-deadbeef00.aimobile.top"}

        service = CompanionService(_Host(self.home), hermes_home=self.home)
        service.tunnel.provision = _fake_provision  # type: ignore[assignment]
        out = service.provision_tunnel()
        self.assertEqual(seen["port"], BRIDGE_PORT_BASE)
        self.assertEqual(out["hostname"], "hermes-deadbeef00.aimobile.top")


    def test_status_exposes_both_pairings(self):
        """双码面板的数据契约：手动出码后 status.pairings 必须按通道各给一张。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            first = service.start(mode="lan", port=0)
            self.assertIsNone(first["pairings"]["lan"])
            lan = service.issue_pairing(mode="lan")

            status = service.start(mode="tunnel", public_addr="https://tunnel.example")
            self.assertEqual(status["pairings"]["lan"]["code"], lan["code"])
            self.assertIsNone(status["pairings"]["tunnel"])
            tunnel = service.issue_pairing(mode="tunnel")
            status = service.status()
            self.assertEqual(status["pairings"]["tunnel"]["addr"], "https://tunnel.example")
            self.assertEqual(status["pairing"]["mode"], "tunnel")
            # 远程码带 LAN 兜底；局域网码不带自己当兜底。
            self.assertIn("lan=", tunnel["payload"])
            self.assertNotIn("lan=", lan["payload"])
        finally:
            service.stop()


if __name__ == "__main__":
    unittest.main()


def test_shared_service_reuses_one_runtime_per_home(tmp_path):
    """网关热重载 plugin_api.py 后，同 home 只能有一份 CompanionService。"""
    from hermes_companion.runtime import shared_service

    first = shared_service(_Host(tmp_path), hermes_home=tmp_path)
    second = shared_service(_Host(tmp_path), hermes_home=tmp_path)
    assert first is second
    other = tmp_path / "other"
    assert shared_service(_Host(other), hermes_home=other) is not first
