"""Offline integration tests. Never connect a device or send a task."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

import server
import worker
from autostory import common, controller, jobs, mumu, startup
from autostory.collection_completion import CollectionUnconfirmed
from autostory.navigation import Navigator
from autostory.recovery import StateIntegrityError, PracticeFailure, FormalFailure
from autostory.startup_controls import client_update_button
from autostory.story_zones import on_target_map
from autostory.campaign import catalogue

ROOT=Path(__file__).resolve().parents[1]


class Pending(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        for mod in (controller,common,jobs):
            self.enterContext(patch.object(mod,'DATA',self.root))
        for name in ('log','export_coverage'):
            self.enterContext(patch.object(controller,name))
        self.enterContext(patch.object(controller,'settings',return_value={'max_sanity_per_run':200}))
        self.nav=Mock()
        self.core=Mock()
        self.core.refresh_box.return_value={'syncTime':common.now(),'own_opers':[]}
        self.history=Mock()
        self.history.blocked.return_value=self.history.blocked_equivalent.return_value=None
        self.runner=controller.Runner(self.core,self.nav,self.history)
        self.runner.battle=Mock(return_value='four_star')
        self.runner.store.download=lambda job,code,mode: (
            self.root/f'{code}.json',{'stage_name':code,'actions':[{'type':'SkillDaemon','pre_delay':job['id']}]},'')
        self.enterContext(patch.object(controller,'match_job',return_value={'status':'trial_required','assignment':[]}))
        self.enterContext(patch.object(controller,'recover_practice'))
        self.plan=self.enterContext(patch.object(controller,'build_plan'))
        self.stage=dict(code='5-1',mode='raid',state='uncleared',cost=18)
        self.win={**self.stage,'state':'cleared'}
        self.plan.return_value=[dict(self.stage,candidates=[dict(id=i,match={'status':'trial_required'}) for i in (1,2)])]

    def test_two_stages_one_loss_no_repeated_scan_or_expense(self):
        other=dict(self.stage,code='5-4')
        self.plan.return_value.append(dict(other,candidates=[dict(id=3,match={'status':'trial_required'})]))
        self.nav.find.side_effect=[self.stage,self.stage,self.stage,self.win,other,other,dict(other,state='cleared')]
        self.runner.battle.side_effect=[PracticeFailure('loss'),'four_star','four_star','four_star','four_star']
        self.runner.run('5',pending_only=True)
        self.nav.scan.assert_not_called()
        self.assertEqual([call.kwargs['trial'] for call in self.runner.battle.call_args_list],[True,True,False,True,False])
        self.assertEqual(self.runner.last_ledger['sanity'],164)
        self.assertEqual(self.runner.last_ledger['count'],2)
        self.assertEqual(self.runner.last_ledger['practice_count'],3)
        self.assertEqual(self.runner.last_ledger['stages']['5-4:raid']['attempts'][-1]['phase'],'verified')

    def test_already_clear_costs_no_practice(self):
        self.nav.find.return_value=self.win
        rows=self.runner.run('5',pending_only=True)
        self.assertEqual(rows[0]['result'],'already_cleared')
        self.runner.battle.assert_not_called()
        self.assertEqual(self.runner.last_ledger['practice_count'],0)

    def test_open_map_never_leaves_for_an_old_snapshot(self):
        box=dict(syncTime='2022-01-01T00:00:00+08:00',own_opers=[dict(id='op')])
        self.runner.inspector=Mock()
        self.nav.find.side_effect=[self.stage,self.stage,self.win]
        self.runner.run('5',box=box,current_map=True)
        self.core.refresh_box.assert_not_called()
        self.nav.enter.assert_not_called()
        self.runner.inspector.inspect.assert_not_called()
        self.assertEqual(self.nav.scan.call_count,2)
        self.assertEqual([c.kwargs['trial'] for c in self.runner.battle.call_args_list],[True,False])
        self.assertTrue(all(c.kwargs['pending_only'] for c in self.plan.call_args_list))

    def test_open_map_requires_snapshot_before_input(self):
        with self.assertRaises(StateIntegrityError):self.runner.run('5',current_map=True)
        self.core.refresh_box.assert_not_called()
        self.nav.scan.assert_not_called()
        self.runner.battle.assert_not_called()

    def test_reject_wrong_difficulty(self):
        self.nav.find.return_value=dict(self.stage,mode='normal')
        with self.assertRaises(StateIntegrityError):self.runner.run('5',pending_only=True)
        self.runner.battle.assert_not_called()

    def test_price_changes_after_practice(self):
        self.nav.find.side_effect=[self.stage,dict(self.stage,cost=22)]
        with self.assertRaises(StateIntegrityError):self.runner.run('5',pending_only=True)
        self.assertEqual(self.runner.battle.call_count,1)
        self.assertEqual(self.runner.last_ledger['sanity'],200)

    def test_formal_loss_keeps_reservation_and_stops(self):
        self.nav.find.return_value=self.stage
        self.runner.battle.side_effect=['four_star',FormalFailure('loss')]
        with self.assertRaises(FormalFailure):self.runner.run('5',pending_only=True)
        self.assertEqual(self.runner.battle.call_count,2)
        self.assertEqual(self.runner.last_ledger['sanity'],182)

    def test_free_failed_candidate_cannot_exceed_formal_limit(self):
        self.plan.return_value[0].update(cost=0,mode='normal')
        self.nav.find.return_value=dict(self.stage,cost=0,mode='normal')
        self.runner.battle.side_effect=FormalFailure('free')
        ledger={'limit':1,'count':0,'sanity':40}
        with patch.object(controller,'formal_without_practice',return_value=True):
            self.runner.run('5',pending_only=True,budget_state=ledger)
        self.assertEqual(self.runner.battle.call_count,1)
        self.assertEqual(ledger['count'],1)

    def test_previous_paid_failure_moves_after_untouched_stages(self):
        self.plan.return_value.append(dict(self.stage,code='5-4',candidates=[dict(id=3,match={'status':'trial_required'})]))
        self.nav.find.side_effect=[dict(self.win,code='5-4'),self.win]
        ledger=dict(sanity=182,count=1,limit=None,practice_count=1,
                    stages={'5-1:raid':dict(practice_count=1,candidate_limit=None,attempts=[
                        dict(job_id=5,phase='formal_failed',job_sha='sha',team_sha='team')])})
        self.runner.run('5',pending_only=True,budget_state=ledger)
        self.assertEqual([call.args[0] for call in self.nav.find.call_args_list],['5-4','5-1'])
        self.assertEqual(ledger['sanity'],182)
        self.runner.battle.assert_not_called()

    def test_aborted_formal_needs_exact_events_map_and_two_reads(self):
        from autostory import practice_abort
        event=dict(taskchain='Copilot',taskid=5)
        rows=[dict(event,msg=20002,details={'task':'BattleStartRaid'}),
              dict(event,msg=20003,what='ExceededLimit',details=dict(task='BattlePauseCancel',exec_times=10,max_times=10)),
              dict(event,msg=10002)]
        def check(events):
            practice_abort.check_aborted_formal(self.nav,'5','5-1','raid',events)
        self.nav.observe.return_value=(None,[])
        self.nav.find.return_value=self.nav.detail.return_value=dict(self.stage,stars=0)
        with patch.object(practice_abort,'DATA',self.root),patch('autostory.story_zones.on_target_map') as is_map:
            is_map.return_value=False
            check(rows)
            is_map.return_value=True
            check(rows[:-1])
            check([rows[0],dict(rows[1],taskid=6),rows[2]])
            check([rows[0],*rows])
            self.nav.find.assert_not_called()
            with self.assertRaises(FormalFailure):check(rows)
            self.nav.detail.return_value=dict(self.win,stars=4)
            with self.assertRaises(RuntimeError) as err:check(rows)
            self.assertNotIsInstance(err.exception,FormalFailure)
            self.nav.d.tap.assert_not_called()
            self.nav.d.back.assert_not_called()

    def test_activity_list_miss_does_not_cancel_main(self):
        class Nav:
            supports_activity_progress=True
            collect_activity_progress=Mock(side_effect=CollectionUnconfirmed('list'))
        self.runner.nav=Nav()
        self.runner.run=Mock(return_value=[])
        book={'profiles':{'5':{'kind':'main'},'TL':{'kind':'side'}},'stages':{}}
        with patch.object(controller,'catalogue',return_value=book):
            report=self.runner.run_all()
        self.assertEqual([c.args[0] for c in self.runner.run.call_args_list],['5'])
        self.assertEqual(report[0]['blocked'],'list')
        self.assertNotIn('activity_completion',report[0])

    def test_resume_prefers_interrupted_group(self):
        self.runner.run=Mock(return_value=[])
        budget=dict(sanity=56,limit=None,count=2,practice_count=3,practice_limit=None)
        common.write_json(self.root/'campaign-results.json',dict(state='error',active_group='8',budget=budget,groups=[]))
        with patch.object(controller,'catalogue',return_value={'profiles':{'5':{},'8':{}},'stages':{}}):
            self.runner.run_all(resume=True)
        self.assertEqual([c.args[0] for c in self.runner.run.call_args_list],['8','5'])
        self.assertEqual(self.runner.last_ledger['sanity'],56)

    def test_unreadable_collection_rechecks_known_incomplete_activities_only(self):
        class Nav:
            supports_activity_progress=True
            collect_activity_progress=Mock(side_effect=CollectionUnconfirmed('list'))
        self.runner.nav=Nav()
        self.runner.run=Mock(return_value=[])
        stages=('HE-EX-8:normal','EP-EX-8:raid','CW-P-1:normal')
        book=dict(profiles={g:catalogue()['profiles'][g] for g in ('HE-EX','EP-EX','CW-P')},
                  stages={k:catalogue()['stages'][k] for k in stages})
        common.write_json(self.root/'progress.json',{
            k:dict(code=k.split(':')[0],mode=k.split(':')[1],state=state)
            for k,state in zip(stages,('uncleared','unknown','uncleared'))})
        with patch.object(controller,'catalogue',return_value=book):
            self.runner.run_all()
        self.assertEqual(self.runner.run.call_count,1)
        self.assertEqual(self.runner.run.call_args.args,('HE-EX',))
        self.assertTrue(self.runner.run.call_args.kwargs['pending_only'])
        self.assertTrue(self.runner.run.call_args.kwargs['check_balance'])

    def test_price_rechecked_after_rehearsal_no_paid_dispatch(self):
        stage=dict(self.stage,sanity=19,displayed_cost=18)
        self.nav.find.side_effect=[stage,dict(stage,sanity=17)]
        self.runner.run('5',pending_only=True,check_balance=True)
        self.assertEqual([c.kwargs['trial'] for c in self.runner.battle.call_args_list],[True])
        self.assertEqual(self.runner.last_ledger['count'],0)
        self.assertEqual(self.runner.last_ledger['sanity'],200)

    def test_target_lookup_does_not_search_unrelated_stage(self):
        self.runner.run('5',pending_only=True,target=('5-5','raid'))
        self.plan.assert_called_once_with('5',pending_only=True,target=('5-5','raid'))
        self.runner.battle.assert_not_called()

    def test_backlog_yields_with_untried_job_and_no_new_budget(self):
        self.nav.find.return_value=self.stage
        self.runner.battle.side_effect=PracticeFailure('loss')
        results=self.runner.run('5',pending_only=True,target=('5-1','raid'),yield_after=1)
        self.assertEqual(self.runner.battle.call_count,1)
        self.assertEqual(results[-1]['result'],'deferred')
        self.assertEqual(self.runner.last_ledger['practice_count'],1)
        self.assertEqual(self.runner.last_ledger['sanity'],200)

    def test_backlog_reselects_within_same_job_after_proven_rejection(self):
        from autostory.active_event import RejectedSkills
        known=RejectedSkills({},self.root/'rejections.json')
        self.runner.group_filter=known.allowed_groups
        self.runner.event_filter=known.reason
        def reject(doc,exc):
            known.rows.append(dict(name='A',skill=1,level=10))
        self.runner.event_rejection=reject
        def match(doc,*args,**kwargs):
            op=doc['groups'][0]['opers'][0]
            return dict(status='trial_required',assignment=[dict(operator=op,slot='医疗',id=op['name'])])
        doc=dict(stage_name='5-1',actions=[dict(type='SkillDaemon')],
                 groups=[dict(name='医疗',opers=[dict(name=n,skill=1,requirements=dict(skill_level=10)) for n in ('A','B')])])
        self.runner.store.download=Mock(return_value=(self.root/'job.json',doc,''))
        self.nav.find.side_effect=[self.stage,self.stage,self.stage,self.win]
        error=PracticeFailure('rejected')
        error.recovered=True
        error.failure_kind='formation_rejected'
        error.game_result='not_started'
        self.runner.battle.side_effect=[error,'four_star','four_star']
        with patch.object(controller,'match_job',side_effect=match):
            self.runner.run('5',pending_only=True,current_map=True,box=dict(syncTime=common.now(),
                own_opers=[dict(id=n,name=n,own=True) for n in ('A','B')]))
        attempts=self.runner.last_ledger['stages']['5-1:raid']['attempts']
        self.assertEqual([a['job_id'] for a in attempts],[1,1])
        self.assertNotEqual(attempts[0]['job_sha'],attempts[1]['job_sha'])
        self.assertEqual(common.read_json(self.root/'job.json')['groups'][0]['opers'][0]['name'],'B')
        self.assertEqual([c.kwargs['trial'] for c in self.runner.battle.call_args_list],[True,True,False])
        self.assertEqual(self.runner.last_ledger['count'],1)

    def test_interrupted_pending_only_resumes_same_chapter_with_remaining_budget(self):
        path=self.root/'chapter-checkpoint.json'
        self.assertIsNone(controller.chapter_budget('5',automatic=True))
        self.nav.find.return_value=self.stage
        self.runner.battle.side_effect=InterruptedError('stop')
        with self.assertRaises(InterruptedError):self.runner.run('5',pending_only=True)
        cp=common.read_json(path)
        cp['budget'].update(sanity=179,count=1)
        common.write_json(path,cp)
        self.assertEqual(controller.chapter_budget('5',automatic=True)['sanity'],179)
        self.assertIsNone(controller.chapter_budget('8',automatic=True))
        with self.assertRaises(StateIntegrityError):controller.chapter_budget('8')
        cp['budget']['stages']['5-1:raid']['attempts'][0]['phase']='formal_started'
        common.write_json(path,cp)
        with self.assertRaises(StateIntegrityError):controller.chapter_budget('5',automatic=True)
        common.write_json(path,{**cp,'state':'finished'})
        self.assertIsNone(controller.chapter_budget('5',automatic=True))

    def test_alternate_amiya_form_requires_matching_role(self):
        box={'own_opers':[dict(id='char_1001_amiya2',own=True,name='阿米娅',elite=2,level=80)]}
        doc={'opers':[{'name':'阿米娅','skill':1}]}
        chars={'char_1001_amiya2':{'profession':'WARRIOR'}}
        self.assertEqual(jobs.match_job(doc,box,True,chars)['status'],'blocked')
        doc['opers'][0]['role']='Guard'
        self.assertEqual(jobs.match_job(doc,box,True,chars)['status'],'trial_required')

    def test_group_prefers_trained_unit_and_preserves_fixed_slot(self):
        box={'own_opers':[dict(id=name,own=True,name=name,elite=e,level=level)
                          for name,e,level in [('角峰',0,1),('星熊',2,60),('黍',2,90)]]}
        doc={'groups':[dict(name='铁卫',opers=[dict(name='角峰'),dict(name='星熊')])]}
        result=jobs.match_job(doc,box,chars={})
        self.assertEqual(result['assignment'][0]['id'],'星熊')
        doc['opers']=[dict(name='星熊')]
        result=jobs.match_job(doc,box,chars={})
        self.assertEqual([a['id'] for a in result['assignment']],['星熊','角峰'])
        self.assertEqual(result['untrained_count'],1)

    def test_previews_are_filtered_by_stage_difficulty_and_id(self):
        store=self.runner.store
        store.cache=self.root
        valid=dict(id=19,preview=dict(stage_name='5-1',difficulty=2))
        common.write_json(self.root/'5-1-raid-search.json',[
            dict(valid,id=True),dict(valid,id=20,preview=dict(stage_name='5-4',difficulty=2)),
            dict(valid,id=21,preview=dict(stage_name='5-1',difficulty=1)),valid,valid])
        self.assertEqual(store.pending_candidates('5-1','raid',lambda doc:True),[valid])
        self.assertTrue(controller.search_extendable(store.last_search))
        with patch.object(store,'search',return_value=[]) as fresh:
            store.pending_candidates('5-1','raid',lambda doc:False)
            fresh.assert_called_once()

    def test_fresh_imports_join_cached_candidates_before_network(self):
        from autostory import job_sources
        self.enterContext(patch.object(job_sources,'ROOT',self.root))
        store=jobs.JobStore()
        doc=dict(stage_name='5-1',difficulty=2,minimum_required='v4.0.0',
                 actions=[dict(type='SkillDaemon')])
        local=self.root/'jobs-import'/'local.json'
        common.write_json(local,[doc,doc,dict(doc,difficulty=1),dict(doc,stage_name='5-4')])
        common.write_json(self.root/'job-sources.json',dict(json_urls=['https://example.invalid']))
        common.write_json(store.cache/'5-1-raid-search.json',[dict(id=12,preview=doc)])
        with patch.object(store,'search',side_effect=AssertionError),patch.object(job_sources,'cached_public',side_effect=AssertionError):
            rows=store.pending_candidates('5-1','raid',lambda d:True)
        self.assertEqual([r['id'] for r in rows],['ext-'+job_sources.sha(doc),12])
        self.assertEqual(store.download(rows[0],'5-1','raid')[1]['stage_name'],'5-1')
        self.assertTrue(controller.search_extendable(store.last_search))
        common.write_json(store.cache/'5-1-raid-search.json',rows)
        local.write_text('{',encoding='utf8')
        self.assertEqual(store.pending_candidates('5-1','raid',lambda d:True),rows[1:])
        self.assertFalse(store.last_search['sources'][0]['complete'])

    def test_cancel_during_local_import_propagates(self):
        from autostory import job_sources
        self.enterContext(patch.object(job_sources,'ROOT',self.root))
        common.write_json(self.root/'jobs-import'/'local.json',[])
        with patch.object(job_sources,'read_json',side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.runner.store.pending_candidates('5-1','raid',lambda d:True)

    def test_worker_and_dashboard_actions(self):
        for action in ('run-current','run-pending'):
            self.assertEqual(worker.build_parser().parse_args([action,'--chapter','5']).chapter,'5')
            self.assertEqual(server.parse_action_request(dict(action=action,chapter='5')),(action,'5',[]))
            with self.assertRaises(ValueError):server.parse_action_request(dict(action=action))


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(mumu,'check_stop'))
        self.enterContext(patch.object(mumu,'assert_gui_idle'))
        self.enterContext(patch.object(mumu,'log'))
        self.enterContext(patch.object(mumu.time,'sleep'))
        self.enterContext(patch.object(Path,'is_file',return_value=True))
        self.command=self.enterContext(patch.object(mumu,'run_command'))
        self.profile={'index':0,'name':'game','auto_launch':True}
        self.data={'error_code':0,'index':'0','name':'game','is_android_started':True,
                   'adb_host_ip':'127.0.0.1','adb_port':16539}

    def result(self,data):
        return Mock(returncode=0,stdout=json.dumps(data).encode())

    def test_cold_start_once(self):
        cold=dict(self.data,is_android_started=False,is_process_started=False)
        self.command.side_effect=[self.result(cold),self.result({}),self.result(cold),
                                  self.result(self.data),self.result({}),self.result(1)]
        self.assertEqual(mumu.resolve('adb.exe',self.profile,launch=True),'127.0.0.1:16539')
        self.assertEqual(sum('launch' in c.args[0] for c in self.command.call_args_list),1)

    def test_no_cross_instance_or_remote_connection(self):
        for info in [dict(self.data,index='1'),dict(self.data,name='other'),dict(self.data,adb_host_ip='10.1.1.1')]:
            self.command.return_value=self.result(info)
            with self.assertRaises(common.DeviceUnavailableError):mumu.resolve('adb.exe',self.profile,launch=True)
        self.assertTrue(all('info' in c.args[0] for c in self.command.call_args_list))

    def test_diagnostics_never_launch(self):
        self.command.return_value=self.result(dict(self.data,is_android_started=False,is_process_started=False))
        with self.assertRaises(common.DeviceUnavailableError):mumu.resolve('adb.exe',self.profile)
        self.command.assert_called_once()


class DeploymentGuardTests(unittest.TestCase):
    def test_prevent_6211_crash_before_copilot(self):
        from autostory import core
        with tempfile.TemporaryDirectory() as tmp,patch.object(core,'MAA',Path(tmp)),patch.object(core,'assert_gui_idle'),patch.object(core,'check_stop'):
            obj=core.Core.__new__(core.Core)
            obj.runtime_version='6.21.1'
            obj.asst=Mock()
            root=Path(tmp)/'resource/tasks/tasks.json'
            for task in (None,{},dict(specialParams=[]),dict(specialParams=[True])):
                common.write_json(root,{'BattleDeployWhenPause':task})
                with self.assertRaisesRegex(RuntimeError,'BattleDeployWhenPause'):
                    obj.run('Copilot',{})
            obj.asst.append_task.assert_not_called()
            obj.asst.start.assert_not_called()
            common.write_json(root,dict(BattleDeployWhenPause=dict(algorithm='JustReturn',specialParams=[1])))
            core.require_deployment_task(tmp)


class VisualTests(unittest.TestCase):
    def test_animated_episode_carousel_on_2801(self):
        from autostory.home_observation import navigation_regions
        labels=[dict(text='乐章收录',score=.999,x=1176,y=50.5,box=[1136,37,1216,64]),
                dict(text='曲谱',score=.994,x=273.5,y=670.5,box=[247,653,300,688])]
        self.assertEqual(navigation_regions(labels)[0],'stories')
        self.assertIsNone(navigation_regions(labels[:1])[0])

    def test_unknown_skill_is_riskier_than_missing_author_notes(self):
        def candidate(i,why,n):
            return dict(id=i,match={'assignment':[dict(unknown=[why]) for _ in range(n)]})
        strict=candidate(1,'技能/专精待实测',1)
        plain=candidate(2,'作者未完整注明练度',3)
        self.assertLess(controller.candidate_priority(plain),controller.candidate_priority(strict))

    def test_update_dialog_needs_exact_words_icon_and_game(self):
        im=np.zeros((720,1280,3),np.uint8)
        cv2.circle(im,(640,491),19,(255,255,255),-1)
        cv2.polylines(im,[np.int32([[630,491],[636,497],[650,483]])],False,(0,0,0),4)
        def row(text,y):return dict(text=text,x=640,y=y,score=.99)
        t=[row('更新下载失败，请检查网络连接后确认重试',309),row('错误号：206',356)]
        self.assertTrue(client_update_button(im,t))
        self.assertIsNone(client_update_button(im,t[:1]))
        self.assertIsNone(client_update_button(np.zeros_like(im),t))
        d=Mock();d.shot.return_value=im
        with patch.object(startup,'foreground',return_value='other.app'),patch.object(startup,'check_stop'),patch.object(startup,'navigation_texts',return_value=t):
            self.assertFalse(startup._read(d,Mock())[1]['button'])
        d.tap.assert_not_called()

    @unittest.skipUnless(all((ROOT/'runtime'/name).is_file() for name in
                             ('live-tl-overview-0947.json','live-tl-map-0947.json')),
                         'local TL overview and map captures unavailable')
    def test_real_overview_one_click_and_verified_postcondition(self):
        t=common.read_json(ROOT/'runtime/live-tl-overview-0947.json')['texts']
        target=common.read_json(ROOT/'runtime/live-tl-map-0947.json')['texts']
        im=np.zeros((720,1280,3),np.uint8)
        nav=Navigator(Mock(),Mock())
        nav.observe=Mock(side_effect=[(im,t),(im,t),(im,target)])
        with patch('autostory.story_zones.check_stop'),patch('autostory.navigation.check_stop'),patch('autostory.nav_hints.clear_missing'):
            nav.enter('TL')
        nav.d.tap.assert_called_once_with(529.,642.25,.8)
        self.assertFalse(on_target_map(im,target,'TL-EX',catalogue()['profiles']))
        self.assertFalse(on_target_map(im,target+[dict(text='开始行动')],'TL',catalogue()['profiles']))

    @unittest.skipUnless((ROOT/'runtime/live-tl-overview-0947.json').is_file(),
                         'local TL overview capture unavailable')
    def test_moving_button_rejected(self):
        t=common.read_json(ROOT/'runtime/live-tl-overview-0947.json')['texts']
        changed=[dict(x,x=x['x']+35) if x['text']=='长冬初青' else x for x in t]
        nav=Navigator(Mock(),Mock())
        nav.observe=Mock(side_effect=[(None,t),(None,changed)])
        with patch('autostory.story_zones.check_stop'),self.assertRaisesRegex(RuntimeError,'变化'):
            nav.enter('TL-EX')
        nav.d.tap.assert_not_called()
