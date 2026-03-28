"""WeChat QR code login and credential persistence.

Three-stage flow:
1. fetch_qr_code() — get QR image + polling token
2. wait_for_login() — poll until scan confirmed
3. save_credentials_to_config() — write token/account_id back to config
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Callable

import aiohttp

from .logger import logger

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
QR_POLL_TIMEOUT_S = 35
MAX_QR_REFRESH = 3
LOGIN_TIMEOUT_S = 480


@dataclass
class QrStartResult:
    qrcode_url: str = ""
    qrcode_token: str = ""
    message: str = ""


@dataclass
class QrWaitResult:
    connected: bool = False
    bot_token: str = ""
    account_id: str = ""
    base_url: str = ""
    message: str = ""


async def fetch_qr_code(
    api_base_url: str = DEFAULT_BASE_URL,
) -> dict[str, Any]:
    url = f"{api_base_url.rstrip('/')}/ilink/bot/get_bot_qrcode?bot_type=3"
    logger.info("[WeixinAuth] fetching QR code from: %s", url)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise RuntimeError(f"QR code fetch failed: {resp.status} {body[:200]}")
            return await resp.json(content_type=None)


async def poll_qr_status(
    api_base_url: str,
    qrcode: str,
) -> dict[str, Any]:
    url = f"{api_base_url.rstrip('/')}/ilink/bot/get_qrcode_status?qrcode={qrcode}"
    timeout = aiohttp.ClientTimeout(total=QR_POLL_TIMEOUT_S)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=timeout) as resp:
                raw = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(f"QR status poll failed: {resp.status} {raw[:200]}")
                return json.loads(raw)
    except asyncio.TimeoutError:
        return {"status": "wait"}


async def start_login(
    api_base_url: str = DEFAULT_BASE_URL,
) -> QrStartResult:
    try:
        qr_resp = await fetch_qr_code(api_base_url)
        return QrStartResult(
            qrcode_url=qr_resp.get("qrcode_img_content", ""),
            qrcode_token=qr_resp.get("qrcode", ""),
            message="使用微信扫描以下二维码，以完成连接。",
        )
    except Exception as e:
        logger.error("[WeixinAuth] start_login failed: %s", e)
        return QrStartResult(message=f"获取二维码失败: {e}")


async def wait_for_login(
    qrcode: str,
    api_base_url: str = DEFAULT_BASE_URL,
    timeout_s: int = LOGIN_TIMEOUT_S,
    on_status: Callable[[str], None] | None = None,
) -> QrWaitResult:
    import time

    deadline = time.monotonic() + timeout_s
    current_qrcode = qrcode
    refresh_count = 1

    while time.monotonic() < deadline:
        try:
            status_resp = await poll_qr_status(api_base_url, current_qrcode)
            status = status_resp.get("status", "wait")

            if status == "scaned":
                if on_status:
                    on_status("scaned")
                logger.info("[WeixinAuth] QR scanned, waiting for confirm")
            elif status == "expired":
                refresh_count += 1
                if refresh_count > MAX_QR_REFRESH:
                    return QrWaitResult(message="登录超时：二维码多次过期。")
                logger.info("[WeixinAuth] QR expired, refreshing (%d/%d)", refresh_count, MAX_QR_REFRESH)
                try:
                    qr_resp = await fetch_qr_code(api_base_url)
                    current_qrcode = qr_resp.get("qrcode", "")
                    if on_status:
                        on_status("refreshed")
                except Exception as e:
                    return QrWaitResult(message=f"刷新二维码失败: {e}")
            elif status == "confirmed":
                bot_token = status_resp.get("bot_token", "")
                ilink_bot_id = status_resp.get("ilink_bot_id", "")
                if not ilink_bot_id:
                    return QrWaitResult(message="登录失败：服务器未返回 ilink_bot_id。")
                logger.info("[WeixinAuth] login confirmed, bot_id=%s", ilink_bot_id)
                return QrWaitResult(
                    connected=True,
                    bot_token=bot_token,
                    account_id=ilink_bot_id,
                    base_url=status_resp.get("baseurl", ""),
                    message="与微信连接成功！",
                )
        except Exception as e:
            logger.error("[WeixinAuth] poll error: %s", e)
            return QrWaitResult(message=f"登录失败: {e}")

        await asyncio.sleep(1)

    return QrWaitResult(message="登录超时，请重试。")


def render_qr_terminal(data_url: str) -> None:
    """Render QR code in terminal. Falls back to printing URL."""
    if not data_url:
        print("未获取到二维码图片。")
        return
    try:
        import base64
        if "," in data_url:
            b64_data = data_url.split(",", 1)[1]
        else:
            b64_data = data_url
        img_bytes = base64.b64decode(b64_data)
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(img_bytes)
            print(f"二维码已保存到: {f.name}")
            print("请使用微信扫描该二维码文件。")
    except Exception:
        print("无法解析二维码图片，请使用浏览器打开以下 data URL：")
        print(data_url[:200] + "..." if len(data_url) > 200 else data_url)


# ── Credential persistence ───────────────────────────

def _read_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_credentials_to_config(
    config_path: str,
    channel_name: str,
    token: str,
    account_id: str,
    base_url: str = "",
) -> None:
    """Write login credentials back to config file."""
    cfg = _read_json(config_path)
    channels = cfg.setdefault("channels", {})
    weixin = channels.setdefault("weixin", {})
    ch = weixin.setdefault(channel_name, {})
    ch["token"] = token
    ch["account_id"] = account_id
    if base_url:
        ch["base_url"] = base_url
    ch["enabled"] = True

    from .io_utils import atomic_write_json
    atomic_write_json(config_path, cfg)
