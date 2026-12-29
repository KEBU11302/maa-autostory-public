from __future__ import annotations
import hashlib
import copy
import re
import time
from datetime import datetime,timezone
from .common import DATA, MAA, settings, read_json, write_json, now, log, check_stop, DeviceUnavailableError
from .jobs import JobStore, JobServiceUnavailable, match_job, assigned_document, support_allowed, DEFAULT_RUNTIME_VERSION
from .campaign import catalogue,export_coverage,stage_info,execution_blockers,formal_without_practice
from .navigation import is_settlement,header_matches
from .navigation_errors import ChapterEntryUnavailable
from .navigation_recovery import locate
from .terminal_navigation import TerminalNavigationError
from .completion import summarize_execution,full_activity_groups,activity_progress_groups
from .activity_completion import ActivityAlreadyComplete
from . import workflow
from .resilient_ocr import OCRBackendChanged
from .run_ledger import stage_entry,reserve_practice,transition,validate_stages,optional_limit,limit_reached
from .operator_details import OperatorInspector
from .skill_training import SkillTrainer,TrainingUnavailableError,training_plan
from .recovery import (PracticeFailure,FormalFailure,RecoveryFailure,PracticeBudgetExhausted,StateIntegrityError,
                       empty_exercise_medals,failure_screen,recover_practice)


def formal_limit(config):
    """None means unlimited; zero remains an explicit zero-battle allowance."""
    limit=config.get('max_battles_per_run')
    if limit is not None and (type(limit) is not int or limit<0):
        raise ValueError('正式作战次数上限必须为非负整数或 null（不限次数）')
    return limit


def formal_limit_reached(ledger):
    return ledger['limit'] is not None and ledger['count']>=ledger['limit']


def resume_budget(old,config):
    """Lift an explicitly removed cap without refunding any spent resources."""
    if (not isinstance(old,dict) or 'limit' not in old
        or not all(type(old.get(k)) is int and old[k]>=0 for k in ('sanity','count'))
        or (old['limit'] is not None and
            (type(old['limit']) is not int or old['limit']<0 or old['count']>old['limit']))):
        raise RuntimeError('没有有效的全目录检查点，无法续跑')
    ledger=copy.deepcopy(old)
    if 'max_battles_per_run' in config and formal_limit(config) is None:
        ledger['limit']=None
    if 'max_practice_attempts_per_run' in config:
        optional_limit(ledger.get('practice_limit'))
        if type(ledger.get('practice_count',0)) is not int or ledger.get('practice_count',0)<0:
            raise StateIntegrityError('演习尝试检查点无效，停止续跑')
        if optional_limit(config['max_practice_attempts_per_run']) is None:
            ledger['practice_limit']=None
    if 'max_candidates_per_stage' in config:
        validate_stages(ledger)
        if optional_limit(config['max_candidates_per_stage'],1) is None:
            for item in ledger.get('stages',{}).values():item['candidate_limit']=None
    return ledger


def candidate_match(doc,box,*,existing_only=False):
    config=settings()
    if existing_only:
        return match_job(doc,box,allow_support=support_allowed(config))
    plan=training_plan(doc,box,config,match_job)
    if plan['status']!='blocked' or not support_allowed(config):return plan
    # Borrow only when the own roster cannot field the job even after the
    # authorized skill training, and exactly one slot remains empty.
    supported=training_plan(doc,box,config,lambda d,b:match_job(d,b,allow_support=True))
    return supported if supported['status']!='blocked' else plan


def chapter_budget(prefix,*,automatic=False):
    """An explicit restart keeps spent attempts. Never replay an ambiguous paid start."""
    previous=read_json(DATA/'chapter-checkpoint.json',{})
    if automatic and isinstance(previous,dict) and (
            previous.get('chapter')!=prefix or previous.get('action')!='run-pending'
            or previous.get('state')!='running'):
        return None
    if not isinstance(previous,dict) or previous.get('chapter')!=prefix:
        raise StateIntegrityError('续跑章节与检查点不一致')
    config=settings()
    ledger=resume_budget(previous.get('budget'),config)
    validate_stages(ledger)
    for item in ledger.get('stages',{}).values():
        for attempt in item['attempts']:
            if attempt.get('phase') in ('formal_started','formal_reserved','mode_mismatch'):
                raise StateIntegrityError('上次正式作战尚未确认，禁止自动重发')
    ledger['sanity']=min(ledger['sanity'],int(config.get('max_sanity_per_run',200)))
    for name,cap in [('limit',formal_limit(config)),('practice_limit',optional_limit(config.get('max_practice_attempts_per_run')))]:
        if cap is not None:ledger[name]=min(cap,ledger[name]) if ledger.get(name) is not None else cap
    return ledger


def candidate_priority(candidate):
    match=candidate.get('match',{})
    assigned=match.get('assignment',[])
    # A missing author hint is less likely to prevent formation than an
    # explicit but unverified skill/mastery or module requirement.
    unknowns=[reason for op in assigned for reason in op.get('unknown',[])]
    unknown=(match.get('untrained_count',0),sum(reason in ('技能/专精待实测','模组待实测','模组等级待实测') for reason in unknowns),len(unknowns))
    ident=candidate['id'];identity=(0,ident) if type(ident) is int else (1,str(ident))
    # An own-roster job always precedes one that must borrow a support unit.
    return (match.get('status')=='blocked',bool(match.get('needs_support')),unknown,len(assigned) or 99,-candidate.get('like',0),identity)


def pending_priority(candidate):
    """Rank already-owned assignments without treating one missing note as N risks."""
    blocked, support, unknown, count, popularity, ident = candidate_priority(candidate)
    missing = sum(op.get('unknown', []).count('作者未完整注明练度')
                  for op in candidate.get('match', {}).get('assignment', []))
    # Keep real skill and module uncertainty above community votes. Within
    # the same order of magnitude, prefer a shorter reproducible lineup.
    votes = max(0, -popularity)
    tier = len(str(votes)) if votes else 0
    return (blocked, support, unknown[:2], unknown[2]-missing, bool(missing),
            -tier, count, popularity, ident)


def stage_priority(stage):
    eligible=[c for c in stage.get('candidates',[]) if c.get('match',{}).get('status')!='blocked']
    if stage.get('state') not in ('uncleared','partial') or not eligible:return (1,1,(999,999,999),999,999,stage['code'])
    best=min(eligible,key=candidate_priority)
    score=candidate_priority(best)
    cost=stage.get('cost') if stage.get('cost') is not None else 999
    return (0,score[1],score[2],cost,score[3],stage['code'])


def search_extendable(meta):
    if isinstance(meta,dict) and meta.get('stop_reason')=='local_previews':return True
    return (isinstance(meta,dict) and type(meta.get('pages')) is int and meta['pages']>0
            and not meta.get('exhausted') and meta.get('stop_reason') in ('eligible','limit','legacy_page_cap','page_cap'))


