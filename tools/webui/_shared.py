"""定位「承载进程级状态的那个 server 模块」。

切成多文件后，凡是被改写的全局（``STATE`` / ``emit`` / ``SCHED`` / ``ENGINE`` 等）
都必须**在调用那一刻**从 server 模块上取，不能 import 期按值拷走：
测试用 ``patch.object(server, "STATE")``、``patch.object(server, "emit")`` 替换它们，
``main()`` 也是绑定端口确定后才给 ``SCHED`` 赋值，按值拷贝会拿到旧的。

同一个文件两种身份（``python tools/webui/server.py`` 运行时是 ``__main__``，
被测试/嵌入导入时是 ``webui.server`` / ``tools.webui.server``）都必须认，所以这里按
文件路径比对，而不是认死模块名；也只有拿不到时才自己导入一次。

**解析必须等到用的时候（``srv()``）**：包内模块用相对 import 后，同一份代码有
``webui.*`` 与 ``tools.webui.*`` 两种入口，谁先被导入是不定的；在 import 期就把
``SRV`` 定死，会解析到另一个入口的那份 server（另一个 ``STATE``、另一个 ``ENGINE``）。
``SRV`` 因此是个惰性替身：``_s = _shared.SRV`` 照旧在 import 期拷走，属性仍在调用的
那一刻才解析。
"""

import importlib
import sys
from pathlib import Path

#: 本模块所在包（``webui`` 或 ``tools.webui``）：server 必须从同一个包里找。
_PKG = (__package__ or "webui")

_HERE = Path(__file__).resolve().parent
_SERVER = _HERE / "server.py"

_SRV = None


def _is_server(module) -> bool:
    try:
        return Path(module.__file__).resolve() == _SERVER
    except (AttributeError, OSError, TypeError):
        return False


def resolve():
    """返回正在运行的 server 模块对象（同一份，不是副本）。"""
    main = sys.modules.get("__main__")
    if main is not None and _is_server(main):
        return main
    for name in (f"{_PKG}.server", "webui.server", "tools.webui.server"):
        found = sys.modules.get(name)
        if found is not None:
            return found
    return importlib.import_module(f"{_PKG}.server")


def srv():
    """惰性解析并缓存：首次真正要用时才找 server，之后固定同一份。"""
    global _SRV
    if _SRV is None:
        _SRV = resolve()
    return _SRV


class _LazyServer:
    """``SRV`` 的替身：懒到属性访问那一刻，别名拷贝也不会指向另一份模块。"""

    __slots__ = ()

    def __getattr__(self, name):
        return getattr(srv(), name)

    def __repr__(self) -> str:                     # 只为排错好读
        try:
            return f"<lazy server {srv().__name__}>"
        except Exception:                          # noqa: BLE001 —— 排错路径不许再抛
            return "<lazy server unresolved>"


#: 模块级名保持 ``SRV``：现存的 ``_s = _shared.SRV`` 全部照旧，且从 import 期起就惰性。
SRV = _LazyServer()
