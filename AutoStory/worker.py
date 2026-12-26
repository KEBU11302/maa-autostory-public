import argparse
import sys
import time
import traceback
from autostory.common import DATA, DeviceLock, DeviceUnavailableError, arm_stop_threshold, check_stop, log, now, read_json, write_json
from autostory.runtime_state import EXIT_BUSY, TaskLock, clear_claim, make_identity, write_claim
from autostory import workflow


def execute(args):
    """Run one existing action.  Device/formation/battle logic is unchanged."""
    if args.action=='plan':
        from autostory.controller import build_plan
        build_plan(args.chapter)
    elif args.action=='verify-raid':
        import verify_raid
        verify_raid.main()
    else:
        from autostory.device import Device,Vision
        from autostory.navigation import Navigator
        auto_config=None
        if args.action=='auto-jobs':
            from autostory.auto_jobs import load_config
            auto_config=load_config()
            if auto_config['push']=='event':
                from autostory.rerun_event import require_open
                from autostory.active_event import pending_formals, RERUN_ROUTE
                require_open()
                if pending_formals(RERUN_ROUTE):
                    raise RuntimeError('活动有未核实的正式作战，请先用限时活动连推恢复结算')
            if auto_config['push']=='backlog':
                from autostory.backlog import open_attempts
                if open_attempts(read_json(DATA/'backlog.json',{}).get('budget',{})):
                    raise RuntimeError('旧关有未核实的正式作战，请先用旧关自动补打恢复结算')
        with DeviceLock():
            if args.action=='diagnose':
                from autostory.diagnostics import run_diagnostics
                run_diagnostics();return
            from autostory.common import settings
            cold_start=('mumu' in settings() and args.action not in ('scan-current','run-current','fight'))
            d=Device(launch=True) if cold_start else Device()
            # All resource writes happen under both locks, before vision/core
            # load. The local archive must match the installed core and tasks.
            from autostory.common import MAA,assert_gui_idle
            from autostory.resource_preflight import ensure_resources
            assert_gui_idle()
            resources=ensure_resources(MAA,DATA,check_stop)
            log(f'MAA 资源自检：{resources["status"]}，自动修复 {resources["net_writes"]} 项')
            v=Vision()
            # 代理作战先只读校验进度；未通关或非法请求不得启动游戏。
            if args.action=='fight':
                from autostory import proxy_fight
                progress=proxy_fight.load_progress()
                proxy_fight.validate_request(args.chapter,args.mode,args.times,progress)
            from autostory.startup import ensure_ready
            allow_settlement=(args.action in ('run','run-all','resume-all') or
                              (auto_config is not None and auto_config['push'] in ('smart','resume','new')))
            if args.action=='run-backlog':
                from autostory.backlog import open_attempts
                allow_settlement=bool(open_attempts(read_json(DATA/'backlog.json',{}).get('budget',{})))
            on_event=False
            rerun_proxy=args.action=='fight' and args.chapter in {f'UR-{n}' for n in range(1,9)}
            if args.action=='run-event' or rerun_proxy:
                from autostory.rerun_event import event_screen
                on_event=event_screen(d,v)
            if not on_event:
                ensure_ready(d,v,allow_launch=args.action not in ('scan-current','run-current'),
                             allow_settlement=allow_settlement)
            if args.action=='fight':
                # 代理指挥只重复刷已确认通关的普通关：不刷新干员、不扫描、
                # 不检索/演习作业，也不进入 Copilot。
                # 校验已通过：先给界面一个明确的代理作战状态，再连接 MAA 核心。
                workflow.update('proxy',chapter=args.chapter,code=args.chapter,mode='normal',
                                message=f'代理作战 {args.chapter} ×{args.times}')
                from autostory.core import Core
                core=Core(d)
                try:
                    nav=Navigator(d,v,core) if rerun_proxy else None
                    result=proxy_fight.run_proxy(core,args.chapter,args.times,progress=progress,event_nav=nav)
                finally:core.close()
                log(result['message'])
                return result
            if args.action=='auto-jobs':
                # Native MAA daily tasks first, then an optional hand-off to the
                # existing full-directory runner under the same device lock.
                from autostory.auto_jobs import run_jobs
                from autostory.controller import Runner
                from autostory.core import Core
                nav=Navigator(d,v);nav.startup_recovery=True
                core=Core(d);nav.core=core
                try:
                    job_result=run_jobs(core,auto_config,run_id=getattr(args,'run_id',None))
                    if auto_config['push']=='none':
                        return {**job_result,'message':job_result['message'],
                                'summary':{'auto_jobs':job_result}}
                    if auto_config['push'] in ('event','backlog'):
                        check_stop()
                        nav.home()
                        runner=Runner(core,nav)
                        if auto_config['push']=='event':
                            from autostory.rerun_event import run_event
                            result=run_event(nav,runner)
                        else:
                            from autostory.backlog import run_backlog
                            result=run_backlog(nav,runner,getattr(args,'run_id',None))
                        result.setdefault('summary',{})['auto_jobs']=job_result
                        result['message']=job_result['message']+'。'+result['message']
                        return result
                    from autostory.dashboard import resume_info
                    campaign=read_json(DATA/'campaign-results.json',{})
                    resume=resume_info(campaign,False)
                    mode=auto_config['push']
                    if mode=='resume' and not resume.get('available'):
                        raise RuntimeError('无法继续上轮全目录：'+str(resume.get('reason') or '检查点不可用'))
                    continue_previous=mode=='resume' or (mode=='smart' and resume.get('available'))
                    runner=Runner(core,nav)
                    from autostory.recovery import PracticeBudgetExhausted
                    try:
                        runner.run_all(resume=continue_previous)
                    except PracticeBudgetExhausted:
                        from autostory.completion import summarize_execution
                        from autostory.campaign import catalogue
                        completion=summarize_execution(catalogue(),read_json(DATA/'progress.json',{}),
                            ['ALL'],runner.last_ledger)
                    else:
                        completion=getattr(runner,'last_completion',None)
                        if not isinstance(completion,dict) or completion.get('state') not in ('done','partial','budget_exhausted'):
                            raise RuntimeError('推图结束结果未确认，进度已保留')
                    completion['auto_jobs']=job_result
                    completion['push_mode']=mode
                    completion['push_resumed']=bool(continue_previous)
                    push_message=completion.get('message') or '全目录推图结束'
                    completion['message']=job_result['message']+'；'+push_message
                    return completion
                finally:
                    core.close()
            if args.action=='refresh':
                from autostory.core import Core
                core=Core(d)
                try:core.refresh_box()
                finally:core.close()
            else:
                nav=Navigator(d,v)
                nav.startup_recovery=True
                if args.action=='scan-all':
                    from autostory.core import Core
                    core=Core(d);nav.core=core
                    try:
                        from autostory.scanning import scan_all
                        return scan_all(nav)
                    finally:core.close()
                elif args.action in ('scan','scan-current'):
                    core=None
                    if args.action=='scan' and args.chapter.isdigit():
                        from autostory.core import Core
                        core=Core(d);nav.core=core
                    try:
                        if args.action=='scan':nav.enter(args.chapter)
                        nav.scan(args.chapter)
                    finally:
                        if core:core.close()
                else:
                    from autostory.core import Core
                    from autostory.controller import Runner
                    core=Core(d)
                    nav.core=core
                    try:
                        runner=Runner(core,nav)
                        if args.action=='run-backlog':
                            from autostory.backlog import run_backlog
                            return run_backlog(nav,runner,getattr(args,'run_id',None))
                        if args.action=='run-event':
                            from autostory.rerun_event import run_event
                            return run_event(nav,runner)
                        from autostory.recovery import PracticeBudgetExhausted
                        try:
                            if args.action=='run-all':runner.run_all()
                            elif args.action=='resume-all':runner.run_all(resume=True)
                            elif args.action=='run-pending':
                                from autostory.controller import box_is_stale,chapter_budget
                                from autostory.story_zones import on_target_map
                                from autostory.campaign import catalogue
                                box=read_json(DATA/'operators.json',{})
                                ledger=chapter_budget(args.chapter,automatic=not getattr(args,'resume_chapter',False))
                                if ledger is not None:
                                    runner.recover_previous_failures()
                                    log(f'接续第 {args.chapter} 章，保留剩余 {ledger["sanity"]} 理智预算')
                                if (isinstance(box,dict) and box.get('own_opers') and not box_is_stale(box)
                                        and on_target_map(*nav.observe(),args.chapter,catalogue()['profiles'])):
                                    runner.run(args.chapter,box=box,current_map=True,pending_only=True,budget_state=ledger)
                                else:
                                    runner.run(args.chapter,pending_only=True,budget_state=ledger)
                            elif args.action=='run-current':
                                from autostory.story_zones import on_target_map
                                from autostory.campaign import catalogue
                                if not on_target_map(*nav.observe(),args.chapter,catalogue()['profiles']):
                                    raise RuntimeError('当前地图与所选章节不符或未读到两个关卡编号，未操作')
                                box=read_json(DATA/'operators.json',{})
                                if not isinstance(box,dict) or not box.get('own_opers'):
                                    raise RuntimeError('当前地图推图需要已保存的干员快照；请先更新干员')
                                runner.run(args.chapter,box=box,current_map=True)
                            else:runner.run(args.chapter)
                        except PracticeBudgetExhausted:
                            from autostory.completion import summarize_execution
                            from autostory.campaign import catalogue
                            return summarize_execution(catalogue(),read_json(DATA/'progress.json',{}),
                                [args.chapter],runner.last_ledger)
                        completion=getattr(runner,'last_completion',None)
                        if not isinstance(completion,dict) or completion.get('state') not in ('done','partial','budget_exhausted'):
                            raise RuntimeError('推图结束结果未确认，进度已保留')
                        return completion
                    finally:core.close()


