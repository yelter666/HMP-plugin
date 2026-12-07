"""网关重启后自动接回：重启桌面端不该让手机侧永远 530。"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.constants import AUTO_RESUME_ENV  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.runtime import CompanionService  # noqa: E402


class _Host(HostAdapter):
    kind = "test"

    def install_id(self) -> str:
        return "test-id"

    def host_name(self) -> str:
        return "test-host"


class AutoResumeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.companion = self.home / "companion"
        self.companion.mkdir(parents=True)
        self._saved_env = os.environ.pop(AUTO_RESUME_ENV, None)

    def tearDown(self) -> None:
        if self._saved_env is not None:
            os.environ[AUTO_RESUME_ENV] = self._saved_env
        else:
            os.environ.pop(AUTO_RESUME_ENV, None)
        self.tmp.cleanup()

    # ---- 夹具 ----
    def _service(self) -> CompanionService:
        return CompanionService(_Host(self.home), hermes_home=self.home)

    def _stale_registration(self, mode: str = "tunnel", port: int = 1) -> None:
        """网关被杀后留下的那条登记：文件还在，pid 早没了。"""
        (self.companion / "bridge.json").write_text(json.dumps({
            "pid": 999_999, "port": port, "mode": mode,
            "host_kind": "desktop", "started_at": 0,
        }))

    @staticmethod
    def _register_device(service: CompanionService) -> None:
        service.registry.register(name="iPhone", platform="ios", app_version="1.0")

    # ---- 用例 ----
    def test_resumes_tunnel_after_a_restart(self):
        """真实现场：重启桌面端后 bridge.json 还在、进程没了 → 自己把隧道接回来。"""
        service = self._service()
        self._register_device(service)
        self._stale_registration("tunnel")
        # 不真的拉起 cloudflared：这里只验证「选了隧道分支、地址被采纳」。
        service.tunnel.start = lambda: "https://hermes-test.aimobile.top"  # type: ignore[assignment]

        status = service.auto_resume()
        try:
            self.assertIsNotNone(status)
            self.assertTrue(status["running"])
            self.assertEqual(status["mode"], "tunnel")
            self.assertEqual(status["public_addr"], "https://hermes-test.aimobile.top")
        finally:
            service.stop()

    def test_resumes_lan_after_a_restart(self):
        service = self._service()
        self._register_device(service)
        self._stale_registration("lan")

        status = service.auto_resume()
        try:
            self.assertIsNotNone(status)
            self.assertTrue(status["running"])
            self.assertEqual(status["mode"], "lan")
        finally:
            service.stop()

    def test_user_stop_is_not_resumed(self):
        """用户点过「停止」不该被自动拉起：stop() 会删掉登记，这就是判据。"""
        service = self._service()
        self._register_device(service)
        service.start(mode="lan", port=0)
        service.stop()

        self.assertIsNone(service.auto_resume())
        self.assertFalse(service.running)

    def test_never_started_does_nothing(self):
        """从没起过桥的机器，加载插件不该悄悄绑端口。"""
        service = self._service()
        self._register_device(service)

        self.assertIsNone(service.auto_resume())
        self.assertFalse(service.running)

    def test_no_devices_does_nothing(self):
        """一台设备都没配过的机器，起隧道纯属浪费。"""
        service = self._service()
        self._stale_registration("tunnel")

        self.assertIsNone(service.auto_resume())
        self.assertFalse(service.running)

    def test_live_bridge_is_left_alone(self):
        """另一个宿主还在跑（CLI 或另一个插件进程）：让给它，别抢端口。"""
        service = self._service()
        self._register_device(service)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            probe.listen(1)
            port = probe.getsockname()[1]
            (self.companion / "bridge.json").write_text(json.dumps({
                "pid": os.getpid(), "port": port, "mode": "tunnel",
                "host_kind": "cli", "started_at": 0,
            }))
            self.assertIsNone(service.auto_resume())
            self.assertFalse(service.running)

    def test_env_var_opts_out(self):
        """排查启动问题时能一键关掉，不让进程偷偷绑端口。"""
        os.environ[AUTO_RESUME_ENV] = "1"
        service = self._service()
        self._register_device(service)
        self._stale_registration("lan")

        self.assertIsNone(service.auto_resume())
        self.assertFalse(service.running)


if __name__ == "__main__":
    unittest.main()
