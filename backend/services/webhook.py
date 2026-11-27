from __future__ import annotations

import asyncio
import subprocess
from typing import Any

import httpx


def send_mac_notification(title: str, message: str) -> None:
    """Fire-and-forget native macOS notification banner."""
    safe_title = title.replace('"', "'")
    safe_msg = message.replace('"', "'")
    script = f'display notification "{safe_msg}" with title "{safe_title}" sound name "Glass"'
    try:
        subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


async def send_webhook_alert(webhook_url: str, title: str, content: str, extra: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Send alert payload compatible with Feishu, WeCom, DingTalk, and generic JSON endpoints."""
    send_mac_notification(title, content)
    url = (webhook_url or "").strip()
    if not url:
        return True, "Mac桌面弹窗已触发（未配置远程 Webhook）"

    full_text = f"[{title}]\n{content}"
    if "feishu.cn" in url or "larksuite.com" in url:
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": full_text}}
    elif "qyapi.weixin.qq.com" in url or "dingtalk.com" in url:
        payload = {"msgtype": "text", "text": {"content": full_text}}
    else:
        payload = {"title": title, "message": content, "extra": extra or {}}

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code >= 400:
                return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
            return True, "Webhook 发送成功"
    except Exception as exc:
        return False, str(exc)


async def send_alert_async(enabled: bool, webhook_url: str, title: str, content: str) -> None:
    if not enabled:
        send_mac_notification(title, content)
        return
    asyncio.create_task(send_webhook_alert(webhook_url, title, content))
