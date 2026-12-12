"""通过 WebUI 的 HTTP API 跑任务（UTF-8 客户端，避免控制台编码问题）。

用法:
  python tools/webui/run_via_api.py 日常_领取礼物 日常_领取任务奖励
  python tools/webui/run_via_api.py --preset daily
  python tools/webui/run_via_api.py --state
"""

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

BASE = "http://127.0.0.1:8765"


def call(path: str, payload: dict | None = None, method: str = "GET"):
    url = BASE + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
    return json.loads(body.decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tasks", nargs="*")
    ap.add_argument("--preset", default=None)
    ap.add_argument("--state", action="store_true")
    ap.add_argument("--no-pre", action="store_true")
    ap.add_argument("--timeout", type=float, default=300)
    args = ap.parse_args()

    if args.state:
        print(json.dumps(call("/api/state"), ensure_ascii=False, indent=2))
        return 0

    tasks = list(args.tasks)
    pre = not args.no_pre
    if args.preset:
        data = call("/api/tasks")
        preset = next((p for p in data["presets"] if p["id"] == args.preset), None)
        if not preset:
            print("没有这个预设：", args.preset)
            return 1
        entries = [t["entry"] for t in data["tasks"] if t["name"] in preset["tasks"]]
        tasks = entries
        pre = preset["pre"]

    if not tasks:
        print("没给任务")
        return 1

    print("提交:", tasks)
    print(call("/api/run", {"tasks": tasks, "pre": pre}))

    t0 = time.time()
    while time.time() - t0 < args.timeout:
        st = call("/api/state")
        print(f"  {st['status']:8} current={st.get('current')}")
        if st["status"] in ("idle", "error"):
            m = st.get("metrics") or {}
            print(f"完成：tp={m.get('tp')} rp={m.get('rp')} coin={m.get('coin')} jewel={m.get('jewel')}")
            return 0 if st["status"] == "idle" else 2
        time.sleep(2)
    print("超时")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
