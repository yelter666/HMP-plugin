"""设备注册表单测：令牌只存哈希、上限挤占、吊销、坏文件不静默丢。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion import buffers  # noqa: E402
from hermes_companion.constants import DEVICE_LIMIT  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402


class RegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "companion" / "devices.json"
        self.registry = DeviceRegistry(self.path, limit=2)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_token_not_stored_in_plaintext(self):
        device, token, _ = self.registry.register(name="iPhone 15")
        raw = self.path.read_text()
        self.assertNotIn(token, raw)
        self.assertIn(device.token_hash, raw)
        self.assertEqual(self.registry.verify(token).device_id, device.device_id)

    def test_file_mode_is_private(self):
        self.registry.register(name="iPhone")
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_wrong_token_rejected(self):
        self.registry.register(name="iPhone")
        self.assertIsNone(self.registry.verify("dt_not_a_real_token"))
        self.assertIsNone(self.registry.verify(""))

    def test_third_device_evicts_least_active(self):
        first, token1, _ = self.registry.register(name="old")
        first.last_seen_at = time.time() - 1000
        self.registry.save()
        second, token2, _ = self.registry.register(name="mid")
        third, token3, evicted = self.registry.register(name="new")

        self.assertEqual(evicted, [first.device_id])
        self.assertIsNone(self.registry.verify(token1))
        self.assertIsNotNone(self.registry.verify(token2))
        self.assertIsNotNone(self.registry.verify(token3))
        self.assertEqual(self.registry.count(), 2)

    def test_revoke(self):
        device, token, _ = self.registry.register(name="iPad")
        self.assertTrue(self.registry.revoke(device.device_id))
        self.assertIsNone(self.registry.verify(token))
        self.assertFalse(self.registry.revoke(device.device_id))

    def test_persistence_across_instances(self):
        device, token, _ = self.registry.register(name="iPhone")
        reloaded = DeviceRegistry(self.path, limit=2)
        self.assertEqual(reloaded.verify(token).device_id, device.device_id)

    def test_corrupt_file_is_quarantined(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json")
        broken = DeviceRegistry(self.path, limit=2)
        self.assertEqual(broken.count(), 0)
        backups = list(self.path.parent.glob("devices.corrupt.*"))
        self.assertEqual(len(backups), 1)

    def test_public_view_hides_secrets(self):
        device, _, _ = self.registry.register(name="iPhone")
        view = device.to_public()
        self.assertNotIn("token_hash", view)
        self.assertNotIn("salt", view)
        self.assertIn("device_id", view)

    def test_dump_roundtrip_keeps_hashes(self):
        device, token, _ = self.registry.register(name="iPhone")
        data = json.loads(self.path.read_text())
        self.assertEqual(len(data["devices"]), 1)
        self.assertEqual(data["devices"][0]["token_hash"], device.token_hash)

    def test_repair_reuses_device_id_and_rotates_token(self):
        """同一 client_id 重新扫码 = 更新记录，不是新增一行（2026-12-08 去重）。"""
        device, token1, _ = self.registry.register(name="iPhone", client_id="cid-1")
        device.created_at = 1000.0
        self.registry.save()

        updated, token2, evicted = self.registry.register(
            name="大葉的 iPhone", client_id="cid-1")

        self.assertEqual(evicted, [])
        self.assertEqual(self.registry.count(), 1)
        self.assertEqual(updated.device_id, device.device_id)
        # created_at 保留首配时间；名字已更新；新 token 立即生效、旧的失效。
        self.assertEqual(updated.created_at, 1000.0)
        self.assertEqual(updated.name, "大葉的 iPhone")
        self.assertIsNotNone(self.registry.verify(token2))
        self.assertIsNone(self.registry.verify(token1))

    def test_repair_survives_reload(self):
        """client_id 要落盘：桥重启后重扫码仍能认出同一台设备。"""
        self.registry.register(name="iPhone", client_id="cid-1")
        reloaded = DeviceRegistry(self.path, limit=2)
        device, _, _ = reloaded.register(name="iPhone", client_id="cid-1")
        self.assertEqual(reloaded.count(), 1)
        self.assertEqual(device.client_id, "cid-1")

    def test_blank_client_id_keeps_legacy_behavior(self):
        """不带 client_id 的旧客户端：照旧每次新建记录，行为向后兼容。"""
        self.registry.register(name="old-app")
        device, _, _ = self.registry.register(name="old-app")
        self.assertEqual(self.registry.count(), 2)



    def test_default_limit_allows_five_devices_and_buffer_covers_them(self):
        self.assertEqual(DEVICE_LIMIT, 5)
        self.assertGreaterEqual(buffers.DEVICE_LIMIT, DEVICE_LIMIT)
        reg = DeviceRegistry(Path(self.tmp.name) / "default.json")
        tokens = []
        for i in range(5):
            _, token, evicted = reg.register(name=f"dev-{i}")
            self.assertEqual(evicted, [])
            tokens.append(token)
        self.assertEqual(reg.count(), 5)
        # 第 6 台才挤掉最久未活跃的第一台。
        _, _, evicted = reg.register(name="dev-5")
        self.assertEqual(reg.count(), 5)
        self.assertEqual(len(evicted), 1)
        self.assertIsNone(reg.verify(tokens[0]))

if __name__ == "__main__":
    unittest.main()
