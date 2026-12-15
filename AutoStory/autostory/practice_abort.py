"""Reject one interrupted exercise only after proving return to its map."""
import time
from .common import DATA,now,write_json
from .home_observation import navigation_regions
from .recovery import PracticeFailure,recover_practice

class StalledExercise:
    """Read-only guard for a native task still waiting on a two-star result.

    It cannot report a pass. Core.run stops the native task in its finally
    block before the caller is allowed to handle a practice loss.
    """
    def __init__(self,device,vision,code):
        self.device,self.vision,self.code=device,vision,code
        self.start=None
        self.disabled=False
        self.next_check=None
        self.first=None
        self.evidence=DATA/'screens'/'exercise-stalled'/f'{time.time_ns()}-{code}'

    def event(self,event):
        d=event.get('details',{})
        task=d.get('task')
        tid=event.get('taskid')
        if event.get('msg')==20002 and task in ('BattleStartExercise','BattleStartNormal','BattleStartRaid'):
            if self.start or task!='BattleStartExercise' or tid is None or event.get('taskchain')!='Copilot':
                self.disabled=True
            else:self.start=event
        if not self.start or tid!=self.start['taskid'] or event.get('taskchain')!='Copilot':return
        if event.get('msg') in (10000,10002):self.disabled=True
        if (self.next_check is None and event.get('msg')==20003 and event.get('what')=='ExceededLimit'
                and task=='BattlePauseCancel' and type(d.get('exec_times')) is int
                and type(d.get('max_times')) is int and 0<d['max_times']<=d['exec_times']):
            self.limit=event
            self.next_check=time.monotonic()+8

    def poll(self):
        if self.disabled or self.next_check is None or time.monotonic()<self.next_check:return
        from .navigation import header_matches,is_settlement
        from .resilient_ocr import OCRBackendChanged
        import cv2
        self.next_check=time.monotonic()+4
        image=self.device.shot()
        roi=(30,240,310,160)
        medal=self.vision.match(image,'StageDrops-Stars-2',roi,.92)
        if not medal or self.vision.match(image,'StageDrops-Stars-3',roi,.88):
            self.first=None
            return
        try:texts=self.vision.texts(image)
        except OCRBackendChanged:
            self.first=None
            return
        if not is_settlement(texts) or not header_matches(texts,self.code):
            self.first=None
            return
        current={'at':now(),'match':medal,'texts':texts}
        self.evidence.mkdir(parents=True,exist_ok=True)
        cv2.imencode('.png',image)[1].tofile(str(self.evidence/('1.png' if self.first else '0.png')))
        if self.first is None:
            self.first=current
            self.next_check=time.monotonic()+1
            return
        write_json(self.evidence/'result.json',dict(start=self.start,limit=self.limit,frames=[self.first,current]))
        raise PracticeFailure(f'{self.code} 演习中断后两次核对均为二星，结束本次演习',self.evidence)

def exercise_abort(events):
    return _pause_abort(events,'BattleStartExercise')

def _pause_abort(events,expected):
    starts=[(i,e) for i,e in enumerate(events) if e.get('msg')==20002 and
            e.get('details',{}).get('task') in ('BattleStartExercise','BattleStartRaid','BattleStartNormal')]
    if len(starts)!=1 or starts[0][1]['details']['task']!=expected:return None
    start_index,start=starts[0];task_id=start.get('taskid')
    if task_id is None or start.get('taskchain')!='Copilot':return None
    for i,event in enumerate(events):
        d=event.get('details',{})
        if not (i>start_index and event.get('taskid')==task_id and event.get('taskchain')=='Copilot'
                and event.get('msg')==20003 and event.get('what')=='ExceededLimit'
                and d.get('task')=='BattlePauseCancel' and type(d.get('exec_times')) is int
                and type(d.get('max_times')) is int and 0<d['max_times']<=d['exec_times']):continue
        complete=next((e for e in events[i+1:] if e.get('msg')==10002 and e.get('taskid')==task_id
                       and e.get('taskchain')=='Copilot'),None)
        if complete:return {'start':start,'limit':event,'complete':complete}
    return None

