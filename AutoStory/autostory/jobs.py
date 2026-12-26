from __future__ import annotations
import copy
import hashlib
import json
import math
import re
import time
import ssl
import http.client
import urllib.error
import urllib.request
import urllib.parse
from .common import MAA, DATA, read_json, write_json, check_stop, now, log
from .campaign import catalogue

def supports_mode(doc,mode):
    difficulty=doc.get('difficulty',0)
    if type(difficulty) is bool:return False
    if type(difficulty) is not int:return False
    if difficulty in (1,2,3):return bool(difficulty & (2 if mode=='raid' else 1))
    if difficulty!=0:return False
    declared=' '.join(str(doc.get('doc',{}).get(k,'')) for k in ('title','details'))
    raid='#f#' in str(doc.get('stage_name','')) or bool(re.search(r'突袭|磨难|险地',declared))
    return raid if mode=='raid' else (not raid or '普通' in declared)

# MAA's copilot schema requires these fields. The live Runner always injects the
# actual runtime version; direct constructions keep a testable default.
DEFAULT_RUNTIME_VERSION='6.20.1'
_VERSION_SPEC=re.compile(r'^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z][0-9A-Za-z.-]*))?$')
_VERSION_REQUIRED_SPEC=re.compile(r'^v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z][0-9A-Za-z.-]*))?$')
_ALLOWED_ACTIONS={'Deploy','Skill','Retreat','SpeedUp','BulletTime','SkillUsage','Output','SkillDaemon','MoveCamera','ResetStopwatch','SetUnitLocation',
                  '部署','技能','撤退','二倍速','子弹时间','技能用法','打印','摆完挂机','移动镜头','重置全局计时器','设置单位坐标'}
_TARGET_ACTIONS={'Deploy','Skill','Retreat','SkillUsage','BulletTime','部署','技能','撤退','技能用法','子弹时间'}
_CAMERA_ACTIONS={'MoveCamera','移动镜头'}
_LOCATION_ACTIONS={'SetUnitLocation','设置单位坐标'}

def _parse_version(value,label,require_v=False):
    if not isinstance(value,str) or not value.strip():raise ValueError(f'{label} 必须是非空版本字符串')
    text=value.strip();match=(_VERSION_REQUIRED_SPEC if require_v else _VERSION_SPEC).fullmatch(text)
    if not match:raise ValueError(f'{label} 格式无效，应为 vX.Y.Z 或 vX.Y.Z-prerelease：{value!r}')
    prerelease=match.group(4)
    if prerelease and any(not part for part in prerelease.split('.')):
        raise ValueError(f'{label} 格式无效，应为 vX.Y.Z 或 vX.Y.Z-prerelease：{value!r}')
    return tuple(int(part) for part in match.group(1,2,3)),(tuple(prerelease.split('.')) if prerelease else ())

def _compare_versions(left,right):
    """SemVer ordering: a release outranks its prereleases; numeric ids compare numerically."""
    if left[0]!=right[0]:return -1 if left[0]<right[0] else 1
    a,b=left[1],right[1]
    if not a or not b:return (not a)-(not b)
    for x,y in zip(a,b):
        if x==y:continue
        xn,yn=x.isdigit(),y.isdigit()
        if xn and yn:return -1 if int(x)<int(y) else 1
        if xn!=yn:return -1 if xn else 1
        return -1 if x<y else 1
    return (len(a)>len(b))-(len(a)<len(b))

def _finite_number(value):return type(value) in (int,float) and math.isfinite(value)

def _valid_location(value):
    return isinstance(value,(list,tuple)) and len(value)==2 and all(type(v) is int and v>=0 for v in value)

def _validate_oper(oper,label):
    if not isinstance(oper,dict):raise ValueError(label+' 必须是对象')
    name=oper.get('name')
    if not isinstance(name,str) or not name.strip():raise ValueError(label+' 缺少非空 name')
    if 'skill' in oper and (type(oper['skill']) is not int or not 0<=oper['skill']<=3):
        raise ValueError(f'{label}（{name}）的 skill 必须是 0..3 的整数')

