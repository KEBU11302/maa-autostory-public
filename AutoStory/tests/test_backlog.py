"""No devices, network, or live runtime. Exercise cross-chapter execution."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

import server
import worker
from autostory import backlog as b, controller
from autostory.campaign import catalogue
from autostory.common import read_json, write_json
from autostory.recovery import StateIntegrityError


def row(code, mode='raid', **fields):
    cost = catalogue()['stages'][code+':'+mode]['cost']
    return {**dict(code=code, mode=mode, state='uncleared', cost=cost, displayed_cost=cost,
                    sanity=100, stars=0), **fields}


def win(r):
    return dict(r, state='cleared', stars=4 if r['mode']=='raid' else 3)


class Backlog(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(b, 'DATA', self.root))
        self.enterContext(patch.object(controller, 'DATA', self.root))
        for name in ('log','check_stop','assert_execution_unlocked'):
            self.enterContext(patch.object(b, name))
        self.config = dict(max_sanity_per_run=60)
        self.enterContext(patch.object(b,'settings',return_value=self.config))
        self.fg = self.enterContext(patch.object(b, 'foreground', return_value=b.GAME))
        self.on_map = self.enterContext(patch.object(b, 'on_target_map', return_value=False))
        self.find = self.enterContext(patch.object(b, 'locate'))
        self.nav = Mock()
        self.nav.observe.return_value = None, []
        self.runner = Mock()
        self.runner.run.return_value = []
        write_json(self.root/'operators.json', dict(done=True, own_opers=[dict(own=True,name='A')]))

    def prepare(self, *records):
        progress = {r['code']+':'+r['mode']: r for r in records}
        write_json(self.root/'progress.json', progress)
        return progress

    def execute(self):
        return b.run_backlog(self.nav, self.runner)

    def test_global_entry_ignores_dropdown_and_repeats(self):
        self.assertEqual(('run-backlog','ALL',[]), server.parse_action_request(
            dict(action='run-backlog',chapter='5',times=49,mode='raid')))
        self.assertEqual(worker.build_parser().parse_args(['run-backlog']).action, 'run-backlog')

    def test_scope_and_order(self):
        p = self.prepare(row('DS-1','normal'), row('JT8-2'), row('R8-9'), row('M8-6'),
                         row('CW-P-1','normal'), row('HE-EX-8','normal',state='partial'),
                         win(row('5-4')), row('5-7',state='unknown'),row('5-9',state='unseen'))
        p['TL-EX-5:raid'] = dict(code='TL-EX-5',mode='raid',state='uncleared')
        targets, excluded = b.queue(catalogue(), p)
        self.assertEqual([r['code'] for r in targets], ['M8-6','R8-9','JT8-2','HE-EX-8'])
        self.assertEqual(set(excluded), {'CW-P-1:normal','TL-EX-5:raid'})

    def test_story_only_archive_has_no_battle_entry(self):
        from autostory.home_observation import navigation_regions,story_only_regions
        from autostory.startup_screens import classify
        labels = [('本章回想',79,109,158,132),('故事整合会陆续完成，',821,593,980,615),
                  ('请耐心等待',821,614,909,635),('查阅剧情',1088,604,1177,631)]
        texts = [dict(text=t,x=(x+r)/2,y=(y+b)/2,score=.99,box=[x,y,r,b]) for t,x,y,r,b in labels]
        page, regions = navigation_regions(texts)
        self.assertEqual(page,'story_only')
        self.assertEqual(len(regions),4)
        self.assertEqual(classify(texts,b.GAME,page)['state'],'ready')
        self.assertFalse(story_only_regions(texts[1:]))
        self.assertFalse(story_only_regions(texts+[dict(text='进入活动')]))
        self.assertFalse(story_only_regions(texts[:3]+[dict(texts[-1],score=.6)]))
        self.assertFalse(story_only_regions(texts+[texts[0]]))
        self.assertIn('仅可查阅剧情',str(b.ChapterEntryUnavailable('TL','时间啊，向前！',story_only=True)))

    def test_real_menu_and_shared_budget_across_groups(self):
        first, second, third = row('M8-6'), row('R8-9'), row('HE-EX-8','normal')
        p = self.prepare(third, second, first)
        self.find.side_effect = [first, win(second), third]
        def run(group, *, target, box, budget_state, **kwargs):
            self.assertTrue(kwargs['pending_only'] and kwargs['current_map'] and kwargs['check_balance'])
            key = ':'.join(target)
            p[key] = win(p[key])
            budget_state['count'] += 1
            budget_state['sanity'] -= p[key]['cost']
            self.runner.campaign_checkpoint()
            write_json(self.root/'progress.json',p)
            return [dict(result='ok')]
        self.runner.run.side_effect = run
        result = self.execute()
        self.assertEqual(result['state'], 'done')
        self.assertEqual(self.nav.enter.call_args_list, [call('8'),call('HE-EX')])
        self.assertEqual(self.runner.run.call_count, 2)
        self.assertEqual(result['summary']['backlog']['verified'],3)
        self.assertEqual(read_json(self.root/'backlog.json')['budget']['sanity'],22)
        self.nav.collect_activity_progress.assert_not_called()
        self.assertFalse((self.root/'chapter-checkpoint.json').exists())

    def test_confirmed_full_does_not_search_or_fight(self):
        stage = row('M8-6')
        self.prepare(stage)
        self.on_map.return_value = True
        self.find.return_value = win(stage)
        self.assertEqual(self.execute()['state'],'done')
        self.runner.run.assert_not_called()
        self.nav.enter.assert_not_called()

    def test_entry_unavailable_does_not_cancel_next_group(self):
        self.prepare(row('EP-EX-8'), row('HE-EX-8','normal'))
        self.nav.enter.side_effect = [b.ChapterEntryUnavailable('EP','EP'), None]
        self.find.return_value = win(row('HE-EX-8','normal'))
        out = self.execute()
        self.assertEqual(out['state'],'partial')
        self.assertEqual(out['summary']['backlog']['verified'],1)
        self.assertIn('EP-EX-8:raid',out['summary']['backlog']['blocked'])

    def test_empty_outcomes_never_prove_success(self):
        self.prepare(row('M8-6'))
        self.find.return_value = row('M8-6')
        out = self.execute()
        self.assertEqual(out['state'],'partial')
        self.assertEqual(out['summary']['backlog']['verified'],0)

    def test_low_sanity_continues_to_cheaper_stage_only(self):
        self.prepare(row('M8-6'), row('JT8-2'), row('TL-EX-6','normal'))
        self.find.side_effect = [row('M8-6',sanity=16), row('TL-EX-6','normal',sanity=16)]
        out = self.execute()
        self.assertEqual(out['state'],'budget_exhausted')
        self.assertEqual(self.runner.run.call_count,1)
        self.assertEqual(self.runner.run.call_args.kwargs['target'],('TL-EX-6','normal'))
        self.assertEqual(len(out['summary']['backlog']['deferred']),2)

    def test_try_other_stage_before_returning_to_yielded_candidate(self):
        first, second = row('M8-6'),row('R8-9')
        self.prepare(first,second)
        self.find.side_effect = [first,second,first]
        self.runner.run.side_effect = [[dict(result='deferred')],[],[]]
        self.execute()
        calls = self.runner.run.call_args_list
        self.assertEqual([c.kwargs['target'][0] for c in calls],['M8-6','R8-9','M8-6'])
        self.assertEqual([c.kwargs['yield_after'] for c in calls],[2,2,None])
        self.assertIs(calls[0].kwargs['budget_state'],calls[2].kwargs['budget_state'])
        self.nav.enter.assert_called_once_with('8')

    def test_no_dispatch_on_missing_balance_wrong_stage_or_price(self):
        self.prepare(row('M8-6'))
        for error in (dict(displayed_cost=None), dict(displayed_cost=12),dict(sanity=None),
                      dict(mode='normal'),dict(cost=17),dict(code='R8-9')):
            with self.subTest(error=error):
                self.find.return_value = dict(row('M8-6'), **error)
                with self.assertRaises(StateIntegrityError):
                    self.execute()
                self.runner.run.assert_not_called()

    def test_stop_keeps_spent_budget(self):
        self.prepare(row('R8-9'))
        self.find.return_value = row('R8-9')
        def stop(*args, budget_state, **kwargs):
            budget_state.update(sanity=42,count=1,practice_count=2)
            raise InterruptedError('stop')
        self.runner.run.side_effect = stop
        with self.assertRaises(InterruptedError):
            self.execute()
        state = read_json(self.root/'backlog.json')
        self.assertEqual(state['status'],'stopped')
        self.assertEqual(b.budget(state,self.config)['sanity'],42)
        self.assertEqual(b.budget(state,self.config)['practice_count'],2)

    def test_resume_gives_untried_stages_a_turn_without_resetting_budget(self):
        first, fresh = row('M8-6'), row('R8-9')
        self.prepare(first, fresh)
        ledger = b.budget(None, self.config)
        ledger.update(sanity=42, practice_count=1, stages={'M8-6:raid':dict(
            practice_count=1, candidate_limit=None, attempts=[dict(
                job_id=7, job_sha='job7', team_sha='team', phase='practice_failed')])})
        write_json(self.root/'backlog.json',dict(status='stopped',budget=ledger,results={}))
        self.find.side_effect = [fresh, first]
        self.execute()
        calls = self.runner.run.call_args_list
        self.assertEqual([c.kwargs['target'][0] for c in calls], ['R8-9','M8-6'])
        self.assertEqual(calls[0].kwargs['budget_state']['sanity'], 42)
        self.assertEqual(calls[1].kwargs['budget_state']['practice_count'], 1)

    def test_ambiguous_paid_attempt_never_reissued(self):
        for phase in b.UNRESOLVED:
            ledger=b.budget(None, self.config)
            ledger.update(practice_count=1,count=1,sanity=42,
                stages={'M8-6:raid':dict(practice_count=1,candidate_limit=None,
                                         attempts=[dict(job_id=1,phase=phase)])})
            with self.assertRaises(StateIntegrityError):
                b.budget(dict(status='running',budget=ledger),self.config)

    def test_cross_entry_pending_formal_and_dashboard_identity(self):
        from autostory import dashboard
        self.prepare(row('M8-6'))
        write_json(self.root/'chapter-checkpoint.json',dict(budget=dict(stages={
            'M8-6:raid':dict(attempts=[dict(phase='formal_started')])})))
        result=b.run_backlog(self.nav,self.runner,'run1')
        self.assertEqual(result['state'],'partial')
        self.runner.run.assert_not_called()
        with patch.object(dashboard,'DATA',self.root):
            self.assertFalse(dashboard.backlog_info(dict(action='run-backlog',run_id='other')))
            info=dashboard.backlog_info(dict(action='run-backlog',run_id='run1'))
            self.assertIn('M8-6:raid',info['blocked'])
            self.assertEqual(info['count'],0)

    def test_interrupted_settlement_reuses_same_attempt(self):
        stage = win(row('M8-6'))
        stage.update(evidence='verified.png')
        attempt = dict(phase='formal_started',job_id=1)
        state = dict(current='M8-6:raid',queue=['M8-6:raid'],results={},status='stopped',
                     budget=dict(sanity=42,count=1,limit=None,practice_count=1,practice_limit=None,
                      stages={'M8-6:raid':dict(practice_count=1,candidate_limit=None,attempts=[attempt])}))
        report = self.root/'backlog.json'
        def verify(nav,runner,group,code,mode,info,a):
            self.assertEqual((group,code,mode),('8','M8-6','raid'))
            a['phase']='verified'
            return stage
        with patch.object(b,'confirm_settlement',side_effect=verify) as confirm:
            b.recover_settlement(self.nav,self.runner,state,catalogue(),report)
            b.recover_settlement(self.nav,self.runner,state,catalogue(),report)
            self.assertEqual(confirm.call_count,1)
        self.assertEqual(read_json(report)['budget']['sanity'],42)
        self.runner.run.assert_not_called()

    def test_foreground_loss_stops_navigation(self):
        self.prepare(row('R8-9'))
        self.fg.return_value='other'
        with self.assertRaises(RuntimeError):
            self.execute()
        self.nav.enter.assert_not_called()

    def test_zero_limit_never_navigates_or_sends_task(self):
        self.config['max_battles_per_run'] = 0
        self.prepare(row('R8-9'))
        self.assertEqual(self.execute()['state'],'budget_exhausted')
        self.nav.enter.assert_not_called()
        self.runner.run.assert_not_called()

    def test_rejected_skill_keeps_author_group_and_can_borrow(self):
        from autostory.jobs import assigned_document, match_job
        from copy import deepcopy
        bad = dict(name='流明',skill=1,requirements=dict(skill_level=10))
        alternate = dict(name='嘉维尔',skill=1,requirements=dict(skill_level=7))
        doc = dict(groups=[dict(name='医疗',opers=[bad,alternate])],
                   actions=[dict(type='Deploy',name='医疗')])
        original = deepcopy(doc)
        box = dict(own_opers=[dict(name='流明',id='a',own=True,level=90,elite=2)])
        known = b.RejectedSkills(box,self.root/'fail.json')
        known.rows = [dict(name='流明',skill=1,level=10)]
        filtered=known.allowed_groups(doc)
        self.assertEqual(doc,original)
        self.assertEqual(filtered['groups'][0]['opers'],[alternate])
        self.assertEqual(match_job(filtered,box,chars={})['status'],'blocked')
        supported=match_job(filtered,box,allow_support=True,chars={})
        self.assertTrue(supported['needs_support'])
        self.assertEqual(assigned_document(filtered,supported),filtered)
        self.assertEqual(known.allowed_groups(filtered),filtered)
        doc['groups'][0]['opers']=[bad]
        self.assertEqual(match_job(known.allowed_groups(doc),box,True,{})['status'],'blocked')

    def test_rejection_does_not_relax_specific_operator_or_other_skill(self):
        known = b.RejectedSkills({},self.root/'fail.json')
        known.rows = [dict(name='流明',skill=1,level=10)]
        bad = dict(name='流明',skill=1,requirements=dict(skill_level=10))
        doc = dict(opers=[bad],groups=[dict(name='医疗',opers=[
            dict(bad,skill=2),dict(bad,requirements=dict(skill_level=7))])])
        self.assertEqual(known.allowed_groups(doc),doc)
        self.assertTrue(known.reason(doc))
