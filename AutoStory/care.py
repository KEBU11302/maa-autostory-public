"""One supervised morning/evening run on the existing MuMu 0 account."""
import datetime as dt
import json
import sys
import time

import cv2
import numpy as np

import shift243 as shift
from autostory import duty
from autostory import proxy_fight as proxy, rerun_event, startup
from autostory.campaign import stage_info
from autostory.common import (DATA, DeviceLock, arm_stop_threshold, assert_gui_idle,
                              check_stop, now, read_json, settings, write_json)
from autostory.core import Core
from autostory.device import Device, Vision
from autostory.navigation import Navigator
from autostory.home_observation import navigation_regions
from autostory.runtime_state import TaskBusy, TaskLock, make_identity, task_lock_path, task_running

ROOT = DATA / 'care'
SERIAL = '127.0.0.1:16384'
AWARD = dict(award=True, mail=True, recruit=False, free_gacha=False, orundum=False,
             mining=False, specialaccess=False)
EVENT = {'UR-6': '30033', 'UR-7': '31023', 'UR-8': '31033'}
MAIN = {'4-2': '30023', '5-5': '30043', '3-8': '30033', '4-6': '30013',
        '4-5': '30053', '4-7': '30083', '4-8': '30093', '4-9': '30103',
        '4-10': '30063', '4-4': '30073'}
SMALL = {'2-4': '30013', '2-5': '30023', '2-6': '30033', '2-8': '30043',
         '3-2': '30083', '3-3': '30093', '3-4': '30063', '0-9': '30011'}


def need(ok, why):
    if not ok:
        raise RuntimeError(why)


def slot(clock):
    return duty.care_slot(clock)


def idle():
    check_stop()
    need(not (ROOT / 'PAUSE').exists(), '早晚托管已暂停')
    need(not shift.busy(), '模拟器正在使用，让行')
    assert_gui_idle()


def acquire_slot():
    # The 243 rotation checks at :00 and owns the same lock until back at home.
    lock = TaskLock(task_lock_path(DATA))
    deadline = time.monotonic() + 480
    while not lock.acquire():
        idle()
        if task_running(DATA) or time.monotonic() >= deadline:
            raise TaskBusy('其他任务占用模拟器，本轮让行')
        time.sleep(3)
    return lock


class LocalDevice(Device):
    def guard(self):
        idle()
        need(self.serial == SERIAL and startup.foreground(self) == startup.GAME, '模拟器前台有变化')

    def raw(self, *args, **kwargs):
        if len(args) >= 4 and args[2:4] in (('shell', 'input'), ('shell', 'monkey')):
            idle()
            need(args[:2] == ('-s', SERIAL), '设备不匹配')
            if args[3] == 'input':
                self.guard()
            else:
                need(startup.foreground(self) in startup.LAUNCHERS, '不切走其他应用')
        return super().raw(*args, **kwargs)


class LocalCore(Core):
    def run(self, task, params, timeout=600, event_hook=None, poll_hook=None):
        self.device.guard()
        def guard():
            self.device.guard()
            if poll_hook:
                poll_hook()
        return super().run(task, params, timeout, event_hook, guard)


def balance(im):
    """The slanted background confuses general OCR, especially for 83 vs 38."""
    gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
    ref = cv2.imread(str(ROOT / 'account.png'), 0)
    need(ref is not None and cv2.matchTemplate(gray[409:449, 65:169], ref,
         cv2.TM_CCOEFF_NORMED).max() > .87, '首页账号未确认')
    templates = np.hsplit(cv2.imread(str(ROOT / 'digits.png'), 0), 10)
    _, labels, stats, _ = cv2.connectedComponentsWithStats((gray[130:220, 762:895] < 82).astype('uint8'))
    digits = []
    for i, (x, y, w, h, _) in sorted(enumerate(stats), key=lambda pair: pair[1][0]):
        if not i or h < 45:
            continue
        # 180 and other values whose leading "1" is a few pixels shorter must
        # not be rejected (observed 51 px on a clean 1280x720 home frame).
        need(47 < h < 72 and 14 < w < 52, '理智字形不完整')
        mask = ((labels[y:y+h, x:x+w] == i) * 255).astype('uint8')
        pic = cv2.resize(mask, (32, 48), interpolation=cv2.INTER_AREA)
        scores = sorted((cv2.absdiff(pic, t).mean(), k) for k, t in enumerate(templates))
        need(scores[0][0] < 33 and scores[1][0] - scores[0][0] > 12, '理智数字不确定')
        digits.append(str(scores[0][1]))
    need(1 <= len(digits) <= 3, '理智读数异常')
    return int(''.join(digits))


