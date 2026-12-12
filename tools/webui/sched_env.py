"""跨模块运行期上下文。

被拆出去的模块不在自己的命名空间里拷贝 ROOT / WEB_DIR / CFG_FILE / _now 等可以被
打桩的名字，而是通过这里转一次：scheduler.py 导入时 `bind()` 自己，模块调用时现场
解析，于是 `patch.object(scheduler, "CFG_FILE")`、`attach(stack, scheduler, "ROOT")`
依旧生效。
"""
from __future__ import annotations

from collections import namedtuple

_M = None

Paths = namedtuple("Paths", "root web cfg")


def bind(mod) -> None:
    global _M
    _M = mod


def paths() -> Paths:
    return Paths(_M.ROOT, _M.WEB_DIR, _M.CFG_FILE)


def now():
    return _M._now()


def validate_daily_selection(*a, **kw):
    return _M.validate_daily_selection(*a, **kw)


def is_unverified_feature(*a, **kw):
    return _M.is_unverified_feature(*a, **kw)