def _validate_action(action,index):
    if not isinstance(action,dict):raise ValueError(f'作业第 {index} 个动作必须是对象')
    kind=action.get('type','Deploy')
    if not isinstance(kind,str) or kind not in _ALLOWED_ACTIONS:
        raise ValueError(f'作业第 {index} 个动作类型不受支持：{kind!r}（不支持 Click/Swipe）')
    name=action.get('name');has_name=isinstance(name,str) and bool(name.strip())
    location=action.get('location');has_location=_valid_location(location)
    if kind in _TARGET_ACTIONS:
        # One of name/location is enough, but a present field must never be bad.
        if not has_name and not has_location:raise ValueError(f'作业第 {index} 个动作 {kind} 需要非空 name 或合法 location')
        if 'name' in action and not has_name:raise ValueError(f'作业第 {index} 个动作 {kind} 的 name 必须是非空字符串')
        if 'location' in action and not has_location:raise ValueError(f'作业第 {index} 个动作 {kind} 的 location 必须是恰好两个非负整数 [x, y]')
    elif kind in _CAMERA_ACTIONS:
        distance=action.get('distance')
        if not (isinstance(distance,(list,tuple)) and len(distance)==2 and all(_finite_number(v) for v in distance)):
            raise ValueError(f'作业第 {index} 个动作 {kind} 的 distance 必须是恰好两个有限数字 [dx, dy]')
    elif kind in _LOCATION_ACTIONS:
        if not has_name:raise ValueError(f'作业第 {index} 个动作 {kind} 的 name 必须是非空字符串')
        if not has_location:raise ValueError(f'作业第 {index} 个动作 {kind} 的 location 必须是恰好两个非负整数 [x, y]')

def validate_document(doc,code,catalog):
    """Reject malformed copilot documents before they are written or dispatched."""
    if not isinstance(doc,dict):raise ValueError('作业文档必须是对象')
    stage=doc.get('stage_name')
    if not isinstance(stage,str) or not stage.strip():raise ValueError('作业缺少有效的 stage_name')
    if catalog.code(stage)!=code:raise ValueError(f'作业关卡 {stage!r} 与目标关卡 {code} 不一致')
    difficulty=doc.get('difficulty',0)
    if type(difficulty) is not int or not 0<=difficulty<=3:
        raise ValueError('作业 difficulty 必须是 0..3 的整数（true/false 非法）')
    opers=doc.get('opers',[])
    if not isinstance(opers,list):raise ValueError('作业 opers 必须是数组')
    for index,oper in enumerate(opers,1):_validate_oper(oper,f'作业 opers 第 {index} 项')
    groups=doc.get('groups',[])
    if not isinstance(groups,list):raise ValueError('作业 groups 必须是数组')
    names=set()
    for index,group in enumerate(groups,1):
        if not isinstance(group,dict):raise ValueError(f'作业 groups 第 {index} 项必须是对象')
        gname=group.get('name')
        if not isinstance(gname,str) or not gname.strip():raise ValueError(f'作业 groups 第 {index} 项缺少非空 name')
        if gname in names:raise ValueError(f'作业 groups 组名重复：{gname}')
        names.add(gname)
        members=group.get('opers')
        if not isinstance(members,list) or not members:raise ValueError(f'作业 groups 组 {gname} 的 opers 必须是非空数组')
        for sub,oper in enumerate(members,1):_validate_oper(oper,f'作业 groups 组 {gname} 第 {sub} 项')
    actions=doc.get('actions')
    if not isinstance(actions,list) or not actions:raise ValueError('作业 actions 必须是非空数组')
    for index,action in enumerate(actions,1):_validate_action(action,index)
    return doc

