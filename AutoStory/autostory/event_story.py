"""Story-only event nodes. No combat-start or refill inputs."""
from .common import DATA,check_stop,log,write_json,read_json,now
from .recovery import story_action
from .startup import GAME,foreground
from .navigation import header_matches
import time


def map_controls(texts):
    return all(any(word==r['text'] and abs(r['x']-x)<40 and r['y']>655 for r in texts)
               for word,x in [('美梦时间',955),('嬉闹惊梦',1120)])


def _find(texts,label):
    hits=[t for t in texts if t['text'].strip()==label]
    return hits[0] if len(hits)==1 else None


def finish_story(nav,code,following=None):
    if code in ('UR-ST-1','UR-ST-2','UR-ST-3'):
        from .rerun_event import controls, require_open
        require_open()
        folder='act47sre_stories'
    elif code in ('DS-ST-1','DS-ST-2','DS-ST-3'):
        controls=map_controls
        folder='act56side_stories'
    else:
        raise ValueError(code)
    base=DATA/'events'/folder/code
    result=base/'result.json'
    if read_json(result,{}).get('completed'):return
    log(f'开始处理活动剧情 {code}')
    actions=[]
    def tap(action,x,y,delay):
        check_stop()
        if action in actions or foreground(nav.d)!=GAME:raise RuntimeError(f'{code} 剧情页未按预期切换')
        nav.d.tap(round(x),round(y),delay)
        actions.append(action)
    for i in range(36):
        check_stop()
        image=nav.d.shot(base/f'{i:02}.png');texts=nav.v.texts(image)
        write_json(base/f'{i:02}.json',texts)
        if controls(texts):
            if (following and _find(texts,following)) or ('reward' in actions and not following):
                write_json(result,dict(completed=True,code=code,at=now(),actions=actions,unlocked=following))
                log(f'{code} 剧情处理完成，已确认返回活动地图')
                return
            node=_find(texts,code)
            if node and not actions and 88<node['y']<610:
                tap('node',node['x'],node['y'],1.6);continue
        button=_find(texts,'开始剧情')
        if button and 900<button['x']<1060 and 389<button['y']<467 and header_matches(texts,code):
            tap('start',button['x'],button['y']-45,2);continue
        step=story_action(texts,code)
        if step=='open' and 'start' in actions and 'open' not in actions:
            tap('open',1180,52,1.2);continue
        if step=='skip' and 'open' in actions and 'confirm' not in actions:
            tap('confirm',798,462,2.5);continue
        if 'confirm' in actions and _find(texts,'获得物资') and _find(texts,'至纯源石'):
            tap('reward',640,638,2);continue
        time.sleep(.7)
    raise RuntimeError(f'{code} 剧情页或后续节点未核实，已保留每一步画面')
