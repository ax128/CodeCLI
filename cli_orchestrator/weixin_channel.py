"""WeChat channel — API client, message types, monitor, and channel adapter.

Uses the ilinkai.weixin.qq.com HTTP JSON API (openclaw-weixin protocol).
Text-only: no CDN media, no image/file/voice support.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import aiohttp

from .logger import logger


# ── Constants ────────────────────────────────────────

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "1.0.2"
LONG_POLL_TIMEOUT_MS = 35_000
API_TIMEOUT_MS = 15_000
MAX_CONSECUTIVE_FAILURES = 3
BACKOFF_DELAY_S = 30
RETRY_DELAY_S = 2
SESSION_EXPIRED_ERRCODE = -14
# session 过期后用较短退避，便于重新登录后快速恢复，而不是长时间停轮询。
SESSION_EXPIRED_BACKOFF_S = 30
MAX_MSG_LEN = 4000


# ── Types ────────────────────────────────────────────


class MessageType:
    USER = 1
    BOT = 2


class MessageItemType:
    TEXT = 1


@dataclass
class MessageItem:
    type: int = 0
    text_item: dict[str, str] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> MessageItem | None:
        if not data:
            return None
        return cls(
            type=data.get("type", 0),
            text_item=data.get("text_item"),
        )

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": self.type}
        if self.text_item:
            d["text_item"] = self.text_item
        return d


@dataclass
class WeixinMessage:
    seq: int = 0
    message_id: int = 0
    from_user_id: str = ""
    to_user_id: str = ""
    message_type: int = 0
    message_state: int = 0
    item_list: list[MessageItem] = field(default_factory=list)
    context_token: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WeixinMessage:
        items = [
            MessageItem.from_dict(i)
            for i in (data.get("item_list") or [])
            if i is not None
        ]
        return cls(
            seq=data.get("seq", 0),
            message_id=data.get("message_id", 0),
            from_user_id=data.get("from_user_id", ""),
            to_user_id=data.get("to_user_id", ""),
            message_type=data.get("message_type", 0),
            message_state=data.get("message_state", 0),
            item_list=[i for i in items if i is not None],
            context_token=data.get("context_token", ""),
        )


@dataclass
class GetUpdatesResp:
    ret: int = 0
    errcode: int | None = None
    errmsg: str = ""
    msgs: list[WeixinMessage] = field(default_factory=list)
    get_updates_buf: str = ""
    longpolling_timeout_ms: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GetUpdatesResp:
        msgs = [WeixinMessage.from_dict(m) for m in (data.get("msgs") or [])]
        return cls(
            ret=data.get("ret", 0),
            errcode=data.get("errcode"),
            errmsg=data.get("errmsg", ""),
            msgs=msgs,
            get_updates_buf=data.get("get_updates_buf", ""),
            longpolling_timeout_ms=data.get("longpolling_timeout_ms"),
        )


def extract_text(msg: WeixinMessage) -> str:
    """Extract text content from a WeixinMessage."""
    for item in msg.item_list:
        if item.type == MessageItemType.TEXT and item.text_item:
            return item.text_item.get("text", "")
    return ""


# ── Sync buffer persistence ─────────────────────────


def _sync_buf_path(state_dir: str, account_id: str) -> Path:
    return Path(state_dir) / f"{account_id}.buf"


def load_sync_buf(state_dir: str, account_id: str) -> str:
    path = _sync_buf_path(state_dir, account_id)
    if not path.exists():
        return ""
    try:
        return path.read_text("utf-8")
    except Exception:
        return ""


def save_sync_buf(state_dir: str, account_id: str, buf: str) -> None:
    path = _sync_buf_path(state_dir, account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(buf, "utf-8")


# ── API Client ───────────────────────────────────────


def _random_wechat_uin() -> str:
    uint32 = struct.unpack(">I", os.urandom(4))[0]
    return base64.b64encode(str(uint32).encode()).decode()


def _build_headers(token: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {token}",
        "X-WECHAT-UIN": _random_wechat_uin(),
    }


class WeixinApiClient:
    """Async HTTP client for ilinkai.weixin.qq.com."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._session: aiohttp.ClientSession | None = None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def get_updates(
        self, get_updates_buf: str = "", timeout_ms: int = LONG_POLL_TIMEOUT_MS
    ) -> GetUpdatesResp:
        session = await self._ensure_session()
        url = f"{self.base_url}/ilink/bot/getupdates"
        body = {
            "get_updates_buf": get_updates_buf,
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        timeout = aiohttp.ClientTimeout(total=timeout_ms / 1000)
        try:
            async with session.post(
                url, json=body, headers=_build_headers(self.token), timeout=timeout
            ) as resp:
                raw = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(f"getUpdates {resp.status}: {raw[:200]}")
                return GetUpdatesResp.from_dict(json.loads(raw))
        except asyncio.TimeoutError:
            return GetUpdatesResp(ret=0, msgs=[], get_updates_buf=get_updates_buf)

    async def send_message(
        self,
        to_user_id: str,
        context_token: str,
        text: str,
        account_id: str = "",
    ) -> None:
        session = await self._ensure_session()
        url = f"{self.base_url}/ilink/bot/sendmessage"
        msg = {
            "to_user_id": to_user_id,
            "message_type": MessageType.BOT,
            "context_token": context_token,
            "item_list": [{"type": MessageItemType.TEXT, "text_item": {"text": text}}],
        }
        if account_id:
            msg["from_user_id"] = account_id
        body = {
            "msg": msg,
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT_MS / 1000)
        async with session.post(
            url, json=body, headers=_build_headers(self.token), timeout=timeout
        ) as resp:
            if resp.status != 200:
                raw = await resp.text()
                logger.error(
                    "[Weixin] sendMessage failed: %d %s", resp.status, raw[:200]
                )


# ── Monitor ──────────────────────────────────────────


class WeixinMonitor:
    """Long-polling monitor for WeChat messages."""

    def __init__(
        self,
        api: WeixinApiClient,
        account_id: str,
        state_dir: str,
        on_message: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.api = api
        self.account_id = account_id
        self.state_dir = state_dir
        self.on_message = on_message
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._context_tokens: OrderedDict[str, str] = OrderedDict()
        self._max_context_tokens = 1024

    def set_context_token(self, user_id: str, token: str) -> None:
        self._context_tokens[user_id] = token
        self._context_tokens.move_to_end(user_id)
        while len(self._context_tokens) > self._max_context_tokens:
            self._context_tokens.popitem(last=False)

    def get_context_token(self, user_id: str) -> str:
        return self._context_tokens.get(user_id, "")

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())
        logger.info("[Weixin] monitor started (account=%s)", self.account_id)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.api.close()
        logger.info("[Weixin] monitor stopped (account=%s)", self.account_id)

    async def _poll_loop(self) -> None:
        get_updates_buf = load_sync_buf(self.state_dir, self.account_id)
        next_timeout_ms = LONG_POLL_TIMEOUT_MS
        consecutive_failures = 0

        while self._running:
            try:
                resp = await self.api.get_updates(
                    get_updates_buf=get_updates_buf,
                    timeout_ms=next_timeout_ms,
                )
                if resp.longpolling_timeout_ms and resp.longpolling_timeout_ms > 0:
                    next_timeout_ms = resp.longpolling_timeout_ms

                is_error = (resp.ret != 0) or (
                    resp.errcode is not None and resp.errcode != 0
                )
                if is_error:
                    is_expired = (
                        resp.errcode == SESSION_EXPIRED_ERRCODE
                        or resp.ret == SESSION_EXPIRED_ERRCODE
                    )
                    if is_expired:
                        logger.error(
                            "[Weixin] session expired, backing off %ds",
                            SESSION_EXPIRED_BACKOFF_S,
                        )
                        consecutive_failures = 0
                        await asyncio.sleep(SESSION_EXPIRED_BACKOFF_S)
                        continue
                    consecutive_failures += 1
                    logger.error(
                        "[Weixin] getUpdates error: ret=%s errcode=%s (%d/%d)",
                        resp.ret,
                        resp.errcode,
                        consecutive_failures,
                        MAX_CONSECUTIVE_FAILURES,
                    )
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        consecutive_failures = 0
                        await asyncio.sleep(BACKOFF_DELAY_S)
                    else:
                        await asyncio.sleep(RETRY_DELAY_S)
                    continue

                consecutive_failures = 0
                next_buf = resp.get_updates_buf or get_updates_buf

                for msg in resp.msgs:
                    if msg.message_type != MessageType.USER:
                        continue
                    if msg.context_token and msg.from_user_id:
                        self.set_context_token(msg.from_user_id, msg.context_token)
                    text = extract_text(msg)
                    if not text:
                        continue
                    logger.info(
                        "[Weixin] recv from=%s len=%d", msg.from_user_id, len(text)
                    )
                    if self.on_message:
                        try:
                            self.on_message(msg.from_user_id, msg.context_token, text)
                        except Exception as e:
                            logger.error(
                                "[Weixin] on_message error: %s", e, exc_info=True
                            )

                if resp.get_updates_buf:
                    save_sync_buf(self.state_dir, self.account_id, resp.get_updates_buf)
                get_updates_buf = next_buf

            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_failures += 1
                logger.error(
                    "[Weixin] poll error (%d/%d): %s",
                    consecutive_failures,
                    MAX_CONSECUTIVE_FAILURES,
                    e,
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    consecutive_failures = 0
                    await asyncio.sleep(BACKOFF_DELAY_S)
                else:
                    await asyncio.sleep(RETRY_DELAY_S)
