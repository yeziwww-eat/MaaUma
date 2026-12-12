from dataclasses import asdict, fields
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from PIL import Image

if __package__:
    from .nationwide_tour import TourRules, Venue
    from .tour_catalog_ocr import VENUE_NAMES
    from .tour_route import TourRequest, _digest, verify_tour_request
    from .tour_submit import TourSubmitError
else:
    from nationwide_tour import TourRules, Venue
    from tour_catalog_ocr import VENUE_NAMES
    from tour_route import TourRequest, _digest, verify_tour_request
    from tour_submit import TourSubmitError

_FRAMES = ('option_frame', 'hub_frame', 'before_frame', 'selected_frame')
_ENTRY = ('ordinal', 'venue_id', 'slot', *_FRAMES, 'selection_kind', 'selection_journal')
_EXTRA = ('frame_evidence', 'selection_journal_sha256')


def _reject(field, value, expected):
    raise TourSubmitError(f'{field}={value!r}，要求 {expected}')


def _keys(field, data, expected):
    expected = tuple(expected)
    if type(data) is not dict or set(data) != set(expected):
        _reject(field, data, f'字段 {expected!r}')


def source_path(state_root, request):
    request.validate()
    identity = json.dumps([request.ledger_id, request.job_id, request.plan_sha256],
                          ensure_ascii=False, separators=(',', ':')).encode('utf8')
    return Path(state_root) / 'tour_sources' / f'{sha256(identity).hexdigest()}.json'


def _rules(data, plan):
    _keys('rules', data, (field.name for field in fields(TourRules)))
    rules = TourRules(**data)
    rules.validate()
    for field in ('people_per_venue', 'max_concurrent', 'duration_seconds', 'reuse_characters'):
        if data[field] != getattr(plan, field):
            _reject(f'rules.{field}', data[field], f'原计划值 {getattr(plan, field)!r}')
    return rules


def _venues(data, rules, plan):
    if type(data) is not list or not data:
        _reject('venues', data, '非空已核实场地列表')
    venues = {}
    for index, row in enumerate(data):
        location = f'venues[{index}]'
        _keys(location, row, (field.name for field in fields(Venue)))
        venue = Venue(**row)
        if venue.venue_id not in VENUE_NAMES.values() or venue.venue_id in venues:
            _reject(location+'.venue_id', venue.venue_id, '已知且不重复的场地ID')
        if type(venue.available) is not bool:
            _reject(location+'.available', venue.available, 'bool')
        if type(venue.completed) is not bool and not (venue.completed is None and rules.reuse_completed_venues):
            _reject(location+'.completed', venue.completed, 'bool或允许复用时的null')
        venues[venue.venue_id] = venue
    if not set(plan.venue_ids) <= set(venues):
        _reject('venues', tuple(venues), f'包含原场地{plan.venue_ids!r}')
    return tuple(venues.values())


def _file(field, value, *, frame, saving):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        _reject(field, value, '非空文件路径')
    path = Path(value)
    if saving:
        path = path.resolve(strict=True)
    if not path.is_absolute():
        _reject(field, value, '绝对文件路径')
    before = path.stat()
    content = path.read_bytes()
    after = path.stat()
    if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino):
        _reject(field, value, '核验期间未变化的文件')
    digest = sha256(content).hexdigest()
    if not frame:
        return str(path), digest
    with Image.open(BytesIO(content)) as image:
        if image.format != 'PNG' or image.size != (720, 1280):
            _reject(field, value, f'720×1280 PNG，实际{image.format} {image.size!r}')
        image.verify()
    seconds, nanos = divmod(before.st_mtime_ns, 1_000_000_000)
    utc = datetime.fromtimestamp(seconds, timezone.utc)
    mtime = f'{utc.isoformat(timespec="seconds")[:-6]}.{nanos:09d}+00:00'
    return str(path), {'mtime_utc': mtime, 'sha256': digest}


def _entries(rows, plan, *, saving):
    if type(rows) not in (list, tuple):
        _reject('entries', rows, '已准备场次列表')
    result, slots = {}, set()
    for index, row in enumerate(rows):
        location = f'entries[{index}]'
        _keys(location, row, _ENTRY if saving else (*_ENTRY, *_EXTRA))
        entry = dict(row)
        ordinal, slot = entry['ordinal'], entry['slot']
        if type(ordinal) is not int or not 0 <= ordinal < len(plan.venue_ids) or ordinal in result:
            _reject(location+'.ordinal', ordinal, '原计划范围内不重复的零基场次')
        if type(slot) is not int or not 1 <= slot <= 3 or slot in slots:
            _reject(location+'.slot', slot, '互斥槽位1..3')
        for field, value in (('venue_id', plan.venue_ids[ordinal]), ('selection_kind', plan.character_mode)):
            if entry[field] != value:
                _reject(location+'.'+field, entry[field], f'原计划值{value!r}')
        evidence = {}
        for field in _FRAMES:
            path, info = _file(location+'.'+field, entry[field], frame=True, saving=saving)
            entry[field] = path
            evidence[path] = info
        journal_hash = None
        if entry['selection_journal'] is not None:
            entry['selection_journal'], journal_hash = _file(location+'.selection_journal', entry['selection_journal'], frame=False, saving=saving)
        elif plan.character_mode == 'game_random':
            _reject(location+'.selection_journal', None, '原游戏随机动作日志')
        for field, actual in (('frame_evidence', evidence), ('selection_journal_sha256', journal_hash)):
            if saving:
                entry[field] = actual
            elif entry[field] != actual:
                _reject(location+'.'+field, entry[field], f'原文件证据{actual!r}')
        result[ordinal] = entry
        slots.add(slot)
    return result


