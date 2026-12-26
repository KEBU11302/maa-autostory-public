import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from autostory import active_event as event, rerun_event as ur, controller
from autostory.campaign import catalogue, permanent_book, stage_info
from autostory.common import write_json
from autostory.job_search import complete_search
from autostory.jobs import JobStore
from autostory.navigation import zoomed_price
from autostory.recovery import story_action, StateIntegrityError


def label(text,x,y,score=.99):
    return dict(text=text,x=x,y=y,score=score)


class RerunTests(unittest.TestCase):
    def test_menu_caption_with_icon_keeps_all_position_and_uniqueness_checks(self):
        rest=[label('浮空舱检修单',368,578),label('未许之地',640,619)]
        icon=label('?天空生活展会',1115,411)
        self.assertTrue(ur.menu([icon]+rest))
        self.assertFalse(ur.menu([icon]+rest[:1]))
        self.assertFalse(ur.menu([dict(icon,x=900)]+rest))
        self.assertFalse(ur.menu([icon,label('天空生活展会',1114,410)]+rest))
        self.assertFalse(ur.menu([dict(icon,text='未开启天空生活展会')]+rest))

    def test_ur_ex_caption_requires_complete_code_in_the_correct_column(self):
        from autostory.stage_header import contrast_header
        from autostory.navigation import header_matches
        image=np.zeros((720,1280,3),np.uint8)
        image[89:100,877:902]=255
        vision=Mock()
        for text,score,ok in [('UR-EX-2',.99,True),("UR-EX-2'",.91,True),('UR-EX-2',.89,False),
                              ('UR-EX-1',.99,False),('UR-EX-20',.99,False),('EX-2',.99,False)]:
            vision.texts.return_value=[label(text,40,32,score)]
            tokens=contrast_header(vision,image,'UR-EX-2','raid')
            self.assertEqual(header_matches(tokens,'UR-EX-2'),ok)
        vision.texts.return_value=[label('UR-EX-2',40,32)]
        self.assertEqual(contrast_header(vision,image,'UR-EX-2','normal'),[])
        for code in ('UR-EX-9','UR-EX-10','UR-S-12','XX-EX-2'):
            self.assertEqual(contrast_header(vision,image,code,'raid'),[])
        vision.texts.return_value.append(label('1',100,32))
        self.assertEqual(contrast_header(vision,image,'UR-EX-2','raid'),[])

    def test_only_explicit_exhaustion_after_recovered_practices(self):
        code='UR-EX-6'
        last=dict(code=code,mode='normal',result='skipped',skip_kind='no_candidates')
        attempts=[]
        ledger=dict(stages={code+':normal':dict(attempts=attempts)})
        def check(result):
            return event.exhausted_safely([result],ledger,code,'normal')
        self.assertTrue(check(last))
        attempts.append(dict(phase='practice_failed',recovered=True))
        self.assertTrue(check(last))
        for change in [dict(code='UR-EX-7'),dict(mode='raid'),dict(result='stopped'),
                       dict(skip_kind=None),dict(skip_kind='candidate_limit')]:
            self.assertFalse(check(dict(last,**change)))
        for record in [dict(phase=p,recovered=True) for p in ('practice_started','formal_failed',
                       'formal_reserved','formal_started','mode_mismatch','verified')]+[
                       dict(phase='practice_failed'),dict(phase='practice_failed',recovered=True,sanity_reserved=15)]:
            attempts[:]=[record]
            self.assertFalse(check(last))

    def test_job_exhaustion_visits_each_affordable_unlocked_raid_once(self):
        normal={f'UR-EX-{i}':dict(code=f'UR-EX-{i}',state='cleared',mode='normal',stars=3) for i in (1,2)}
        raid=dict(code='UR-EX-2',state='cleared',mode='raid',stars=4,sanity=10)
        shortage=event.NoSuitablePlan('无可用作业',balance=20,code='UR-EX-6',mode='normal')
        first=event.NoSuitablePlan('无可用作业',balance=20,code='UR-EX-1',mode='raid')
        with patch.object(ur,'require_open'),patch.object(ur,'check_stop'),patch.object(ur,'log'), \
             patch.object(event,'remaining',side_effect=[[1,2,3],[1,2,3],[1,3]]), \
             patch.object(event,'push',side_effect=[first,None]) as push, \
             patch.object(ur,'read_json',side_effect=[dict(results=normal),dict(results={'UR-EX-2':raid})]):
            self.assertIn('当前理智 10',ur.finish_remaining(None,None,shortage))
            self.assertEqual([call.args[-2:] for call in push.call_args_list],[(1,1),(2,2)])

    def test_raid_detour_propagates_unverified_attempt(self):
        code='UR-EX-1'
        normal={code:dict(code=code,state='cleared',mode='normal',stars=3)}
        shortage=event.NoSuitablePlan('没有作业',balance=20,code='UR-EX-2',mode='normal')
        with patch.object(ur,'require_open'),patch.object(ur,'check_stop'),patch.object(ur,'log'), \
             patch.object(event,'remaining',return_value=[1]),patch.object(ur,'read_json',return_value=dict(results=normal)), \
             patch.object(event,'push',side_effect=RuntimeError('未核实正式作战')) as push:
            with self.assertRaisesRegex(RuntimeError,'未核实正式'):
                ur.finish_remaining(None,None,shortage)
            push.assert_called_once()

    def test_raid_detour_requires_full_normal_same_stage_and_real_balance(self):
        normal = {f'UR-EX-{i}':dict(code=f'UR-EX-{i}',state='cleared',mode='normal',stars=3)
                  for i in (1,2,3)}
        for value in (None, True, '10', 9):
            self.assertIsNone(ur.affordable_raid(value,normal,[1,2]))
        self.assertEqual(ur.affordable_raid(10,normal,[3,2]),2)
        self.assertIsNone(ur.affordable_raid(14,normal,[3,4]))
        self.assertIsNone(ur.affordable_raid(40,normal,[4]))
        normal['UR-EX-1']['stars']=2
        normal['UR-EX-2']['code']='DS-EX-2'
        self.assertIsNone(ur.affordable_raid(11,normal,[1,2]))

    def test_shortage_checks_raid_once_then_refreshes_balance(self):
        normal = {f'UR-EX-{i}':dict(code=f'UR-EX-{i}',state='cleared',mode='normal',stars=3)
                  for i in (1,2,3)}
        raid = dict(code='UR-EX-1',state='cleared',mode='raid',stars=4,sanity=2)
        shortage = event.InsufficientSanity('余额不足',balance=12,code='UR-EX-8',mode='normal')
        with patch.object(ur,'require_open'),patch.object(ur,'check_stop'),patch.object(ur,'log'), \
             patch.object(event,'remaining',side_effect=[[1,2,3],[2,3]]),patch.object(event,'push') as push, \
             patch.object(ur,'read_json',side_effect=[dict(results=normal),dict(results={'UR-EX-1':raid})]):
            message=ur.finish_remaining('nav','runner',shortage)
            push.assert_called_once_with('nav','runner','UR-EX','raid',1,1)
            self.assertIn('当前理智 2',message)
        for code,mode in [('UR-8','normal'),('UR-EX-4','raid')]:
            exc=event.InsufficientSanity('余额不足',balance=12,code=code,mode=mode)
            with patch.object(event,'push') as push:
                self.assertEqual(ur.finish_remaining(None,None,exc),'余额不足')
                push.assert_not_called()

    def test_public_votes_do_not_override_real_requirements(self):
        def candidate(n, votes, reason='作者未完整注明练度', support=False):
            return dict(id=1,like=votes,match=dict(status='trial_required',needs_support=support,
                        assignment=[dict(unknown=[reason] if reason else []) for _ in range(n)]))
        rank = controller.pending_priority
        reliable = candidate(3,15520)
        self.assertLess(rank(reliable), rank(candidate(1,18)))
        self.assertLess(rank(candidate(2,1000)), rank(candidate(3,9500)))
        self.assertLess(rank(candidate(3,1,None)),rank(reliable))
        for reason in ('技能/专精待实测','模组待实测','模组等级待实测','unknown module'):
            self.assertLess(rank(reliable),rank(candidate(1,99999,reason)))
        self.assertLess(rank(reliable),rank(candidate(1,99999,None,True)))

    def test_tutorial_requires_exact_unit_order_and_counter(self):
        from autostory.rerun_tutorial import fixed_squad,counter,ready_cards
        squad=[label('本次行动配置不可更改',630,692),label('末药',209,339),label('坚雷',364,338),
               label('蚀清',210,628),label('开始',1105,496),label('行动',1104,546)]
        self.assertTrue(fixed_squad(squad))
        self.assertFalse(fixed_squad(squad[1:]))
        squad[1]['x']=368
        self.assertFalse(fixed_squad(squad))
        self.assertEqual(counter([label('1/5',579,31)]),1)
        self.assertIsNone(counter([label('1/5',579,442)]))
        self.assertIsNone(counter([label('1/6',579,31)]))
        self.assertIs(ready_cards(np.zeros((720,1280,3),np.uint8)),False)

    def test_window_and_identity(self):
        ur.require_open(ur.OPEN)
        for moment in [ur.OPEN-event.timedelta(seconds=1),ur.CLOSE]:
            with self.assertRaises(RuntimeError):
                ur.require_open(moment)
        book=catalogue()
        self.assertNotIn('UR',permanent_book(book)['profiles'])
        self.assertEqual(len([s for s in book['stages'].values() if s['code'].startswith('UR-')]),25)
        for (group,mode),cost in zip(event.RERUN_ROUTE,[117,120,120]):
            stages=[stage_info(c,mode) for c in book['profiles'][group]['codes']]
            self.assertEqual(sum(s['cost'] for s in stages),cost)
            self.assertTrue(all(s['active_only'] and s['stage_id'].startswith('act47side_')
                                and s['zone_id']==event.RERUN_ZONES[group] for s in stages))
        self.assertNotEqual(event.campaign_path('UR','normal'),event.campaign_path('DS','normal'))
        self.assertFalse(ur.terminal([label('终端',88,671),label('星星不愿入睡',309,360)]))
        self.assertTrue(ur.terminal([label('终端',88,671),label('二未许之地',309,360)]))

    def test_separate_layers(self):
        tabs=[label('天空生活展会',1001,680),label('逃离哥伦比亚',1190,680)]
        normal=label('UR-ST-1',275,372)
        ex=label('UR-EX-2',316,220)
        self.assertEqual(ur.zone(tabs+[normal]),'UR')
        second=[label('天空生活展会',939,680),label('逃离哥伦比亚',1133,681)]
        self.assertEqual(ur.zone(second+[ex]),'UR-EX')
        self.assertIsNone(ur.zone(second+[normal]))
        self.assertIsNone(ur.zone(tabs+[ex]))
        for frame in [tabs+[normal,ex],tabs,tabs[1:]+[normal],tabs+[label('DS-1',280,400)]]:
            self.assertIsNone(ur.zone(frame))
        menu=[label('天空生活展会',1115,410),label('浮空舱检修单',368,578),label('未许之地',632,619)]
        self.assertTrue(ur.menu(menu))
        self.assertFalse(ur.menu(menu[:2]))
        self.assertFalse(ur.menu(tabs+[normal]))

    def test_qualified_story_only(self):
        t=[label('自动',1052,50),label('跳过',1174,50),label('是否跳过剧情',640,452),
           label('UR-ST-1 倒映河水之中',640,252)]
        self.assertEqual(story_action(t,'UR-ST-1'),'skip')
        self.assertEqual(story_action(t,'UR-ST-2'),'unknown')
        self.assertIsNone(story_action(t,'UR-ST-9'))
        self.assertEqual(story_action(t,'UR-1'),'unknown')

    def test_strict_zoomed_cost(self):
        frame=np.zeros((720,1280,3),np.uint8)
        v=Mock()
        for text,score,x,expected in [('-9',.98,326,[9]),('-21',.99,305,[21]),('9',1,326,[]),
                                      ('-9',.91,326,[]),('-10',1,156,[]),('-0',1,305,[])]:
            v.texts.return_value=[label(text,x,116,score)]
            self.assertEqual(zoomed_price(v,frame),expected)
        v.texts.return_value=[label('-9',320,112),label('-18',263,116)]
        self.assertEqual(zoomed_price(v,frame),[])
        self.assertEqual(zoomed_price(v,frame[:600]),[])

    def test_fast_search_is_not_an_exhausted_search(self):
        # The real worker's persistent STOP marker does not belong to this test.
        with tempfile.TemporaryDirectory() as tmp, patch('autostory.common.DATA', Path(tmp)):
            store=JobStore()
            store.cache=Path(tmp)
            stage='act47side_01'
            doc=dict(stage_name=stage,doc={},opers=[])
            store.get=Mock(return_value={'has_next':False,'data':[dict(id=72,content=json.dumps(doc))]})
            rows=complete_search(store,'UR-1',accept=lambda _:True,first_stage=stage)
            self.assertEqual([r['id'] for r in rows],[72])
            self.assertEqual(store.get.call_args.args[1]['levelKeyword'],stage)
            self.assertFalse(store.last_search['exhausted'])
            self.assertTrue(controller.search_extendable(store.last_search))
            self.assertEqual(store.get.call_count,1)

    def test_resume_never_resends_uncertain_paid_operation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(controller,'DATA',Path(tmp)), \
             patch.object(controller,'settings',return_value={}),patch.object(controller,'assert_execution_unlocked'):
            runner=Mock()
            for phase in ('formal_reserved','formal_started','mode_mismatch'):
                item=dict(practice_count=1,candidate_limit=None,attempts=[dict(job_id=5,phase=phase)])
                budget=dict(sanity=100,count=1,limit=None,practice_count=1,stages={'5-1:normal':item})
                write_json(Path(tmp)/'campaign-results.json',dict(state='stopped',budget=budget))
                with self.assertRaisesRegex(StateIntegrityError,'禁止自动重发'):
                    controller.Runner.run_all(runner,resume=True)
            runner.run.assert_not_called()
