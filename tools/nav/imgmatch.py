"""模板匹配（TM_CCOEFF_NORMED）的零依赖实现，只给离线打分用。

为什么自己实现
--------------
生产环境用的是 MaaFramework 的 `TemplateMatch`（内部就是 OpenCV
`TM_CCOEFF_NORMED`）。但 `py_libs/` 里没有 cv2，而我们又必须在**不启动模拟器**
的情况下给每张模板打分（TP/FP/margin），否则"这个锚点够不够独特"只能靠猜。

所以这里用 numpy 的 FFT 实现同一个公式，并在 `selfcheck.py` 里用
「已知偏移的合成图」验证它自己是对的。

数学形式（OpenCV 文档里的 TM_CCOEFF_NORMED）
--------------------------------------------
对每个可能位置 (x, y)：

    R(x,y) = Σ [ T'(x',y') · I'(x+x', y+y') ] / sqrt( Σ T'² · Σ I'² )

其中 T' = T - mean(T)，I' 是该位置窗口减去它自己的均值。
分母让结果对亮度/对比度变化免疫（这正是它比 TM_SQDIFF 稳定的原因）。

实现要点
--------
- 分子用 FFT 做互相关：一次变换搞定所有位置，720p × 100×50 模板约 20 ms。
- 分母里的「窗口平方和」用积分图（cumsum）算，O(1) 每窗口。
- 全程 float32，避免 float64 在 720p 上多一倍内存。

**灰度**：这里统一转灰度再匹配（3 通道会慢 3 倍，而我们量的是"这个 UI 元素在不在"，
颜色差异交给 ColorMatch 那条独立的路）。生产环境的 MaaFw 默认按彩色匹配，
所以本文件算出的分数与线上会有零点几的偏差 —— 只看"够不够独特"这个相对结论，够用。
"""

from __future__ import annotations

import weakref

import numpy as np


def to_gray(img: np.ndarray) -> np.ndarray:
    """BGR/RGB/灰度 → float32 灰度。"""
    a = np.asarray(img)
    if a.ndim == 2:
        return a.astype(np.float32)
    if a.shape[2] == 4:
        a = a[:, :, :3]
    # 0.114B + 0.587G + 0.299R（BGR 顺序）；系数对匹配影响很小，取标准值
    return (a[:, :, 0] * 0.114 + a[:, :, 1] * 0.587 + a[:, :, 2] * 0.299).astype(np.float32)


def _window_sum(a: np.ndarray, h: int, w: int) -> np.ndarray:
    """每个 h×w 窗口的和（积分图，O(1)/窗口）。返回形状 (H-h+1, W-w+1)。"""
    ii = np.zeros((a.shape[0] + 1, a.shape[1] + 1), dtype=np.float64)
    ii[1:, 1:] = a.cumsum(0, dtype=np.float64).cumsum(1, dtype=np.float64)
    return ii[h:, w:] - ii[:-h, w:] - ii[h:, :-w] + ii[:-h, :-w]