def save_tour_source(path, store, request, *, rules, venues, entries):
    progress = verify_tour_request(store, request)
    plan = progress.job.plan
    rule_data = asdict(rules)
    _rules(rule_data, plan)
    venue_data = [asdict(venue) for venue in venues]
    _venues(venue_data, rules, plan)
    prepared = _entries(entries, plan, saving=True)
    path = Path(path)
    if path.exists():
        prior = load_tour_source(path, store, request)
        if prior['rules'] != rules or prior['venues'] != tuple(venues):
            _reject('source', str(path), '保留原规则和场地观察')
        for ordinal, entry in prior['entries'].items():
            if prepared.get(ordinal) != entry:
                _reject(f'entries[{ordinal}]', prepared.get(ordinal), '保留原来源不可改写')
        added = set(prepared) - set(prior['entries'])
    else:
        added = set(prepared)
    for ordinal in added:
        if progress.venues[ordinal].state != 'planned':
            _reject(f'entries[{ordinal}]', progress.venues[ordinal].state, '仅在开始意图前登记来源')
    data = dict(version=1, request=asdict(request), rules=rule_data, venues=venue_data, entries=list(prepared.values()))
    if verify_tour_request(store, request) != progress:
        _reject('request', request, '保存期间原快照不变')
    _write_source(path, data)


def _write_source(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+'.tmp')
    with temporary.open('w', encoding='utf8') as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _decode_source(data, request, plan):
    _keys('source', data, ('version', 'request', 'rules', 'venues', 'entries'))
    if type(data['version']) is not int or data['version'] != 1:
        _reject('version', data['version'], '整数1')
    if data['request'] != asdict(request):
        _reject('request', data['request'], f'原请求{asdict(request)!r}')
    rules = _rules(data['rules'], plan)
    venues = _venues(data['venues'], rules, plan)
    entries = _entries(data['entries'], plan, saving=False)
    return dict(request=request, rules=rules, venues=venues, entries=entries)


def load_tour_source(path, store, request):
    progress = verify_tour_request(store, request)
    data = json.loads(Path(path).read_text(encoding='utf8'))
    source = _decode_source(data, request, progress.job.plan)
    if verify_tour_request(store, request) != progress:
        _reject('request', request, '读取期间原快照不变')
    return source


def stage_rotation_source(db, job, rules, venues):
    """在父批次和 planned 场次的创建事务内保存完整初始来源。"""
    ledger = db.execute("SELECT value FROM meta WHERE name='instance_id'").fetchone()[0]
    request = TourRequest(ledger, job.id, _digest(job))
    data = dict(version=1, request=asdict(request), rules=asdict(rules),
                venues=[asdict(v) for v in venues], entries=[])
    _decode_source(data, request, job.plan)
    db.execute("INSERT INTO meta(name,value) VALUES(?,?)",
               ('pending_rotation_source:' + job.id, json.dumps(data, allow_nan=False)))


def publish_rotation_source(root, store, request):
    """发布已提交的初始来源，落盘后消费意图。父批 version=1 时所有场次均为 planned。"""
    path = source_path(root, request)
    key = 'pending_rotation_source:' + request.job_id
    with store._transaction() as db:
        row = db.execute("SELECT value FROM meta WHERE name=?", (key,)).fetchone()
        if row is None:
            return False
        job = store._read(db)[-1]
        if (request.ledger_id != store._identity() or request.job_id != job.id
                or request.plan_sha256 != _digest(job) or job.execution_mode != 'per_venue'
                or job.state != 'start_intent' or job.version != 1):
            _reject('request', request, '同一账本中尚未开始的原轮换批次')
        data = json.loads(row[0])
        original = _decode_source(data, request, job.plan)
        if original['entries']:
            _reject('entries', data['entries'], '初始来源没有已准备场次')
        if path.exists():
            existing = _decode_source(json.loads(path.read_bytes()), request, job.plan)
            if existing != original:
                _reject('source', str(path), '已落盘文件与初始来源一致')
        else:
            _write_source(path, data)
        db.execute("DELETE FROM meta WHERE name=?", (key,))
        return True
