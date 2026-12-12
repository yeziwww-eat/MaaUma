"""在截图上叠加坐标网格，便于精确读取模板坐标。

用法: python tools/grid.py _shots/02_now.png --step 50 --out _debug/grid.png
"""

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = ROOT


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("shot")
    ap.add_argument("--step", type=int, default=50)
    ap.add_argument("--out", default="_debug/grid.png")
    args = ap.parse_args()

    src = ROOT / args.shot if not Path(args.shot).is_absolute() else Path(args.shot)
    img = Image.open(src).convert("RGB")
    # 放大 1.5 倍画网格，字更清楚
    scale = 1.5
    img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    draw = ImageDraw.Draw(img)

    step = args.step * scale
    for i in range(0, img.width, int(step)):
        strong = int(i / scale) % (args.step * 2) == 0
        draw.line([(i, 0), (i, img.height)], fill=(255, 0, 0) if strong else (255, 120, 120), width=2 if strong else 1)
        draw.text((i + 2, 2), str(int(i / scale)), fill=(255, 255, 0))
        draw.text((i + 2, img.height - 14), str(int(i / scale)), fill=(255, 255, 0))
    for j in range(0, img.height, int(step)):
        strong = int(j / scale) % (args.step * 2) == 0
        draw.line([(0, j), (img.width, j)], fill=(0, 128, 255) if strong else (140, 200, 255), width=2 if strong else 1)
        draw.text((2, j + 1), str(int(j / scale)), fill=(0, 255, 255))
        draw.text((img.width - 34, j + 1), str(int(j / scale)), fill=(0, 255, 255))

    out = ROOT / args.out if not Path(args.out).is_absolute() else Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    print("grid:", out, img.size)


if __name__ == "__main__":
    main()
