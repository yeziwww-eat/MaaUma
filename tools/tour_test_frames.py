"""测试侧的最小真实 PNG 帧夹具（唯一一份，勿再散落造帧代码）。

生产 tour_live_adapters.connection_checkpoint → connection_recovery.return_button →
story_dialogs.identify_dialog 这条链现在会真的 PIL.Image.open 当前帧。旧夹具用
0 字节的 Path.touch() 或 b"synthetic-current-frame" 一类纯文本字节造帧，解码时抛
UnidentifiedImageError（OSError 子类），被 connection_checkpoint 如实包装成
「断线检查帧未核实，不进入业务输入」，于是与断线无关的用例也整批压红。

这里只产出真正能解码的最小 PNG，不在夹具里塞真实大图。这些用例的 OCR 都是
Mock 或旁路（按路径、按序位取块），帧的像素内容不参与判定，故默认 1×1 即可：
identify_dialog 见 shape != (1280, 720, 3) 会如实返回 "unknown"，正是「本帧确非
連線錯誤弹窗」的既有预期，断言语义不变。
"""
from pathlib import Path

# 1×1 RGB 真实 PNG（69 字节，Pillow 生成后固化，夹具侧不依赖 Pillow）。
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\x90\xd30\x02"
    b"\x00\x00\xe0\x00y\xa6\xb0\xe3E\x00\x00\x00\x00IEND\xaeB`\x82"
)


def write_png(path, png=PNG_1X1):
    """把真实 PNG 字节写到 path，返回 True（可直接当 nav.shot 的返回值）。"""
    Path(path).write_bytes(png)
    return True
