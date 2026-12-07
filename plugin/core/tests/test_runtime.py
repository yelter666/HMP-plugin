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

    def test_start_issues_pairing_and_reuses_it(self):
        """点一次连接方式就要有码；重复 start 不能把手机正在用的旧码换掉。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            first = service.start(mode="lan", port=0)
            code = first["pairing"]["code"]
            self.assertEqual(len(code), 6)
            self.assertTrue(code.isdigit())
            self.assertTrue(first["pairing"]["payload"].startswith("hermes://pair?"))

            second = service.start(mode="lan", port=0)
            self.assertEqual(second["pairing"]["code"], code)
        finally:
            service.stop()

    def test_locked_code_is_no_longer_current(self):
        """输错次数用尽后锁死的码不能再展示；显式出码会换一把新的。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            first = service.start(mode="lan", port=0)
            old = first["pairing"]["code"]
            for _ in range(PAIRING_MAX_ATTEMPTS):
                with self.assertRaises(PairingError):
                    service.state.pool.consume("000000")
            self.assertIsNone(service.status()["pairing"])

            fresh = service.issue_pairing()
            self.assertNotEqual(fresh["code"], old)
            self.assertEqual(service.status()["pairing"]["code"], fresh["code"])
        finally:
            service.stop()

    def test_running_bridge_start_tunnel_reissues_code_for_new_addr(self):
        """桥已运行时切远程：地址换了，配对码必须跟着换，不能停在局域网地址上。

        旧行为是「桥在跑就什么都不做」，于是面板点「远程」后二维码仍指向局域网；
        现在外部已就绪的隧道地址会被采纳并重新出码。
        """
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            service.start(mode="lan", port=0)
            lan_addr = service.state.public_addr
            status = service.start(mode="tunnel", public_addr="https://tunnel.example")
            self.assertTrue(status["running"])
            self.assertEqual(status["mode"], "tunnel")
            self.assertEqual(status["public_addr"], "https://tunnel.example")
            pairing = status.get("pairing")
            self.assertIsNotNone(pairing)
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
        """双码面板的数据契约：status.pairings 必须按通道各给一张。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        try:
            first = service.start(mode="lan", port=0)
            lan = first["pairings"]["lan"]
            self.assertIsNone(first["pairings"]["tunnel"])

            status = service.start(mode="tunnel", public_addr="https://tunnel.example")
            self.assertEqual(status["pairings"]["lan"]["code"], lan["code"])
            self.assertEqual(status["pairings"]["tunnel"]["addr"], "https://tunnel.example")
            self.assertEqual(status["pairing"]["mode"], "tunnel")
            # 远程码带 LAN 兜底；局域网码不带自己当兜底。
            self.assertIn("lan=", status["pairings"]["tunnel"]["payload"])
            self.assertNotIn("lan=", lan["payload"])
        finally:
            service.stop()


if __name__ == "__main__":
    unittest.main()
