import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock

import server
import worker
from autostory import active_event as event
from autostory.common import write_json
from autostory.campaign import catalogue, permanent_book
from autostory.event_tutorial import battle_state, cards_visible, fixed_squad
from autostory.recovery import story_action


class EventRetryAccountingTests(unittest.TestCase):
    def setUp(self):
        self.failed=dict(phase='formal_failed',sanity_reserved=15,start_task='BattleStartRaid',
                         start_event=dict(msg=20002,details=dict(task='BattleStartRaid')),evidence='settlement')
        self.attempts=[self.failed,dict(phase='verified',sanity_reserved=15,result='four_star')]
        self.ledger=dict(count=2,sanity=5,stages={'EX-1:raid':dict(attempts=self.attempts)})
        self.state=dict(mode='raid',results={'EX-1':dict(code='EX-1',mode='raid',state='cleared',stars=4)},
                        budget=self.ledger)
        self.costs={'EX-1':15,'EX-2':20}
        mock=patch.object(event,'log')
        mock.start()
        self.addCleanup(mock.stop)

    def test_completed_loss_is_separate_once(self):
        for _ in range(2):
            event.carry_completed_losses(self.state,self.costs)
            self.assertEqual((self.ledger['count'],self.ledger['sanity']),(1,20))
            self.assertEqual(len(self.attempts),2)
            self.assertEqual(self.ledger['settled_retries'],{'EX-1:raid:0':15})

    def test_not_started_unconfirmed_wrong_mode_and_released_never_credited(self):
        for change in [dict(game_result='not_started'),dict(sanity_released=15),
                       dict(start_task='BattleStartNormal'),dict(phase='formal_started'),
                       dict(start_event={}),dict(sanity_reserved=12)]:
            self.attempts[0]=dict(self.failed,**change)
            event.carry_completed_losses(self.state,self.costs)
            self.assertEqual((self.ledger['count'],self.ledger['sanity']),(2,5))

    def test_no_retry_without_a_later_verified_clear(self):
        self.attempts.reverse()
        event.carry_completed_losses(self.state,self.costs)
        self.assertEqual(self.ledger['sanity'],5)

    def test_overcredit_is_blocked(self):
        self.ledger['sanity']=20
        with self.assertRaises(RuntimeError):
            event.carry_completed_losses(self.state,self.costs)


def label(text, x, y):
    return dict(text=text, x=x, y=y, score=.99)


