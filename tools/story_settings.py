"""剧情严格设置；实际执行适配尚未启用。"""

def story_settings_defaults():
    return {"story": {"enabled": False, "mode": "skip_rewards", "main": False,
                      "character": False, "unlock_queue": False}}


def merge_story_settings(base, patch):
    out = story_settings_defaults()
    for source in (base, patch):
        if type(source) is not dict or any(k != "story" for k in source):
            raise ValueError("story: 设置必须为仅含story的对象")
        if "story" not in source:
            continue
        fields = source["story"]
        if type(fields) is not dict or any(k not in out["story"] for k in fields):
            raise ValueError("story: 字段未知或对象非法")
        for key, value in fields.items():
            if key == "mode":
                if type(value) is not str or value != "skip_rewards":
                    raise ValueError("story.mode: 仅支持跳过并领奖")
            elif type(value) is not bool:
                raise ValueError("story." + key + ": 必须为布尔值")
            out["story"][key] = value
    if out["story"]["enabled"] and not any(out["story"][k] for k in ("main", "character", "unlock_queue")):
        raise ValueError("story: 启用前至少选择一个处理范围")
    return out
