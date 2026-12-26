from autostory.common import *
from autostory.runtime_state import TaskLock,task_running
from autostory.device import Device
from autostory.startup import GAME,foreground
from autostory.vision import Vision
from pathlib import Path
import time,cv2,numpy as np,json,re,sys
folder=DATA/'act-1217'
sd=DATA/'shift243';sd.mkdir(exist_ok=True)
names=['','控制中枢','会客室','制造站1','制造站2','制造站3','制造站4','贸易站1','贸易站2','发电站1','发电站2','发电站3','办公室','回收站']
# Local teams are never bundled in public snapshots.
_roster = read_json(sd/'teams.json', {})
A = [''] + _roster.get('A', [])
B = [''] + _roster.get('B', [])
def checkteams():
 if not all(len(team)==len(names) and all(isinstance(room,str) and room.strip() for room in team[1:]) for team in (A,B)):
  raise ValueError('请先配置 runtime/shift243/teams.json 中的两班人员')
 if any(len(a.split()) != len(b.split()) for a,b in zip(A,B)):
  raise ValueError('同一设施两班人数应匹配')
 owned={o['name'] for o in read_json(DATA/'operators.json')['own_opers'] if o['own']}
 allnames=(' '.join(A+B)).split()
 assert len(allnames)==62 and len(set(allnames))==62
 assert not set(allnames)-owned,set(allnames)-owned
 assert not {'史尔特尔','塔露拉'}&set(allnames)
def start():
 global d,v
 checkteams()
 arm_stop_threshold(time.time_ns());d=Device()
 assert d.serial=='127.0.0.1:16384' and not task_running(DATA)
 assert_gui_idle()
 assert foreground(d)==GAME
 v=Vision()
def shot(name='now'):
 return d.shot(sd/f'{name}.png')
def say(*a):print(*a,flush=True)
def texts(im,r,z=1.6):
 return v.texts_zoom(im,r,z)
def word(im,r,z=1.6):
 return ''.join(a['text']for a in texts(im,r,z)).replace(' ','')
def tap(x,y,pause=.36):
 assert foreground(d)==GAME
 d.tap(int(x),int(y),pause)
def drag(x,y,u,w,ms=500,pause=.38):
 assert foreground(d)==GAME
 d.swipe(x,y,u,w,ms)
 if pause:time.sleep(pause)
def dist(im,other,r):
 x,y,w,h=r
 return cv2.absdiff(im[y:y+h,x:x+w],other[y:y+h,x:x+w]).mean()
def header(im):
 s=word(im,(240,30,850,78))
 t=word(im,(245,290,351,53))
 a=re.search(r'(\d{1,2})/13',s);n=re.search(r'(\d)/3',t)
 if not (a and n):raise ValueError((s,t))
 i=int(a.group(1))
 assert names[i] in s,(i,s)
 return i,int(n.group(1))
def iseditor(im):
 return dist(im,ref,(1107,658,145,37))<13 and (dist(im,ref,(438,658,120,37))<18 or dist(im,solo,(438,658,120,37))<28) and dist(im,ref,(16,15,135,42))<11
ref=cv2.imread(str(sd/'editor.png'))
solo=cv2.imread(str(sd/'solo.png'))
def listed(im):
 assert iseditor(im)
 seen={}
 for y in [335,616]:
  for obj in texts(im,(410,y-17,870,37)):
   name=obj['text'].replace(' ','').strip('·.')
   x=int(obj['x'])
   if x>443 and x<1266:seen[{'森':'森蚺','子':'孑'}.get(name,name)]=(min(1240,x-20),y-140)
 return seen
def loadroom(target):
 im=shot();i,n=header(im)
 for j in range(7):
  if target==i:return im,n
  direction=1 if (target-i)%13<=6 else -1
  x=1147 if direction>0 else 181
  assert dist(im,qref,(x-26,297,52,90))<20
  tap(x,335,.67)
  im=shot();i1,n=header(im)
  assert i1==(i+direction-1)%13+1
  i=i1
 raise ValueError(target)
qref=cv2.imread(str(sd/'room03.png'))
def edit(room,slot):
 im,n=loadroom(room)
 assert n>=slot-1,(n,slot)
 prefix=f'r{room:02}q{slot}'
 before=sd/f'{prefix}_before.png'
 if not before.exists():cv2.imwrite(str(before),im)
 tap(512 if n>=slot else 650,410 if slot==1 else 564,.87)
 im=shot(prefix+'_open')
 if not iseditor(im) and slot>n and header(im)==(room,slot):
  tap(515,405 if slot==1 else 562,.94)
  im=shot(prefix+'_open')
 assert iseditor(im)
 title=word(im,(16,84,340,55))
 assert names[room] in title,title
 return im
def topname(im):
 return word(im,(15,139,280,63),1.55)
def verify_selection(im,nm):
 assert iseditor(im)
 s=topname(im)
 if not s.startswith(nm):
  s=word(im,(12,139,370,61),2.1)
 assert s.startswith(nm) or (len(nm)>=5 and s.startswith(nm[:4])),(nm,s)
 return word(im,(291,149,85,43),1.9)
def setteam(room,slot,opening=True):
 prefix=f'r{room:02}q{slot}'
 team=(A if slot==1 else B)[room].split()
 im=edit(room,slot) if opening else shot()
 assert iseditor(im)
 assert names[room] in word(im,(16,84,340,55))
 if len(team)>1:tap(509,678,.38)
 im=shot()
 assert iseditor(im)
 # restart list sorted by efficiency
 def blue(x):
  a=im[23:52,x-25:x+25].astype(float)
  return np.sum((a[:,:,0]-a[:,:,2])>55)
 if room!=1:
  if blue(709)>12:tap(615,41,.41)
  tap(709,41,.63)
 elif slot==2:
  if not blue(708)>10:tap(701,38,.73)
  im=shot()
  if '魔王' not in listed(im):
   tap(705,39,.69)
 im=shot()
 remaining=team.copy();picked=[]
 for j in range(12):
  seen=listed(im)
  say(prefix,j,' '.join(seen),remaining)
  for nm in team:
   if nm not in remaining or nm not in seen:continue
   x,y=seen[nm]
   assert 421<x<1250
   tap(x,y,.31)
   im=shot(prefix+'_pick'+str(len(picked)+1))
   mood=verify_selection(im,nm)
   say('selected',nm,mood)
   picked.append((nm,mood));remaining.remove(nm)
  if not remaining:break
  if j>=11:break
  if room==1 and slot==2 and j==0:
   assert '魔王' not in remaining
   tap(804,40,.7)
  else:drag(1110,434,638,434,836,1.04)
  im=shot()
 if remaining:raise ValueError(('未找到',remaining))
 say(prefix,'prepared',picked)
 assert iseditor(im) and names[room] in word(im,(16,84,340,55))
 assert foreground(d)==GAME
 tap(1179,676,1.16)
 out=shot(prefix+'_saved')
 i,n=header(out)
 assert i==room and n>=slot

 write_json(sd/(prefix+'.json'),dict(room=room,facility=names[room],slot=slot,picked=picked,at=now()))
 say(prefix,'saved')
