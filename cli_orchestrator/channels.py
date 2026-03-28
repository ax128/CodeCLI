from __future__ import annotations

import inspect
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


def _callable_accepts_keyword(callback: Callable[..., None], keyword: str) -> bool:
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return False

    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if parameter.name == keyword and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def infer_channel_kind(channel_key: str, *, is_tg: bool = False) -> str:
    if is_tg or channel_key.startswith("telegram:"):
        return "telegram"
    if channel_key.startswith("weixin:"):
        return "weixin"
    if channel_key.startswith("tool:") or channel_key == "tool":
        return "tool"
    if channel_key.startswith("remote:"):
        return "remote"
    return "cli"


@dataclass(frozen=True)
class ChannelContext:
    reply_fn: Callable[..., None]
    kind: str = "cli"
    supports_parse_mode: bool = False
    supports_reply_markup: bool = False
    allow_unknown_slash_fallback: bool = False
    allow_file_transfer: bool = False
    quiet_direct_send_ack: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_tg(self) -> bool:
        return self.kind == "telegram"


class ChannelRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._channels: dict[str, ChannelContext] = {}

    def register(
        self,
        channel_key: str,
        reply_fn,
        is_tg: bool | None = None,
        *,
        kind: str | None = None,
        supports_parse_mode: bool | None = None,
        supports_reply_markup: bool | None = None,
        allow_unknown_slash_fallback: bool | None = None,
        allow_file_transfer: bool | None = None,
        quiet_direct_send_ack: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        resolved_kind = kind or infer_channel_kind(channel_key, is_tg=bool(is_tg))
        is_telegram = resolved_kind == "telegram"
        with self._lock:
            self._channels[channel_key] = ChannelContext(
                reply_fn=reply_fn,
                kind=resolved_kind,
                supports_parse_mode=(
                    supports_parse_mode
                    if supports_parse_mode is not None
                    else is_telegram and _callable_accepts_keyword(reply_fn, "parse_mode")
                ),
                supports_reply_markup=(
                    supports_reply_markup
                    if supports_reply_markup is not None
                    else is_telegram and _callable_accepts_keyword(reply_fn, "reply_markup")
                ),
                allow_unknown_slash_fallback=(
                    allow_unknown_slash_fallback
                    if allow_unknown_slash_fallback is not None
                    else is_telegram
                ),
                allow_file_transfer=(
                    allow_file_transfer
                    if allow_file_transfer is not None
                    else is_telegram
                ),
                quiet_direct_send_ack=(
                    quiet_direct_send_ack
                    if quiet_direct_send_ack is not None
                    else is_telegram
                ),
                metadata=dict(metadata or {}),
            )

    def unregister(self, channel_key: str) -> None:
        with self._lock:
            self._channels.pop(channel_key, None)

    def get(self, channel_key: str) -> ChannelContext | None:
        with self._lock:
            return self._channels.get(channel_key)

    def items(self) -> list[tuple[str, ChannelContext]]:
        with self._lock:
            return list(self._channels.items())

    def __bool__(self) -> bool:
        with self._lock:
            return bool(self._channels)


class ToolReplyBuffer:
    """Collect immediate tool replies and buffer async notifications between calls."""

    def __init__(self):
        self._lock = threading.Lock()
        self._request_messages: list[str] = []
        self._async_messages: list[str] = []
        self._request_open = False

    def begin_request(self) -> None:
        with self._lock:
            self._request_messages = []
            self._request_open = True

    def reply(self, message: str, **kwargs) -> None:
        if not message:
            return
        with self._lock:
            if self._request_open:
                self._request_messages.append(message)
            else:
                self._async_messages.append(message)

    def end_request(self) -> tuple[list[str], list[str]]:
        with self._lock:
            request_messages = list(self._request_messages)
            async_messages = list(self._async_messages)
            self._request_messages = []
            self._async_messages = []
            self._request_open = False
            return request_messages, async_messages