def search_incomplete(meta):
    return isinstance(meta,dict) and meta.get('stop_reason')=='source_incomplete'

def box_is_stale(box,max_age=1800):
    try:
        at=datetime.fromisoformat(box['syncTime'])
        age=(datetime.now(timezone.utc)-at).total_seconds()
        return age<0 or age>max_age
    except (KeyError,TypeError,ValueError):return True


def assert_execution_unlocked():
    if (DATA/'execution-lock.json').exists():
        raise StateIntegrityError('上次出现作战模式异常，可能已消耗理智；执行已锁定，请核对 execution-lock.json 与游戏状态后处理，不能自动续跑或重置额度')


def ledger_failure(item,job,job_sha,team_sha):
    from .attempts import outcome_stamp
    latest=None;seen={}
    for attempt in item['attempts']:
        if (attempt.get('phase') in ('practice_failed','formal_failed','verified') and
            type(attempt.get('job_id')) is type(job) and attempt['job_id']==job and
            attempt.get('job_sha')==job_sha and attempt.get('team_sha')==team_sha):
            stamp=outcome_stamp(attempt.get('updated_at',attempt.get('at')))
            if stamp in seen and seen[stamp]!=attempt['phase']:
                raise StateIntegrityError('同一作业的检查点终态同秒冲突')
            seen[stamp]=attempt['phase']
            if latest is None or stamp>latest[0]:latest=(stamp,attempt)
    if latest and latest[1]['phase']!='verified':
        return {'reason':'检查点已确认该作业与当前阵容失败','outcome':latest[1]['phase']}
    return None

def build_plan(prefix, *, pending_only=False, target=None):
    workflow.update('planning',chapter=prefix,code='')
    box=read_json(DATA/'operators.json') or read_json(MAA/'data/OperBoxData.json',{})
    progress=read_json(DATA/'progress.json',{})
    store=JobStore();plan=[]
    allowed=set(store.catalog.stages(prefix))
    for row in sorted(progress.values(),key=lambda r:int(r['code'].rsplit('-',1)[-1]) if r['code'].rsplit('-',1)[-1].isdigit() else 999):
        if row['code'] not in allowed:continue
        mode=row.get('mode','normal')
        if target is not None and (row['code'],mode)!=target:continue
        if pending_only and (mode not in ('normal','raid') or row['state'] not in ('uncleared','partial')
                             or stage_info(row['code'],mode).get('group') != prefix):
            continue
        record={'code':row['code'],'mode':mode,'state':row['state'],'cost':row.get('cost'),'candidates':[]}
        record['blockers']=execution_blockers(stage_info(row['code'],mode))
        if row['state'] in ('uncleared','partial') and not record['blockers']:
            check_stop();workflow.update('planning',code=row['code'],mode=mode)
            log(f'搜索 {row["code"]} 的作业')
            def match_preview(doc):
                return candidate_match(doc,box,existing_only=True) if pending_only else candidate_match(doc,box)
            accept=lambda doc:match_preview(doc)['status']!='blocked'
            items=store.pending_candidates(row['code'],mode,accept) if pending_only else store.search(row['code'],mode=mode,accept=accept)
            for item in items:
                match=match_preview(item['preview'])
                record['candidates'].append({'id':item['id'],'title':item['preview'].get('doc',{}).get('title',''),
                    'url':item.get('source_url',f'https://prts.plus/copilot/{item["id"]}'),
                    'source':item.get('source','PRTS Plus'),'provenance':item.get('provenance',[]),
                    'like':item.get('like',0),'match':match})
            record['candidates'].sort(key=pending_priority if pending_only else candidate_priority)
            record['search']=getattr(store,'last_search',{})
        plan.append(record)
        if record['candidates']:
            write_json(DATA/'plan.json',{'chapter':prefix,'at':now(),'box_time':box.get('syncTime'),'stages':plan})
    plan.sort(key=stage_priority)
    write_json(DATA/'plan.json',{'chapter':prefix,'at':now(),'box_time':box.get('syncTime'),'stages':plan})
    log(f'作业计划已保存：{prefix}，{sum(bool(x["candidates"]) for x in plan)} 关有检索结果')
    return plan

