"""新功能状态只读汇总；不创建目录/数据库，不初始化，不授权动作。

SQLite以mode=ro读取一致快照；每日JSON只读校验标记、记录及读取前后文件状态。
仅返回计数、批次进度和预约时间。缺失或不可核验不会转为空队列/成功；
SQLite当前只支持已使用的DELETE日志模式。
"""
from pathlib import Path
import sqlite3
from datetime import datetime, timezone

try:
    from .story_queue import StoryQueue, STORY_SCHEMA
    from .shop_ledger import ShopLedger, SHOP_SCHEMA
    from .nationwide_tour import TourStore, TOUR_SCHEMA
    from .daily_batch_plan import DailyBatchJournal, STATE_FILENAME
    from .daily_race_plan import game_day
    from . import daily_two_batch_import as daily_archive
    from .legend_store import LegendStore
except ImportError:
    from story_queue import StoryQueue, STORY_SCHEMA
    from shop_ledger import ShopLedger, SHOP_SCHEMA
    from nationwide_tour import TourStore, TOUR_SCHEMA
    from daily_batch_plan import DailyBatchJournal, STATE_FILENAME
    from daily_race_plan import game_day
    import daily_two_batch_import as daily_archive
    from legend_store import LegendStore

STATE_FILES = {'story': 'story.sqlite3', 'monthly_shop': 'shop.sqlite3',
               'nationwide_tour': 'tour.sqlite3', 'daily_legend': 'legend.sqlite3'}
MAX_RECORDS = 5000


def _daily_state(root):
    path = Path(root) / STATE_FILENAME
    journal = DailyBatchJournal(path)
    failed = {'status': 'needs_review', 'reason': '参赛账本缺失、锁定、损坏或证据不足，保留现场', 'counts': {}}
    try:
        if journal.lock.exists() or list(path.parent.glob(path.name + '.*.tmp')):
            return failed
        if not path.exists() and not journal.marker.exists():
            return {'status': 'not_initialized', 'reason': '尚无本地运行记录', 'counts': {}}
        if not path.is_file() or not journal.marker.is_file():
            return failed
        before = (path.stat(), journal.marker.stat())
        if before[0].st_size > 131072 or before[1].st_size > 64:
            return failed
        # Journal reader verifies schema and UUID binding; a read never migrates.
        run = journal.load()
        batches = None
        archive_failed = False
        if run is not None and run.phase in ('completed', 'cancelled') and daily_archive.exists(path):
            try:
                run, batches = daily_archive.projection(journal)
            except daily_archive.INVALID:
                archive_failed = True
        after = (path.stat(), journal.marker.stat())
        signatures = lambda pair: tuple((v.st_dev, v.st_ino, v.st_size, v.st_mtime_ns) for v in pair)
        if (run is None or signatures(before) != signatures(after)
                or journal.lock.exists() or list(path.parent.glob(path.name + '.*.tmp'))):
            return failed
        if run.phase in ('submitted', 'completed') and run.debit_evidence is None:
            return failed
        return {'status': 'observed', 'reason': '仅显示已核记录，不代表当前票数或执行许可' if batches else
                                               '仅显示该批次记录，不代表当前票数或执行许可',
                'counts': {run.phase: len(batches) if batches else 1},
                **({'batches': batches} if batches else {}),
                **({'archive_status': 'needs_review'} if archive_failed else {}),
                'unresolved': int(run.phase not in ('completed', 'cancelled')),
                'next_check_at': None, 'feature': 'daily_race',
                'progress': {'game_day': run.day, 'race': run.race, 'difficulty': run.difficulty,
                              'results_verified': run.cursor,
                             'target_count': run.target_count,
                              **({'result_mode': 'batch_summary',
                                  'summary_count': run.summary_count} if run.summary_id is not None else {})}}
    except (OSError, UnicodeError, ValueError, TypeError, KeyError):
        return failed


def _story_progress(jobs, actions):
    """优先显示阻塞执行，再显示队首待办；仅计数和有限阶段。"""
    current = next((job for job in jobs if job.state in ('active', 'needs_review')), None)
    if current is None:
        current = next((job for job in jobs if job.state == 'pending'), None)
    if current is None:
        current = jobs[-1] if jobs else None
    if current is None:
        return None
    chain = tuple(action for action in actions if action.job_id == current.id)
    head = next((action for action in chain if action.state != 'verified'), None)
    if current.state == 'active':
        phase = ('open_uncertain' if not chain else 'completion_pending' if head is None
                 else 'action_intent' if head.state == 'intent' else 'action_planned')
    else:
        phase = current.state
    return {'job_state': current.state, 'phase': phase, 'actions_total': len(chain),
            'actions_verified': sum(action.state == 'verified' for action in chain),
            'next_ordinal': head.ordinal if head else None,
            'next_kind': head.kind if head else None}


