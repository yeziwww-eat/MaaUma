"""legend专属最终输入合同；只消费原导航能力，不生成或替代父Engine许可。"""
import json

from daily_race_plan import NeedsReview


def checked_tap(nav, x, y, *, wait, recheck):
    """底层须完成所有等待后同步调用recheck；其后不得再排队/等待许可。

    现有nav_lib没有此能力时拒绝，不能外层wait后降级tap。
    回调失败同样消耗本次调用，避免底层捕获异常后重调造成二次派发。
    """
    dispatch = getattr(nav, "tap_checked", None)
    if not callable(dispatch):
        raise NeedsReview("原导航缺少许可等待后复核接口tap_checked，不降级为tap")
    consumed = False
    verified = False

    def before_input():
        nonlocal consumed, verified
        if consumed:
            raise NeedsReview("legend最终输入复核不能重复")
        consumed = True
        if recheck() is not True:
            raise NeedsReview("legend最终输入复核未明确通过")
        verified = True
        return True

    result = dispatch(x, y, wait=wait, before_input=before_input)
    if not verified:
        raise NeedsReview("legend导航未执行最终输入复核")
    if result is not True:
        raise NeedsReview("legend输入回执未知，禁止重发")
    return True


def recheck_candidate(target, candidate, *, mode, guard, ocr_saved_frame, recognize_image):
    """等待后重算同一新帧的姓名/NEW/卡框；摘要相同不能替代识别合同。"""
    import legend_return_select as selection
    locator = (selection.read_relocated_name_target if mode == "name"
               else selection.read_relocated_target)
    actual = locator(target, candidate["frame"], request_id=target["request_id"],
        source_identity=target["source_identity"], guard=guard,
        ocr_saved_frame=ocr_saved_frame, recognize_image=recognize_image)
    if json.loads(json.dumps(actual)) != candidate:
        raise NeedsReview("许可等待后目标姓名、NEW或卡框复核不符")
    if guard() is not True:
        raise NeedsReview("目标复核后父请求拒绝")
