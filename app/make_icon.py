#!/usr/bin/env python3
"""生成 .icns 图标 —— 纯 Python，不依赖 Pillow。

画一个深色圆角方块 + 抖音风格的音符/播放三角。
用 Tk 的 PhotoImage 做位图，再调 iconutil 转 icns。
"""

import os
import subprocess
import sys
import tempfile


def draw_png(size, path):
    """用一个最简 PNG 编码器画图标，避免装 Pillow。"""
    import struct
    import zlib

    W = H = size
    # RGBA 像素
    px = bytearray()
    r_out = size * 0.22        # 圆角半径
    for y in range(H):
        px.append(0)  # PNG 每行的 filter byte
        for x in range(W):
            # 圆角矩形遮罩
            dx = min(x, W - 1 - x)
            dy = min(y, H - 1 - y)
            inside = True
            if dx < r_out and dy < r_out:
                cx, cy = r_out, r_out
                if dx < r_out and dy < r_out:
                    d = ((r_out - dx) ** 2 + (r_out - dy) ** 2) ** 0.5
                    inside = d <= r_out
            # 背景渐变：左上偏蓝，右下偏紫
            t = (x + y) / (2 * W)
            r = int(30 + 40 * t)
            g = int(90 + 30 * t)
            b = int(200 + 40 * t)

            # 中间画一个播放三角
            cx, cy = W / 2, H / 2
            tri_w, tri_h = W * 0.26, H * 0.32
            lx = cx - tri_w / 2 + W * 0.02
            tx0, tx1 = lx, lx + tri_w
            if tx0 <= x <= tx1:
                frac = (x - tx0) / max(1e-6, (tx1 - tx0))
                half = tri_h * (1 - frac) / 2
                if abs(y - cy) <= half:
                    r = g = b = 245

            if not inside:
                px.extend((0, 0, 0, 0))
            else:
                px.extend((r, g, b, 255))

    raw = bytes(px)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def make_ico(out, sizes=(16, 32, 48, 64, 128, 256)):
    """生成 Windows .ico。Vista 以后的 ico 可以直接内嵌 PNG 数据，
    省去 BMP + AND mask 那套老格式。"""
    import struct
    import tempfile as _tmp

    tmpdir = _tmp.mkdtemp()
    blobs = []
    for s in sizes:
        path = os.path.join(tmpdir, f"{s}.png")
        draw_png(s, path)
        with open(path, "rb") as f:
            blobs.append((s, f.read()))

    header = struct.pack("<HHH", 0, 1, len(blobs))   # reserved, type=1(icon), count
    offset = 6 + 16 * len(blobs)
    directory, data = b"", b""
    for size, blob in blobs:
        # 宽高字节：256 用 0 表示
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