def base_notice(home):
    # Only checked on a confirmed home screen. The blue bell covers ~2300px.
    blue, green, red = cv2.split(home[570:613, 1060:1150].astype('int16'))
    return np.count_nonzero((blue - red > 80) & (green - red > 45) & (blue > 145)) > 1200


def event_status(texts, clock):
    """The left banner can be live while a different shop is counting down."""
    need(navigation_regions(texts)[0] == 'terminal', '未确认终端总览')
    if rerun_event.OPEN <= clock < rerun_event.CLOSE:
        return 'UR'
    blank = any(100 < t['x'] < 480 and 235 < t['y'] < 375
                and 'staytuned' in t['text'].lower().replace(' ', '') for t in texts)
    cards = [t for t in texts if 520 < t['x'] < 660 and 100 < t['y'] < 480
             and t['text'].upper().replace(' ', '') in ('SIDESTORY', 'STORYCOLLECTION')]
    for card in cards:
        if not any(665 < t['x'] < 875 and abs(t['y'] - card['y']) < 52
                   and '作战已结束' in t['text'] for t in texts):
            return 'review'
    return 'off' if blank else 'review'


def choose(ap, stocks, progress, live, excluded=()):
    """Farm the lowest stock among comparable materials, using smaller stages at the end."""
    pools = [EVENT, {'UR-2': '30061'}] if live else []
    pools.extend([MAIN, {s: m for s, m in SMALL.items() if s != '0-9'}])
    pools.append({'0-9': '30011'})
    for pool in pools:
        candidates = []
        for stage, item in pool.items():
            row = progress.get(stage + ':normal', {})
            cost = stage_info(stage, 'normal').get('cost')
            if (row.get('state') == 'cleared' and row.get('stars') == 3
                    and stage not in excluded and type(cost) is int and 0 < cost <= ap
                    and type(stocks.get(item)) is int and stocks[item] >= 0):
                candidates.append((stocks[item], -cost, stage, item))
        if candidates:
            # Estimate a fair share across every affordable shortage in this
            # pool. Only the first stage is dispatched. The next decision uses
            # real drops, never the simulated inventory.
            _, price, stage, item = min(candidates)
            projected = dict(stocks)
            times = 0
            while times < 6 and ap >= -price:
                _, cost, _, material = min(
                    (projected[m], p, s, m) for _, p, s, m in candidates if -p <= ap)
                ap += cost
                projected[material] += 1
                times += int(material == item)
            return stage, times, item
    return None


def remaining_budget(prior_budget=0):
    """Count confirmed spends and unresolved starts against the same slot cap."""
    limit = settings().get('max_sanity_per_run')
    if limit is None:
        limit = 200
    need(type(limit) is int and limit > 0, '刷关预算无效')
    need(type(prior_budget) is int and 0 <= prior_budget <= limit, '续跑预算无效')
    return limit - prior_budget


def ready(d, vision):
    # Only launch from Android home or use a recognized start screen. No installer.
    sup = startup._Supervisor(d, vision, True)
    for _ in range(40):
        idle()
        app = startup.foreground(d)
        need(app in startup.LAUNCHERS or app == startup.GAME, '其他应用在前台')
        if app == startup.GAME:
            im = d.shot()
            if shift.scene(im) == 'home':
                return
        state = sup.observe()['state']
        if state == 'launcher':
            sup.launch()
        elif state == 'login_start':
            sup.click()
        elif state in ('loading', 'download'):
            time.sleep(2)
        else:
            need(app == startup.GAME and shift.settle(d.shot()) == 'home', '保留当前页面，等待首页')
            return
        time.sleep(2)
    raise RuntimeError('启动超时')