class Catalog:
    def __init__(self):
        self.maps=list(read_json(MAA/'resource/Arknights-Tile-Pos/overview.json').values())
        # Display IDs are reused, e.g. DS-1 in act1dp and act56side.
        # Bind every active-event lookup to its actual resource, never the
        # first map which happens to carry that display ID.
        active={s['code']:s['stage_id'] for s in catalogue()['stages'].values()
                if s.get('active_only') and s.get('mode')=='normal'}
        self.maps=[m for m in self.maps if m['code'] not in active
                   or m.get('stageId','').split('#')[0]==active[m['code']]]
        self.installed_codes={m['code'] for m in self.maps}
        self.alias={}
        for m in self.maps:
            for k in ('stageId','levelId','code','name'):
                self.alias.setdefault(m.get(k,''),[]).append(m)
        # A catalogue alias cannot supply tile geometry absent from this core.
        for stage in catalogue()['stages'].values():
            if stage.get('mode')!='normal' or stage.get('code') not in self.installed_codes:continue
            m={'code':stage.get('code',''),'stageId':stage.get('stage_id',''),
               'levelId':stage.get('level_id',''),'name':stage.get('name','')}
            for k in ('stageId','levelId','code','name'):
                if m[k]:self.alias.setdefault(m[k],[]).append(m)
        self.costs={s['code']:s['apCost'] for s in read_json(MAA/'resource/stages.json') if not s['stageId'].endswith('#f#')}
        for s in catalogue()['stages'].values():
            if s['mode']=='normal' and s.get('cost') is not None:
                if s.get('active_only'):self.costs[s['code']]=s['cost']
                else:self.costs.setdefault(s['code'],s['cost'])

    def code(self,name):
        text=str(name)
        if text in self.installed_codes:return text
        matches=self.alias.get(text,[]) or self.alias.get(text.removesuffix('_perm'),[])
        codes={m['code'] for m in matches}
        return next(iter(codes)) if len(codes)==1 else None

    def stages(self,prefix):
        known=catalogue()['profiles'].get(prefix,{}).get('codes')
        if known:return [code for code in known if code in self.installed_codes]
        codes={m['code'] for m in self.maps if re.fullmatch(re.escape(prefix)+r'-\d+',m['code'])}
        return sorted(codes,key=lambda s:[int(x) if x.isdigit() else x for x in re.split(r'(\d+)',s)])

_SEARCH_CACHE_TTL=15*60
_SEARCH_SAFE=re.compile(r'[A-Za-z0-9_#-]+')

class JobServiceUnavailable(RuntimeError):
    """A service failure must preserve the campaign, not reject all jobs/maps."""

def _retryable_request_error(error):
    if isinstance(error,urllib.error.HTTPError):return error.code in (408,429,500,502,503,504)
    cause=error.reason if isinstance(error,urllib.error.URLError) else error
    if isinstance(cause,ssl.SSLCertVerificationError):return False
    return isinstance(error,urllib.error.URLError) or isinstance(cause,(TimeoutError,ConnectionError,ssl.SSLEOFError,http.client.IncompleteRead))

def _search_segment(value,label):
    if value is None:raise ValueError(f'非法{label}')
    text=str(value)
    if not text or text in ('.','..') or not _SEARCH_SAFE.fullmatch(text):raise ValueError(f'非法{label}')
    return text

def _search_page_ok(page):
    return isinstance(page,dict) and isinstance(page.get('data'),list) and all(isinstance(item,dict) and 'id' in item for item in page['data'])

def _search_page_path(cache,code,mode,page):
    return cache/'search-cache'/f'{code}-{mode}-{page}.json'

def _read_search_page(cache,code,mode,page,force=False):
    if force:return None
    try:cached=read_json(_search_page_path(cache,code,mode,page))
    except Exception:return None
    if not isinstance(cached,dict):return None
    at=cached.get('at')
    if isinstance(at,bool) or not isinstance(at,(int,float)):return None
    stamp=time.time()
    if at!=at or at>stamp or stamp-at>_SEARCH_CACHE_TTL:return None
    if cached.get('code')!=code or cached.get('mode')!=mode or cached.get('page')!=page:return None
    payload=cached.get('payload')
    if not _search_page_ok(payload):return None
    return copy.deepcopy(payload)

def _write_search_page(cache,code,mode,page,payload):
    if not _search_page_ok(payload):raise ValueError('作业响应格式无效')
    write_json(_search_page_path(cache,code,mode,page),{'at':time.time(),'code':code,'mode':mode,'page':page,'payload':payload})

def _search_has_next(page):
    value=page.get('has_next')
    if value is None:value=page.get('hasNext',False)
    return bool(value)

