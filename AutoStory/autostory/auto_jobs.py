"""Daily MAA task chain used by the one-click Auto Jobs view.

Only non-consuming, native MAA tasks are exposed here.  The executor keeps one
connected ``Core`` for the whole chain, persists every task transition, stops
at the first failure, and never continues into a later task after an unknown
game state.  Pushing maps is a separate hand-off performed by ``worker.py``.
"""
from __future__ import annotations

from pathlib import Path

from . import workflow
from .common import DATA, check_stop, log, now, read_json, write_json


CONFIG_NAME = 'auto-jobs.json'
RESULT_NAME = 'auto-jobs-results.json'
SCHEMA = 1

JOB_ORDER = ('Award', 'Infrast', 'Mall', 'Recruit')
JOB_LABELS = {
    'Award': '领取奖励',
    'Infrast': '基建换班',
    'Mall': '信用商店',
    'Recruit': '自动公招',
}
JOB_DESCRIPTIONS = {
    'Award': '领取日常/周常奖励、邮件和免费单抽；不改理智。',
    'Infrast': '按 MAA 当前基建方案换班，无人机用于贸易站；不改理智。',
    'Mall': '购买招聘许可，保留家具/碳/加急许可，并访问好友；不改理智。',
    'Recruit': '按 3/4 星策略自动公招；会消耗招聘许可，默认关闭。',
}
PUSH_MODES = ('none', 'smart', 'resume', 'new', 'event', 'backlog')
PUSH_LABELS = {
    'none': '只做自动作业',
    'event': '作业后接着打未许之地·复刻',
    'backlog': '作业后补打已发现的旧关',
    'smart': '作业后智能推图（可续跑则续跑）',
    'resume': '作业后继续上轮全目录',
    'new': '作业后开始新一轮全目录推图',
}

DEFAULT_JOBS = (
    {'type': 'Award', 'enabled': True},
    {'type': 'Infrast', 'enabled': True},
    {'type': 'Mall', 'enabled': True},
    {'type': 'Recruit', 'enabled': False, 'times': 4},
)
DEFAULT_CONFIG = {'schema': SCHEMA, 'jobs': [dict(item) for item in DEFAULT_JOBS], 'push': 'none'}


class AutoJobError(RuntimeError):
    """A named MAA task failed without claiming the remaining chain ran."""

    def __init__(self, job, error):
        self.job = job
        self.cause = error
        super().__init__(f'{JOB_LABELS.get(job, job)}失败：{error}')


def _bool(value, field):
    if type(value) is not bool:
        raise ValueError(f'{field} 必须是布尔值')
    return value


def _times(value):
    if type(value) is not int or not 1 <= value <= 99:
        raise ValueError('自动公招次数必须是 1 到 99 的整数')
    return value


def canonical_config(raw=None):
    """Validate a UI/file config into a stable task order and bounded fields."""
    raw = DEFAULT_CONFIG if raw is None else raw
    if not isinstance(raw, dict):
        raise ValueError('自动作业配置必须是对象')
    supplied = raw.get('jobs', DEFAULT_CONFIG['jobs'])
    if not isinstance(supplied, list):
        raise ValueError('自动作业 jobs 必须是数组')
    by_type = {}
    defaults = {item['type']: item for item in DEFAULT_JOBS}
    for index, item in enumerate(supplied):
        if not isinstance(item, dict):
            raise ValueError(f'第 {index + 1} 项自动作业格式错误')
        job_type = item.get('type')
        if job_type not in JOB_ORDER:
            raise ValueError(f'不支持的自动作业：{job_type!r}')
        if job_type in by_type:
            raise ValueError(f'自动作业重复：{job_type}')
        enabled = _bool(item.get('enabled', defaults[job_type]['enabled']), f'{job_type}.enabled')
        record = {'type': job_type, 'enabled': enabled}
        if job_type == 'Recruit':
            record['times'] = _times(item.get('times', defaults[job_type].get('times', 4)))
        by_type[job_type] = record

    jobs = []
    for job_type in JOB_ORDER:
        base = dict(defaults[job_type])
        base.update(by_type.get(job_type, {}))
        if job_type == 'Recruit':
            base['times'] = _times(base.get('times', 4))
        jobs.append(base)

    push = raw.get('push', DEFAULT_CONFIG['push'])
    if push not in PUSH_MODES:
        raise ValueError('推图衔接方式无效')
    if not any(item['enabled'] for item in jobs) and push == 'none':
        raise ValueError('至少启用一项自动作业，或选择作业后推图')
    return {'schema': SCHEMA, 'jobs': jobs, 'push': push}


