"""任务结束后仅读已有剧情待办；不发现、不初始化、不领取。"""
try:
    from .story_settings import merge_story_settings
    from .story_route import select_story_request, verify_story_request
except ImportError:
    from story_settings import merge_story_settings
    from story_route import select_story_request, verify_story_request


def pending_followup_request(queue,settings):
    config=merge_story_settings({},{"story":settings["story"]})["story"]
    if config["enabled"] is not True:
        return None
    request=select_story_request(queue)
    if request is None:
        return None
    job,_=verify_story_request(queue,request)
    if job.state!="pending" or config[job.kind] is not True:
        return None
    return request


def pending_story_state_request(root,settings):
    from pathlib import Path
    try:
        from .story_queue import StoryQueue
    except ImportError:
        from story_queue import StoryQueue
    return pending_followup_request(StoryQueue(Path(root)/"story.sqlite3"),settings)
