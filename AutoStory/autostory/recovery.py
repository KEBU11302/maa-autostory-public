"""Bounded recovery after an evidenced practice loss; never abandons a fight."""
import time
from .common import DATA, check_stop, now, write_json, DeviceUnavailableError


class BattleFailure(RuntimeError):
    def __init__(self, message, evidence=None):
        super().__init__(message)
        self.evidence=str(evidence) if evidence else None


class PracticeFailure(BattleFailure):pass


class FormalFailure(BattleFailure):
    """A confirmed paid-battle loss must stop the run, never auto-retry it."""


class RecoveryFailure(RuntimeError):pass


class PracticeBudgetExhausted(RuntimeError):pass


class StateIntegrityError(RuntimeError):pass


def failure_screen(texts):
    words=''.join(str(x.get('text','')).replace(' ','').upper() for x in texts)
    return any(token in words for token in ('任务失败','行动失败','演习失败','MISSIONFAILED'))


def empty_exercise_medals(image, texts, code):
    """Three matching unlit emblems on a same-stage exercise results page."""
    import cv2,numpy as np
    from .navigation import header_matches
    if (not isinstance(image,np.ndarray) or image.shape!=(720,1280,3)
            or image.dtype!=np.uint8 or not code):
        return False
    words=''.join(t['text'].replace(' ','').upper() for t in texts)
    if ('MISSIONRESULTS' not in words or '行动结束' not in words
            or not header_matches(texts,code)):
        return False
    # The empty glyph is neutral grey. Require all three silhouettes at
    # their normal spacing, not just a dark frame or a missing win match.
    roi=image[289:352,69:276]
    mask=cv2.inRange(roi,(84,84,84),(88,88,88))
    first=mask[3:60,3:59]
    for offset in (0,73,145):
        glyph=mask[3:60,offset+3:offset+59]
        if (not 680 <= cv2.countNonZero(glyph) <= 1000
                or roi[3:60,offset+3:offset+59].max()>105):
            return False
        if offset and cv2.matchTemplate(mask[:,offset:offset+62],first,cv2.TM_CCOEFF_NORMED).max()<.86:
            return False
    return True


def proxy_unlocked(image,texts,code):
    from .navigation import is_settlement,header_matches
    from .startup_controls import _unique
    import cv2,numpy as np
    if not code or not isinstance(image,np.ndarray) or image.shape!=(720,1280,3):return False
    if not is_settlement(texts) or not header_matches(texts,code):return False
    if not _unique(texts,'可以使用代理指挥了',(1060,193,1140,222)):return False
    mask=cv2.threshold(cv2.cvtColor(image[236:276,1081:1121],cv2.COLOR_BGR2GRAY),192,255,cv2.THRESH_BINARY)[1]
    expected=np.zeros_like(mask)
    cv2.circle(expected,(20,20),12,255,-1)
    cv2.polylines(expected,[np.int32([[13,20],[17,24],[26,15]])],False,0,3)
    return np.count_nonzero(mask & expected)/np.count_nonzero(mask | expected)>.8

def story_action(texts,code):
    """Return the next step for a verified story caption, never a battle start."""
    import re
    from .campaign import stage_info
    story=code in ('DS-ST-1','DS-ST-2','DS-ST-3','UR-ST-1','UR-ST-2','UR-ST-3')
    if not story and not stage_info(code).get('active_only'):return
    top=''.join(str(i['text']).replace(' ','') for i in texts if 990<i['x']<1265 and 28<i['y']<76)
    if '跳过' not in top or '自动' not in top:return
    confirm=any('是否跳过剧情' in i['text'] and 580<i['x']<700 and 440<i['y']<485 for i in texts)
    if not confirm:return 'open'
    title=''.join(str(i['text']).replace(' ','') for i in texts if 255<i['x']<1025 and 239<i['y']<278)
    if re.search(r'(?<![A-Z0-9-])'+re.escape(code)+r'(?![0-9-])',title) and (story or '行动后' in title):
        return 'skip'
    return 'unknown'


def support_invite_cancel(image,texts,code):
    """Locate only the dismiss X in the post-settlement support invitation."""
    from .navigation import header_matches,is_settlement
    import cv2,numpy as np,re
    if not code or not isinstance(image,np.ndarray) or image.shape!=(720,1280,3):return None
    if not is_settlement(texts) or not header_matches(texts,code):return None
    prompt=[t for t in texts if re.fullmatch(r'是否添加.{1,40}为好友[？?]',t.get('text','').strip())
            and 990<t.get('x',0)<1160 and 252<t.get('y',0)<276 and .93<=t.get('score',0)<=1]
    if len(prompt)!=1:return None
    # Both white circles are present. Match the diagonal cross on the left
    # and the tick on the red half. Never return the right-hand position.
    for x in (978,1182):
        mask=cv2.threshold(cv2.cvtColor(image[284:324,x-20:x+20],cv2.COLOR_BGR2GRAY),192,255,cv2.THRESH_BINARY)[1]
        expected=np.zeros_like(mask)
        cv2.circle(expected,(20,20),12,255,-1)
        if x==978:
            cv2.line(expected,(16,16),(24,24),0,3)
            cv2.line(expected,(16,24),(24,16),0,3)
        else:
            b,g,r=map(int,image[306,1217])
            if r-max(b,g)<40:return None
            cv2.polylines(expected,[np.int32([[13,20],[17,24],[26,15]])],False,0,3)
        if np.count_nonzero(mask & expected)/np.count_nonzero(mask | expected)<.80:return None
    return (978,304)


