"""纯标准库最小 QR 编码器（byte 模式，ECC M，版本 1–6，最多 106 字节；够打印局域网/Tailscale 访问链接）。

用于 `./lxrec remote --qr` 在终端直接显示可扫描二维码（ANSI 黑/白背景块），不依赖第三方包。
"""
from __future__ import annotations

from typing import List

# version -> (blocks, data codewords per block, ec codewords per block)
_VER = {
    1: (1, 16, 10),
    2: (1, 28, 16),
    3: (1, 44, 26),
    4: (2, 32, 18),
    5: (2, 43, 24),
    6: (4, 27, 16),
}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_divisor(degree: int) -> List[int]:
    result = [0] * degree
    result[degree - 1] = 1
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 2)
    return result


def _rs_remainder(data: List[int], divisor: List[int]) -> List[int]:
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result[0]
        result = result[1:] + [0]
        for i, c in enumerate(divisor):
            result[i] ^= _gf_mul(c, factor)
    return result


def _format_bits(mask: int) -> int:
    # ECC M 的 ecl format bits = 00
    data = (0 << 3) | (mask & 7)
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _mask_bit(mask: int, x: int, y: int) -> bool:
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (x // 3 + y // 2) % 2 == 0
    if mask == 5:
        return (x * y) % 2 + (x * y) % 3 == 0
    if mask == 6:
        return ((x * y) % 2 + (x * y) % 3) % 2 == 0
    return ((x + y) % 2 + (x * y) % 3) % 2 == 0


def _penalty(modules: List[List[bool]]) -> int:
    size = len(modules)
    score = 0
    # rule 1: runs >= 5
    for y in range(size):
        run_color = modules[y][0]
        run_len = 1
        for x in range(1, size):
            if modules[y][x] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color = modules[y][x]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for x in range(size):
        run_color = modules[0][x]
        run_len = 1
        for y in range(1, size):
            if modules[y][x] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color = modules[y][x]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    # rule 2: 2x2 blocks
    for y in range(size - 1):
        for x in range(size - 1):
            c = modules[y][x]
            if modules[y][x + 1] == c and modules[y + 1][x] == c and modules[y + 1][x + 1] == c:
                score += 3
    # rule 3: finder-like patterns
    p1 = [True, False, True, True, True, False, True, False, False, False, False]
    p2 = list(reversed(p1))
    for y in range(size):
        row = modules[y]
        for x in range(size - 10):
            seg = row[x:x + 11]
            if seg == p1 or seg == p2:
                score += 40
    for x in range(size):
        col = [modules[y][x] for y in range(size)]
        for y in range(size - 10):
            seg = col[y:y + 11]
            if seg == p1 or seg == p2:
                score += 40
    # rule 4: dark ratio
    dark = sum(1 for row in modules for m in row if m)
    total = size * size
    score += (abs(dark * 20 - total * 10) // total) * 10
    return score


def encode(text: str) -> List[List[bool]]:
    data = str(text).encode("utf-8")
    version = None
    for v in range(1, 7):
        blocks, per, _ec = _VER[v]
        if len(data) <= blocks * per - 2:
            version = v
            break
    if version is None:
        raise ValueError("二维码内容过长（最多约 106 字节）")
    blocks, per, ec_len = _VER[version]
    total_data = blocks * per
    bits: List[int] = []

    def append_bits(val: int, n: int) -> None:
        for i in range(n - 1, -1, -1):
            bits.append((val >> i) & 1)

    append_bits(0b0100, 4)
    append_bits(len(data), 8)
    for b in data:
        append_bits(b, 8)
    capacity_bits = total_data * 8
    remain = capacity_bits - len(bits)
    append_bits(0, min(4, remain))
    while len(bits) % 8:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i:i + 8]:
            v = (v << 1) | b
        codewords.append(v)
    pad = 0xEC
    while len(codewords) < total_data:
        codewords.append(pad)
        pad ^= 0xEC ^ 0x11
    divisor = _rs_divisor(ec_len)
    data_blocks = [codewords[i * per:(i + 1) * per] for i in range(blocks)]
    ec_blocks = [_rs_remainder(b, divisor) for b in data_blocks]
    final: List[int] = []
    for i in range(per):
        for b in data_blocks:
            final.append(b[i])
    for i in range(ec_len):
        for b in ec_blocks:
            final.append(b[i])

    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    isfunc = [[False] * size for _ in range(size)]

    def setf(x: int, y: int, dark: bool) -> None:
        if 0 <= x < size and 0 <= y < size:
            modules[y][x] = dark
            isfunc[y][x] = True

    # timing patterns first (finders overwrite some)
    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    # finders
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                setf(cx + dx, cy + dy, dist != 2 and dist != 4)
    # alignment
    centers = _ALIGN[version]
    last = size - 7
    for cy in centers:
        for cx in centers:
            if (cx == 6 and cy == 6) or (cx == last and cy == 6) or (cx == 6 and cy == last):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(bitsval: int) -> None:
        def bit(i: int) -> bool:
            return ((bitsval >> i) & 1) != 0

        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)

    draw_format(_format_bits(0))          # 占位并标记功能区
    # data placement
    bit_index = 0
    total_bits = len(final) * 8
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        upward = ((right + 1) & 2) == 0
        for vert in range(size):
            y = size - 1 - vert if upward else vert
            for j in range(2):
                x = right - j
                if not isfunc[y][x] and bit_index < total_bits:
                    cw = final[bit_index >> 3]
                    modules[y][x] = ((cw >> (7 - (bit_index & 7))) & 1) != 0
                    bit_index += 1
        right -= 2

    best_mask = 0
    best_score = None
    best_modules = None
    for mask in range(8):
        trial = [row[:] for row in modules]
        for y in range(size):
            for x in range(size):
                if not isfunc[y][x] and _mask_bit(mask, x, y):
                    trial[y][x] = not trial[y][x]
        score = _penalty(trial)
        if best_score is None or score < best_score:
            best_score, best_mask, best_modules = score, mask, trial
    modules = best_modules
    # 写入最终格式信息（含 mask）
    fmt = _format_bits(best_mask)
    for i in range(6):
        modules[i][8] = ((fmt >> i) & 1) != 0
    modules[7][8] = ((fmt >> 6) & 1) != 0
    modules[8][8] = ((fmt >> 7) & 1) != 0
    modules[8][7] = ((fmt >> 8) & 1) != 0
    for i in range(9, 15):
        modules[8][14 - i] = ((fmt >> i) & 1) != 0
    for i in range(8):
        modules[8][size - 1 - i] = ((fmt >> i) & 1) != 0
    for i in range(8, 15):
        modules[size - 15 + i][8] = ((fmt >> i) & 1) != 0
    modules[size - 8][8] = True
    return modules


