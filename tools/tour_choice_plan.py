from dataclasses import replace

if __package__:
    from .nationwide_tour import (Character, NeedsReview, TourError, TourObservation,
        TourPlan, _text, _validate_plan, _venues)
else:
    from nationwide_tour import (Character, NeedsReview, TourError, TourObservation,
        TourPlan, _text, _validate_plan, _venues)


def choice_group(batch_key, ordinal, count=5):
    return tuple(f'tour-choice:{batch_key}:v{ordinal}:slot{i}' for i in range(1, count+1))


def choice_batch(plan):
    groups = plan.character_groups
    if not any(key.startswith('tour-choice:') for group in groups for key in group):
        return None
    parts = groups[0][0].split(':')
    if len(parts) != 4 or not parts[1] or parts[0] != 'tour-choice' or parts[2:] != ['v0','slot1']:
        raise NeedsReview('巡演操作槽首项须为tour-choice:<批次>:v0:slot1')
    batch = parts[1]
    if len(groups) != len(plan.venue_ids) or any(
            group != choice_group(batch, ordinal, plan.people_per_venue)
            for ordinal, group in enumerate(groups)):
        raise NeedsReview('巡演操作槽批次混合、缺失或场次顺序不符')
    return batch


def plan_choice_tour(settings, rules, observation, *, batch_key, cursor=None):
    if settings.enabled is False:
        return None
    if settings.enabled is not True:
        raise TourError('巡演enabled必须为bool')
    rules.validate()
    if settings.character_mode not in ('lowest_affinity','game_random') or rules.people_per_venue != 5:
        raise NeedsReview('巡演操作槽要求最低五名或游戏随机，每场五名')
    if observation.confirmed is not True:
        raise NeedsReview('巡演场地观察尚未核实')
    evidence = _text(observation.evidence)
    if type(observation.active_count) is not int or observation.active_count < 0:
        raise NeedsReview('当前实际运行场数须为核实的非负整数')
    if type(settings.concurrency) is not int or not 1 <= settings.concurrency <= 3:
        raise NeedsReview('巡演并发须为1到3整数')
    _text(batch_key)
    if ':' in batch_key:
        raise NeedsReview('巡演选人批次不得包含冒号')
    selected, after = _venues(settings, rules, observation, cursor)
    if len(selected)+observation.active_count > min(settings.concurrency,rules.max_concurrent):
        raise NeedsReview('巡演计划超出剩余并发容量')
    plan = TourPlan(settings.venue_mode,settings.character_mode,selected,
        tuple(choice_group(batch_key,i) for i in range(len(selected))),
        rules.people_per_venue,rules.max_concurrent,rules.duration_seconds,rules.reuse_characters,
        evidence,cursor if settings.venue_mode=='sequential' else None,after)
    _validate_plan(plan)
    return plan


def choice_observation(plan, ordinal, receipt, *, venues, active_count, evidence):
    group = plan.character_groups[ordinal]
    chars = tuple(replace(char,character_id=key) for char,key in zip(receipt['characters'],group))
    if plan.character_mode == 'lowest_affinity':
        return TourObservation(venues,chars,True,evidence,False,active_count,
            roster_ranked_prefix=True,position_order_verified=receipt['position_order_verified'])
    return TourObservation(venues,chars,True,evidence,False,active_count,
        game_random_groups=(group,),random_reset_confirmed=receipt['random_reset_confirmed'])


def validate_choice_observation(plan, ordinal, obs):
    group, chars = plan.character_groups[ordinal], obs.characters
    if type(chars) is not tuple or len(chars) != 5 or any(not isinstance(c,Character) for c in chars):
        raise NeedsReview('巡演本场观察须为五个已选选择槽')
    if tuple(c.character_id for c in chars) != group:
        raise NeedsReview('巡演本场选择槽批次、场次或顺序不符')
    if any(c.available is not True or c.locked is not False or c.affinity is not None for c in chars):
        raise NeedsReview('本场选择须由游戏接受、未锁定且不记录亲密数值')
    if plan.character_mode == 'lowest_affinity':
        if obs.roster_ranked_prefix is not True or obs.position_order_verified is not True:
            raise NeedsReview('本场缺亲密度升序及前五可用卡位证据')
    elif plan.character_mode == 'game_random':
        if obs.random_reset_confirmed is not True or obs.game_random_groups != (group,):
            raise NeedsReview('本场缺重置后游戏随机选择过程或选择槽不符')
    else:
        raise NeedsReview('巡演选人模式未知')
    return group
