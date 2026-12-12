"""L10 网页登记用的实时设备来源：不依赖 Engine 子任务的父许可环境。

为什么需要这一层
----------------
``daily_device_source.read_device_source`` 是 Engine **子进程** 的读取器：它要求
``MAAUMA_LOADING_ADDRESS/URL/KEY/PARENT_RECOVERY`` 四项父任务加载许可环境。
``server.Engine._loading_env`` 只把这份环境附在子进程的 ``env`` 副本上，控制台进程
自己的 ``os.environ`` 永远拿不到；浏览器登记跑在控制台的 HTTP 线程里，所以默认读取器
必然在环境门禁处拒绝，与当天原目录是否可信无关。

本层只用控制台自己已经核过的三件事
----------------------------------
* 既有配置（``MAA_DEVICE_CONFIG`` → ``device.load_runtime_config``）里的实例号；
* 父 Engine 真正截图成功后才写下的控制器绑定
  ``ctrl._maauma_bound_source = (instance, address)``（见 ``device.make_controller``）；
* 与 Engine 相同的 ``DeviceLease``（非阻塞）和既有前台核验方式。

它不读 HTTP 请求里的任何地址或路径，不新增设备配置项，不调用
``task_input_gate.wait_ready``，也不把任何结果当作设备输入许可。登记只把已核目录
绑定成待派发请求；真正的输入仍由 Engine 子任务在父许可 + 租约 + 游戏前台复查后执行。

锁序
----
``__call__`` 必须廉价：只读配置与父控制器绑定，零设备、零等待、零写入，因此可以安全地
在 ``CatalogProvider.commit_scope`` 持着调度全局锁与账本写事务时再次调用。

实时核验 ``verify`` 每次 HTTP 登记只做一次，且只在登记进入提供者之前：

* Engine 已持租约 → 直接复用它**正在核**的加载监视器（同一地址、无错误、游戏在前台），
  零设备、零租约、零等待；
* Engine 空闲 → 非阻塞取同一把 ``DeviceLease`` 再核实例地址与游戏前台，失败即放租约。

所以永远不会出现「持调度锁再去取租约」——Engine 是「先租约、后调度锁」，
若 ``source()`` 在提交阶段取租约就是 ABBA（阻塞则死锁，非阻塞则把登记全判忙）。

失败边界
--------
``verify`` 只抛 ``NeedsReview``（``ValueError`` 子类）：两台管理器查询、家组件、
前台判定全部落在同一个 `except` 边界内，第二次地址查询不再例外。任何查询超时、
非零退出或前台不符都收敛成待核，租约只在 `finally` 归还一次。
"""
import subprocess

from daily_race_plan import NeedsReview
from device import PKG, load_runtime_config, resolve_mumu_address
from device_lease import DeviceBusy, DeviceLease
from nav_lib import foreground_state_for_home, resolve_home_component


class HttpDeviceSource:
    """控制台侧已确认的设备来源；``__call__`` 廉价，``verify`` 每次登记一次。"""

    def __init__(self, engine, *, lease_factory=None):
        self.engine = engine
        self.lease_factory = lease_factory or DeviceLease

    def _bound(self):
        """父 Engine 启动时截图成功后才存在的绑定；绝不从请求或配置猜地址。"""
        controller = getattr(self.engine, "ctrl", None)
        bound = getattr(controller, "_maauma_bound_source", None)
        if (type(bound) is not tuple or len(bound) != 2 or bound[0] != 1
                or type(bound[1]) is not str or not bound[1].strip()):
            raise NeedsReview("父控制器尚未绑定已核设备来源")
        return bound[1]

    def __call__(self):
        """返回当前服务端设备来源；零设备、零等待、零写入。"""
        config = load_runtime_config()
        if config.instance_index != 1:
            raise NeedsReview("本地配置实例号不是原目录实例")
        address = self._bound()
        if config.adb_address is not None and config.adb_address != address:
            raise NeedsReview("本地配置地址与父控制器绑定不同")
        return dict(instance=1, package=PKG, address=address)

    def verify(self):
        """登记前做一次有界实时核验，绝不持任何调度锁或账本事务。"""
        value = self()
        address = value["address"]
        lease = getattr(self.engine, "_device_lease", None)
        if lease is not None and getattr(lease, "_file", None) is not None:
            # Engine 已持租约：只复用它正在核的前台，绝不再取第二把租约，
            # 也不等待——否则会与 Engine worker 的「持租约→取调度锁」交叉。
            monitor = getattr(self.engine, "_loading_monitor", None)
            snapshot = monitor.snapshot() if monitor is not None else None
            if (monitor is None or getattr(monitor, "_address", None) != address
                    or type(snapshot) is not dict or snapshot.get("error") is not None
                    or snapshot.get("game_ready") is not True):
                raise NeedsReview("父任务已占用设备，既有监控未核同一游戏前台")
            return value
        held = self.lease_factory()
        try:
            held.acquire()
        except DeviceBusy as exc:
            raise NeedsReview("设备正被其他任务占用，暂不登记") from exc
        try:
            # 前台判定与两次地址查询共用同一个异常边界。第二次查询原先在边界之外，
            # MuMu 管理器若在两次查询之间退出或超时，租约会被归还，但异常会穿出
            # ``verify``：HTTP 路由只把 ValueError 收敛成待核，于是登记落到通用异常
            # 响应（ok=false、无 phase），既误导界面也无法按待核复跑。R9 把第二次
            # 查询移进边界，任何查询/前台失败都只产出 NeedsReview。
            try:
                if resolve_mumu_address() != address:
                    raise NeedsReview("实时实例地址与父控制器绑定不同")
                home = resolve_home_component(address=address)
                foreground = foreground_state_for_home(home, address=address)
                if type(foreground) is not dict or foreground.get("kind") != "game":
                    raise NeedsReview("设备前台不是目标游戏包")
                if resolve_mumu_address() != address:
                    raise NeedsReview("核验期间实例地址变化")
            except NeedsReview:
                raise
            except (OSError, RuntimeError, ValueError, TypeError, KeyError,
                    AttributeError, subprocess.SubprocessError) as exc:
                raise NeedsReview("实时设备来源无法核实，暂不登记") from exc
        finally:
            # 无论哪一步失败，租约都只归还这一把（get-acquire-release 各一次）。
            held.release()
        return value


def install(engine):
    """控制台启动时构造一次；装载阶段不读设备。"""
    return HttpDeviceSource(engine)
