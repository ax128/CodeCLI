import pytest
from urllib.error import HTTPError, URLError
from urllib.request import Request

from cli_orchestrator.telegram_bot import TelegramBot
from cli_orchestrator import telegram_bot as telegram_bot_module


class StopLoop(Exception):
    pass


def test_run_receive_loop_retries_runtime_errors(monkeypatch):
    bot = TelegramBot("token", "123")
    sleeps = []
    calls = {"count": 0}
    received = []

    def fake_get_updates(offset=None, timeout=25):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("temporary network issue")
        return [{"update_id": 1, "message": {"chat": {"id": 123}, "text": "hello"}}]

    def on_message(chat_id, text):
        received.append((chat_id, text))
        raise StopLoop

    monkeypatch.setattr(bot, "get_updates", fake_get_updates)
    monkeypatch.setattr(telegram_bot_module.time, "sleep", sleeps.append)

    with pytest.raises(StopLoop):
        bot.run_receive_loop(on_message, retry_delay=0.5, max_retry_delay=2.0)

    assert sleeps == [0.5]
    assert received == [("123", "hello")]


def test_send_msg_includes_reply_markup(monkeypatch):
    bot = TelegramBot("token", "123")
    sent = {}

    def fake_req(method, **params):
        sent["method"] = method
        sent["params"] = params
        return {"ok": True}

    monkeypatch.setattr(bot, "_req", fake_req)

    keyboard = {"keyboard": [[{"text": "/codex"}]], "resize_keyboard": True}
    bot.send_msg("hello", parse_mode="HTML", reply_markup=keyboard)

    assert sent["method"] == "sendMessage"
    assert sent["params"]["chat_id"] == "123"
    assert sent["params"]["parse_mode"] == "HTML"
    assert sent["params"]["reply_markup"] == keyboard


def test_send_msg_includes_parse_mode_without_reply_markup(monkeypatch):
    bot = TelegramBot("token", "123")
    sent = {}

    def fake_req(method, **params):
        sent["method"] = method
        sent["params"] = params
        return {"ok": True}

    monkeypatch.setattr(bot, "_req", fake_req)

    bot.send_msg("<b>hello</b>", parse_mode="HTML")

    assert sent["method"] == "sendMessage"
    assert sent["params"]["chat_id"] == "123"
    assert sent["params"]["parse_mode"] == "HTML"
    assert "reply_markup" not in sent["params"]


def test_send_document_uses_markdown_multipart_payload(monkeypatch, tmp_path):
    bot = TelegramBot("token", "123")
    sent = {}
    doc = tmp_path / "demo.md"
    doc.write_text("# hello\n", encoding="utf-8")

    def fake_req_multipart(method, *, fields, files):
        sent["method"] = method
        sent["fields"] = fields
        sent["files"] = files
        return {"ok": True}

    monkeypatch.setattr(bot, "_req_multipart", fake_req_multipart)

    bot.send_document(str(doc), caption="demo file")

    assert sent["method"] == "sendDocument"
    assert sent["fields"] == {"chat_id": "123", "caption": "demo file"}
    filename, content, content_type = sent["files"]["document"]
    assert filename == "demo.md"
    assert content == b"# hello\n"
    assert content_type == "text/markdown"


class FakeResponse:
    def __init__(self, payload: bytes):
        self.payload = payload

    def read(self):
        return self.payload

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_read_response_returns_parsed_payload_on_ok(monkeypatch):
    bot = TelegramBot("token", "123")
    req = Request("https://example.com", method="GET")

    monkeypatch.setattr(
        telegram_bot_module,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"ok": true, "result": {"id": 1}}'),
    )

    assert bot._read_response(req) == {"ok": True, "result": {"id": 1}}


def test_read_response_wraps_http_error_description(monkeypatch):
    bot = TelegramBot("token", "123")
    req = Request("https://example.com", method="GET")
    err = HTTPError(
        req.full_url,
        400,
        "Bad Request",
        hdrs=None,
        fp=FakeResponse(b'{"description": "bad chat id"}'),
    )

    monkeypatch.setattr(telegram_bot_module, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(err))

    with pytest.raises(RuntimeError) as exc_info:
        bot._read_response(req)

    assert str(exc_info.value) == "bad chat id"


def test_read_response_falls_back_to_http_reason_when_body_is_invalid(monkeypatch):
    bot = TelegramBot("token", "123")
    req = Request("https://example.com", method="GET")
    err = HTTPError(
        req.full_url,
        500,
        "Gateway failed",
        hdrs=None,
        fp=FakeResponse(b"not-json"),
    )

    monkeypatch.setattr(telegram_bot_module, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(err))

    with pytest.raises(RuntimeError) as exc_info:
        bot._read_response(req)

    assert str(exc_info.value) == "Gateway failed"


def test_read_response_wraps_url_error(monkeypatch):
    bot = TelegramBot("token", "123")
    req = Request("https://example.com", method="GET")

    monkeypatch.setattr(
        telegram_bot_module,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(URLError("dns failure")),
    )

    with pytest.raises(RuntimeError) as exc_info:
        bot._read_response(req)

    assert "网络错误" in str(exc_info.value)


def test_read_response_raises_when_ok_flag_is_false(monkeypatch):
    bot = TelegramBot("token", "123")
    req = Request("https://example.com", method="GET")

    monkeypatch.setattr(
        telegram_bot_module,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"ok": false, "description": "forbidden"}'),
    )

    with pytest.raises(RuntimeError) as exc_info:
        bot._read_response(req)

    assert str(exc_info.value) == "forbidden"


