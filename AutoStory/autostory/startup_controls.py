"""Select only the two evidenced startup controls, never account/QR entries."""
import math


def client_update_button(image, texts):
    """Official client only. Confirm both the specific dialog and its checkmark."""
    import cv2
    import numpy as np
    if not isinstance(image, np.ndarray) or image.shape != (720, 1280, 3):
        return None
    def label(value, y):
        return _unique(texts, value, (600, y - 10, 680, y + 10))
    if label('当前客户端版本已过时，即将更新客户端版本', 333):
        action = '更新客户端'
    elif label('下载完毕，请前往安装', 333):
        action = '前往系统安装器'
    elif (label('资源载入异常，请重试', 309) and
          (label('错误号：2206', 356) or label('错误号:2206', 356))):
        action = '重试资源下载'
    elif (label('更新下载失败，请检查网络连接后确认重试', 309) and
          any(label('错误号' + sep + code, 356)
              for code in ('206', '207') for sep in ('：', ':'))):
        action = '重试资源下载'
    else:
        return None
    # Check the shape including the dark tick cut out of the white disc.
    roi = cv2.cvtColor(image[460:522, 580:700], cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(roi, 192, 255, cv2.THRESH_BINARY)[1]
    expected = np.zeros_like(mask)
    cv2.circle(expected, (60, 31), 19, 255, -1)
    cv2.polylines(expected, [np.int32([[50,31],[56,37],[70,23]])], False, 0, 4)
    union = np.count_nonzero(mask | expected)
    score = np.count_nonzero(mask & expected) / union
    if score >= .90:
        return dict(text=action, x=640, y=491, score=float(score))


def _unique(texts,label,bounds):
    left,top,right,bottom=bounds
    rows=[]
    for row in texts:
        if str(row.get('text','')).replace(' ','').upper()!=label:continue
        values=[row.get(key) for key in ('score','x','y')]
        if not all(isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) for value in values):continue
        score,x,y=values
        if .9<=score<=1 and left<x<right and top<y<bottom:rows.append(row)
    return rows[0] if len(rows)==1 else None


def resource_header(texts):
    clear=_unique(texts,'清除缓存',(15,10,160,75))
    network=_unique(texts,'网络检测',(165,10,330,75))
    versions=[row for row in texts if str(row.get('text','')).upper().startswith('VER')
              and isinstance(row.get('score'),(int,float)) and .8<=row['score']<=1
              and isinstance(row.get('x'),(int,float)) and 15<row['x']<300
              and isinstance(row.get('y'),(int,float)) and 60<row['y']<100]
    return bool(clear and network and len(versions)==1)


def start_button(image,texts,vision):
    """Caller must first classify the exact foreground as login_start.

    A second fresh call immediately before tapping is mandatory. Resource
    START uses both three page anchors and the high-confidence local template;
    the cached-account title uses exact brand and wake-up OCR coordinates.
    """
    wake=_unique(texts,'开始唤醒',(520,440,760,550))
    brand=_unique(texts,'ARKNIGHTS',(430,320,850,460))
    if wake and brand:return {key:wake[key] for key in ('text','score','x','y')}
    if not resource_header(texts):return None
    match=vision.match(image,'GameStart',roi=(550,600,200,120),threshold=.94)
    if match and match.get('score',0)>=.94 and 575<match.get('x',0)<705 and 640<match.get('y',0)<710:
        return dict(text='资源页开始',**match)
    return None
