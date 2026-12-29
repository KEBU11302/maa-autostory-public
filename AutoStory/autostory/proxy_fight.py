"""MAA 代理指挥：重复刷已经确认通关的普通难度关卡。

本模块只做请求校验和一次官方 ``Fight`` 任务的执行。它不扫描地图、不刷新
干员、不检索/演习作业，也不写 progress/campaign/attempt 记录。用药、碎石、
掉落上传在本模块中显式关闭，突袭等其他难度在本版一律拒绝。
"""
from __future__ import annotations
import re
import time
from pathlib import Path
from .common import DATA,now,read_json,write_json

MODE='normal'
MAX_TIMES=99
RESULT_NAME='proxy-fight-results.json'
# 与 server 的 chapter 校验保持一致：命令行格式的关卡编号，总长另有上限。
STAGE=re.compile(r'[A-Z0-9]{1,8}(?:-[A-Z0-9]{1,8}){0,3}')
CLIENTS=('Official','Bilibili','txwy','YoStarEN','YoStarJP','YoStarKR')


def load_progress(path=None):
    """只读账号进度；缺失或损坏都按“未确认”处理，绝不改写。"""
    value=read_json(Path(path) if path is not None else DATA/'progress.json',{})
    return value if isinstance(value,dict) else {}


def validate_request(stage,mode,times,progress):
    """校验一次代理作战请求；不合法时抛出中文 ValueError。"""
    if not isinstance(stage,str) or len(stage)>32 or not STAGE.fullmatch(stage):
        raise ValueError('关卡编号格式错误：只允许大写字母、数字和连字符，例如 DV-1')
    if mode!=MODE:
        raise ValueError('本版代理作战只支持普通难度（normal），不支持突袭或其他难度')
    # bool 是 int 的子类，必须按精确类型排除。
    if type(times) is not int or not 1<=times<=MAX_TIMES:
        raise ValueError(f'代理作战次数必须是 1 到 {MAX_TIMES} 的整数')
    if not isinstance(progress,dict):
        raise ValueError('账号进度文件格式错误，无法确认关卡是否已通关')
    record=progress.get(stage+':normal')
    if not isinstance(record,dict) or record.get('state')!='cleared':
        state=record.get('state') if isinstance(record,dict) else 'unseen'
        raise ValueError(f'关卡 {stage} 尚未确认通关（{state}），不能使用代理指挥重复作战')


def timeout_for(times):
    """有限的单次任务超时：随次数放大，但有 600s 下限和 21600s 硬上限。"""
    return max(600,min(21600,times*600))


def build_params(stage,times,client_type='Official'):
    """官方 Fight 参数，用药/碎石/助战/掉落上传全部关闭。"""
    if client_type not in CLIENTS:
        raise ValueError(f'客户端类型无效：{client_type!r}')
    return {'stage':stage,'medicine':0,'stone':0,'times':times,'series':1,
            'use_sanity_potion':False,'add_trust':False,'client_type':client_type,
            'report_to_penguin':False,'report_to_yituliu':False,'drops':{}}