def test_req_builds_json_post_body_and_get_request(monkeypatch):
    bot = TelegramBot("token", "123")
    captured = {}

    def fake_read_response(req):
        captured.setdefault("requests", []).append(req)
        return {"ok": True}

    monkeypatch.setattr(bot, "_read_response", fake_read_response)

    bot._req("sendMessage", chat_id="123", text="hello")
    bot._req("getMe")

    post_req, get_req = captured["requests"]
    assert post_req.get_method() == "POST"
    assert post_req.data == b'{"chat_id": "123", "text": "hello"}'
    assert post_req.full_url.endswith("/sendMessage")
    assert post_req.headers["Content-type"] == "application/json"
    assert get_req.get_method() == "GET"
    assert get_req.data is None
    assert get_req.full_url.endswith("/getMe")


def test_req_multipart_builds_boundary_and_payload(monkeypatch):
    bot = TelegramBot("token", "123")
    captured = {}

    def fake_read_response(req):
        captured["request"] = req
        return {"ok": True}

    monkeypatch.setattr(bot, "_read_response", fake_read_response)
    monkeypatch.setattr(telegram_bot_module.uuid, "uuid4", lambda: type("U", (), {"hex": "abc123"})())

    bot._req_multipart(
        "sendDocument",
        fields={"chat_id": "123"},
        files={"document": ("demo.txt", b"payload", "text/plain")},
    )

    req = captured["request"]
    body = req.data.decode("utf-8")
    assert req.get_method() == "POST"
    assert req.headers["Content-type"] == "multipart/form-data; boundary=----CodeCLIabc123"
    assert 'name="chat_id"' in body
    assert 'name="document"; filename="demo.txt"' in body
    assert "payload" in body


def test_get_updates_uses_offset_query_string(monkeypatch):
    bot = TelegramBot("token", "123")
    calls = []

    def fake_req(method, **params):
        calls.append((method, params))
        return {"result": [{"update_id": 1}]}

    monkeypatch.setattr(bot, "_req", fake_req)

    result = bot.get_updates(offset=9, timeout=12)

    assert result == [{"update_id": 1}]
    assert calls == [("getUpdates?timeout=12&offset=9", {})]


def test_send_msg_retries_transient_errors_until_success(monkeypatch):
    bot = TelegramBot("token", "123")
    sleeps = []
    calls = {"count": 0}

    def fake_req(method, **params):
        calls["count"] += 1
        if calls["count"] < 3:
            raise RuntimeError("temporary upstream failure")
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(bot, "_req", fake_req)
    monkeypatch.setattr(telegram_bot_module.time, "sleep", sleeps.append)

    result = bot.send_msg("hello", max_retries=3, base_delay=0.25)

    assert result == {"ok": True, "result": {"message_id": 1}}
    assert sleeps == [0.25, 0.5]


def test_send_msg_does_not_retry_client_errors(monkeypatch):
    bot = TelegramBot("token", "123")
    calls = {"count": 0}

    def fake_req(method, **params):
        calls["count"] += 1
        raise RuntimeError("Bad Request: invalid chat")

    monkeypatch.setattr(bot, "_req", fake_req)

    with pytest.raises(RuntimeError):
        bot.send_msg("hello", max_retries=3)

    assert calls["count"] == 1


def test_discover_chat_id_returns_first_message_chat_and_updates_bot(monkeypatch):
    bot = TelegramBot("token", "")
    calls = []

    def fake_get_updates(offset=None, timeout=25):
        calls.append((offset, timeout))
        if len(calls) == 1:
            return [{"update_id": 4, "message": {"chat": {"id": 1}, "text": "noop"}}]
        return [{"update_id": 5, "message": {"chat": {"id": 987, "first_name": "Alice"}, "text": "/bind secret"}}]

    times = iter([100.0, 100.0, 100.1])
    monkeypatch.setattr(bot, "get_updates", fake_get_updates)
    monkeypatch.setattr(telegram_bot_module.time, "time", lambda: next(times))

    assert bot.discover_chat_id(bind_token="secret", timeout=5) == "987"
    assert bot.chat_id == "987"
    assert calls == [(None, 0), (5, 4)]


def test_set_commands_swallows_req_errors_and_flush_pending_advances_offset(monkeypatch, capsys):
    bot = TelegramBot("token", "123")
    flushed = []

    monkeypatch.setattr(bot, "_req", lambda method, **params: (_ for _ in ()).throw(RuntimeError("boom")))
    bot.set_commands()
    captured = capsys.readouterr()
    assert "setMyCommands failed" in captured.err

    def fake_get_updates(offset=None, timeout=25):
        flushed.append((offset, timeout))
        if offset is None:
            return [{"update_id": 7}, {"update_id": 9}]
        return []

    monkeypatch.setattr(bot, "get_updates", fake_get_updates)
    bot.flush_pending()

    assert flushed == [(None, 0), (10, 0)]


def test_run_receive_loop_prints_and_reraises_value_errors(monkeypatch, capsys):
    bot = TelegramBot("token", "123")

    monkeypatch.setattr(bot, "get_updates", lambda offset=None, timeout=25: (_ for _ in ()).throw(ValueError("409 conflict")))

    with pytest.raises(ValueError):
        bot.run_receive_loop(lambda *_args: None)

    captured = capsys.readouterr()
    assert "409 conflict" in captured.err
