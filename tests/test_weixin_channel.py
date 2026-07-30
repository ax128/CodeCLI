import json
import sys
import types
from types import SimpleNamespace

import pytest


def test_weixin_message_from_dict_text():
    from cli_orchestrator.weixin_channel import WeixinMessage, extract_text

    raw = {
        "seq": 1,
        "message_id": 100,
        "from_user_id": "user_abc",
        "to_user_id": "bot_xyz",
        "message_type": 1,
        "message_state": 0,
        "context_token": "ctx_token_123",
        "item_list": [
            {"type": 1, "text_item": {"text": "/claude /workspace"}}
        ],
    }
    msg = WeixinMessage.from_dict(raw)
    assert msg.from_user_id == "user_abc"
    assert msg.context_token == "ctx_token_123"
    assert msg.message_type == 1
    text = extract_text(msg)
    assert text == "/claude /workspace"


def test_weixin_message_from_dict_empty_items():
    from cli_orchestrator.weixin_channel import WeixinMessage, extract_text

    msg = WeixinMessage.from_dict({"message_type": 1})
    assert extract_text(msg) == ""


def test_weixin_message_ignores_non_text():
    from cli_orchestrator.weixin_channel import WeixinMessage, extract_text

    raw = {
        "message_type": 1,
        "item_list": [
            {"type": 2, "image_item": {"url": "http://example.com/img.jpg"}}
        ],
    }
    msg = WeixinMessage.from_dict(raw)
    assert extract_text(msg) == ""


def test_get_updates_resp_from_dict():
    from cli_orchestrator.weixin_channel import GetUpdatesResp

    raw = {
        "ret": 0,
        "msgs": [
            {
                "message_type": 1,
                "from_user_id": "u1",
                "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
                "context_token": "ct1",
            }
        ],
        "get_updates_buf": "buf123",
        "longpolling_timeout_ms": 40000,
    }
    resp = GetUpdatesResp.from_dict(raw)
    assert resp.ret == 0
    assert len(resp.msgs) == 1
    assert resp.msgs[0].from_user_id == "u1"
    assert resp.get_updates_buf == "buf123"
    assert resp.longpolling_timeout_ms == 40000


def test_get_updates_resp_timeout():
    from cli_orchestrator.weixin_channel import GetUpdatesResp

    resp = GetUpdatesResp(ret=0, msgs=[], get_updates_buf="old_buf")
    assert resp.msgs == []
    assert resp.get_updates_buf == "old_buf"


def test_sync_buf_persistence(tmp_path):
    from cli_orchestrator.weixin_channel import save_sync_buf, load_sync_buf

    assert load_sync_buf(str(tmp_path), "acc1") == ""
    save_sync_buf(str(tmp_path), "acc1", "buf_data_123")
    assert load_sync_buf(str(tmp_path), "acc1") == "buf_data_123"


def test_context_token_cache():
    from cli_orchestrator.weixin_channel import WeixinMonitor, WeixinApiClient

    api = WeixinApiClient(base_url="http://localhost", token="fake")
    monitor = WeixinMonitor(api=api, account_id="acc", state_dir="/tmp")
    monitor._max_context_tokens = 3

    monitor.set_context_token("u1", "t1")
    monitor.set_context_token("u2", "t2")
    monitor.set_context_token("u3", "t3")
    assert monitor.get_context_token("u1") == "t1"

    monitor.set_context_token("u4", "t4")
    assert monitor.get_context_token("u1") == ""  # evicted
    assert monitor.get_context_token("u4") == "t4"


def test_infer_channel_kind_weixin():
    from cli_orchestrator.channels import infer_channel_kind

    assert infer_channel_kind("weixin:user_weixin:user123") == "weixin"
    assert infer_channel_kind("weixin:other:u1") == "weixin"
    assert infer_channel_kind("telegram:bot") == "telegram"
    assert infer_channel_kind("tool:default") == "tool"
    assert infer_channel_kind("remote:http:x:y") == "remote"
    assert infer_channel_kind("codecli") == "cli"


def test_weixin_auth_save_and_load_credentials(tmp_path):
    from cli_orchestrator.weixin_auth import save_credentials_to_config, _read_json

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({
        "channels": {
            "weixin": {
                "user_weixin": {
                    "enabled": False,
                    "token": "",
                    "account_id": "",
                    "base_url": "https://ilinkai.weixin.qq.com",
                }
            }
        }
    }))
    save_credentials_to_config(
        config_path=str(cfg_path),
        channel_name="user_weixin",
        token="new_token_abc",
        account_id="bot123@im.bot",
        base_url="https://custom.weixin.qq.com",
    )
    updated = _read_json(str(cfg_path))
    wx = updated["channels"]["weixin"]["user_weixin"]
    assert wx["token"] == "new_token_abc"
    assert wx["account_id"] == "bot123@im.bot"
    assert wx["base_url"] == "https://custom.weixin.qq.com"
    assert wx["enabled"] is True


@pytest.mark.asyncio
async def test_weixin_auth_start_login_mock(monkeypatch):
    from cli_orchestrator import weixin_auth

    async def mock_fetch(*args, **kwargs):
        return {"qrcode": "qr_token_xyz", "qrcode_img_content": "data:image/png;base64,AAA"}

    monkeypatch.setattr(weixin_auth, "fetch_qr_code", mock_fetch)
    result = await weixin_auth.start_login()
    assert result.qrcode_token == "qr_token_xyz"
    assert result.qrcode_url == "data:image/png;base64,AAA"