def result_sync_retry(image,texts):
    """Only the two-button, error-0 battle record synchronization dialog."""
    import cv2,numpy as np,re
    from .startup_controls import _unique
    if (not isinstance(image,np.ndarray) or image.shape!=(720,1280,3) or len(texts)!=3
            or not _unique(texts,'战斗记录未能成功同步到神经网络',(605,272,675,294))
            or not _unique(texts,'是否重试？',(605,312,675,334))):return None
    if not any(re.fullmatch(r'[（(]错误号[：:]0[）)]',str(t.get('text','')).replace(' ',''))
               and 605<t['x']<675 and 354<t['y']<374 and .8<=t.get('score',0)<=1 for t in texts):return None
    # Require the black cancel half and red confirm half with the correct
    # cutouts. A similarly worded one-button dialog is not an eligible target.
    for x,cancel in ((443,True),(843,False)):
        b,g,r=map(int,image[495,x+67])
        if (max(b,g,r)>75 if cancel else (r<85 or r-max(b,g)<60)):return None
        roi=image[465:525,x-30:x+30]
        mask=cv2.threshold(cv2.cvtColor(roi,cv2.COLOR_BGR2GRAY),192,255,cv2.THRESH_BINARY)[1]
        expected=np.zeros_like(mask)
        cv2.circle(expected,(30,30),19,255,-1)
        if cancel:
            cv2.line(expected,(24,23),(37,36),0,6)
            cv2.line(expected,(24,36),(37,23),0,6)
        else:cv2.polylines(expected,[np.int32([[20,31],[26,37],[40,24]])],False,0,5)
        if np.count_nonzero(mask & expected)/np.count_nonzero(mask | expected)<.86:return None
    return (843,495)


def recover_practice(nav, code, mode, prefix, attempts=48, timeout=30):
    """Only acknowledge a known loss with its explicit continue prompt.

    The caller must have verified exercise start and a failed result, or a
    specific same-task exercise-only execution abort. Unknown/loading frames
    are only observed; settlement clicks require the exact target header.
    Abort recovery never proves a win.
    Returning requires an exact target detail/mode check via Navigator.find.
    """
    evidence=DATA/'screens'/'recovery'/f'{time.time_ns()}-{code}-{mode}'
    from .navigation import header_matches,is_settlement
    from .motion import UnsettledFrameError
    clicked=0;settlement_clicks=0
    deadline=time.monotonic()+timeout
    try:
        for index in range(attempts):
            check_stop()
            if time.monotonic()>=deadline:break
            try:
                _,texts=nav.observe(str(evidence/f'{index:02d}'))
            except UnsettledFrameError:
                # Loading may outlast one navigation settling window. Wait for
                # another fresh observation; do not replay the continue click.
                write_json(evidence/f'{index:02d}.json',{'at':now(),'words':'','loading':True})
                remaining=deadline-time.monotonic()
                if remaining>0:time.sleep(min(.5,remaining))
                continue
            words=' '.join(str(x.get('text','')) for x in texts)
            write_json(evidence/f'{index:02d}.json',{'at':now(),'words':words})
            if any(x.get('text') in ('放弃行动','继续行动') for x in texts):
                raise RecoveryFailure('画面可能仍在战斗，未执行自动恢复')
            if failure_screen(texts):
                if clicked>=2:
                    raise RecoveryFailure('失败结算页未退出，停止更换作业')
                if not nav.click_text('点击画面以继续',texts,exact=True):
                    raise RecoveryFailure('未确认失败结算的继续按钮，停止更换作业')
                clicked+=1
                continue
            if is_settlement(texts):
                if not header_matches(texts,code):
                    raise RecoveryFailure('失败后的结算关卡编号未确认，停止更换作业')
                if settlement_clicks>=2:
                    raise RecoveryFailure('失败后的行动结算页未退出，停止更换作业')
                # A failed exercise also has an operation-result/EXP page.
                # It is only acknowledged after caller-proved exercise loss,
                # exact stage header verification, and a bounded click count.
                nav.d.tap(1255,180,.8)
                settlement_clicks+=1
                continue
            if any(x.get('text') in ('开始行动','开始作战','开始突袭') for x in texts) or nav.visible_stages(texts,prefix):
                row=nav.find(code,mode=mode)
                if row.get('code')!=code or row.get('mode')!=mode or row.get('state') not in ('cleared','uncleared','partial'):
                    raise RecoveryFailure('恢复后未确认目标关卡与难度')
                record={'at':now(),'code':code,'mode':mode,'result':'recovered',
                        'continue_clicks':clicked,'settlement_clicks':settlement_clicks,'evidence':str(evidence)}
                write_json(evidence/'result.json',record)
                return record
            # Wait out transitions; no corner/back presses on unknown frames.
            remaining=deadline-time.monotonic()
            if index+1<attempts and remaining>0:time.sleep(min(.5,remaining))
        raise RecoveryFailure('演习失败后未返回可确认地图，停止更换作业')
    except (InterruptedError,DeviceUnavailableError):raise
    except Exception as exc:
        write_json(evidence/'result.json',{'at':now(),'code':code,'mode':mode,
                   'result':'blocked','reason':str(exc),'continue_clicks':clicked,'settlement_clicks':settlement_clicks})
        if isinstance(exc,RecoveryFailure):raise
        raise RecoveryFailure('演习恢复失败：'+str(exc)) from exc