class JobStore:
    def __init__(self,runtime_version=None):
        self.catalog=Catalog();self.cache=DATA/'jobs';self.cache.mkdir(exist_ok=True)
        self.runtime_version=runtime_version or DEFAULT_RUNTIME_VERSION
        self.last_search=None

    def get(self,path,params=None):
        return self._request(path,params)

    def query_sets(self,params):
        return self._request('/set/query',body=params)

    def _request(self,path,params=None,body=None):
        url='https://prts.maa.plus'+path
        if params:url+='?'+urllib.parse.urlencode(params)
        headers={'User-Agent':'MAA-AutoStory/0.9.21 (local personal client)'}
        if body is not None:headers['Content-Type']='application/json'
        req=urllib.request.Request(url,data=None if body is None else json.dumps(body).encode(),headers=headers)
        for attempt in range(3):
            check_stop()
            try:
                with urllib.request.urlopen(req,timeout=25) as r:
                    raw=r.read(4_000_001)
                break
            except (urllib.error.URLError,OSError,http.client.IncompleteRead) as exc:
                if isinstance(exc,InterruptedError):raise
                if isinstance(exc,urllib.error.HTTPError) and exc.code==404 and path.startswith('/copilot/get/'):
                    raise ValueError('这份作业已不存在，请尝试其他候选') from exc
                if not _retryable_request_error(exc):
                    raise JobServiceUnavailable('作业网站请求失败，未重试；已保留检查点：'+str(exc)) from exc
                if attempt==2:
                    raise JobServiceUnavailable('作业网站连续 3 次连接失败；已保留检查点，请稍后续跑：'+str(exc)) from exc
                log(f'作业网站连接中断，正在重试 {attempt+2}/3：{type(exc).__name__}')
                for _ in range(4*(attempt+1)):
                    check_stop();time.sleep(.25)
        check_stop()
        if len(raw)>4_000_000:raise JobServiceUnavailable('作业响应过大，已停止并保留检查点')
        try:
            obj=json.loads(raw)
            if not isinstance(obj,dict):raise ValueError('响应不是对象')
            code=obj.get('status_code',obj.get('statusCode'))
            if code==404 and path.startswith('/copilot/get/'):
                raise LookupError('这份作业已不存在，请尝试其他候选')
            if code!=200 or 'data' not in obj:raise ValueError('服务响应状态或数据格式不正确')
        except LookupError as exc:
            raise ValueError(str(exc)) from exc
        except (ValueError,TypeError) as exc:
            raise JobServiceUnavailable('作业网站返回无效数据，未重试；已保留检查点：'+str(exc)) from exc
        return obj['data']

    def search(self,code,limit=None,mode='normal',accept=None,force=False,exclude_ids=(),*,first_stage=None):
        from .job_search import complete_search
        return complete_search(self,code,limit,mode,accept,force,exclude_ids,first_stage=first_stage)

    def pending_candidates(self,code,mode,accept):
        """Use local previews as hints. Full documents still go through download()."""
        from .job_sources import additional_jobs,ROOT
        code=_search_segment(code,'作业代码')
        if mode not in ('normal','raid'):raise ValueError('作业难度无效')
        preview_path=self.cache/f'{code}-{mode}-search.json'
        try:rows=read_json(preview_path,[])
        except InterruptedError:raise
        except (ValueError,OSError):rows=[]
        imports,reports=additional_jobs(self.cache,code=code,catalog=self.catalog,imports_only=True)
        # A removed or edited local file must not be resurrected from the
        # previous search. Remote previews still participate in normal ranking.
        cached=[row for row in rows if isinstance(row,dict) and row.get('source')!='本地导入'] if isinstance(rows,list) else []
        usable=[];seen=set()
        for row in imports+cached:
            check_stop()
            if not isinstance(row,dict) or not row.get('available',True):continue
            ident=row.get('id');doc=row.get('preview')
            if not ((type(ident) is int and ident>0) or
                    (isinstance(ident,str) and re.fullmatch(r'ext-[0-9a-f]{64}',ident))):continue
            if ident in seen or not isinstance(doc,dict) or not isinstance(doc.get('doc',{}),dict):continue
            if type(row.get('like',0)) is not int:continue
            try:
                if self.catalog.code(doc.get('stage_name'))!=code or not supports_mode(doc,mode) or not accept(doc):
                    continue
            except (ValueError,KeyError,TypeError,AttributeError,IndexError):continue
            usable.append(row);seen.add(ident)
        config_path=ROOT/'job-sources.json'
        refresh=read_json(config_path,{}).get('supplemental',{}).get('pending_refresh_seconds')
        stale=False
        if type(refresh) is int and refresh>0 and cached:
            try:
                stamp=preview_path.stat().st_mtime
                stale=not 0<=time.time()-stamp<refresh or config_path.stat().st_mtime>stamp
            except InterruptedError:raise
            except OSError:stale=True
        if not usable or stale:
            info=catalogue()['stages'].get(code+':'+mode,{})
            try:
                if (info.get('active_only') or refresh) and info.get('stage_id'):
                    return self.search(code,mode=mode,accept=accept,
                                       first_stage=info['stage_id'].split('#')[0].removesuffix('_perm'))
                return self.search(code,mode=mode,accept=accept)
            except InterruptedError:raise
            except (JobServiceUnavailable,OSError) as exc:
                if not usable:raise
                reports.append({'name':'在线刷新','complete':False,'errors':[{'error':str(exc)}]})
        self.last_search={'code':code,'mode':mode,'pages':0,'stop_reason':'local_previews',
                          'exhausted':False,'complete':False,'eligible':len(usable),'sources':reports}
        return usable

    def download(self,item,code,mode='normal'):
        ident=item['id']
        if isinstance(ident,str) and ident.startswith('ext-'):
            from .job_sources import external_document
            doc=external_document(self.cache,ident)
        else:
            ident=int(ident);detail=self.get(f'/copilot/get/{ident}')
            if not isinstance(detail,dict) or not isinstance(detail.get('content'),str):
                raise JobServiceUnavailable('作业详情服务响应缺少 content 文本，已停止并保留检查点')
            doc=json.loads(detail['content'])
        if not isinstance(doc,dict):raise ValueError('作业文档必须是对象')
        validate_document(doc,code,self.catalog)
        stage=catalogue()['stages'].get(code+':'+mode,{})
        if stage.get('active_only'):
            actual=stage['stage_id'].split('#')[0]
            if doc['stage_name'] not in (actual,actual+'#f#',stage['level_id']):
                raise ValueError('活动作业未明确指向本期关卡的地图编号')
        if not supports_mode(doc,mode):raise ValueError(f'完整作业没有声明支持目标难度 {mode}')
        runtime_text=getattr(self,'runtime_version',None) or DEFAULT_RUNTIME_VERSION
        runtime=_parse_version(runtime_text,'当前 MAA 运行版本')
        required=_parse_version(doc.get('minimum_required'),'作业 minimum_required',require_v=True)
        if _compare_versions(runtime,required)<0:
            raise ValueError(f'作业要求 MAA {doc["minimum_required"]}，当前运行版本 {runtime_text} 过低')
        raw_doc=doc
        doc=copy.deepcopy(doc)
        if doc['actions'][-1].get('type') not in ('SkillDaemon','摆完挂机'):
            doc['actions'].append({'type':'SkillDaemon'})
        for a in doc['actions']:
            value=a.get('timeout',180000)
            try:
                if isinstance(value,bool) or not isinstance(value,(int,float,str)):raise ValueError()
                numeric=float(value)
                if not math.isfinite(numeric) or numeric<0 or not numeric.is_integer():raise ValueError()
                timeout=int(value)
                if timeout<0:raise ValueError()
            except (ValueError,TypeError,OverflowError) as exc:
                raise ValueError('作业动作 timeout 必须是非负有限整数') from exc
            a['timeout']=min(timeout,180000)
        raw_path=self.cache/f'{ident}-source.json';write_json(raw_path,raw_doc)
        path=self.cache/f'{ident}.json';write_json(path,doc)
        return path,doc,hashlib.sha256(path.read_bytes()).hexdigest()

