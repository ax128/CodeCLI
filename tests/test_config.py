import json
from pathlib import Path

import pytest

from cli_orchestrator.chat import Chat
from cli_orchestrator.config import (
    MAX_CONFIG_SIZE_BYTES,
    OutputPolicyRule,
    load_cli_paths,
    load_config,
    load_http_channel_config,
    load_output_policy_rules,
    load_weixin_channel_config,
)


def test_example_config_uses_safe_placeholders():
    config_path = Path(__file__).parents[1] / "config" / "codecli.example.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))

    http_config = config["channels"]["http"]["ops_bridge"]
    telegram_config = config["channels"]["telegram"]["agent"]
    assert http_config["authToken"] == "CHANGE_ME"
    assert http_config["authTokenEnv"] == ""
    assert telegram_config["fileTransferPassword"] == ""
    assert config["cli_path"]["bash"] == "bash"
    assert config["worked_path"] == []


def test_load_cli_paths_returns_empty_dict_for_non_mapping(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps({"cli_path": ["claude", "codex"]}),
        encoding="utf-8",
    )

    assert load_cli_paths(str(config_path)) == {}


def test_load_cli_paths_filters_invalid_values(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "cli_path": {
                    "claude": "  /opt/bin/claude  ",
                    "bash": "/bin/bash",
                    "codex": "",
                    "cursor": None,
                }
            }
        ),
        encoding="utf-8",
    )

    assert load_cli_paths(str(config_path)) == {
        "claude": "/opt/bin/claude",
        "bash": "/bin/bash",
    }


def test_chat_rejects_non_object_config_root(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text('["not", "an", "object"]', encoding="utf-8")

    with pytest.raises(SystemExit, match="Config root must be a JSON object"):
        Chat(config_path=str(config_path), boot_ts="test-config")


def test_load_config_rejects_oversized_file(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(" " * (MAX_CONFIG_SIZE_BYTES + 1), encoding="utf-8")

    with pytest.raises(ValueError, match="too large"):
        load_config(str(config_path))


def test_load_http_channel_config_returns_normalized_values(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "channels": {
                    "http": {
                        "ops_bridge": {
                            "enabled": True,
                            "bind": " 127.0.0.1 ",
                            "port": 8899,
                            "channelId": " ops-remote ",
                            "authToken": " secret ",
                            "senderField": " from ",
                            "messageField": " body ",
                            "messagePath": "/incoming",
                            "eventsPath": "/outgoing",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    assert load_http_channel_config("ops_bridge", str(config_path)) == {
        "name": "ops_bridge",
        "enabled": True,
        "bind": "127.0.0.1",
        "port": 8899,
        "channel_id": "ops-remote",
        "auth_token": "secret",
        "auth_token_env": "",
        "sender_field": "from",
        "message_field": "body",
        "message_path": "/incoming",
        "events_path": "/outgoing",
        "events_store_path": "",
        "max_events_per_sender": 100,
    }


def test_load_http_channel_config_requires_auth_token_for_enabled_channel(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "channels": {
                    "http": {
                        "ops_bridge": {
                            "enabled": True,
                            "bind": "127.0.0.1",
                            "port": 8787,
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="requires 'authToken' or 'authTokenEnv'"):
        load_http_channel_config("ops_bridge", str(config_path))


def test_load_http_channel_config_rejects_placeholder_auth_token(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "channels": {
                    "http": {
                        "ops_bridge": {
                            "enabled": True,
                            "authToken": "CHANGE_ME",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="CHANGE_ME"):
        load_http_channel_config("ops_bridge", str(config_path))


def test_load_http_channel_config_supports_auth_token_env(tmp_path, monkeypatch):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "channels": {
                    "http": {
                        "ops_bridge": {
                            "enabled": True,
                            "authTokenEnv": "CODECLI_HTTP_TOKEN",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODECLI_HTTP_TOKEN", "env-secret")

    loaded = load_http_channel_config("ops_bridge", str(config_path))

    assert loaded["bind"] == "127.0.0.1"
    assert loaded["port"] == 8787
    assert loaded["auth_token"] == "env-secret"


def test_load_http_channel_config_rejects_invalid_message_path(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "channels": {
                    "http": {
                        "ops_bridge": {
                            "messagePath": "message",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="messagePath"):
        load_http_channel_config("ops_bridge", str(config_path))


def test_load_output_policy_rules_returns_normalized_typed_rules(tmp_path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "output_policy": {
                    "rules": [
                        {
                            "name": " codex-tests ",
                            "mode": " STREAM ",
                            "provider": " CoDeX ",
                            "commandMode": " send_command ",
                            "template": " test_command ",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert load_output_policy_rules(str(config_path)) == [
        OutputPolicyRule(
            name="codex-tests",
            mode="stream",
            provider="codex",
            command_mode="send_command",
            template="test_command",
        )
    ]


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ({"name": "bad-mode", "mode": "verbose", "template": "test_command"}, "mode"),
        ({"name": "bad-command", "mode": "stream", "commandMode": "stream_now"}, "commandMode"),
        ({"name": "bad-template", "mode": "stream", "template": "repo_regex"}, "template"),
        ({"name": "no-selectors", "mode": "stream"}, "at least one selector"),
    ],
)
def test_load_output_policy_rules_rejects_invalid_rules(tmp_path, rule, message):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps({"output_policy": {"rules": [rule]}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=message):
        load_output_policy_rules(str(config_path))


def test_load_weixin_channel_config_valid(tmp_path):
    cfg = {
        "channels": {
            "weixin": {
                "user_weixin": {
                    "enabled": True,
                    "token": "test_token_123",
                    "account_id": "bot123@im.bot",
                    "base_url": "https://ilinkai.weixin.qq.com",
                    "state_dir": "sessions/weixin",
                }
            }
        }
    }
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(cfg))
    result = load_weixin_channel_config("user_weixin", str(p))
    assert result["enabled"] is True
    assert result["token"] == "test_token_123"
    assert result["account_id"] == "bot123@im.bot"
    assert result["base_url"] == "https://ilinkai.weixin.qq.com"
    assert result["state_dir"] == "sessions/weixin"


def test_load_weixin_channel_config_missing_raises(tmp_path):
    cfg = {"channels": {}}
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="weixin"):
        load_weixin_channel_config("user_weixin", str(p))


def test_load_weixin_channel_config_defaults(tmp_path):
    cfg = {
        "channels": {
            "weixin": {
                "user_weixin": {
                    "enabled": False,
                    "token": "tk",
                    "account_id": "acc",
                }
            }
        }
    }
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(cfg))
    result = load_weixin_channel_config("user_weixin", str(p))
    assert result["enabled"] is False
    assert result["base_url"] == "https://ilinkai.weixin.qq.com"
    assert result["state_dir"] == "sessions/weixin"


def test_load_weixin_channel_config_supports_token_env(tmp_path, monkeypatch):
    cfg = {
        "channels": {
            "weixin": {
                "user_weixin": {
                    "enabled": True,
                    "token": "",
                    "tokenEnv": "CODECLI_WEIXIN_TOKEN",
                    "account_id": "acc",
                }
            }
        }
    }
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(cfg))
    monkeypatch.setenv("CODECLI_WEIXIN_TOKEN", "env_token_123")

    result = load_weixin_channel_config("user_weixin", str(p))

    assert result["token"] == "env_token_123"
