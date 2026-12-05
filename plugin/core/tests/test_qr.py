"""二维码编码器回归测试。

这些断言只保证「结构正确 + 输出稳定」。真正「扫得出来」由 macOS Vision
解码（`swift + CIDetector`）单独验证过：v1 / v8 / v10 三档载荷逐字符一致，
且人为打坏 6 个模块后仍能解出——说明 RS 纠错码不是摆设。
基准哈希的作用是：编码器一旦被改动，这里先红，提醒重跑 Vision 解码复核。
"""
from __future__ import annotations

import base64
import hashlib
import unittest

from hermes_companion.qr import QrError, data_uri, encode, to_svg

REAL_PAYLOAD = (
    "hermes://pair?v=1&addr=http%3A%2F%2F10.238.161.197%3A3181"
    "&c=269677&h=6f01fa5ad9e244d4806678f3bfb98603&m=lan&n=MacBook-Air-15-M4"
)


def _digest(matrix) -> str:
    bits = "".join("1" if cell else "0" for row in matrix for cell in row)
    return hashlib.sha256(bits.encode()).hexdigest()


class QrEncodeTests(unittest.TestCase):
    def test_picks_smallest_version_that_fits(self):
        # 5 字节进版本 1（21×21）；127 字节进版本 8（49×49）
        self.assertEqual(len(encode("hello")), 21)
        self.assertEqual(len(encode(REAL_PAYLOAD)), 49)

    def test_finder_patterns_are_drawn(self):
        matrix = encode("hello")
        for row in range(7):
            for col in range(7):
                edge = row in (0, 6) or col in (0, 6)
                inner = 2 <= row <= 4 and 2 <= col <= 4
                self.assertEqual(matrix[row][col], edge or inner, f"top-left {row},{col}")
        # 右上与左下也要有
        self.assertTrue(matrix[0][-1])
        self.assertTrue(matrix[-1][0])

    def test_matrix_is_square(self):
        matrix = encode(REAL_PAYLOAD)
        self.assertTrue(all(len(row) == len(matrix) for row in matrix))

    def test_deterministic_and_stable(self):
        self.assertEqual(encode("hello"), encode("hello"))
        # 基准哈希：改动编码逻辑会让它变，必须重新用 Vision 解码复核后再更新
        self.assertEqual(_digest(encode("hello"))[:32], "f926091093ee55762c0aacd7ef8753ac")
        self.assertEqual(_digest(encode("269677"))[:32], "0f04baafc53e9070dfa8ee4d9468db63")

    def test_rejects_payload_beyond_version_10(self):
        with self.assertRaises(QrError):
            encode("x" * 400)

    def test_rejects_empty(self):
        with self.assertRaises(QrError):
            encode("")

    def test_svg_has_quiet_zone(self):
        svg = to_svg("hello")
        # 21 模块 + 两侧 4 模块静区 = 29
        self.assertIn('viewBox="0 0 29 29"', svg)
        self.assertIn("<path", svg)
        self.assertNotIn("<script", svg)

    def test_data_uri_is_self_contained_svg(self):
        uri = data_uri("hello")
        self.assertTrue(uri.startswith("data:image/svg+xml;base64,"))
        raw = base64.b64decode(uri.split(",", 1)[1]).decode("utf-8")
        self.assertTrue(raw.startswith("<svg"))
        self.assertIn('aria-label="pairing qr"', raw)

    def test_bytes_and_str_encode_identically(self):
        # 面板拿到的 payload 是 str；编码器内部统一按 UTF-8 处理，两条入口必须等价
        self.assertEqual(encode(REAL_PAYLOAD), encode(REAL_PAYLOAD.encode("utf-8")))


if __name__ == "__main__":
    unittest.main()
