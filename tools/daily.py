"""日常收菜一键：回主页 → 领取礼物 → 领取任务奖励 →（可选）记录资源。

用法:
  python tools/daily.py            # 只清礼物/任务（零消耗）
  python tools/daily.py --agent    # 额外记录资源到 logs/resources.jsonl

设计：全部走 pipeline JSON（daily.json / home.json），本脚本只负责编排与汇总，
不实现任何识别逻辑——这样规则改动只改 JSON。
"""

import argparse
import time

from device import add_device_arguments, config_from_args
from device_config import DeviceConfigError
from run_task import build, start_agent

TASKS = [
    ("回到主页面", "回主页"),
    ("日常_领取礼物", "领取礼物"),
    ("日常_领取任务奖励", "领取任务奖励"),
    ("回到主页面", "回主页"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", action="store_true", help="拉起 Agent（用到自定义动作时需要）")
    add_device_arguments(ap)
    args = ap.parse_args()

    try:
        ctrl, tasker, res = build(config=config_from_args(args))
    except DeviceConfigError as exc:
        ap.error(str(exc))
    agent = None
    if args.agent:
        _, proc = start_agent(res)
        agent = proc

    t0 = time.perf_counter()
    failed = []
    for entry, label in TASKS:
        t = time.perf_counter()
        job = tasker.post_task(entry)
        job.wait()
        td = job.get()
        ok = td is not None and bool(td.nodes)
        mark = "✅" if ok else "❌"
        print(f"{mark} {label:<10} {time.perf_counter() - t:5.1f}s  节点 {len(td.nodes) if td else 0}")
        if not ok:
            failed.append(label)

    if args.agent:
        job = tasker.post_task("日常_记录资源")
        job.wait()
        print("📝 资源已记录 logs/resources.jsonl")

    print(f"\n总计 {time.perf_counter() - t0:.1f}s；失败项：{failed or '无'}")
    if agent is not None:
        agent.terminate()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
