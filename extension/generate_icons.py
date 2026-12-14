#!/usr/bin/env python3
"""生成 VCP (左紫青) + Gemini (右星芒) 浏览器扩展图标，零第三方依赖。"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zlib


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def blend(dst: tuple[float, float, float, float], src: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    sr, sg, sb, sa = src
    dr, dg, db, da = dst
    out_a = sa + da * (1.0 - sa)
    if out_a <= 1e-9:
        return (0.0, 0.0, 0.0, 0.0)
    return (
        (sr * sa + dr * da * (1.0 - sa)) / out_a,
        (sg * sa + dg * da * (1.0 - sa)) / out_a,
        (sb * sa + db * da * (1.0 - sa)) / out_a,
        out_a,
    )


def sd_rounded_box(px: float, py: float, bx: float, by: float, r: float) -> float:
    qx = abs(px) - bx + r
    qy = abs(py) - by + r
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def sample_icon(u: float, v: float, size: int) -> tuple[float, float, float, float]:
    pad = 0.04 if size >= 32 else 0.02
    half = 0.5 - pad
    radius = 0.22 * (half / 0.46)
    d_box = sd_rounded_box(u - 0.5, v - 0.5, half, half, radius)
    aa = 1.15 / size
    mask_a = 1.0 - smoothstep(-aa, aa, d_box)
    if mask_a <= 1e-4:
        return (0.0, 0.0, 0.0, 0.0)

    split_t = smoothstep(0.5 - aa * 0.65, 0.5 + aa * 0.65, u)

    # 左半部分：VCP 紫靛深色渐变
    left_r = lerp(0.24, 0.36, v)
    left_g = lerp(0.14, 0.22, v)
    left_b = lerp(0.55, 0.78, v)

    # 右半部分：Gemini 蓝青紫渐变
    diag = clamp(0.65 * (u - 0.5) * 2.0 + 0.55 * v - 0.1)
    right_r = lerp(0.06, 0.25, diag)
    right_g = lerp(0.55, 0.42, diag)
    right_b = lerp(0.92, 0.96, diag)

    col = (
        lerp(left_r, right_r, split_t),
        lerp(left_g, right_g, split_t),
        lerp(left_b, right_b, split_t),
        1.0,
    )

    # 中间分隔线
    div_w = max(0.008, 0.85 / size)
    div_a = (1.0 - smoothstep(0.0, div_w, abs(u - 0.5))) * 0.28
    if div_a > 0.0:
        col = blend(col, (1.0, 1.0, 1.0, div_a))

    # 左侧：V 形双折线（代表 VCP）
    vx = u - 0.27
    vy = v - 0.50
    left_arm = abs(vy - (0.14 - abs(vx + 0.0) * 1.45))
    if abs(vx) <= 0.13 and -0.15 <= vy <= 0.16:
        stroke_w = max(0.028, 1.8 / size)
        v_a = (1.0 - smoothstep(stroke_w * 0.55, stroke_w * 0.55 + aa, left_arm)) * (1.0 - split_t)
        if v_a > 0.0:
            col = blend(col, (0.98, 0.99, 1.0, v_a))

    # 右侧：Gemini 四角星
    gm_cx, gm_cy = 0.73, 0.50
    star_r = 0.175 if size >= 32 else 0.195
    gx = abs(u - gm_cx) / star_r
    gy = abs(v - gm_cy) / star_r
    p = 0.63
    val = (gx ** p) + (gy ** p)
    grad = p * math.hypot(max(gx, 1e-4) ** (p - 1.0), max(gy, 1e-4) ** (p - 1.0)) / star_r
    d_star = (val - 1.0) / max(grad, 1e-4)
    star_a = (1.0 - smoothstep(-aa * 1.1, aa * 1.1, d_star)) * split_t
    if star_a > 0.0:
        col = blend(col, (1.0, 1.0, 1.0, star_a))

    border_w = max(0.014, 1.1 / size)
    border_a = (1.0 - smoothstep(0.0, border_w, abs(d_box + border_w * 0.5))) * 0.2
    if border_a > 0.0:
        col = blend(col, (1.0, 1.0, 1.0, border_a))

    return (col[0], col[1], col[2], col[3] * mask_a)


def write_png(path: Path, size: int, samples: int = 4) -> None:
    raw = bytearray()
    inv_n = 1.0 / samples
    inv_total = 1.0 / (samples * samples)
    for y in range(size):
        raw.append(0)
        for x in range(size):
            ar = ag = ab = aa = 0.0
            for sy in range(samples):
                v = (y + (sy + 0.5) * inv_n) / size
                for sx in range(samples):
                    u = (x + (sx + 0.5) * inv_n) / size
                    r, g, b, a = sample_icon(u, v, size)
                    ar += r * a
                    ag += g * a
                    ab += b * a
                    aa += a
            aa *= inv_total
            if aa > 1e-6:
                r = clamp(ar * inv_total / aa)
                g = clamp(ag * inv_total / aa)
                b = clamp(ab * inv_total / aa)
            else:
                r = g = b = 0.0
            raw.extend((
                int(round(r * 255)),
                int(round(g * 255)),
                int(round(b * 255)),
                int(round(clamp(aa) * 255)),
            ))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def main() -> None:
    out_dir = Path(__file__).resolve().parent / "icons"
    for sz in (16, 32, 48, 128):
        write_png(out_dir / f"icon{sz}.png", sz, samples=6 if sz <= 32 else 4)
        print(f"Generated {out_dir / f'icon{sz}.png'}")


if __name__ == "__main__":
    main()