def verify_runs(events,stage,times,*,final=True):
    """series=1 时，以 MAA 的场次计数为界，每场最多认一次同关三星。"""
    current=None
    started=set()
    verified=set()
    totals={}
    issues=[]
    task_id=None
    owner=None
    for event in events:
        if (not isinstance(event,dict) or event.get('msg')!=20003
                or event.get('taskchain')!='Fight'):
            continue
        what=event.get('what')
        if what not in ('FightTimes','StageDrops'):
            continue
        details=event.get('details')
        if task_id is None:
            task_id=event.get('taskid')
            owner=event.get('uuid')
        if (type(event.get('taskid')) is not int or event['taskid']<=0 or event['taskid']!=task_id
                or event.get('uuid')!=owner or not isinstance(details,dict)):
            issues.append('任务编号或回调内容异常')
            current=None
            continue
        if what=='FightTimes':
            index=details.get('times_finished')
            current=None
            if type(index) is not int or not 0<=index<=times:
                issues.append('场次计数异常')
            elif details.get('finished') is True:
                if index!=times:
                    issues.append('核心提前结束')
            elif index!=len(started) or index==times or type(details.get('series')) is not int or details['series']!=1:
                issues.append('场次不连续或连战设置异常')
            elif index!=len(verified):
                issues.append('上一场结算未核实')
            else:
                current=index
                started.add(index)
            continue
        target=details.get('stage')
        if current is None:
            issues.append('重复或缺少场次的结算')
        elif not isinstance(target,dict) or target.get('stageCode')!=stage:
            issues.append('结算关卡不匹配')
        elif type(details.get('stars')) is not int or details['stars']!=3:
            issues.append('未确认三星')
        else:
            verified.add(current)
            drops=details.get('drops')
            for item in drops if isinstance(drops,list) else ():
                if not isinstance(item,dict):
                    continue
                name=item.get('itemName')
                qty=item.get('quantity')
                if isinstance(name,str) and name and type(qty) is int and qty>0:
                    totals[name]=totals.get(name,0)+qty
        current=None
    if final and len(verified)<times:
        issues.append('缺少同关三星结算')
    return {'stage':stage,'requested':times,'started':len(started),'verified':len(verified),
            'drops':totals,'issues':list(dict.fromkeys(issues))}


def _record(path,record):
    write_json(path,record)


def run_proxy(core,stage,times,client_type='Official',*,progress=None,result_path=None,event_nav=None):
    """执行一次代理作战并把本任务事件写入 runtime/proxy-fight-results.json。

    status 记录核心任务状态，state 记录逐场核验结果。活动导航须先验证
    目标详情，才可让 MAA 在当前关卡启动。异常时保留证据并继续抛出。
    """
    if progress is None:progress=load_progress()
    validate_request(stage,MODE,times,progress)
    params=build_params(stage,times,client_type)
    path=Path(result_path) if result_path is not None else DATA/RESULT_NAME
    request={'stage':stage,'mode':MODE,'times':times,'client_type':client_type}
    events=[]
    record={'status':'starting','request':request,'params':params,'at':now(),'events':events}
    _record(path,record)
    last=time.monotonic()
    def on_event(event):
        nonlocal last
        if not isinstance(event,dict):
            return
        events.append(event)
        evidence=event.get('what') in ('FightTimes','StageDrops')
        if evidence:
            summary=verify_runs(events,stage,times,final=False)
            record['summary']=summary
            # The core stops MAA if the hook raises. Never enqueue a retry.
            details=event.get('details')
            ended=isinstance(details,dict) and details.get('finished') is True
            if summary['issues'] and not ended:
                raise RuntimeError(f'{stage} 代理核验中止，'+'、'.join(summary['issues']))
        if evidence or len(events)==1 or time.monotonic()-last>=1:
            record.update(status='running',at=now());_record(path,record)
            last=time.monotonic()
    try:
        if event_nav is not None:
            from .rerun_event import prepare_proxy
            if event_nav.d is not core.device:
                raise ValueError('导航和代理设备不一致')
            record['detail']=prepare_proxy(event_nav,stage,times)
            params['stage']=''
            _record(path,record)
        core.run('Fight',params,timeout=timeout_for(times),event_hook=on_event)
    except Exception as error:
        record.update(status='error',state='error',at=now(),events=events,
                      summary=verify_runs(events,stage,times),
                      error=f'{type(error).__name__}: {error}')
        _record(path,record)
        raise
    summary=verify_runs(events,stage,times)
    state='partial' if summary['issues'] else 'done'
    message=(f'代理作战完成：{stage} ×{times}' if state=='done' else
             f'代理作战 {stage} 已确认三星 {summary["verified"]}/{times}，'
             + '、'.join(summary['issues'])+'，未自动重试')
    record.update(status='done',state=state,summary=summary,message=message,at=now(),events=events)
    _record(path,record)
    return record
