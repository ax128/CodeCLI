from __future__ import annotations

import hmac
import os
import shlex
import time


MESSAGE_VERIFY_PREFIX = "/auth"
MESSAGE_VERIFY_TTL_SECONDS = 2 * 60 * 60


class MessageGateMixin:
    @staticmethod
    def _normalize_command_name(value: str) -> str:
        return value.lower().split("@")[0]

    def _get_message_gate_config(self) -> dict:
        security = self.cfg.get("security")
        if isinstance(security, dict):
            verification = security.get("verification")
            if isinstance(verification, dict):
                return verification
        raw = self.cfg.get("messageVerification")
        return raw if isinstance(raw, dict) else {}

    def _get_message_gate_prefix(self) -> str:
        cfg = self._get_message_gate_config()
        prefix = cfg.get("prefix")
        if not isinstance(prefix, str) or not prefix.strip():
            return MESSAGE_VERIFY_PREFIX
        normalized = prefix.strip()
        return normalized if normalized.startswith("/") else f"/{normalized}"

    def _get_message_gate_password(self) -> str:
        cfg = self._get_message_gate_config()
        env_name = cfg.get("passwordEnv") or cfg.get("password_env")
        if isinstance(env_name, str) and env_name.strip():
            env_value = os.getenv(env_name.strip(), "")
            if env_value:
                return env_value
        password = cfg.get("password")
        return password if isinstance(password, str) else ""

    def _get_message_gate_ttl_seconds(self) -> int:
        cfg = self._get_message_gate_config()
        ttl = cfg.get("ttlSeconds", cfg.get("ttl_seconds", MESSAGE_VERIFY_TTL_SECONDS))
        try:
            ttl_value = int(ttl)
        except (TypeError, ValueError):
            ttl_value = MESSAGE_VERIFY_TTL_SECONDS
        return ttl_value if ttl_value > 0 else MESSAGE_VERIFY_TTL_SECONDS

    def _get_message_gate_startup_grace_seconds(self) -> int:
        cfg = self._get_message_gate_config()
        grace = cfg.get("startupGraceSeconds", cfg.get("startup_grace_seconds", 0))
        try:
            grace_value = int(grace)
        except (TypeError, ValueError):
            grace_value = 0
        return max(grace_value, 0)

    def _message_gate_enabled(self) -> bool:
        cfg = self._get_message_gate_config()
        if cfg.get("enabled") is False:
            return False
        return bool(self._get_message_gate_password())

    @staticmethod
    def _now_ts() -> float:
        return time.time()

    def _is_message_gate_startup_grace_active(self) -> bool:
        grace_seconds = self._get_message_gate_startup_grace_seconds()
        if grace_seconds <= 0:
            return False
        return self._now_ts() < (self._boot_time + grace_seconds)

    def _is_message_gate_verified(self, channel_key: str) -> bool:
        if self._is_message_gate_startup_grace_active():
            return True
        return self._message_gate_valid_until.get(channel_key, 0) > self._now_ts()

    def _mark_message_gate_verified(self, channel_key: str) -> None:
        self._message_gate_valid_until[channel_key] = self._now_ts() + self._get_message_gate_ttl_seconds()

    def _refresh_message_gate_verified(self, channel_key: str) -> None:
        if channel_key.startswith("tool:"):
            return
        if not self._message_gate_enabled():
            return
        if self._is_message_gate_startup_grace_active():
            self._mark_message_gate_verified(channel_key)
            return
        if self._message_gate_valid_until.get(channel_key, 0) > self._now_ts():
            self._mark_message_gate_verified(channel_key)

    def _parse_message_gate_attempt(self, text: str) -> list[str] | None:
        try:
            parts = shlex.split(text)
        except ValueError:
            return None
        if not parts:
            return None
        if self._normalize_command_name(parts[0]) != self._normalize_command_name(self._get_message_gate_prefix()):
            return None
        return parts

    def _check_message_gate(self, text: str, channel_key: str, reply_fn) -> bool:
        if channel_key.startswith("tool:"):
            return False
        if not self._message_gate_enabled():
            return False

        parts = self._parse_message_gate_attempt(text)
        if parts is not None:
            attempted_password = parts[1] if len(parts) >= 2 else ""
            if attempted_password and hmac.compare_digest(attempted_password, self._get_message_gate_password()):
                self._mark_message_gate_verified(channel_key)
                reply_fn("验证成功")
            else:
                reply_fn("验证失败")
            return True

        if self._is_message_gate_verified(channel_key):
            return False

        reply_fn(f"请先验证：发送 {self._get_message_gate_prefix()} <密码>")
        return True
