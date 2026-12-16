"""Read-only HP observations on AutoStory's normalized 1280x720 game frames."""
from __future__ import annotations


def capture(folder, index, frame, timestamp):
    """Keep only the battle HUD strip. OCR runs after the task has stopped."""
    import cv2
    if frame.shape[:2] != (720, 1280):
        return
    path = folder / "hud" / str(index)
    path.mkdir(parents=True, exist_ok=True)
    cv2.imencode(".png", frame[:60, 640:800])[1].tofile(str(path / f"{timestamp}.png"))


def read_hp(strip, icon, ocr):
    import cv2
    import numpy as np
    if strip.shape[:2] != (60, 160):
        return None
    score, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(strip, icon, cv2.TM_CCOEFF_NORMED))[1::2]
    if score < .92 or abs(x - 41) > 4 or abs(y - 13) > 4:
        return None
    crop = strip[11:49, 87:140]
    # White digits turn red during a leak. Require the original and the mask to agree.
    white = crop.min(axis=2)
    red = crop[:, :, 2] * (crop[:, :, 1] < 175)
    mask = 255 - (np.maximum(white, red) > 145).astype(np.uint8) * 255
    readings = []
    for image in (crop, mask):
        data, _ = ocr(cv2.resize(image, None, fx=3, fy=3), use_det=False, use_cls=False)
        if not data:
            return None
        value, confidence = data[0]
        value = value.strip()
        if not (value.isascii() and value.isdecimal() and 1 <= len(value) <= 2 and confidence >= .65):
            return None
        readings.append((int(value), confidence))
    if readings[0][0] == readings[1][0] and max(v[1] for v in readings) >= .92:
        return readings[0][0]
    return None


def assess(values):
    """Observed drop only. Missing frames, increases or isolated initial values are inconclusive."""
    valid = [v for v in values if v is not None]
    if (len(valid) < 3 or valid[0] != valid[1]
            or any(a < b for a, b in zip(valid, valid[1:]))):
        return {}
    loss = valid[0] - valid[-1]
    return dict(hp_start=valid[0], hp_last=valid[-1], hp_drop=loss,
                costly=loss >= 4 and loss * 2 >= valid[0])


def annotate(folder, maa, battles):
    import cv2
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR
    path = maa / "resource/template/Battle/BattleFlag/BattleHpFlag.png"
    icon = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    ocr = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
    for i, battle in enumerate(battles):
        frames = sorted((folder / "hud" / str(i)).glob("*.png"))
        values = []
        for file in frames:
            strip = cv2.imdecode(np.fromfile(file, dtype=np.uint8), cv2.IMREAD_COLOR)
            if strip is not None:
                values.append(read_hp(strip, icon, ocr))
        battle["hp_samples"] = values
        battle.update(assess(values))
