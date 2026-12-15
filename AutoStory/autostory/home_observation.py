"""Use proven controls, not animated backgrounds, as settling evidence."""
import re
from difflib import SequenceMatcher
from functools import lru_cache


def blocked_overlay(texts):
    words=''.join(str(x.get('text','')).replace(' ','') for x in texts)
    if '是否花费' in words and '源石' in words and ('兑换' in words or '合成玉' in words):
        return '检测到源石兑换弹窗，请先取消弹窗再开始扫描或推图；尚未执行任务'
    if '放弃行动' in words and '继续行动' in words:
        return '检测到暂停中的战斗，请先处理当前战斗，再开始扫描或推图'
    return None


def home_regions(texts):
    if blocked_overlay(texts):return ()
    # Three independently located home labels are required. These opaque tiles
    # stay fixed while the assistant, advertising and terminal video animate.
    required=(
        ('采购中心',(700,425,930,550)),
        ('公开招募',(900,470,1120,580)),
    )
    regions=fixed_regions(texts,required)
    if not regions:return ()
    # Decorative recruitment lettering sometimes reads 千员 instead of 干员.
    # Keep exact OCR and three independent controls, using a different known
    # home tile rather than accepting a fuzzy label or only two anchors.
    for anchor in (
        ('干员寻访',(1060,480,1270,600)),
        ('编队',(680,280,900,410)),
        ('角色管理',(920,350,1100,420)),
    ):
        extra=fixed_regions(texts,(anchor,))
        if extra:return regions+extra
    return ()


def fixed_regions(texts,anchors):
    regions=[]
    for label,bounds in anchors:
        left,top,right,bottom=bounds
        matches=[t for t in texts if t.get('text','').replace(' ','')==label and t.get('score',0)>=.85
                 and left<t.get('x',0)<right and top<t.get('y',0)<bottom]
        if len(matches)!=1:return ()
        box=matches[0].get('box',())
        if not isinstance(box,(tuple,list)) or len(box)!=4:return ()
        x1,y1,x2,y2=box
        if not (left<=x1<x2<=right and top<=y1<y2<=bottom):return ()
        regions.append((int(x1)-4,int(y1)-4,int(x2-x1)+8,int(y2-y1)+8))
    return tuple(regions)


def _story_key(text):
    return re.sub(r'[^A-Z0-9\u4e00-\u9fff]','',str(text or '').upper())


def story_overview_regions(texts, profile=None):
    """Identify a side-story zone overview using its immutable zone tabs.

    Event backgrounds contain animated snow, particles and map panning, so a
    full-frame stability check is not a valid page gate. Two exact zone labels
    are stable controls and are the only ROIs returned. The decorative title is
    used for identity only and tolerates one OCR substitution, which is common
    in stylised lettering.
    """
    if blocked_overlay(texts):return ()
    usable=[]
    for text in texts:
        box=text.get('box',())
        if text.get('score',0)<.75 or not isinstance(box,(tuple,list)) or len(box)!=4:continue
        x1,y1,x2,y2=box
        if 0<=x1<x2<=1280 and 90<=y1<y2<=710:
            usable.append(text)
    if not usable:return ()

    from .campaign import catalogue
    seen=set()
    profiles = (profile,) if profile is not None else catalogue()['profiles'].values()
    for profile in profiles:
        title=_story_key(profile.get('title',''))
        zones=[]
        for value in profile.get('zones',()):
            key=_story_key(value)
            if key and key not in zones:zones.append(key)
        if not title or len(zones)<2:continue
        signature=(title,tuple(sorted(zones)))
        if signature in seen:continue
        seen.add(signature)

        title_ok=any(
            SequenceMatcher(None,_story_key(t.get('text','')),title).ratio()>=.78
            for t in usable if t.get('score',0)>=.75
        )
        if not title_ok:continue

        regions=[]
        for zone in zones[:2]:
            matches=[t for t in usable
                     if t.get('score',0)>=.88 and _story_key(t.get('text',''))==zone]
            if len(matches)!=1:break
            box=matches[0]['box']
            x1,y1,x2,y2=box
            regions.append((int(x1)-4,int(y1)-4,int(x2-x1)+8,int(y2-y1)+8))
        if len(regions)==2:return tuple(regions)
    return ()


