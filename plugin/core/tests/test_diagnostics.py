"""诊断与降级码：断线现场要留得下、降级要说得出、且绝不泄露凭据。

这组用例钉住三件事：
1. ``degraded`` 的账本是进程级的（Hermes 为每个 profile 各加载一份插件，
   各记各的会让同一件事在面板和 App 上显示不一致）；
2. 每条连接结束都留一条可读的记录（码、原因、存活时长），且表是有界的；
3. 诊断信息里只有状态，没有令牌/票据/路径。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion import degraded  # noqa: E402
from hermes_companion.bridge import BridgeState  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.runtime import CompanionService  # noqa: E402
from hermes_companion.sessions import RECENT_LIMIT, LiveSession, SessionHub  # noqa: E402
from hermes_companion.tickets import EndpointInfo, TicketBroker  # noqa: E402


class _Host(HostAdapter):
    kind = "test"

    def install_id(self) -> str:
        return "test-id"

    def host_name(self) -> str:
        return "test-host"


class _Conn:
    """够用的假连接：只关心 close/shutdown 被谁调用过。"""

    def __init__(self) -> None:
        self.closed_with: tuple[int, str] | None = None
        self.shut = False

    def close(self, code: int, reason: str = "") -> None:
        self.closed_with = (code, reason)

    def shutdown(self) -> None:
        self.shut = True


def _hub_with(session: LiveSession) -> SessionHub:
    hub = SessionHub()
    hub._sessions.append(session)  # 直接落表，绕开 WS 握手
    return hub


class DegradedLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        degraded.reset()

    def tearDown(self) -> None:
        degraded.reset()

    def test_note_is_idempotent_and_current_is_sorted(self):
        degraded.note(degraded.TUNNEL_UNAVAILABLE)
        degraded.note(degraded.TUNNEL_UNAVAILABLE)
        degraded.note(degraded.AUTHORITY_MISSING)
        self.assertEqual(degraded.current(), [degraded.AUTHORITY_MISSING,
                                             degraded.TUNNEL_UNAVAILABLE])

    def test_clear_only_removes_that_code(self):
        degraded.note(degraded.AUTHORITY_MISSING)
        degraded.note(degraded.ONESHOT_MISSING)
        degraded.clear(degraded.AUTHORITY_MISSING)
        self.assertEqual(degraded.current(), [degraded.ONESHOT_MISSING])
        # 清一个不存在的码不该抛，也不该改动别的
        degraded.clear("never-set")
        self.assertEqual(degraded.current(), [degraded.ONESHOT_MISSING])

    def test_ledger_is_shared_across_module_copies_in_one_process(self):
        """模拟 Hermes 为另一个 profile 再加载一份插件：账本必须还是同一份。"""
        import importlib

        degraded.note(degraded.WORKSPACE_UNAVAILABLE)
        twin = importlib.reload(degraded)
        try:
            self.assertEqual(twin.current(), [degraded.WORKSPACE_UNAVAILABLE])
            twin.note(degraded.DELETE_UNAVAILABLE)
            self.assertIn(degraded.DELETE_UNAVAILABLE, degraded.current())
        finally:
            degraded.reset()


class SessionCloseRecordTest(unittest.TestCase):
    def setUp(self) -> None:
        degraded.reset()

    def _session(self) -> LiveSession:
        return LiveSession(device_id="d1", device_name="iPad", peer="127.0.0.1",
                           conn=_Conn())

    def test_close_records_code_reason_and_duration(self):
        session = self._session()
        session.connected_at -= 5  # 假装连了 5 秒
        session.close(4501, "心跳超时")
        self.assertEqual(session.close_code, 4501)
        self.assertEqual(session.close_reason, "心跳超时")
        public = session.to_public()
        self.assertEqual(public["close_code"], 4501)
        self.assertGreaterEqual(public["duration_s"], 5)

    def test_close_is_idempotent_and_keeps_the_first_cause(self):
        """撤销与心跳超时可能同时发生——第一个到达的码才是真实原因。"""
        session = self._session()
        session.close(4503, "设备已被移除")
        session.close(4501, "心跳超时")
        self.assertEqual(session.close_code, 4503)
        self.assertEqual(session.close_reason, "设备已被移除")

    def test_unregister_keeps_the_cause_and_shows_newest_first(self):
        hub = SessionHub()
        first = self._session()
        second = self._session()
        hub._sessions.extend([first, second])
        first.close(4500, "上游连接结束")
        second.close(1012, "宿主重启")
        hub.unregister(first)
        hub.unregister(second)
        recent = hub.recent()
        self.assertEqual([r["close_code"] for r in recent], [1012, 4500])

    def test_unregister_without_close_is_recorded_as_abnormal(self):
        """线程被杀/进程内异常导致没走 close 时，不能让它凭空消失。"""
        session = self._session()
        hub = _hub_with(session)
        hub.unregister(session)
        recent = hub.recent()
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["close_code"], 1006)
        self.assertIn("未经关闭帧", recent[0]["close_reason"])

    def test_recent_table_is_bounded(self):
        hub = SessionHub()
        for _ in range(RECENT_LIMIT + 25):
            session = self._session()
            hub._sessions.append(session)
            session.close(4500, "x")
            hub.unregister(session)
        self.assertEqual(hub.count(), 0)
        self.assertEqual(len(hub.recent(limit=10_000)), RECENT_LIMIT)

    def test_close_stats_groups_by_code(self):
        hub = SessionHub()
        for code in (4500, 4500, 4501):
            session = self._session()
            hub._sessions.append(session)
            session.close(code, "x")
            hub.unregister(session)
        self.assertEqual(hub.close_stats(), {"4500": 2, "4501": 1})


class HealthAndDiagnosticTest(unittest.TestCase):
    def setUp(self) -> None:
        degraded.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        degraded.reset()
        self.tmp.cleanup()

    def _state(self, provider=None) -> BridgeState:
        state = BridgeState(_Host(self.home), DeviceRegistry(self.home / "devices.json"),
                            TicketBroker("hermes"))
        state.degraded_provider = provider
        return state

    def test_health_carries_degraded_codes_when_a_provider_is_wired(self):
        state = self._state(provider=lambda: [degraded.TUNNEL_UNAVAILABLE])
        self.assertEqual(state.health()["degraded"], [degraded.TUNNEL_UNAVAILABLE])

    def test_health_omits_the_field_and_never_fails_without_a_provider(self):
        self.assertNotIn("degraded", self._state().health())

        def boom() -> list[str]:
            raise RuntimeError("provider exploded")

        payload = self._state(provider=boom).health()
        self.assertEqual(payload["degraded"], [])
        self.assertTrue(payload["ok"])          # 探活不能被诊断字段拖垮

    def test_diagnostic_reports_tunnel_degraded_when_tunnel_mode_is_down(self):
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        service.state.mode = "tunnel"
        self.assertIn(degraded.TUNNEL_UNAVAILABLE, service.degraded_codes())
        service.state.mode = "lan"
        self.assertNotIn(degraded.TUNNEL_UNAVAILABLE, service.degraded_codes())

    def test_unprimed_endpoint_is_not_a_degradation(self):
        """重启后取票进程还没被拉起：什么都没问，不能说它「缺会话权威」。"""
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        self.assertEqual(service.broker.endpoint.api_origin, "")
        self.assertNotIn(degraded.AUTHORITY_MISSING, service.degraded_codes())

    def test_primed_endpoint_without_authority_is_a_degradation(self):
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        service.broker.endpoint = EndpointInfo(api_origin="http://127.0.0.1:8776",
                                               capabilities=["legacy-router"])
        self.assertIn(degraded.AUTHORITY_MISSING, service.degraded_codes())

    def test_primed_canonical_endpoint_is_clean(self):
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        service.broker.endpoint = EndpointInfo(api_origin="http://127.0.0.1:8776",
                                               capabilities=["session-authority-v1"])
        self.assertNotIn(degraded.AUTHORITY_MISSING, service.degraded_codes())

    def test_diagnostic_has_no_credentials(self):
        service = CompanionService(_Host(self.home), hermes_home=self.home)
        payload = service.diagnostic()
        for key in ("recent_links", "close_stats", "degraded", "ws"):
            self.assertIn(key, payload)
        blob = repr(payload)
        # 令牌与票据一律不进诊断信息：键名与值都不许出现。
        for needle in ("token", "ticket", "Bearer", "secret"):
            self.assertNotIn(needle.lower(), blob.lower())


if __name__ == "__main__":
    unittest.main()