@pytest.mark.asyncio
async def test_weixin_auth_start_login_rejects_missing_qrcode_image(monkeypatch):
    from cli_orchestrator import weixin_auth

    async def mock_fetch(*args, **kwargs):
        return {"qrcode": "qr_token_xyz", "qrcode_img_content": ""}

    monkeypatch.setattr(weixin_auth, "fetch_qr_code", mock_fetch)
    result = await weixin_auth.start_login()
    assert result.qrcode_token == ""
    assert "qrcode_img_content" in result.message


@pytest.mark.asyncio
async def test_weixin_auth_wait_confirmed_mock(monkeypatch):
    from cli_orchestrator import weixin_auth

    call_count = 0
    async def mock_poll(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {"status": "wait"}
        return {
            "status": "confirmed",
            "bot_token": "final_token",
            "ilink_bot_id": "bot_id_abc",
            "baseurl": "https://api.weixin.qq.com",
        }

    monkeypatch.setattr(weixin_auth, "poll_qr_status", mock_poll)
    result = await weixin_auth.wait_for_login("qr_token", timeout_s=10)
    assert result.connected is True
    assert result.bot_token == "final_token"
    assert result.account_id == "bot_id_abc"


@pytest.mark.asyncio
async def test_weixin_auth_wait_rejects_empty_qrcode(monkeypatch):
    from cli_orchestrator import weixin_auth

    async def fail_poll(*args, **kwargs):
        raise AssertionError("poll_qr_status should not be called for empty qrcode")

    monkeypatch.setattr(weixin_auth, "poll_qr_status", fail_poll)
    result = await weixin_auth.wait_for_login("   ", timeout_s=10)
    assert result.connected is False
    assert "二维码令牌为空" in result.message


@pytest.mark.asyncio
async def test_weixin_auth_wait_confirmed_requires_bot_token(monkeypatch):
    from cli_orchestrator import weixin_auth

    async def mock_poll(*args, **kwargs):
        return {
            "status": "confirmed",
            "bot_token": "",
            "ilink_bot_id": "bot_id_abc",
        }

    monkeypatch.setattr(weixin_auth, "poll_qr_status", mock_poll)
    result = await weixin_auth.wait_for_login("qr_token", timeout_s=10)
    assert result.connected is False
    assert "bot_token" in result.message


@pytest.mark.asyncio
async def test_weixin_auth_wait_refresh_requires_new_qrcode(monkeypatch):
    from cli_orchestrator import weixin_auth

    calls = 0

    async def mock_poll(*args, **kwargs):
        nonlocal calls
        calls += 1
        return {"status": "expired"}

    async def mock_fetch(*args, **kwargs):
        return {"qrcode": ""}

    async def instant_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(weixin_auth, "poll_qr_status", mock_poll)
    monkeypatch.setattr(weixin_auth, "fetch_qr_code", mock_fetch)
    monkeypatch.setattr(weixin_auth.asyncio, "sleep", instant_sleep)
    result = await weixin_auth.wait_for_login("qr_token", timeout_s=10)
    assert calls == 1
    assert result.connected is False
    assert "刷新二维码失败" in result.message
    assert "qrcode" in result.message


def test_render_qr_terminal_renders_http_url(monkeypatch, capsys):
    from cli_orchestrator import weixin_auth

    class FakeQRCode:
        def __init__(self, border: int = 0):
            self.border = border

        def add_data(self, payload: str) -> None:
            self.payload = payload

        def make(self, fit: bool = True) -> None:
            self.fit = fit

        def get_matrix(self) -> list[list[bool]]:
            return [
                [True, True, False, False],
                [True, False, False, True],
                [False, True, True, False],
                [False, False, True, True],
            ]

    fake_qrcode = types.SimpleNamespace(QRCode=FakeQRCode)
    monkeypatch.setitem(sys.modules, "qrcode", fake_qrcode)

    weixin_auth.render_qr_terminal("https://liteapp.weixin.qq.com/q/demo")

    output = capsys.readouterr().out
    assert "请用微信扫描下方二维码：" in output
    assert any(block in output for block in ("█", "▀", "▄"))


@pytest.mark.asyncio
async def test_weixin_send_message_raises_on_non_200(monkeypatch):
    from cli_orchestrator.weixin_channel import WeixinApiClient

    class FakeResponse:
        status = 503

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def text(self):
            return "upstream unavailable"

    fake_session = SimpleNamespace(post=lambda *args, **kwargs: FakeResponse())
    api = WeixinApiClient(base_url="http://localhost", token="fake")

    async def fake_ensure_session():
        return fake_session

    monkeypatch.setattr(api, "_ensure_session", fake_ensure_session)

    with pytest.raises(RuntimeError, match="sendMessage 503: upstream unavailable"):
        await api.send_message("user", "context", "hello", account_id="account")


@pytest.mark.asyncio
async def test_weixin_monitor_session_expired_uses_short_backoff(tmp_path, monkeypatch):
    from cli_orchestrator.weixin_channel import (
        GetUpdatesResp,
        SESSION_EXPIRED_ERRCODE,
        WeixinApiClient,
        WeixinMonitor,
    )

    api = WeixinApiClient(base_url="http://localhost", token="fake")

    async def fake_get_updates(*args, **kwargs):
        return GetUpdatesResp(ret=0, errcode=SESSION_EXPIRED_ERRCODE, errmsg="expired", msgs=[], get_updates_buf="")

    monkeypatch.setattr(api, "get_updates", fake_get_updates)

    sleeps: list[float] = []
    monitor = WeixinMonitor(api=api, account_id="acc", state_dir=str(tmp_path))
    monitor._running = True

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        monitor._running = False

    monkeypatch.setattr("cli_orchestrator.weixin_channel.asyncio.sleep", fake_sleep)

    await monitor._poll_loop()

    assert sleeps == [30.0]
