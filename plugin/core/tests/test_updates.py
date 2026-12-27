"""GitHub 仓库版本检查：比较、缓存、离线降级。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_companion import updates  # noqa: E402


class UpdateCheckTests(unittest.TestCase):
    def test_newer_version_flags_update(self):
        http = lambda url, timeout: json.dumps({"version": "0.2.9"}).encode()
        info = updates.check_update("0.2.8", http=http, cache={}, ttl=0)
        self.assertTrue(info["has_update"])
        self.assertEqual(info["latest"], "0.2.9")
        self.assertEqual(info["repo"], updates.REPO_URL)
        self.assertIn("#plugin", info["install_url"])
        self.assertIsNone(info["error"])

    def test_same_or_older_version_no_update(self):
        http = lambda url, timeout: json.dumps({"version": "0.2.8"}).encode()
        for current in ("0.2.8", "0.3.0"):
            info = updates.check_update(current, http=http, cache={}, ttl=0)
            self.assertFalse(info["has_update"])

    def test_cache_avoids_duplicate_http(self):
        calls = []

        def http(url, timeout):
            calls.append(url)
            return json.dumps({"version": "0.2.9"}).encode()

        cache = {}
        first = updates.check_update("0.2.8", http=http, cache=cache, ttl=60, now=1000)
        second = updates.check_update("0.2.8", http=http, cache=cache, ttl=60, now=1030)
        self.assertTrue(first["has_update"])
        self.assertTrue(second["has_update"])
        self.assertEqual(len(calls), 1)

    def test_offline_degrades_safely(self):
        def broken(url, timeout):
            raise OSError("network unreachable")

        info = updates.check_update("0.2.8", http=broken, cache={}, ttl=0)
        self.assertFalse(info["has_update"])
        self.assertIsNone(info["latest"])
        self.assertIn("network unreachable", info["error"])
        self.assertEqual(info["update_command"], updates.UPDATE_COMMAND)

    def test_version_key(self):
        self.assertEqual(updates.version_key("v0.2.9"), (0, 2, 9))
        self.assertEqual(updates.version_key("0.10.0"), (0, 10, 0))
        self.assertEqual(updates.version_key("bad"), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