def _shop_progress(operations):
    if not operations:
        return None
    plans = {operation.operation_id: operation.plan for operation in operations}
    pending = next((operation for operation in operations if operation.state != 'completed'), None)
    month = (plans[pending.operation_id]['month'] if pending
             else max(plan['month'] for plan in plans.values()))
    verified = [operation for operation in operations
                if operation.state == 'completed' and plans[operation.operation_id]['month'] == month]
    return {'recorded_month': month, 'verified_exchanges': len(verified),
            'verified_quantity': sum(plans[operation.operation_id]['quantity'] for operation in verified),
            'pending_state': pending.state if pending else None,
            'history_months': len({plan['month'] for plan in plans.values()})}


def read_feature_state(root, feature, *, now=None, story_task=None):
    result=_read_feature_state(root,feature)
    if feature in ('daily_race','daily_legend') and result.get('status')=='observed' and result.get('progress'):
        sampled=now if now is not None else datetime.now(timezone.utc)
        current=game_day(sampled)
        recorded=result['progress']['game_day']
        relation='current' if recorded==current else 'past' if recorded<current else 'future'
        result['calendar']={'current_game_day':current,'recorded_game_day':recorded,
                            'relation':relation,'refresh_timezone':'Asia/Shanghai','refresh_hour':5}
        result['device_action']=False
        if relation=='future':
            result.update(status='needs_review',reason='记录游戏日晚于当前游戏日，请核对时钟；原记录已保留')
    if feature=='story':
        try:
            from .story_character_status import read_character_status
        except ImportError:
            from story_character_status import read_character_status
        character=read_character_status(root, story_task=story_task)
        if character is not None:
            result.update(feature='story',character_batch=character)
    return result