class EventRecognition(unittest.TestCase):
    def test_event_action_is_dedicated(self):
        self.assertEqual(('run-event', 'UR', []), server.parse_action_request(
            dict(action='run-event', chapter='5', times=37, mode='raid')))
        self.assertEqual(worker.build_parser().parse_args(['run-event']).action,'run-event')

    def test_time_boundary(self):
        event.require_open(event.OPEN)
        with self.assertRaises(RuntimeError):
            event.require_open(event.CLOSE)
        with self.assertRaises(RuntimeError):
            event.require_open(event.OPEN-event.timedelta(seconds=1))

    def test_regular_campaign_excludes_temporary_maps(self):
        book = catalogue()
        permanent = permanent_book(book)
        self.assertNotIn('DS', permanent['profiles'])
        self.assertNotIn('DS-1:normal', permanent['stages'])
        self.assertIn('DS-1:normal', book['stages'])
        self.assertIn('5-1:normal', permanent['stages'])

    def test_active_binding(self):
        from autostory.jobs import Catalog
        c = Catalog()
        self.assertEqual(c.code('act56side_01'), 'DS-1')
        self.assertIsNone(c.code('act1dp_s01'))
        self.assertEqual(c.costs['DS-1'], 9)

    def test_no_other_screen_as_banner(self):
        texts = [label('终端',967,160),label('仓库',1195,620),label('星星不愿人睡',1145,221)]
        self.assertTrue(event.banner(texts))
        self.assertFalse(event.banner(texts[1:]))
        self.assertFalse(event.banner(texts[:2]+[label('星星不愿入睡',410,221)]))

    def test_map_requires_controls_and_matching_zone(self):
        tabs = [label('美梦时间',955,688),label('嬉闹惊梦',1120,688)]
        normal = label('DS-ST-1',214,285)
        ex = label('DS-EX-7',112,267)
        self.assertIsNone(event.current_zone([normal,ex]))
        self.assertIsNone(event.current_zone(tabs+[normal,ex]))
        self.assertEqual(event.current_zone(tabs+[normal]), 'DS')
        self.assertEqual(event.current_zone(tabs+[ex]), 'DS-EX')

    def test_skip_only_exact_stage(self):
        texts = [label('自动OFF跳过',1143,50),label('是否跳过剧情？',640,460),
                 label('DS-3 兔子洞 行动后',640,250)]
        self.assertEqual(story_action(texts,'DS-3'), 'skip')
        self.assertEqual(story_action(texts,'DS-2'), 'unknown')
        self.assertIsNone(story_action(texts,'5-1'))
        self.assertIsNone(story_action(texts,'DS-ST-4'))
        self.assertEqual(story_action(texts[:1],'DS-3'),'open')

    def test_tutorial_requires_distinct_cards(self):
        self.assertEqual(battle_state([label('2/6',560,25)]),2)
        self.assertIsNone(battle_state([label('3/16',560,25)]))
        self.assertFalse(cards_visible([label('18',1100,610),label('24',1103,608)]))
        self.assertTrue(cards_visible([label('18',1100,610),label('24',1223,608)]))
        self.assertFalse(fixed_squad([label('开始',1100,495),label('行动',1100,546)]))

    def test_dialogue_without_speaker_and_late_reward(self):
        from autostory.event_tutorial import has_dialogue,leave_tutorial
        self.assertTrue(has_dialogue([label('A.AIFF',145,485),label('闹钟已经响了',593,528)]))
        self.assertFalse(has_dialogue([label('剩余可放置角色：8',1010,561)]))
        settled = [label('DS-TR-1',195,90),label('行动结束',200,161)]
        tabs = [label('美梦时间',955,688),label('嬉闹惊梦',1120,688)]
        nav=Mock()
        nav.observe.side_effect=[(None,settled),(None,tabs)]
        nav.v.match.return_value=True
        nav.find.return_value=dict(code='DS-TR-1',mode='normal',stars=3,state='cleared')
        with tempfile.TemporaryDirectory() as folder, patch('autostory.event_tutorial.guard'), patch('autostory.event_tutorial.log'):
            leave_tutorial(nav,Path(folder)/'frames')
            self.assertTrue((Path(folder)/'result.json').exists())
        nav.d.tap.assert_called_once_with(1255,180,1.6)
        nav.close_detail.assert_called_once_with()

    def test_ambiguous_sanity(self):
        self.assertIsNone(event.read_sanity(['1/7', '203/206']))
        self.assertIsNone(event.read_sanity(['+120','-9']))
        self.assertEqual(event.read_sanity(['-9','8/206']),8)

    def test_raid_needs_own_four_stars(self):
        row = dict(code='DS-EX-2',mode='normal',stars=3,state='cleared')
        self.assertFalse(event.full_clear(row,'DS-EX-2','raid'))
        row.update(mode='raid')
        self.assertFalse(event.full_clear(row,'DS-EX-2','raid'))
        row.update(stars=4)
        self.assertTrue(event.full_clear(row,'DS-EX-2','raid'))


class EventRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name, replacement in (('DATA',self.root), ('check_stop',Mock()), ('log',Mock()),
                                  ('require_open',Mock()), ('assert_execution_unlocked',Mock()),
                                  ('foreground',Mock(return_value=event.GAME))):
            handle = patch.object(event,name,replacement)
            handle.start()
            self.addCleanup(handle.stop)
        self.file = event.campaign_path('DS','normal')
        self.box = dict(done=True,own_opers=[dict(name='A',own=True,id='one')],syncTime='a')
        write_json(self.root/'operators.json', self.box)
        self.nav, self.runner = Mock(), Mock()
        self.nav.find.return_value = dict(code='DS-1',mode='normal',stars=0,state='uncleared',
                                          cost=9,texts=['8/206'])
        self.state = dict(group='DS',mode='normal',budget=dict(sanity=108,count=1,limit=8,
                          practice_count=1,practice_limit=None),results={})

    def test_do_not_dispatch_when_sanity_is_short(self):
        with self.assertRaises(event.InsufficientSanity):
            event.push(self.nav, self.runner, 'DS','normal',1,1)
        self.runner.run.assert_not_called()
        self.assertEqual(event.read_json(self.file)['budget']['sanity'],117)

    def test_never_repeat_unconfirmed_paid_start(self):
        for phase in ('formal_reserved','formal_started','mode_mismatch'):
            self.state['budget']['stages'] = {'DS-1:normal':dict(practice_count=1,candidate_limit=None,
                attempts=[dict(phase=phase,job_id=5)])}
            write_json(self.file, self.state)
            with self.assertRaisesRegex(RuntimeError,'未核实'):
                event.push(self.nav, self.runner, 'DS','normal',1,1)
        self.nav.find.assert_not_called()
        self.runner.run.assert_not_called()

    def test_only_pending_and_separate_raid(self):
        self.state['results']['DS-1'] = dict(code='DS-1',mode='normal',stars=3,state='cleared')
        write_json(self.file,self.state)
        self.assertEqual(event.remaining('DS','normal'),list(range(2,9)))
        self.assertEqual(event.remaining('DS-EX','raid'),list(range(1,9)))
        event.push(self.nav,self.runner,'DS','normal',1,1)
        self.nav.find.assert_not_called()
        self.assertEqual(event.read_json(self.file)['budget']['sanity'],108)

    def test_wrong_cost_is_never_accepted(self):
        self.nav.find.return_value.update(cost=8,texts=['206/206'])
        with self.assertRaisesRegex(RuntimeError,'消耗'):
            event.push(self.nav,self.runner,'DS','normal',1,1)
        self.runner.run.assert_not_called()

    def test_recovery_checks_exact_paid_callback_and_never_dispatches(self):
        import hashlib
        from autostory.common import read_json
        job = self.root/'jobs/123.json'
        write_json(job,dict(test=True))
        write_json(self.root/'trial.json',dict(code='DS-1',mode='normal',result='three_star',
            job=123,at='02',sha256=hashlib.sha256(job.read_bytes()).hexdigest()))
        attempt=dict(phase='formal_started',job_id=123,job_sha='a',team_sha='b',at='01',
                     sanity_reserved=9,start_task='BattleStartNormal',
                     start_event=dict(time='03',msg=20002,details=dict(task='BattleStartExercise')))
        self.state.update(code='DS-1')
        self.state['budget']['stages']={'DS-1:normal':dict(practice_count=1,candidate_limit=None,
                                                    attempts=[attempt])}
        write_json(self.file,self.state)
        with self.assertRaisesRegex(RuntimeError,'凭据'):
            event.verify_open_result(self.nav,self.runner)
        self.nav.d.shot.assert_not_called()
        attempt['start_event']['details']['task']='BattleStartNormal'
        write_json(self.file,self.state)
        self.nav.v.texts.return_value=[label('DS-1',200,82),label('演习结束',133,200)]
        with self.assertRaisesRegex(RuntimeError,'未核实'):
            event.verify_open_result(self.nav,self.runner)
        self.runner.result.assert_not_called()
        self.nav.v.texts.return_value=[label('DS-1',200,82),label('行动结束',133,200)]
        self.nav.find.return_value.update(stars=3,state='cleared',evidence='detail.png')
        self.runner.result.return_value=True
        event.verify_open_result(self.nav,self.runner)
        event.verify_open_result(self.nav,self.runner)
        self.runner.run.assert_not_called()
        self.runner.result.assert_called_once_with('DS-1',False,'normal')
        record=read_json(self.file)
        self.assertEqual(record['budget']['sanity'],108)
        self.assertEqual(record['results']['DS-1']['stars'],3)
        self.assertFalse(event.pending_formals())

    def test_event_chain_stops_before_resource_choice(self):
        write_json(self.root/'events/act56side_stories/DS-TR-1/result.json',dict(completed=True))
        with patch.object(event,'enter_zone') as enter, patch.object(event,'push') as push:
            push.side_effect=event.InsufficientSanity('DS-1 理智不足')
            result=event.run_event(self.nav,self.runner)
        self.assertEqual(result['state'],'budget_exhausted')
        enter.assert_called_once_with(self.nav,'DS')
        push.assert_called_once_with(self.nav,self.runner,'DS','normal',1,8)
        self.nav.d.tap.assert_not_called()

    def test_route_restarts_with_exact_missing_variant(self):
        for group,mode in event.ROUTE:
            rows={g:dict(code=g,mode=mode,state='cleared',stars=3 if mode=='normal' else 4)
                  for g in catalogue()['profiles'][group]['codes']}
            if mode=='raid':
                del rows['DS-EX-6']
            write_json(event.campaign_path(group,mode),dict(group=group,mode=mode,results=rows))
        for node in ('DS-TR-1','DS-ST-3'):
            write_json(self.root/'events/act56side_stories'/node/'result.json',dict(completed=True))
        with patch.object(event,'enter_zone') as enter,patch.object(event,'push') as push:
            push.side_effect=event.InsufficientSanity('DS-EX-6 理智不足')
            event.run_event(self.nav,self.runner)
        enter.assert_called_once_with(self.nav,'DS-EX')
        push.assert_called_once_with(self.nav,self.runner,'DS-EX','raid',6,8)

    def test_raid_prefers_same_stage_proof(self):
        path=event.campaign_path('DS-EX','normal')
        row=dict(code='DS-EX-2',mode='normal',stars=3,state='cleared')
        attempts=[dict(job_id=3,phase='practice_failed'),dict(job_id=7,phase='verified',result='three_star')]
        write_json(path,dict(results={'DS-EX-2':row},budget={'stages':{'DS-EX-2:normal':dict(attempts=attempts)}}))
        jobs=[dict(id=i,match=dict(needs_support=(i==7))) for i in (3,5,7)]
        self.assertEqual([j['id'] for j in sorted(jobs,key=event.raid_priority('DS-EX-2'))],[7,5,3])
        self.assertEqual([j['id'] for j in sorted(jobs,key=event.raid_priority('DS-EX-3'))],[3,5,7])

    def test_skill_rejection_scope_and_refresh(self):
        known=event.RejectedSkills(self.box)
        doc=dict(opers=[dict(name='A',skill=3,requirements=dict(skill_level=10))])
        exc=NS(failure_kind='formation_rejected',game_result='not_started',recovered=True,evidence=self.root)
        write_json(self.root/'before.json',dict(proof=dict(rejected=dict(details=dict(
            opers={'A':[dict(name='A',reason='Unavailable')]}))),events=[dict(
            what='BattleFormationOperUnavailable',details=dict(oper_name='A',requirement_type='skill_level'))]))
        known.remember(doc,exc)
        self.assertTrue(event.RejectedSkills(self.box).reason(doc))
        self.assertFalse(event.RejectedSkills(dict(self.box,syncTime='b')).reason(doc))
        doc['opers'][0]['skill']=2
        self.assertFalse(known.reason(doc))
        doc['opers'][0].update(skill=3,requirements=dict(skill_level=7))
        self.assertFalse(known.reason(doc))
