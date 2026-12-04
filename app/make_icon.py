#!/usr/bin/env python3
"""生成应用图标 —— 纯 Python，不依赖 Pillow。

设计：深色圆角方块 + 抖音风格的音符，底部一条上升折线代表"数据分析"。
三样叠在一起说明工具做什么：抖音内容 → 数据 → 分析。

为了在 32px 下还看得清，图形只用大色块，不用细线。
"""

import os
import struct
import subprocess
import sys
import tempfile
import zlib

BG_TOP = (24, 26, 32)       # 深色上
BG_BOT = (12, 13, 17)       # 深色下
CYAN = (37, 244, 238)       # 抖音青
PINK = (254, 44, 85)        # 抖音红
CYAN_DIM = (58, 205, 200)   # 折线用的暗青
WHITE = (255, 255, 255)


def _lerp(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _rounded_alpha(x, y, w, h, r):
    """圆角矩形的覆盖率（0-255），1px 过渡做抗锯齿。

    用标准的圆角矩形有符号距离场：
        q = |p| - (b - r)
        sdf = length(max(q, 0)) + min(max(q.x, q.y), 0) - r

    容易写错的是最后那个 min(max(q), 0) 项 —— 漏掉它，直边内部
    也会被当成"贴着边"，图标里会浮出一圈半透明的假边。
    """
    qx = abs(x - w / 2) - (w / 2 - r)
    qy = abs(y - h / 2) - (h / 2 - r)
    ox, oy = max(qx, 0.0), max(qy, 0.0)
    outside = (ox * ox + oy * oy) ** 0.5
    inside = min(max(qx, qy), 0.0)
    dist = outside + inside - r
    return int(max(0.0, min(1.0, 0.5 - dist)) * 255)


def _note_shape(x, y, w, h, scale=1.0):
    """抖音音符。返回 0=不在, 1=主杆/底部圆, 2=右上弯钩。

    scale 用来在小图标里把音符整体放大 —— 细节降级，主体更清楚。
    弯钩必须和主杆顶端接上，否则小尺寸下会看成一块孤立色斑：
    做法是把圆弧的 180° 端点正好放在主杆顶端。
    """
    cx, cy = w * 0.5, h * 0.5
    sk = min(w, h) * scale

    stem_w = sk * 0.105
    sx = cx - sk * 0.075          # 主杆中心 x
    sy_top = cy - sk * 0.215      # 主杆顶端
    sy_bot = cy + sk * 0.135      # 主杆底端（接圆点）

    in_stem = (abs(x - sx) <= stem_w / 2) and (sy_top <= y <= sy_bot)

    cr = sk * 0.098
    in_dot = ((x - sx) ** 2 + (y - sy_bot) ** 2) <= cr * cr

    # 弯钩：圆心在主杆顶端右侧，半径 r；180° 端点正好落在主杆顶端
    r = sk * 0.125
    hx = sx + r
    hy = sy_top
    d = ((x - hx) ** 2 + (y - hy) ** 2) ** 0.5
    thick = sk * 0.050
    # 音符旗：圆心放在主杆顶端正下方 r 处，取弧的上半段。
    # 这样圆弧从主杆顶端（圆的最高点）出发，向右下方垂下来 ——
    # 这才是八分音符的旗，而不是对称扣在杆上（那样像温度计）。
    fr = sk * 0.150
    fcx, fcy = sx, sy_top + fr
    fd = ((x - fcx) ** 2 + (y - fcy) ** 2) ** 0.5
    in_flag = ((abs(fd - fr) <= thick)
               and (x >= fcx - thick * 0.6)
               and (y <= fcy + thick * 0.5))

    if in_stem or in_dot:
        return 1
    if in_flag:
        return 2
    return 0


def _in_trend(x, y, w, h):
    """底部上升折线，代表数据分析。粗线段近似。"""
    pts = [(0.22, 0.845), (0.40, 0.788), (0.56, 0.806), (0.72, 0.735)]
    pts = [(px * w, py * h) for px, py in pts]
    lw = min(w, h) * 0.033
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        if L2 == 0:
            continue
        t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / L2))
        qx, qy = x1 + t * dx, y1 + t * dy
        if ((x - qx) ** 2 + (y - qy) ** 2) ** 0.5 <= lw / 2:
            return True
    ex, ey = pts[-1]
    return ((x - ex) ** 2 + (y - ey) ** 2) ** 0.5 <= lw * 0.95


