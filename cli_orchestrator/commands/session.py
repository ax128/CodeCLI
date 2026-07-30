from __future__ import annotations

from ..protocol import AgentErrorCategory, AgentErrorCode
from ..process import KEYS

SEND_USAGE = (
    "Usage: /send [#id] [--output result|stream] <text>  |  /send <id> -- <text>"
)
MODE_USAGE = "Usage: /mode [id] [result|stream]"


def _session_not_found(chat, channel_key: str, reply_fn, sid: int) -> None:
    chat._command_error(
        channel_key,
        reply_fn,
        f"Session {sid} not found.",
        code=AgentErrorCode.SESSION_NOT_FOUND.value,
        category=AgentErrorCategory.SESSION,
    )


def _send_session_payload(
    chat,
    sid: int,
    payload: str,
    channel_key: str,
    reply_fn,
    *,
    success_message: str,
    usage_message: str,
    output_mode: str | None = None,
    command_mode: str = "direct_text",
) -> None:
    if not payload.strip():
        chat._command_error(channel_key, reply_fn, usage_message)
        return
    try:
        try:
            if output_mode is None:
                chat.send_to_session(
                    sid, payload, channel_key, command_mode=command_mode
                )
            else:
                chat.send_to_session(
                    sid,
                    payload,
                    channel_key,
                    output_mode=output_mode,
                    command_mode=command_mode,
                )
        except TypeError as e:
            if "command_mode" not in str(e):
                raise
            if output_mode is None:
                chat.send_to_session(sid, payload, channel_key)
            else:
                chat.send_to_session(sid, payload, channel_key, output_mode=output_mode)
        reply_fn(success_message)
    except RuntimeError as e:
        chat._raise_or_reply_exception(
            channel_key, reply_fn, e, message=f"Session {sid}: {e}"
        )
    except KeyError:
        _session_not_found(chat, channel_key, reply_fn, sid)


def _send_named_key(
    chat,
    sid: int,
    key_name: str,
    channel_key: str,
    reply_fn,
    *,
    success_message: str,
) -> None:
    if key_name not in KEYS:
        chat._command_error(
            channel_key,
            reply_fn,
            f"Unknown key: {key_name}\nKeys: {', '.join(sorted(KEYS.keys()))}",
        )
        return
    try:
        chat.mgr.send_key(sid, key_name)
        reply_fn(success_message)
    except RuntimeError as e:
        chat._raise_or_reply_exception(
            channel_key, reply_fn, e, message=f"Session {sid}: {e}"
        )
    except KeyError:
        _session_not_found(chat, channel_key, reply_fn, sid)


def _ensure_session_exists(chat, sid: int) -> None:
    chat.mgr.get_status(sid)


