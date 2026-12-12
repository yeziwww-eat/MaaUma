"""巡演设置协议；场地名称须经设备适配器解析稳定身份，不能直接点击。"""

def tour_settings_defaults():
    return {'nationwide_tour': {'enabled': False, 'venue_mode': '', 'venue_names': '',
                                'character_mode': 'lowest_affinity', 'concurrency': 3}}


def merge_tour_settings(base, patch):
    out = tour_settings_defaults()
    for source in (base, patch):
        if type(source) is not dict or set(source) - {'nationwide_tour'}:
            raise ValueError('nationwide_tour: 必须为对象且只含巡演设置')
        fields = source.get('nationwide_tour', {})
        if type(fields) is not dict or set(fields) - set(out['nationwide_tour']):
            raise ValueError('nationwide_tour: 字段无效')
        for key, value in fields.items():
            if key == 'enabled':
                if type(value) is not bool:
                    raise ValueError('nationwide_tour.enabled: 必须布尔值')
            elif key == 'concurrency':
                if type(value) is not int or not 1 <= value <= 3:
                    raise ValueError('nationwide_tour.concurrency: 必须是1到3的整数')
            elif (type(value) is not str or len(value) > 100
                    or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
                raise ValueError('nationwide_tour: 必须100字内无控制字符文本')
            else:
                value = value.strip()
            out['nationwide_tour'][key] = value
    config = out['nationwide_tour']
    if config['venue_mode'] not in ('', 'specified', 'sequential'):
        raise ValueError('巡演场地模式无效')
    if config['character_mode'] not in ('', 'game_random', 'lowest_affinity'):
        raise ValueError('巡演选人模式无效')
    if config['enabled'] and (not config['venue_mode'] or not config['character_mode']
            or config['venue_mode'] == 'specified' and not config['venue_names']):
        raise ValueError('启用巡演前填写场地和选人模式；规则未核实时仍禁止执行')
    return out