class Runner:
    @property
    def phase(self):return getattr(self,'_phase','starting')

    @phase.setter
    def phase(self,value):
        self._phase=value
        fields={'chapter':getattr(self,'current_prefix',''),'code':getattr(self,'current_code',''),
                'mode':getattr(self,'current_mode','normal')}
        if value=='recovery':fields['message']='演习未通过，正在确认返回地图后更换作业'
        workflow.update('verify' if value=='recovery' else value,**fields)

    def __init__(self,core,nav,history=None):
        from .attempts import AttemptHistory
        self.core=core;self.nav=nav;self.d=nav.d;self.v=nav.v
        self.core.profile_vision=self.v
        self.nav.core=core
        version=core.asst.get_version()
        self.execution_context=version.lstrip('v') if isinstance(version,str) else DEFAULT_RUNTIME_VERSION
        # The live runtime version gates job minimum_required; direct JobStore
        # constructions outside Runner keep the documented default.
        self.store=JobStore(runtime_version=self.execution_context)
        self.history=history if history is not None else AttemptHistory()
        self.inspector=OperatorInspector(core,self.d,self.v)
        self.trainer=SkillTrainer(core,nav,settings)

    def history_call(self,method,*args,**kwargs):
        try:return getattr(self.history,method)(*args,**kwargs)
        except Exception as exc:
            raise StateIntegrityError('作业尝试记录不可用，停止执行：'+str(exc)) from exc

    def recover_previous_failures(self):
        budgets=[]
        for name in ('campaign-results.json','chapter-checkpoint.json'):
            report=read_json(DATA/name,{})
            if not isinstance(report,dict):raise StateIntegrityError('历史检查点格式无效，停止执行')
            budgets.append(report.get('budget',{}))
        self.history_call('recover_checkpoints',budgets)

    def result(self,code,trial,mode='normal'):
        """Verify settlement before advancing; task completion alone is insufficient."""
        evidence=DATA/'screens'/'settlements'/f'{int(time.time())}-{code}-{mode}-{"trial" if trial else "battle"}'
        self.last_result_evidence=evidence
        partial_frames=0
        empty_frames=0
        sync_frames=0;retried=False
        story_opened=story_skipped=False
        for index in range(35):
            check_stop();im=self.d.shot(evidence/f'{index:02d}.png')
            template='StageDrops-Stars-Adverse' if mode=='raid' else 'StageDrops-Stars-3'
            win=self.v.match(im,template,(30,240,310,160),.88)
            try:texts=self.v.texts(im)
            except OCRBackendChanged:
                partial_frames=0
                empty_frames=0
                sync_frames=0
                write_json(evidence/f'{index:02d}.json',{'at':now(),'discarded':'OCR backend changed; recapture required'})
                continue
            words=' '.join(x['text'] for x in texts)
            # A two-star normal exercise has a success banner too. Keep that
            # page until the medals have settled. A paid partial is terminal.
            partial=None
            if mode=='normal' and not win and is_settlement(texts):
                partial=self.v.match(im,'StageDrops-Stars-2',(30,240,310,160),.92)
            # A lost raid exercise can show the same three dark emblems
            # as a normal loss. Wait here before acknowledging the page.
            empty=(trial and mode in ('normal','raid') and not win and not partial
                   and empty_exercise_medals(im,texts,code))
            empty_frames=empty_frames+1 if empty else 0
            write_json(evidence/f'{index:02d}.json',{'at':now(),'words':words,'match':win,'template':template,
                                                    'two_star_match':partial,'empty_exercise_frames':empty_frames})
            if failure_screen(texts):return False
            if win and header_matches(texts,code):
                return True
            if win:raise RuntimeError('结算成功标记存在，但关卡编号未确认，停止后续操作')
            if not trial and '跳过' in words and stage_info(code,mode).get('active_only'):
                from .recovery import story_action
                from .startup import foreground,GAME
                action=story_action(texts,code)
                if action:
                    if foreground(self.d)!=GAME:raise RuntimeError('剧情前台变化，暂停操作')
                    if action=='skip' and not story_skipped:
                        check_stop();self.d.tap(798,462,2)
                        story_skipped=True
                        log(f'{code} 已跳过同关行动后剧情，等待结算')
                    elif action=='open' and not story_opened and not story_skipped:
                        check_stop();self.d.tap(1180,52,1.2)
                        story_opened=True
                    else:time.sleep(.6)
                    continue
            if '战斗记录未能成功同步' in words:
                from .recovery import result_sync_retry
                from .startup import foreground,GAME
                partial_frames=0
                button=result_sync_retry(im,texts)
                if not button or retried or foreground(self.d)!=GAME:
                    raise RuntimeError('战斗记录同步未确认，保留现场，不再重试')
                sync_frames+=1
                if sync_frames==2:
                    check_stop()
                    self.d.tap(*button,2.6)
                    retried=True
                    log(f'{code} 已重试同步本场战斗记录一次，等待星级结算')
                else:time.sleep(.5)
                continue
            sync_frames=0
            if empty:
                partial_frames=0
                if empty_frames>=3:
                    raise PracticeFailure(f'{code} 演习结算连续三帧均为零星',evidence)
                time.sleep(.8)
                continue
            if partial:
                if not header_matches(texts,code):raise RuntimeError('二星结算关卡编号未确认，停止后续操作')
                partial_frames+=1
                if partial_frames>=2:
                    error=PracticeFailure if trial else FormalFailure
                    raise error(f'{code} {"演习" if trial else "正式作战"}仅二星，未达到三星',evidence)
                time.sleep(.8)
                continue
            partial_frames=0
            if (mode=='normal' or (trial and mode=='raid')) and is_settlement(texts) and index<3:
                time.sleep(.8)
                continue
            # Acknowledge mission-complete transition / experience page only.
            if any(s in words for s in ('行动结束','演习结束','MISSION ACCOMPLISHED','等级提升')):
                self.d.tap(1255,180,.8)
            else:time.sleep(.8)
        raise RuntimeError('未取得三星结算证据，禁止记录通关')

    def exit_result(self):
        invite_frames=0;dismissed=False
        for _ in range(30):
            check_stop()
            im,t=self.nav.observe()
            if any(x['text'] in ('开始行动','开始作战','开始突袭') for x in t):return
            if self.nav.visible_stages(t,self.current_prefix):return
            words=' '.join(x['text'] for x in t)
            if any(s in words for s in ('任务失败','行动失败')):raise RuntimeError('战斗失败，已暂停')
            if '可以使用代理指挥' in words:
                from .startup import foreground,GAME
                from .recovery import proxy_unlocked
                if dismissed or not proxy_unlocked(im,t,getattr(self,'current_code','')) or foreground(self.d)!=GAME:
                    raise RuntimeError('代理指挥解锁提示未确认，保留结算')
                check_stop();self.d.tap(1101,255,1.4);dismissed=True
                continue
            if '是否添加' in words or '为好友' in words:
                from .recovery import support_invite_cancel
                from .startup import foreground,GAME
                button=support_invite_cancel(im,t,getattr(self,'current_code',''))
                if not button or dismissed or foreground(self.d)!=GAME:
                    raise RuntimeError('未能确认助战好友弹窗的关闭按钮，保留结算页')
                invite_frames+=1
                if invite_frames==2:
                    check_stop()
                    self.d.tap(*button,1.2)
                    dismissed=True
                else:time.sleep(.4)
                continue
            invite_frames=0
            if is_settlement(t) or '等级提升' in words:self.d.tap(1255,180,1.2)
            else:time.sleep(.8)  # Loading/transition: wait without blindly clicking.
        raise RuntimeError('结算后未返回地图')

    def battle(self,code,path,trial,mode='normal',prepared=None):
        assert_execution_unlocked()
        if not trial:self.formal_dispatched=False
        row=prepared if prepared is not None else locate(self.nav,code,mode)
        if not trial and row['state']=='cleared':return 'already_cleared'
        if row['state'] not in ('uncleared','partial','cleared'):raise RuntimeError('关卡状态不确定，禁止启动战斗')
        im,t=self.nav.observe()
        if prepared is not None:
            from .navigation import detail_mode
            if not self.nav._detail_identity(im,t,code) or detail_mode(t)!=mode:
                raise RuntimeError('开战前关卡或难度发生变化，未发送作战任务')
        if trial:
            if not self.nav.click_text(['演习','开始演习'],t,exact=True):raise RuntimeError('此关没有可确认的演习入口')
            im,t=self.nav.observe()
            words=' '.join(x['text'] for x in t)
            if '不足' in words and any(s in words for s in ('演习券','演习次数')):
                raise PracticeBudgetExhausted('演习次数不足，已暂停；不会跳过演习直接正式作战')
            if '演习' not in words and not self.v.match(im,'BattleStartExercise'):
                raise RuntimeError('未确认演习模式，禁止开始战斗')
        else:
            if ('开始突袭' if mode=='raid' else '开始行动') not in ' '.join(x['text'] for x in t):raise RuntimeError('正式作战入口未确认')
        support=bool(getattr(self,'support_required',False))
        params={'filename':str(path),'formation':True,'formation_index':int(settings().get('formation_index',4)),
                'ignore_requirements':False,'support_unit_usage':1 if support else 0,'use_sanity_potion':False,'loop_times':1,'add_trust':False}
        required='BattleStartExercise' if trial else ('BattleStartRaid' if mode=='raid' else 'BattleStartNormal')
        def reject_mode(event):
            # Persist a separate interlock first: even starting a new round must
            # not erase uncertainty about an unexpected potentially paid start.
            lock={'at':now(),'code':code,'mode':mode,'expected':required,'actual_event':event,
                  'reason':'作战模式与请求不符，可能已产生正式消耗，需要核对后解锁'}
            write_json(DATA/'execution-lock.json',lock)
            record=getattr(self,'active_attempt',None)
            if record is not None:
                transition(record,'mode_mismatch',expected_start=required,unexpected_event=event)
                self.persist_checkpoint()
            raise StateIntegrityError('MAA 开战模式不符，已立即停止并锁定执行；请核对游戏与预算')
        from .practice_abort import StalledExercise
        guard=StalledExercise(self.d,self.v,code) if trial and mode=='normal' else None
        def on_event(event):
            if guard:guard.event(event)
            task=event.get('details',{}).get('task')
            if event.get('msg')==20002 and task in ('BattleStartExercise','BattleStartRaid','BattleStartNormal'):
                if task!=required:reject_mode(event)
                record=getattr(self,'active_attempt',None)
                if record is not None:
                    transition(record,'practice_started' if trial else 'formal_started',start_task=task,start_event=event)
                    self.persist_checkpoint()
        # Once dispatched, a missing callback cannot prove no paid start.
        if not trial:self.formal_dispatched=True
        from .core import CoreTaskError
        try:events=self.core.run('Copilot',params,timeout=900,event_hook=on_event,**({'poll_hook':guard.poll} if guard else {}))
        except CoreTaskError as exc:
            # A rejected formation before any start is provably free. Practice,
            # zero-sanity formal runs and an unborrowable support may then
            # switch to another job instead of stopping the whole run.
            if trial or support or getattr(self,'free_formal',False):
                from .formation_recovery import reject_formation
                reject_formation(self.nav,getattr(self,'current_prefix',''),code,mode,exc,support=support)
            raise
        starts=[e.get('details',{}).get('task') for e in events if e.get('msg')==20002]
        actual_starts={s for s in starts if s in ('BattleStartExercise','BattleStartRaid','BattleStartNormal')}
        if actual_starts!={required}:
            wrong=next((e for e in events if e.get('msg')==20002 and e.get('details',{}).get('task') in actual_starts-{required}),None)
            if wrong:reject_mode(wrong)
            raise RuntimeError('MAA 未提供预期作战模式的开始证据，停止后续操作')
        if trial:
            from .practice_abort import reject_aborted_practice
            reject_aborted_practice(self.nav,getattr(self,'current_prefix',''),code,mode,events)
        elif not getattr(self,'free_formal',False):
            from .practice_abort import check_aborted_formal
            check_aborted_formal(self.nav,getattr(self,'current_prefix',''),code,mode,events)
        good=self.result(code,trial,mode)
        if not good:
            error=PracticeFailure if trial else FormalFailure
            raise error(f'{code} {"演习" if trial else "正式作战"}失败',self.last_result_evidence)
        self.exit_result()
        return 'four_star' if mode=='raid' else 'three_star'

    def inspect_assignment(self,doc,box,match,prefix,*,existing_only=False):
        # Reading one group's preferred operator may select a replacement.
        # Inspect that replacement too, until assignment stabilizes. Repeated
        # assignments cannot loop and unreadable details remain unknown.
        seen=set()
        while match['status']!='blocked':
            key=tuple((s['slot'],s['id'],s['operator'].get('skill',0)) for s in match.get('assignment',[]))
            if key in seen:break
            seen.add(key);self.phase='refresh'
            box,navigated=self.inspector.inspect(box,match);self.box=box
            if navigated:
                self.phase='navigation';self.nav.enter(prefix)
            match=candidate_match(doc,box,existing_only=True) if existing_only else candidate_match(doc,box)
        return box,match

    def run(self,prefix,box=None,budget_state=None,current_map=False,*,pending_only=False,target=None,
            check_balance=False,yield_after=None):
        assert_execution_unlocked()
        if budget_state is None:self.recover_previous_failures()
        from .attempts import roster_fingerprint,job_fingerprint,team_fingerprint
        self.current_prefix=prefix
        self.current_code='';self.current_mode='normal'
        self.last_activity_skip=None
        ledger=budget_state if budget_state is not None else {'sanity':int(settings().get('max_sanity_per_run',200)),
                'limit':formal_limit(settings()),'count':0}
        ledger.setdefault('practice_count',0)
        ledger.setdefault('practice_limit',optional_limit(settings().get('max_practice_attempts_per_run')))
        self.last_ledger=ledger
        # A user-opened map must survive planning. The saved roster can only
        # select candidates, never waive formation checks or paid-stage practice.
        existing_only=pending_only or current_map
        if current_map and (not isinstance(box,dict) or not box.get('own_opers')):
            raise StateIntegrityError('当前地图推图需要已保存的干员快照，请先更新干员')
        self.phase='refresh'
        box=box if box is not None else self.core.refresh_box()
        self.box=box
        if current_map:
            # The user already opened the event map. Re-navigation is both
            # unnecessary and vulnerable to animated event-entry screens.
            log(f'使用当前地图直接推图：{prefix}')
        else:
            self.phase='navigation'
            prior_skip=getattr(self.nav,'_full_activity_skip_enabled',False)
            self.nav._full_activity_skip_enabled=True
            try:
                self.nav.enter(prefix)
            except ActivityAlreadyComplete as complete:
                if prefix not in full_activity_groups(catalogue(),complete.proof):raise
                self.last_activity_skip=complete.proof
                write_json(DATA/'run-results.json',[])
                log(str(complete))
                self.last_completion=summarize_execution(catalogue(),read_json(DATA/'progress.json',{}),
                    [prefix],ledger,[{'group':prefix,'outcomes':[],'activity_completion':complete.proof}])
                return []
            finally:
                self.nav._full_activity_skip_enabled=prior_skip
        if not pending_only:
            self.phase='scan'
            if getattr(self,'resuming',False):self.nav.scan(prefix,incremental=True)
            else:self.nav.scan(prefix)
        self.phase='planning'
        def plan_targets():
            if target is not None and pending_only:
                return build_plan(prefix,pending_only=True,target=target)
            return build_plan(prefix,pending_only=True) if existing_only else build_plan(prefix)
        plan=plan_targets()
        if target is not None:
            if not pending_only:raise ValueError('单关执行只适用于已确认的补打目标')
            plan=[s for s in plan if (s['code'],s.get('mode','normal'))==target]
        if pending_only:
            # After a confirmed failed paid attempt, let untouched stages go
            # first. History still excludes the failed job and all its copies.
            def paid_loss(stage):
                key=stage['code']+':'+stage.get('mode','normal')
                attempts=ledger.get('stages',{}).get(key,{}).get('attempts',[])
                return any(a.get('phase')=='formal_failed' and a.get('game_result')!='not_started'
                           for a in attempts)
            plan.sort(key=paid_loss)
        candidate_limit=optional_limit(settings().get('max_candidates_per_stage'),1)
        budget=ledger['sanity'];count=ledger['count']
        outcomes=[]
        attempted=set()
        if existing_only:write_json(DATA/'run-results.json',[])
        def match_for_run(doc):
            return candidate_match(doc,box,existing_only=True) if existing_only else candidate_match(doc,box)
        def record(code,mode,result,job=None,reason='',evidence=None,*,skip_kind=None):
            row={'code':code,'mode':mode,'result':result,'at':now()}
            if job is not None:row['job']=job
            if reason:row['reason']=reason
            if evidence:row['evidence']=str(evidence)
            if skip_kind:row['skip_kind']=skip_kind
            outcomes.append(row);write_json(DATA/'run-results.json',outcomes)
        def checkpoint(state='running'):
            if callable(getattr(self,'campaign_checkpoint',None)):self.campaign_checkpoint()
            else:
                data={'at':now(),'chapter':prefix,'budget':ledger}
                if pending_only:data.update(action='run-pending',state=state)
                write_json(DATA/'chapter-checkpoint.json',data)
        self.persist_checkpoint=checkpoint
        if pending_only:checkpoint()
        while plan and not formal_limit_reached(ledger):
            check_stop()
            stage=plan.pop(0)
            code=stage['code'];mode=stage.get('mode','normal');key=code+':'+mode
            cost=stage.get('cost') if stage.get('cost') is not None else self.store.catalog.costs.get(code)
            if key in attempted:continue
            if stage['state'] not in ('uncleared','partial'):continue
            blockers=execution_blockers(stage_info(code,mode))
            if blockers:
                record(code,mode,'skipped',reason='；'.join(blockers));continue
            if type(cost) is not int or cost<0 or cost>budget:
                record(code,mode,'skipped',reason='关卡理智消耗未知或超过本轮剩余预算');continue
            rank=getattr(self,'event_rank',None) or (pending_priority if pending_only else candidate_priority)
            eligible=sorted((x for x in stage['candidates'] if x['match']['status']!='blocked'),key=rank)
            search_meta=stage.get('search',{})
            if not eligible and not search_extendable(search_meta):
                log(f'{code} 无符合已有干员条件的作业，跳过')
                partial=search_incomplete(search_meta)
                record(code,mode,'skipped',reason='作业来源未全部查完，当前没有匹配项' if partial else '没有符合当前干员条件的候选作业',
                       skip_kind='search_incomplete' if partial else 'no_candidates');continue
            self.current_code=code;self.current_mode=mode
            attempted.add(key)
            item=stage_entry(ledger,key,candidate_limit)
            stage_trials=item['practice_count'];candidate_cap=item['candidate_limit'];cleared=False
            start_trials=stage_trials
            checked_ids=set()
            while (eligible or search_extendable(search_meta)) and not formal_limit_reached(ledger):
                check_stop()
                if limit_reached(stage_trials,candidate_cap):break
                if yield_after is not None and stage_trials-start_trials>=yield_after:
                    record(code,mode,'deferred',reason='先给其他关卡演习机会，本轮稍后继续筛选')
                    break
                if not eligible:
                    log(f'{code} 当前候选已排除，继续检索后续作业页')
                    extra=self.store.search(code,mode=mode,exclude_ids=checked_ids,
                                            accept=lambda doc:match_for_run(doc)['status']!='blocked')
                    search_meta=self.store.last_search
                    eligible=[]
                    for result in extra:
                        if result['id'] in checked_ids:continue
                        checked_ids.add(result['id'])
                        matched=match_for_run(result['preview'])
                        if matched['status']!='blocked':
                            eligible.append({'id':result['id'],'like':result.get('like',0),'match':matched})
                    eligible.sort(key=rank)
                    if not eligible:break
                selected=eligible.pop(0)
                job=selected['id'];self.support_required=False
                checked_ids.add(job)
                try:
                    if not current_map and box_is_stale(box):
                        self.phase='refresh';box=self.core.refresh_box()
                        self.box=box
                        self.phase='navigation';self.nav.enter(prefix)
                    self.phase='planning'
                    try:path,doc,_=self.store.download(selected,code,mode=mode)
                    except (InterruptedError,DeviceUnavailableError,JobServiceUnavailable):raise
                    except (ValueError,RuntimeError,OSError) as exc:
                        record(code,mode,'candidate_rejected',job,str(exc))
                        log(f'{code} 作业 #{job} 无法使用：{exc}');continue
                    group_filter=getattr(self,'group_filter',None)
                    if callable(group_filter):
                        allowed=group_filter(doc)
                        if allowed!=doc:
                            log(f'{code} 作业 #{job} 排除已确认技能不足的替补，在原作业名单内重新匹配')
                            doc=allowed
                    match=match_for_run(doc)
                    if match['status']=='blocked':
                        record(code,mode,'candidate_rejected',job,'完整作业重新匹配未通过：'+'；'.join(match.get('reasons',[])))
                        continue
                    if not current_map:
                        if existing_only:box,match=self.inspect_assignment(doc,box,match,prefix,existing_only=True)
                        else:box,match=self.inspect_assignment(doc,box,match,prefix)
                    if match['status']=='blocked':
                        record(code,mode,'candidate_rejected',job,'技能详情核查后练度不满足：'+'；'.join(match.get('reasons',[])))
                        continue
                    if match['status']=='training_required':
                        if existing_only:
                            record(code,mode,'candidate_rejected',job,'当前任务不自动升级技能')
                            continue
                        self.phase='training'
                        try:box,trained,reason=self.trainer.apply(box,match)
                        except TrainingUnavailableError as exc:
                            # This typed rejection is raised before navigation,
                            # upgrades or ledger reservations. Real upgrade errors
                            # and user stops still terminate the task.
                            self.phase='planning'
                            record(code,mode,'candidate_rejected',job,str(exc))
                            log(f'{code} 作业 #{job}：{exc}，继续其他作业')
                            continue
                        self.box=box
                        self.phase='navigation';self.nav.enter(prefix)
                        match=candidate_match(doc,box)
                        if not trained or match['status'] in ('blocked','training_required'):
                            reason=reason or '补技能后重新匹配未通过：'+'；'.join(match.get('reasons',[]))
                            record(code,mode,'candidate_rejected',job,reason)
                            log(f'{code} 作业 #{job}：{reason}，继续其他作业');continue
                    self.phase='planning'
                    assigned=assigned_document(doc,match)
                    filter_job=getattr(self,'event_filter',None)
                    if callable(filter_job) and not match.get('needs_support'):
                        reason=filter_job(assigned)
                        if reason:
                            log(f'{code} 作业 #{job} 跳过：{reason}')
                            record(code,mode,'candidate_excluded',job,reason)
                            continue
                    job_sha=job_fingerprint(assigned);roster_sha=team_fingerprint(box,match,self.execution_context)
                    # Merge the latest ledger outcome first. A later history pass
                    # must never be overridden by an older ledger failure.
                    self.history_call('recover_checkpoints',[ledger])
                    prior=self.history_call('blocked',code,mode,job,job_sha,roster_sha)
                    if not prior:
                        prior=self.history_call('blocked_equivalent',code,mode,job_sha,roster_sha)
                    if not prior and self.execution_context=='6.20.1':
                        # Preserve old exact-account failures on first use. New records
                        # no longer become eligible due to an unrelated operator upgrade.
                        legacy=self.history_call('blocked',code,mode,job,job_sha,roster_fingerprint(box))
                        if legacy and self.history_call('latest',code,mode,job,job_sha,roster_sha) is None:
                            prior=self.history_call('record',code,mode,job,job_sha,roster_sha,
                                legacy['outcome'],legacy.get('reason',''),legacy.get('evidence'))
                    if prior:
                        reason='同一作业与干员条件已失败，跳过：'+prior.get('reason','')
                        log(f'{code} 作业 #{job} {reason}')
                        record(code,mode,'candidate_excluded',job,reason);continue
                    if limit_reached(ledger['practice_count'],ledger['practice_limit']):
                        raise PracticeBudgetExhausted(f'本轮已尝试演习 {ledger["practice_count"]} 次，达到上限，进度已保存')
                    # A confirmed zero-sanity stage without an exercise entry is
                    # tested by its formal run; a loss there spends nothing.
                    free=cost==0 and formal_without_practice(stage_info(code,mode))
                    self.support_required=bool(match.get('needs_support'));self.free_formal=False
                    if self.support_required:
                        log(f'{code} 作业 #{job} 自有干员缺 1 名，本次演习与正式作战由 MAA 借用助战：'+match.get('reasons',[''])[0])
                    write_json(path,assigned)
                    digest=hashlib.sha256(path.read_bytes()).hexdigest()
                    # Arrival is navigation, not an exercise attempt. Finish
                    # bounded recovery before reserving any attempt or sanity.
                    self.phase='navigation'
                    prepared=locate(self.nav,code,mode)
                    if prepared['state'] not in ('uncleared','partial','cleared'):
                        raise RuntimeError('定位后关卡状态不确定，未预留演习或理智')
                    if prepared['state']=='cleared' and 'stars' in prepared:
                        from .active_event import full_clear
                        if not full_clear(prepared,code,mode):
                            raise StateIntegrityError('现场星级或目标与通关标记不一致，未开战')
                        record(code,mode,'already_cleared',reason='现场已确认满星，未消耗演习次数或理智')
                        cleared=True
                        break
                    if existing_only:
                        if prepared.get('code')!=code or prepared.get('mode')!=mode:
                            raise StateIntegrityError('定位的关卡或难度与计划不符')
                        if prepared['state']=='cleared':
                            record(code,mode,'already_cleared',reason='现场已确认通关，未发起演习或正式作战')
                            cleared=True
                            break
                        if type(prepared.get('cost')) is not int or prepared['cost']!=cost:
                            raise StateIntegrityError('理智消耗与记录不一致，已保存新读数，未开战')
                    if check_balance and cost:
                        from .backlog import affordable
                        if not affordable(prepared, cost, stage_info(code,mode)):
                            record(code,mode,'skipped',reason='当前理智不足，未发起演习或正式作战')
                            break
                    self.active_attempt=reserve_practice(ledger,key,candidate_cap,job,job_sha,roster_sha)
                    stage_trials=item['practice_count']
                    cap_text='不限次数' if candidate_cap is None else str(candidate_cap)
                    if free:
                        transition(self.active_attempt,'practice_skipped',reason='零理智且无演习入口，以正式作战验证')
                        self.phase='formal';checkpoint()
                        log(f'{code} 无演习入口且不消耗理智，候选 #{job} 直接正式作战（本关第 {stage_trials}/{cap_text} 份）')
                        workflow.update(message=f'{code} 作业 #{job}：零理智关卡直接正式作战（第 {stage_trials} 份，{cap_text}）')
                    else:
                        self.phase='practice';checkpoint()
                        log(f'{code} 候选 #{job}，本轮此关演习 {stage_trials}/{cap_text}')
                        job_label='本地作业 '+job[4:12] if isinstance(job,str) and job.startswith('ext-') else f'作业 #{job}'
                        workflow.update(message=f'{code} {job_label}，第 {stage_trials} 份候选（{cap_text}），演习满星后自动正式作战')
                        try:trial_result=self.battle(code,path,trial=True,mode=mode,prepared=prepared)
                        except PracticeFailure as exc:
                            if callable(getattr(self,'event_rejection',None)):
                                self.event_rejection(assigned,exc)
                            transition(self.active_attempt,'practice_failed',evidence=exc.evidence,
                                       failure_kind=getattr(exc,'failure_kind','practice_loss'),
                                       game_result=getattr(exc,'game_result','failed'));checkpoint()
                            self.history_call('record',code,mode,job,job_sha,roster_sha,'practice_failed',str(exc),exc.evidence)
                            record(code,mode,'practice_failed',job,str(exc),exc.evidence)
                            self.phase='recovery'
                            if not getattr(exc,'recovered',False):recover_practice(self.nav,code,mode,prefix)
                            transition(self.active_attempt,'practice_failed',recovered=True)
                            rejected=getattr(exc,'game_result',None)=='not_started'
                            if (rejected and getattr(exc,'failure_kind',None)=='formation_rejected'
                                    and getattr(exc,'recovered',False) and callable(group_filter)
                                    and group_filter(doc)!=doc):
                                # A strictly shorter author list permits one fresh
                                # match. The attempt ledger still bounds retries.
                                eligible.insert(0,selected)
                                log(f'{code} 编队未通过，尚未开战，下一次尝试原作业的其他候选干员')
                            elif rejected:
                                log(f'{code} 编队未通过，尚未开战，返回地图后尝试下一份作业')
                            else:
                                log(f'{code} 演习失败已记录，返回地图确认成功，尝试下一份作业')
                            checkpoint();continue
                        transition(self.active_attempt,'practice_passed');checkpoint()
                        write_json(DATA/'trial.json',{'code':code,'mode':mode,'job':job,'sha256':digest,'box_time':box['syncTime'],'at':now(),'result':trial_result})
                        log(f'{code} {mode} 演习成功，开始正式作战')
                    check_stop()
                    if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise RuntimeError('演习后作业文件变化，必须重新验证')
                    self.phase='navigation'
                    prepared=locate(self.nav,code,mode)
                    if prepared['state'] not in ('uncleared','partial','cleared'):
                        raise RuntimeError('正式作战前关卡状态不确定，未预留理智')
                    if existing_only and (prepared.get('code')!=code or prepared.get('mode')!=mode
                                         or type(prepared.get('cost')) is not int or prepared['cost']!=cost):
                        raise StateIntegrityError('演习后目标或消耗发生变化，未正式开战')
                    if check_balance and cost and prepared['state']!='cleared':
                        from .backlog import affordable
                        if not affordable(prepared, cost, stage_info(code,mode)):
                            record(code,mode,'skipped',reason='演习后理智不足，未发起正式作战')
                            break
                    # Reserve before any paid action, including a failing one.
                    budget-=cost;count+=1
                    transition(self.active_attempt,'formal_reserved',sanity_reserved=cost)
                    ledger.update(sanity=budget,count=count);self.phase='formal';checkpoint()
                    self.formal_dispatched=None;self.free_formal=free
                    try:result=self.battle(code,path,trial=False,mode=mode,prepared=prepared)
                    except FormalFailure as exc:
                        transition(self.active_attempt,'formal_failed',evidence=exc.evidence);checkpoint()
                        self.history_call('record',code,mode,job,job_sha,roster_sha,'formal_failed',str(exc),exc.evidence)
                        if not free:raise
                        # Zero-sanity loss: acknowledge it like an exercise loss
                        # and keep searching; a paid loss still stops the run.
                        record(code,mode,'formal_failed',job,str(exc),exc.evidence)
                        self.phase='recovery';recover_practice(self.nav,code,mode,prefix)
                        transition(self.active_attempt,'formal_failed',recovered=True,sanity_spent=0);checkpoint()
                        log(f'{code} 零理智正式作战失败已记录（未消耗理智），返回地图后尝试下一份作业');continue
                    except PracticeFailure as exc:
                        # Only a proven pre-start formation rejection: a free run,
                        # or a support unit that MAA could not borrow this time.
                        if not (free or self.support_required) or getattr(exc,'game_result',None)!='not_started':raise
                        budget+=cost;count-=1;ledger.update(sanity=budget,count=count)
                        transition(self.active_attempt,'formal_failed',evidence=exc.evidence,recovered=True,
                                   failure_kind=getattr(exc,'failure_kind','formation_rejected'),
                                   game_result='not_started',sanity_released=cost);checkpoint()
                        self.history_call('record',code,mode,job,job_sha,roster_sha,'formal_failed',str(exc),exc.evidence)
                        record(code,mode,'formal_failed',job,str(exc),exc.evidence)
                        log(f'{code} {exc}');continue
                    except Exception as exc:
                        if self.formal_dispatched is False:
                            # Exact local control-flow evidence: battle() failed
                            # during navigation before sending Copilot to MAA.
                            budget+=cost;count-=1
                            ledger.update(sanity=budget,count=count)
                            transition(self.active_attempt,'formal_not_started',sanity_released=cost,
                                       reason=str(exc),dispatch_proven_absent=True)
                            checkpoint()
                            log(f'{code} 正式任务尚未交给 MAA，释放未使用的 {cost} 理智与 1 次正式预留')
                        raise
                    finally:self.free_formal=False
                    if result=='already_cleared':
                        # battle() returned before starting; release unused reservation.
                        budget+=cost;count-=1
                        ledger.update(sanity=budget,count=count);checkpoint()
                    self.phase='verification';row=locate(self.nav,code,mode)
                    if row['state']!='cleared':raise RuntimeError('结算后关卡星级未确认，未记录通关')
                    transition(self.active_attempt,'verified',result=result,evidence=row.get('evidence'));checkpoint()
                    self.history_call('record',code,mode,job,job_sha,roster_sha,'passed',evidence=row.get('evidence'))
                    record(code,mode,result,job)
                    log(f'{code} 已通过结算与地图双重核验')
                    cleared=True;break
                except Exception as exc:
                    record(code,mode,'stopped',job,str(exc),getattr(exc,'evidence',None));raise
            if not cleared and not (outcomes and outcomes[-1]['code']==code and
                    outcomes[-1]['mode']==mode and outcomes[-1]['result'] in ('deferred','skipped')):
                if limit_reached(stage_trials,candidate_cap):
                    reason,kind='达到本关演习候选上限，先处理其他关卡','candidate_limit'
                elif search_incomplete(search_meta):
                    reason,kind='作业来源未全部查完，已排除本次找到的候选','search_incomplete'
                else:
                    reason,kind='搜索范围内候选已检查完，未取得可正式执行的作业','no_candidates'
                record(code,mode,'skipped',reason=reason,skip_kind=kind)
                log(f'{code} {reason}')
            if cleared and not pending_only and not formal_limit_reached(ledger) and budget>0:
                self.phase='scan'
                self.nav.scan(prefix,incremental=True)
                self.phase='planning'
                plan=plan_targets()
        export_coverage()
        log(f'本轮结束：正式作战 {count} 次，剩余本轮预算 {budget} 理智')
        self.last_completion=summarize_execution(catalogue(),read_json(DATA/'progress.json',{}),
            [prefix],ledger,[{'group':prefix,'outcomes':outcomes}])
        if pending_only:checkpoint('finished')
        return outcomes

    def run_all(self,resume=False):
        """One global budget across every map group, with durable blocked reasons."""
        assert_execution_unlocked()
        self.recover_previous_failures()
        self.resuming=resume
        ledger={'sanity':int(settings().get('max_sanity_per_run',200)),
                'limit':formal_limit(settings()),'count':0,
                'practice_count':0,'practice_limit':optional_limit(settings().get('max_practice_attempts_per_run'))}
        previous=read_json(DATA/'campaign-results.json',{})
        report=[];completed=set();activity_completed=set();recheck_pending=set()
        if previous:write_json(DATA/'backups'/f'campaign-{time.time_ns()}.json',previous)
        if resume:
            old=previous.get('budget',{})
            ledger=resume_budget(old,settings());report=list(previous.get('groups',[]))
            validate_stages(ledger)
            if any(a['phase'] in ('formal_started','formal_reserved','mode_mismatch')
                   for item in ledger.get('stages',{}).values() for a in item['attempts']):
                raise StateIntegrityError('上次全目录正式作战尚未确认，禁止自动重发')
            latest={r['group']:r for r in report}
        ledger.setdefault('practice_count',0)
        ledger.setdefault('practice_limit',optional_limit(settings().get('max_practice_attempts_per_run')))
        optional_limit(ledger['practice_limit'])
        if type(ledger['practice_count']) is not int or ledger['practice_count']<0:
            raise RuntimeError('演习尝试检查点无效，停止续跑')
        validate_stages(ledger)
        from .campaign import permanent_book
        book=permanent_book(catalogue());progress=read_json(DATA/'progress.json',{})
        pending={book['stages'].get(k,{}).get('group') for k,r in progress.items() if r['state'] in ('uncleared','partial')}
        groups=sorted(book['profiles'],key=lambda p:(p not in pending,not p.isdigit(),int(p) if p.isdigit() else p))
        if resume and previous.get('state') in ('running','interrupted','stopped','error'):
            active=previous.get('active_group')
            if active in groups:
                groups.remove(active)
                groups.insert(0,active)
        current=groups[0] if groups and resume and groups[0]==previous.get('active_group') else None
        navigation_failures=[];last_navigation_reason=None
        def checkpoint(state='running',completion=None):
            write_json(DATA/'campaign-results.json',{'at':now(),'budget':ledger,'groups':report,'active_group':current,'state':state,
                **({'completion':completion} if completion else {})})
        def finish():
            self.last_completion=summarize_execution(book,read_json(DATA/'progress.json',{}),groups,ledger,report)
            checkpoint(self.last_completion['state'],self.last_completion)
            export_coverage()
            return report
        self.last_ledger=ledger
        self.campaign_checkpoint=checkpoint
        if resume:
            completed={k for k,r in latest.items() if 'outcomes' in r and not r.get('blocked') and not r.get('activity_completion')
                and summarize_execution(book,progress,[k],ledger,[r])['state']=='done'}
            log(f'续跑检查点：跳过已确认通关的 {len(completed)} 个分区，保留剩余预算 {ledger["sanity"]}')
        if (formal_limit_reached(ledger) or ledger['sanity']<=0 or
                limit_reached(ledger['practice_count'],ledger['practice_limit'])):
            return finish()
        checkpoint()
        self.phase='refresh'
        try:box=self.core.refresh_box()
        except InterruptedError:
            checkpoint('stopped');raise
        except Exception:
            checkpoint('error');raise
        nav=getattr(self,'nav',None)
        if getattr(type(nav),'supports_activity_progress',False):
            self.phase='activity_progress'
            workflow.update('activity_progress',chapter='ALL',code='',message='正在从乐章收录筛选未满进度活动')
            from .collection_completion import CollectionUnconfirmed
            preflight_error=''
            try:
                observed=nav.collect_activity_progress(book['profiles'])
            except CollectionUnconfirmed as exc:
                preflight_error=str(exc)
                observed={}
                log(f'活动进度未读出，保留活动待确认，继续主线：{exc}')
            except InterruptedError:
                checkpoint('stopped');raise
            except Exception:
                checkpoint('error');raise
            for group,profile in book['profiles'].items():
                if profile.get('kind')!='side':continue
                base=profile.get('base',group)
                proof=observed.get(base) if isinstance(observed,dict) else None
                if group in full_activity_groups(book,proof):
                    report.append({'group':group,'outcomes':[],'at':now(),
                        'activity_completion':proof,'skip_reason':'activity_counter_full'})
                    activity_completed.add(group)
                elif group in activity_progress_groups(book,proof):
                    # Fresh incomplete activity evidence outranks an old all-clear
                    # partition checkpoint when choosing what to inspect now.
                    completed.discard(group)
                    report.append({'group':group,'at':now(),'collection_progress':proof})
                elif group in pending and any(
                        s.get('group')==group and s.get('mode') in ('normal','raid')
                        and progress.get(k,{}).get('state') in ('uncleared','partial')
                        and not execution_blockers(s) for k,s in book['stages'].items()):
                    # A missing collection counter cannot erase individual stage evidence.
                    completed.discard(group)
                    recheck_pending.add(group)
                    log(f'{group} 活动总进度未确认，仅复查已有的未通关记录')
                else:
                    report.append({'group':group,'phase':'activity_progress','at':now(),
                        'blocked':preflight_error or '活动完成进度未确认，保留待确认且不进入逐关扫描',
                        'error_kind':'activity_progress_unconfirmed','base_group':base})
                    activity_completed.add(group)
            checkpoint()
        for prefix in groups:
            if prefix in activity_completed:continue
            if prefix in completed and prefix not in pending:continue
            check_stop()
            if formal_limit_reached(ledger) or ledger['sanity']<=0:break
            current=prefix;checkpoint()
            log(f'全量推图：{prefix}，剩余预算 {ledger["sanity"]}')
            try:
                if box_is_stale(box):
                    self.phase='refresh';box=self.core.refresh_box()
                self.phase='navigation'
                if prefix in recheck_pending:
                    outcomes=self.run(prefix,box=box,budget_state=ledger,pending_only=True,check_balance=True)
                else:
                    outcomes=self.run(prefix,box=box,budget_state=ledger)
                box=getattr(self,'box',box)
                proof=getattr(self,'last_activity_skip',None)
                family=full_activity_groups(book,proof)
                if prefix in family:
                    # An activity counter covers its entire family. Keep this
                    # separate from per-stage wins, budget and failure history.
                    for group in family:
                        if group in groups:
                            report.append({'group':group,'outcomes':[],'at':now(),
                                           'activity_completion':proof,'skip_reason':'activity_counter_full'})
                            activity_completed.add(group)
                else:
                    report.append({'group':prefix,'outcomes':outcomes,'at':now()})
                navigation_failures=[];last_navigation_reason=None
            except InterruptedError:
                checkpoint('stopped');raise
            except PracticeBudgetExhausted:
                # A spent allowance ends this round without claiming clearance.
                # The existing ledger and pending map records remain authoritative.
                return finish()
            except Exception as e:
                if self.phase=='navigation' and isinstance(e,ChapterEntryUnavailable):
                    # A missing chapter entry is chapter-local and expected while
                    # the finite catalogue is walked. Keep the chapter pending,
                    # persist why it was skipped, and continue with other groups.
                    # It neither proves nor clears a systemic navigation failure,
                    # so leave ``navigation_failures`` untouched.
                    report.append({'group':prefix,'phase':'navigation','blocked':str(e),'at':now(),
                                   'error_kind':'chapter_entry_unavailable',
                                   'base_group':e.base,'cached':e.cached})
                    log(f'{prefix} 章节入口暂不可用：{e}')
                    checkpoint()
                    continue
                report.append({'group':prefix,'phase':self.phase,'blocked':str(e),'at':now()})
                log(f'{prefix} 阻塞：{e}')
                if isinstance(e,(DeviceUnavailableError,JobServiceUnavailable,RecoveryFailure,PracticeBudgetExhausted,StateIntegrityError,TerminalNavigationError)) or self.phase in ('refresh','training','practice','recovery','formal','verification'):
                    checkpoint('error')
                    export_coverage()
                    raise
                if self.phase in ('navigation','scan'):
                    reason=str(e).split('：',1)[0]
                    if reason!=last_navigation_reason:navigation_failures=[]
                    last_navigation_reason=reason;navigation_failures.append(prefix)
                    if len(navigation_failures)>=3:
                        checkpoint('error');export_coverage()
                        raise RuntimeError('连续 3 个分区遇到相同导航或扫描错误，已停止以避免反复空转：'+
                                           '、'.join(navigation_failures)+'；'+reason) from e
                else:navigation_failures=[];last_navigation_reason=None
            checkpoint()
        return finish()
