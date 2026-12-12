"""传奇流程结果与脚本退出码；不授权设备或把无目标记为赛果。"""
import re

LEGEND_COMPLETED = 0
LEGEND_REVIEW = 2
LEGEND_EXHAUSTED = 10
LEGEND_NO_TARGET = 11

_CODES = {"completed": LEGEND_COMPLETED, "quota_exhausted": LEGEND_EXHAUSTED,
          "no_target": LEGEND_NO_TARGET, "needs_review": LEGEND_REVIEW}


def legend_exit_code(result):
    """Only bounded, recognized results from run_legend may leave the script boundary."""
    if type(result) is not dict or set(result) not in (
            {"status", "game_day"}, {"status", "game_day", "reason"}):
        raise ValueError("传奇流程结果结构非法")
    status = result["status"]
    day = result["game_day"]
    if type(status) is not str or status not in _CODES:
        raise ValueError("未知传奇流程结果")
    if type(day) is not str or re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) is None:
        raise ValueError("传奇流程游戏日非法")
    from datetime import date
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("传奇流程游戏日非法")
    if "reason" in result and (type(result["reason"]) is not str
            or len(result["reason"]) > 500
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in result["reason"])):
        raise ValueError("传奇流程原因非法")
    return _CODES[status]


def legend_scheduler_outcome(returncode, *, ok, stopped):
    """Classify a process exit; known nonzero no-spend outcomes remain distinct."""
    if type(returncode) is not int or type(ok) is not bool or type(stopped) is not bool or stopped:
        return "needs_review"
    if returncode == LEGEND_COMPLETED and ok:
        return "completed"
    # Worker overall_ok is False for nonzero exit codes; an inconsistent envelope is refused.
    if ok is False and returncode == LEGEND_EXHAUSTED:
        return "quota_exhausted"
    if ok is False and returncode == LEGEND_NO_TARGET:
        return "no_target"
    return "needs_review"