def check_aborted_formal(nav,prefix,code,mode,events):
    """A return to the map is never a win. Only resolve a confirmed non-clear."""
    from .campaign import catalogue
    from .common import check_stop
    from .recovery import FormalFailure
    from .story_zones import on_target_map
    expected={'normal':'BattleStartNormal','raid':'BattleStartRaid'}.get(mode)
    if not expected:return
    proof=_pause_abort(events,expected)
    if not proof or any(e.get('msg') in (0,1,10000) for e in events):return
    evidence=DATA/'screens/formal-aborts'/f'{time.time_ns()}-{code}-{mode}'
    check_stop()
    image,texts=nav.observe(str(evidence/'return'))
    if not on_target_map(image,texts,prefix,catalogue()['profiles']):return
    write_json(evidence/'callbacks.json',proof)
    # Read the exact detail twice. Leave the paid reservation untouched even
    # if the current client returns some or all of the sanity on failure.
    first=nav.find(code,mode=mode)
    check_stop();nav.d.invalidate_frame()
    second=nav.detail(code,mode)
    if not all(row.get('code')==code and row.get('mode')==mode
               and row.get('state')=='uncleared' and row.get('stars')==0 for row in (first,second)):
        raise RuntimeError('正式作战中断后两次未能确认关卡仍未通关，保留理智预留，禁止自动重发')
    write_json(evidence/'result.json',dict(at=now(),code=code,mode=mode,observations=[first,second],
                                         game_result='not_cleared',sanity_spent=None))
    raise FormalFailure(f'{code} 正式作战中断，已两次核实仍未通关，保留全部理智预留并停止',evidence)


def reject_aborted_practice(nav,prefix,code,mode,events):
    abort=exercise_abort(events)
    if abort is None:
        # This hook is only used for exercises. A partial abort record must not
        # fall through to settlement-star matching and authorize a paid run.
        if any(e.get('msg')==20003 and e.get('what')=='ExceededLimit'
               and e.get('details',{}).get('task')=='BattlePauseCancel' for e in events):
            raise RuntimeError('MAA 演习中断回调不完整，禁止将结算页判为演习通过')
        return
    evidence=DATA/'screens/practice-aborts'/f'{time.time_ns()}-{code}-{mode}'
    from .motion import UnsettledFrameError
    try:image,texts=nav.observe(str(evidence/'returned-map'))
    except UnsettledFrameError:
        image,texts=None,[]
    page,_=navigation_regions(texts)
    from .navigation import is_settlement,header_matches
    write_json(evidence/'observation.json',{'at':now(),'code':code,'mode':mode,'callbacks':abort,
               'page':page,'texts':texts,'game_result':'unverified','may_start_formal':False})
    recovered=None
    if any(x.get('text') in ('放弃行动','继续行动') for x in texts):
        raise RuntimeError('演习中断后画面可能仍在战斗，停止后续操作')
    if page!='map' or not nav.visible_stages(texts,prefix):
        # The exact exercise-only abort proof permits waiting through loading.
        # Recovery itself only clicks a failed result/target settlement, never
        # an unknown frame or a paused battle, and has a bounded deadline.
        if is_settlement(texts) and not header_matches(texts,code):
            raise RuntimeError('演习中断后结算关卡不符，停止后续操作')
        recovered=recover_practice(nav,code,mode,prefix)
    row=nav.find(code,mode=mode)
    if (row.get('code')!=code or row.get('mode')!=mode or row.get('state') not in ('uncleared','partial')):
        raise RuntimeError('演习中断后目标关卡或难度未确认，停止后续操作')
    write_json(evidence/'result.json',{'at':now(),'kind':'practice_execution_aborted','game_result':'unverified',
               'code':code,'mode':mode,'callbacks':abort,'returned_detail':row,'recovery':recovered,'may_start_formal':False})
    failure=PracticeFailure(f'{code} 演习执行中断：MAA 取消暂停超过次数；已确认返回目标地图，未取得通关结算，跳过此作业',evidence)
    failure.recovered=True;failure.failure_kind='execution_aborted';failure.game_result='unverified'
    raise failure
