"""Tests for HTTP channel security boundaries: body size limits, negative content-length, auth."""

import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

from cli_orchestrator.http_channel import HTTPChannel


def _make_handler(path: str, *, headers: dict[str, str] | None = None, body: bytes = b""):
    """Create a fake BaseHTTPRequestHandler-like object."""
    h = headers or {}
    handler = SimpleNamespace(
        path=path,
        headers=SimpleNamespace(get=lambda key, default=None: h.get(key, default)),
        rfile=BytesIO(body),
        send_response=MagicMock(),
        send_header=MagicMock(),
        end_headers=MagicMock(),
        wfile=BytesIO(),
    )
    return handler


class TestReadJsonBodySizeLimits:
    def test_rejects_negative_content_length(self):
        handler = _make_handler("/message", headers={"Content-Length": "-1"}, body=b"")
        try:
            HTTPChannel._read_json_body(handler)
            assert False, "Expected ValueError"
        except ValueError as e:
            assert "non-negative" in str(e)

    def test_rejects_oversized_content_length(self):
        huge_length = HTTPChannel._MAX_BODY_SIZE + 1
        handler = _make_handler(
            "/message",
            headers={"Content-Length": str(huge_length)},
            body=b"x" * 100,
        )
        try:
            HTTPChannel._read_json_body(handler)
            assert False, "Expected ValueError"
        except ValueError as e:
            assert "exceeds" in str(e)

    def test_accepts_body_at_max_size(self):
        payload = json.dumps({"key": "v"}).encode("utf-8")
        handler = _make_handler(
            "/message",
            headers={"Content-Length": str(len(payload))},
            body=payload,
        )
        result = HTTPChannel._read_json_body(handler)
        assert result == {"key": "v"}

    def test_rejects_non_integer_content_length(self):
        handler = _make_handler("/message", headers={"Content-Length": "abc"})
        try:
            HTTPChannel._read_json_body(handler)
            assert False, "Expected ValueError"
        except ValueError as e:
            assert "integer" in str(e)

    def test_empty_body_returns_empty_dict(self):
        handler = _make_handler("/message", headers={"Content-Length": "0"}, body=b"")
        result = HTTPChannel._read_json_body(handler)
        assert result == {}

    def test_invalid_json_raises_value_error(self):
        body = b"not json"
        handler = _make_handler(
            "/message",
            headers={"Content-Length": str(len(body))},
            body=body,
        )
        try:
            HTTPChannel._read_json_body(handler)
            assert False, "Expected ValueError"
        except ValueError as e:
            assert "Invalid JSON" in str(e)

    def test_rejects_truncated_body(self):
        body = b'{"sender": "a"'
        handler = _make_handler(
            "/message",
            headers={"Content-Length": str(len(body) + 5)},
            body=body,
        )
        try:
            HTTPChannel._read_json_body(handler)
            assert False, "Expected ValueError"
        except ValueError as e:
            assert "shorter than Content-Length" in str(e)

    def test_rejects_invalid_utf8_body(self):
        body = b"\xff\xfe\xfd"
        handler = _make_handler(
            "/message",
            headers={"Content-Length": str(len(body))},
            body=body,
        )
        try:
            HTTPChannel._read_json_body(handler)
            assert False, "Expected ValueError"
        except ValueError as e:
            assert "valid UTF-8" in str(e)


class TestHTTPChannelAuth:
    def _channel(self):
        return HTTPChannel(
            name="test",
            bind="127.0.0.1",
            port=0,
            channel_id="test",
            auth_token="secret-token-123",
        )

    def test_bearer_auth_accepted(self):
        ch = self._channel()
        handler = _make_handler("/", headers={"Authorization": "Bearer secret-token-123"})
        assert ch._is_authorized(handler) is True

    def test_custom_header_accepted(self):
        ch = self._channel()
        handler = _make_handler("/", headers={"X-CodeCLI-Token": "secret-token-123"})
        assert ch._is_authorized(handler) is True

    def test_wrong_token_rejected(self):
        ch = self._channel()
        handler = _make_handler("/", headers={"X-CodeCLI-Token": "wrong-token"})
        assert ch._is_authorized(handler) is False

    def test_missing_token_rejected(self):
        ch = self._channel()
        handler = _make_handler("/", headers={})
        assert ch._is_authorized(handler) is False

    def test_empty_token_rejected(self):
        ch = self._channel()
        handler = _make_handler("/", headers={"X-CodeCLI-Token": "  "})
        assert ch._is_authorized(handler) is False


