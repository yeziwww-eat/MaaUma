"""调度配置读写：读盘、迁移与原子落盘。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

import json, os
from sched_defs import _normalize_config

def _load_config(scheduler, paths) -> tuple[dict, bool]:
    cfg_file = scheduler._daily_test.settings_path if scheduler._daily_test is not None else paths.cfg
    raw = {}
    existed = cfg_file.exists()
    broken = False
    scheduler._config_from_backup = False
    if not existed and cfg_file.with_suffix(".json.bak").exists():
        bak = cfg_file.with_suffix(".json.bak")
        try:
            raw = json.loads(bak.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("调度配置备份顶层不是对象")
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError("主调度配置缺失且备份不可用；拒绝覆盖用户设置") from exc
        scheduler._config_from_backup = True
    if existed:
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("调度配置顶层不是对象")
        except (OSError, UnicodeError) as exc:
            raise RuntimeError("无法读取调度配置，拒绝覆盖用户设置") from exc
        except (json.JSONDecodeError, ValueError):
            broken = True
            bak = cfg_file.with_suffix(".json.bak")
            if bak.exists():          # 主文件坏了就回退到备份，别直接丢配置
                try:
                    raw = json.loads(bak.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("调度配置备份顶层不是对象")
                    broken = False
                    scheduler._config_from_backup = True
                except Exception:
                    raw = {}
    if broken:
        raise RuntimeError("调度配置及备份均无法读取；拒绝覆盖用户设置，请先修复或恢复备份")
    if not isinstance(raw, dict):
        raise RuntimeError("调度配置顶层不是对象；拒绝覆盖用户设置")
    if ("settings" in raw and not isinstance(raw["settings"], dict)) or (
            "tasks" in raw and not isinstance(raw["tasks"], list)):
        raise RuntimeError("调度配置结构不完整；拒绝覆盖用户设置，请检查配置及备份")
    cfg, migrated = _normalize_config(raw)
    if scheduler._config_from_backup:
        for task in cfg["tasks"]:
            if task["id"] == "daily_legend" and "legend_name_binding" in task:
                # 上一份快照可能早于原请求入队。恢复后保留原绑定供人工核对。
                task["inflight"] = True
                task["next_run"] = None
    return cfg, (migrated or not existed)

def _save_config_locked(scheduler, paths) -> bool:
    """原子落盘：先写 .tmp 再 os.replace，最后留一份 .bak。

    直接 write_text 覆盖的话，一次 taskkill /F（launcher 停止服务就是这么干的）
    或两个线程同时写，就可能留下半截 JSON；_load_config 读到坏文件会静默
    回退成默认配置 —— 用户的设置和排期就全没了，日志还会说「已自动迁移」。
    """
    cfg_file = scheduler._daily_test.settings_path if scheduler._daily_test is not None else paths.cfg
    tmp = cfg_file.with_suffix(".json.tmp")
    try:
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(scheduler.config, ensure_ascii=False, indent=2)
        tmp.write_text(data, encoding="utf-8")
        if cfg_file.exists() and not getattr(scheduler, "_config_from_backup", False):
            try:
                bak = cfg_file.with_suffix(".json.bak")
                backup_tmp = cfg_file.with_suffix(".json.bak.tmp")
                backup_tmp.write_text(cfg_file.read_text(encoding="utf-8"), encoding="utf-8")
                os.replace(backup_tmp, bak)
            except Exception:
                pass
        os.replace(tmp, cfg_file)     # 同盘原子替换
        scheduler._config_from_backup = False
        return True
    except Exception as exc:      # 落盘失败不能拖垮服务
        try:
            print(f"[scheduler] 保存配置失败：{exc}", flush=True)
        except Exception:
            pass
        return False
