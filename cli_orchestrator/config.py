from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .io_utils import atomic_write_json


DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "config",
    "codecli.json",
)

# 配置文件大小上限，防止把超大或异常文件读入内存。
MAX_CONFIG_SIZE_BYTES = 1024 * 1024  # 1 MB

# HTTP 通道未消费事件的默认每-sender 上限（超出丢最旧并计数）。
DEFAULT_HTTP_MAX_EVENTS_PER_SENDER = 100

DEFAULT_HTTP_CHANNEL_BIND = "127.0.0.1"
DEFAULT_HTTP_CHANNEL_PORT = 8787
DEFAULT_HTTP_MESSAGE_PATH = "/message"
DEFAULT_HTTP_EVENTS_PATH = "/events"
OUTPUT_POLICY_MODES = {"result", "stream"}
OUTPUT_POLICY_COMMAND_MODES = {
    "direct_text",
    "send_command",
    "confirmation",
    "direct_session_target",
    "slash_fallback",
    "provider_init",
}
OUTPUT_POLICY_TEMPLATES = {
    "confirmation",
    "control_input",
    "short_qa",
    "test_command",
    "repo_search",
    "long_task",
}


@dataclass(frozen=True)
class OutputPolicyRule:
    name: str
    mode: str
    provider: str | None = None
    command_mode: str | None = None
    template: str | None = None


