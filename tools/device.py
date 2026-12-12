"""设备与控制器配置的唯一来源（ADB 路径、地址、包名、截图方式）。

为什么单独一层
--------------
以前个人 ADB 路径和实例地址
硬编码在 11 个文件里（`server.py`、`ocr_server.py`、`ocr_dump.py`、`gui.py`、`power.py`、
`restart_game.py`、`run_task.py`、`team_race.py`、`uma.py`、`skill_buy.py`、`interface.json`）。
换模拟器端口、换 MuMu 版本时得改 11 处，漏一处就是"莫名其妙连不上"。

**截图方式为什么重要（实测，2026-11-01，720×1280）**
每一帧的耗时几乎全在截图上，识别本身只占几毫秒～几百毫秒。本机实测
`post_screencap()` 的耗时（4 次取最小值）：

| 方式 | 耗时 | 说明 |
|---|---|---|
| `RawByNetcat` | **247 ms** | 设备端原始像素直传，不做 PNG 编码 ← 默认用这个 |
| `RawWithGzip` | 322 ms | 原始像素 + gzip |
| `EncodeToFileAndPull` | 584 ms | 截图存设备文件再 pull，最慢且抖动大 |
| `Encode`（PNG） | 742 ms | 设备端 PNG 编码，CPU 弱时很慢 |
| `MaaAdbScreencapMethodEnum.Default` | 349 ms | 框架默认组合（**不含 RawByNetcat**，见下） |

注意：`Default` 的位掩码是 `-57`（0xFFFFFFC7），只开了
`EncodeToFileAndPull | Encode | RawWithGzip | EmulatorExtras`，**没有 `RawByNetcat(8)`**，
所以"用默认"就等于主动放弃最快的那条路。这是本模块存在的直接原因。

用法
----
    from device import make_controller
    ctrl = make_controller()          # 已连接、已验证能出图，返回 None 表示失败

连接失败返回 None；缺配置或身份冲突抛 DeviceConfigError，不能当成另选设备的理由。
无参旧调用需由操作者先设置 MAA_DEVICE_CONFIG，显式 config/config_path 优先。
"""

from __future__ import annotations

import argparse

from device_config import (DeviceConfig, DeviceConfigError, load_device_config,
                           resolve_manager_address)


def load_runtime_config(*, config=None, config_path=None, overrides=None):
    """显式字段 > 显式配置对象/文件 > 操作者命名的环境配置文件；不发现设备。"""
    if config is not None:
        if not isinstance(config, DeviceConfig) or config_path is not None:
            raise DeviceConfigError("config: require DeviceConfig without config_path")
        values = {"adb_executable": config.adb_executable,
                  "mumu_manager_executable": config.mumu_manager_executable,
                  "instance_index": config.instance_index,
                  "adb_address": config.adb_address}
        if overrides is not None:
            if type(overrides) is not dict:
                raise DeviceConfigError("overrides: expected object")
            values.update(overrides)
        return load_device_config(overrides=values)
    if config_path is None:
        import os
        # 只认操作者显式命名的文件；缺失时让加载器拒绝，不回退个人常量。
        config_path = os.environ.get("MAA_DEVICE_CONFIG")
    return load_device_config(config_path, overrides=overrides)


def add_device_arguments(ap):
    ap.add_argument("--device-config")
    ap.add_argument("--adb-executable", default=argparse.SUPPRESS)
    ap.add_argument("--mumu-manager-executable", default=argparse.SUPPRESS)
    ap.add_argument("--instance-index", type=int, default=argparse.SUPPRESS)
    ap.add_argument("--adb-address", default=argparse.SUPPRESS)


def config_from_args(args, *, config=None):
    fields = ("adb_executable", "mumu_manager_executable", "instance_index", "adb_address")
    overrides = {k: v for k, v in vars(args).items() if k in fields}
    return load_runtime_config(config=config, config_path=args.device_config, overrides=overrides)


class _ConfiguredAdb:
    """旧 device.ADB 的延迟路径适配；导入不读配置、不执行程序。"""
    def __fspath__(self):
        return str(load_runtime_config().adb_executable)

    def __str__(self):
        return self.__fspath__()

    def __repr__(self):
        return "<configured ADB path>"


ADB = _ConfiguredAdb()


def resolve_mumu_address(*, config=None, config_path=None, overrides=None) -> str:
    """仅接受所选实例管理器返回的就绪地址；静态地址只能用作断言。"""
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    import subprocess
    argv = list(cfg.manager_info_args)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=15,
                            shell=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("无法查询指定模拟器实例")
    return resolve_manager_address(cfg, result.stdout, queried_index=int(argv[-1]))


PKG = "com.komoe.umamusumeofficial"        # 赛马娘 繁中服
SCREEN_W, SCREEN_H = 720, 1280             # 竖屏；识别脚本按这个尺寸裁 ROI

