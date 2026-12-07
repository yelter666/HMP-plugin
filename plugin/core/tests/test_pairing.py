"""配对码与载荷的单测。

这些用例直接对应 PRD 的 AC-02/03/04：扫码零输入、过期即废、错码限次、
指向别的主机必须拒绝。改行为前先改这里。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.constants import PAIRING_MAX_ATTEMPTS  # noqa: E402
from hermes_companion.pairing import (  # noqa: E402
    PairingError,
    PairingOffer,
    PairingPool,
    build_payload,
    new_code,
    parse_payload,
)


class PayloadTest(unittest.TestCase):
    def test_roundtrip_carries_full_address(self):
        payload = build_payload(
            addr="http://192.168.1.20:3181", code="123456",
            install_id="abc123", mode="lan", lan="http://10.0.0.5:3181", host_name="mac-mini",
        )
        parsed = parse_payload(payload)
        self.assertEqual(parsed.addr, "http://192.168.1.20:3181")
        self.assertEqual(parsed.code, "123456")
        self.assertEqual(parsed.install_id, "abc123")
        self.assertEqual(parsed.mode, "lan")
        self.assertEqual(parsed.host_name, "mac-mini")
        # 双地址：主地址优先，LAN 兜底
        self.assertEqual(parsed.candidates(),
                         ["http://192.168.1.20:3181", "http://10.0.0.5:3181"])

    def test_no_credential_in_payload(self):
        payload = build_payload(addr="https://x.trycloudflare.com", code="000111",
                                install_id="i1", mode="tunnel")
        # 二维码里绝不能出现令牌/票据前缀
        self.assertNotIn("dt_", payload)
        self.assertNotIn("ticket", payload.lower())

    def test_reject_wrong_scheme(self):
        with self.assertRaises(PairingError) as ctx:
            parse_payload("https://example.com/pair?v=1")
        self.assertEqual(ctx.exception.code, "PAYLOAD_INVALID")

    def test_reject_missing_fields(self):
        with self.assertRaises(PairingError) as ctx:
            parse_payload("hermes://pair?v=1&addr=http%3A%2F%2Fa")
        self.assertEqual(ctx.exception.code, "PAYLOAD_INVALID")

    def test_reject_unknown_version(self):
        with self.assertRaises(PairingError) as ctx:
            parse_payload("hermes://pair?v=2&addr=http%3A%2F%2Fa&c=1&h=x")
        self.assertEqual(ctx.exception.code, "PAYLOAD_VERSION")

    def test_unknown_mode_falls_back_to_lan(self):
        parsed = parse_payload("hermes://pair?v=1&addr=http%3A%2F%2Fa&c=1&h=x&m=weird")
        self.assertEqual(parsed.mode, "lan")


class OfferTest(unittest.TestCase):
    def _offer(self, **kw) -> PairingOffer:
        base = dict(code="424242", mode="lan", addr="http://127.0.0.1:3181",
                    lan=None, install_id="i1")
        base.update(kw)
        return PairingOffer(**base)

    def test_redeem_success_is_single_use(self):
        offer = self._offer()
        offer.redeem("424242")
        with self.assertRaises(PairingError) as ctx:
            offer.redeem("424242")
        self.assertEqual(ctx.exception.code, "PAIRING_ALREADY_USED")

    def test_expired(self):
        offer = self._offer(created_at=time.time() - 10_000)
        with self.assertRaises(PairingError) as ctx:
            offer.redeem("424242")
        self.assertEqual(ctx.exception.code, "PAIRING_EXPIRED")
        self.assertTrue(ctx.exception.retryable)

    def test_wrong_code_locks_after_limit(self):
        offer = self._offer()
        for i in range(5):
            with self.assertRaises(PairingError) as ctx:
                offer.redeem("000000")
            self.assertEqual(ctx.exception.code, "PAIRING_CODE_MISMATCH")
        with self.assertRaises(PairingError) as ctx:
            offer.redeem("424242")
        self.assertEqual(ctx.exception.code, "PAIRING_LOCKED")

    def test_locked_offer_is_not_current_but_keeps_precise_error(self):
        """锁死的码不能再被当成活跃码展示，但消费时仍要说 PAIRING_LOCKED。"""
        pool = PairingPool()
        offer = pool.issue(mode="lan", addr="http://127.0.0.1:3181", install_id="i1")
        for _ in range(PAIRING_MAX_ATTEMPTS):
            with self.assertRaises(PairingError):
                pool.consume("000000")
        self.assertIsNone(pool.current)
        with self.assertRaises(PairingError) as ctx:
            pool.consume(offer.code)
        self.assertEqual(ctx.exception.code, "PAIRING_LOCKED")

    def test_host_mismatch(self):
        offer = self._offer()
        with self.assertRaises(PairingError) as ctx:
            offer.redeem("424242", install_id="other-host")
        self.assertEqual(ctx.exception.code, "HOST_MISMATCH")

    def test_pool_single_active_code(self):
        pool = PairingPool()
        first = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        second = pool.issue(mode="lan", addr="http://b:1", install_id="i")
        self.assertNotEqual(first.code, second.code)
        with self.assertRaises(PairingError):
            pool.consume(first.code)
        self.assertEqual(pool.consume(second.code).code, second.code)
        self.assertIsNone(pool.current)  # 核销后不再有活跃码

    def test_code_is_digits(self):
        code = new_code()
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())


    def test_stale_qr_after_redeem_reports_used_not_no_code(self):
        """手机扫到已用过的旧二维码，要说清楚是旧码，而不是含糊的「没有可用码」。"""
        pool = PairingPool()
        offer = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        pool.consume(offer.code)
        with self.assertRaises(PairingError) as ctx:
            pool.consume(offer.code)
        # 错误码沿用桥接口既有契约，文案要能指导用户重新出码。
        self.assertEqual(ctx.exception.code, "PAIRING_NONE")
        self.assertIn("重新生成", ctx.exception.message)
        self.assertNotIn("当前没有可用", ctx.exception.message)

    def test_needs_refresh_only_for_used_expired_or_near_expiry(self):
        """显式取消与锁定都不能被自动补码覆盖。"""
        pool = PairingPool()
        offer = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        self.assertFalse(pool.needs_refresh)
        pool.consume(offer.code)
        self.assertTrue(pool.needs_refresh)
        pool.clear()
        self.assertFalse(pool.needs_refresh)
        locked = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        for _ in range(PAIRING_MAX_ATTEMPTS):
            with self.assertRaises(PairingError):
                pool.consume("000000")
        self.assertIsNone(pool.current)
        self.assertFalse(pool.needs_refresh)


class DualModePoolTest(unittest.TestCase):
    """两条通道各一张码：面板同时展示时不能互相顶掉。"""

    def test_two_offers_coexist_and_both_redeem(self):
        pool = PairingPool()
        lan = pool.issue(mode="lan", addr="http://192.168.1.8:3181", install_id="i")
        tunnel = pool.issue(mode="tunnel", addr="https://hermes-x.aimobile.top",
                            lan="http://192.168.1.8:3181", install_id="i")
        self.assertNotEqual(lan.code, tunnel.code)
        self.assertEqual(pool.current_for("lan").code, lan.code)
        self.assertEqual(pool.current_for("tunnel").code, tunnel.code)
        self.assertEqual(pool.consume(lan.code).mode, "lan")
        # 局域网码核销后，远程码仍可兑。
        self.assertEqual(pool.consume(tunnel.code).mode, "tunnel")

    def test_reissue_one_mode_keeps_the_other(self):
        pool = PairingPool()
        lan = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        tunnel = pool.issue(mode="tunnel", addr="https://t.example", install_id="i")
        fresh_lan = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        self.assertEqual(pool.current_for("tunnel").code, tunnel.code)
        self.assertEqual(pool.current_for("lan").code, fresh_lan.code)
        with self.assertRaises(PairingError) as ctx:
            pool.consume(lan.code)
        self.assertIn("新版替换", ctx.exception.message)

    def test_clear_one_mode_keeps_the_other(self):
        pool = PairingPool()
        lan = pool.issue(mode="lan", addr="http://a:1", install_id="i")
        tunnel = pool.issue(mode="tunnel", addr="https://t.example", install_id="i")
        pool.clear("lan")
        self.assertIsNone(pool.current_for("lan"))
        self.assertEqual(pool.current_for("tunnel").code, tunnel.code)


if __name__ == "__main__":
    unittest.main()