def load_config(path: str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    size = os.path.getsize(path)
    if size > MAX_CONFIG_SIZE_BYTES:
        raise ValueError(
            f"Config file too large ({size} bytes > {MAX_CONFIG_SIZE_BYTES}): {path}"
        )
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Config root must be a JSON object: {path}")
    return data


def save_config(config: Mapping[str, Any], path: str = DEFAULT_CONFIG_PATH) -> None:
    atomic_write_json(path, dict(config), ensure_ascii=False, indent=4)


def load_cli_paths(path: str = DEFAULT_CONFIG_PATH) -> dict[str, str]:
    try:
        config = load_config(path)
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return {}
    raw_cli_paths = config.get("cli_path", {})
    if not isinstance(raw_cli_paths, dict):
        return {}
    cli_paths: dict[str, str] = {}
    for key, value in raw_cli_paths.items():
        if isinstance(key, str) and isinstance(value, str) and value.strip():
            cli_paths[key] = value.strip()
    return cli_paths


def _mapping_or_empty(value: Any, path: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"Config '{path}' must be a JSON object.")
    return value


def _non_empty_string(
    value: Any,
    path: str,
    *,
    default: str | None = None,
    allow_empty: bool = False,
) -> str:
    if value is None:
        if default is None:
            raise ValueError(f"Config '{path}' must be a non-empty string.")
        return default
    if not isinstance(value, str):
        raise ValueError(f"Config '{path}' must be a string.")
    normalized = value.strip()
    if normalized:
        return normalized
    if allow_empty:
        return ""
    if default is not None:
        return default
    raise ValueError(f"Config '{path}' must be a non-empty string.")


def _port_number(value: Any, path: str, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Config '{path}' must be an integer port.")
    if value < 1 or value > 65535:
        raise ValueError(f"Config '{path}' must be between 1 and 65535.")
    return value


def _positive_int(value: Any, path: str, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Config '{path}' must be an integer.")
    if value < 1:
        raise ValueError(f"Config '{path}' must be >= 1.")
    return value


def _optional_normalized_string(value: Any, path: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Config '{path}' must be a string.")
    normalized = value.strip().lower()
    if not normalized:
        raise ValueError(f"Config '{path}' must not be empty.")
    return normalized


def _validate_choice(value: str | None, path: str, allowed: set[str]) -> str | None:
    if value is None:
        return None
    if value not in allowed:
        allowed_text = ", ".join(sorted(allowed))
        raise ValueError(f"Config '{path}' must be one of: {allowed_text}.")
    return value


def parse_output_policy_rules(config: Mapping[str, Any]) -> list[OutputPolicyRule]:
    output_policy = _mapping_or_empty(config.get("output_policy"), "output_policy")
    raw_rules = output_policy.get("rules")
    if raw_rules is None:
        return []
    if not isinstance(raw_rules, list):
        raise ValueError("Config 'output_policy.rules' must be an array.")

    rules: list[OutputPolicyRule] = []
    for idx, raw_rule in enumerate(raw_rules):
        path = f"output_policy.rules[{idx}]"
        if not isinstance(raw_rule, Mapping):
            raise ValueError(f"Config '{path}' must be a JSON object.")
        name = _non_empty_string(raw_rule.get("name"), f"{path}.name")
        mode = _validate_choice(
            _optional_normalized_string(raw_rule.get("mode"), f"{path}.mode"),
            f"{path}.mode",
            OUTPUT_POLICY_MODES,
        )
        assert mode is not None
        provider = _optional_normalized_string(
            raw_rule.get("provider"), f"{path}.provider"
        )
        command_mode = _validate_choice(
            _optional_normalized_string(
                raw_rule.get("commandMode"), f"{path}.commandMode"
            ),
            f"{path}.commandMode",
            OUTPUT_POLICY_COMMAND_MODES,
        )
        template = _validate_choice(
            _optional_normalized_string(raw_rule.get("template"), f"{path}.template"),
            f"{path}.template",
            OUTPUT_POLICY_TEMPLATES,
        )
        if provider is None and command_mode is None and template is None:
            raise ValueError(f"Config '{path}' must define at least one selector.")
        rules.append(
            OutputPolicyRule(
                name=name.strip(),
                mode=mode,
                provider=provider,
                command_mode=command_mode,
                template=template,
            )
        )
    return rules


def load_output_policy_rules(path: str = DEFAULT_CONFIG_PATH) -> list[OutputPolicyRule]:
    return parse_output_policy_rules(load_config(path))


def load_http_channel_config(
    name: str, path: str = DEFAULT_CONFIG_PATH
) -> dict[str, Any]:
    config = load_config(path)
    channels = _mapping_or_empty(config.get("channels"), "channels")
    http_channels = _mapping_or_empty(channels.get("http"), "channels.http")
    raw = http_channels.get(name)
    if raw is None:
        raise ValueError(f"HTTP channel '{name}' is not configured.")
    if not isinstance(raw, Mapping):
        raise ValueError(f"Config 'channels.http.{name}' must be a JSON object.")

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(
            f"Config 'channels.http.{name}.enabled' must be true or false."
        )

    bind = _non_empty_string(
        raw.get("bind"),
        f"channels.http.{name}.bind",
        default=DEFAULT_HTTP_CHANNEL_BIND,
    )
    port = _port_number(
        raw.get("port"),
        f"channels.http.{name}.port",
        default=DEFAULT_HTTP_CHANNEL_PORT,
    )
    channel_id = _non_empty_string(
        raw.get("channelId"),
        f"channels.http.{name}.channelId",
        default=name,
    )
    sender_field = _non_empty_string(
        raw.get("senderField"),
        f"channels.http.{name}.senderField",
        default="sender",
    )
    message_field = _non_empty_string(
        raw.get("messageField"),
        f"channels.http.{name}.messageField",
        default="text",
    )
    message_path = _non_empty_string(
        raw.get("messagePath"),
        f"channels.http.{name}.messagePath",
        default=DEFAULT_HTTP_MESSAGE_PATH,
    )
    events_path = _non_empty_string(
        raw.get("eventsPath"),
        f"channels.http.{name}.eventsPath",
        default=DEFAULT_HTTP_EVENTS_PATH,
    )
    if not message_path.startswith("/"):
        raise ValueError(
            f"Config 'channels.http.{name}.messagePath' must start with '/'."
        )
    if not events_path.startswith("/"):
        raise ValueError(
            f"Config 'channels.http.{name}.eventsPath' must start with '/'."
        )

    auth_token = _non_empty_string(
        raw.get("authToken"),
        f"channels.http.{name}.authToken",
        default="",
        allow_empty=True,
    )
    auth_token_env = _non_empty_string(
        raw.get("authTokenEnv"),
        f"channels.http.{name}.authTokenEnv",
        default="",
        allow_empty=True,
    )
    if auth_token_env:
        auth_token = os.getenv(auth_token_env, "").strip()
    if enabled and not auth_token:
        raise ValueError(
            f"Config 'channels.http.{name}' requires 'authToken' or 'authTokenEnv' when enabled."
        )
    if enabled and auth_token == "CHANGE_ME":
        raise ValueError(
            f"Config 'channels.http.{name}.authToken' is still the placeholder 'CHANGE_ME'; "
            "set a strong token (or use authTokenEnv) before enabling the HTTP channel."
        )

    events_store_path = _non_empty_string(
        raw.get("eventsStorePath"),
        f"channels.http.{name}.eventsStorePath",
        default="",
        allow_empty=True,
    )
    max_events_per_sender = _positive_int(
        raw.get("maxEventsPerSender"),
        f"channels.http.{name}.maxEventsPerSender",
        default=DEFAULT_HTTP_MAX_EVENTS_PER_SENDER,
    )

    return {
        "name": name,
        "enabled": enabled,
        "bind": bind,
        "port": port,
        "channel_id": channel_id,
        "sender_field": sender_field,
        "message_field": message_field,
        "message_path": message_path,
        "events_path": events_path,
        "auth_token": auth_token,
        "auth_token_env": auth_token_env,
        "events_store_path": events_store_path,
        "max_events_per_sender": max_events_per_sender,
    }


DEFAULT_WEIXIN_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_WEIXIN_STATE_DIR = "sessions/weixin"


def load_weixin_channel_config(
    name: str, path: str = DEFAULT_CONFIG_PATH
) -> dict[str, Any]:
    config = load_config(path)
    channels = _mapping_or_empty(config.get("channels"), "channels")
    weixin_channels = _mapping_or_empty(channels.get("weixin"), "channels.weixin")
    raw = weixin_channels.get(name)
    if raw is None:
        raise ValueError(f"Weixin channel '{name}' is not configured.")
    if not isinstance(raw, Mapping):
        raise ValueError(f"Config 'channels.weixin.{name}' must be a JSON object.")

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(
            f"Config 'channels.weixin.{name}.enabled' must be true or false."
        )

    token = str(raw.get("token", "") or "")
    token_env = str(raw.get("tokenEnv", "") or "").strip()
    if token_env:
        token = os.getenv(token_env, "").strip()
    account_id = str(raw.get("account_id", "") or "")
    base_url = _non_empty_string(
        raw.get("base_url"),
        f"channels.weixin.{name}.base_url",
        default=DEFAULT_WEIXIN_BASE_URL,
    )
    state_dir = _non_empty_string(
        raw.get("state_dir"),
        f"channels.weixin.{name}.state_dir",
        default=DEFAULT_WEIXIN_STATE_DIR,
    )

    return {
        "name": name,
        "enabled": enabled,
        "token": token,
        "account_id": account_id,
        "base_url": base_url,
        "state_dir": state_dir,
    }