def handle_session_command(
    chat, cmd: str, parts: list[str], channel_key: str, reply_fn, is_tg: bool
) -> bool:
    if cmd == "/send":
        if len(parts) < 2:
            chat._command_error(channel_key, reply_fn, SEND_USAGE)
            return True
        args = parts[1:]
        sid = None
        output_mode = None
        payload = ""

        if "--" in args:
            # 形式 /send <id> -- <text>：-- 前必须是单个数字 session id，-- 后是 payload。
            sep = args.index("--")
            head, payload_tokens = args[:sep], args[sep + 1 :]
            if len(head) == 1 and head[0].isdigit():
                sid = int(head[0])
                payload = " ".join(payload_tokens)
            else:
                chat._command_error(channel_key, reply_fn, SEND_USAGE)
                return True
        else:
            # 形式 /send [#id] [--output result|stream] <text>
            if args[0].startswith("#") and args[0][1:].isdigit():
                sid = int(args[0][1:])
                args = args[1:]
            if args[:1] == ["--output"]:
                if len(args) < 2:
                    chat._command_error(channel_key, reply_fn, SEND_USAGE)
                    return True
                try:
                    output_mode = chat._normalize_output_mode(args[1])
                except ValueError as e:
                    chat._command_error(channel_key, reply_fn, str(e))
                    return True
                args = args[2:]
            if not args:
                chat._command_error(channel_key, reply_fn, SEND_USAGE)
                return True
            # 前导裸数字的歧义处理：
            #  - "/send N"（仅此一个数字）：视为 session id 且缺 payload -> 报 usage
            #  - "/send N <text>" 且有活跃会话：N 是 payload 的一部分，发到活跃会话
            #  - "/send N <text>" 且无活跃会话：N 是显式 session id
            if sid is None and args[0].isdigit():
                if len(args) == 1:
                    chat._command_error(channel_key, reply_fn, SEND_USAGE)
                    return True
                if chat._active.get(channel_key) is None:
                    sid = int(args[0])
                    args = args[1:]
            payload = " ".join(args)

        if not payload.strip():
            chat._command_error(channel_key, reply_fn, SEND_USAGE)
            return True
        if sid is None:
            sid = chat._active.get(channel_key)
        if not sid:
            chat._command_error(
                channel_key,
                reply_fn,
                "No active session. /send #<id> <text>",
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
            success_message=f"Sent -> session {sid}",
            usage_message=SEND_USAGE,
            output_mode=output_mode,
            command_mode="send_command",
        )
        return True

    if cmd == "/y":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        _send_session_payload(
            chat,
            sid,
            "y",
            channel_key,
            reply_fn,
            success_message=f"Sent 'y' -> session {sid}",
            usage_message="Usage: /y [id]",
            command_mode="confirmation",
        )
        return True

    if cmd == "/n":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        _send_session_payload(
            chat,
            sid,
            "n",
            channel_key,
            reply_fn,
            success_message=f"Sent 'n' -> session {sid}",
            usage_message="Usage: /n [id]",
            command_mode="confirmation",
        )
        return True

    if cmd == "/mode":
        args = parts[1:]
        if args[:1] and args[0].isdigit():
            sid = int(args[0])
            args = args[1:]
        else:
            sid = chat._active.get(channel_key)
        if sid is None:
            chat._command_error(
                channel_key,
                reply_fn,
                "No active session. /mode <id> [result|stream]",
                code=AgentErrorCode.SESSION_NOT_FOUND.value,
                category=AgentErrorCategory.SESSION,
            )
            return True
        if len(args) > 1:
            chat._command_error(channel_key, reply_fn, MODE_USAGE)
            return True
        try:
            _ensure_session_exists(chat, sid)
            if not args:
                reply_fn(
                    f"Session {sid} output mode: {chat._get_session_output_mode(sid)}"
                )
                return True
            output_mode = chat._set_session_output_mode(sid, args[0])
            reply_fn(f"Session {sid} output mode set to {output_mode}.")
        except ValueError as e:
            chat._command_error(channel_key, reply_fn, str(e))
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/key":
        if len(parts) < 2:
            chat._command_error(
                channel_key,
                reply_fn,
                f"Usage: /key [id] <name>\nKeys: {', '.join(sorted(KEYS.keys()))}",
            )
            return True
        if len(parts) >= 3 and parts[1].isdigit():
            sid = int(parts[1])
            key_name = parts[2].lower()
        else:
            sid = chat._active.get(channel_key)
            key_name = parts[1].lower()
        if not sid:
            chat._command_error(
                channel_key,
                reply_fn,
                "No active session. /key <id> <name>",
                code=AgentErrorCode.SESSION_NOT_FOUND.value,
                category=AgentErrorCategory.SESSION,
            )
            return True
        _send_named_key(
            chat,
            sid,
            key_name,
            channel_key,
            reply_fn,
            success_message=f"Key [{key_name}] -> session {sid}",
        )
        return True

    if cmd == "/output":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            buf = chat.mgr.get_output(sid)
            tail = buf[-1500:].strip() if buf else "(no output)"
            chat._reply_preformatted(
                channel_key, reply_fn, tail, limit=1500, is_tg=is_tg
            )
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/screen":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            scr = chat.mgr.get_screen(sid)
            if not scr.strip():
                reply_fn("No output yet. Send a message to run a prompt.")
            else:
                chat._reply_preformatted(
                    channel_key, reply_fn, scr, limit=3200, is_tg=is_tg
                )
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/interrupt":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            chat.mgr.interrupt(sid)
            reply_fn(f"Ctrl+C -> session {sid}")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/restart":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            new_sid = chat.mgr.restart(sid)
            chat._move_session_ownership(sid, new_sid)
            chat._move_session_output_mode(sid, new_sid)
            chat._active[channel_key] = new_sid
            chat._reply_status(new_sid, reply_fn, is_tg, header="Restarted")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/status":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            chat._reply_status(sid, reply_fn, is_tg)
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/logs":
        tail = 20
        sid = chat._active.get(channel_key)
        args = parts[1:]
        if len(args) == 1 and args[0].isdigit():
            value = int(args[0])
            if sid is not None:
                tail = value
            else:
                sid = value
        elif args:
            if args[0].isdigit():
                sid = int(args[0])
            if len(args) > 1 and args[1].isdigit():
                tail = int(args[1])
        if sid is None:
            chat._command_error(
                channel_key,
                reply_fn,
                "No active session. /logs <id> [lines]",
                code=AgentErrorCode.SESSION_NOT_FOUND.value,
                category=AgentErrorCategory.SESSION,
            )
            return True
        try:
            logs = chat.mgr.get_logs(sid, tail=tail)
            if not logs:
                reply_fn(f"(session {sid}: no logs yet)")
            else:
                header = (
                    f"Session {sid}:"
                    if chat._channel_kind(channel_key, is_tg=is_tg) == "telegram"
                    else f"[session {sid}]"
                )
                chat._reply_preformatted(
                    channel_key, reply_fn, logs, header=header, limit=3200, is_tg=is_tg
                )
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/stop":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            chat.mgr.interrupt(sid)
            reply_fn(f"Stopped current task -> session {sid}")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/kill":
        if len(parts) < 2:
            chat._command_error(
                channel_key, reply_fn, "Usage: /kill <id>  or  /kill all"
            )
            return True
        arg = parts[1].strip().lower()
        if arg == "all":
            chat.mgr.kill_all()
            chat._active.clear()
            chat._session_ownership.clear()
            chat._session_output_modes.clear()
            reply_fn("All sessions killed.")
            return True
        if not arg.isdigit():
            chat._command_error(
                channel_key, reply_fn, "Usage: /kill <id>  or  /kill all"
            )
            return True
        sid = int(arg)
        try:
            chat.mgr.kill(sid)
            chat._clear_session_ownership(sid)
            chat._clear_session_output_mode(sid)
            for key in list(chat._active):
                if chat._active.get(key) == sid:
                    del chat._active[key]
            reply_fn(f"Session {sid} killed.")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/list":
        sessions = chat.mgr.list_sessions()
        if not sessions:
            reply_fn("No sessions.")
            return True
        chat._reply_session_list(sessions, channel_key, reply_fn, is_tg=is_tg)
        return True

    if cmd == "/use":
        if len(parts) < 2 or not parts[1].isdigit():
            chat._command_error(channel_key, reply_fn, "Usage: /use <id>")
            return True
        sid = int(parts[1])
        try:
            chat.mgr.get_session(sid)
            chat._active[channel_key] = sid
            chat._reply_status(sid, reply_fn, is_tg, header="Switched")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/all":
        sessions = chat.mgr.list_sessions()
        if not sessions:
            reply_fn("No sessions.")
            return True
        for session in sessions:
            try:
                chat._reply_status(session["id"], reply_fn, is_tg)
            except KeyError:
                pass
        return True

    if cmd == "/watch":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            chat.mgr.add_watch(sid, channel_key)
            reply_fn(f"Watching session {sid}. /unwatch {sid} to stop.")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/unwatch":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        chat.mgr.remove_watch(sid, channel_key)
        reply_fn(f"Stopped watching session {sid}.")
        return True

    if cmd == "/owner":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            _ensure_session_exists(chat, sid)
            reply_fn("\n".join(chat._ownership_lines(sid)))
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/claim":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            _ensure_session_exists(chat, sid)
            chat._claim_session(sid, channel_key)
            reply_fn(f"Claimed session {sid}.")
        except RuntimeError as e:
            chat._command_error(channel_key, reply_fn, str(e))
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd == "/handoff":
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        try:
            _ensure_session_exists(chat, sid)
            ownership = chat._get_session_ownership(sid)
            if ownership is None or ownership.control_channel_key != channel_key:
                owner = (
                    ownership.control_channel_key
                    if ownership and ownership.control_channel_key
                    else "(none)"
                )
                chat._command_error(
                    channel_key,
                    reply_fn,
                    f"Session {sid} is owned by {owner}.",
                )
                return True
            chat._handoff_session(sid)
            reply_fn(f"Session {sid} is now available for claim.")
        except KeyError:
            _session_not_found(chat, channel_key, reply_fn, sid)
        return True

    if cmd in ("/enter", "/esc", "/tab", "/up", "/down", "/space"):
        key_name = cmd.lstrip("/")
        sid = chat._require_sid(parts, channel_key, reply_fn)
        if sid is None:
            return True
        _send_named_key(
            chat,
            sid,
            key_name,
            channel_key,
            reply_fn,
            success_message=f"[{key_name}] -> session {sid}",
        )
        return True

    return False
