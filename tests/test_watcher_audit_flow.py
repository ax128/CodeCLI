"""
测试 watcher 审计链路与 Telegram 超时处理。

覆盖修复：
1. manager._watch 中 audit_extra(**event.to_dict()) 不重复传 session_id/provider，避免 TypeError。
2. telegram_bot 中 TimeoutError 转为 RuntimeError，由 run_receive_loop 重试。
"""

import pytest

from cli_orchestrator.logger import audit_extra, logger
from cli_orchestrator.protocol import AgentEvent, AgentEventKind


# --- 1. audit_extra + AgentEvent 链路（与 manager.py 第 601-606 行一致）---

def test_audit_extra_accepts_event_to_dict_no_duplicate_keyword():
    """event.to_dict() 含 session_id、provider 时，仅用 **event.to_dict() 传参，不能重复传，否则会报 multiple values。"""
    event = AgentEvent(
        kind=AgentEventKind.STATE_CHANGED,
        session_id=1,
        provider="codex",
        payload={"old_state": "running", "new_state": "completed"},
    )
    # 与 manager.py 中完全一致的调用方式
    extra = audit_extra(**event.to_dict())
    assert isinstance(extra, dict)
    assert extra.get("session_id") == 1
    assert extra.get("provider") == "codex"
    assert extra.get("kind") == "state.changed"
    assert extra.get("payload") == {"old_state": "running", "new_state": "completed"}


def test_logger_info_with_audit_extra_from_event_no_raise():
    """logger.info(..., extra=audit_extra(**event.to_dict())) 不得抛错。"""
    event = AgentEvent(
        kind=AgentEventKind.STATE_CHANGED,
        session_id=2,
        provider="codex",
        payload={"old_state": "idle", "new_state": "need_confirmation"},
    )
    logger.info(
        "state.changed session_id=%s %s -> %s",
        2,
        "idle",
        "need_confirmation",
        extra=audit_extra(**event.to_dict()),
    )


def test_audit_extra_with_extra_kwargs_from_event():
    """event.to_dict() 的 kind、payload 会进入 audit_extra 的 **kwargs，一并出现在返回 dict 中。"""
    event = AgentEvent(
        kind=AgentEventKind.TURN_COMPLETED,
        session_id=3,
        provider="claude",
        payload={"reason": "done"},
    )
    d = event.to_dict()
    assert "kind" in d and "payload" in d
    extra = audit_extra(**d)
    assert extra.get("kind") == "turn.completed"
    assert extra.get("payload") == {"reason": "done"}
    assert extra.get("session_id") == 3
    assert extra.get("provider") == "claude"


# --- 2. Telegram Bot TimeoutError 链路 ---

def test_telegram_bot_timeout_error_wrapped_as_runtime_error():
    """TimeoutError 在 telegram_bot._read_response 中应被捕获并转为 RuntimeError。"""
    from cli_orchestrator.telegram_bot import TelegramBot
    from urllib.request import Request

    # 使用占位 token/chat_id，仅测试 _read_response 的异常处理
    bot = TelegramBot(token="dummy", chat_id="0")
    req = Request("https://api.telegram.org/botdummy/getMe", method="GET")

    # 通过 mock 让 urlopen 抛出 TimeoutError，验证被包装为 RuntimeError
    from unittest.mock import patch

    with patch("cli_orchestrator.telegram_bot.urlopen", side_effect=TimeoutError("The read operation timed out")):
        with pytest.raises(RuntimeError) as exc_info:
            bot._read_response(req)
        assert "超时" in str(exc_info.value) or "timeout" in str(exc_info.value).lower()
