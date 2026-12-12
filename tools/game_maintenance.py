"""Explicit server-maintenance modal and shared subprocess status."""

from device_config import DeviceConfigError

MAINTENANCE_RC = 20


class GameMaintenance(Exception):
    """Preflight stopped before executing the game task."""


def leave_maintenance(blocks: list[dict], tap) -> bool:
    """Check exact labels in bounded regions of one OCR frame."""
    def hits(labels, lo, hi):
        found = []
        for block in blocks:
            text = ''.join(str(block.get('text') or '').split()).rstrip('。.!！')
            if text not in labels or float(block.get('score') or 0) < .7:
                continue
            if len(box := (block.get('box') or [])) != 4:
                continue
            x, y, w, h = box
            cx, cy = x + w / 2, y + h / 2
            if 220 <= cx <= 500 and lo <= cy <= hi:
                found.append((cx, cy))
        return found

    if not (hits(('維護中', '维护中'), 370, 460)
            and hits(('目前正在進行維護', '目前正在进行维护'), 570, 660)):
        return False
    print('游戏维护中，停止当前操作', flush=True)
    back = hits(('返回標題', '返回标题'), 790, 880)
    if len(back) == 1:
        try:
            tap(*back[0], '维护中 → 返回标题', wait=2)
        except DeviceConfigError:
            raise
        except Exception as exc:
            print(f'返回标题未确认，保留维护现场：{exc}', flush=True)
    return True
