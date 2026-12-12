"""目录页「同一位置」的结构化判据：测位移，不靠颜色阈值裁剪。

正式 `Page.stationary` 原判据是「滚动条相等 ∧ 视口逐像素相等」。field11 尾端的
实测显示，同一滚动位置的两张原帧在**没有派发任何输入**的时间窗内仍有 ≤5 的双向
残差，且残差量与时间间隙无关（49 对同现场零输入帧对里 49 对逐像素相同，间隔
<1 s 的最大差为 0；047/048 相隔 5.84 s 差 ≤5）。把它当成「位移」会让尾端永远
无法用双帧证明——field17 的两张顶部（003→005）与两张尾部（045→047）正是如此：
滚动条与余额都相等，`viewport_sha256` 却各自不同。

本模块把「同一位置」换成**可测的几何量**，全部在完整视口上做
（484..1012 × 35..685，不裁剪任何一条目录行，也不裁掉 y<505 的上半区）：

1. `thumb` 完全相等（滚动条整数位置：内容偏移的像素级证据）。
2. `balance` 完全相等（四叶草余额）。
3. 幅值兜底 `AMPLITUDE=8`：任何真实商品/价格/上限变化在字形处都 ≥100
   （合成负样本实测 204/233/251），8 只是「没有换货」的必要条件，不是主判据。
4. **整像素位移排除**：按 s∈[-2,2] 逐像素滚动比对，s=0 的平均绝对误差必须
   ≤`ZERO_ERROR=1.0`，其余 s 的误差必须 ≥max(`RIVAL_FLOOR=2.0`, 3×s0)。
   实测：同位置 0.0077/0.0151，s=±1 时 6.0/6.57；真实翻页 36.9；真实 1px 位移 ≥6。
5. **亚像素位移上界** `SUBPIXEL=0.05 px`：用带符号残差对帧自身梯度做最小二乘，
   解出 (dy,dx)。实测最坏抖动 0.0121（48 个独立分块 dy 标准差 0.005），
   而实测真实的减速滑动是 0.073~0.728 px。0.05 比最坏抖动高 4 倍、比最小真实
   位移 0.073 低 1.5 倍，且是实测行锚距 134.3px 的 1/2686。
   （判据只回答「位置是否相同」；内容是否相同由 catalog_rows 的逐行字段判。）

刻意不做的事：
- 不看 `r2`（抖动幅度小到量化噪声占优时 r2 天然偏低，用它当判据会误拒）；
- 不比较两帧的 `viewport_sha256`：那是**单帧**像素指纹，跨帧相等只说明像素级
  完全相同；本模块的跨帧结论由上面的测量给出，两帧的哈希各记各的，并在
  `proof()` 里显式写出 `viewport_sha256_equal`，不许被读成相等；
- 不延长任何时限：本模块不引用 `FRAME_AGE`/`FIELD_WINDOW`/`MAX_SCROLL`。
"""
from hashlib import sha256

import numpy as np

VIEW_TOP, VIEW_BOTTOM, VIEW_LEFT, VIEW_RIGHT = 484, 1012, 35, 685
AMPLITUDE = 8
ZERO_ERROR = 1.0
RIVAL_FLOOR = 2.0
RIVAL_RATIO = 3.0
SUBPIXEL = 0.05
SHIFT_RANGE = 2
GATE = ("same_position: thumb==, balance==, amplitude<=8, s0<=1.0, "
        "rival>=max(2.0,3*s0), |dy|,|dx|<=0.05")
THRESHOLDS = dict(amplitude=AMPLITUDE, zero_error=ZERO_ERROR, rival_floor=RIVAL_FLOOR,
                  rival_ratio=RIVAL_RATIO, subpixel=SUBPIXEL, shift_range=SHIFT_RANGE,
                  window=[VIEW_TOP, VIEW_BOTTOM, VIEW_LEFT, VIEW_RIGHT])


def viewport(rgba):
    return rgba[VIEW_TOP:VIEW_BOTTOM, VIEW_LEFT:VIEW_RIGHT]


def viewport_sha(rgba):
    """单帧视口的像素指纹；只用于同一帧的自校验，不跨帧比较。"""
    return sha256(viewport(rgba).tobytes()).hexdigest()