SUPPORT_MASTERY_LIMIT=7  # Non-friend support skills are capped at rank 7.


def support_allowed(config):
    """Borrowing one support unit for exactly one missing slot is on by default."""
    value=(config or {}).get('support_unit_when_missing_one',True)
    if type(value) is not bool:raise ValueError('support_unit_when_missing_one 必须为 true 或 false')
    return value


def _support_slot(group):
    """Operators MAA may borrow for one unfillable slot, or None if unsafe.

    MaaCore borrows only among the slot's own Missing/Unavailable operators
    (requirements are never ignored, so an under-trained own copy is not
    fielded). A non-friend support never exceeds skill rank 7, so a slot that
    requires mastery stays blocked.
    """
    opers=[o for o in group.get('opers',[]) if isinstance(o,dict) and o.get('name')]
    if not opers:return None
    for o in opers:
        level=o.get('requirements',{}).get('skill_level',0) if isinstance(o.get('requirements',{}),dict) else None
        if type(level) is not int or level>SUPPORT_MASTERY_LIMIT:return None
    return opers


def match_job(doc,box,allow_support=False,chars=None):
    if not isinstance(doc,dict) or any(not isinstance(doc.get(k,[]),list) for k in ('opers','groups')):
        return {'status':'blocked','reasons':['作业编队格式无效'],'assignment':[]}
    if any(not isinstance(o,dict) or not isinstance(o.get('name'),str) for o in doc.get('opers',[])) or any(not isinstance(g,dict) or not isinstance(g.get('name'),str) or not isinstance(g.get('opers'),list) for g in doc.get('groups',[])):
        return {'status':'blocked','reasons':['作业编队条目无效'],'assignment':[]}
    own=[o for o in box.get('own_opers',[]) if o.get('own')]
    names={}
    for o in own:names.setdefault(o['name'],[]).append(o)
    # Only break ties within the author's allowed group. OperBox order is
    # not a skill rating. Keep the author's order for equally trained units.
    strength={o['id']:(o.get('elite',0),o.get('level',0)) for o in own}
    if chars is None:chars=read_json(MAA/'resource/battle_data.json')['chars']
    roles={'guard':'WARRIOR','vanguard':'PIONEER','defender':'TANK','supporter':'SUPPORT','specialist':'SPECIAL'}
    slots=[{'name':f'指定:{i}:{o["name"]}','opers':[o]} for i,o in enumerate(doc.get('opers',[]))]+doc.get('groups',[])
    adjacency=[];reasons=[];empty=[];form_mismatch=set()
    for group in slots:
        options=[];bad=[]
        for op in group.get('opers',[]):
            for actual in names.get(op.get('name'),[]):
                hard=[];unknown=[];req=op.get('requirements',{});skill=op.get('skill',0)
                # OperBox identifies the equipped Amiya form by character ID.
                # With no role the formation task searches the original caster.
                if (op.get('name')=='阿米娅' and not op.get('role')
                        and actual['id'] in ('char_1001_amiya2','char_1037_amiya3')):
                    form_mismatch.add(len(adjacency))
                    bad.append('阿米娅当前不是默认术师形态')
                    continue
                if op.get('role'):
                    role=roles.get(op['role'].lower(),op['role'].upper())
                    if chars.get(actual['id'],{}).get('profession')!=role:continue
                elite=actual.get('elite',0);level=actual.get('level',0)
                if skill==3 and elite<2:hard.append('技能三未解锁')
                if skill==2 and elite<1:hard.append('技能二未解锁')
                re= req.get('elite',-1);rl=req.get('level',-1)
                if elite<re or (elite==re and level<rl) or (re<0 and rl>level):hard.append('等级不足')
                if req.get('potential',req.get('potentiality',0))>actual.get('potential',0):hard.append('潜能不足')
                if req.get('skill_level',0)>0:
                    # These are hard game prerequisites even if skill OCR is unknown.
                    if req['skill_level']>4 and elite<1:hard.append('精零技能最高4级')
                    if req['skill_level']>7 and elite<2:hard.append('精英二未解锁专精')
                    known=actual.get('mainSkillLevel')
                    skills=actual.get('skills',[])
                    observed=actual.get('observedSkillLevels',{}).get(str(skill))
                    if type(observed) is int and 1<=observed<=10:
                        if observed<req['skill_level']:hard.append('技能等级不足')
                    elif type(known) is int and 1<=known<=7 and (known<7 or req['skill_level']<=7):
                        # Mastery is unavailable below rank seven. A known base
                        # rank can reject low training even when mastery icons
                        # were unreadable or the selected skill was omitted.
                        if known<req['skill_level']:hard.append('技能等级不足')
                    elif not skill or known is None or len(skills)<skill:unknown.append('技能/专精待实测')
                    elif known+skills[skill-1].get('level',0)<req['skill_level']:hard.append('技能等级不足')
                if req.get('module',-1)>0:
                    module_type={1:'X',2:'Y',3:'A',4:'D',5:'B'}.get(req['module'])
                    equip=next((e for e in actual.get('equips',[]) if e.get('type')==module_type),None) if module_type else None
                    if equip is None or type(equip.get('level')) is not int:
                        unknown.append('模组待实测')
                        if req.get('module_level',0)>0:unknown.append('模组等级待实测')
                    elif equip['level']<max(1,req.get('module_level',1)):hard.append('模组等级不足')
                elif req.get('module_level',0)>0:unknown.append('模组等级待实测')
                if not req or not all(k in req for k in ('elite','level')):unknown.append('作者未完整注明练度')
                if hard:bad.append(op['name']+':'+','.join(hard))
                else:options.append((actual['id'],op,unknown))
        if not options:
            reasons.append(group['name']+'：没有符合已知条件的干员'+('；'+'；'.join(bad) if bad else ''))
            empty.append(len(adjacency))
        adjacency.append(options)
    support=None
    if reasons and allow_support and len(empty)==1 and empty[0] not in form_mismatch:
        borrow=_support_slot(slots[empty[0]])
        if borrow is not None:support=(empty[0],borrow)
    if reasons and support is None:return {'status':'blocked','reasons':reasons,'assignment':[]}
    if not slots:return {'status':'blocked','reasons':['作业未声明编队'],'assignment':[]}
    skip={support[0]} if support else set()
    assignment={};used=set();order=sorted((i for i in range(len(slots)) if i not in skip),key=lambda i:len(adjacency[i]))
    def solve(k):
        if k==len(order):return True
        i=order[k]
        def preference(option):
            elite,level=strength[option[0]]
            return (len(option[2]),-elite,-level)
        for oid,op,unknown in sorted(adjacency[i],key=preference):
            if oid in used:continue
            used.add(oid);assignment[i]={'slot':slots[i]['name'],'id':oid,'operator':op,'unknown':unknown}
            if solve(k+1):return True
            used.remove(oid);assignment.pop(i,None)
        return False
    if not solve(0):return {'status':'blocked','reasons':['替换组争用同一个干员，无法组成完整队伍'],'assignment':[]}
    if support:
        index,borrow=support
        names_text='/'.join(o['name'] for o in borrow)
        assignment[index]={'slot':slots[index]['name'],'id':None,'operator':copy.deepcopy(borrow[0]),
                           'unknown':['助战干员待借用'],'support':True,'support_opers':copy.deepcopy(borrow)}
    items=[assignment[i] for i in range(len(slots))]
    result={'status':'trial_required','reasons':list(dict.fromkeys(r for a in items for r in a['unknown'])) or ['首次执行需要演习验证'], 'assignment':items}
    weak=sum(strength.get(a['id'])==(0,1) for a in items if not a.get('support'))
    if weak:result['untrained_count']=weak
    if support:
        result.update(needs_support=True,support_slot=support[0])
        result['reasons']=[f'缺 1 名干员，演习时借用助战：{names_text}']+[r for r in result['reasons'] if r!='助战干员待借用']
    return result

def assigned_document(doc,match):
    if match.get('status')=='blocked' or len(match.get('assignment',[]))!=len(doc.get('opers',[]))+len(doc.get('groups',[])):
        raise ValueError('编队匹配未完成，不能生成执行作业')
    result=copy.deepcopy(doc);n=len(result.get('opers',[]));a=match['assignment']
    if sum(bool(x.get('support')) for x in a)>1:raise ValueError('每次作战最多借用一名助战干员')
    if any(x.get('support') for x in a) and not match.get('needs_support'):raise ValueError('助战编队标记不一致')
    for i in range(n):
        # A support slot keeps its original operator so MaaCore sees it missing.
        if not a[i].get('support'):result['opers'][i]=copy.deepcopy(a[i]['operator'])
    for i,g in enumerate(result.get('groups',[])):
        slot=a[n+i]
        g['opers']=copy.deepcopy(slot['support_opers']) if slot.get('support') else [copy.deepcopy(slot['operator'])]
    return result