def terminal_qr(text: str, border: int = 4) -> str:
    """返回带 ANSI 黑白背景的终端二维码字符串（每行末尾重置颜色）。"""
    modules = encode(text)
    size = len(modules)
    full = size + border * 2
    lines = []
    for ry in range(full):
        y = ry - border
        parts = []
        for rx in range(full):
            x = rx - border
            dark = 0 <= x < size and 0 <= y < size and modules[y][x]
            parts.append("\x1b[40m  " if dark else "\x1b[47m  ")
        parts.append("\x1b[0m")
        lines.append("".join(parts))
    return "\n".join(lines)


def write_bmp(text: str, path: str, scale: int = 8, border: int = 4) -> None:
    """写 24 位 BMP（仅用于验证二维码可被解码，不是运行时必需）。"""
    import struct

    modules = encode(text)
    size = len(modules)
    full = (size + border * 2) * scale
    row_pad = (4 - (full * 3) % 4) % 4
    pixel_bytes = (full * 3 + row_pad) * full
    header = b"BM" + struct.pack("<IHHI", 54 + pixel_bytes, 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, full, full, 1, 24, 0, pixel_bytes, 2835, 2835, 0, 0)
    rows = []
    for ry in range(full - 1, -1, -1):
        my = ry // scale - border
        row = bytearray()
        for rx in range(full):
            mx = rx // scale - border
            dark = 0 <= mx < size and 0 <= my < size and modules[my][mx]
            b = 0 if dark else 255
            row += bytes((b, b, b))
        row += b"\x00" * row_pad
        rows.append(bytes(row))
    with open(path, "wb") as fh:
        fh.write(header + dib + b"".join(rows))
