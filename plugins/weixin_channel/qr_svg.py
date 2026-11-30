"""零依赖纯 Python QR Code SVG 编码器（ISO/IEC 18004，Byte 模式，纠错级别 M，版本 1-10）。

用于微信扫码登录在 WebUI 内直接离线渲染清晰二维码，无需外链第三方二维码服务。
"""

from __future__ import annotations

import base64

# 版本 1..10，EC 级别 M：(total_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
_VERSION_SPEC: dict[int, tuple[int, int, int, int, int, int]] = {
    1: (26, 10, 1, 16, 0, 0),
    2: (44, 16, 1, 28, 0, 0),
    3: (70, 26, 1, 44, 0, 0),
    4: (100, 18, 2, 32, 0, 0),
    5: (134, 24, 2, 43, 0, 0),
    6: (172, 16, 4, 27, 0, 0),
    7: (196, 18, 4, 31, 0, 0),
    8: (242, 22, 2, 38, 2, 39),
    9: (292, 22, 3, 36, 2, 37),
    10: (346, 26, 4, 43, 1, 44),
}

_ALIGN_POS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            for i in range(degree):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _select_version(byte_len: int) -> int:
    for version in range(1, 11):
        _, _, g1_b, g1_d, g2_b, g2_d = _VERSION_SPEC[version]
        total_data = g1_b * g1_d + g2_b * g2_d
        header_bits = 4 + (8 if version <= 9 else 16)
        if header_bits + byte_len * 8 <= total_data * 8:
            return version
    raise ValueError(f"二维码内容过长 ({byte_len} 字节)")


def _encode_data(payload: bytes, version: int) -> list[int]:
    _, ec_len, g1_b, g1_d, g2_b, g2_d = _VERSION_SPEC[version]
    total_data = g1_b * g1_d + g2_b * g2_d
    bits: list[int] = []

    def push(val: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), 8 if version <= 9 else 16)
    for b in payload:
        push(b, 8)
    cap_bits = total_data * 8
    term = min(4, cap_bits - len(bits))
    push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    idx = 0
    while len(codewords) < total_data:
        codewords.append(pad_bytes[idx & 1])
        idx += 1

    blocks: list[list[int]] = []
    ecs: list[list[int]] = []
    pos = 0
    for count, size in ((g1_b, g1_d), (g2_b, g2_d)):
        for _ in range(count):
            blk = codewords[pos : pos + size]
            pos += size
            blocks.append(blk)
            ecs.append(_rs_remainder(blk, ec_len))

    interleaved: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for blk in blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_len):
        for ec in ecs:
            interleaved.append(ec[i])
    return interleaved


def _format_bits_m(mask: int) -> int:
    # EC level M = 00
    data = (0b00 << 3) | mask
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """编码字符串为二维布尔矩阵（True=黑块，False=白块）。"""
    payload = text.encode("utf-8")
    version = _select_version(len(payload))
    size = 17 + version * 4
    grid: list[list[bool | None]] = [[None] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            reserved[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_inner))

    # Alignment patterns (must be placed before timing patterns so centers on
    # row/col 6 are not skipped; only skip centers overlapping the 3 finders)
    centers = _ALIGN_POS[version]
    finder_corners = {(6, 6), (6, size - 7), (size - 7, 6)}
    for ar in centers:
        for ac in centers:
            if (ar, ac) in finder_corners:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = max(abs(dr), abs(dc)) != 1
                    set_func(ar + dr, ac + dc, val)

    # Timing patterns (only fill cells not already claimed by alignment patterns)
    for i in range(8, size - 8):
        val = (i % 2) == 0
        if not reserved[6][i]:
            set_func(6, i, val)
        if not reserved[i][6]:
            set_func(i, 6, val)

    # Reserve format info & dark module
    for i in range(9):
        if not reserved[8][i]:
            reserved[8][i] = True
        if not reserved[i][8]:
            reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
        reserved[i][8] = True
    set_func(size - 8, 8, True)

    # Version info for v >= 7
    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r, c = i // 3, size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Place data bits with mask 0: (r + c) % 2 == 0
    codewords = _encode_data(payload, version)
    bit_idx = 0
    total_bits = len(codewords) * 8
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if reserved[row][c]:
                    continue
                bit = False
                if bit_idx < total_bits:
                    bit = bool((codewords[bit_idx >> 3] >> (7 - (bit_idx & 7))) & 1)
                    bit_idx += 1
                if (row + c) % 2 == 0:
                    bit = not bit
                grid[row][c] = bit
        up = not up
        col -= 2

    # Write format info for mask 0
    fbits = _format_bits_m(0)
    coords1 = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    coords2 = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for i in range(15):
        val = bool((fbits >> (14 - i)) & 1)
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        grid[r1][c1] = val
        grid[r2][c2] = val

    return [[bool(cell) for cell in row] for row in grid]


def render_qr_svg_data_url(text: str, *, quiet_zone: int = 4) -> str:
    """将二维码编码为可直接放入 <img src> 的 SVG data URL。"""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    vb = size + quiet_zone * 2
    rects = [
        f'<rect x="{c + quiet_zone}" y="{r + quiet_zone}" width="1" height="1"/>'
        for r, row in enumerate(matrix)
        for c, dark in enumerate(row)
        if dark
    ]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{vb}" height="{vb}" fill="#fff"/>'
        f'<g fill="#111">{"".join(rects)}</g></svg>'
    )
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"
