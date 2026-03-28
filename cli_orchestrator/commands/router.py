from __future__ import annotations

from ..protocol import AgentErrorCategory, AgentErrorCode
from .common import ALIASES, CURSOR_SHORTCUTS, QUICK_TOOLS
from .provider import handle_provider_command
from .session import _send_session_payload, handle_session_command
from .system import handle_system_command
from .workspace import handle_workspace_command

_PROVIDER_COMMANDS = {f"/{tool}" for tool in QUICK_TOOLS} | set(CURSOR_SHORTCUTS) | {
    "/cursor-resume",
    "/cursor-worktree",
    "/cursor-ls",
    "/cursor-models",
    "/cursor-model",
    "/start",
    "/clis",
}

_WORKSPACE_COMMANDS = {
    "/cat",
    "/file",
    "/pwd",
    "/ls",
    "/cd",
    "/paths",
    "/pathadd",
    "/pathdel",
    "/pathclear",
}

_SESSION_COMMANDS = {
    "/send",
    "/y",
    "/n",
    "/mode",
    "/key",
    "/output",
    "/screen",
    "/interrupt",
    "/restart",
    "/status",
    "/logs",
    "/stop",
    "/kill",
    "/list",
    "/use",
    "/all",
    "/watch",
    "/unwatch",
    "/owner",
    "/claim",
    "/handoff",
    "/enter",
    "/esc",
    "/tab",
    "/up",
    "/down",
    "/space",
}

_SYSTEM_COMMANDS = {
    "/ping",
    "/info",
    "/stopall",
    "/exit",
    "/reboot",
    "/help",
}

_KNOWN_COMMANDS = _PROVIDER_COMMANDS | _WORKSPACE_COMMANDS | _SESSION_COMMANDS | _SYSTEM_COMMANDS


def normalize_command_token(token: str) -> str:
    return token.strip().lower().split("@", 1)[0]


def is_known_command_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return False
    # Only inspect the first token so malformed-but-known commands still go
    # through the normal command parser and preserve existing error messages.
    cmd = normalize_command_token(stripped.split(None, 1)[0])
    if cmd in ALIASES:
        cmd = ALIASES[cmd]
    return (len(cmd) > 1 and cmd[1:].isdigit()) or cmd in _KNOWN_COMMANDS


def _handle_direct_session_target(chat, cmd: str, parts: list[str], channel_key: str, reply_fn, is_tg: bool) -> bool:
    if len(cmd) < 2 or cmd[0] != "/" or not cmd[1:].isdigit():
        return False
    sid = int(cmd[1:])
    payload = " ".join(parts[1:]) if len(parts) > 1 else ""
    if not payload:
        try:
            chat._reply_status(sid, reply_fn, is_tg)
        except KeyError:
            chat._command_error(
                channel_key,
                reply_fn,
                f"Session {sid} not found.",
                code=AgentErrorCode.SESSION_NOT_FOUND.value,
                category=AgentErrorCategory.SESSION,
            )
        return True
    _send_session_payload(
        chat,
        sid,
        payload,
        channel_key,
        reply_fn,
        success_message=f"-> session {sid}",
        usage_message=f"Session {sid} message cannot be empty.",
        command_mode="direct_session_target",
    )
    return True


def handle_command(chat, text: str, channel_key: str, reply_fn, is_tg: bool = False) -> None:
    parts = chat._split_command(text, reply_fn, channel_key=channel_key)
    if not parts:
        return
    cmd = normalize_command_token(parts[0])

    if cmd in ALIASES:
        cmd = ALIASES[cmd]

    if _handle_direct_session_target(chat, cmd, parts, channel_key, reply_fn, is_tg):
        return
    if handle_provider_command(chat, cmd, parts, text, channel_key, reply_fn, is_tg):
        return
    if handle_workspace_command(chat, cmd, parts, channel_key, reply_fn, is_tg):
        return
    if handle_session_command(chat, cmd, parts, channel_key, reply_fn, is_tg):
        return
    if handle_system_command(chat, cmd, parts, channel_key, reply_fn, is_tg):
        return

    chat._command_error(channel_key, reply_fn, f"Unknown: {cmd}. /help")