@lru_cache(maxsize=1)
def map_codes():
    from .campaign import catalogue
    return frozenset(row['code'] for row in catalogue()['stages'].values())


def navigation_texts(vision,image):
    """Fresh OCR with a bounded exact-code fallback for the verified SN map."""
    texts=vision.texts(image)
    zoom=getattr(vision,'texts_zoom',None)
    if not callable(zoom):return texts
    from .sn_observation import enrich
    from .common import check_stop
    return enrich(image,texts,zoom,check_stop,map_codes())


def story_only_regions(texts):
    """Collection entries with story playback, but no playable map yet."""
    if blocked_overlay(texts) or any(_story_key(t.get('text')) in
            ('进入活动','开始探索','进入关卡','开始行动','开始突袭') for t in texts):
        return ()
    labels=[dict(t,text=_story_key(t.get('text'))) for t in texts]
    return fixed_regions(labels,(
        ('本章回想',(25,80,200,155)), ('故事整合会陆续完成',(790,560,1030,630)),
        ('请耐心等待',(790,595,1020,670)), ('查阅剧情',(1040,560,1250,675))))


def navigation_regions(texts,image=None):
    if blocked_overlay(texts):return None,()
    from .sn_detail import classify
    sn=classify(texts)
    if sn.ok:return 'sn_detail',sn.rois
    regions=home_regions(texts)
    if regions:return 'home',regions
    regions=story_only_regions(texts)
    if regions:return 'story_only',regions
    from .dv_special import panel_regions
    regions=panel_regions(texts)
    if regions:return 'dv_special',regions
    from .cw_morse import map_regions
    regions=map_regions(image,texts)
    if regions:return 'cw_morse',regions
    for page,anchors in (
        # The collection grid animates every card. Its three progress tabs are
        # fixed controls and let observation settle without waiting on the art.
        ('collection',(('默认进度',(650,0,800,90)),('奖励进度',(760,0,920,90)),
                        ('完成进度',(880,0,1030,90)))),
        # 2.8.01's 曲谱 label starts at x=247 on the episode carousel.
        ('stories',(('乐章收录',(1080,10,1275,95)),('曲谱',(235,620,385,715)))),
        ('terminal',(('终端',(45,630,165,710)),('前往上一次作战',(960,520,1190,570)))),
        # Animated operator portraits remain in motion after a profile read.
        # Three opaque controls identify the profile; the portrait is not a
        # navigation target and must not prevent a verified return to home.
        ('operator',(('精英化',(950,240,1065,300)),('潜能',(1160,240,1255,300)),
                     ('专精',(1150,380,1245,435)))),
    ):
        regions=fixed_regions(texts,anchors)
        if regions:return page,regions
    # Stage-label positions themselves must settle after a pan. Neither a
    # detail panel nor a settlement screen is a map, even if codes are visible.
    words=''.join(t.get('text','').replace(' ','') for t in texts)
    if any(word in words for word in ('开始行动','开始作战','开始突袭','行动结束','演习结束','行动失败','演习失败','任务失败','MISSIONFAILED','MISSIONRESULTS')):
        return None,()
    regions=story_overview_regions(texts)
    if regions:return 'story_overview',regions
    from .siracusa import overview_regions
    regions=overview_regions(texts)
    if regions:return 'is_overview',regions
    candidates={}
    for t in texts:
        code=t.get('text','').replace(' ','').upper()
        box=t.get('box',())
        if code not in map_codes() or t.get('score',0)<.9 or len(box)!=4:continue
        x1,y1,x2,y2=box
        if not (5<=x1<x2<=1274 and 90<=y1<y2<=610):continue
        candidates.setdefault(code,[]).append((int(x1)-4,int(y1)-4,int(x2-x1)+8,int(y2-y1)+8))
    regions=[v[0] for v in candidates.values() if len(v)==1]
    if len(regions)<2:
        from .sn_sparse_map import regions as sparse_regions
        sparse=sparse_regions(image,texts,map_codes())
        if sparse:return 'sn_map',sparse
    return ('map',tuple(regions[:4])) if len(regions)>=2 else (None,())
