#!/usr/bin/env python3
"""生成 Codex 图标 PNG（256x256 RGBA，带透明），不依赖 PIL。

为什么手写 PNG：这台机器 pip 装不上 Pillow（网络受限），headless 浏览器也起不来。
PNG 本身结构很简单 —— IHDR + IDAT(zlib) + IEND，自己拼一遍就行。

图形：Codex 的立体六边形骨架 —— 外六边形环在三个顶点处断开，形成三段折线。
用 4x4 超采样做抗锯齿（没有 AA 的几何图标在 24px 下会烂成马赛克）。

2026-11-24：初版还画了"内六边形到外顶点的三条连接筋"，改用"缺口断环"方案后
遗留了 ribs / half / STROKE / dist_to_segment 一整套死代码，已由 Codex 审出并清除。
"""
from __future__ import annotations

import math
import struct
import sys
import zlib
from pathlib import Path

SIZE = 256
SS = 4                      # 超采样倍数
CENTER = SIZE / 2
R_OUTER = 104.0
R_INNER = 52.0
COLOR = (21, 21, 21, 255)   # #151515


def hexagon(cx: float, cy: float, r: float) -> list[tuple[float, float]]:
    """尖顶朝上的正六边形（角度从 -90° 起每 60°）。"""
    pts = []
    for i in range(6):
        a = math.radians(-90 + 60 * i)
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def point_in_poly(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    """射线法。"""
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xin = (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1
            if x < xin:
                inside = not inside
    return inside


def build_mask() -> list[list[float]]:
    """返回 SIZE×SIZE 的覆盖率（0..1）。"""
    cx = cy = CENTER
    outer = hexagon(cx, cy, R_OUTER)
    inner = hexagon(cx, cy, R_INNER)

    cov = [[0.0] * SIZE for _ in range(SIZE)]
    step = 1.0 / SS

    # 三个缺口方向（内六边形的三个顶点）：让环断成三段折线，
    # 这正是 Codex 标志的骨架 —— 三段 V 形围出一个六边形。
    gaps = (-90.0, 30.0, 150.0)
    gap_tol = 9.0

    def in_gap(x: float, y: float) -> bool:
        a = math.degrees(math.atan2(y - cy, x - cx))
        for g in gaps:
            if abs((a - g + 180) % 360 - 180) <= gap_tol:
                return True
        return False

    # 只扫图形的包围盒，省掉四角的空白
    x0 = max(0, int(CENTER - R_OUTER - 4))
    x1 = min(SIZE, int(CENTER + R_OUTER + 4))

    for py in range(x0, x1):
        for px in range(x0, x1):
            hits = 0
            for sy in range(SS):
                for sx in range(SS):
                    x = px + (sx + 0.5) * step
                    y = py + (sy + 0.5) * step
                    inside = False
                    if point_in_poly(x, y, outer) and not point_in_poly(x, y, inner):
                        if not in_gap(x, y):
                            inside = True
                    if inside:
                        hits += 1
            cov[py][px] = hits / (SS * SS)
    return cov


def write_png(path: Path, cov: list[list[float]]) -> None:
    raw = bytearray()
    for y in range(SIZE):
        raw.append(0)  # filter type 0
        for x in range(SIZE):
            a = int(round(cov[y][x] * COLOR[3]))
            raw.extend((COLOR[0], COLOR[1], COLOR[2], a))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0)  # 8bit RGBA
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
           + chunk(b"IEND", b""))
    path.write_bytes(png)


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "frontend/assets/codex.png")
    out.parent.mkdir(parents=True, exist_ok=True)
    cov = build_mask()
    write_png(out, cov)
    filled = sum(1 for row in cov for v in row if v > 0.5)
    print(f"已生成 {out}  ({out.stat().st_size/1024:.1f}K, 不透明像素 {filled})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
