"""MaaUma Agent —— 自定义识别 / 动作。

启动方式由 interface.json 的 agent 字段决定：
    "agent": {"child_exec": "python", "child_args": ["../agent/main.py"]}
MaaPiCli / 通用 UI 启动时会把连接 identifier 作为第一个参数传进来。

当前注册了两个组件：

1) 自定义识别 `资源可用`
   pipeline 里给它框一个数字区域（如右上角 RP "3/5"），当前值 >= min 才命中。
   用途：竞技场连刷时当闸门，RP 为 0 就让流程自然失败退出，绝不乱点。

       "竞技场_检查RP": {
           "recognition": "Custom",
           "custom_recognition": "资源可用",
           "custom_recognition_param": "{\"min\": 1, \"max\": 5}",
           "roi": [430, 25, 130, 45]
       }

2) 自定义动作 `记录资源`
   OCR 顶部资源栏（RP / TP / 宝石）并追加一行到 logs/resources.jsonl。
   用途：跑完日常/竞技场后汇总，判断今天还能做什么。

       "日常_记录资源": {"action": "Custom", "custom_action": "记录资源"}
"""

import json
import re
import sys
import threading
import time
from pathlib import Path

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from maa.pipeline import JOCR, JRecognitionType

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"

# 顶部资源栏区域（720x1280 实测）
# 注意：不能把倒计时框进来——OCR 会把「還剩05:18」和「26/100」粘成 "量利05:1826/100"，
# 数字连在一起无法用正则拆分，所以只框「当前/上限」这一小块。
ROI_TP = (268, 22, 100, 58)       # TP 的 26/100
ROI_RP = (508, 22, 95, 58)        # RP 的 3/5
ROI_CURRENCY = (190, 75, 480, 45)  # 金币 / 宝石

_NUM = re.compile(r"(\d+)\s*/\s*(\d+)")
# 倒计时会和 18/100 粘成一个文字块（OCR 实测："量利05:1826/100"、"還剩1:00:193/5"），
# 所以先把「数字:数字[:数字]」整体剔掉，再做 当前/上限 匹配
_TIMER = re.compile(r"\d+(?:[:：]\d+){1,2}")


def _clean(text: str) -> str:
    return _TIMER.sub("", text.replace(" ", ""))


def _ocr(context, image, roi=(0, 0, 0, 0)) -> list[dict]:
    """对给定图像做 OCR，返回 [{text, box, score}]。

    必须走 context.run_recognition —— 在识别/动作回调里直接调
    context.tasker.post_recognition 会阻塞到节点超时（实测卡 90 秒）。
    `Agent_OCR` 是 pipeline/agent_ocr.json 里的探针节点，靠 override 传 roi。
    """
    override = {"Agent_OCR": {"recognition": "OCR", "roi": list(roi), "action": "DoNothing"}}
    detail = context.run_recognition("Agent_OCR", image, override)
    if detail is None:
        return []
    return (detail.raw_detail or {}).get("all", []) or []


def _param_dict(raw) -> dict:
    """把 custom_*_param 解成 dict。

    MaaFW 传进来的可能已经是 dict、也可能是 JSON 字符串，even 双重编码的字符串
    （pipeline 里写成字符串时会再被序列化一次），所以循环解码直到拿到 dict。
    """
    val = raw
    for _ in range(3):
        if not isinstance(val, str):
            break
        try:
            val = json.loads(val)
        except (json.JSONDecodeError, TypeError):
            return {}
    return val if isinstance(val, dict) else {}


@AgentServer.custom_recognition("资源可用")
class ResourceAvailable(CustomRecognition):
    """数字资源闸门：ROI 内出现 "当前/上限" 且当前值在 [min, max] 区间内才命中。

    重要：MaaFW 把 analyze 抛异常当作「已识别」，异常=命中=放行消耗型操作，
    所以这里必须 fail closed —— 任何异常都返回 None（未命中）。
    """

    def analyze(self, context, argv):
        try:
            return self._analyze(context, argv)
        except Exception as exc:  # noqa: BLE001
            print(f"[资源可用] 异常，按未命中处理：{exc!r}")
            return None

    def _analyze(self, context, argv):
        roi = (argv.roi.x, argv.roi.y, argv.roi.w, argv.roi.h) if argv.roi else (0, 0, 0, 0)
        param = _param_dict(argv.custom_recognition_param)
        lo = int(param.get("min", 1))
        hi = int(param.get("max", 10 ** 9))

        for item in _ocr(context, argv.image, roi):
            m = _NUM.search(_clean(item["text"]))
            if not m:
                continue
            cur = int(m.group(1))
            if lo <= cur <= hi:
                x, y, w, h = item["box"]
                print(f"[资源可用] 命中 {cur}/{m.group(2)} @ {item['text']!r}")
                return self.AnalyzeResult(box=(x, y, w, h), detail={"current": cur, "text": item["text"]})
        print("[资源可用] 未命中（资源不足或区域内无数字）")
        return None


@AgentServer.custom_action("记录资源")
class LogResources(CustomAction):
    """把顶部 RP / TP / 宝石记录到 logs/resources.jsonl。"""

    def run(self, context, argv):
        context.tasker.controller.post_screencap().wait()
        image = context.tasker.controller.cached_image
        row: dict[str, object] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "node": argv.node_name}

        # TP / RP 分别在顶部左右两块，各自 OCR 取 "当前/上限"
        for key, roi in (("tp", ROI_TP), ("rp", ROI_RP)):
            for item in _ocr(context, image, roi):
                m = _NUM.search(_clean(item["text"]))
                if m:
                    row[key] = f"{m.group(1)}/{m.group(2)}"
                    break

        # 金币 / 宝石
        nums = [i["text"].replace(" ", "") for i in _ocr(context, image, ROI_CURRENCY)]
        moneys = [n for n in nums if re.fullmatch(r"\d{1,3}(,\d{3})+", n)]
        for key, val in zip(("coin", "jewel"), moneys):
            row[key] = val

        LOGS.mkdir(parents=True, exist_ok=True)
        with (LOGS / "resources.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"[记录资源] {row}")
        return True


def _watch_parent() -> None:
    """父进程（WebUI 服务）死掉后自动退出，避免留下一堆孤儿 agent 进程。

    taskkill /F 杀不掉 Python 的清理逻辑，所以必须自己盯着父进程。
    """
    import ctypes
    import os

    ppid = os.getppid()
    if ppid <= 0:
        return
    kernel32 = ctypes.windll.kernel32
    SYNCHRONIZE = 0x00100000
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, ppid)
    if not handle:
        return
    # 等父进程退出（无限等待），返回后自杀
    kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
    os._exit(0)


def main() -> int:
    identifier = sys.argv[1] if len(sys.argv) > 1 else ""
    if not AgentServer.start_up(identifier):
        print("agent 启动失败：identifier 无效或 MaaFW 未就绪", file=sys.stderr)
        return 1
    print(f"agent 已连接（identifier={identifier!r}），等待任务…")
    threading.Thread(target=_watch_parent, daemon=True).start()
    AgentServer.join()
    AgentServer.shut_down()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