def _read_feature_state(root, feature):
    if feature == 'daily_race':
        return _daily_state(root)
    if feature not in STATE_FILES:
        return {'status': 'unavailable', 'reason': '尚未接入该账本的状态汇总', 'counts': {}}
    path = Path(root) / STATE_FILES[feature]
    marker = path.with_name(path.name + '.initialized')
    if not path.exists() and not marker.exists():
        return {'status': 'not_initialized', 'reason': '尚无本地运行记录', 'counts': {}}
    if not path.is_file() or not marker.is_file():
        return {'status': 'needs_review', 'reason': '账本或初始化标记缺失，保留现场', 'counts': {}}
    db = None
    try:
        identity = marker.read_text(encoding='utf8').strip()
        if not identity:
            raise ValueError('missing marker')
        # 防止只读连接为WAL模式创建共享内存附属文件；这些账本当前只使用DELETE。
        if path.with_name(path.name + '-wal').exists() or path.with_name(path.name + '-shm').exists():
            raise ValueError('unsupported journal sidecars')
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                             timeout=.05, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        expected_schema = STORY_SCHEMA if feature == 'story' else SHOP_SCHEMA if feature == 'monthly_shop' else TOUR_SCHEMA if feature == 'nationwide_tour' else 1
        if db.execute('PRAGMA user_version').fetchone()[0] != expected_schema:
            raise ValueError('unknown schema')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('integrity failure')
        if feature == 'daily_legend':
            store = LegendStore(path)
            if store._identity() != identity:
                raise ValueError('legend marker mismatch')
            identities = db.execute('SELECT value FROM identity').fetchall()
            if len(identities) != 1 or identities[0][0] != identity:
                raise ValueError('legend identity mismatch')
            snapshot = store._read(db)
            if store._identity() != identity:
                raise ValueError('legend marker changed')
            counts = {}
            for record in snapshot.records:
                counts[record.run.phase] = counts.get(record.run.phase, 0) + 1
            latest = snapshot.latest
            return {'status': 'observed', 'reason': '仅显示传奇历史，不代表当前次数或执行许可',
                    'counts': counts,
                    'unresolved': int(latest is not None and latest.run.phase not in ('completed', 'cancelled')),
                    'next_check_at': None, 'feature': 'daily_legend',
                    'progress': ({'game_day': latest.run.day,
                                  'results_verified': int(latest.run.phase == 'completed'),
                                  'target_count': 1} if latest else None)}
        if feature == 'story':
            identities = db.execute('SELECT value FROM identity').fetchall()
            if len(identities) != 1 or identities[0][0] != identity:
                raise ValueError('story identity mismatch')
            table, decoder = 'jobs', StoryQueue._job
        elif feature == 'monthly_shop':
            identities = db.execute('SELECT value FROM identity').fetchall()
            if len(identities) != 1 or identities[0][0] != identity:
                raise ValueError('shop identity mismatch')
            table, decoder = 'operations', ShopLedger._operation
        else:
            stored = db.execute("SELECT value FROM meta WHERE name='instance_id'").fetchone()
            if stored is None or stored[0] != identity:
                raise ValueError('tour identity mismatch')
            TourStore._rotation(db)
            table, decoder = 'tour_jobs', TourStore._job
        if feature in ('monthly_shop', 'nationwide_tour'):
            store = ShopLedger(path) if feature == 'monthly_shop' else TourStore(path)
            if store._identity() != identity:
                raise ValueError('shop marker mismatch')
            jobs = store._read(db)
            if store._identity() != identity:
                raise ValueError('shop marker changed')
            if feature == 'nationwide_tour' and jobs and jobs[-1].execution_mode == 'per_venue':
                try:
                    from .tour_venue_start import validated_venue_starts
                except ImportError:
                    from tour_venue_start import validated_venue_starts
                current = jobs[-1]
                venues = validated_venue_starts(db, jobs)[current.id]
                venue_counts = {state: sum(v.state == state for v in venues)
                                for state in ('planned', 'start_intent', 'running', 'due_unclaimed', 'claim_uncertain', 'completed')}
                running_ends = [v.actual_end_at for v in venues if v.state == 'running']
                next_check = min(running_ends).isoformat() if running_ends else None
                counts = {}
                for job in jobs:
                    counts[job.state] = counts.get(job.state, 0) + 1
                archived = current.state == 'completed'
                return {'status': 'observed', 'reason': '逐场账本已核验；归档仅代表原批次已核领取，不代表整个巡演功能完成',
                        'counts': counts, 'feature': 'nationwide_tour',
                        'unresolved': int(not archived), 'next_check_at': next_check, 'device_action': False,
                        'progress': {'phase': 'per_venue_completed' if archived else 'per_venue_tracking',
                                     'venues_total': len(venues), 'venue_counts': venue_counts}}
        else:
            records = db.execute('SELECT * FROM ' + table + ' ORDER BY rowid LIMIT ?',
                                 (MAX_RECORDS + 1,)).fetchall()
            if len(records) > MAX_RECORDS:
                raise ValueError('record bound exceeded')
            jobs = [decoder(row) for row in records]
        actions = ()
        if feature == 'story':
            actions = StoryQueue._validated_actions(db, jobs)
        counts = {}
        unresolved = 0
        next_checks = []
        for job in jobs:
            counts[job.state] = counts.get(job.state, 0) + 1
            if feature == 'story':
                unresolved += job.state in ('active', 'needs_review')
            else:
                unresolved += job.state != 'completed'
            if feature == 'nationwide_tour' and job.state in ('running', 'due_unclaimed'):
                next_checks.append(job.actual_end_at.isoformat())
        if unresolved > 1:
            raise ValueError('multiple unresolved operations')
        result = {'status': 'observed', 'reason': '只读状态，不构成执行许可', 'counts': counts,
                  'unresolved': unresolved, 'next_check_at': min(next_checks) if next_checks else None}
        if feature == 'story':
            result.update(feature='story', progress=_story_progress(jobs, actions))
            try:
                from .story_race_status import read_main_race_status
            except ImportError:
                from story_race_status import read_main_race_status
            handoff=read_main_race_status(root,identity,jobs,actions)
            if handoff is not None:
                result['race_handoff']=handoff
        elif feature == 'monthly_shop':
            result.update(feature='monthly_shop', progress=_shop_progress(jobs),
                          reason='仅显示逐笔兑换记录，不代表整店或整月完成')
            request=ShopLedger._stored_request(db,jobs)
            current=next((o for o in jobs if request and o.operation_id==request.operation_id),None)
            if request is not None:
                result['request']={'state':current.state if current else 'saved',
                                   'month':request.month,'quantity':request.quantity}
        return result
    except (OSError, UnicodeError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {'status': 'needs_review', 'reason': '账本损坏、锁定、身份不符或状态无法核验', 'counts': {}}
    finally:
        if db is not None:
            db.close()
