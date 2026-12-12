"""从截图裁剪模板图片，并生成放大预览图便于人工核对。

用法:
  python tools/crop.py --shot _shots/02_now.png --out MaaUma/assets/resource/image \
      --crop home_badge=10,25,120,95 --crop btn_menu=612,50,100,40 --preview _debug/crops.png
"""

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]


def parse_box(spec: str) -> tuple[str, tuple[int, int, int, int]]:
    name, _, box = spec.partition("=")
    x, y, w, h = (int(v) for v in box.split(","))
    return name, (x, y, w, h)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shot", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--crop", action="append", default=[], help="name=x,y,w,h")
    ap.add_argument("--preview", default="_debug/crops.png")
    ap.add_argument("--scale", type=int, default=2)
    args = ap.parse_args()

    shot_path = ROOT / args.shot if not Path(args.shot).is_absolute() else Path(args.shot)
    out_dir = ROOT / args.out if not Path(args.out).is_absolute() else Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    img = Image.open(shot_path).convert("RGB")
    print(f"shot: {shot_path} {img.size}")

    crops: list[tuple[str, Image.Image]] = []
    for spec in args.crop:
        name, (x, y, w, h) = parse_box(spec)
        x2, y2 = min(x + w, img.width), min(y + h, img.height)
        if x >= img.width or y >= img.height or x2 <= x or y2 <= y:
            print(f"!! skip {name}: box 越界 {x},{y},{w},{h}")
            continue
        if (x2, y2) != (x + w, y + h):
            print(f"   note {name}: 裁剪到边界 {x2 - x}x{y2 - y}")
        c = img.crop((x, y, x + w, y + h))
        p = out_dir / f"{name}.png"
        c.save(p)
        print(f"saved {name}: {p.name} {c.size}")
        crops.append((f"{name} [{x},{y},{w},{h}]", c))

    if args.preview and crops:
        scale = args.scale
        pad, label_h = 8, 18
        width = max(c.width for _, c in crops) * scale + pad * 2
        height = sum(c.height * scale + label_h + pad for _, c in crops) + pad
        canvas = Image.new("RGB", (width, height), (40, 40, 40))
        draw = ImageDraw.Draw(canvas)
        y = pad
        for label, c in crops:
            draw.text((pad, y), label, fill=(120, 255, 120))
            y += label_h
            big = c.resize((c.width * scale, c.height * scale), Image.NEAREST)
            canvas.paste(big, (pad, y))
            y += big.height + pad
        prev = ROOT / args.preview if not Path(args.preview).is_absolute() else Path(args.preview)
        prev.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(prev)
        print(f"preview: {prev}")


if __name__ == "__main__":
    main()