def build_parser():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['refresh','scan','scan-current','scan-all','plan','run','run-all','resume-all','diagnose','verify-raid','fight','auto-jobs','run-current','run-pending','run-event','run-backlog'])
    parser.add_argument('--chapter',default='DV')
    parser.add_argument('--mode',default='normal')
    parser.add_argument('--times',type=int,default=1)
    parser.add_argument('--accepted-ns',type=int,default=None)
    parser.add_argument('--resume-chapter',action='store_true',help='补打时延续本章已用额度')
    return parser


def main():
    entry_ns=time.time_ns()
    args=build_parser().parse_args()
    if args.action=='run-event':args.chapter='UR'
    if args.action=='run-backlog':args.chapter='ALL'
    if args.resume_chapter and args.action!='run-pending':
        raise ValueError('--resume-chapter 只能用于 run-pending')

    # The server passes the time at which it accepted the HTTP action.  A CLI
    # invocation uses process entry time, so an older STOP is reset but a STOP
    # written after this command starts is still honoured.
    accepted_ns=args.accepted_ns if args.accepted_ns is not None else entry_ns

    # One lock covers the complete worker, including build_plan().  A worker
    # that cannot claim it must not touch status.json or STOP.
    task_lock=TaskLock(DATA/'alltasks.lock')
    if not task_lock.acquire():
        print('已有后台任务正在运行；本次未获取任务锁',file=sys.stderr,flush=True)
        return EXIT_BUSY

    # Arm the threshold only after owning the lock.  STOP is left on disk; it
    # is compared against this timestamp instead of being unlinked.
    arm_stop_threshold(accepted_ns)
    identity=make_identity(args.action,args.chapter)
    identity['accepted_ns']=accepted_ns
    run_id=identity['run_id']
    args.run_id=run_id
    try:
        # Claim order is significant: lock/threshold -> claim file -> status.
        write_claim(DATA,identity)
        write_json(DATA/'status.json',{**identity,'state':'running'})
        workflow.begin(run_id,args.chapter)
        try:
            check_stop()
            # Bounded logs/evidence before any device input. Housekeeping must
            # never be able to stop a run, not even by failing to import.
            try:
                from autostory import housekeeping
                housekeeping.run(DATA)
            except Exception as error:
                log(f'日志与截图清理跳过：{error}')
            result=execute(args)
            state=result.get('state') if isinstance(result,dict) else None
            state=state if state in ('done','partial','budget_exhausted') else 'done'
            message=result.get('message') if isinstance(result,dict) else None
            workflow.end('finished' if state=='done' else state,message)
            write_json(DATA/'status.json',{**identity,'state':state,'finished':now(),
                **({'message':message} if message else {}),
                **({'summary':result['summary']} if isinstance(result,dict) and 'summary' in result else {})})
        except Exception as e:
            log(str(e));traceback.print_exc()
            workflow.end('stopped' if isinstance(e,InterruptedError) else 'error',str(e))
            write_json(DATA/'status.json',{**identity,'state':'stopped' if isinstance(e,InterruptedError) else 'error','message':str(e),'finished':now()})
            return 1
        return 0
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        clear_claim(DATA,run_id)
        task_lock.release()


if __name__=='__main__':raise SystemExit(main())