def config_path(path=None):
    return Path(path) if path is not None else DATA / CONFIG_NAME


def load_config(path=None):
    stored = read_json(config_path(path), None)
    return canonical_config(stored)


def save_config(raw, path=None):
    config = canonical_config(raw)
    write_json(config_path(path), {**config, 'updated': now()})
    return config


def task_request(job, config=None):
    """Return the exact native MAA task name, params and timeout for one job."""
    config = canonical_config(config)
    current = next(item for item in config['jobs'] if item['type'] == job)
    if current['type'] == 'Award':
        return 'Award', {}, 900
    if current['type'] == 'Infrast':
        return 'Infrast', {
            'facility': ['Mfg', 'Trade', 'Control', 'Power', 'Reception', 'Office', 'Dorm'],
            'drones': 'Money',
        }, 1200
    if current['type'] == 'Mall':
        return 'Mall', {
            'shopping': True,
            'buy_first': ['招聘许可'],
            'blacklist': ['家具', '碳', '加急许可'],
            'visit_friends': True,
        }, 900
    if current['type'] == 'Recruit':
        return 'Recruit', {
            'select': [4],
            'confirm': [3, 4],
            'times': int(current['times']),
        }, 1200
    raise ValueError(f'不支持的自动作业：{job!r}')


def _result_path(path):
    return Path(path) if path is not None else DATA / RESULT_NAME


def _checkpoint(path, record):
    record['updated'] = now()
    write_json(path, record)


def run_jobs(core, config=None, *, result_path=None, run_id=None):
    """Run enabled tasks in fixed safe order and persist per-task outcomes."""
    config = canonical_config(config)
    enabled = [item for item in config['jobs'] if item['enabled']]
    path = _result_path(result_path)
    started = now()
    record = {
        'schema': SCHEMA,
        'run_id': run_id,
        'state': 'running',
        'push': config['push'],
        'started': started,
        'jobs': [
            {'type': item['type'], 'label': JOB_LABELS[item['type']], 'state': 'pending'}
            for item in enabled
        ],
    }
    _checkpoint(path, record)
    completed = []
    try:
        for index, item in enumerate(enabled, 1):
            check_stop()
            job_type = item['type']
            task, params, timeout = task_request(job_type, config)
            job_record = record['jobs'][index - 1]
            job_record.update(state='running', started=now())
            _checkpoint(path, record)
            log(f'自动作业 {index}/{len(enabled)}：{JOB_LABELS[job_type]}')
            workflow.update('auto_jobs', job=job_type, job_label=JOB_LABELS[job_type],
                            job_index=index, job_count=len(enabled),
                            message=f'自动作业 {index}/{len(enabled)}：{JOB_LABELS[job_type]}')
            try:
                events = core.run(task, params, timeout=timeout)
            except InterruptedError:
                job_record.update(state='stopped', finished=now())
                record.update(state='stopped', finished=now(), error='任务已停止')
                _checkpoint(path, record)
                raise
            except Exception as error:
                job_record.update(state='error', finished=now(), error=f'{type(error).__name__}: {error}')
                record.update(state='error', finished=now(),
                              error=f'{JOB_LABELS[job_type]}失败：{error}')
                _checkpoint(path, record)
                raise AutoJobError(job_type, error) from error
            job_record.update(state='done', finished=now(), event_count=len(events or []))
            completed.append(job_type)
            _checkpoint(path, record)
    except InterruptedError:
        raise
    except AutoJobError:
        raise
    except Exception as error:
        record.update(state='error', finished=now(), error=f'{type(error).__name__}: {error}')
        _checkpoint(path, record)
        raise
    record.update(state='done', finished=now(), completed=list(completed))
    _checkpoint(path, record)
    return {
        'schema': SCHEMA,
        'state': 'done',
        'completed': completed,
        'jobs': len(enabled),
        'push': config['push'],
        'message': f'自动作业完成：{len(enabled)} 项',
        'result': str(path),
    }


def public_config(config=None):
    """Dashboard-safe configuration including labels and descriptions."""
    config = canonical_config(config)
    jobs = []
    for item in config['jobs']:
        jobs.append({**item, 'label': JOB_LABELS[item['type']],
                     'description': JOB_DESCRIPTIONS[item['type']]})
    return {**config, 'jobs': jobs, 'push_label': PUSH_LABELS[config['push']]}
