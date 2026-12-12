"""已取证每日登录奖励：同帧语句、标题、快进控件。"""
from pathlib import Path
from hashlib import sha256
import numpy as np
from PIL import Image
ROOT=Path(__file__).resolve().parents[1]
REFERENCE="_research/feature-evidence/live395/request/tour-recovery-navigation/3f5d31e1c144b7026c64300d85af3d5525c751bb9410736e49675ee133cc713c/frame-38fc00ebe77d44a19b84901142415e9b.png"
DIGEST="f173b96661e97c0ea5d67fd585cd6ea6742c85d9503e89ae838f621b25cae160"
ANCHOR="這就是今天的登入獎勵了"

def read_daily_login_control(frame,ocr):
    proof=ocr(frame,(80,748,360,65),scale=3)
    if not any(b.get("text","").replace(" ","")==ANCHOR and b.get("score",0)>=.9 for b in proof):
        return None
    ref=ROOT/REFERENCE
    if sha256(ref.read_bytes()).hexdigest()!=DIGEST:return None
    with Image.open(frame) as current,Image.open(ref) as original:
        if current.size!=(720,1280) or current.mode!="RGB":return None
        for roi in ((195,58,530,169),(624,1141,689,1189)):
            a=np.asarray(current.crop(roi),dtype=float)
            b=np.asarray(original.crop(roi),dtype=float)
            error=float(np.abs(a-b).mean())
            a=a-a.mean();b=b-b.mean()
            denom=np.linalg.norm(a)*np.linalg.norm(b)
            score=float((a*b).sum()/denom) if denom else 0
            if score<.96 or error>8:return None
    return (655,1165)
