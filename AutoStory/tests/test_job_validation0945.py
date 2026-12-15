"""Copilot document validation and live MAA version gating; no network or game input."""
import json,tempfile,unittest
from pathlib import Path
from unittest.mock import Mock,patch

from autostory import jobs
from autostory.controller import Runner
from autostory.jobs import JobStore


def document(**extra):
    doc={'stage_name':'DV-1','difficulty':3,'minimum_required':'v6.0.0','opers':[],
         'groups':[],'actions':[{'type':'SkillDaemon'}]}
    doc.update(extra);return doc


class JobValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=object.__new__(JobStore)
        self.store.cache=self.root/'jobs';self.store.cache.mkdir()
        self.store.catalog=Mock()
        self.store.catalog.code.side_effect=lambda name:'DV-1' if name in ('DV-1','dv-1') else None
        self.store.runtime_version='6.21.1'
        self.next_id=1

    def download(self,doc,code='DV-1',mode='normal'):
        ident=self.next_id;self.next_id+=1
        self.store.get=Mock(return_value={'content':json.dumps(doc)})
        return self.store.download({'id':ident},code,mode)

    def accepted(self,doc,**kwargs):
        path,saved,digest=self.download(doc,**kwargs)
        self.assertTrue(path.exists());self.assertEqual(len(digest),64)
        return saved

    def rejected(self,doc,message=None,**kwargs):
        ident=self.next_id
        with self.assertRaises(ValueError) as caught:self.download(doc,**kwargs)
        text=str(caught.exception)
        if message is not None:self.assertIn(message,text)
        self.assertFalse((self.store.cache/f'{ident}.json').exists())
        self.assertFalse((self.store.cache/f'{ident}-source.json').exists())
        return text

    # ------------------------------------------------------------------
    # minimum_required against the actual runtime version
    # ------------------------------------------------------------------
    def test_running_version_at_or_above_minimum_is_accepted(self):
        for minimum in ('v6.0.0','v6.21.1','v6.21.1-rc.1'):
            with self.subTest(minimum=minimum):self.accepted(document(minimum_required=minimum))

    def test_running_version_below_minimum_is_one_bad_candidate(self):
        for minimum in ('v6.21.2','v6.22.0','v7.0.0'):
            with self.subTest(minimum=minimum):
                text=self.rejected(document(minimum_required=minimum),'过低')
                self.assertIn(minimum,text);self.assertIn('6.21.1',text)

    def test_prerelease_ordering_follows_semver(self):
        cases=[('6.21.1','v6.21.1-beta.2',True),
               ('6.21.1-beta.3','v6.21.1-beta.2',True),
               ('6.21.1-beta.1','v6.21.1-beta.2',False),
               ('6.21.1-beta.1','v6.21.1',False),
               ('6.21.2-alpha.1.d014','v6.21.2-alpha.1',True),
               ('6.21.2-alpha.1','v6.21.2-alpha.2',False)]
        for runtime,minimum,allowed in cases:
            with self.subTest(runtime=runtime,minimum=minimum):
                self.store.runtime_version=runtime
                if allowed:self.accepted(document(minimum_required=minimum))
                else:self.rejected(document(minimum_required=minimum),'过低')

    def test_missing_or_malformed_minimum_required_is_rejected(self):
        for value in (None,'','   ','6.0.0','v6','v6.0','v6.0.0.1','v6.0.0+meta','v6.0.0-beta..1',6,6.0,True):
            with self.subTest(value=value):
                doc=document();doc['minimum_required']=value
                self.rejected(doc)
        missing=document();missing.pop('minimum_required')
        self.rejected(missing,'minimum_required')

    # ------------------------------------------------------------------
    # stage_name / difficulty
    # ------------------------------------------------------------------
    def test_stage_name_missing_or_not_the_target_is_rejected(self):
        missing=document();missing.pop('stage_name')
        self.rejected(missing,'stage_name')
        self.rejected(document(stage_name=''),'stage_name')
        self.rejected(document(stage_name=123),'stage_name')
        self.rejected(document(stage_name='DV-2'),'不一致')

    def test_difficulty_must_be_int_zero_to_three_and_missing_defaults_to_zero(self):
        for value in (True,False,4,-1,'3',3.0,None):
            with self.subTest(value=value):self.rejected(document(difficulty=value),'difficulty')
        defaults=document();defaults.pop('difficulty')
        self.accepted(defaults)

    # ------------------------------------------------------------------
    # opers / groups
    # ------------------------------------------------------------------
    def test_opers_and_groups_must_be_arrays_when_present(self):
        for key,value in (('opers',{}),('opers','x'),('opers',None),
                          ('groups',{}),('groups',{'name':'g'}),('groups',None)):
            with self.subTest(key=key,value=value):
                self.rejected(document(**{key:value}),key)
        absent=document();absent.pop('opers');absent.pop('groups')
        self.accepted(absent)  # MAA treats both as optional empty formations.

    def test_each_oper_entry_needs_a_non_empty_name_and_valid_skill(self):
        for opers in ([None],[{}],[{'name':''}],[{'name':'   '}],[{'name':123}],['A']):
            with self.subTest(opers=opers):self.rejected(document(opers=opers),'opers')
        for skill in (True,False,4,-1,1.5,'3',None):
            with self.subTest(skill=skill):
                self.rejected(document(opers=[{'name':'A','skill':skill}]),'skill')
        self.accepted(document(opers=[{'name':'A','skill':0},{'name':'B','skill':3}]))

    def test_groups_need_names_unique_names_and_non_empty_member_lists(self):
        bad=[[None],[{}],[{'name':'','opers':[{'name':'A'}]}],
             [{'name':'g','opers':[]}],[{'name':'g','opers':{}}],[{'name':'g','opers':[None]}],
             [{'name':'g','opers':[{'name':''}]}],
             [{'name':'g','opers':[{'name':'A'}]},{'name':'g','opers':[{'name':'B'}]}]]
        for groups in bad:
            with self.subTest(groups=groups):self.rejected(document(groups=groups))
        with self.assertRaises(ValueError) as caught:
            self.download(document(groups=[{'name':'g','opers':[{'name':'A'}]},
                                           {'name':'g','opers':[{'name':'B'}]}]))
        self.assertIn('重复',str(caught.exception))
        self.accepted(document(groups=[{'name':'g1','opers':[{'name':'A'}]},
                                       {'name':'g2','opers':[{'name':'B'}]}]))

    # ------------------------------------------------------------------
    # actions
    # ------------------------------------------------------------------
    def test_actions_must_be_a_non_empty_list_of_objects(self):
        for actions in ([],'x',None):
            with self.subTest(actions=actions):self.rejected(document(actions=actions),'actions')
        for actions in ([None],[1]):
            with self.subTest(actions=actions):self.rejected(document(actions=actions),'动作')

    def test_unknown_and_click_swipe_actions_stay_unsupported(self):
        for kind in ('Click','Swipe','click','Unknown',''):
            with self.subTest(kind=kind):
                self.rejected(document(actions=[{'type':kind}]),'不受支持')

    def test_target_actions_need_name_or_location_and_never_mask_bad_fields(self):
        bad=({'type':'Deploy'},{'type':'Deploy','name':''},{'type':'Deploy','name':' '},
             {'type':'Deploy','name':None,'location':[1,2]},
             {'type':'Deploy','name':'A','location':[1]},
             {'type':'Deploy','name':'A','location':[1,2.0]},
             {'type':'Deploy','name':'A','location':[1,True]},
             {'type':'Deploy','name':'A','location':[-1,2]},
             {'type':'Deploy','name':'A','location':[1,2,3]},
             {'type':'Skill','location':[1,2,3]},
             {'type':'Retreat','location':'1,2'},
             {'type':'SkillUsage','name':123,'location':[1,2]},
             {'type':'BulletTime'})
        for action in bad:
            with self.subTest(action=action):self.rejected(document(actions=[action]))
        good=({'type':'Deploy','name':'A'},
              {'type':'Deploy','location':[1,2]},
              {'type':'Skill','name':'A'},
              {'type':'Retreat','location':[0,0]},
              {'type':'SkillUsage','name':'A','location':[1,2]},
              {'type':'BulletTime','name':'A'})
        for action in good:
            with self.subTest(action=action):self.accepted(document(actions=[action]))

    def test_move_camera_requires_exactly_two_finite_numbers(self):
        for distance in (None,4.5,[1],[1,2,3],['1',2],[True,0],[float('nan'),0],
                         [float('inf'),0],[1,float('-inf')],{'x':1,'y':2}):
            with self.subTest(distance=distance):
                self.rejected(document(actions=[{'type':'MoveCamera','distance':distance}]),'distance')
        self.accepted(document(actions=[{'type':'移动镜头','distance':[4.5,-2]}]))

    def test_set_unit_location_requires_name_and_integer_pair(self):
        for action in ({'type':'SetUnitLocation'},
                       {'type':'SetUnitLocation','name':''},
                       {'type':'SetUnitLocation','name':'A'},
                       {'type':'SetUnitLocation','name':'A','location':[1]},
                       {'type':'SetUnitLocation','name':'A','location':[1.5,2]},
                       {'type':'SetUnitLocation','name':'A','location':[1,True]},
                       {'type':'SetUnitLocation','name':'A','location':[-1,2]}):
            with self.subTest(action=action):self.rejected(document(actions=[action]),'SetUnitLocation')
        self.rejected(document(actions=[{'type':'设置单位坐标','name':'','location':[5,6]}]))
        self.accepted(document(actions=[{'type':'设置单位坐标','name':'A','location':[5,6]}]))

    def test_legacy_fieldless_actions_remain_compatible(self):
        self.accepted(document(actions=[{'type':kind} for kind in
            ('SpeedUp','Output','ResetStopwatch','SkillDaemon','二倍速','打印','重置全局计时器','摆完挂机')]))

    def test_timeout_normalization_and_skilldaemon_append_are_preserved(self):
        saved=self.accepted(document(actions=[{'type':'Deploy','name':'A','timeout':300000}]))
        self.assertEqual([a['timeout'] for a in saved['actions']],[180000,180000])
        self.assertEqual(saved['actions'][-1]['type'],'SkillDaemon')
        saved=self.accepted(document(actions=[{'type':'SkillDaemon','timeout':500}]))
        self.assertEqual(saved['actions'][0]['timeout'],500)

    def test_non_object_documents_are_candidate_errors(self):
        for doc in (None,[],'x',3):
            with self.subTest(doc=doc):
                with self.assertRaises(ValueError):self.download(doc)


