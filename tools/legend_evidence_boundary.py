"""原证据复核边界：同一同步调用树内，同一份原证据只按原字节核对一次。

边界只减少「同一份目录证据在一道提交前的纯 OCR 调用前后被反复整份哈希」的
次数，不替代任何活条件检查：父许可、设置、账本、未决、来源、意图、绑定、
日志、锚点、即时帧仍由各层逐次如实复核。

不保存 size/mtime，也不跨边界保留：退出最外层边界后记录即清空，下一次复核
重新读取当前原字节，所以同大小、同时间戳的内容改写不会因缓存而漏检。
"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


@contextmanager
def scope(boundary):
    """在给定边界内执行；boundary 为 None 时保持原来的逐次全量复核。"""
    if boundary is None:
        yield
        return
    with boundary.scope():
        yield


class EvidenceBoundary:
    """一次显式提交边界内的原字节复核记录。

    `always` 中的路径（原请求、原采集日志等可改写凭据）不参与去重，每次要求
    复核都重新读取。
    """

    def __init__(self, always=()):
        self._always = frozenset(str(path) for path in always)
        self._depth = 0
        self._verified = set()

    @contextmanager
    def scope(self):
        self._depth += 1
        try:
            yield self
        finally:
            self._depth -= 1
            if not self._depth:
                self._verified.clear()

    def verify(self, items):
        """按当前原字节核对 {路径: sha256}；任一缺失、不可读或不同即 False。"""
        active = self._depth > 0
        for path, expected in items.items():
            path = str(path)
            if active and path not in self._always and (path, expected) in self._verified:
                continue
            try:
                raw = Path(path).read_bytes()
            except OSError:
                return False
            if sha256(raw).hexdigest() != expected:
                return False
            if active:
                self._verified.add((path, expected))
        return True


def strict(items):
    """提交点专用：不参与任何边界去重，恒按当前原字节整份核对一次。

    用一个全新的、深度为 0 的边界去核，所以既不会命中已有记录，也不会留下记录。
    用于「复核等待后 / 意图落盘前 / 原生输入前」这三处必须整份重读的位置。
    """
    return EvidenceBoundary().verify(items)