class TestHTTPChannelEventDrain:
    def test_drain_returns_events_and_clears(self):
        ch = HTTPChannel(
            name="test", bind="127.0.0.1", port=0, channel_id="test", auth_token="t"
        )
        reply = ch.reply_callback("user1")
        reply("hello")
        reply("world")
        events = ch.drain_events("user1")
        assert len(events) == 2
        assert events[0]["text"] == "hello"
        # Second drain should be empty
        assert ch.drain_events("user1") == []
        assert "user1" not in ch._events

    def test_drain_rejects_empty_sender(self):
        ch = HTTPChannel(
            name="test", bind="127.0.0.1", port=0, channel_id="test", auth_token="t"
        )
        try:
            ch.drain_events("  ")
            assert False, "Expected ValueError"
        except ValueError:
            pass

    def test_events_persist_across_instances_when_store_path_set(self, tmp_path):
        store_path = tmp_path / "events.json"
        ch1 = HTTPChannel(
            name="test",
            bind="127.0.0.1",
            port=0,
            channel_id="test",
            auth_token="t",
            events_store_path=str(store_path),
            max_events_per_sender=10,
        )
        reply = ch1.reply_callback("user1")
        reply("hello")
        assert store_path.exists()

        ch2 = HTTPChannel(
            name="test",
            bind="127.0.0.1",
            port=0,
            channel_id="test",
            auth_token="t",
            events_store_path=str(store_path),
            max_events_per_sender=10,
        )
        events = ch2.drain_events("user1")
        assert [event["text"] for event in events] == ["hello"]

        # Drained events should not reappear after restart
        ch3 = HTTPChannel(
            name="test",
            bind="127.0.0.1",
            port=0,
            channel_id="test",
            auth_token="t",
            events_store_path=str(store_path),
            max_events_per_sender=10,
        )
        assert ch3.drain_events("user1") == []

    def test_drain_clears_dropped_counter_and_discard_sender_removes_persisted_state(self, tmp_path):
        store_path = tmp_path / "events.json"
        ch1 = HTTPChannel(
            name="test",
            bind="127.0.0.1",
            port=0,
            channel_id="test",
            auth_token="t",
            events_store_path=str(store_path),
            max_events_per_sender=1,
        )
        reply1 = ch1.reply_callback("user1")
        reply1("hello")
        reply1("world")

        assert ch1._dropped_events["user1"] == 1
        assert [event["text"] for event in ch1.drain_events("user1")] == ["world"]
        assert "user1" not in ch1._dropped_events

        reply2 = ch1.reply_callback("user2")
        reply2("keep")
        ch1.discard_sender("user2")

        ch2 = HTTPChannel(
            name="test",
            bind="127.0.0.1",
            port=0,
            channel_id="test",
            auth_token="t",
            events_store_path=str(store_path),
            max_events_per_sender=1,
        )

        assert ch2.drain_events("user1") == []
        assert ch2.drain_events("user2") == []


def test_handle_post_returns_200_when_command_raises_system_exit(tmp_path):
    """`/exit`、`/reboot` 在 HTTP 请求线程里 raise SystemExit。

    这个异常必须就地被吞掉：否则它会穿过 socketserver 的 `except Exception`
    杀掉请求线程，客户端只看到连接被重置，而进程仍然活着。
    """
    channel = HTTPChannel(
        name="ops",
        bind="127.0.0.1",
        port=0,
        channel_id="ops",
        auth_token="secret",
    )

    def _exiting(sender, text):
        raise SystemExit(0)

    channel._on_message = _exiting
    body = json.dumps({"sender": "alice", "text": "/exit"}).encode("utf-8")
    handler = _make_handler(
        "/message",
        headers={
            "Authorization": "Bearer secret",
            "Content-Length": str(len(body)),
        },
        body=body,
    )

    channel._handle_post(handler)

    handler.send_response.assert_called_once_with(200)
    assert json.loads(handler.wfile.getvalue().decode("utf-8"))["ok"] is True
