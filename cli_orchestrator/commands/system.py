from __future__ import annotations

import os
import subprocess
import sys

from ..logger import logger
from ..protocol import AgentErrorCategory, AgentErrorCode


def _shutdown_process(chat, code: int = 0) -> None:
    """请求进程退出。

    先让通道 runner 停下来（``request_shutdown``），再 raise SystemExit：
    主线程（本地 CLI）会直接退出；Telegram executor 线程里 SystemExit 会随
    future 回到事件循环；HTTP 请求线程里则由 HTTPChannel 就地捕获，退出靠
    上面的 shutdown 完成。用 SystemExit 而非 ``os._exit``，保留 finally/atexit 清理。
    """
    chat.request_shutdown()
    sys.exit(code)


def handle_system_command(
    chat, cmd: str, parts: list[str], channel_key: str, reply_fn, is_tg: bool
) -> bool:
    if cmd == "/ping":
        summary = chat.mgr.get_runtime_summary()
        reply_fn(
            f"Online. {summary['total_sessions']} sessions, {summary['running_sessions']} running."
        )
        return True

    if cmd == "/info":
        chat._reply_info(channel_key, reply_fn, is_tg=is_tg)
        return True

    if cmd == "/stopall":
        sessions = chat.mgr.list_sessions()
        interrupted = 0
        for session in sessions:
            try:
                chat.mgr.interrupt(session["id"])
                interrupted += 1
            except (KeyError, Exception):
                pass
        reply_fn(f"Stopped {interrupted} running tasks.")
        return True

    if cmd == "/exit":
        if chat._is_tool_channel(channel_key):
            chat._command_error(
                channel_key,
                reply_fn,
                "Embedded tool mode cannot terminate the host process. Use /stopall to stop managed sessions.",
                code=AgentErrorCode.UNSUPPORTED_OPERATION.value,
                category=AgentErrorCategory.RUNTIME,
            )
            return True
        reply_fn("Stopping all sessions...")
        chat.mgr.stop_all()
        chat._active.clear()
        chat._session_ownership.clear()
        reply_fn("All sessions stopped. Shutting down.")
        logger.info("shutdown requested")
        _shutdown_process(chat)

    if cmd == "/reboot":
        if chat._is_tool_channel(channel_key):
            chat._command_error(
                channel_key,
                reply_fn,
                "Embedded tool mode cannot reboot the host process. Use /stopall and start a fresh tool runtime instead.",
                code=AgentErrorCode.UNSUPPORTED_OPERATION.value,
                category=AgentErrorCategory.RUNTIME,
            )
            return True
        try:
            subprocess.Popen([sys.executable] + sys.argv, cwd=os.getcwd())
        except OSError as e:
            logger.error("reboot spawn failed: %s", e)
            chat._raise_or_reply_exception(
                channel_key, reply_fn, e, message=f"Reboot failed: {e}"
            )
            return True
        reply_fn("Stopping all sessions...")
        chat.mgr.stop_all()
        chat._active.clear()
        chat._session_ownership.clear()
        reply_fn("Rebooting...")
        logger.info("reboot requested")
        _shutdown_process(chat)

    if cmd == "/help":
        topic = parts[1].lower() if len(parts) > 1 else ""
        chat._reply_help(topic, channel_key, reply_fn, is_tg=is_tg)
        return True

    return False
