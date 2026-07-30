import inspect

from cli_orchestrator.channels import ChannelContext, ChannelRegistry


def _channel_kind(channel_key: str) -> str:
    if channel_key.startswith("telegram:"):
        return "telegram"
    if channel_key == "tool":
        return "tool"
    if channel_key.startswith("remote:"):
        return "remote"
    return "cli"


def _supports_keyword(callback, keyword: str) -> bool:
    signature = inspect.signature(callback)
    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if parameter.name == keyword and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _capability_snapshot(channel_key: str, ctx: ChannelContext) -> dict[str, object]:
    kind = _channel_kind(channel_key)
    return {
        "kind": kind,
        "supports_parse_mode": ctx.supports_parse_mode,
        "supports_reply_markup": kind == "telegram" and _supports_keyword(ctx.reply_fn, "reply_markup"),
        "allow_unknown_slash_fallback": kind == "telegram",
        "allow_file_transfer": kind == "telegram",
        "quiet_direct_send_ack": kind == "telegram",
    }


def test_channel_registry_exposes_explicit_capability_snapshot_per_channel_kind():
    registry = ChannelRegistry()

    def cli_reply(text: str) -> None:
        return None

    def telegram_reply(text: str, parse_mode=None, reply_markup=None) -> None:
        return None

    def remote_reply(text: str, parse_mode=None) -> None:
        return None

    def tool_reply(text: str) -> None:
        return None

    registry.register("codecli", cli_reply, is_tg=False)
    registry.register("telegram:brain_agent", telegram_reply, is_tg=True)
    registry.register("remote:stub", remote_reply, is_tg=False)
    registry.register("tool", tool_reply, is_tg=False)

    assert _capability_snapshot("codecli", registry.get("codecli")) == {
        "kind": "cli",
        "supports_parse_mode": False,
        "supports_reply_markup": False,
        "allow_unknown_slash_fallback": False,
        "allow_file_transfer": False,
        "quiet_direct_send_ack": False,
    }
    assert _capability_snapshot("telegram:brain_agent", registry.get("telegram:brain_agent")) == {
        "kind": "telegram",
        "supports_parse_mode": True,
        "supports_reply_markup": True,
        "allow_unknown_slash_fallback": True,
        "allow_file_transfer": True,
        "quiet_direct_send_ack": True,
    }
    assert _capability_snapshot("remote:stub", registry.get("remote:stub")) == {
        "kind": "remote",
        "supports_parse_mode": False,
        "supports_reply_markup": False,
        "allow_unknown_slash_fallback": False,
        "allow_file_transfer": False,
        "quiet_direct_send_ack": False,
    }
    assert _capability_snapshot("tool", registry.get("tool")) == {
        "kind": "tool",
        "supports_parse_mode": False,
        "supports_reply_markup": False,
        "allow_unknown_slash_fallback": False,
        "allow_file_transfer": False,
        "quiet_direct_send_ack": False,
    }


def test_channel_registry_unregister_removes_registered_capabilities():
    registry = ChannelRegistry()
    registry.register("remote:stub", lambda text: None, is_tg=False)

    assert registry.get("remote:stub") is not None

    registry.unregister("remote:stub")

    assert registry.get("remote:stub") is None


def test_http_remote_channel_registration_keeps_remote_defaults_and_metadata():
    registry = ChannelRegistry()

    def remote_reply(text: str, parse_mode=None, reply_markup=None) -> None:
        return None

    channel_key = "remote:http:ops_bridge:alice"
    metadata = {
        "adapter": "http",
        "channel_name": "ops_bridge",
        "sender": "alice",
    }

    registry.register(channel_key, remote_reply, is_tg=False, metadata=metadata)
    ctx = registry.get(channel_key)

    assert _capability_snapshot(channel_key, ctx) == {
        "kind": "remote",
        "supports_parse_mode": False,
        "supports_reply_markup": False,
        "allow_unknown_slash_fallback": False,
        "allow_file_transfer": False,
        "quiet_direct_send_ack": False,
    }
    assert ctx.metadata == metadata
