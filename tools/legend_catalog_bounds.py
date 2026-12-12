"""已取证长目录的首尾图像结构；不证明当前账号、时效或执行许可。"""
from hashlib import sha256
from pathlib import Path
from PIL import Image
from legend_catalog_layout import read_legend_card_boxes
from legend_catalog_bottom import read_legend_bottom_structure, verify_legend_bottom_pair
from legend_catalog_overlap import measure_legend_overlap


def read_legend_top_structure(frame):
    with Image.open(frame) as source:
        if source.size != (720,1280):
            raise ValueError("目录顶部尺寸不符")
        image = source.convert("RGB")
        thumb = [y for y in range(482,1025) if max(image.getpixel((699,y))) < 180]
        # 顶部判据不能绑定滑块长度：12-05 同一目录的 29 张真实滚动帧量到 71、72、73 像素三种
        # 长度（full-01…full-29），12-08 当日帧为 71 像素。原来的硬断言 482..553 把长度当常量，
        # 遇到长度不同的真顶部帧会误判成非顶部。这里只要求滑块是连续的一段，位置由轨道露出量证明。
        if not thumb or thumb != list(range(thumb[0],thumb[-1]+1)):
            raise ValueError("目录首帧滑块未位于已取证顶部")
        rail = [y for y in range(554,1025) if image.getpixel((699,y)) == (211,210,217)]
        if not rail or max(rail) != 1009:
            raise ValueError("目录顶部轨道末端不符")
        # 滚动位置为 0 时滑块盖住轨道顶，轨道上方不应露出轨道；12-08 真实帧在滑块上方露出
        # 16 像素轨道（483..498），确实不是在顶部，必须继续拒绝。2 像素余量留给圆角抗锯齿。
        above = [y for y in range(470,thumb[0]) if image.getpixel((699,y)) == (211,210,217)]
        if len(above) > 2:
            raise ValueError("目录首帧滑块未位于已取证顶部")
    layout = read_legend_card_boxes(frame)
    expected = [(r,c,(32+224*c,483+167*r,208,152)) for r in range(3) for c in range(3)]
    actual = [(c["row"],c["column"],tuple(c["box"])) for c in layout["cards"]]
    if actual != expected or layout["bottom_empty_slot"] is not None:
        raise ValueError("顶部前三完整行布局不符")
    return dict(frame=str(Path(frame).resolve()),thumb=[thumb[0],thumb[-1]],layout=layout)


def verify_legend_sequence_bounds(first, last, bottom_first, bottom_second):
    paths = [Path(p).resolve(strict=True) for p in (first,last,bottom_first,bottom_second)]
    if len(set(paths)) != 4:
        raise ValueError("首尾取证必须使用四个不同原帧，稳定帧不能重复引用")
    hashes = {str(p):sha256(p.read_bytes()).hexdigest() for p in paths}
    top = read_legend_top_structure(paths[0])
    read_legend_bottom_structure(paths[1])
    stable = verify_legend_bottom_pair(paths[2],paths[3])
    anchor = measure_legend_overlap(str(paths[1]),str(paths[2]))
    matches = [c for c in anchor["candidates"] if c["worst_mae"] <= 10]
    if ({(c["first_row"],c["second_row"]) for c in matches} != {(0,0),(1,1),(2,2)}
            or any(len(c["cards"]) != (2 if c["first_row"]==2 else 3) for c in matches)):
        raise ValueError("独立底部帧未与原末页全部卡行对齐")
    if any(sha256(Path(p).read_bytes()).hexdigest()!=h for p,h in hashes.items()):
        raise ValueError("首尾帧在读取期间变化")
    return dict(status="captured_bounds_verified",top=dict(frame=top["frame"],thumb=top["thumb"]),
                bottom=stable,anchor=anchor,sha256=hashes,scan_complete=False,
                can_skip=False,can_submit=False)
