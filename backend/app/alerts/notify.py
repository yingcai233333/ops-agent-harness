"""告警详情仍在应用内。企微只发送提醒和链接。"""

import json
from urllib.parse import parse_qs, urlsplit

import httpx

from app.core.config import Settings


def destinations(settings: Settings) -> dict[str, str]:
    configured = json.loads(settings.alert_wecom_webhooks or "{}")
    if not isinstance(configured, dict):
        raise ValueError("企微配置须按集群提供")
    if configured:
        ui = urlsplit(settings.alert_ui_url)
        if (
            ui.scheme != "https"
            or not ui.hostname
            or ui.username
            or ui.password
            or ui.query
            or ui.fragment
        ):
            raise ValueError("企微通知需要 HTTPS 告警界面地址")
    for url in configured.values():
        if not isinstance(url, str):
            raise ValueError("无效的企微地址")
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if (parts.scheme, parts.netloc, parts.path) != (
            "https",
            "qyapi.weixin.qq.com",
            "/cgi-bin/webhook/send",
        ):
            raise ValueError("企微提醒只允许企业微信机器人官方地址")
        if parts.fragment or set(query) != {"key"} or len(query["key"]) != 1:
            raise ValueError("企微机器人地址缺少有效 key")
    return configured


async def send(url: str, ui_url: str, alert_id: str) -> str:
    try:
        content = f"有一条重要告警已完成诊断或需要接手。[查看告警]({ui_url}?alert={alert_id})"
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                url, json={"msgtype": "markdown", "markdown": {"content": content}}
            )
        response.raise_for_status()
        if response.json().get("errcode") == 0:
            return "sent"
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    # 异常时企业微信可能已经收到。保留结果给值班人员核验，避免自动重复发送。
    return "uncertain"