def plan_fight(nav, stage, count):
    proxy.validate_request(stage, 'normal', count, proxy.load_progress())
    need(not stage.endswith('-1'), '不打第一关')
    if stage.startswith('UR-'):
        return rerun_event.prepare_proxy(nav, stage, count)
    info = stage_info(stage, 'normal')
    nav.enter(info['group'])
    row = nav.find(stage, max_swipes=12, mode='normal')
    need(row.get('state') == 'cleared' and row.get('stars') == 3 and row.get('code') == stage
         and row.get('mode') == 'normal' and '代理指挥' in ''.join(row.get('texts', []))
         and row.get('displayed_cost') == row.get('cost') == info['cost']
         and type(row.get('sanity')) is int and row['sanity'] >= count * info['cost'],
         '常驻关卡、代理或消耗未确认')
    return {k: row[k] for k in ('code', 'mode', 'stars', 'sanity', 'displayed_cost')}


class Routine:
    def __init__(self, folder, device, vision):
        self.path, self.device, self.vision = folder, device, vision
        self.record = dict(started=now(), state='running', fights=[], spent=0, drops={})
        self.core = LocalCore(device)
        self.nav = Navigator(device, vision, self.core)

    def note(self, **values):
        self.record.update(values, updated=now())
        write_json(self.path / 'result.json', self.record)
        print(now(), values, flush=True)

    def home(self, name, returning=False):
        self.device.guard()
        if returning:
            time.sleep(1.6)
            if shift.scene(self.device.shot()) != 'home':
                self.nav.home()
                time.sleep(1)
        for _ in range(3):
            im = self.device.shot(self.path / (name + '.png'))
            if shift.scene(im) == 'home':
                value = balance(im)
                if value == balance(self.device.shot()):
                    self.note(screen=name, sanity=value)
                    return value
            time.sleep(.9)
        raise RuntimeError('未确认首页及余额')

    def chores(self, name, task, params):
        self.note(step=name)
        events = self.core.run(task, params, timeout=240)
        details = [e.get('details', {}) for e in events if e.get('msg') == 20002]
        write_json(self.path / (name + '.json'), details)
        if task == 'Custom':
            need(any(d.get('task') in ('InfrastEnteredFlag', 'InfrastNotification') for d in details),
                 '基建入口未确认')
            collected = [d.get('result', {}).get('text') for d in details if d.get('task') == 'InfrastReward']
            key = 'base' if name == 'harvest' else 'base_final'
            self.note(**{key: collected})
            self.device.shot(self.path / (key + '.png'))
            shift.leave()
        elif task == 'Depot':
            readings = [e['details'] for e in events if e.get('what') == 'DepotInfo'
                        and e.get('details', {}).get('done') is True]
            need(readings, '缺少完整仓库回调')
            self.stocks = json.loads(readings[-1]['data'])
            write_json(self.path / 'stocks.json', self.stocks)
            self.note(stock={k: self.stocks.get(v) for k, v in (EVENT | MAIN).items()})
        else:
            self.note(**{name: [d['task'] for d in details if d.get('task')]})
        return self.home('after-' + name, returning=True)

    def fight(self, stage, count, available):
        key = f'{len(self.record["fights"])+1:02d}-{stage}'
        self.note(step='check-' + key, count=count)
        detail = plan_fight(self.nav, stage, count)
        cost = detail['displayed_cost']
        need(available <= detail['sanity'] <= available + 2, '首页与关卡理智不符')
        need(count * cost <= available, '批次超过本轮剩余预算')
        self.device.shot(self.path / (key + '.png'))
        params = proxy.build_params('', count)
        need(params['medicine'] == params['stone'] == 0 and not params['use_sanity_potion']
             and params['series'] == 1 and not params['stage'], '代理参数异常')
        self.note(step='fight-' + key, detail=detail)
        evidence = []
        def collect(e):
            if e.get('what') not in ('StageDrops', 'FightTimes', 'SanityBeforeStage'):
                return
            evidence.append(e)
            write_json(self.path / (key + '.json'), dict(params=params, detail=detail, events=evidence))
            summary = proxy.verify_runs(evidence, stage, count, final=False)
            if e.get('what') in ('FightTimes', 'StageDrops'):
                self.note(current=summary)
            need(not summary['issues'], str(summary['issues']))
        events = self.core.run('Fight', params, timeout=proxy.timeout_for(count), event_hook=collect)
        summary = proxy.verify_runs(events, stage, count)
        summary['cost'] = cost
        self.record['fights'].append(summary)
        for e in evidence:
            if e.get('what') != 'StageDrops':
                continue
            for item in e['details'].get('drops', []):
                token = item.get('itemId')
                if token in self.stocks and type(item.get('quantity')) is int:
                    self.stocks[token] += item['quantity']
        totals = self.record['drops']
        for item, qty in summary['drops'].items():
            totals[item] = totals.get(item, 0) + qty
        self.note(step='settled-' + key, spent=self.record['spent'] + cost * summary['verified'],
                  current=None, drops=totals)
        need(summary['verified'] == count and not summary['issues'], '代理未核实，不重试')
        remaining = self.home('after-' + key, returning=True)
        need(remaining >= detail['sanity'] - cost * count, '余额低于预期')
        return remaining

    def finish(self, ap):
        if self.record['fights'] and base_notice(self.device.shot()):
            ap = self.chores('last-harvest', 'Custom', {'task_names': ['InfrastBegin']})
        self.note(state='done', step='home', remaining=ap, finished=now())

    def execute(self, *, prior_budget=0):
        self.note(step='start')
        try:
            limit = remaining_budget(prior_budget)
            self.note(prior_budget=prior_budget, budget=limit)
            self.note(initial=self.home('start'))
            # Only run the collection entry. The existing 243 job owns staffing.
            self.chores('harvest', 'Custom', {'task_names': ['InfrastBegin']})
            ap = self.chores('award', 'Award', AWARD.copy())
            activity = None
            if ap >= 6:
                ap = self.chores('depot', 'Depot', {})
            while ap >= 6 and limit - self.record['spent'] >= 6:
                clock = dt.datetime.fromisoformat(now())
                if activity is None:
                    self.note(step='event-check')
                    self.nav.terminal()
                    checks = []
                    for i in range(2):
                        self.device.guard()
                        image = self.device.shot(self.path / f'terminal-{i}.png')
                        checks.append(event_status(self.vision.texts(image), clock))
                    self.note(event_checks=checks)
                    self.nav.home()
                    ap = self.home('after-terminal')
                    need(checks[0] == checks[1] and checks[0] != 'review',
                         '活动入口待核实，先查活动掉落与库存，暂不刷常驻关')
                    activity = checks[0]
                    continue
                live = rerun_event.OPEN <= clock < rerun_event.CLOSE
                if live != (activity == 'UR'):
                    activity = None
                    continue
                budget = min(ap, limit - self.record['spent'])
                choice = choose(budget, self.stocks, proxy.load_progress(), live)
                need(choice is not None, '没有已验证且能负担的材料关')
                stage, count, _ = choice
                if live and stage.startswith('UR-'):
                    count = min(count, int((rerun_event.CLOSE - clock).total_seconds() // 240))
                    if not count:
                        break
                ap = self.fight(stage, count, ap)
            if self.record['fights']:
                ap = self.chores('post', 'Award', AWARD.copy())
            self.finish(ap)
        except Exception as exc:
            self.note(state='stopped', error=str(exc))
            if not isinstance(exc, InterruptedError) and not shift.busy() and startup.foreground(self.device) == startup.GAME:
                self.device.shot(self.path / 'stopped.png')
            raise
        finally:
            self.core.close()


RETRY_DELAY = 180
MAX_ATTEMPTS = 3
RETRY_MESSAGES = frozenset(('模拟器正在使用，让行', '其他任务占用模拟器，本轮让行'))


def retryable(exc):
    """Only contention before any battle is retried; never a stop or a paid start."""
    if isinstance(exc, InterruptedError):
        return False
    if isinstance(exc, TaskBusy):
        return True
    return isinstance(exc, RuntimeError) and str(exc) in RETRY_MESSAGES


def prior_spent(folder):
    """Only allow an automatic retry if the previous pass never entered Fight."""
    try:
        record = read_json(folder / 'result.json', {}) if folder.exists() else {}
        # A crash may leave callback evidence without an updated result.
        if next(folder.glob('[0-9][0-9]-*.json'), None) is not None:
            return True
    except (OSError, ValueError):
        # An unreadable result cannot prove that no sanity was spent.
        return True
    if not isinstance(record, dict):
        return True
    # spent and fights are committed at batch end, not at the first paid start.
    return (any(record.get(k) for k in ('fights', 'spent', 'current', 'prior_budget'))
            or str(record.get('step', '')).startswith(('fight-', 'settled-')))


def archive_attempt(folder, number, error):
    """Keep the stopped attempt beside a fresh slot folder for later review."""
    target = folder.with_name(f'{folder.name}.attempt-{number:02d}')
    if target.exists():
        raise OSError(f'已有历史尝试目录：{target}')
    folder.rename(target)
    write_json(target / 'attempt.json',
               dict(attempt=number, at=now(), error=str(error)))
    return target


def retry_wait(seconds):
    deadline = time.monotonic() + seconds
    while True:
        check_stop()
        need(not (ROOT / 'PAUSE').exists(), '早晚托管已暂停')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(2.0, remaining))


def attempt_once(folder):
    """One care pass on the current slot folder (the pre-0.9.68 body of run)."""
    idle()
    with acquire_slot(), DeviceLock():
        idle()
        need(not task_running(DATA), '已有任务')
        if folder.exists():
            print('本时段已有执行记录，不重复操作', folder, flush=True)
            return
        profile = settings().get('mumu', {})
        need(profile.get('index') == 0 and profile.get('name') == '明日方舟'
             and settings().get('device') == SERIAL, 'MuMu 配置已变')
        need((ROOT / 'account.png').is_file() and (ROOT / 'digits.png').is_file(), '缺少本机账号或理智模板')
        shift.setup()
        shift.scheduled = True
        shift.b.d = d = LocalDevice(launch=True)
        need(d.serial == SERIAL, '串号不符')
        shift.b.v = v = Vision()
        ready(d, v)
        d.guard()
        balance(d.shot())
        folder.mkdir(exist_ok=False)
        Routine(folder, d, v).execute()


def run():
    need(__debug__, '请勿使用优化模式运行')
    arm_stop_threshold(time.time_ns())
    started = now()
    folder = ROOT / slot(dt.datetime.fromisoformat(started))
    # A preflight record must not reserve the result directory, which guards
    # against repeating an already-started batch. Hold only this slot over retries.
    starts = ROOT / 'starts'
    with TaskLock(starts / f'{folder.name}.lock'):
        if folder.exists():
            print('本时段已有执行记录，不重复操作', folder, flush=True)
            return
        identity = make_identity('care', folder.name, started=started)
        def publish(state, attempt, error=''):
            try:
                write_json(starts / f'{folder.name}.json',
                           dict(identity, state=state, updated=now(), attempt=attempt,
                                error=str(error)[:240]))
            except OSError as exc:
                print('日常启动记录写入失败', exc, flush=True)

        attempt = 0
        try:
            # Older versions could archive a partially settled batch as idle.
            for history in ROOT.glob(folder.name + '.attempt-*'):
                need(not (history.is_dir() and prior_spent(history)),
                     f'本时段历史尝试有作战记录，请核对结算和预算：{history.name}')
            for attempt in range(1, MAX_ATTEMPTS + 1):
                publish('starting', attempt)
                try:
                    attempt_once(folder)
                except Exception as exc:
                    if (attempt >= MAX_ATTEMPTS or not retryable(exc)
                            or prior_spent(folder)):
                        raise
                    print(now(), f'本轮因设备占用停止（{exc}），'
                          f'{RETRY_DELAY} 秒后第 {attempt + 1} 次尝试', flush=True)
                    if folder.exists():
                        try:
                            archive_attempt(folder, attempt, exc)
                        except OSError:
                            raise exc
                    publish('retry', attempt + 1, exc)
                    retry_wait(RETRY_DELAY)
                else:
                    publish('finished', attempt)
                    return
        except (Exception, KeyboardInterrupt) as exc:
            publish('stopped', attempt, exc)
            raise


if __name__ == '__main__':
    if sys.argv[1:] != ['run']:
        raise SystemExit('用法：python -X utf8 care.py run')
    run()
