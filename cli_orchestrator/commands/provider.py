from __future__ import annotations

import os

from ..adapters import build_command, list_tools
from ..logger import logger
from ..protocol import AgentErrorCategory, AgentErrorCode
from .common import CURSOR_SHORTCUTS, QUICK_TOOLS, REQUIRE_CWD_IN_TOOL_MODE_MSG
from .provider_parsing import parse_optional_launch_cwd, parse_start_command


def _tool_mode_requires_cwd(chat, channel_key: str, reply_fn, *, has_explicit_cwd: bool) -> bool:
    if chat._is_tool_channel(channel_key) and not has_explicit_cwd:
        chat._command_error(channel_key, reply_fn, REQUIRE_CWD_IN_TOOL_MODE_MSG)
        return True
    return False


def _cursor_subcommand_has_explicit_cwd(chat, args: list[str]) -> bool:
    """Infer whether cursor advanced shortcuts were given an explicit cwd.

    /cursor-resume [chat-id] [cwd]
    /cursor-worktree [name] [cwd]

    A single argument is explicit cwd only when it resolves to an existing directory.
    Two arguments always mean the second token is the cwd position.
    """
    if len(args) >= 2:
        return True
    if len(args) != 1:
        return False
    try:
        candidate = chat._resolve_dir_path(args[0])
    except ValueError:
        return False
    return os.path.isdir(candidate)


def _resolve_launch_cwd(chat, args: list[str], channel_key: str, reply_fn) -> str | None:
    try:
        return parse_optional_launch_cwd(
            args,
            default_cwd=chat._work_dir,
            resolve_dir_path=chat._resolve_dir_path,
        )
    except ValueError as e:
        chat._command_error(channel_key, reply_fn, str(e))
        return None


def _start_tool_session(chat, tool: str, cwd: str, channel_key: str, reply_fn, is_tg: bool, extra_args: list[str] | None = None) -> bool:
    chat._start_tool_session(tool, cwd, channel_key, reply_fn, is_tg, extra_args=extra_args)
    return True


def _start_tool_with_optional_cwd(
    chat,
    tool: str,
    args: list[str],
    channel_key: str,
    reply_fn,
    is_tg: bool,
    *,
    extra_args: list[str] | None = None,
) -> bool:
    if _tool_mode_requires_cwd(chat, channel_key, reply_fn, has_explicit_cwd=bool(args)):
        return True
    cwd = _resolve_launch_cwd(chat, args, channel_key, reply_fn)
    if cwd is None:
        return True
    return _start_tool_session(chat, tool, cwd, channel_key, reply_fn, is_tg, extra_args=extra_args)


def _run_cursor_subcommand(chat, args: list[str], title: str, channel_key: str, reply_fn, is_tg: bool) -> bool:
    returncode, output = chat._run_tool_once("cursor", args)
    if returncode != 0:
        chat._command_error(
            channel_key,
            reply_fn,
            output or f"{title} failed ({returncode})",
            code=AgentErrorCode.PROCESS_EXIT_ERROR.value,
            category=AgentErrorCategory.PROVIDER,
            provider="cursor",
        )
        return True
    chat._reply_command_output(title, returncode, output, reply_fn, is_tg)
    return True


def handle_provider_command(chat, cmd: str, parts: list[str], text: str, channel_key: str, reply_fn, is_tg: bool) -> bool:
    if cmd == "/bash":
        chat._handle_bash(parts, text, channel_key, reply_fn, is_tg)
        return True

    if cmd.lstrip("/") in QUICK_TOOLS:
        return _start_tool_with_optional_cwd(
            chat,
            cmd.lstrip("/"),
            parts[1:],
            channel_key,
            reply_fn,
            is_tg,
        )

    if cmd in CURSOR_SHORTCUTS:
        return _start_tool_with_optional_cwd(
            chat,
            "cursor",
            parts[1:],
            channel_key,
            reply_fn,
            is_tg,
            extra_args=CURSOR_SHORTCUTS[cmd],
        )

    if cmd == "/cursor-resume":
        if _tool_mode_requires_cwd(
            chat,
            channel_key,
            reply_fn,
            has_explicit_cwd=_cursor_subcommand_has_explicit_cwd(chat, parts[1:]),
        ):
            return True
        try:
            extra_args, cwd = chat._parse_cursor_resume(parts[1:])
        except ValueError as e:
            chat._command_error(channel_key, reply_fn, str(e))
            return True
        return _start_tool_session(chat, "cursor", cwd, channel_key, reply_fn, is_tg, extra_args=extra_args)

    if cmd == "/cursor-worktree":
        if _tool_mode_requires_cwd(
            chat,
            channel_key,
            reply_fn,
            has_explicit_cwd=_cursor_subcommand_has_explicit_cwd(chat, parts[1:]),
        ):
            return True
        try:
            extra_args, cwd = chat._parse_cursor_worktree(parts[1:])
        except ValueError as e:
            chat._command_error(channel_key, reply_fn, str(e))
            return True
        return _start_tool_session(chat, "cursor", cwd, channel_key, reply_fn, is_tg, extra_args=extra_args)

    if cmd == "/cursor-ls":
        return _run_cursor_subcommand(chat, ["ls"], "Cursor Chats", channel_key, reply_fn, is_tg)

    if cmd == "/cursor-models":
        return _run_cursor_subcommand(chat, ["models"], "Cursor Models", channel_key, reply_fn, is_tg)

    if cmd == "/cursor-model":
        if len(parts) < 2:
            chat._command_error(channel_key, reply_fn, "Usage: /cursor-model <model> [cwd]")
            return True
        if _tool_mode_requires_cwd(chat, channel_key, reply_fn, has_explicit_cwd=len(parts) > 2):
            return True
        try:
            cwd = chat._resolve_dir_path(parts[2] if len(parts) > 2 else None)
        except ValueError as e:
            chat._command_error(channel_key, reply_fn, str(e))
            return True
        return _start_tool_session(chat, "cursor", cwd, channel_key, reply_fn, is_tg, extra_args=["--model", parts[1]])

    if cmd == "/start":
        try:
            start_spec = parse_start_command(
                parts,
                default_cwd=chat._work_dir,
                resolve_dir_path=chat._resolve_dir_path,
                known_tools=list_tools(),
            )
        except ValueError as e:
            chat._command_error(channel_key, reply_fn, str(e))
            return True
        if chat._is_tool_channel(channel_key) and not start_spec.cwd_explicit:
            chat._command_error(channel_key, reply_fn, REQUIRE_CWD_IN_TOOL_MODE_MSG)
            return True
        if not os.path.isdir(start_spec.cwd):
            chat._command_error(channel_key, reply_fn, f"Directory not found: {start_spec.cwd}")
            return True
        chat._ensure_worked_path(start_spec.cwd)
        try:
            command = start_spec.command
            if start_spec.tool_name:
                command = build_command(
                    start_spec.tool_name,
                    chat._normalize_tool_args(start_spec.tool_name, start_spec.tool_args),
                )
            sid = chat.mgr.start_cli(command, start_spec.cwd, tool=start_spec.tool_name)
            chat._active[channel_key] = sid
            chat._set_session_owner(sid, channel_key)
            chat._reply_status(sid, reply_fn, is_tg, header="Started")
        except Exception as e:
            logger.error("start failed: %s", e)
            chat._raise_or_reply_exception(channel_key, reply_fn, e, message=f"Failed: {e}")
        return True

    if cmd == "/clis":
        chat._reply_cli_picker(channel_key, reply_fn, is_tg=is_tg)
        return True

    return False
