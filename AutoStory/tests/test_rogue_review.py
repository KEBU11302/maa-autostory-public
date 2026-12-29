"""Synthetic callback histories. No screenshots, device or network required."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autostory import rogue_review as rr, review_page


def callback(what, **details):
    return dict(msg=20003, taskchain='Roguelike', taskid=1, what=what, details=details,
                time='2026-12-25T16:10:00+08:00')


def task(name, **details):
    return dict(msg=20002, taskchain='Roguelike', taskid=1,
                details=dict(task='Sami@Roguelike@' + name, **details))


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding='utf8')


STAGE = callback('StageInfo', name='甲')
END = callback('RoguelikeCombatEnd')
WIN = task('MissionCompletedFlag')
LOSS = task('MissionFailedFlag')
SETTLED = callback('RoguelikeSettlement', difficulty=6, game_pass=True)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def record(self, *events, theme='sami', run='a'):
        path = self.base / theme / (run * 32)
        path.mkdir(parents=True)
        (path / 'events.ndjson').write_text(
            '\n'.join(e if isinstance(e, str) else json.dumps(e) for e in events), encoding='utf8')
        return path

    def review(self, theme='sami'):
        return rr.review(self.base, theme)

    def test_boss_settlement_is_not_a_stage_flag(self):
        self.record(STAGE, END, SETTLED)
        data = self.review()
        self.assertEqual((data['cleared'], data['settled'], data['wins'], data['pending']), (1, 1, 0, 1))

    def test_unsettled_difficulty_never_inferred_from_target(self):
        folder = self.record(STAGE, END, LOSS)
        save(folder / 'params.json', {'difficulty': 13})
        data = self.review()
        self.assertEqual(data['incomplete'], 1)
        self.assertIsNone(data['recent'][0]['difficulty'])

    def test_duplicate_and_conflicting_flags(self):
        self.record(STAGE, END, WIN, WIN, STAGE, END, LOSS, WIN, STAGE, LOSS)
        row = self.review()
        self.assertEqual((row['wins'], row['losses'], row['pending']), (1, 0, 2))
        self.assertIsNone(row['loss_pct'])

    def test_malformed_line_never_bridges_unrelated_outcomes(self):
        self.record(STAGE, END, '{', WIN, {'details': []}, 'null', dict(STAGE, details={}), task('StageInfo'),
                    STAGE, END, dict(LOSS, taskchain='Fight'), WIN, '{"cut')
        row = self.review()
        self.assertEqual((row['wins'], row['losses'], row['pending']), (1, 0, 1))

    def test_multiple_resume_segments_merge_without_replaying_parents(self):
        first = self.record(task('StartExplore'), STAGE, END, WIN)
        save(first / 'params.json', {'core_char_list': [{'name': '主力'}]})
        middle = self.record(run='b')
        save(middle / 'resumed.json', {'run_id': first.name})
        last = self.record(STAGE, END, WIN, SETTLED, run='c')
        save(last / 'resumed.json', {'run_id': middle.name})
        row = self.review()
        self.assertEqual((row['settled'], row['wins'], row['incomplete']), (1, 2, 0))
        self.assertEqual(row['setups'][0]['difficulty'], 6)
        self.assertEqual(row['setups'][0]['opener'], '主力')

    def test_cyclic_or_branched_history_never_inflates_settlements(self):
        first = self.record(STAGE, END, WIN)
        second = self.record(STAGE, END, LOSS, SETTLED, run='b')
        save(second / 'resumed.json', {'run_id': first.name})
        save(first / 'resumed.json', {'run_id': second.name})
        self.assertEqual(self.review()['settled'], 0)
        (first / 'resumed.json').unlink()
        third = self.record(STAGE, END, WIN, run='c')
        save(third / 'resumed.json', {'run_id': first.name})
        row = self.review()
        self.assertEqual((row['wins'], row['losses'], row['settled']), (2, 1, 0))

    def test_duplicate_settlement_not_counted_as_clear(self):
        self.record(STAGE, END, WIN, SETTLED, SETTLED)
        self.assertEqual(self.review()['cleared'], 0)

    def test_manual_result_requires_matching_stage_and_local_evidence(self):
        folder = self.record(STAGE)
        proof = dict(stage='甲', success=True, evidence='manual-victory.png')
        save(folder / 'manual_result.json', proof)
        self.assertEqual(self.review()['manual'], 0)
        (folder / proof['evidence']).touch()
        row = self.review()
        self.assertEqual((row['manual'], row['wins'], row['pending']), (1, 0, 0))
        save(folder / 'manual_result.json', dict(proof, stage='乙'))
        self.assertEqual(self.review()['manual'], 0)

    def test_same_battle_across_two_failure_flags_counted_once(self):
        self.record(STAGE, END, LOSS, dict(SETTLED, details={'game_pass': False}),
                    task('MissionFailedFlag2'), theme='blackflow')
        self.assertEqual(self.review('blackflow')['losses'], 1)
        self.assertEqual(self.review()['losses'], 0)

    def test_deployment_warning_requires_aligned_runs(self):
        folder = self.record(STAGE, END, LOSS, theme='blackflow')
        battle = dict(name='甲', at=STAGE['time'], voided=[2])
        save(folder / 'result.json', dict(aligned=True, battles=[battle]))
        self.assertEqual(self.review('blackflow')['voided'], 1)
        save(folder / 'result.json', dict(aligned=True, battles=[dict(battle, at='different')]))
        self.assertEqual(self.review('blackflow')['voided'], 0)

    def test_hidden_rates_for_small_or_incomplete_samples(self):
        self.record(*([STAGE, END, WIN] * 2 + [STAGE, END, LOSS]))
        self.assertEqual(self.review()['loss_pct'], 33.3)
        self.record(*([STAGE, END] * 3), run='b')
        self.assertIsNone(self.review()['loss_pct'])

    def test_historical_limit_and_no_untrusted_directories(self):
        self.record(STAGE, END, WIN, run='z')
        self.record(STAGE, END, LOSS)
        self.record(STAGE, END, LOSS, run='b')
        with patch.object(rr, 'LIMIT', 1):
            row = self.review()
        self.assertEqual((row['omitted'], row['segments'], row['losses']), (1, 1, 1))

    def test_only_exhausted_retry_followed_by_same_task_chain_error(self):
        path = self.record(task('NextLevel', result={'text': '新楼层'}))
        log = path / 'maa/debug/asst.log'
        log.parent.mkdir(parents=True)
        def line(prefix, taskid=1, **kw):
            return '| ' + prefix + ' ' + json.dumps(dict(taskchain='Roguelike', taskid=taskid, **kw))
        rows = [line('', cur_task=rr.NEXT, details={'retry_times': 20, 'cur_retry': 20}),
                line('SubTaskCompleted', subtask='RoguelikeDebugTask'),
                line('SubTaskError', pre_task=rr.NEXT), line('TaskChainError', taskid=2)]
        log.write_text('\n'.join(rows))
        self.assertEqual(self.review()['incidents'], [])
        rows[-1] = line('TaskChainError')
        log.write_text('\n'.join(rows))
        self.assertFalse(self.review()['incidents'][0]['resumed'])
        save(self.record(STAGE, run='b') / 'resumed.json',
             dict(run_id=path.name, level_retry=True, floor='新楼层'))
        self.assertTrue(self.review()['incidents'][0]['resumed'])
        rows.insert(1, line('SubTaskCompleted', subtask='ProcessTask'))
        log.write_text('\n'.join(rows))
        self.assertFalse(self.review()['incidents'])

    def test_escape_names_and_keep_device_id_out_of_html(self):
        stage = dict(callback('StageInfo', name='<script>'), uuid='private-device')
        self.record(stage, END, LOSS)
        page = review_page.render(self.base)
        self.assertIn('&lt;script&gt;', page)
        self.assertNotIn('<script>', page)
        self.assertNotIn('private-device', page)
        self.assertIn('还没有可复盘', page)
        self.assertFalse((self.base / 'ops').exists())

    def test_guard_checks_do_not_imply_win_or_skill_activation(self):
        folder = self.record(STAGE, END)
        guard = [callback('SamiFormationGuard', confirmed=True),
                 callback('SamiSkillGuard', confirmed=False)]
        (folder / 'guard.ndjson').write_text('\n'.join(map(json.dumps, guard)), encoding='utf8')
        row = self.review()
        self.assertEqual((row['checks'], row['unconfirmed'], row['wins']), (2, 1, 0))

    def test_no_priority_on_an_unrepresentative_sample(self):
        self.record(*([STAGE, END, LOSS] * 3 + [STAGE, END] * 4))
        self.assertNotIn('优先复查', review_page.render(self.base))
        self.record(*([STAGE, END, WIN] * 2), run='b')
        self.assertIn('优先复查 甲', review_page.render(self.base))

    def test_same_opening_level_and_unique_stage_only(self):
        theme = 'mizuki'
        def add(run, level, name, repeats=1):
            end = callback('RoguelikeSettlement', difficulty=level, game_pass=False)
            folder = self.record(task('StartExplore'), *([STAGE, END, LOSS]*repeats), end,
                                 run=run, theme=theme)
            save(folder/'params.json', dict(theme='Mizuki', core_char_list=[dict(name=name)]))
        for run in 'abc':
            add(run, 5, '主力')
        add('d', 6, '主力')
        add('e', 5, '其他')
        add('f', 5, '主力', 2)
        self.assertEqual(self.review(theme)['focus'], [])
        add('1', 5, '主力')
        row, = self.review(theme)['focus']
        self.assertEqual((row['name'], row['opener'], row['difficulty'], row['losses']),
                         ('甲', '主力', 5, 4))
