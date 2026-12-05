"""零依赖二维码编码器（Byte 模式 · 纠错等级 M · 版本 1–10）。

为什么自己写：插件后端跑在 Hermes 网关的 venv 里，不能假设机器装了
`qrcode` / `segno`；配对二维码又必须离线可出、不经过任何外部渲染服务
（载荷里带局域网地址与一次性码，不能外发）。这里只实现配对链接需要
的子集，约 150 字节的载荷足够覆盖到版本 10。

公开入口只有两个：
- `encode(text)` → `list[list[bool]]`，True 表示深色模块
- `svg(text)` / `data_uri(text)` → 可直接塞进 `<img src>` 的图形

正确性由 `core/tests/test_qr.py` 与 macOS Vision 真机解码共同保证。
"""
from __future__ import annotations

import base64
from functools import lru_cache

# 纠错等级 M 的分块表：版本 → (每块纠错码字, 各块数据码字长度)
#
# 数值来自 ISO/IEC 18004 表 9。同一版本内各块数据长度可能相差 1
# （v8–v10），交织时短块先放完、长块多出的一个码字排在最后。
_BLOCKS_M: dict[int, tuple[int, list[int]]] = {
    1: (10, [16]),
    2: (16, [28]),
    3: (26, [44]),
    4: (18, [32, 32]),
    5: (24, [43, 43]),
    6: (16, [27, 27, 27, 27]),
    7: (18, [31, 31, 31, 31]),
    8: (22, [38, 38, 39, 39]),
    9: (22, [36, 36, 36, 37, 37]),
    10: (26, [43, 43, 43, 43, 44]),
}

# 校准图案中心坐标（版本 1 没有校准图案）
_ALIGN: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

# 纠错等级 M 的指示位（L=01 / M=00 / Q=11 / H=10）
_ECL_M_BITS = 0b00

_MAX_VERSION = 10
_QUIET = 4  # 静区模块数，扫码器需要它定位


class QrError(ValueError):
    """载荷超出本实现支持的容量。"""


# ---------------------------------------------------------------- GF(256)

_EXP = [0] * 512
_LOG = [0] * 256


def _init_gf() -> None:
    x = 1
    for i in range(255):
        _EXP[i] = x
        _LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D  # 本原多项式 x^8 + x^4 + x^3 + x^2 + 1
    for i in range(255, 512):
        _EXP[i] = _EXP[i - 255]


_init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    """生成多项式 ∏(x - α^i)，返回从最高次到常数项的系数。"""
    poly = [1]
    for i in range(degree):
        # 乘以 (x - α^i)，在 GF(256) 里减法等于加法
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, _EXP[i])
        poly = nxt
    return poly


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            for i, coef in enumerate(gen[1:]):
                rem[i] ^= _gf_mul(coef, factor)
    return rem


# ---------------------------------------------------------------- 数据编码


def _pick_version(length: int) -> int:
    for version in range(1, _MAX_VERSION + 1):
        count_bits = 8 if version <= 9 else 16
        capacity_bits = sum(_BLOCKS_M[version][1]) * 8
        if 4 + count_bits + length * 8 <= capacity_bits:
            return version
    raise QrError(f"载荷 {length} 字节超出二维码版本 {_MAX_VERSION} 的容量")


def _data_codewords(payload: bytes, version: int) -> list[int]:
    count_bits = 8 if version <= 9 else 16
    capacity = sum(_BLOCKS_M[version][1]) * 8

    bits: list[int] = [0, 1, 0, 0]  # Byte 模式指示符 0100
    bits += [(len(payload) >> i) & 1 for i in range(count_bits - 1, -1, -1)]
    for byte in payload:
        bits += [(byte >> i) & 1 for i in range(7, -1, -1)]

    # 终止符最多 4 位，之后补零到字节边界
    bits += [0] * min(4, capacity - len(bits))
    bits += [0] * (-len(bits) % 8)

    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    # 交替填充 0xEC / 0x11 直到填满数据区
    pads = (0xEC, 0x11)
    i = 0
    while len(words) < capacity // 8:
        words.append(pads[i % 2])
        i += 1
    return words


def _interleave(words: list[int], version: int) -> list[int]:
    ecc_len, sizes = _BLOCKS_M[version]
    blocks: list[list[int]] = []
    offset = 0
    for size in sizes:
        blocks.append(words[offset:offset + size])
        offset += size

    out: list[int] = []
    for i in range(max(sizes)):
        for block in blocks:
            if i < len(block):
                out.append(block[i])

    eccs = [_rs_remainder(block, ecc_len) for block in blocks]
    for i in range(ecc_len):
        for ecc in eccs:
            out.append(ecc[i])
    return out