def draw_png(size, path):
    """最简 PNG 编码器画图标，避免装 Pillow。"""
    W = H = size
    r = size * 0.224
    px = bytearray()
    ss = 2 if size <= 128 else 1    # 小尺寸超采样抗锯齿

    # 小于 64px 时降级：去掉底部折线，把音符放大。
    # 图标设计的常规做法 —— 细节在小尺寸下只会糊成一团。
    simple = size < 64
    # 让小尺寸去掉折线、放大主体；大尺寸也略微放大，别在画布里显得空
    note_scale = 1.32 if simple else 1.14

    for y in range(H):
        px.append(0)                # PNG 每行的 filter byte
        for x in range(W):
            acc_a = acc_r = acc_g = acc_b = 0
            for sy in range(ss):
                for sx in range(ss):
                    fx = x + (sx + 0.5) / ss
                    fy = y + (sy + 0.5) / ss

                    a = _rounded_alpha(fx, fy, W, H, r)
                    if a == 0:
                        continue

                    col = _lerp(BG_TOP, BG_BOT, fy / H)

                    if (not simple) and _in_trend(fx, fy, W, H):
                        col = CYAN_DIM
                    else:
                        part = _note_shape(fx, fy, W, H, note_scale)
                        if part == 1:
                            # 主杆白->青渐变
                            col = _lerp(WHITE, CYAN, (fx / W) * 0.9)
                        elif part == 2:
                            col = PINK

                    acc_a += a
                    acc_r += col[0] * a
                    acc_g += col[1] * a
                    acc_b += col[2] * a

            n = ss * ss
            if acc_a == 0:
                px.extend((0, 0, 0, 0))
            else:
                px.extend((int(acc_r / acc_a), int(acc_g / acc_a),
                           int(acc_b / acc_a), int(acc_a / n)))

    raw = bytes(px)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def make_ico(out, sizes=(16, 32, 48, 64, 128, 256)):
    """Windows .ico。Vista 以后的 ico 可以直接内嵌 PNG 数据。"""
    tmpdir = tempfile.mkdtemp()
    blobs = []
    for s in sizes:
        p = os.path.join(tmpdir, f"{s}.png")
        draw_png(s, p)
        with open(p, "rb") as f:
            blobs.append((s, f.read()))

    header = struct.pack("<HHH", 0, 1, len(blobs))
    offset = 6 + 16 * len(blobs)
    directory, data = b"", b""
    for size, blob in blobs:
        dim = 0 if size >= 256 else size
        directory += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32,
                                 len(blob), offset)
        data += blob
        offset += len(blob)

    with open(out, "wb") as f:
        f.write(header + directory + data)
    print(f"图标已生成 {out}（{len(blobs)} 个尺寸）")


def main():
    # Windows 控制台默认不是 UTF-8，print 中文会 UnicodeEncodeError
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    out = sys.argv[1] if len(sys.argv) > 1 else "icon.icns"

    if out.lower().endswith(".ico"):
        make_ico(out)
        return

    tmp = tempfile.mkdtemp()
    iconset = os.path.join(tmp, "AppIcon.iconset")
    os.makedirs(iconset, exist_ok=True)

    sizes = [(16, "16x16"), (32, "16x16@2x"), (32, "32x32"), (64, "32x32@2x"),
             (128, "128x128"), (256, "128x128@2x"), (256, "256x256"),
             (512, "256x256@2x"), (512, "512x512"), (1024, "512x512@2x")]
    for px, name in sizes:
        draw_png(px, os.path.join(iconset, f"icon_{name}.png"))

    if sys.platform != "darwin":
        print("iconutil 只在 macOS 上有；Windows 请生成 .ico（见 make_ico）")
        return
    subprocess.run(["iconutil", "-c", "icns", iconset, "-o", out], check=True)
    print(f"图标已生成 {out}")


if __name__ == "__main__":
    main()