# 截图方式：先试最快的**画质正确**的那条，不行再退回框架默认。
#
# ⚠️ 血泪教训（2026-11-01 实测，别重犯）：`RawByNetcat` 是最快的（223–247 ms），
# 但它出来的图**绿色通道是坏的**——同一帧对比（720×1280，取天空/按钮两个点）：
#     adb 正确值        : 天空(R172,G168,B203)  選單按钮(R93,G140,B35)
#     Default / Gzip / Encode : 数值正确（G=168/140），只是通道序是 BGR，翻转即可
#     RawByNetcat       : 天空(R172,**255**,B203)  選單按钮(R93,**255**,B23)
#                         G 满值像素占 10.6%（正常方法只有 2.7%）
# 这个损坏同时毁掉两件事：① MaaFw 的 OCR 输入变脏 ② 模板匹配分数从 1.00 掉到 0.30。
# 当时只用"均值 / 非零像素数"验过，那两项看不出单通道饱和，所以漏了整整半天。
# 现在选 RawWithGzip：322 ms，比 Default（349 ms）快，画质与 Default 逐像素一致。
SCREENCAP_PREFERRED = "RawWithGzip"
SCREENCAP_FALLBACK = "Default"


def _image_sane(img) -> bool:
    """粗筛"像素格式被解释错"的截图。

    RawByNetcat 的故障形态很典型：整条绿色通道被顶到 255（满值像素占 10.6%，
    正常画面只有 2.7%）。真画面里纯 255 的绿色像素不会超过 5%，
    所以这个阈值能把"格式错"和"画面真的很绿"区分开。
    """
    try:
        import numpy as np
        a = np.asarray(img)
        if a.ndim != 3 or a.shape[2] < 3:
            return False
        # 2026-11-01 修正：原来只看"绿通道满值比例 < 5%"，结果把**正常的亮画面**
        # 也判成坏了（竞技场那屏三个通道饱和比例 13%~22%，画面完全正常），
        # 常驻 OCR 服务因此起不来，所有脚本一起罢工。
        # 真正的格式错误特征是"绿通道被单独顶满"，所以要看通道之间的**相对**关系。
        g_sat = float((a[:, :, 1] >= 255).mean())
        r_sat = float((a[:, :, 2] >= 255).mean())
        b_sat = float((a[:, :, 0] >= 255).mean())
        if g_sat <= 0.05:
            return True
        # 绿通道饱和明显高于 R/B（两倍以上）才算格式错；亮画面是所有通道一起高
        return g_sat <= 2.0 * max(r_sat, b_sat) + 0.02
    except Exception:
        return True          # 体检本身失败就不要拦住启动


def screencap_methods(name: str = SCREENCAP_PREFERRED) -> int:
    """把截图方式名字翻成 MaaFramework 要的位掩码。"""
    from maa.define import MaaAdbScreencapMethodEnum as E
    return int(getattr(E, name, E.Default))


def make_controller(timeout_s: float = 30.0, *, config=None, config_path=None, overrides=None):
    """建好并连接控制器，**并且真的截一张图确认能出画面**。

    为什么一定要验证出图：截图方式不支持时，`post_connection()` 照样返回成功，
    到第一次真正截图才失败。不验证的话，症状会跑到几十行之外去排查。
    验证失败就退回框架默认组合再试一次。
    """
    cfg = load_runtime_config(config=config, config_path=config_path, overrides=overrides)
    from maa.controller import AdbController
    from maa.define import MaaAdbInputMethodEnum as I

    try:
        address = resolve_mumu_address(config=cfg)
        import subprocess
        subprocess.run([str(cfg.adb_executable), 'connect', address], capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), shell=False, check=True)
    except DeviceConfigError:
        raise
    except Exception:
        return None
    for name in (SCREENCAP_PREFERRED, SCREENCAP_FALLBACK):
        try:
            ctrl = AdbController(
                adb_path=str(cfg.adb_executable),
                address=address,
                screencap_methods=screencap_methods(name),
                input_methods=int(I.Default),
                config={},
            )
            if not ctrl.post_connection().wait().succeeded:
                continue
            if not ctrl.post_screencap().wait().succeeded:
                continue
            img = getattr(ctrl, "cached_image", None)
            if img is None or getattr(img, "shape", None) is None:
                continue
            if not _image_sane(img):
                continue        # 像素格式解释错（比如 RawByNetcat 的 G 通道爆掉）→ 换下一种
            ctrl._maauma_bound_source = (cfg.instance_index, address)
            return ctrl
        except Exception:
            continue
    return None


def screen_size_ok(width: int, height: int) -> bool:
    """启动断言：分辨率不对就直接拒绝跑，别让模板在错误尺寸上默默失效。

    模板匹配是按像素对齐的，分辨率一变所有模板分数一起掉到 0.3~0.5，
    表现像"模板全废"，很容易被误判成游戏改版。
    """
    return (width, height) == (SCREEN_W, SCREEN_H)


if __name__ == "__main__":
    import time
    c = make_controller()
    if c is None:
        print("❌ 连不上模拟器")
        raise SystemExit(1)
    ts = []
    for _ in range(5):
        s = time.perf_counter()
        c.post_screencap().wait()
        ts.append((time.perf_counter() - s) * 1000)
    ts.sort()
    img = c.cached_image
    print(f"✅ 已连接，截图 min {ts[0]:.1f} ms / 中位 {ts[len(ts)//2]:.1f} ms")
    print(f"   分辨率 {img.shape[1]}×{img.shape[0]}｜分辨率断言 {'通过' if screen_size_ok(img.shape[1], img.shape[0]) else '不通过'}")
