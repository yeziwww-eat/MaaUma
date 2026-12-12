"""通知推送：Webhook 与 SMTP 邮件，失败只记 warn 日志。"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_WEB_DIR = str(_Path(__file__).resolve().parent)
if _WEB_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_DIR)

import json, smtplib
import urllib.parse
from email.header import Header
from email.mime.text import MIMEText
from sched_timeline import _num
from shop_ledger import ShopLedgerError
from shop_request_api import save_shop_notification
from story_queue import StoryQueueError, enqueue_notification

def notify_providers(scheduler, paths) -> list[dict]:
    nt = scheduler.settings["notify"]
    em = nt.get("email") or {}
    return [
        {"id": "webhook", "label": "Webhook（自定义 HTTP 推送）",
         "enabled": bool(nt.get("webhook_url"))},
        {"id": "email", "label": "邮件（SMTP）",
         "enabled": bool(em.get("enabled"))},
    ]

def _notify_webhook(scheduler, paths, url: str, title: str, content: str) -> tuple[bool, str]:
    try:
        scheme = urllib.parse.urlparse(url).scheme.lower()
    except Exception:
        scheme = ""
    if scheme not in ("http", "https"):
        return False, f"webhook_url 不是 http(s) 地址：{url!r}"
    payload = json.dumps({"title": title, "content": content},
                         ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=payload, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            code = getattr(resp, "status", 200)
            resp.read(2000)
        if 200 <= int(code) < 300:
            return True, f"HTTP {code}"
        return False, f"HTTP {code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"

def _notify_email(scheduler, paths, em: dict, title: str, content: str) -> tuple[bool, str]:
    host = (em.get("smtp_host") or "").strip()
    to = (em.get("to") or "").strip()
    if not host:
        return False, "smtp_host 未填写"
    if not to:
        return False, "收件人 to 未填写"
    port = int(_num(em.get("smtp_port")) or 465)
    use_ssl = bool(em.get("ssl", True))
    user = (em.get("user") or "").strip()
    pwd = em.get("password") or ""
    from_addr = user or "noreply@localhost"
    recipients = [x.strip() for x in to.split(",") if x.strip()]
    try:
        msg = MIMEText(content, "plain", "utf-8")
        msg["Subject"] = Header(title, "utf-8").encode()
        msg["From"] = from_addr
        msg["To"] = ", ".join(recipients)
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.starttls()
        try:
            if user:
                server.login(user, pwd)
            server.sendmail(from_addr, recipients, msg.as_string())
        finally:
            try:
                server.quit()
            except Exception:
                pass
        return True, f"已发送到 {', '.join(recipients)}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"

def notify(scheduler, paths, title: str, content: str, force: bool = False) -> dict:
    """按设置推送通知。异常只记 warn 日志，绝不抛出。"""
    nt = scheduler.settings.get("notify") or {}
    if not force and not nt.get("enabled"):
        scheduler._log("通知总开关未开启，跳过推送", "warn")
        return {"ok": False, "detail": "通知总开关未开启", "channels": []}
    channels: list[dict] = []
    try:
        url = (nt.get("webhook_url") or "").strip()
        if url:
            ok, detail = scheduler._notify_webhook(url, title, content)
            channels.append({"id": "webhook", "ok": ok, "detail": detail})
        em = nt.get("email") or {}
        if em.get("enabled"):
            ok, detail = scheduler._notify_email(em, title, content)
            channels.append({"id": "email", "ok": ok, "detail": detail})
    except Exception as exc:      # 双保险：任何意外都不能影响调度
        scheduler._log(f"通知异常：{exc}", "warn")
    if not channels:
        detail = "未配置推送渠道（webhook 为空、邮件未启用）"
        scheduler._log(f"通知未发送：{detail}", "warn")
        return {"ok": False, "detail": detail, "channels": []}
    for c in channels:
        if c["ok"]:
            scheduler._log(f"📮 通知已推送（{c['id']}）：{title}")
        else:
            scheduler._log(f"⚠️ 通知推送失败（{c['id']}）：{c['detail']}", "warn")
    ok = any(c["ok"] for c in channels)
    detail = "；".join(
        f"{c['id']}：{'成功' if c['ok'] else c['detail']}" for c in channels
    )
    return {"ok": ok, "detail": detail, "channels": channels}

def notify_test(scheduler, paths) -> dict:
    """发一条测试推送；不管总开关，只要配了渠道就真实尝试。"""
    nt = scheduler.settings.get("notify") or {}
    channels: list[dict] = []
    url = (nt.get("webhook_url") or "").strip()
    if url:
        ok, detail = scheduler._notify_webhook(url, "MaaUma 测试推送",
                                          "这是一条来自赛马娘助手 WebUI 的测试通知。")
        channels.append({"id": "webhook", "ok": ok, "detail": detail})
    em = nt.get("email") or {}
    if em.get("enabled"):
        ok, detail = scheduler._notify_email(em, "MaaUma 测试推送",
                                        "这是一条来自赛马娘助手 WebUI 的测试通知。")
        channels.append({"id": "email", "ok": ok, "detail": detail})
    if not channels:
        detail = "未配置推送渠道：webhook_url 为空，邮件未启用"
        scheduler._log(f"通知测试失败：{detail}", "warn")
        return {"ok": False, "detail": detail, "channels": [],
                "enabled": bool(nt.get("enabled"))}
    for c in channels:
        if c["ok"]:
            scheduler._log(f"📮 测试推送成功（{c['id']}）")
        else:
            scheduler._log(f"⚠️ 测试推送失败（{c['id']}）：{c['detail']}", "warn")
    ok = any(c["ok"] for c in channels)
    detail = "；".join(
        f"{c['id']}：{'成功' if c['ok'] else c['detail']}" for c in channels
    )
    if not nt.get("enabled"):
        detail = "通知总开关未开启；" + detail
    return {"ok": ok, "detail": detail, "channels": channels,
            "enabled": bool(nt.get("enabled"))}

def push_report(scheduler, paths, text: str) -> dict:
    """把已生成的汇总文本推出去（report_now 用，显式动作所以忽略总开关）。"""
    return scheduler.notify("赛马娘助手 · 每日汇总", text, force=True)

def notify_shop(scheduler, paths, payload):
    try:
        from tools.shop_request_api import save_shop_notification
        from tools.shop_ledger import ShopLedgerError
    except ModuleNotFoundError as exc:
        if exc.name != 'tools':
            raise
        from shop_request_api import save_shop_notification
        from shop_ledger import ShopLedgerError
    try:
        return save_shop_notification(paths.web / 'state' / 'shop.sqlite3', payload)
    except ShopLedgerError as exc:
        raise RuntimeError('商店请求无法安全保存，保留原记录且未兑换') from exc

def notify_story(scheduler, paths, payload):
    try:
        from tools.story_queue import enqueue_notification, StoryQueueError
    except ModuleNotFoundError as exc:
        if exc.name != 'tools':
            raise
        from story_queue import enqueue_notification, StoryQueueError
    try:
        return enqueue_notification(paths.web / 'state' / 'story.sqlite3', payload)
    except StoryQueueError as exc:
        raise RuntimeError('剧情队列无法安全写入，保留现场且未执行剧情') from exc