class SupportsModeTests(unittest.TestCase):
    def test_bool_difficulty_is_never_accepted(self):
        for value in (True,False):
            for mode in ('normal','raid'):
                with self.subTest(value=value,mode=mode):
                    self.assertFalse(jobs.supports_mode({'difficulty':value},mode))

    def test_declared_difficulty_matrix(self):
        for difficulty,normal,raid in ((1,True,False),(2,False,True),(3,True,True)):
            for mode,expected in (('normal',normal),('raid',raid)):
                with self.subTest(difficulty=difficulty,mode=mode):
                    self.assertEqual(jobs.supports_mode({'difficulty':difficulty},mode),expected)

    def test_zero_or_missing_difficulty_uses_text_fallback(self):
        cases=[({},True,False),
               ({'doc':{'title':'普通关作业'}},True,False),
               ({'doc':{'title':'突袭关作业'}},False,True),
               ({'stage_name':'DV-1#f#'},False,True)]
        for extra,normal,raid in cases:
            doc={'difficulty':0,**extra}
            with self.subTest(doc=doc):
                self.assertEqual(jobs.supports_mode(doc,'normal'),normal)
                self.assertEqual(jobs.supports_mode(doc,'raid'),raid)
        self.assertTrue(jobs.supports_mode({},'normal'))
        self.assertFalse(jobs.supports_mode({},'raid'))

    def test_other_difficulty_values_are_rejected(self):
        for value in (4,-1,1.0,0.0,'3',None,[],{}):
            for mode in ('normal','raid'):
                with self.subTest(value=value,mode=mode):
                    self.assertFalse(jobs.supports_mode({'difficulty':value},mode))


class JobStoreVersionWiringTests(unittest.TestCase):
    def test_direct_store_keeps_default_and_accepts_explicit_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(jobs,'Catalog') as catalog,patch.object(jobs,'DATA',Path(tmp)):
                catalog.return_value.code.return_value='DV-1'
                self.assertEqual(JobStore().runtime_version,jobs.DEFAULT_RUNTIME_VERSION)
                self.assertEqual(JobStore(runtime_version='6.30.0').runtime_version,'6.30.0')

    def test_runner_injects_actual_core_version_into_job_store(self):
        core=Mock();core.asst.get_version.return_value='v6.21.4'
        with patch('autostory.controller.JobStore') as store_cls:
            runner=Runner(core,Mock(),history=Mock())
        store_cls.assert_called_once_with(runtime_version='6.21.4')
        self.assertEqual(runner.execution_context,'6.21.4')

    def test_runner_uses_documented_fallback_when_version_is_not_text(self):
        core=Mock();core.asst.get_version.return_value=None
        with patch('autostory.controller.JobStore') as store_cls:
            Runner(core,Mock(),history=Mock())
        store_cls.assert_called_once_with(runtime_version=jobs.DEFAULT_RUNTIME_VERSION)


if __name__=='__main__':unittest.main()
