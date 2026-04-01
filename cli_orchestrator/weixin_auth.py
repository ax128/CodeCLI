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
from urllib.parse import unquote_to_bytes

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


def _require_non_empty_response_field(payload: dict[str, Any], field_name: str) -> str:
    value = payload.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"服务器未返回 {field_name}。")
    return value.strip()


def _pixel_is_dark(pixels: Any, x: int, y: int) -> bool:
    value = pixels[x, y]
    if isinstance(value, tuple):
        if not value:
            return False
        value = value[0]
    try:
        return int(value) < 128
    except (TypeError, ValueError):
        return False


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
        qrcode_url = _require_non_empty_response_field(qr_resp, "qrcode_img_content")
        qrcode_token = _require_non_empty_response_field(qr_resp, "qrcode")
        return QrStartResult(
            qrcode_url=qrcode_url,
            qrcode_token=qrcode_token,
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

    current_qrcode = qrcode.strip()
    if not current_qrcode:
        return QrWaitResult(message="登录失败：二维码令牌为空。")

    deadline = time.monotonic() + timeout_s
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
                    current_qrcode = _require_non_empty_response_field(qr_resp, "qrcode")
                    if on_status:
                        on_status("refreshed")
                except Exception as e:
                    return QrWaitResult(message=f"刷新二维码失败: {e}")
            elif status == "confirmed":
                try:
                    bot_token = _require_non_empty_response_field(status_resp, "bot_token")
                    ilink_bot_id = _require_non_empty_response_field(status_resp, "ilink_bot_id")
                except ValueError as e:
                    return QrWaitResult(message=f"登录失败：{e}")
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
    """在终端直接绘制二维码（Unicode 半块），不落盘。

    支持两种输入：
    1. 图片数据（base64/data URL）: 通过 Pillow 渲染
    2. 登录链接（http/https）: 通过 qrcode 直接生成终端二维码
    """
    source = data_url.strip()
    if not source:
        print("未获取到二维码图片。")
        return

    if source.startswith(("http://", "https://")):
        _render_qr_text_terminal(source)
        return

    try:
        import base64

        if source.startswith("data:") and "," in source:
            metadata, payload = source.split(",", 1)
            if ";base64" in metadata.lower():
                img_bytes = base64.b64decode(payload)
            else:
                img_bytes = unquote_to_bytes(payload)
        else:
            img_bytes = base64.b64decode(source)
    except Exception as e:
        print(f"无法解析二维码数据: {e}")
        return

    _render_qr_image_terminal(img_bytes)


def _render_qr_text_terminal(payload: str) -> None:
    try:
        import qrcode  # type: ignore[import-untyped]
    except ImportError:
        print("终端展示链接二维码需要 qrcode，请执行: pip install qrcode")
        print(payload)
        return

    qr = qrcode.QRCode(border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    if not matrix:
        print("二维码内容为空。")
        return

    width = len(matrix[0])
    print("请用微信扫描下方二维码：")
    for y in range(0, len(matrix), 2):
        line: list[str] = []
        for x in range(width):
            top = matrix[y][x]
            bottom = matrix[y + 1][x] if y + 1 < len(matrix) else False
            if top and bottom:
                line.append("█")
            elif top:
                line.append("▀")
            elif bottom:
                line.append("▄")
            else:
                line.append(" ")
        print("".join(line))


def _render_qr_image_terminal(img_bytes: bytes) -> None:
    try:
        from io import BytesIO
        from shutil import get_terminal_size

        from PIL import Image
    except ImportError:
        print("终端展示二维码需要 Pillow，请执行: pip install Pillow")
        return

    try:
        img = Image.open(BytesIO(img_bytes)).convert("L")
    except Exception as e:
        print(f"无法读取二维码图片: {e}")
        return

    cols = max(20, min(get_terminal_size(fallback=(80, 24)).columns - 2, 120))
    w, h = img.size
    if w <= 0 or h <= 0:
        print("二维码图片尺寸无效。")
        return

    new_w = cols
    new_h = max(2, int(round(h * (new_w / w))))
    if new_h % 2:
        new_h += 1

    try:
        resample = Image.Resampling.LANCZOS
    except AttributeError:
        resample = Image.LANCZOS  # type: ignore[attr-defined]
    img = img.resize((new_w, new_h), resample)

    pixels = img.load()
    print("请用微信扫描下方二维码：")
    for y in range(0, new_h, 2):
        line: list[str] = []
        for x in range(new_w):
            top = _pixel_is_dark(pixels, x, y)
            bottom = _pixel_is_dark(pixels, x, y + 1) if y + 1 < new_h else False
            if top and bottom:
                line.append("█")
            elif top:
                line.append("▀")
            elif bottom:
                line.append("▄")
            else:
                line.append(" ")
        print("".join(line))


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