# ---------------------------------------------------------------- 矩阵


class _Matrix:
    def __init__(self, version: int) -> None:
        self.version = version
        self.size = 17 + 4 * version
        self.modules = [[False] * self.size for _ in range(self.size)]
        self.reserved = [[False] * self.size for _ in range(self.size)]

    def _set(self, row: int, col: int, dark: bool, reserve: bool = True) -> None:
        self.modules[row][col] = dark
        if reserve:
            self.reserved[row][col] = True

    def _finder(self, row: int, col: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = row + dr, col + dc
                if not (0 <= r < self.size and 0 <= c < self.size):
                    continue
                inside = 0 <= dr <= 6 and 0 <= dc <= 6
                dark = inside and (
                    dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                )
                self._set(r, c, dark)

    def _alignment(self, row: int, col: int) -> None:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                dark = max(abs(dr), abs(dc)) != 1
                self._set(row + dr, col + dc, dark)

    def draw_function_patterns(self) -> None:
        # 定位图案 + 分隔符
        self._finder(0, 0)
        self._finder(0, self.size - 7)
        self._finder(self.size - 7, 0)

        # 时序图案
        for i in range(8, self.size - 8):
            dark = i % 2 == 0
            self._set(6, i, dark)
            self._set(i, 6, dark)

        # 校准图案（跳过与定位图案重叠的三个角）
        centers = _ALIGN[self.version]
        for r in centers:
            for c in centers:
                if (r, c) in ((6, 6), (6, centers[-1]), (centers[-1], 6)):
                    continue
                self._alignment(r, c)

        # 预留格式信息区
        for i in range(9):
            self._set(8, i, False)
            self._set(i, 8, False)
        for i in range(8):
            self._set(8, self.size - 1 - i, False)
            self._set(self.size - 1 - i, 8, False)
        self._set(self.size - 8, 8, True)  # 固定深色模块

        # 版本信息区（版本 7 起）
        if self.version >= 7:
            for i in range(6):
                for j in range(3):
                    self._set(self.size - 11 + j, i, False)
                    self._set(i, self.size - 11 + j, False)

    def place_data(self, codewords: list[int]) -> None:
        bit_index = 0
        total_bits = len(codewords) * 8
        col = self.size - 1
        upward = True
        while col > 0:
            if col == 6:  # 时序列整列跳过
                col -= 1
            rows = range(self.size - 1, -1, -1) if upward else range(self.size)
            for row in rows:
                for c in (col, col - 1):
                    if self.reserved[row][c]:
                        continue
                    dark = False
                    if bit_index < total_bits:
                        byte = codewords[bit_index >> 3]
                        dark = bool((byte >> (7 - (bit_index & 7))) & 1)
                        bit_index += 1
                    self.modules[row][c] = dark
            upward = not upward
            col -= 2

    def apply_mask(self, mask: int) -> "_Matrix":
        clone = _Matrix(self.version)
        clone.modules = [row[:] for row in self.modules]
        clone.reserved = self.reserved
        clone.size = self.size
        for row in range(self.size):
            for col in range(self.size):
                if self.reserved[row][col]:
                    continue
                if _mask_bit(mask, row, col):
                    clone.modules[row][col] = not clone.modules[row][col]
        return clone

    def draw_format(self, mask: int) -> None:
        data = (_ECL_M_BITS << 3) | mask
        bits = _bch(data, 0x537, 10) ^ 0x5412
        seq = [(bits >> i) & 1 for i in range(14, -1, -1)]

        # 左上：跳过 (8,6) 与时序列
        positions_a = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        for (row, col), bit in zip(positions_a, seq):
            self.modules[row][col] = bool(bit)

        positions_b = [
            (self.size - 1, 8), (self.size - 2, 8), (self.size - 3, 8),
            (self.size - 4, 8), (self.size - 5, 8), (self.size - 6, 8),
            (self.size - 7, 8),
            (8, self.size - 8), (8, self.size - 7), (8, self.size - 6),
            (8, self.size - 5), (8, self.size - 4), (8, self.size - 3),
            (8, self.size - 2), (8, self.size - 1),
        ]
        for (row, col), bit in zip(positions_b, seq):
            self.modules[row][col] = bool(bit)

    def draw_version(self) -> None:
        if self.version < 7:
            return
        bits = _bch(self.version, 0x1F25, 12)
        for i in range(18):
            dark = bool((bits >> i) & 1)
            row = i // 3
            col = i % 3 + self.size - 11
            self.modules[row][col] = dark
            self.modules[col][row] = dark


def _bch(data: int, poly: int, ecc_bits: int) -> int:
    """BCH 校验：数值里追加 ecc_bits 位余数，返回 (data << ecc_bits) | 余数。"""
    value = data << ecc_bits
    while value.bit_length() - 1 >= ecc_bits:
        value ^= poly << (value.bit_length() - 1 - ecc_bits)
    return (data << ecc_bits) | value


def _mask_bit(mask: int, row: int, col: int) -> bool:
    if mask == 0:
        return (row + col) % 2 == 0
    if mask == 1:
        return row % 2 == 0
    if mask == 2:
        return col % 3 == 0
    if mask == 3:
        return (row + col) % 3 == 0
    if mask == 4:
        return (row // 2 + col // 3) % 2 == 0
    if mask == 5:
        return (row * col) % 2 + (row * col) % 3 == 0
    if mask == 6:
        return ((row * col) % 2 + (row * col) % 3) % 2 == 0
    return ((row + col) % 2 + (row * col) % 3) % 2 == 0


def _penalty(matrix: list[list[bool]]) -> int:
    size = len(matrix)
    score = 0

    # 规则 1：连续同色 ≥5
    for line in list(matrix) + [list(col) for col in zip(*matrix)]:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    # 规则 2：2×2 同色块
    for row in range(size - 1):
        for col in range(size - 1):
            block = {matrix[row][col], matrix[row][col + 1],
                     matrix[row + 1][col], matrix[row + 1][col + 1]}
            if len(block) == 1:
                score += 3

    # 规则 3：1:1:3:1:1 类似定位图案的序列
    pattern_a = [True, False, True, True, True, False, True, False, False, False, False]
    pattern_b = pattern_a[::-1]
    for line in list(matrix) + [list(col) for col in zip(*matrix)]:
        for i in range(size - 10):
            window = line[i:i + 11]
            if window == pattern_a or window == pattern_b:
                score += 40

    # 规则 4：深色比例偏离 50%
    dark = sum(sum(1 for cell in row if cell) for row in matrix)
    ratio = dark * 100 // (size * size)
    score += abs(ratio - 50) // 5 * 10
    return score


@lru_cache(maxsize=8)
def encode(text: str | bytes) -> tuple[tuple[bool, ...], ...]:
    """把文本编码为模块矩阵（True = 深色）。结果缓存，避免轮询重复计算。"""
    payload = text.encode("utf-8") if isinstance(text, str) else text
    if not payload:
        raise QrError("载荷为空")
    version = _pick_version(len(payload))
    words = _data_codewords(payload, version)
    codewords = _interleave(words, version)

    matrix = _Matrix(version)
    matrix.draw_function_patterns()
    matrix.place_data(codewords)

    best: _Matrix | None = None
    best_score = -1
    for mask in range(8):
        candidate = matrix.apply_mask(mask)
        candidate.draw_format(mask)
        candidate.draw_version()
        score = _penalty(candidate.modules)
        if best is None or score < best_score:
            best, best_score = candidate, score
    assert best is not None
    return tuple(tuple(row) for row in best.modules)


def to_svg(text: str | bytes, *, dark: str = "#000000", light: str = "#FFFFFF") -> str:
    """生成带静区的 SVG。viewBox 用模块坐标，前端按 CSS 缩放即可。"""
    matrix = encode(text)
    size = len(matrix)
    total = size + _QUIET * 2
    # 用一条 path 画所有深色模块，比 size² 个 rect 小得多
    parts: list[str] = []
    for row, line in enumerate(matrix):
        col = 0
        while col < size:
            if not line[col]:
                col += 1
                continue
            start = col
            while col < size and line[col]:
                col += 1
            parts.append(f"M{start + _QUIET} {row + _QUIET}h{col - start}v1h-{col - start}z")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges" role="img" aria-label="pairing qr">'
        f'<rect width="{total}" height="{total}" fill="{light}"/>'
        f'<path d="{"".join(parts)}" fill="{dark}"/></svg>'
    )


@lru_cache(maxsize=8)
def data_uri(text: str | bytes) -> str:
    """`data:image/svg+xml;base64,...`，可直接作为 <img src>，无需宿主额外权限。"""
    return "data:image/svg+xml;base64," + base64.b64encode(
        to_svg(text).encode("utf-8")
    ).decode("ascii")
