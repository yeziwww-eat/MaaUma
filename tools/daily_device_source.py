"""每日新执行的实时设备来源；只读查询，不读取历史取证作为当前身份。"""
import os
import subprocess
import time

try:
    from .daily_race_plan import NeedsReview
except ImportError:
    from daily_race_plan import NeedsReview

ADDRESS_ENV = "MAAUMA_LOADING_ADDRESS"


class DailyDeviceNavigation:
    """Keep the daily CLI's ADB gestures bound to its parent Engine's device."""

    def __init__(self, nav):
        self._nav = nav

    def __getattr__(self, name):
        return getattr(self._nav, name)

    def swipe(self, x1, y1, x2, y2, ms=400):
        try:
            from . import device
            from .task_input_gate import wait_ready
        except ImportError:
            import device
            from task_input_gate import wait_ready

        bound = os.environ.get(ADDRESS_ENV)
        if not bound or not os.environ.get("MAAUMA_LOADING_URL"):
            raise NeedsReview("每日滚动缺少父任务绑定地址或加载许可")
        wait_ready()
        try:
            config = device.load_runtime_config()
            address = device.resolve_mumu_address(config=config)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise NeedsReview("每日滚动无法核实原设备配置或地址") from exc
        if address != bound:
            raise NeedsReview("每日滚动地址与父任务绑定不同")
        try:
            subprocess.run([str(config.adb_executable), "-s", address, "shell", "input", "swipe",
                            str(x1), str(y1), str(x2), str(y2), str(ms)],
                           capture_output=True, timeout=20, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise NeedsReview("每日滚动回执未知，保留原导航意图") from exc
        time.sleep(0.9)


def read_device_source():
    """父Engine持DeviceLease；绑定地址由父monitor生成，不从请求JSON取得。"""
    bound = os.environ.get(ADDRESS_ENV)
    if (type(bound) is not str or not bound.strip()
            or not os.environ.get("MAAUMA_LOADING_URL")
            or not os.environ.get("MAAUMA_LOADING_KEY")
            or os.environ.get("MAAUMA_LOADING_PARENT_RECOVERY") != "1"):
        raise NeedsReview("每日新执行缺少父任务监控绑定地址或加载许可")
    try:
        from . import device, nav_lib
        from .task_input_gate import wait_ready
    except ImportError:
        import device, nav_lib
        from task_input_gate import wait_ready
    # 加载取消/超时保留原异常给父恢复，不能误包装成普通来源缺失。
    wait_ready()
    try:
        # resolve_mumu_address唯一查询MuMu实例1，不接受请求自报实例号。
        address = device.resolve_mumu_address()
        if address != bound:
            raise NeedsReview("当前实例地址与父任务监控绑定不同，不输入")
        home = nav_lib.resolve_home_component(address=bound)
        foreground = nav_lib.foreground_state_for_home(home, address=bound)
        component = foreground.get("component")
        if (foreground.get("kind") != "game" or type(component) is not str
                or "/" not in component or component.split("/",1)[0] != device.PKG):
            raise NeedsReview("父绑定设备的前台不是目标游戏包")
        if device.resolve_mumu_address() != bound:
            raise NeedsReview("核验期间实例地址发生变化，不输入")
        return dict(instance=1,package=component.split("/",1)[0],address=bound)
    except NeedsReview:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise NeedsReview("实时设备来源无法核实，不输入") from exc


def require_catalog_source(catalog, read_current):
    """read_current是受信代码注入接口，不能由配置中的布尔值替代。"""
    expected = catalog.get("source")
    if (type(expected) is not dict or type(expected.get("instance")) is not int
            or expected["instance"] < 0 or type(expected.get("package")) is not str
            or not expected["package"]):
        raise NeedsReview("每日目录缺少可匹配的设备来源")
    if not callable(read_current):
        raise NeedsReview("缺少实时设备来源读取器")
    actual = read_current()
    if (type(actual) is not dict or type(actual.get("instance")) is not int
            or type(actual.get("package")) is not str
            or type(actual.get("address")) is not str or not actual["address"].strip()
            or (actual["instance"],actual["package"]) != (expected["instance"],expected["package"])):
        raise NeedsReview("每日目录与当前设备实例或游戏包不符")
    # historical_account_verified不代表当前设备核验，更不构成永久禁用条件。
    return {key:actual[key] for key in ("instance","package","address")}
