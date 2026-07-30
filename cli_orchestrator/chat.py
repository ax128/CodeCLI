"""
Chat layer — 统一对话接口，支持本地 CLI、Telegram、HTTP 与 Tool 四种通道。

所有指令都支持 [id] 指定 session，省略则使用当前活跃 session。
Telegram 仅对已知 /命令 走控制路由；未知 /... 会按原文回退到当前活跃会话。
Telegram 默认采用 clean-result delivery：发送任务后不回即时 `[session N] sent`，只在 turn 完成或确认/终态节点回有效结果。
输出策略优先级固定为：`/send --output` 单次 override > `/mode` session 默认 > automatic policy > 系统默认 `result`。
automatic policy 当前会在高置信的测试、全局搜索和明显长任务上自动放大到 `stream`；短问答、控制输入和普通短任务继续保持 `result` 或默认回退。
`/status`、`/info` 与 Tool structured response 会暴露 default/effective output 及其来源；`output_policy.rules` 可按 provider / commandMode / template 扩展 automatic policy。
`/watch` 仍是显式开启的高噪声实时输出；automatic policy 只决定当前 turn 的 preview 粒度，不会替代 `/watch`。CLI 与 Tool 继续保留即时发送确认，不受 Telegram 静默策略影响。

快捷启动:  /claude /cursor /codex /opencode /bash [cwd]
Cursor 专用: /cursor-plan /cursor-ask /cursor-resume /cursor-worktree /cursor-ls /cursor-models /cursor-model
通用启动:  /start <tool|command...> [--cwd path]
快捷发送:  /1 text → session 1, /2 text → session 2, 直接打字 → 当前会话
输出控制:  /send [id|#id] [--output result|stream] <text>, /send [id] -- <text>, /mode [id] [result|stream]
确认操作:  /y /a (yes), /n /q (no)
常用按键:  /enter /esc /tab /up /down /space /key <name>
状态查看:  /s /o /screen /l /all /logs
监控推送:  /watch [id], /unwatch [id]
会话归属:  /owner [id], /claim [id], /handoff [id]
会话管理:  /use /i /r /stop [id] /stopall /kill [id|all]
工作目录:  /cd /pwd /ls [--all] /paths /pathadd /pathdel /pathclear
文件相关:  /cat <file> [from N] [grep pattern], /file <path> <password> (Telegram only)
系统管理:  /info /ping /help /reboot /exit
"""

import asyncio
import html
import json
import os
import re
import shlex
import threading
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from .chat_features import (
    ChatFileMixin,
    ChatHelpMixin,
    ChatProviderMixin,
    MessageGateMixin,
    WorkedPathMixin,
)
from .channels import (
    ChannelContext,
    ChannelRegistry,
    ToolReplyBuffer,
    _callable_accepts_keyword,
    infer_channel_kind,
)
from .command_dispatch import BARE_COMMANDS, handle_command, is_known_command_text
from .config import (
    DEFAULT_CONFIG_PATH,
    load_config,
    load_http_channel_config,
    load_weixin_channel_config,
    parse_output_policy_rules,
    save_config,
)
from .weixin_channel import (
    WeixinApiClient,
    WeixinMonitor,
    MAX_MSG_LEN as _WX_MAX_MSG_LEN,
)
from .weixin_auth import (
    start_login as _wx_start_login,
    wait_for_login as _wx_wait_for_login,
    render_qr_terminal as _wx_render_qr,
    save_credentials_to_config as _wx_save_creds,
)
from .http_channel import HTTPChannel
from .manager import SessionManager
from .protocol import (
    AgentError,
    AgentErrorCategory,
    AgentErrorCode,
    AgentErrorException,
    agent_error_from_exception,
)
from .telegram_bot import TelegramBot
from .logger import audit_extra, logger
from .tool_runtime import (
    tool_action_from_input,
    tool_kind_from_action,
    tool_next_suggested_commands,
    tool_next_suggested_reason,
)

CONFIG_PATH = DEFAULT_CONFIG_PATH

# Message center: cap and TTL for pending sends to avoid unbounded growth
PENDING_SENDS_MAX = 500
PENDING_SENDS_TTL_SECONDS = 30 * 60  # 30 minutes
# After this many consecutive delivery failures, drop the pending so it stops
# blocking the head of the queue and starving later replies for the same session.
PENDING_SEND_MAX_DELIVERY_FAILURES = 3
# Ephemeral per-sender/per-user channel state (HTTP sender, WeChat user) is bounded so
# long-running instances don't grow memory/registrations without limit.
EPHEMERAL_CHANNEL_MAX_ENTRIES = 256
EPHEMERAL_CHANNEL_IDLE_TTL_SECONDS = 60 * 60  # 1 hour
DEFAULT_OUTPUT_MODE = "result"
OUTPUT_MODES = ("result", "stream")

# TUI/run 状态行，通知预览中过滤掉以突出实际回复（opencode + cursor 等）
_PREVIEW_SKIP_PATTERN = re.compile(
    r"^(?:Thinking\.\.\.|Thinking:|Working\.\.\.|Reading file\.\.\.|Generating\.\.\.|"
    r"Building (?:tool call|command)\.\.\.|Preparing (?:prompt|edit|write|patch)\.\.\.|"
    r"Finding files\.\.\.|Searching (?:content|code)\.\.\.|Listing directory\.\.\.|"
    r"Waiting for tool response\.\.\.|Writing fetch\.\.\.|Summarizing|Done|Step finished:\s*\w+|"
    r"Task completed)$",
    re.IGNORECASE,
)


def _shorten_dir(path: str) -> str:
    """把超过两级的工作目录缩略为 .../parent/current，避免 /info 输出过长。"""
    normalized = str(path).replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    if len(parts) <= 2:
        return str(path)
    return ".../" + "/".join(parts[-2:])


def _clean_tool_preview(text: str, limit: int = 1200) -> str:
    """去掉状态行（Thinking.../Task completed/Done 等），只保留实际回复用于通知预览。"""
    if not text or not text.strip():
        return text
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _PREVIEW_SKIP_PATTERN.match(stripped):
            continue
        lines.append(line.rstrip())
    out = "\n".join(lines).strip()
    if limit > 0 and len(out) > limit:
        out = out[-limit:].lstrip()
        if out and not out.startswith("\n"):
            out = "…\n" + out
    # 如果所有行都是状态行（Thinking.../Done 等），返回空而非原始文本的截断，
    # 避免把纯状态行当作有效回复投递给用户
    return out


def _split_text(text: str, max_len: int) -> list[str]:
    """按行边界拆分文本，每段不超过 max_len 字符。"""
    if len(text) <= max_len:
        return [text]
    parts: list[str] = []
    while text:
        if len(text) <= max_len:
            parts.append(text)
            break
        cut = text.rfind("\n", 0, max_len)
        if cut <= 0:
            cut = max_len
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return parts


def _log_deliver_to_user(session_id: int, channel_key: str, content: str) -> None:
    """Record metadata for a delivered user-visible message without persisting its body."""
    if not content:
        return
    logger.info(
        "deliver_to_user session_id=%s channel=%s message_length=%s",
        session_id,
        channel_key,
        len(content),
        extra=audit_extra(session_id=session_id),
    )


def _summarize_inbound_message_for_log(text: str) -> str:
    """Summarize inbound text for logs without persisting message content."""
    stripped = text.strip()
    if not stripped:
        return "kind=empty len=0"
    try:
        parts = shlex.split(stripped)
    except ValueError:
        kind = "command" if stripped.startswith("/") else "text"
        return f"kind={kind} len={len(stripped)} parse=invalid"
    if not parts:
        return f"kind=text len={len(stripped)}"
    first = parts[0]
    if first.startswith("/"):
        command = first.lower().split("@")[0]
        return f"kind=command command={command} argc={max(len(parts) - 1, 0)} len={len(stripped)}"
    return f"kind=text len={len(stripped)}"


_STATE_ICON = {
    "need_confirmation": "❓",
    "completed": "✅",
    "idle": "💤",
    "error": "❌",
    "stopped": "⏹",
}

_STATE_MSG = {
    "need_confirmation": "needs confirmation",
    "completed": "task completed",
    "idle": "idle, ready for input",
    "error": "encountered an error",
    "stopped": "process stopped",
}

_AUTOMATIC_STREAM_COMMANDS = {"pytest", "rg", "ripgrep", "find"}
_AUTOMATIC_SEARCH_PREFIXES = ("grep -r", "grep -R", "git grep")
_AUTOMATIC_TEST_SUBCOMMANDS = {"npm", "pnpm", "yarn", "bun", "cargo", "go"}
_AUTOMATIC_RESULT_PREFIXES = (
    "explain ",
    "explain:",
    "summarize ",
    "summary ",
    "review ",
    "why ",
    "what ",
    "解释",
    "解释一下",
    "总结",
    "看看",
    "看下",
)
_AUTOMATIC_RESULT_KEYWORDS = (
    "只修",
    "只改",
    "不要跑全量",
    "不要全量",
    "single file",
    "one file",
)
_AUTOMATIC_STREAM_PHRASES = (
    "run full test suite",
    "run all tests",
    "run the full test suite",
    "search the whole repo",
    "search the repository",
    "repo-wide search",
    "全仓搜索",
    "全局搜索",
    "搜索整个仓库",
    "整个仓库里",
    "跑所有测试",
    "完整构建",
    "全量检查",
)


@dataclass
class PendingSend:
    """Record of a user message sent to CLI; used for turn-response delivery and dedup."""

    msg_id: str
    channel_key: str
    session_id: int
    payload: str
    sent_at: float
    output_mode: str = field(default=DEFAULT_OUTPUT_MODE)
    output_source: str = field(default="default")
    output_rule_name: str | None = field(default=None)
    delivered: bool = field(default=False)
    fail_count: int = field(default=0)


@dataclass
class SessionOwnership:
    """Chat-layer routing policy for a shared session."""

    control_channel_key: str | None
    result_channel_key: str | None
    claimable: bool = field(default=False)


@dataclass(frozen=True)
class OutputDecision:
    """Resolved output policy for a single turn or session view."""

    mode: str
    source: str
    rule_name: str | None = None