def _xcorr_valid(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """互相关（不是卷积）的 valid 区域：out[y,x] = Σ a[y+dy, x+dx]·b[dy,dx]。

    推导：corr(a,b) = conv(a, flip(b))，而 conv 的下标是"右下角对齐"，
    所以 valid 区间要从 (h-1, w-1) 开始切 —— 切错一格就会既定位错、分数还能 >1
    （第一版就踩了这个坑，用合成图测出来 score=3.03 才暴露）。
    """
    h, w = a.shape[0] - b.shape[0] + 1, a.shape[1] - b.shape[1] + 1
    if h <= 0 or w <= 0:
        return np.empty((0, 0), dtype=np.float64)
    bh, bw = b.shape
    s = (a.shape[0] + bh - 1, a.shape[1] + bw - 1)
    A = np.fft.rfft2(a, s)
    B = np.fft.rfft2(np.flipud(np.fliplr(b)), s)     # 翻转 → 卷积变互相关
    full = np.fft.irfft2(A * B, s)
    return full[bh - 1:bh - 1 + h, bw - 1:bw - 1 + w]


def match_ncc(image: np.ndarray, tpl: np.ndarray) -> tuple[float, int, int]:
    """在 image 里找 tpl 的最佳位置，返回 (score, x, y)。score ∈ [-1, 1]，越大越像。"""
    return _ncc_from_gray(to_gray(image), tpl)


def _ncc_from_gray(img: np.ndarray, tpl: np.ndarray) -> tuple[float, int, int]:
    """同上，但灰度图已由调用方给出（match_in_roi 走 ROI 缓存，不重复转换）。"""
    t = to_gray(tpl)
    H, W = img.shape
    h, w = t.shape
    if h > H or w > W:
        return -1.0, -1, -1

    n = float(h * w)
    t_mean = float(t.mean())
    tp = (t - t_mean).astype(np.float64)
    sum_tp2 = float((tp * tp).sum())
    if sum_tp2 <= 1e-9:                     # 纯色模板没有判别力，直接判 0 分
        return 0.0, -1, -1

    # img 已是 float32：rfft2 自己提升到 complex，不必先造一张 float64 副本。
    num = _xcorr_valid(img, tp)

    win_sum = _window_sum(img, h, w)
    win_sq = _window_sum(img * img, h, w)
    var = win_sq - (win_sum * win_sum) / n
    # 纯色/极低方差窗口（大片天空、纯色弹窗底）会让分母趋 0 —— 光"夹住分母"不够，
    # 会算出 372 这种荒谬分数（2026-11-01 实测：factor/arena_loading 两张图炸到 372），
    # 而 identify() 是"最高分超过阈值就认"，等于把完全无关的屏判成命中。
    # 正确做法：把低方差位置直接判 0 分，并保证结果落在 [-1, 1]。
    tiny = var <= 1.0                          # 灰度方差 ≤1 ≈ 肉眼纯色
    var = np.where(tiny, 1.0, var)
    den = np.sqrt(sum_tp2 * var)

    r = num / den
    r[tiny] = 0.0
    np.clip(r, -1.0, 1.0, out=r)
    idx = int(np.argmax(r))
    y, x = divmod(idx, r.shape[1])
    return float(r[y, x]), int(x), int(y)


# 灰度 ROI 缓存：同一帧的同一 ROI 只转一次。identify() 会把 27 个锚点都拿同一帧
# 去打分，逐锚点重做 to_gray(sub) 是每次调用都重复的纯转换（ROI 合计约占全帧 23%）。
# 键用 id(image)：数组不可哈希；再挂一个 weakref 做身份核对 —— 帧被回收后地址可能被
# 新数组复用，弱引用一旦失效就必然 miss，所以不会拿上一帧的灰图算出静默的错分。
_roi_gray: dict[tuple, tuple[weakref.ref, np.ndarray]] = {}
_ROI_GRAY_LIMIT = 512


def _roi_gray_of(image: np.ndarray, roi: tuple[int, int, int, int]) -> np.ndarray:
    key = (id(image), roi)
    hit = _roi_gray.get(key)
    if hit is not None and hit[0]() is image:
        return hit[1]
    x, y, w, h = roi
    gray = to_gray(image[y:y + h, x:x + w])
    if len(_roi_gray) >= _ROI_GRAY_LIMIT:
        _roi_gray.clear()
    _roi_gray[key] = (weakref.ref(image), gray)
    return gray


def match_in_roi(image: np.ndarray, tpl: np.ndarray, roi) -> tuple[float, int, int]:
    """只在 roi=[x,y,w,h] 里找，返回的坐标是**整图绝对坐标**。

    生产上 ROI 是必须的：同一张模板全屏匹配会把"长得像的别处 UI"也算进来
    （实测通用关闭按钮在 3 张不同屏上都能到 0.91+），框了 ROI 才降到 0.00。
    """
    x, y, w, h = roi
    H, W = image.shape[:2]
    x2, y2 = min(W, x + w), min(H, y + h)
    x, y = max(0, x), max(0, y)
    if x2 <= x or y2 <= y:
        return -1.0, -1, -1
    score, mx, my = _ncc_from_gray(_roi_gray_of(image, (x, y, x2 - x, y2 - y)), tpl)
    if mx < 0:
        return score, -1, -1
    return score, x + mx, y + my
