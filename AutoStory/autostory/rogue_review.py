"""Read-only cross-run analysis. Never change the runner's strategy or state."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from .rogue_evidence import key, summarize, trial_ready

LIMIT = 120
THEMES = {'sami': '银凇止境', 'blackflow': '黑流树海', 'phantom': '傀影与猩红孤钻',
          'mizuki': '水月与深蓝之树', 'sarkaz': '萨卡兹的无终奇语', 'jiegarden': '界园志异'}
THEME_IDS = {t.lower(): t for t in ('Sami', 'BlackFlow', 'Phantom', 'Mizuki', 'Sarkaz', 'JieGarden')}
RUN = re.compile(r'[a-f0-9]{32}')
NEXT = 'Sami@Roguelike@NextLevel'


def _read(path, limit=262144, *, tail=False):
    """Never scan a full core log or parse a truncated batch as complete."""
    try:
        with path.open('rb') as stream:
            if tail:
                stream.seek(max(0, stream.seek(0, 2) - limit))
            raw = stream.read(limit + 1)
        if len(raw) <= limit:
            return raw.decode('utf-8-sig', 'replace')
    except OSError:
        pass
    return ''


def _object(text):
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _name(text):
    return text.strip()[:64] if isinstance(text, str) else ''


def _events(text):
    """Break attribution on a damaged line rather than pairing across it."""
    for line in text.splitlines():
        if not line.strip():
            continue
        event = _object(line)
        d = event.get('details', {})
        if (not event or not isinstance(d, dict) or not isinstance(event.get('what', ''), str)
                or not isinstance(d.get('task', ''), str)
                or (key(event) == 'StageInfo' and not _name(d.get('name')))):
            yield {'msg': 20003, 'taskchain': 'Roguelike', 'what': 'StageInfoError'}
        elif event.get('taskchain') == 'Roguelike':
            yield event


def _level_retry(folder, event):
    """Require exhausted recognition, subtask and chain errors for the same task."""
    if key(event) != 'NextLevel' or type(event.get('taskid')) is not int:
        return None
    result = event['details'].get('result')
    floor = _name(result.get('text')) if isinstance(result, dict) else ''
    if not floor:
        return None
    retries = None
    failed = False
    log = _read(folder / 'maa/debug/asst.log', 65536, tail=True)
    for line in log.splitlines():
        prefix, brace, body = line.partition('{')
        if not brace:
            continue
        item = _object(brace + body)
        if item.get('taskchain') != 'Roguelike' or item.get('taskid') != event['taskid']:
            continue
        d = item.get('details')
        if item.get('cur_task') == NEXT and isinstance(d, dict):
            limit = d.get('retry_times')
            retries = limit if type(limit) is int and 0 < limit == d.get('cur_retry') else None
            failed = False
        elif prefix.endswith('| SubTaskError '):
            failed = item.get('pre_task') == NEXT
        elif prefix.endswith('| TaskChainError '):
            if failed and retries:
                return {'floor': floor, 'retries': retries, 'at': _name(event.get('time'))}
        elif prefix.endswith('| SubTaskCompleted ') and item.get('subtask') != 'RoguelikeDebugTask':
            retries, failed = None, False
    return None


def _segment(folder, theme):
    events = list(_events(_read(folder / 'events.ndjson')))
    params = _object(_read(folder / 'params.json'))
    expected = THEME_IDS[theme]
    if params.get('theme', expected) != expected:
        return None
    cores = params.get('core_char_list')
    opener = (_name(cores[0].get('name')) if isinstance(cores, list) and cores
              and isinstance(cores[0], dict) else '')
    stats = summarize(events, (), {})
    battles = stats['battles']
    checks = Counter()
    retry = None
    parent = ''
    recovered_floor = ''
    if theme != 'blackflow':
        ticket = _object(_read(folder / 'resumed.json'))
        parent = _name(ticket.get('run_id'))
    if theme == 'sami':
        if ticket.get('level_retry') is True and battles:
            recovered_floor = _name(ticket.get('floor'))
        retry = _level_retry(folder, events[-1]) if events else None
        for e in _events(_read(folder / 'guard.ndjson')):
            if key(e) in ('SamiFormationGuard', 'SamiSkillGuard'):
                checks['checks'] += 1
                checks['unconfirmed'] += e.get('details', {}).get('confirmed') is not True
        manual = _object(_read(folder / 'manual_result.json'))
        if (manual.get('success') is True and manual.get('evidence') == 'manual-victory.png'
                and battles and manual.get('stage') == battles[-1]['name']
                and battles[-1]['outcome'] == 'unknown' and not battles[-1].get('evidence')
                and (folder / 'manual-victory.png').is_file()):
            battles[-1]['outcome'] = 'manual'
    elif theme == 'blackflow':
        report = _object(_read(folder / 'result.json'))
        rows = report.get('battles')
        if (report.get('aligned') is True and isinstance(rows, list) and len(rows) == len(battles)
                and all(isinstance(r, dict) and r.get('name') == b['name'] and r.get('at') == b['at']
                        for r, b in zip(rows, battles))):
            for row, battle in zip(rows, battles):
                if isinstance(row.get('voided'), list) and row['voided']:
                    battle['voided'] = True
    return dict(parent=parent, opener=opener, battles=battles, checks=checks, retry=retry,
                run=folder.name, recovered_floor=recovered_floor,
                started=stats['started'], settlement=stats['settlement'],
                settlements=sum(key(e) == 'RoguelikeSettlement' for e in events))


def _groups(parts):
    """Follow only in-memory IDs. Count each segment once, even on a fork or cycle."""
    groups = defaultdict(list)
    children = Counter(p['parent'] for p in parts.values() if p['parent'])
    for run in parts:
        seen = set()
        root = run
        while root in parts and parts[root]['parent']:
            parent = parts[root]['parent']
            if parent in seen:
                root = min(seen)
                break
            seen.add(parent)
            root = parent
        groups[root].append(parts[run])
    for root, group in groups.items():
        good = (root in parts and not parts[root]['parent']
                and all(children[p['parent']] == 1 for p in group if p['parent'])
                and sum(p['started'] for p in group) <= 1)
        yield group, parts[root]['opener'] if good else '', good


def _rate(counts):
    total = counts['win'] + counts['loss']
    sufficient = total >= 3 and total > counts['unknown'] + counts['manual']
    return dict(wins=counts['win'], losses=counts['loss'], pending=counts['unknown'],
                manual=counts['manual'], voided=counts['voided'],
                loss_pct=round(100 * counts['loss'] / total, 1) if sufficient else None)


def review(base, theme):
    """Summarize one theme, keeping battle and exploration outcomes independent."""
    if theme not in THEMES:
        raise ValueError(theme)
    home = Path(base) / theme
    candidates = []
    try:
        for folder in home.iterdir():
            if not RUN.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            try:
                candidates.append((folder.stat().st_mtime_ns, folder))
            except OSError:
                continue
    except OSError:
        pass
    parts = {}
    for _, folder in sorted(candidates, reverse=True)[:LIMIT]:
        segment = _segment(folder, theme)
        if segment is not None:
            parts[folder.name] = segment
    stages = defaultdict(Counter)
    comparable = defaultdict(Counter)
    setups = defaultdict(Counter)
    totals = Counter()
    incidents = []
    recent = []
    settled = cleared = incomplete = 0
    for group, opener, good in _groups(parts):
        settlements = [p['settlement'] for p in group if p['settlement']]
        official = (good and sum(p['settlements'] for p in group) == 1
                    and len(settlements) == 1 and type(settlements[0].get('game_pass')) is bool)
        difficulty = None
        if official:
            settlement = settlements[0]
            settled += 1
            cleared += settlement['game_pass']
            if type(settlement.get('difficulty')) is int and settlement['difficulty'] >= 0:
                difficulty = settlement['difficulty']
        elif any(p['battles'] or p['started'] or p['settlements'] for p in group):
            incomplete += 1
        seen = Counter(_name(b['name']) for p in group for b in p['battles'])
        for part in group:
            totals.update(part['checks'])
            if part['retry']:
                resumed = good and any(child['parent'] == part['run'] and
                                       child['recovered_floor'] == part['retry']['floor']
                                       for child in group)
                incidents.append(dict(part['retry'], resumed=resumed))
            for battle in part['battles']:
                name = _name(battle['name'])
                outcome = battle['outcome']
                if opener and difficulty is not None and good and seen[name] == 1:
                    comparable[name, opener, difficulty][outcome] += 1
                for counter in (totals, stages[name], setups[opener, difficulty]):
                    counter[outcome] += 1
                    counter['voided'] += bool(battle.get('voided'))
                if outcome == 'loss':
                    recent.append(dict(at=_name(battle['at']), name=name, opener=opener,
                                       difficulty=difficulty, voided=bool(battle.get('voided'))))
    def by_time(item):
        return item['at']

    focus = [dict(name=name, opener=opener, difficulty=difficulty, **_rate(c))
             for (name, opener, difficulty), c in comparable.items()
             if trial_ready(c["win"] + c["loss"], c["loss"])
             and c["win"] + c["loss"] > c["manual"] + c["unknown"]]
    focus.sort(key=lambda row: (-row["losses"], row["wins"], row["name"], row["difficulty"]))
    return dict(theme=THEMES[theme], segments=len(parts), omitted=max(0, len(candidates) - LIMIT),
                focus=focus,
                settled=settled, cleared=cleared, incomplete=incomplete, **_rate(totals),
                checks=totals['checks'], unconfirmed=totals['unconfirmed'],
                stages=[dict(name=name, **_rate(counts)) for name, counts in sorted(
                    stages.items(), key=lambda pair: (-pair[1]['loss'], pair[1]['win'], pair[0]))],
                setups=[dict(opener=opener, difficulty=difficulty, **_rate(counts))
                        for (opener, difficulty), counts in sorted(setups.items(), key=lambda pair: (
                            pair[0][0], pair[0][1] is None, pair[0][1] or 0))],
                recent=sorted(recent, key=by_time, reverse=True)[:8],
                incidents=sorted(incidents, key=by_time, reverse=True)[:5])


def collect(data):
    return [review(data, theme) for theme in THEMES]


if __name__ == '__main__':
    from .common import DATA
    print(json.dumps(collect(DATA), ensure_ascii=False, indent=2))
