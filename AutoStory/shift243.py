"""Local 243 roster. A single invocation never advances more than one shift."""
from pathlib import Path
import json
import time
import datetime as dt
import os
import sys
import traceback
import ctypes

from autostory import duty

ROOT = Path(__file__).resolve().parent
BASE = ROOT / 'runtime' / 'shift243'
STATE = BASE / 'schedule.json'
PAUSE = BASE / 'PAUSE'
DUTY = 10 * 3600
MID = 5 * 3600

def log(text):
    with (BASE / 'rotation.log').open('a', encoding='utf-8') as fp:
        fp.write(f'{dt.datetime.now().isoformat(timespec="seconds")} {text}\n')
    if sys.stdout:
        print(text, flush=True)

def require(check, message):
    if not check:
        raise RuntimeError(message)

def due(state, clock):
    if not state.get('enabled'):
        return 'disabled'
    if state.get('pending_rest'):
        return 'rest'
    if clock >= state['switch_at']:
        return 'switch'
    if clock >= state['rest_at'] and not state.get('mid_done'):
        return 'rest'
    return 'wait'

def describe(state,clock):
    """Report the first eligible 15-minute check, including the mid-shift rest."""
    phase=due(state,clock)
    if phase=='disabled':
        return '自动排班已停用'
    label={1:'A',2:'B'}.get(state.get('active'),'?')
    if phase!='wait':
        return f'当前 {label} 班，已到' + ('换班时间' if phase=='switch' else '宿舍整理时间')
    events=[(state['switch_at'],'换班')]
    if not state.get('mid_done'):
        events.append((state['rest_at'],'整理宿舍'))
    when,action=min(events)
    period=15*60
    next_check=(int(when//period)+int(when%period!=0))*period
    stamp=dt.datetime.fromtimestamp(next_check).strftime('%m-%d %H:%M')
    return f'当前 {label} 班，预计 {stamp} {action}'

def setup():
    global cv2, np, b
    import cv2
    import numpy as np
    import shift_setup_1217 as b

def pic(name):
    path = BASE / name
    value = cv2.imread(str(path))
    require(value is not None, str(path))
    return value

def bars(im, slot, size):
    y = (272,465,615)[slot]
    return [int(np.sum(np.min(im[y-1:y+2,x:x+76].mean(axis=0),axis=-1)>205))
            for x in (484+111*i for i in range(size))]

def portrait(im, row, idx, margin=0):
    x = 471+111*idx
    y = (179,371,521)[row]
    return cv2.cvtColor(im[y-margin:y+55+margin,x-margin:x+81+margin],cv2.COLOR_BGR2GRAY)

def similarity(im, row, i, ref, refrow, j):
    hay = portrait(im,row,i,5)
    target = portrait(ref,refrow,j)
    return float(cv2.matchTemplate(hay, target, cv2.TM_CCOEFF_NORMED).max())

def active_arrow(im, slot):
    y = 365 if slot==1 else 515
    blue,green,red = im[y:y+15,1026:1050].mean(axis=(0,1))
    if blue-red > 75 and green-red > 55:
        return True
    require(abs(blue-red)<10 and 80 < red < 130, '无法确认换班按钮')
    return False

def inspect(im,i):
    idx,n = b.header(im)
    require(i==idx and n>=2, f'房间异常 {i} {idx} {n}')
    ref = pic(f'room{i:02}.png')
    # The same Amiya is also saved in her alternate outfit in control preset B.
    if i == 1 and (BASE/'control24.png').is_file():
        alternate = pic('control24.png')
        if similarity(im,2,0,alternate,2,0) >= .89:
            ref[521:576,471:552] = alternate[521:576,471:552]
    size = len(b.A[i].split())
    arrows = [active_arrow(im, slot) for slot in (1,2)]
    for slot in (1,2):
        for j in range(size):
            score = similarity(im,slot,j,ref,slot,j)
            require(score>=.89, f'{i} 预设{slot}第{j+1}人已变动 {score:.2f}')
    # The office can become vacant after a dorm rotation. Both saved
    # presets remain selectable. Only accept the exact empty-slot artwork.
    if i==12 and size==1 and all(arrows):
        empty=pic('office-empty.png')
        require(b.dist(im,empty,(458,173,106,107))<4,
                '办公室当前进驻栏不是已确认空位')
        return 0,bars(im,1,size),bars(im,2,size)
    if all(arrows):
        # Dorm rotation can leave a partial crew. Allow only the exact empty
        # tile plus distinct members of a single, already verified preset.
        empty=pic('office-empty.png')[175:268,465:560]
        occupied=[]
        for j in range(size):
            x=465+111*j
            if cv2.absdiff(im[175:268,x:x+95],empty).mean()>=4:
                occupied.append(j)
        require(len(occupied)<size, f'{i} 当前队伍与排班不一致')
        for slot in (1,2):
            matches=[]
            for j in occupied:
                scores=[similarity(im,0,j,ref,slot,k) for k in range(size)]
                if max(scores)<.88:
                    break
                matches.append(int(np.argmax(scores)))
            if len(set(matches))==len(occupied):
                return 0,bars(im,1,size),bars(im,2,size)
        raise RuntimeError(f'{i} 空位旁的在岗队伍无法确认')
    require(arrows.count(False)==1, f'{i} 当前队伍与排班不一致')
    current = arrows.index(False)+1
    matching = set()
    for j in range(size):
        scores = [similarity(im,0,j,ref,current,k) for k in range(size)]
        require(max(scores)>=.88, f'{i} 在岗队伍无法确认 {max(scores):.2f}')
        matching.add(int(np.argmax(scores)))
    require(len(matching)==size, '在岗头像有重复匹配')
    return current,bars(im,1,size),bars(im,2,size)

scheduled=False

def guard():
    if scheduled:
        require(not busy(),'用户正在操作模拟器')
    require(not PAUSE.exists(), '排班已暂停')
    b.check_stop()
    b.assert_gui_idle()
    require(b.foreground(b.d)==b.GAME, '游戏不在模拟器前台')

def click(x,y,delay=1):
    guard()
    b.tap(x,y,delay)
    return b.shot('rotation')

def scene(im):
    if b.dist(im,b.qref,(243,105,351,49)) < 9 and b.dist(im,b.qref,(1120,296,53,86)) < 22:
        b.header(im)
        return 'rooms'
    if '进驻总览' in b.word(im,(22,89,130,62),2.2) and b.dist(im,pic('base.png'),(27,102,198,43)) < 38:
        return 'base'
    if '工作区情况' in b.word(im,(30,89,360,175)) and b.dist(im,pic('overview.png'),(885,19,138,39)) < 14:
        return 'overview'
    if (b.dist(im,pic('quick-menu.png'),(648,48,71,184))<12
            and b.word(im,(465,65,307,85))=='终端基建'
            and b.word(im,(33,211,480,62))=='首页干员档案'):
        return 'quick'
    if '基建' in b.word(im,(885,536,264,164)):
        title=b.word(im,(675,117,340,330))
        if '终端' in title and '干员' in title:
            return 'home'
    if '确认离开罗德岛基建' in b.word(im,(325,231,636,114)):
        return 'leave'
    return 'other'

def settle(im):
    for _ in range(5):
        page=scene(im)
        if page!='other':
            return page
        if '今日配给' in b.word(im,(497,58,260,130)) and b.dist(im,pic('reward.png'),(588,41,108,80))<18:
            im=click(640,640,1.8)
        elif ('已签到' in b.word(im,(878,573,223,82))
              and b.dist(im,pic('signed.png'),(1193,47,41,42))<18):
            im=click(1214,69,3.5)
        elif ('活动公告系统公告' in b.word(im,(325,56,718,112))
              and b.dist(im,pic('news.png'),(1182,49,42,41))<18):
            im=click(1205,68,1.7)
        else:
            time.sleep(1)
            im=b.shot('waiting')
    return scene(im)

def enter():
    im=b.shot('entry')
    page=settle(im)
    require(page in ('home','base','overview','rooms','quick'), '等待游戏首页或基建，当前不适合换班')
    if page=='quick':
        im=click(685,175,4)
        page=settle(im)
    if page=='home':
        im=click(972,606,4)
        page=settle(im)
    if page=='base':
        im=click(99,115,1.6)
        page=scene(im)
    if page=='overview':
        require(b.dist(im,pic('overview.png'),(443,210,115,32))<13, '总览未置顶')
        im=click(511,228,1.2)
        page=scene(im)
    require(page=='rooms', f'无法打开队列 {page}')
    return b.header(im)[0]

def leave():
    im=b.shot()
    page=settle(im)
    if page=='quick':
        im=click(92,280,4)
        page=settle(im)
    if page=='rooms':
        im=click(123,205,.92)
        page=scene(im)
    if page=='overview':
        im=click(51,40,1.5)
        page=settle(im)
    if page=='base':
        im=click(51,40,1.6)
        page=settle(im)
    if page=='leave':
        im=click(848,491,4)
        page=settle(im)
    require(page=='home',f'未回到首页 {page}')

def ready(im,i,target):
    current,m1,m2=inspect(im,i)
    if current!=target:
        mood = (m1,m2)[target-1]
        require(min(mood)>=35, f'{b.names[i]} 接班心情不足 {mood}')
    return current

def change(i,target):
    im,n=b.loadroom(i)
    result=inspect(im,i)
    if result[0]==target:
        return result
    require(min(result[target])>=35, f'{b.names[i]} 接班心情不足')
    guard()
    live=b.d.shot()
    require(b.dist(im,live,(245,37,840,601))<2, '队伍页面有变化')
    out=click(1041,414 if target==1 else 564,1.9)
    cv2.imwrite(str(BASE/f'last{i:02}-{target}.png'),out)
    result=inspect(out,i)
    require(result[0]==target,f'换班未确认 {i}')
    log(f'{b.names[i]} 已回读队列 {target}')
    return result

def scan(first,target=None):
    rows={}
    for j in range(13):
        guard()
        i=(first+j-1)%13+1
        im,n=b.loadroom(i)
        if target:
            ready(im,i,target)
        rows[i]=inspect(im,i)
        cv2.imwrite(str(BASE/f'check{i:02}.png'),im)
        log(f'检查 {b.names[i]} {rows[i]}')
    b.write_json(BASE/'scan.json',dict(at=b.now(),rooms=rows))
    return rows

DORM_ONLY = dict(mode=0,facility=['Dorm'],drones='_NotUse',threshold=.87,
                 replenish=False,continue_training=False,dorm_trust_enabled=False,
                 dorm_notstationed_enabled=False,reception_message_board=False,
                 reception_clue_exchange=False,reception_send_clue=False)

def dorm():
    from autostory.core import Core
    guard()
    leave()
    guard()
    core=Core(b.d)
    require(scene(b.shot())=='home','宿舍调度前首页已变化')
    events=core.run('Infrast',DORM_ONLY,timeout=420,poll_hook=guard)
    confirmed=sorted({e['details']['index'] for e in events
        if e.get('what')=='InfrastConfirmButton' and e.get('details',{}).get('facility')=='Dorm'})
    log('宿舍已确认 '+str(confirmed))
    b.shot('dorm_result')
    require(confirmed==[0,1,2,3],'未确认全部宿舍')
    leave()

def busy():
    # Never operate over recent keyboard/mouse activity in the emulator.
    if os.name!='nt':
        return True
    from ctypes import wintypes as wt
    class LastInput(ctypes.Structure):
        _fields_=[('cbSize',wt.UINT),('dwTime',wt.DWORD)]
    user=ctypes.windll.user32
    info=LastInput(ctypes.sizeof(LastInput),0)
    if not user.GetLastInputInfo(ctypes.byref(info)):
        return True
    if ((ctypes.windll.kernel32.GetTickCount()-info.dwTime) & 0xffffffff)>90000:
        return False
    user.GetForegroundWindow.restype=wt.HWND
    hwnd=user.GetForegroundWindow()
    buf=ctypes.create_unicode_buffer(512)
    user.GetWindowTextW(wt.HWND(hwnd),buf,len(buf))
    return any(s in buf.value.lower() for s in ('明日方舟','mumu','arknights'))

def after_switch(state,target,clock):
    return dict(state,active=target,pending_rest=True,mid_done=False,
                switched_at=clock,switch_at=clock+DUTY,rest_at=clock+MID)

def work(state,action):
    if action=='switch':
        target=3-state['active']
        first=enter()
        entries=scan(first)
        low=[b.names[i] for i,row in entries.items() if row[0]!=target and min(row[target])<35]
        if low:
            log('心情不足，延后 60 分钟再检查 '+str(low))
            state.update(switch_at=time.time()+3600,pending_rest=True)
            b.write_json(STATE,state)
        else:
            confirmed={}
            for j in range(13):
                i=(first+j-1)%13+1
                confirmed[i]=change(i,target)
            require(len(confirmed)==13 and all(row[0]==target for row in confirmed.values()),
                    '未确认全部房间，保留交班目标')
            state=after_switch(state,target,time.time())
            b.write_json(STATE,state)
            b.write_json(BASE/'handoff.json',dict(at=b.now(),active=target,rooms=confirmed))
            b.write_json(BASE/'scan.json',dict(at=b.now(),rooms=confirmed))
            log(f'13 间已确认队列 {target}，安排宿舍')
    dorm()
    if not state.get('pending_rest'):
        state['mid_done']=True
    state.update(pending_rest=False,rested_at=time.time())
    b.write_json(STATE,state)

def run(action):
    global scheduled
    scheduled=action=='tick'
    require(__debug__, '禁止以优化模式运行')
    require(action in ('tick','check','audit','dorm'), '未知参数')
    if PAUSE.exists():
        log('已暂停')
        return
    state=json.loads(STATE.read_text(encoding='utf-8-sig')) if STATE.exists() else {}
    if action in ('tick','check'):
        phase=due(state,time.time())
        if phase in ('wait','disabled') or action=='check':
            log(describe(state,time.time()))
            return
        if action=='tick':
            hold=duty.shift_hold(duty.local(), ROOT/'runtime')
            if hold:
                log(f'早晚托管优先（{hold["reason"]}），本次换班延后，'
                    f'{hold["until"]:%H:%M} 后再检查')
                return
        require(not busy(),'模拟器当前正在使用')
    setup()
    with b.TaskLock(b.DATA/'alltasks.lock'), b.DeviceLock():
        b.start()
        guard()
        if action=='audit':
            scan(enter())
            leave()
        elif action=='dorm':
            dorm()
        else:
            state=b.read_json(STATE)
            phase=due(state,time.time())
            if phase in ('switch','rest'):
                require(state['active'] in (1,2),'未指定有效班次')
                page=settle(b.shot())
                if page=='leave':
                    # An interrupted exit must not strand a pending dorm run.
                    leave()
                    page=scene(b.shot())
                if page not in ('rooms','overview','base','home','quick'):
                    log('当前页面不适合换班，未操作')
                    return
                work(state,phase)

if __name__=='__main__':
    try:
        run(sys.argv[1] if len(sys.argv)==2 else 'check')
    except Exception:
        log(traceback.format_exc())
        sys.exit(1)
