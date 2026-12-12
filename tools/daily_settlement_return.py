"""每日双返回日志身份校验；缺日志不能让共享点击链当作首次执行。"""
import hashlib
import json
from pathlib import Path

try:
    from .daily_race_plan import NeedsReview, SETTLEMENT_RETURN_POINT
except ImportError:
    from daily_race_plan import NeedsReview, SETTLEMENT_RETURN_POINT

# 两次「返回」都点同一处；坐标命名常量在 daily_race_plan，避免与目录采集的同名点重复。
SEGMENTS = [("difficulty-events-hub",
             [(*SETTLEMENT_RETURN_POINT, 2), (*SETTLEMENT_RETURN_POINT, 2)], "daily-hub-debit")]
PLAN = hashlib.sha256(json.dumps(SEGMENTS, allow_nan=False).encode()).hexdigest()


def journal_name(operation_id):
    return "return-hub-" + operation_id + ".json"


def validate_binding(binding, operation_id):
    prefix = "daily-return:" + operation_id
    if (type(binding) is not dict or set(binding) != {"journal", "task_id"}
            or binding["journal"] != journal_name(operation_id)
            or type(binding["task_id"]) is not str):
        raise ValueError("return journal binding")
    identity = binding["task_id"]
    # 旧链以原 operation_id 为身份；只在已有日志可核时由调用方接入，绝不补造。
    if identity != prefix:
        suffix = identity.removeprefix(prefix + ":")
        if identity != prefix + ":" + suffix or len(suffix) != 32 or any(
                c not in "0123456789abcdef" for c in suffix):
            raise ValueError("return journal identity")


def read_return(path, task_id, *, allow_new=False):
    try:
        with Path(path).open("r", encoding="utf8") as file:
            raw = file.read(8193)
        if len(raw) > 8192:
            raise ValueError("oversized return journal")
        state = json.loads(raw)
        if (type(state) is not dict or state.get("task_id") != task_id
                or state.get("plan") != PLAN):
            raise ValueError("return journal identity or plan changed")
        status = state.get("status")
        if status not in ("new", "intent", "verified", "completed", "error"):
            raise ValueError("return journal status")
        if status == "new" and not allow_new:
            raise ValueError("return journal rewound or initialization interrupted")
        if type(state.get("attempts")) is not int or not 0 <= state["attempts"] <= 3:
            raise ValueError("return journal attempts")
        if status in ("intent", "verified", "completed"):
            if (type(state.get("segment_index")) is not int or state["segment_index"] != 0
                    or state.get("segment") != SEGMENTS[0][0]
                    or state.get("checkpoint_id") != SEGMENTS[0][2]):
                raise ValueError("return journal segment")
        return state
    except (OSError, ValueError, TypeError) as exc:
        raise NeedsReview("原双返回日志丢失、身份变化或内容不可核，不重建或重放") from exc
