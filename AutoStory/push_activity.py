"""Continue an installed limited-time map from a verified visible stage."""
import argparse
import time
from autostory.common import (DATA, DeviceLock, check_stop, assert_gui_idle, now, log,
                              write_json, arm_stop_threshold)
from autostory.runtime_state import TaskLock, make_identity, write_claim, clear_claim
from autostory import workflow
from autostory.core import Core
from autostory.controller import Runner, assert_execution_unlocked
from autostory.device import Device, Vision
from autostory.navigation import Navigator
from autostory.startup import GAME, foreground
from autostory.active_event import push


def main():
    start=time.time_ns()
    parser=argparse.ArgumentParser()
    parser.add_argument('group')
    parser.add_argument('first',type=int)
    parser.add_argument('last',type=int)
    parser.add_argument('--mode',choices=('normal','raid'),default='normal')
    args=parser.parse_args()
    lock=TaskLock(DATA/'alltasks.lock')
    if not lock.acquire():raise RuntimeError('已有任务在运行')
    identity=make_identity('run-event',args.group)
    identity['accepted_ns']=start
    try:
        arm_stop_threshold(start)
        write_claim(DATA,identity)
        write_json(DATA/'status.json',{**identity,'state':'running'})
        workflow.begin(identity['run_id'],args.group)
        assert_gui_idle();check_stop();assert_execution_unlocked()
        with DeviceLock():
            d=Device()
            if foreground(d)!=GAME:raise RuntimeError('前台不是明日方舟')
            nav=Navigator(d,Vision())
            core=Core(d)
            try:
                nav.core=core
                push(nav,Runner(core,nav),args.group,args.mode,args.first,args.last)
            finally:core.close()
        message=f'{args.group} {args.mode} 第 {args.first} 至 {args.last} 关已完成核验'
        workflow.end('finished',message)
        write_json(DATA/'status.json',{**identity,'state':'done','message':message,'finished':now()})
    except BaseException as exc:
        status='stopped' if isinstance(exc,InterruptedError) else 'error'
        workflow.end(status,str(exc))
        write_json(DATA/'status.json',{**identity,'state':status,'message':str(exc),'finished':now()})
        raise
    finally:
        clear_claim(DATA,identity['run_id'])
        lock.release()


if __name__=='__main__':main()