def shift_error(a, b, shift):
    """Average |a - b| when content of b is taken to sit `shift` px lower."""
    if shift >= 0:
        first, second = a[: a.shape[0] - shift], b[shift:]
    else:
        first, second = a[-shift:], b[: b.shape[0] + shift]
    return float(np.abs(first.astype(np.int16) - second.astype(np.int16)).mean())


def subpixel_offset(a, b):
    """Least squares (dy, dx) of the signed residual against the frame's gradients."""
    first = a.astype(np.float64)
    residual = b.astype(np.float64) - first
    gy = np.zeros_like(first[:, :, 0])
    gx = np.zeros_like(first[:, :, 0])
    gy[1:-1] = (first[2:, :, 0] - first[:-2, :, 0]) / 2.0
    gx[:, 1:-1] = (first[:, 2:, 0] - first[:, :-2, 0]) / 2.0
    mask = (np.abs(gy) > 3) | (np.abs(gx) > 3)
    if int(mask.sum()) < 500:
        return None, None, int(mask.sum())
    design = np.stack([gy[mask], gx[mask]], axis=1)
    coefficient, *_ = np.linalg.lstsq(design, residual[:, :, 0][mask], rcond=None)
    return round(float(-coefficient[0]), 5), round(float(-coefficient[1]), 5), int(mask.sum())


def measure(before_rgba, after_rgba):
    """All measured quantities of one same-position claim, over the whole viewport."""
    first, second = viewport(before_rgba), viewport(after_rgba)
    amplitude = int(np.abs(first.astype(np.int16) - second.astype(np.int16)).max())
    errors = {str(shift): round(shift_error(first, second, shift), 4)
              for shift in range(-SHIFT_RANGE, SHIFT_RANGE + 1)}
    dy, dx, pixels = subpixel_offset(first, second)
    rival = min(float(value) for key, value in errors.items() if key != "0")
    checks = {
        "amplitude": amplitude <= AMPLITUDE,
        "aligned_at_zero": errors["0"] <= ZERO_ERROR,
        "no_whole_pixel_displacement": rival >= max(RIVAL_FLOOR, errors["0"] * RIVAL_RATIO),
        "subpixel_bounded": dy is not None and abs(dy) <= SUBPIXEL and abs(dx) <= SUBPIXEL,
    }
    # 逐像素相同的两帧不可能互相错位：这是旧判据「视口逐像素相等」的充分条件。
    # 保留它，否则常色或无梯度视口会被位移测量判成「测不出」而误拒。
    identical = amplitude == 0
    return {"amplitude": amplitude, "shift_error": errors, "rival_error": round(rival, 4),
            "dy": dy, "dx": dx, "gradient_pixels": pixels, "identical": identical,
            "checks": checks, "same": identical or all(checks.values())}


def same_position(before, after):
    """Same catalog position: exact scrollbar, exact balance, measured geometry."""
    if before.thumb != after.thumb or before.balance != after.balance:
        return False
    return measure(before.rgba, after.rgba)["same"]


def proof(before, after):
    """Evidence record: each frame keeps its own exact hash, the claim is measured."""
    measured = measure(before.rgba, after.rgba)
    before_record, after_record = before.record(), after.record()
    return {"before": before_record, "after": after_record,
            "thumb_equal": before.thumb == after.thumb,
            "balance_equal": before.balance == after.balance,
            "viewport_sha256_equal":
                before_record["viewport_sha256"] == after_record["viewport_sha256"],
            **measured, "gate": GATE}


def recheck(record, before_rgba, after_rgba):
    """Re-derive the cross-frame claim from the two original PNGs plus the record."""
    if type(record) is not dict:
        return False
    measured = measure(before_rgba, after_rgba)
    before_hash, after_hash = viewport_sha(before_rgba), viewport_sha(after_rgba)
    return (record.get("thumb_equal") is True and record.get("balance_equal") is True
            and record["before"]["viewport_sha256"] == before_hash
            and record["after"]["viewport_sha256"] == after_hash
            and record.get("viewport_sha256_equal") is (before_hash == after_hash)
            and record.get("same") is True and measured["same"] is True
            and record.get("amplitude") == measured["amplitude"]
            and record.get("shift_error") == measured["shift_error"]
            and record.get("dy") == measured["dy"]
            and record.get("dx") == measured["dx"])
