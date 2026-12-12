"""训练员奖章店月额度周期。"""
from datetime import datetime, timedelta, timezone


_SERVICE_TIME = timezone(timedelta(hours=8))
_FIRST_RESET = datetime(2026, 2, 3, 12, tzinfo=_SERVICE_TIME)


def trainer_shop_period(at):
    """返回额度归属月份和下一次重置时间，重置时刻归入新周期。"""
    if type(at) is not datetime or at.utcoffset() is None:
        raise ValueError("训练员周期时间须包含明确时区")
    local = at.astimezone(_SERVICE_TIME)
    if local < _FIRST_RESET:
        # 2025-12 开店后的首次周期一直延续到二月首次重置。
        return "2025-12", _FIRST_RESET
    month_start = local.replace(day=1, hour=12, minute=0, second=0, microsecond=0)
    if local < month_start:
        return (month_start - timedelta(days=1)).strftime("%Y-%m"), month_start
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    return month_start.strftime("%Y-%m"), next_month


def trainer_confirmation_deadline(month, observed_at):
    current_month, expiry = trainer_shop_period(observed_at)
    if month != current_month:
        raise ValueError("训练员确认月份与中午重置周期不符")
    return expiry
