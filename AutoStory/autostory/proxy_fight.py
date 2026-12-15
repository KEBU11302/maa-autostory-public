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
            'report_to_penguin':False,'drops':{}}


def _record(path,record):
    write_json(path,record)


def run_proxy(core,stage,times,client_type='Official',*,progress=None,result_path=None):
    """执行一次代理作战并把本任务事件写入 runtime/proxy-fight-results.json。

    ``core.run`` 只在收到本任务完成回调后才返回，因此“无异常返回”就是
    “已收到完成”；异常路径保留 error 记录后继续抛出。progress 可注入，
    便于测试读写分离。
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
        if len(events)==1 or time.monotonic()-last>=1:
            record.update(status='running',at=now());_record(path,record)
            last=time.monotonic()
    try:
        core.run('Fight',params,timeout=timeout_for(times),event_hook=on_event)
    except Exception as error:
        record.update(status='error',at=now(),events=events,
                      error=f'{type(error).__name__}: {error}')
        _record(path,record)
        raise
    record.update(status='done',at=now(),events=events)
    _record(path,record)
    return record
