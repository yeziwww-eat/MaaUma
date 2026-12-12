"""状态根上的请求选择与核对壳；账本文件名、账本构造、选取与核对函数收在 RouteSpec。

三个家族（剧情、巡演、商店）只差这三件事，壳因此各剩一行；异常类型与文案仍由各家族的
select/verify 自己决定，本模块不包装也不改写错误。
"""
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RouteSpec:
    """家族路由绑定：账本文件名（相对状态根）、账本构造函数、该家族的选取与核对函数。"""

    ledger_file: str
    store: type
    select: Callable
    verify: Callable

    def ledger(self, root):
        """按约定在状态根下取账本；调用处不再自己拼文件名。"""
        return self.store(Path(root) / self.ledger_file)


def select_state_request(spec, root):
    return spec.select(spec.ledger(root))


def verify_state_request(spec, root, request):
    return spec.verify(spec.ledger(root), request)
