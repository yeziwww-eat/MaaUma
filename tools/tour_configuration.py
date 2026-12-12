import json
from pathlib import Path

if __package__:
    from .nationwide_tour import TourSettings
    from .tour_catalog_ocr import VENUE_NAMES
    from .tour_settings import merge_tour_settings
else:
    from nationwide_tour import TourSettings
    from tour_catalog_ocr import VENUE_NAMES
    from tour_settings import merge_tour_settings


def read_tour_configuration(settings_path, rules):
    path = Path(settings_path)
    data = json.loads(path.read_text(encoding='utf8'))
    location = str(path)
    for field in ('settings', 'nationwide_tour'):
        if type(data) is not dict or field not in data:
            raise ValueError(f'{location}: {data!r}，期望包含{field!r}的对象')
        data = data[field]
        location += '.' + field
    try:
        config = merge_tour_settings({}, {'nationwide_tour': data})['nationwide_tour']
    except ValueError as exc:
        raise ValueError(f'{location}={data!r}: {exc}') from exc
    ids = []
    if config['venue_names']:
        for item in config['venue_names'].split(','):
            name = item.strip()
            if name not in VENUE_NAMES:
                raise ValueError(f'{location}.venue_names包含{name!r}，期望{tuple(VENUE_NAMES)!r}')
            venue = VENUE_NAMES[name]
            if venue in ids:
                raise ValueError(f'{location}.venue_names重复场地{name!r}')
            ids.append(venue)
    settings = TourSettings(config['enabled'], config['venue_mode'] or None,
                            tuple(ids), config['character_mode'] or None,
                            config['concurrency'])
    return settings, rules