@dataclass(frozen=True)
class OutputPolicyContext:
    provider: str | None
    command_mode: str
    channel_kind: str


class Chat(
    ChatHelpMixin, ChatFileMixin, ChatProviderMixin, MessageGateMixin, WorkedPathMixin
):
    def __init__(self, config_path: str = CONFIG_PATH, boot_ts: str | None = None):
        self._config_path = config_path
        try:
            self.cfg = load_config(config_path)
            self._output_policy_rules = parse_output_policy_rules(self.cfg)
        except FileNotFoundError:
            raise SystemExit(f"Config not found: {config_path}")
        except json.JSONDecodeError as e:
            raise SystemExit(f"Invalid config JSON in {config_path}: {e}")
        except ValueError as e:
            raise SystemExit(str(e))
        self.mgr = SessionManager(boot_ts=boot_ts)
        self._active: dict[str, int] = {}
        self._channels = ChannelRegistry()
        self._http_channels: dict[str, HTTPChannel] = {}
        self._telegram_bots: dict[str, TelegramBot] = {}
        self._weixin_monitors: dict[str, "WeixinMonitor"] = {}
        self._message_gate_valid_until: dict[str, float] = {}
        self._tool_reply_buffers: dict[str, ToolReplyBuffer] = {}
        self._tool_channel_locks: dict[str, threading.Lock] = {}
        self._tool_registry_lock = threading.Lock()
        self._tool_loop: asyncio.AbstractEventLoop | None = None
        self._tool_loop_thread: threading.Thread | None = None
        self._tool_loop_ready = threading.Event()
        self._tool_shutdown_event: asyncio.Event | None = None
        self._work_dir = os.path.normpath(
            os.getcwd()
        )  # default working dir for new sessions
        self._boot_ts = boot_ts or ""
        self._boot_time = time.time()  # 用于 startup grace 校验窗口
        self._ensure_worked_path(self._work_dir)

        # /cat 待确认状态：channel_key → {"path": str, "total": int}
        # 当文件超过 100 行时暂存，等用户选择 y/from N/grep pattern
        self._pending_cat: dict[str, dict] = {}

        # Message center: pending sends for turn-response delivery (only records after mgr.send succeeds)
        self._pending_sends: list[PendingSend] = []
        self._pending_sends_lock = threading.Lock()
        self._next_msg_id = 0
        self._session_ownership: dict[int, SessionOwnership] = {}
        self._session_output_modes: dict[int, str] = {}

        # Register state change and turn-complete notification
        self.mgr.set_notify(self._on_state_change)
        self.mgr.set_watch_notify(self._on_watch_output)
        self.mgr.set_turn_complete_notify(self._on_turn_complete)

    def _save_config(self):
        """Write current self.cfg back to config file."""
        try:
            save_config(self.cfg, self._config_path)
            logger.info("config saved: %s", self._config_path)
        except OSError as e:
            logger.error("config save failed: %s", e)

    def _register_channel(
        self, channel_key: str, reply_fn, is_tg: bool | None = None, **capabilities
    ) -> None:
        self._channels.register(channel_key, reply_fn, is_tg=is_tg, **capabilities)

    def _unregister_channel(self, channel_key: str) -> None:
        self._channels.unregister(channel_key)
        self._active.pop(channel_key, None)
        for ownership in self._session_ownership.values():
            updated = False
            if ownership.control_channel_key == channel_key:
                ownership.control_channel_key = None
                updated = True
            if ownership.result_channel_key == channel_key:
                ownership.result_channel_key = None
                updated = True
            if (
                updated
                and ownership.control_channel_key is None
                and ownership.result_channel_key is None
            ):
                ownership.claimable = True

    def _channel_context(
        self,
        channel_key: str,
        *,
        reply_fn=None,
        is_tg: bool | None = None,
    ) -> ChannelContext:
        ctx = self._channels.get(channel_key)
        if ctx is not None:
            return ctx

        fallback_reply = reply_fn or (lambda text, **kwargs: None)
        kind = infer_channel_kind(channel_key, is_tg=bool(is_tg))
        metadata: dict[str, str] = {}
        if kind == "telegram" and ":" in channel_key:
            metadata["chat_name"] = channel_key.split(":", 1)[1]
        return ChannelContext(
            reply_fn=fallback_reply,
            kind=kind,
            supports_parse_mode=kind == "telegram"
            and _callable_accepts_keyword(fallback_reply, "parse_mode"),
            supports_reply_markup=kind == "telegram"
            and _callable_accepts_keyword(fallback_reply, "reply_markup"),
            allow_unknown_slash_fallback=kind == "telegram",
            allow_file_transfer=kind == "telegram",
            quiet_direct_send_ack=kind == "telegram",
            metadata=metadata,
        )

    def _channel_kind(
        self, channel_key: str, *, reply_fn=None, is_tg: bool | None = None
    ) -> str:
        return self._channel_context(channel_key, reply_fn=reply_fn, is_tg=is_tg).kind

    def _channel_allows_unknown_slash_fallback(
        self,
        channel_key: str,
        *,
        reply_fn=None,
        is_tg: bool | None = None,
    ) -> bool:
        return self._channel_context(
            channel_key, reply_fn=reply_fn, is_tg=is_tg
        ).allow_unknown_slash_fallback

    def _channel_allows_file_transfer(
        self,
        channel_key: str,
        *,
        reply_fn=None,
        is_tg: bool | None = None,
    ) -> bool:
        return self._channel_context(
            channel_key, reply_fn=reply_fn, is_tg=is_tg
        ).allow_file_transfer

    def _channel_quiet_direct_send_ack(
        self,
        channel_key: str,
        *,
        reply_fn=None,
        is_tg: bool | None = None,
    ) -> bool:
        return self._channel_context(
            channel_key, reply_fn=reply_fn, is_tg=is_tg
        ).quiet_direct_send_ack

    def _channel_chat_name(
        self,
        channel_key: str,
        *,
        reply_fn=None,
        is_tg: bool | None = None,
    ) -> str | None:
        ctx = self._channel_context(channel_key, reply_fn=reply_fn, is_tg=is_tg)
        chat_name = ctx.metadata.get("chat_name")
        if isinstance(chat_name, str) and chat_name.strip():
            return chat_name.strip()
        if ctx.kind == "telegram" and ":" in channel_key:
            return channel_key.split(":", 1)[1]
        return None

    def _send_channel_message(
        self,
        channel_key: str,
        text: str,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
    ) -> None:
        ctx = self._channels.get(channel_key)
        if not ctx:
            return
        kwargs: dict[str, object] = {}
        if parse_mode and ctx.supports_parse_mode:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None and ctx.supports_reply_markup:
            kwargs["reply_markup"] = reply_markup
        if kwargs:
            ctx.reply_fn(text, **kwargs)
            return
        ctx.reply_fn(text)

    def _reply_channel_message(
        self,
        channel_key: str,
        reply_fn,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
        is_tg: bool | None = None,
    ) -> None:
        registered = self._channels.get(channel_key)
        if registered is not None:
            self._send_channel_message(
                channel_key,
                text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
            return
        ctx = self._channel_context(channel_key, reply_fn=reply_fn, is_tg=is_tg)
        kwargs: dict[str, object] = {}
        if parse_mode and ctx.supports_parse_mode:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None and ctx.supports_reply_markup:
            kwargs["reply_markup"] = reply_markup
        if kwargs:
            reply_fn(text, **kwargs)
            return
        reply_fn(text)

    def _channels_with_pending_for_session(self, sid: int) -> set[str]:
        """Channels that have undelivered pending sends for this session (they get content via _on_turn_complete only)."""
        with self._pending_sends_lock:
            return {
                p.channel_key
                for p in self._pending_sends
                if p.session_id == sid and not p.delivered
            }

    def _oldest_pending_send(self, sid: int) -> PendingSend | None:
        with self._pending_sends_lock:
            undelivered = [
                pending
                for pending in self._pending_sends
                if pending.session_id == sid and not pending.delivered
            ]
        if not undelivered:
            return None
        return min(undelivered, key=lambda pending: pending.sent_at)

    @staticmethod
    def _normalize_output_mode(output_mode: str | None) -> str | None:
        if output_mode is None:
            return None
        normalized = output_mode.strip().lower()
        if normalized not in OUTPUT_MODES:
            raise ValueError(
                f"Invalid output mode: {output_mode}. Expected: result, stream."
            )
        return normalized

    def _get_session_output_mode(self, sid: int) -> str:
        mode = self._session_output_modes.get(sid)
        if mode is not None:
            return mode
        persisted_mode, persisted_explicit = self._load_persisted_session_output_mode(
            sid
        )
        if persisted_explicit and persisted_mode is not None:
            self._session_output_modes[sid] = persisted_mode
            return persisted_mode
        if persisted_mode is not None:
            return persisted_mode
        return DEFAULT_OUTPUT_MODE

    def _load_persisted_session_output_mode(self, sid: int) -> tuple[str | None, bool]:
        get_session = getattr(self.mgr, "get_session", None)
        if callable(get_session):
            try:
                info = get_session(sid)
            except KeyError:
                return None, False
            try:
                stored_mode = self._normalize_output_mode(info.get("output_mode"))
            except ValueError:
                return None, False
            explicit = bool(info.get("output_mode_explicit"))
            return stored_mode, explicit
        return None, False

    def _set_session_output_mode(self, sid: int, output_mode: str) -> str:
        normalized = self._normalize_output_mode(output_mode)
        assert normalized is not None
        self._session_output_modes[sid] = normalized
        update_output_mode = getattr(self.mgr, "update_session_output_mode", None)
        if callable(update_output_mode):
            try:
                update_output_mode(sid, normalized, explicit=True)
            except TypeError as e:
                if "explicit" not in str(e):
                    raise
                update_output_mode(sid, normalized)
        return normalized

    def _clear_session_output_mode(self, sid: int) -> None:
        self._session_output_modes.pop(sid, None)
        update_output_mode = getattr(self.mgr, "update_session_output_mode", None)
        if callable(update_output_mode):
            try:
                update_output_mode(sid, DEFAULT_OUTPUT_MODE, explicit=False)
            except TypeError as e:
                if "explicit" not in str(e):
                    raise

    def _move_session_output_mode(self, old_sid: int, new_sid: int) -> None:
        output_mode = self._session_output_modes.pop(old_sid, None)
        if output_mode is None:
            output_mode = self._get_session_output_mode(old_sid)
            if output_mode == DEFAULT_OUTPUT_MODE:
                return
        self._session_output_modes[new_sid] = output_mode
        update_output_mode = getattr(self.mgr, "update_session_output_mode", None)
        if callable(update_output_mode):
            try:
                update_output_mode(new_sid, output_mode, explicit=True)
            except TypeError as e:
                if "explicit" not in str(e):
                    raise
                update_output_mode(new_sid, output_mode)

    def _get_session_output_decision(self, sid: int) -> OutputDecision:
        if sid in self._session_output_modes:
            return OutputDecision(
                mode=self._session_output_modes[sid], source="session"
            )
        persisted_mode, persisted_explicit = self._load_persisted_session_output_mode(
            sid
        )
        if persisted_explicit and persisted_mode is not None:
            self._session_output_modes[sid] = persisted_mode
            return OutputDecision(mode=persisted_mode, source="session")
        return OutputDecision(mode=DEFAULT_OUTPUT_MODE, source="default")

    @staticmethod
    def _output_source_label(decision: OutputDecision) -> str:
        if decision.rule_name:
            return f"{decision.source}:{decision.rule_name}"
        return decision.source

    def _format_output_decision(self, decision: OutputDecision) -> str:
        return f"{decision.mode} (source: {self._output_source_label(decision)})"

    def _format_session_output_decision(
        self, sid: int, decision: OutputDecision
    ) -> str:
        return f"session {sid} ({decision.mode}, source: {self._output_source_label(decision)})"

    def _get_output_policy_context(
        self,
        sid: int,
        channel_key: str,
        *,
        command_mode: str,
    ) -> OutputPolicyContext:
        provider = None
        try:
            status = self.mgr.get_status(sid)
        except KeyError:
            status = None
        if status is not None:
            raw_provider = status.get("tool") or status.get("command")
            if isinstance(raw_provider, str) and raw_provider.strip():
                provider = raw_provider.strip().lower()
        return OutputPolicyContext(
            provider=provider,
            command_mode=command_mode,
            channel_kind=self._channel_kind(channel_key),
        )

    def _detect_output_policy_templates(self, payload: str) -> set[str]:
        normalized, parts, compact = self._automatic_payload_parts(payload)
        if not normalized:
            return set()

        templates: set[str] = set()
        first = parts[0] if parts else ""

        if normalized in {"y", "n"}:
            templates.add("confirmation")
        if normalized.startswith("/"):
            templates.add("control_input")
        if (
            any(normalized.startswith(prefix) for prefix in _AUTOMATIC_RESULT_PREFIXES)
            or any(keyword in compact for keyword in _AUTOMATIC_RESULT_KEYWORDS)
            or parts[:2] == ["git", "status"]
        ):
            templates.add("short_qa")

        if first in _AUTOMATIC_STREAM_COMMANDS:
            templates.add("test_command" if first == "pytest" else "repo_search")
        if first == "python" and "pytest" in parts[1:]:
            templates.add("test_command")
        if first in _AUTOMATIC_TEST_SUBCOMMANDS and "test" in parts[1:]:
            templates.add("test_command")
        if normalized.startswith(_AUTOMATIC_SEARCH_PREFIXES):
            templates.add("repo_search")
        if "搜索" in compact and ("仓库" in compact or "全局" in compact):
            templates.add("repo_search")
        if any(phrase in normalized for phrase in _AUTOMATIC_STREAM_PHRASES):
            templates.add("long_task")
            if "search" in normalized or "搜索" in normalized:
                templates.add("repo_search")
            if "test" in normalized or "测试" in normalized:
                templates.add("test_command")
        return templates

    @staticmethod
    def _rule_matches_policy_context(
        rule, context: OutputPolicyContext, templates: set[str]
    ) -> bool:
        if rule.provider and rule.provider != context.provider:
            return False
        if rule.command_mode and rule.command_mode != context.command_mode:
            return False
        if rule.template and rule.template not in templates:
            return False
        return True

    def _resolve_builtin_automatic_output_decision(
        self, payload: str
    ) -> OutputDecision | None:
        templates = self._detect_output_policy_templates(payload)
        if "confirmation" in templates:
            return OutputDecision(
                mode="result", source="automatic", rule_name="builtin:confirmation"
            )
        if "control_input" in templates:
            return OutputDecision(
                mode="result", source="automatic", rule_name="builtin:control_input"
            )
        if "short_qa" in templates:
            return OutputDecision(
                mode="result", source="automatic", rule_name="builtin:short_qa"
            )
        if "repo_search" in templates:
            return OutputDecision(
                mode="stream", source="automatic", rule_name="builtin:repo_search"
            )
        if "test_command" in templates:
            return OutputDecision(
                mode="stream", source="automatic", rule_name="builtin:test_command"
            )
        if "long_task" in templates:
            return OutputDecision(
                mode="stream", source="automatic", rule_name="builtin:long_task"
            )
        return None

    @staticmethod
    def _automatic_payload_parts(payload: str) -> tuple[str, list[str], str]:
        normalized = " ".join(payload.strip().lower().split())
        if not normalized:
            return "", [], ""
        try:
            parts = [part.lower() for part in shlex.split(payload)]
        except ValueError:
            parts = normalized.split()
        compact = normalized.replace(" ", "")
        return normalized, parts, compact

    def _matches_automatic_result_guard(self, payload: str) -> bool:
        templates = self._detect_output_policy_templates(payload)
        return bool({"confirmation", "control_input", "short_qa"} & templates)

    def _matches_automatic_stream_rule(self, payload: str) -> bool:
        templates = self._detect_output_policy_templates(payload)
        return bool({"repo_search", "test_command", "long_task"} & templates)

    def _resolve_automatic_output_decision(
        self,
        sid: int,
        payload: str,
        channel_key: str,
        *,
        command_mode: str = "direct_text",
    ) -> OutputDecision | None:
        context = self._get_output_policy_context(
            sid, channel_key, command_mode=command_mode
        )
        templates = self._detect_output_policy_templates(payload)
        for rule in self._output_policy_rules:
            if self._rule_matches_policy_context(rule, context, templates):
                return OutputDecision(
                    mode=rule.mode,
                    source="automatic",
                    rule_name=f"config:{rule.name}",
                )
        if command_mode == "direct_text":
            automatic_mode = self._resolve_automatic_output_mode(
                sid, payload, channel_key
            )
        else:
            automatic_mode = self._resolve_automatic_output_mode(
                sid,
                payload,
                channel_key,
                command_mode=command_mode,
            )
        normalized_mode = self._normalize_output_mode(automatic_mode)
        if normalized_mode is None:
            return None
        builtin_decision = self._resolve_builtin_automatic_output_decision(payload)
        if builtin_decision is not None and builtin_decision.mode == normalized_mode:
            return builtin_decision
        return OutputDecision(mode=normalized_mode, source="automatic")

    def _resolve_automatic_output_mode(
        self,
        sid: int,
        payload: str,
        channel_key: str,
        *,
        command_mode: str = "direct_text",
    ) -> str | None:
        """Compatibility seam that exposes the resolved automatic mode only."""
        decision = self._resolve_builtin_automatic_output_decision(payload)
        return decision.mode if decision is not None else None

    def _get_effective_output_decision(self, sid: int) -> OutputDecision:
        pending = self._oldest_pending_send(sid)
        if pending is not None:
            return OutputDecision(
                mode=pending.output_mode,
                source=pending.output_source,
                rule_name=pending.output_rule_name,
            )
        return self._get_session_output_decision(sid)

    def _get_effective_output_mode(self, sid: int) -> str:
        return self._get_effective_output_decision(sid).mode

    def _resolve_output_mode(
        self,
        sid: int,
        output_mode: str | None = None,
        *,
        payload: str = "",
        channel_key: str = "",
        command_mode: str = "direct_text",
    ) -> OutputDecision:
        normalized = self._normalize_output_mode(output_mode)
        if normalized is not None:
            return OutputDecision(mode=normalized, source="explicit")

        session_decision = self._get_session_output_decision(sid)
        if session_decision.source == "session":
            return session_decision

        automatic_decision = self._resolve_automatic_output_decision(
            sid,
            payload,
            channel_key,
            command_mode=command_mode,
        )
        if automatic_decision is not None:
            return automatic_decision

        return OutputDecision(mode=DEFAULT_OUTPUT_MODE, source="default")

    def _get_session_ownership(self, sid: int) -> SessionOwnership | None:
        return self._session_ownership.get(sid)

    def _set_session_owner(
        self,
        sid: int,
        channel_key: str,
        *,
        result_channel_key: str | None = None,
        claimable: bool = False,
    ) -> SessionOwnership:
        ownership = SessionOwnership(
            control_channel_key=channel_key,
            result_channel_key=result_channel_key or channel_key,
            claimable=claimable,
        )
        self._session_ownership[sid] = ownership
        return ownership

    def _clear_session_ownership(self, sid: int) -> None:
        self._session_ownership.pop(sid, None)

    def _move_session_ownership(self, old_sid: int, new_sid: int) -> None:
        ownership = self._session_ownership.pop(old_sid, None)
        if ownership is not None:
            self._session_ownership[new_sid] = ownership

    def _claim_session(self, sid: int, channel_key: str) -> SessionOwnership:
        ownership = self._session_ownership.get(sid)
        if ownership is None:
            return self._set_session_owner(sid, channel_key)
        if ownership.control_channel_key == channel_key and not ownership.claimable:
            return ownership
        if ownership.control_channel_key is None or ownership.claimable:
            return self._set_session_owner(sid, channel_key)
        raise RuntimeError(
            f"Session {sid} is owned by {ownership.control_channel_key}. Use /handoff first."
        )

    def _handoff_session(self, sid: int) -> SessionOwnership:
        ownership = SessionOwnership(
            control_channel_key=None,
            result_channel_key=None,
            claimable=True,
        )
        self._session_ownership[sid] = ownership
        return ownership

    def _default_notification_channels(self, sid: int) -> list[str]:
        ownership = self._session_ownership.get(sid)
        if ownership is None:
            return [channel_key for channel_key, _ in self._channels.items()]
        targets: list[str] = []
        seen: set[str] = set()
        for channel_key in (
            ownership.control_channel_key,
            ownership.result_channel_key,
        ):
            if not channel_key or channel_key in seen:
                continue
            if self._channels.get(channel_key) is None:
                continue
            targets.append(channel_key)
            seen.add(channel_key)
        if targets:
            return targets
        return [channel_key for channel_key, _ in self._channels.items()]

    def _ownership_lines(self, sid: int) -> list[str]:
        ownership = self._session_ownership.get(sid)
        owner = (
            ownership.control_channel_key
            if ownership and ownership.control_channel_key
            else "(none)"
        )
        result_owner = (
            ownership.result_channel_key
            if ownership and ownership.result_channel_key
            else "(none)"
        )
        claimable = "yes" if ownership is None or ownership.claimable else "no"
        return [
            f"Owner: {owner}",
            f"Result owner: {result_owner}",
            f"Claimable: {claimable}",
        ]

    def _on_state_change(self, sid: int, old_state: str, new_state: str, status: dict):
        """Push notification when session state changes to something notable."""
        if not self._channels:
            logger.warning(
                "notify: no channels registered, session %s %s -> %s",
                sid,
                old_state,
                new_state,
            )
            return
        channels_with_pending = self._channels_with_pending_for_session(sid)
        oldest_pending = self._oldest_pending_send(sid)
        stream_channel_key = None
        if oldest_pending is not None and oldest_pending.output_mode == "stream":
            stream_channel_key = oldest_pending.channel_key
        icon = _STATE_ICON.get(new_state, "🔔")
        msg = _STATE_MSG.get(new_state, new_state)
        tool = status.get("tool") or status["command"]
        preview = status.get("last_output_preview", "")[-1200:]
        if preview and tool in ("opencode", "cursor"):
            preview = _clean_tool_preview(preview, limit=1200)
        target_channels = self._default_notification_channels(sid)
        if (
            stream_channel_key
            and stream_channel_key not in target_channels
            and self._channels.get(stream_channel_key) is not None
        ):
            target_channels.append(stream_channel_key)
        terminal_state = new_state in ("completed", "idle", "error", "stopped")

        for channel_key in target_channels:
            ctx = self._channels.get(channel_key)
            if ctx is None:
                continue
            if (
                channel_key in channels_with_pending
                and not terminal_state
                and channel_key != stream_channel_key
                and new_state not in ("need_confirmation", "waiting_input")
            ):
                continue
            # 有 pending send 的 channel 在所有终态时跳过状态广播，
            # turn-complete worker 会投递完整回复，避免用户收到两条消息（状态通知 + 回复）
            if channel_key in channels_with_pending and terminal_state:
                continue
            use_preview = bool(preview) and (
                channel_key not in channels_with_pending
                or (channel_key == stream_channel_key and not terminal_state)
            )
            if ctx.kind == "telegram":
                lines = [
                    f"{icon} <b>Session {sid}</b> [{html.escape(tool)}] - {html.escape(msg)}"
                ]
                if use_preview:
                    lines.append(self._format_pre(preview, channel_key, limit=800))
                try:
                    self._send_channel_message(
                        channel_key, "\n".join(lines), parse_mode="HTML"
                    )
                except Exception as e:
                    logger.exception("notify deliver to %s failed: %s", channel_key, e)
            else:
                lines = [f"[!] Session {sid} [{tool}] — {msg}"]
                if use_preview:
                    lines.append(f"    {preview}")
                self._send_channel_message(channel_key, "\n".join(lines))

    def _on_watch_output(self, sid: int, text: str, watchers: set[str]):
        """Push output to watch subscribers."""
        if not watchers:
            return
        snippet = text[-1500:].strip()
        if not snippet:
            return
        for channel_key in sorted(watchers):
            ctx = self._channels.get(channel_key)
            if not ctx:
                continue
            if ctx.kind == "telegram":
                msg = f"👁 <b>Watch</b> session {sid}:\n{self._format_pre(snippet, channel_key, limit=1500)}"
                try:
                    self._send_channel_message(channel_key, msg, parse_mode="HTML")
                except Exception as e:
                    logger.warning("watch push tg error: %s", e)
            else:
                self._send_channel_message(channel_key, f"[watch:{sid}]\n{snippet}")

    @staticmethod
    def _tg_pre(text: str, limit: int = 3200) -> str:
        snippet = text[-limit:] if limit > 0 else text
        escaped = html.escape(snippet)
        # 确保 escape 后不超过 Telegram 4096 限制（预留 ~400 字符给 header + 标签）
        while len(escaped) > 3600 and len(snippet) > 100:
            snippet = snippet[-(len(snippet) - 200) :]
            escaped = html.escape(snippet)
        return f"<pre>{escaped}</pre>"

    @staticmethod
    def _tg_code(text: str) -> str:
        return f"<code>{html.escape(text)}</code>"

    @staticmethod
    def _tg_bold(text: str) -> str:
        return f"<b>{html.escape(text)}</b>"

    @staticmethod
    def _tg_quick_reply_markup() -> dict:
        return {
            "keyboard": [
                [{"text": "/claude"}, {"text": "/help"}, {"text": "/paths"}],
            ],
            "resize_keyboard": True,
            "one_time_keyboard": False,
            "input_field_placeholder": "claude · help · paths",
        }

    @staticmethod
    def _tg_clis_reply_markup() -> dict:
        """Reply keyboard showing available CLI tools."""
        return {
            "keyboard": [
                [{"text": "/claude"}, {"text": "/cursor"}],
                [{"text": "/codex"}, {"text": "/opencode"}],
                [{"text": "/bash"}],
            ],
            "resize_keyboard": True,
            "one_time_keyboard": True,
            "input_field_placeholder": "选择要启动的 CLI 工具",
        }

    def _format_code(
        self, text: str, channel_key: str, *, is_tg: bool | None = None
    ) -> str:
        if self._channel_kind(channel_key, is_tg=is_tg) == "telegram":
            return self._tg_code(text)
        return text

    def _format_bold(
        self, text: str, channel_key: str, *, is_tg: bool | None = None
    ) -> str:
        if self._channel_kind(channel_key, is_tg=is_tg) == "telegram":
            return self._tg_bold(text)
        return text

    def _format_pre(
        self,
        text: str,
        channel_key: str,
        *,
        limit: int = 3200,
        is_tg: bool | None = None,
    ) -> str:
        if self._channel_kind(channel_key, is_tg=is_tg) == "telegram":
            return self._tg_pre(text, limit=limit)
        return text

    def _reply_preformatted(
        self,
        channel_key: str,
        reply_fn,
        body: str,
        *,
        header: str | None = None,
        limit: int = 3200,
        is_tg: bool | None = None,
    ) -> None:
        if (
            self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
            == "telegram"
        ):
            text = self._format_pre(body, channel_key, limit=limit, is_tg=is_tg)
            if header:
                text = f"{html.escape(header)}\n{text}"
            self._reply_channel_message(
                channel_key,
                reply_fn,
                text,
                parse_mode="HTML",
                is_tg=is_tg,
            )
            return
        if header:
            reply_fn(f"{header}\n{body}")
            return
        reply_fn(body)

    def _reply_info(
        self, channel_key: str, reply_fn, *, is_tg: bool | None = None
    ) -> None:
        sessions = self.mgr.list_sessions()
        running = sum(
            1
            for session in sessions
            if session.get("status")
            in ("running", "starting", "need_confirmation", "waiting_input", "idle")
        )
        lines = [
            f"Boot: {self._boot_ts}",
            f"Dir: {self._work_dir}",
            f"Sessions: {len(sessions)} total, {running} active",
        ]
        if self._active.get(channel_key):
            lines.append(f"Active: session {self._active[channel_key]}")
            active_sid = self._active[channel_key]
            lines.append(
                f"Active output: {self._format_session_output_decision(active_sid, self._get_effective_output_decision(active_sid))}"
            )
        owned_sessions = sorted(
            sid
            for sid, ownership in self._session_ownership.items()
            if ownership.control_channel_key == channel_key
        )
        if owned_sessions:
            lines.append(
                "Owned: " + ", ".join(f"session {sid}" for sid in owned_sessions)
            )
        if (
            self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
            == "telegram"
        ):
            tg_lines = [
                f"Boot: {self._format_code(self._boot_ts, channel_key, is_tg=is_tg)}",
                f"Dir: {self._format_code(_shorten_dir(self._work_dir), channel_key, is_tg=is_tg)}",
                f"Sessions: {self._format_bold(str(len(sessions)), channel_key, is_tg=is_tg)} total, "
                f"{self._format_bold(str(running), channel_key, is_tg=is_tg)} active",
            ]
            if self._active.get(channel_key):
                active_sid = self._active[channel_key]
                tg_lines.append(
                    f"Active: {self._format_code(f'session {active_sid}', channel_key, is_tg=is_tg)}"
                )
                tg_lines.append(
                    f"Active output: {self._format_code(self._format_session_output_decision(active_sid, self._get_effective_output_decision(active_sid)), channel_key, is_tg=is_tg)}"
                )
            if owned_sessions:
                joined = ", ".join(f"session {sid}" for sid in owned_sessions)
                tg_lines.append(
                    f"Owned: {self._format_code(joined, channel_key, is_tg=is_tg)}"
                )
            self._reply_channel_message(
                channel_key,
                reply_fn,
                "\n".join(tg_lines),
                parse_mode="HTML",
                is_tg=is_tg,
            )
            return
        reply_fn("\n".join(lines))

    def _reply_help(
        self, topic: str, channel_key: str, reply_fn, *, is_tg: bool | None = None
    ) -> None:
        channel_kind = self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
        is_telegram = channel_kind == "telegram"
        is_weixin = channel_kind == "weixin"
        if topic in {"", "main", "general"}:
            if is_telegram:
                self._reply_help_tg(reply_fn)
            elif is_weixin:
                self._reply_help_weixin(reply_fn)
            else:
                self._reply_help_cli(reply_fn)
            return
        if topic == "cursor":
            if is_telegram:
                self._reply_help_cursor_tg(reply_fn)
            elif is_weixin:
                self._reply_help_cursor_weixin(reply_fn)
            else:
                self._reply_help_cursor_cli(reply_fn)
            return
        self._command_error(
            channel_key, reply_fn, "Unknown help topic. Try /help or /help cursor."
        )

    def _reply_cli_picker(
        self, channel_key: str, reply_fn, *, is_tg: bool | None = None
    ) -> None:
        if (
            self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
            == "telegram"
        ):
            self._reply_channel_message(
                channel_key,
                reply_fn,
                "选择要启动的 CLI 工具：",
                reply_markup=self._tg_clis_reply_markup(),
                is_tg=is_tg,
            )
            return
        tools = ", ".join(["bash", "claude", "codex", "cursor", "opencode"])
        reply_fn(f"Available CLI tools: {tools}\nUse /<tool> [path] to start.")

    def _reply_directory_listing(
        self,
        channel_key: str,
        target: str,
        dirs: list[str],
        files: list[str],
        reply_fn,
        *,
        is_tg: bool | None = None,
        hidden_count: int = 0,
    ) -> None:
        hint = f"({hidden_count} hidden; use /ls --all)" if hidden_count > 0 else None
        if (
            self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
            == "telegram"
        ):
            lines = [self._format_code(target, channel_key, is_tg=is_tg)]
            lines.extend(
                f"📁 {self._format_code(name + '/', channel_key, is_tg=is_tg)}"
                for name in dirs
            )
            lines.extend(
                f"📄 {self._format_code(name, channel_key, is_tg=is_tg)}"
                for name in files
            )
            if not dirs and not files:
                lines.append("(empty)")
            if hint:
                lines.append(hint)
            self._reply_channel_message(
                channel_key,
                reply_fn,
                "\n".join(lines),
                parse_mode="HTML",
                is_tg=is_tg,
            )
            return
        lines = [target]
        lines.extend(f"📁 {name}/" for name in dirs)
        lines.extend(f"📄 {name}" for name in files)
        if not dirs and not files:
            lines.append("(empty)")
        if hint:
            lines.append(hint)
        reply_fn("\n".join(lines))

    def _reply_session_list(
        self,
        sessions: list[dict],
        channel_key: str,
        reply_fn,
        *,
        is_tg: bool | None = None,
    ) -> None:
        if (
            self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
            == "telegram"
        ):
            lines = [self._format_bold("Sessions", channel_key, is_tg=is_tg)]
            for session in sessions:
                active = " ◀" if self._active.get(channel_key) == session["id"] else ""
                status = (
                    session["status"]
                    if isinstance(session["status"], str)
                    else session["status"].value
                )
                icon = self._ICON.get(status, "❔")
                tool = session.get("tool") or session["command"]
                sid_label = self._format_code(
                    f"[{session['id']}]", channel_key, is_tg=is_tg
                )
                status_label = self._format_bold(status, channel_key, is_tg=is_tg)
                lines.append(
                    f"{icon} {sid_label} {html.escape(tool)} - {status_label}{active}"
                )
            self._reply_channel_message(
                channel_key,
                reply_fn,
                "\n".join(lines),
                parse_mode="HTML",
                is_tg=is_tg,
            )
            return
        lines = []
        for session in sessions:
            mark = " *" if self._active.get(channel_key) == session["id"] else ""
            status = (
                session["status"]
                if isinstance(session["status"], str)
                else session["status"].value
            )
            lines.append(
                f"  [{session['id']}] {session.get('tool') or session['command']} | {status}{mark}"
            )
        reply_fn("Sessions:\n" + "\n".join(lines))

    # ---- Resolve session ID ----

    def _resolve(self, parts: list[str], channel_key: str, idx: int = 1) -> int | None:
        """Try parts[idx] as session id, fallback to active."""
        if len(parts) > idx and parts[idx].isdigit():
            return int(parts[idx])
        return self._active.get(channel_key)

    def _require_sid(
        self, parts: list[str], channel_key: str, reply_fn, idx: int = 1
    ) -> int | None:
        """Resolve sid, reply error if none. Returns sid or None."""
        sid = self._resolve(parts, channel_key, idx)
        if sid is None:
            self._command_error(
                channel_key,
                reply_fn,
                "No active session. Specify id: /cmd <id>",
                code=AgentErrorCode.SESSION_NOT_FOUND.value,
                category=AgentErrorCategory.SESSION,
            )
        return sid

    def _split_command(
        self, text: str, reply_fn, channel_key: str | None = None
    ) -> list[str] | None:
        try:
            return shlex.split(text)
        except ValueError as e:
            if channel_key is not None:
                self._command_error(channel_key, reply_fn, f"Invalid command: {e}")
            else:
                reply_fn(f"Invalid command: {e}")
            return None

    def _raise_or_reply_agent_error(
        self, channel_key: str, reply_fn, error: AgentError
    ) -> None:
        if self._is_tool_channel(channel_key):
            raise AgentErrorException(error)
        reply_fn(error.message)

    def _command_error(
        self,
        channel_key: str,
        reply_fn,
        message: str,
        *,
        code: str = AgentErrorCode.INVALID_REQUEST.value,
        category: AgentErrorCategory | str = AgentErrorCategory.RUNTIME,
        provider: str | None = None,
        details: dict | None = None,
        retryable: bool = False,
    ) -> None:
        self._raise_or_reply_agent_error(
            channel_key,
            reply_fn,
            AgentError(
                code=code,
                category=category,
                message=message,
                retryable=retryable,
                provider=provider,
                details=details or {},
            ),
        )

    def _raise_or_reply_exception(
        self,
        channel_key: str,
        reply_fn,
        exc: BaseException,
        *,
        message: str | None = None,
        provider: str | None = None,
    ) -> None:
        error = agent_error_from_exception(exc, provider=provider)
        if message:
            error.message = message
        self._raise_or_reply_agent_error(channel_key, reply_fn, error)

    def _get_tool_reply_buffer(self, channel_key: str) -> ToolReplyBuffer:
        with self._tool_registry_lock:
            buffer = self._tool_reply_buffers.get(channel_key)
            if buffer is None:
                buffer = ToolReplyBuffer()
                self._tool_reply_buffers[channel_key] = buffer
            return buffer

    def _get_tool_channel_lock(self, channel_key: str) -> threading.Lock:
        with self._tool_registry_lock:
            lock = self._tool_channel_locks.get(channel_key)
            if lock is None:
                lock = threading.Lock()
                self._tool_channel_locks[channel_key] = lock
            return lock

    # ---- 核心消息处理 ----

    def _handle_message(
        self, text: str, channel_key: str, reply_fn, is_tg: bool = False
    ) -> None:
        text = text.strip()
        if not text:
            return
        if self._check_message_gate(text, channel_key, reply_fn):
            return
        self._refresh_message_gate_verified(channel_key)
        # /cat 待确认状态：优先拦截 y/from/grep/n 等响应
        if self._handle_cat_confirm(text, channel_key, reply_fn, is_tg):
            return
        command_mode = "direct_text"
        if text.startswith("/"):
            if not self._channel_allows_unknown_slash_fallback(
                channel_key, reply_fn=reply_fn, is_tg=is_tg
            ) or is_known_command_text(text):
                self._handle_command(text, channel_key, reply_fn, is_tg)
                return
            command_mode = "slash_fallback"

        # 无斜杠命令识别：首个词匹配已知简单命令时，自动加 / 前缀
        first_word = text.split()[0].lower()
        if first_word in BARE_COMMANDS:
            self._handle_command("/" + text, channel_key, reply_fn, is_tg)
            return

        # Direct text → send to active session (via message center so turn response can be delivered)
        sid = self._active.get(channel_key)
        if sid:
            try:
                self.send_to_session(sid, text, channel_key, command_mode=command_mode)
                if not self._channel_quiet_direct_send_ack(
                    channel_key, reply_fn=reply_fn, is_tg=is_tg
                ):
                    reply_fn(f"[session {sid}] sent")
            except RuntimeError as e:
                self._raise_or_reply_exception(
                    channel_key, reply_fn, e, message=f"Session {sid}: {e}"
                )
                # "still processing" 仅表示忙，不丢会话；仅进程已停止等才清除 active
                if "still processing" not in str(e).lower():
                    self._active.pop(channel_key, None)
            except KeyError:
                self._command_error(
                    channel_key,
                    reply_fn,
                    f"Session {sid} not found.",
                    code=AgentErrorCode.SESSION_NOT_FOUND.value,
                    category=AgentErrorCategory.SESSION,
                )
                self._active.pop(channel_key, None)
        else:
            self._command_error(
                channel_key,
                reply_fn,
                "No active session. /help for commands.",
                code=AgentErrorCode.SESSION_NOT_FOUND.value,
                category=AgentErrorCategory.SESSION,
            )

    def _trim_pending_sends(self) -> None:
        """Keep _pending_sends under cap. Only drop already-delivered entries and very old undelivered ones. Call with _pending_sends_lock held."""
        now = time.time()
        # 只清理已投递的 entry 和超过 TTL 的 undelivered entry
        # TTL 设为 2 小时（长任务可能执行很久），而非 30 分钟
        max_ttl = max(PENDING_SENDS_TTL_SECONDS, 2 * 60 * 60)
        self._pending_sends[:] = [
            p
            for p in self._pending_sends
            if not p.delivered and (now - p.sent_at) <= max_ttl
        ]
        if len(self._pending_sends) <= PENDING_SENDS_MAX:
            return
        self._pending_sends.sort(key=lambda x: x.sent_at)
        overflow = len(self._pending_sends) - PENDING_SENDS_MAX
        if overflow > 0:
            del self._pending_sends[:overflow]
            logger.warning(
                "pending_sends over cap %d, dropped %d oldest",
                PENDING_SENDS_MAX,
                overflow,
            )

    def request_shutdown(self) -> None:
        """从任意线程请求进程退出：让各通道 runner 停止接收并正常收尾。

        ``/exit``、``/reboot`` 可能在非主线程里被处理（HTTP 是每请求一个线程），
        在那里 ``sys.exit()`` 只会杀掉当前线程、进程继续存活。所以先在这里主动
        停掉服务端循环，runner 的 ``finally`` 收尾后 ``asyncio.run()`` 自然返回。
        """
        for name, channel in list(self._http_channels.items()):
            try:
                channel.shutdown()
            except Exception as e:
                logger.warning("http channel '%s' shutdown failed: %s", name, e)

    def _prune_ephemeral_channels(
        self,
        activity,
        registered_keys,
        *,
        max_entries: int,
        idle_ttl_seconds: float,
        on_evict=None,
        now: float | None = None,
    ) -> None:
        """限制临时通道（HTTP sender / WeChat user）状态的增长。

        ``activity`` 是 channel_key -> 最近活跃时间的有序映射（最旧在前）。先清除超过
        ``idle_ttl_seconds`` 未活跃的条目，再在仍超过 ``max_entries`` 时从最旧开始逐出，
        被逐出的 key 会同步从 ``registered_keys`` 移除并触发 ``on_evict`` 回调。
        """
        now = time.time() if now is None else now
        for key in [k for k, ts in activity.items() if (now - ts) > idle_ttl_seconds]:
            activity.pop(key, None)
            registered_keys.discard(key)
            if on_evict is not None:
                on_evict(key)
        while len(activity) > max_entries:
            oldest_key = next(iter(activity))
            activity.pop(oldest_key, None)
            registered_keys.discard(oldest_key)
            if on_evict is not None:
                on_evict(oldest_key)

    def _observe_background_delivery_future(self, future, *, label: str) -> None:
        """为后台投递的 Future 注册异常回调，避免 fire-and-forget 发送静默丢结果。"""

        def _done(fut) -> None:
            try:
                exc = fut.exception()
            except Exception:
                return
            if exc is not None:
                logger.error("%s failed: %s", label, exc)

        future.add_done_callback(_done)

    def send_to_session(
        self,
        session_id: int,
        payload: str,
        channel_key: str,
        output_mode: str | None = None,
        *,
        command_mode: str = "direct_text",
    ) -> None:
        """Send payload to session via manager; on success record for turn-response delivery.

        Only messages that are actually sent to the CLI are recorded so that when the
        session turn completes we can deliver the response to the sending channel only.
        """
        output_decision = self._resolve_output_mode(
            session_id,
            output_mode,
            payload=payload,
            channel_key=channel_key,
            command_mode=command_mode,
        )
        self.mgr.send(session_id, payload)
        with self._pending_sends_lock:
            self._next_msg_id += 1
            msg_id = f"{channel_key}-{int(time.time() * 1000)}-sid{session_id}-{self._next_msg_id}"
            self._pending_sends.append(
                PendingSend(
                    msg_id=msg_id,
                    channel_key=channel_key,
                    session_id=session_id,
                    payload=payload,
                    output_mode=output_decision.mode,
                    output_source=output_decision.source,
                    output_rule_name=output_decision.rule_name,
                    sent_at=time.time(),
                    delivered=False,
                )
            )
            self._trim_pending_sends()
        logger.debug("pending_send recorded: %s session=%s", msg_id, session_id)

    def _on_turn_complete(self, sid: int, delta_text: str) -> None:
        """Deliver turn response to the channel that sent the oldest undelivered message for this session.

        One turn completion corresponds to one user message: only the oldest pending send is marked
        delivered and gets this reply, so the next turn will match the next message.
        """
        if not delta_text or not delta_text.strip():
            return
        # Remove status lines (Thinking..., Done, Task completed, etc.), keep only CLI result
        snippet = _clean_tool_preview(delta_text, limit=1500).strip()
        if not snippet:
            # 全部内容都是状态行（Thinking.../Done 等），不值得投递
            return
        with self._pending_sends_lock:
            undelivered = [
                ps
                for ps in self._pending_sends
                if ps.session_id == sid and not ps.delivered
            ]
            if not undelivered:
                return
            # One turn = one message: deliver only to the oldest pending
            target = min(undelivered, key=lambda x: x.sent_at)
        ctx = self._channels.get(target.channel_key)
        if not ctx:
            # 通道已注销时直接丢弃该 pending，避免旧消息长期占住队首导致后续回复饥饿。
            with self._pending_sends_lock:
                self._pending_sends[:] = [
                    pending
                    for pending in self._pending_sends
                    if pending.msg_id != target.msg_id
                ]
            logger.warning(
                "turn_complete channel missing: session=%s channel=%s msg_id=%s",
                sid,
                target.channel_key,
                target.msg_id,
            )
            return
        try:
            if ctx.kind == "telegram":
                msg = f"📩 <b>Session {sid}</b> reply:\n{self._format_pre(snippet, target.channel_key, limit=1500)}"
                self._send_channel_message(target.channel_key, msg, parse_mode="HTML")
            else:
                self._send_channel_message(
                    target.channel_key, f"[session {sid} reply]\n{snippet}"
                )
            _log_deliver_to_user(sid, target.channel_key, snippet)
        except Exception as e:
            # 投递失败不再静默重试到地老天荒：累计失败次数，达到上限后丢弃该 pending，
            # 否则它会一直占住队首，让同一会话后续的回复永远得不到投递（队首饥饿）。
            with self._pending_sends_lock:
                for pending in self._pending_sends:
                    if pending.msg_id == target.msg_id:
                        pending.fail_count += 1
                        fail_count = pending.fail_count
                        break
                else:
                    fail_count = 0
                if fail_count >= PENDING_SEND_MAX_DELIVERY_FAILURES:
                    self._pending_sends[:] = [
                        pending
                        for pending in self._pending_sends
                        if pending.msg_id != target.msg_id
                    ]
                    logger.warning(
                        "turn_complete delivery dropped after %d failures: session=%s channel=%s msg_id=%s",
                        fail_count,
                        sid,
                        target.channel_key,
                        target.msg_id,
                    )
                else:
                    logger.warning(
                        "turn_complete delivery to %s failed (attempt %d/%d): %s",
                        target.channel_key,
                        fail_count,
                        PENDING_SEND_MAX_DELIVERY_FAILURES,
                        e,
                    )
            return
        with self._pending_sends_lock:
            for pending in self._pending_sends:
                if pending.msg_id == target.msg_id:
                    pending.delivered = True
                    break
            self._pending_sends[:] = [
                ps for ps in self._pending_sends if not ps.delivered
            ]

    def _ensure_tool_loop(self) -> asyncio.AbstractEventLoop:
        if self._tool_loop and self._tool_loop.is_running():
            self.mgr.set_loop(self._tool_loop)
            return self._tool_loop

        self._tool_loop_ready.clear()

        def runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._tool_loop = loop
            self.mgr.set_loop(loop)
            self._tool_loop_ready.set()
            loop.run_forever()

        thread = threading.Thread(target=runner, name="codecli-tool-loop", daemon=True)
        thread.start()
        self._tool_loop_thread = thread
        self._tool_loop_ready.wait(timeout=5)
        if not self._tool_loop or not self._tool_loop.is_running():
            raise RuntimeError("Tool runtime loop failed to start")
        return self._tool_loop

    def handle_tool_message(self, text: str, channel_key: str = "tool:default") -> str:
        return self.handle_tool_message_structured(text, channel_key=channel_key)[
            "reply_text"
        ]

    @staticmethod
    def _tool_status_from_reply(reply_text: str) -> str:
        """Fallback only. Prefer structured AgentError for status; do not use reply text as primary failure signal."""
        lowered = reply_text.lower()
        if any(
            token in lowered
            for token in ["not found", "failed", "invalid", "error", "usage:"]
        ):
            return "error"
        return "ok"

    def handle_tool_message_structured(
        self, text: str, channel_key: str = "tool:default"
    ) -> dict:
        self._ensure_tool_loop()
        action = tool_action_from_input(text)
        kind = tool_kind_from_action(action)
        agent_error: AgentError | None = None
        lock = self._get_tool_channel_lock(channel_key)
        with lock:
            buffer = self._get_tool_reply_buffer(channel_key)
            buffer.begin_request()
            self._register_channel(channel_key, buffer.reply, kind="tool")
            try:
                self._handle_message(text, channel_key, buffer.reply, is_tg=False)
            except Exception as e:
                agent_error = agent_error_from_exception(e, provider=None)
                buffer.reply(f"{agent_error.message}")
            replies, async_messages = buffer.end_request()
        reply_text = "\n".join(part for part in replies if part).strip()
        active_session_id = self._active.get(channel_key)
        active_session = None
        status_hint = None
        if active_session_id is not None:
            try:
                status = self.mgr.get_status(active_session_id)
                default_output = self._get_session_output_decision(active_session_id)
                effective_output = self._get_effective_output_decision(
                    active_session_id
                )
                active_session = {
                    "session_id": status["session_id"],
                    "tool": status.get("tool") or status["command"],
                    "cwd": status["cwd"],
                    "running": status["running"],
                    "state": status["state"],
                    "session_state": status.get("session_state"),
                    "turn_state": status.get("turn_state"),
                    "display_text": status["display_text"],
                    "last_output_preview": status["last_output_preview"],
                    "default_output_mode": default_output.mode,
                    "default_output_source": default_output.source,
                    "default_output_rule": default_output.rule_name,
                    "effective_output_mode": effective_output.mode,
                    "effective_output_source": effective_output.source,
                    "effective_output_rule": effective_output.rule_name,
                }
                if status["state"] in {
                    "starting",
                    "running",
                    "waiting_input",
                    "need_confirmation",
                    "idle",
                }:
                    status_hint = (
                        f"Session {active_session_id} is {status['state']}. "
                        "The request was accepted; poll with /status, /output, /logs, or /watch if you need more progress."
                    )
            except KeyError:
                active_session = None
        # Structured error is the only source of status; no reply-text-based failure signal (doc §4.1, §6.3)
        tool_status = "error" if agent_error is not None else "ok"
        if agent_error is not None:
            logger.info(
                "tool message error: %s",
                agent_error.message,
                extra=audit_extra(
                    error_code=agent_error.code, provider=agent_error.provider
                ),
            )
        return {
            "ok": tool_status == "ok",
            "status": tool_status,
            "kind": kind,
            "action": action,
            "channel": channel_key,
            "input": text,
            "reply_text": reply_text,
            "replies": replies,
            "async_messages": async_messages,
            "active_session": active_session,
            "status_hint": status_hint,
            "error": agent_error.to_dict() if agent_error else None,
            "next_suggested_commands": tool_next_suggested_commands(
                action, active_session, tool_status
            ),
            "next_suggested_reason": tool_next_suggested_reason(
                action, active_session, tool_status
            ),
            "gate_bypassed": True,
        }

    async def _wait_tool_shutdown(self) -> None:
        event = self._tool_shutdown_event
        if event is None:
            event = asyncio.Event()
            self._tool_shutdown_event = event
        await event.wait()

    def stop_tool_mode(self) -> None:
        event = self._tool_shutdown_event
        if event is not None:
            event.set()

    def _handle_command(
        self, text: str, channel_key: str, reply_fn, is_tg: bool = False
    ) -> None:
        handle_command(self, text, channel_key, reply_fn, is_tg=is_tg)

    # ---- 格式化输出 ----

    _ICON = {
        "starting": "🔄",
        "running": "⚙️",
        "need_confirmation": "❓",
        "waiting_input": "✏️",
        "idle": "💤",
        "completed": "✅",
        "error": "❌",
        "stopped": "⏹",
        "unknown": "❔",
    }

    def _reply_status(self, sid: int, reply_fn, is_tg: bool, header: str = "Status"):
        st = self.mgr.get_status(sid)
        state = st["state"]
        icon = self._ICON.get(state, "❔")
        tool_name = st.get("tool") or st["command"]
        channel_key = "telegram:fallback" if is_tg else "codecli"
        ownership_lines = self._ownership_lines(sid)
        default_output = self._get_session_output_decision(sid)
        effective_output = self._get_effective_output_decision(sid)

        if (
            self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg)
            == "telegram"
        ):
            lines = [
                f"{icon} <b>{html.escape(header)}</b> - Session {sid}",
                f"Tool: <code>{html.escape(tool_name)}</code>  Dir: <code>{html.escape(st['cwd'])}</code>",
                f"State: <b>{html.escape(state)}</b>  Running: {'Yes' if st['running'] else 'No'}",
                html.escape(st["display_text"]),
                html.escape(
                    f"Default output: {self._format_output_decision(default_output)}"
                ),
                html.escape(
                    f"Effective output: {self._format_output_decision(effective_output)}"
                ),
            ]
            lines.extend(html.escape(line) for line in ownership_lines)
            if st["last_user_input"]:
                lines.append(
                    f"Input: <code>{html.escape(st['last_user_input'][:80])}</code>"
                )
            if st["last_output_preview"]:
                lines.append("Output:")
                lines.append(
                    self._format_pre(
                        st["last_output_preview"], channel_key, limit=300, is_tg=is_tg
                    )
                )
            self._reply_channel_message(
                channel_key,
                reply_fn,
                "\n".join(lines),
                parse_mode="HTML",
                is_tg=is_tg,
            )
        else:
            lines = [
                f"[{header}] Session {sid} [{tool_name}]",
                f"  State: {state} — {st['display_text']}",
                f"  Running: {st['running']}",
                f"  Default output: {self._format_output_decision(default_output)}",
                f"  Effective output: {self._format_output_decision(effective_output)}",
                *[f"  {line}" for line in ownership_lines],
                f"  Input: {st['last_user_input'][:100]}",
                f"  Output: {st['last_output_preview'][:200]}",
            ]
            reply_fn("\n".join(lines))

    def _reply_list_tg(self, sessions: list[dict], channel_key: str, reply_fn):
        self._reply_session_list(sessions, channel_key, reply_fn, is_tg=True)

    # ---- CLI 通道 ----

    async def run_cli(self):
        channel_key = "codecli"
        print("=== CodeCLI Interactive ===")
        print("Type /help for commands.\n")

        def reply(text: str, **kwargs):
            print(text)

        self._register_channel(channel_key, reply, kind="cli")
        try:
            if not sys.stdin.isatty():
                print(
                    "Non-interactive stdin detected. Exiting... stopping active sessions."
                )
                self.mgr.stop_all()
                return
            loop = asyncio.get_event_loop()
            self.mgr.set_loop(loop)
            while True:
                try:
                    line = await loop.run_in_executor(None, lambda: input("> "))
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting... stopping active sessions.")
                    self.mgr.stop_all()
                    break
                self._handle_message(line, channel_key, reply, is_tg=False)
        finally:
            self._unregister_channel(channel_key)

    async def run_tool(self):
        print("=== CodeCLI Tool Mode ===")
        print(
            "Tool runtime ready. Use the shared tool adapter to send messages. Ctrl+C to exit.\n"
        )

        loop = asyncio.get_event_loop()
        self.mgr.set_loop(loop)
        self._ensure_tool_loop()

        def reply(text: str, **kwargs):
            print(text)

        self._register_channel("tool:local", reply, kind="tool")
        self._tool_shutdown_event = asyncio.Event()
        try:
            await self._wait_tool_shutdown()
        finally:
            self._unregister_channel("tool:local")

    # ---- Telegram 通道 ----

    async def run_telegram(self, chat_name: str = "brain_agent"):
        tg_cfg = self.cfg.get("channels", {}).get("telegram", {}).get(chat_name)
        if not tg_cfg or not tg_cfg.get("enabled"):
            logger.error("Telegram chat '%s' not enabled in config.", chat_name)
            return

        chat_id = str(tg_cfg.get("chatId") or "").strip()
        bot = TelegramBot(token=tg_cfg["botToken"], chat_id=chat_id)

        # Auto-discover chatId if not configured. When bindToken is set, require the
        # operator to send `/bind <token>` so a third party cannot bind the bot first.
        bind_token = str(tg_cfg.get("bindToken") or "").strip()
        bind_token_env = str(tg_cfg.get("bindTokenEnv") or "").strip()
        if bind_token_env:
            bind_token = os.getenv(bind_token_env, "").strip()
        if not chat_id:
            try:
                chat_id = bot.discover_chat_id(timeout=120, bind_token=bind_token)
                # Write back to config
                tg_cfg["chatId"] = chat_id
                self._save_config()
                logger.info(
                    "chatId auto-discovered and saved for telegram chat '%s'", chat_name
                )
            except RuntimeError as e:
                logger.error("chatId auto-discover failed: %s", e)
                return

        allowed_chat = chat_id
        channel_key = f"telegram:{chat_name}"
        self._telegram_bots[channel_key] = bot

        def _send_once(
            text: str, parse_mode: str | None, reply_markup: dict | None = None
        ):
            try:
                bot.send_msg(text, parse_mode=parse_mode, reply_markup=reply_markup)
            except Exception as e:
                if parse_mode:
                    logger.warning(
                        "tg send error with parse_mode=%s: %s; retry plain text",
                        parse_mode,
                        e,
                    )
                    try:
                        bot.send_msg(text, reply_markup=reply_markup)
                        return
                    except Exception as inner:
                        logger.error("tg send fallback error: %s", inner)
                        return
                logger.error("tg send error: %s", e)

        def reply(
            text: str, parse_mode: str | None = None, reply_markup: dict | None = None
        ):
            MAX_LEN = 4000
            if len(text) <= MAX_LEN:
                _send_once(text, parse_mode, reply_markup)
                return
            # 超长消息按行边界拆分为多条发送
            parts = _split_text(text, MAX_LEN)
            for i, part in enumerate(parts):
                is_last = i == len(parts) - 1
                suffix = f"\n[{i + 1}/{len(parts)}]" if len(parts) > 1 else ""
                # HTML 模式仅第一段保留（后续段可能缺少匹配标签）
                pm = parse_mode if i == 0 else None
                rm = reply_markup if is_last else None
                _send_once(part + suffix, pm, rm)

        def on_message(chat_id: str, text: str):
            if chat_id != allowed_chat or not text:
                return
            logger.info("tg recv %s", _summarize_inbound_message_for_log(text))
            self._handle_message(text, channel_key, reply, is_tg=True)

        self._register_channel(
            channel_key,
            reply,
            kind="telegram",
            allow_unknown_slash_fallback=True,
            allow_file_transfer=True,
            quiet_direct_send_ack=True,
            metadata={"chat_name": chat_name},
        )
        try:
            # Register bot commands for Telegram autocomplete menu
            bot.set_commands()
            # Flush old pending messages to avoid replaying stale commands
            bot.flush_pending()

            logger.info("Telegram bot listening (chat: %s)", chat_name)
            reply(
                "<b>CodeCLI online</b>\n"
                "<code>/help</code> 所有命令 · <code>/paths</code> 工作目录 · <code>/clis</code> 启动 CLI 工具",
                parse_mode="HTML",
                reply_markup=self._tg_quick_reply_markup(),
            )

            loop = asyncio.get_running_loop()
            self.mgr.set_loop(loop)
            await loop.run_in_executor(None, lambda: bot.run_receive_loop(on_message))
        except (KeyboardInterrupt, SystemExit):
            pass
        except (ValueError, RuntimeError) as e:
            logger.error("Telegram bot error: %s", e)
            self._send_channel_message(channel_key, f"Bot error: {e}")
        finally:
            logger.info("Telegram bot shutting down")
            self.mgr.stop_all()
            self._telegram_bots.pop(channel_key, None)
            self._unregister_channel(channel_key)

    # ---- 统一入口 ----

    def _get_default_channel_config(self) -> tuple[str, str, str, str]:
        """Safe read: (default_channel_name, telegram_chat_name, http_channel_name, weixin_channel_name)."""
        dc = self.cfg.get("default_channel")
        if isinstance(dc, dict):
            return (
                dc.get("default", "codecli"),
                dc.get("chat", "brain_agent"),
                dc.get("http", "ops_bridge"),
                dc.get("weixin", "user_weixin"),
            )
        return ("codecli", "brain_agent", "ops_bridge", "user_weixin")

    async def run_http(self, channel_name: str = "ops_bridge"):
        try:
            http_cfg = load_http_channel_config(channel_name, self._config_path)
        except ValueError as e:
            logger.error("HTTP channel '%s' config error: %s", channel_name, e)
            return
        if not http_cfg["enabled"]:
            logger.error("HTTP channel '%s' not enabled in config.", channel_name)
            return

        channel = HTTPChannel(
            name=http_cfg["name"],
            bind=http_cfg["bind"],
            port=http_cfg["port"],
            channel_id=http_cfg["channel_id"],
            auth_token=http_cfg["auth_token"],
            sender_field=http_cfg["sender_field"],
            message_field=http_cfg["message_field"],
            message_path=http_cfg["message_path"],
            events_path=http_cfg["events_path"],
            events_store_path=http_cfg["events_store_path"] or None,
            max_events_per_sender=http_cfg["max_events_per_sender"],
        )
        self._http_channels[channel_name] = channel
        registered_keys: set[str] = set()
        channel_activity: OrderedDict[str, float] = OrderedDict()

        def _evict_channel(evicted_key: str) -> None:
            # 同时丢掉 HTTPChannel 侧按 sender 累积的事件与丢弃计数，
            # 否则 sender 总数仍会无上限增长（只限住了每 sender 的事件数）。
            sender = evicted_key.rsplit(":", 1)[-1]
            try:
                channel.discard_sender(sender)
            except ValueError:
                pass
            self._unregister_channel(evicted_key)

        def on_message(sender: str, text: str) -> None:
            reply = channel.reply_callback(sender)
            channel_key = channel.channel_key_for_sender(sender)
            if channel_key not in registered_keys:
                self._register_channel(
                    channel_key,
                    reply,
                    kind="remote",
                    metadata={
                        "adapter": "http",
                        "channel_name": channel_name,
                        "channel_id": http_cfg["channel_id"],
                        "sender": sender,
                    },
                )
                registered_keys.add(channel_key)
            channel_activity[channel_key] = time.time()
            channel_activity.move_to_end(channel_key)
            self._prune_ephemeral_channels(
                channel_activity,
                registered_keys,
                max_entries=EPHEMERAL_CHANNEL_MAX_ENTRIES,
                idle_ttl_seconds=EPHEMERAL_CHANNEL_IDLE_TTL_SECONDS,
                on_evict=_evict_channel,
            )
            logger.info("http recv %s", _summarize_inbound_message_for_log(text))
            self._handle_message(text, channel_key, reply, is_tg=False)

        logger.info(
            "HTTP channel listening name=%s bind=%s port=%s",
            channel_name,
            http_cfg["bind"],
            http_cfg["port"],
        )
        loop = asyncio.get_running_loop()
        self.mgr.set_loop(loop)
        worker_errors: list[BaseException] = []

        def run_server() -> None:
            try:
                channel.serve_forever(on_message)
            except (
                BaseException
            ) as exc:  # pragma: no cover - surfaced in async loop below
                worker_errors.append(exc)

        worker = threading.Thread(
            target=run_server,
            name=f"codecli-http-{channel_name}",
            daemon=True,
        )
        worker.start()
        try:
            while worker.is_alive():
                await asyncio.sleep(0.1)
            if worker_errors:
                error = worker_errors[0]
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    pass
                elif isinstance(error, OSError):
                    logger.error("HTTP channel error: %s", error)
                else:
                    raise error
        finally:
            logger.info("HTTP channel shutting down name=%s", channel_name)
            channel.shutdown()
            worker.join(timeout=1)
            self._http_channels.pop(channel_name, None)
            for registered_channel_key in registered_keys:
                self._unregister_channel(registered_channel_key)
            self.mgr.stop_all()

    async def run_weixin(self, channel_name: str = "user_weixin"):
        try:
            wx_cfg = load_weixin_channel_config(channel_name, self._config_path)
        except ValueError as e:
            logger.error("WeChat channel '%s' config error: %s", channel_name, e)
            return
        if not wx_cfg["enabled"] and not wx_cfg["token"]:
            print(f"微信渠道 '{channel_name}' 尚未登录，正在获取二维码...")
            qr_result = await _wx_start_login(api_base_url=wx_cfg["base_url"])
            if not qr_result.qrcode_token:
                logger.error("WeChat QR login failed: %s", qr_result.message)
                return
            print(qr_result.message)
            _wx_render_qr(qr_result.qrcode_url)

            def on_status(s: str) -> None:
                if s == "scaned":
                    print("已扫码，等待确认...")
                elif s == "refreshed":
                    print("二维码已刷新，请重新扫描。")

            print("等待扫码...")
            login_result = await _wx_wait_for_login(
                qr_result.qrcode_token,
                api_base_url=wx_cfg["base_url"],
                on_status=on_status,
            )
            if not login_result.connected:
                logger.error("WeChat login failed: %s", login_result.message)
                return
            print(login_result.message)
            _wx_save_creds(
                config_path=self._config_path,
                channel_name=channel_name,
                token=login_result.bot_token,
                account_id=login_result.account_id,
                base_url=login_result.base_url,
            )
            wx_cfg = load_weixin_channel_config(channel_name, self._config_path)

        if not wx_cfg["token"] or not wx_cfg["account_id"]:
            logger.error(
                "WeChat channel '%s' has no token or account_id.", channel_name
            )
            return

        api = WeixinApiClient(base_url=wx_cfg["base_url"], token=wx_cfg["token"])
        account_id = wx_cfg["account_id"]
        state_dir = wx_cfg["state_dir"]
        registered_keys: set[str] = set()

        def make_reply(user_id: str, ctx_token_holder: list[str]):
            loop = asyncio.get_running_loop()

            def reply(text: str, **kwargs) -> None:
                rendered = str(text).strip()
                if not rendered:
                    return
                chunks = [
                    rendered[i : i + _WX_MAX_MSG_LEN]
                    for i in range(0, len(rendered), _WX_MAX_MSG_LEN)
                ]
                for chunk in chunks:
                    future = asyncio.run_coroutine_threadsafe(
                        api.send_message(
                            user_id, ctx_token_holder[0], chunk, account_id=account_id
                        ),
                        loop,
                    )
                    # 观察后台发送结果，避免网络异常/超时静默丢结果。
                    self._observe_background_delivery_future(
                        future, label=f"Weixin send to {user_id}"
                    )

            return reply

        user_reply_cache: OrderedDict[str, tuple] = OrderedDict()
        channel_activity: OrderedDict[str, float] = OrderedDict()

        def _evict_weixin_channel(evicted_key: str) -> None:
            # evicted_key 是 channel_key（weixin:<name>:<from_user_id>）。
            user_reply_cache.pop(evicted_key.rsplit(":", 1)[-1], None)
            self._unregister_channel(evicted_key)

        def on_message(from_user_id: str, context_token: str, text: str) -> None:
            channel_key = f"weixin:{channel_name}:{from_user_id}"

            if from_user_id not in user_reply_cache:
                ctx_holder = [context_token]
                reply_fn = make_reply(from_user_id, ctx_holder)
                user_reply_cache[from_user_id] = (reply_fn, ctx_holder)
            else:
                reply_fn, ctx_holder = user_reply_cache[from_user_id]
                ctx_holder[0] = context_token
            channel_activity[channel_key] = time.time()
            channel_activity.move_to_end(channel_key)
            # 限制长期运行时按用户缓存与 channel 注册的增长。
            self._prune_ephemeral_channels(
                channel_activity,
                registered_keys,
                max_entries=EPHEMERAL_CHANNEL_MAX_ENTRIES,
                idle_ttl_seconds=EPHEMERAL_CHANNEL_IDLE_TTL_SECONDS,
                on_evict=_evict_weixin_channel,
            )

            if channel_key not in registered_keys:
                self._register_channel(
                    channel_key,
                    reply_fn,
                    kind="weixin",
                    quiet_direct_send_ack=True,
                    allow_unknown_slash_fallback=True,
                    supports_parse_mode=False,
                    supports_reply_markup=False,
                    allow_file_transfer=False,
                    metadata={
                        "adapter": "weixin",
                        "channel_name": channel_name,
                        "from_user_id": from_user_id,
                    },
                )
                registered_keys.add(channel_key)

            logger.info("weixin recv %s", _summarize_inbound_message_for_log(text))
            self._handle_message(text, channel_key, reply_fn, is_tg=False)

        monitor = WeixinMonitor(
            api=api,
            account_id=account_id,
            state_dir=state_dir,
            on_message=on_message,
        )
        self._weixin_monitors[channel_name] = monitor

        logger.info(
            "WeChat channel listening name=%s account=%s", channel_name, account_id
        )
        print(f"微信渠道已启动 (channel={channel_name}, account={account_id})")

        loop = asyncio.get_running_loop()
        self.mgr.set_loop(loop)
        await monitor.start()
        try:
            if monitor._task:
                await monitor._task
        except asyncio.CancelledError:
            pass
        finally:
            logger.info("WeChat channel shutting down name=%s", channel_name)
            await monitor.stop()
            self._weixin_monitors.pop(channel_name, None)
            for rk in registered_keys:
                self._unregister_channel(rk)
            self.mgr.stop_all()

    async def run(self, channel: str | None = None):
        if not channel:
            channel, _, _, _ = self._get_default_channel_config()
        normalized = channel.lower()
        _known_channel = (
            normalized in {"codecli", "cli", "telegram", "tool"}
            or normalized.startswith("http")
            or normalized.startswith("weixin")
        )
        if _known_channel:
            logger.info("CodeCLI starting (channel=%s)", channel)
            print(f"CodeCLI 已启动，通道: {channel}", flush=True)
        if normalized in {"codecli", "cli"}:
            await self.run_cli()
        elif normalized == "telegram":
            _, chat_name, _, _ = self._get_default_channel_config()
            await self.run_telegram(chat_name)
        elif normalized.startswith("http"):
            _, _, http_channel_name, _ = self._get_default_channel_config()
            if ":" in channel:
                http_channel_name = (
                    channel.split(":", 1)[1].strip() or http_channel_name
                )
            await self.run_http(http_channel_name)
        elif normalized.startswith("weixin"):
            _, _, _, wx_channel_name = self._get_default_channel_config()
            if ":" in channel:
                wx_channel_name = channel.split(":", 1)[1].strip() or wx_channel_name
            await self.run_weixin(wx_channel_name)
        elif normalized == "tool":
            await self.run_tool()
        else:
            logger.error("Unknown channel: %s", channel)
            print(
                f"Unknown channel: {channel!r}. Use 'cli', 'codecli', 'telegram', 'http', 'weixin', or 'tool'.",
                file=sys.stderr,
            )
