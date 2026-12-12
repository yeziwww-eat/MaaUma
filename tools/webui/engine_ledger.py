"""引擎资源账本：加载/保存/推进、领取与消耗、校准、屏读同步、开机锚定与字段回填。"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import _shared

_s = _shared.SRV





class _EngineLedger:
    # -- 资源账本：TP/RP 按固定恢复速率内部推算，不读屏 --
    LEDGER_FILE = (_s.ROOT / "_debug/resource_ledger.json")
    TP_MAX = 100
    RP_MAX = 5
    TP_INTERVAL = 10 * 60      # 每点 TP 恢复秒数（10 分钟）
    RP_INTERVAL = 2 * 60 * 60  # 每点 RP 恢复秒数（2 小时）

    def _ledger_load(self) -> dict:
        """读取账本；没有则按「不可信基线」初始化。

        /api/state 每 2 秒来一次，回回 read_text+json.loads 是白烧 IO 和 CPU：
        这里按 (mtime_ns, size) 缓存解析结果，任何写操作必须 _ledger_invalidate()。
        返回浅拷贝，调用方（_ledger_advance / ledger_add…）照旧原地改不会污染缓存。
        """
        try:
            info = self.LEDGER_FILE.stat()
        except OSError:
            info = None
        key = None if info is None else (info.st_mtime_ns, info.st_size)
        if self._ledger_cache is not None and self._ledger_cache[0] == key:
            return dict(self._ledger_cache[1])
        data = None
        if info is not None:
            try:
                data = json.loads(self.LEDGER_FILE.read_text(encoding="utf-8"))
            except Exception:
                data = None
        if not isinstance(data, dict) or "tp" not in data or "rp" not in data:
            # 账本读坏/丢失时**不能**当作满资源：那等于凭空多出 TP/RP，
            # 调度器会以为可以随便花。改成 0/0 + 标记，让「资源不够」直接生效，
            # 界面提示用户去校准一次即可恢复。
            bak = self.LEDGER_FILE.with_suffix(".json.bak")
            try:
                if bak.exists():                       # 试着从备份救回来
                    data = json.loads(bak.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and "tp" in data and "rp" in data:
                        self._ledger_cache = (key, dict(data))
                        return data
            except Exception as exc:
                if not getattr(self, "_warned_ledger_bak_rescue", False):
                    self._warned_ledger_bak_rescue = True
                    getattr(self, "emit_log", print)(
                        f"⚠️ 账本备份也救不回来（{bak}），本次按未校准 0/0 起算，"
                        f"请在界面上校准一次：{type(exc).__name__}: {exc}")
            data = {
                "tp": 0, "rp": 0,
                "at": time.time(),
                "tp_interval": self.TP_INTERVAL,
                "rp_interval": self.RP_INTERVAL,
                "uncalibrated": True,
            }
        self._ledger_cache = (key, dict(data))
        return data

    def _ledger_invalidate(self) -> None:
        """写操作后必须显式失效：同一 tick 内重写可能 mtime_ns/size 都不变，光靠 mtime 会读回旧值。"""
        self._ledger_cache = None

    def _ledger_save(self, data: dict) -> None:
        """原子写：先写临时文件再 replace。

        以前是 write_text 直写，`taskkill /F` 或断电会留下半截 JSON，
        下次启动读不出来 —— 再叠加「读坏就重置为满资源」就成了「凭空变满」。
        """
        try:
            self.LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
            bak = self.LEDGER_FILE.with_suffix(".json.bak")
            if self.LEDGER_FILE.exists():
                try:
                    previous = self.LEDGER_FILE.read_bytes()
                    parsed = json.loads(previous.decode("utf-8"))
                    if isinstance(parsed, dict) and "tp" in parsed and "rp" in parsed:
                        backup_tmp = self.LEDGER_FILE.with_suffix(".json.bak.tmp")
                        backup_tmp.write_bytes(previous)
                        os.replace(backup_tmp, bak)
                except Exception as exc:
                    if not getattr(self, "_warned_ledger_bak_write", False):
                        self._warned_ledger_bak_write = True
                        getattr(self, "emit_log", print)(
                            f"⚠️ 账本备份没写成（主账本照常写，坏一次就没有退路）："
                            f"{bak}｜{type(exc).__name__}: {exc}")
            tmp = self.LEDGER_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.LEDGER_FILE)
            self._ledger_invalidate()          # 落盘成功才失效；失败时文件没变，缓存仍然正确
        except Exception as exc:
            raise RuntimeError("资源账本持久化失败") from exc

    def _ledger_advance(self, data: dict) -> dict:
        """按时间流逝回补 TP/RP（各自封顶）。

        关键：TP 和 RP 的间隔不同（10 分钟 / 2 小时），必须各记各的锚点
        `tp_at` / `rp_at`，并且锚点只前进「已经换成整点的部分」。
        以前共用一个 `at = now`，而 /api/state 每 2 秒读一次，
        每次都把零头抹掉 —— 结果 TP/RP 永远涨不上去。
        """
        now = time.time()
        if data.get("uncalibrated"):
            # Do not manufacture resources over time from an unknown baseline.
            return data
        base = float(data.get("at") or now)
        # 恢复间隔以【设置页】为准：以前只读账本文件里的 tp_interval，
        # 用户在设置里把「TP 恢复间隔」改成 8 分钟，账本还是按 10 分钟算，
        # 表现就是「改了设置没反应、排期总是对不上」。
        try:
            _st = _s.SCHED.settings
            _tp_iv = max(60.0, float(_st.get("tp_recover_minutes") or 10) * 60.0)
            _rp_iv = max(60.0, float(_st.get("rp_recover_minutes") or 120) * 60.0)
        except Exception:
            _tp_iv, _rp_iv = float(self.TP_INTERVAL), float(self.RP_INTERVAL)
        data["tp_interval"] = _tp_iv
        data["rp_interval"] = _rp_iv
        for key, mx, iv_key, iv_default in (
            ("tp", self.TP_MAX, "tp_interval", _tp_iv),
            ("rp", self.RP_MAX, "rp_interval", _rp_iv),
        ):
            at = float(data.get(f"{key}_at") or base)
            if at > now:                       # 时钟回拨：锚点不能在未来
                at = now
            interval = max(1.0, float(data.get(iv_key) or iv_default))
            cur = int(data.get(key) or 0)
            if cur >= mx:
                data[key] = mx
                data[f"{key}_at"] = now
                continue
            gained = int((now - at) // interval)
            if gained > 0:
                data[key] = min(mx, cur + gained)
                at = at + gained * interval   # 只推进整周期，零头留到下次
            else:
                data[key] = cur
            data[f"{key}_at"] = at
        data["at"] = now                       # 兼容字段（仅展示）
        return data

    def ledger(self) -> dict:
        """返回账本快照（含推算后的当前值与下一点恢复时间）。"""
        with self.ledger_lock:
            return self._ledger_locked()

    def _ledger_locked(self) -> dict:
        data = self._ledger_advance(self._ledger_load())
        # /api/state 每 2 秒读一次账本；只有数值真的变了才落盘，
        # 否则等于每 2 秒写一次文件（还会跟写操作抢 IO）
        sig = (data.get("tp"), data.get("rp"),
               round(float(data.get("tp_at") or 0)), round(float(data.get("rp_at") or 0)),
               bool(data.get("uncalibrated")), data.get("tp_interval"), data.get("rp_interval"))
        if sig != getattr(self, "_ledger_sig", None):
            self._ledger_save(data)
            self._ledger_sig = sig
        now = time.time()
        out = {"tp": int(data["tp"]), "rp": int(data["rp"]),
               "uncalibrated": bool(data.get("uncalibrated")),
               "tp_next_in": None, "rp_next_in": None,
               "tp_max": self.TP_MAX, "rp_max": self.RP_MAX,
               "at": time.strftime("%H:%M:%S")}
        for key, mx, next_key, iv_key, iv_default in (
            ("tp", self.TP_MAX, "tp_next_at", "tp_interval", self.TP_INTERVAL),
            ("rp", self.RP_MAX, "rp_next_at", "rp_interval", self.RP_INTERVAL),
        ):
            cur = out[key]
            if out["uncalibrated"] or cur >= mx:
                out[next_key] = None
                continue
            interval = float(data.get(iv_key) or iv_default)
            # Each resource has its own recovery anchor; data['at'] is merely
            # refreshed on reads and would make the countdown perpetually reset.
            nxt = float(data.get(f"{key}_at") or now) + interval
            if nxt < now:
                nxt = now + interval
            out[next_key] = time.strftime("%H:%M:%S", time.localtime(nxt))
            out[f"{key}_next_in"] = max(0, int(nxt - now + 0.999))
        return out

    def ledger_add(self, tp: int = 0, rp: int = 0, why: str = "") -> dict:
        """补充资源后记账（用道具/宝石补上来的点数）。

        为什么单独一个方法而不是 `ledger_consume(tp=-15)`：负消耗的日志会打成
        「TP --15」，出问题查日志时会被误读成"又扣了一次"。
        """
        with self.ledger_lock:
            data = self._ledger_advance(self._ledger_load())
            if tp:
                data["tp"] = min(int(self.TP_MAX), int(data["tp"]) + int(tp))
            if rp:
                data["rp"] = min(int(self.RP_MAX), int(data["rp"]) + int(rp))
            data["at"] = time.time()
            self._ledger_save(data)
            snap = self._ledger_locked()
            parts = []
            if tp:
                parts.append(f"TP +{tp}")
            if rp:
                parts.append(f"RP +{rp}")
            _s.emit("log", text=f"📒 补充 {' '.join(parts)}" + (f"（{why}）" if why else ""))
            return snap

    def ledger_consume(self, tp: int = 0, rp: int = 0, why: str = "") -> dict:
        """消耗资源后立刻记账（先回补再扣减）。"""
        with self.ledger_lock:
            return self._ledger_consume_locked(tp=tp, rp=rp, why=why)

    def _ledger_consume_locked(self, tp: int = 0, rp: int = 0, why: str = "") -> dict:
        data = self._ledger_advance(self._ledger_load())
        if tp:
            data["tp"] = max(0, int(data["tp"]) - int(tp))
        if rp:
            data["rp"] = max(0, int(data["rp"]) - int(rp))
        data["at"] = time.time()
        self._ledger_save(data)
        snap = self._ledger_locked()
        if tp or rp:
            parts = []
            if tp:
                parts.append(f"TP -{tp}")
            if rp:
                parts.append(f"RP -{rp}")
            _s.emit("log", text=f"📒 记账 {' '.join(parts)}"
                             f"（剩余 TP {snap['tp']}/{self.TP_MAX}、RP {snap['rp']}/{self.RP_MAX}）"
                             + (f" · {why}" if why else ""))
        return snap

    def ledger_calibrate(self, tp=None, rp=None, *, preserve_progress=False) -> dict:
        """手工校准默认重置计时；自动读屏余额相符时可保留可信恢复锚点。"""
        with self.ledger_lock:
            now = time.time()
            data = self._ledger_advance(self._ledger_load())
            if data.get("uncalibrated"):
                # Advance already calibrated halves while waiting for the other
                # OCR result; the unknown half remains unavailable.
                for key, mx, interval in (("tp", self.TP_MAX, self.TP_INTERVAL),
                                          ("rp", self.RP_MAX, self.RP_INTERVAL)):
                    if data.get(f"{key}_calibrated"):
                        # The recovery interval may have changed while this
                        # resource was untrusted; retain the last observed lower
                        # bound and restart its timer instead of guessing gains.
                        data[f"{key}_at"] = now
            for key, value, maximum in (('tp', tp, self.TP_MAX), ('rp', rp, self.RP_MAX)):
                if value is None:
                    continue
                observed = max(0, min(maximum, int(value)))
                anchor = data.get(f'{key}_at')
                keep = (preserve_progress is True and not data.get('uncalibrated')
                        and data.get(key) == observed and observed < maximum
                        and type(anchor) in (int, float) and 0 < anchor <= now)
                data[key] = observed
                if not keep:
                    data[f'{key}_at'] = now
            if data.get("uncalibrated"):
                if tp is not None:
                    data["tp_calibrated"] = True
                if rp is not None:
                    data["rp_calibrated"] = True
                if data.get("tp_calibrated") and data.get("rp_calibrated"):
                    data.pop("uncalibrated", None)
                    data.pop("tp_calibrated", None)
                    data.pop("rp_calibrated", None)
            data["at"] = now
            self._ledger_save(data)
            snap = self._ledger_locked()
        _s.emit("log", text=f"📒 已校准资源：TP {snap['tp']}/{self.TP_MAX}、RP {snap['rp']}/{self.RP_MAX}")
        return snap

    def _read_tp_rp_once(self, attempts: int = 6) -> tuple[int | None, int | None]:
        """读一次顶部 TP / RP（仅启动时用），失败返回 (None, None)。

        直接复用 `_ocr_blocks`（已验证可用的「裁剪 + ×2 LANCZOS 放大」路径）。
        """
        tp = rp = None
        for i in range(attempts):
            try:
                if tp is None:
                    for t in self._ocr_blocks(_s.ROI_TP_UP, scale=2):
                        t = t.replace(" ", "")
                        cleaned = re.sub(r"\d{1,2}[:：]\d{2}[:：]\d{2}", "", t)
                        # A remaining colon means an ambiguous partial timer;
                        # never treat its trailing seconds as a balance.
                        if ":" in cleaned or "：" in cleaned:
                            continue
                        m = _s._RATIO.search(cleaned)
                        if m and int(m.group(2)) == self.TP_MAX and 0 <= int(m.group(1)) <= self.TP_MAX:
                            tp = int(m.group(1))
                            break
                if rp is None:
                    for t in self._ocr_blocks(_s.ROI_RP_ROW, scale=2):
                        t = t.replace(" ", "")
                        # A full H:MM:SS timer may be glued to the balance;
                        # strip exactly two second digits, never a balance digit.
                        cleaned = re.sub(r"\d{1,2}[:：]\d{2}[:：]\d{2}", "", t)
                        # A remaining colon means an ambiguous partial timer;
                        # never treat its trailing seconds as a balance.
                        if ":" in cleaned or "：" in cleaned:
                            continue
                        m = _s._RATIO.search(cleaned)
                        if m and int(m.group(2)) == self.RP_MAX and 0 <= int(m.group(1)) <= self.RP_MAX:
                            rp = int(m.group(1))
                            break
                if tp is not None and rp is not None:
                    break
                time.sleep(0.7)
            except Exception:
                time.sleep(0.7)
        return tp, rp

    def sync_resources_from_screen(self, attempts: int = 3) -> dict:
        """从游戏画面读真实 TP/RP 并校准账本。

        2026-11-03 用户反馈：手动养马之后，真实 TP 比账本少，
        脚本以为够 15 点就去开育成，结果卡在「TP不足」框上。
        根因就是账本只在启动时锚定一次，之后全靠时间推算。
        这里在每次「确保游戏在主页」之后重新读一次，账本立刻回到真实值。
        """
        try:
            tp, rp = self._read_tp_rp_once(attempts=attempts)
        except Exception as exc:
            _s.emit("log", text=f"⚠️ 读屏校准失败：{exc}", level="warn")
            return self.ledger()
        if tp is None and rp is None:
            _s.emit("log", text="⚠️ 读不到画面上的 TP/RP，账本保持不动", level="warn")
            return self.ledger()
        snap = self.ledger_calibrate(tp, rp, preserve_progress=True)
        tp_text = f"{tp}/{self.TP_MAX}" if tp is not None else "未读到（沿用账本）"
        rp_text = f"{rp}/{self.RP_MAX}" if rp is not None else "未读到（沿用账本）"
        _s.emit("log", text=f"🔄 读屏校准：TP {tp_text}、RP {rp_text}")
        return snap

    def anchor_ledger(self) -> dict:
        """启动锚点：读一次 TP/RP 建立账本基准值，之后交给时间推算。

        读不到就沿用上次已核实值；无可信基线保持未校准，不假定满资源。
        """
        tp, rp = self._read_tp_rp_once()
        if tp is None and rp is None:
            snap = self.ledger()
            _s.emit("log", text=f"📒 启动时读不到 TP/RP，沿用上次记录 "
                             f"（TP {snap['tp']}/{self.TP_MAX}、RP {snap['rp']}/{self.RP_MAX}）；"
                             f"可在设置里校准")
            return snap
        snap = self.ledger_calibrate(tp, rp, preserve_progress=True)
        _s.emit("log", text=f"📒 启动锚点：TP {snap['tp']}/{self.TP_MAX}、RP {snap['rp']}/{self.RP_MAX}"
                         f"（自动读屏余额一致时保留已有恢复进度）")
        return snap

    def recover_fields(self, metrics: dict, settings: dict) -> dict:
        """把账本推算出的 TP/RP 合并进 metrics（界面与通知统一用这个）。"""
        out = dict(metrics or {})
        led = self.ledger()
        out["tp"] = f"{led['tp']}/{self.TP_MAX}"
        out["rp"] = f"{led['rp']}/{self.RP_MAX}"
        out["tp_next_at"] = led["tp_next_at"]
        out["rp_next_at"] = led["rp_next_at"]
        out["tp_next_in"] = led["tp_next_in"]
        out["rp_next_in"] = led["rp_next_in"]
        out["uncalibrated"] = led["uncalibrated"]
        out["source"] = "ledger"
        return out

