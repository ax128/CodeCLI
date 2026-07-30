import asyncio
import os
import queue
import threading
import time
from datetime import datetime
from .models import (
    SessionInfo,
    State,
    state_to_session_state,
    state_to_turn_state,
    strip_ansi,
)
from .process import CLIProcess, _split_command_argv
from .store import SessionStore
from .adapters import get_adapter, build_command
from .manager_features import (
    SessionManagerNotifyMixin,
    SessionManagerRestoreMixin,
    SessionManagerWatcherMixin,
)
from .tools import get_tool_adapter, ToolAdapter
from .io_utils import tail_text_file
from .logger import audit_extra, logger

LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")
# 启动后仅保留/恢复最近 1 小时内有活动的会话，超过视为过期并清理
RESTORE_TTL_SECONDS = 1 * 60 * 60


# States that trigger notification
_NOTIFY_STATES = {"need_confirmation", "completed", "error", "stopped", "idle"}

# 单个进程允许托管的最大会话数，防止无限制创建拖垮宿主。
MAX_SESSIONS = 20
# 统一事件队列容量：满时丢弃当前事件而不是阻塞生产者（避免 watcher/notify 线程卡死）。
# 丢弃计数与节流日志间隔见 manager_features/notify.py。
MAX_EVENT_QUEUE_SIZE = 1000

# Fallback adapter for unknown tools (pure pyte, no chrome filtering)
_FALLBACK_ADAPTER = ToolAdapter(name="generic", command="", tui=False)


class SessionManager(
    SessionManagerNotifyMixin,
    SessionManagerRestoreMixin,
    SessionManagerWatcherMixin,
):
    def __init__(self, boot_ts: str | None = None):
        self.boot_ts = boot_ts or datetime.now().strftime("%m%d-%H%M")
        self.store = SessionStore(boot_ts=self.boot_ts)
        self._sessions: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._next_id = 1
        self._loop: asyncio.AbstractEventLoop | None = None
        self._on_state_change = None
        self._on_watch_output = None
        self._on_turn_complete = None
        self._watchers: dict[
            int, set[str]
        ] = {}  # sid -> set of watch subscriber channel keys
        # 统一事件队列：state_change 和 turn_complete 使用同一个 queue + worker，
        # 保证同一 session 的状态通知先于回复投递到达 Chat 层，
        # 避免两个独立 worker 线程的不确定执行顺序导致 pending_send 去重失效
        self._event_queue: queue.Queue[tuple[str, tuple] | None] = queue.Queue(
            maxsize=MAX_EVENT_QUEUE_SIZE
        )
        self._event_queue_dropped = 0
        self._event_queue_last_drop_log = 0.0
        # 已预占 sid、但尚未写回 _sessions 的启动数（MAX_SESSIONS 限额的一部分）。
        self._pending_starts = 0
        self._event_worker_thread = threading.Thread(
            target=self._event_worker,
            name="event-worker",
            daemon=True,
        )
        self._event_worker_thread.start()
        # 兼容旧接口：保留独立引用供 _notify / _enqueue_turn_complete 使用
        self._notify_queue = self._event_queue  # type alias
        self._turn_complete_queue = self._event_queue  # type alias
        self._notify_states = _NOTIFY_STATES
        self._restore_ttl_seconds = RESTORE_TTL_SECONDS
        os.makedirs(LOG_DIR, exist_ok=True)
        self._cleanup_persisted_sessions()
        logger.info("boot timestamp: %s", self.boot_ts)

    def set_notify(self, callback):
        """Register state change callback: fn(sid, old_state, new_state, status_dict)"""
        self._on_state_change = callback

    def set_watch_notify(self, callback):
        """Register watch output callback: fn(sid, text, watchers_set)"""
        self._on_watch_output = callback

    def set_turn_complete_notify(self, callback):
        """Register turn-complete callback: fn(sid, delta_text) for message-center delivery."""
        self._on_turn_complete = callback

    def _get_adapter(self, session: dict) -> ToolAdapter:
        """Get the ToolAdapter for a session, fallback to generic."""
        return session.get("tool_adapter") or _FALLBACK_ADAPTER

    @staticmethod
    def _command_argv(command: str) -> list[str]:
        return _split_command_argv(command)

    @staticmethod
    def _ensure_transport(proc) -> None:
        """Ensure process satisfies SessionTransport so manager can rely on explicit contract."""
        for method in (
            "start",
            "stop",
            "is_running",
            "interrupt",
            "get_screen",
            "send",
            "sendline",
        ):
            if not callable(getattr(proc, method, None)):
                raise TypeError(f"process missing required method: {method}")
        for method in ("get_session_id", "set_session_id"):
            if not callable(getattr(proc, method, None)):
                raise TypeError(f"process missing required method: {method}")

    @staticmethod
    def _current_output(session: dict) -> str:
        return session["prev_cleaned"] if session["tui"] else session["buffer"]

    def _snapshot_send_state(
        self, session: dict, info: SessionInfo
    ) -> dict[str, object]:
        return {
            "last_user_input": info.last_user_input,
            "status": info.status,
            "last_active_at": info.last_active_at,
            "last_output_time": session["last_output_time"],
            "last_notify_text": session["last_notify_text"],
            "output_length_at_send": session["output_length_at_send"],
            "prev_state": session["prev_state"],
            "last_send_time": session["last_send_time"],
        }

    def _prime_send_state(self, session: dict, info: SessionInfo, text: str) -> None:
        info.last_user_input = text
        info.status = State.RUNNING
        info.last_active_at = datetime.now().isoformat(timespec="seconds")
        session["last_output_time"] = time.time()
        current_output = self._current_output(session)
        session["last_notify_text"] = current_output
        session["output_length_at_send"] = len(current_output)
        session["prev_state"] = "running"
        session["last_send_time"] = time.time()

    def _restore_send_state(
        self, session: dict, info: SessionInfo, snapshot: dict[str, object]
    ) -> None:
        last_user_input = snapshot["last_user_input"]
        status = snapshot["status"]
        last_active_at = snapshot["last_active_at"]
        info.last_user_input = (
            last_user_input if isinstance(last_user_input, str) else ""
        )
        info.status = status if isinstance(status, (State, str)) else State.UNKNOWN
        info.last_active_at = last_active_at if isinstance(last_active_at, str) else ""
        session["last_output_time"] = snapshot["last_output_time"]
        session["last_notify_text"] = snapshot["last_notify_text"]
        session["output_length_at_send"] = snapshot["output_length_at_send"]
        session["prev_state"] = snapshot["prev_state"]
        session["last_send_time"] = snapshot["last_send_time"]

    def _rollback_failed_start(self, sid: int, proc, setup_error: Exception) -> None:
        with self._lock:
            session = self._sessions.pop(sid, None)
        task = session.get("task") if session else None
        if task is not None:
            try:
                task.cancel()
            except Exception as e:
                logger.warning(
                    "session %d watcher cancel failed during rollback: %s", sid, e
                )
        try:
            proc.stop()
        except Exception as e:
            logger.warning("session %d rollback stop failed: %s", sid, e)
        logger.error("session %d setup failed: %s", sid, setup_error)

    def start_cli(self, command: str, cwd: str, tool: str | None = None) -> int:
        with self._lock:
            # 惰性清理：移除已停止且不再运行的 session，防止无限增长
            stopped_sids = [
                k
                for k, v in self._sessions.items()
                if v["info"].status in (State.STOPPED, "stopped")
                and not v["process"].is_running()
            ]
            for k in stopped_sids:
                del self._sessions[k]
            # 把尚未写回 _sessions 的并发启动一并计入：session 是在锁外 proc.start()
            # 之后才入表的，只看 len(self._sessions) 会让并发调用一起穿过上限。
            in_flight = getattr(self, "_pending_starts", 0)
            if len(self._sessions) + in_flight >= MAX_SESSIONS:
                raise RuntimeError(
                    f"Too many sessions ({len(self._sessions) + in_flight} >= {MAX_SESSIONS}); "
                    "stop or kill some before starting more."
                )
            self._pending_starts = in_flight + 1
            sid = self._next_id
            self._next_id += 1

        try:
            return self._start_cli_locked_slot(sid, command, cwd, tool)
        finally:
            with self._lock:
                self._pending_starts = max(0, self._pending_starts - 1)

    def _start_cli_locked_slot(
        self, sid: int, command: str, cwd: str, tool: str | None
    ) -> int:
        """start_cli 的主体；sid 与并发名额已由调用方在锁内预占。"""

        if not tool:
            argv = self._command_argv(command)
            base = argv[0] if argv else ""
            adapter = get_adapter(base)
            if adapter:
                tool = base

        adapter = get_adapter(tool) if tool else None
        if adapter and command == tool:
            tool_name = tool if tool is not None else ""
            command = build_command(tool_name)

        tool_adapter = get_tool_adapter(tool) if tool else None
        proc = (
            tool_adapter.create_process(command, cwd)
            if tool_adapter
            else CLIProcess(command, cwd)
        )
        self._ensure_transport(proc)
        try:
            proc.start()
        except Exception as e:
            logger.error("session start spawn failed: %s", e)
            raise

        now = datetime.now().isoformat(timespec="seconds")
        date_str = datetime.now().strftime("%Y%m%d_%H%M")
        argv = self._command_argv(command)
        cli_name = tool or (argv[0] if argv else "session")
        log_path = os.path.join(
            LOG_DIR, f"codecli_{cli_name}_session{sid}_{date_str}.log"
        )

        get_pid = getattr(proc, "get_pid", None)
        pid = get_pid() if callable(get_pid) else None
        info = SessionInfo(
            id=sid,
            command=command,
            cwd=cwd,
            tool=tool,
            status=State.STARTING,
            created_at=now,
            last_active_at=now,
            log_path=log_path,
            process_id=pid,
        )

        try:
            with self._lock:
                self._sessions[sid] = {
                    "info": info,
                    "process": proc,
                    "task": None,
                    "last_output_time": time.time(),
                    "buffer": "",
                    "rendered": "",
                    "prev_cleaned": "",
                    "tool": tool,
                    "tool_adapter": tool_adapter,
                    "tui": tool_adapter.tui if tool_adapter else False,
                    "last_notify_text": "",  # for delta notifications
                    "output_length_at_send": 0,  # length of buffer/prev_cleaned at last send, for correct delta after trim
                    "prev_state": "starting",  # 用于第二次及以后完成时能触发 running->completed 通知
                    "last_send_time": 0.0,  # 用户发送后 3 秒才开启 TUI 轮询；收到 completed 后清零，不再查询
                }
            self.store.save(info)
            self._start_watcher(sid)
        except Exception as e:
            self._rollback_failed_start(sid, proc, e)
            raise

        logger.info(
            "session %d started: %s @ %s",
            sid,
            command,
            cwd,
            extra=audit_extra(session_id=sid, provider=tool),
        )
        return sid

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def _start_watcher(self, sid: int):
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.get_event_loop()
            self._loop = loop
        task = asyncio.run_coroutine_threadsafe(self._watch(sid), loop)
        self._sessions[sid]["task"] = task

    # Shortcuts
    def start_claude(self, cwd: str, extra_args: list[str] | None = None) -> int:
        return self.start_cli(build_command("claude", extra_args), cwd, tool="claude")

    def start_cursor(self, cwd: str, extra_args: list[str] | None = None) -> int:
        return self.start_cli(build_command("cursor", extra_args), cwd, tool="cursor")

    def start_opencode(self, cwd: str, extra_args: list[str] | None = None) -> int:
        return self.start_cli(
            build_command("opencode", extra_args), cwd, tool="opencode"
        )

    def start_codex(self, cwd: str, extra_args: list[str] | None = None) -> int:
        return self.start_cli(build_command("codex", extra_args), cwd, tool="codex")

    def send(self, session_id: int, text: str):
        """Send a line of text — delegates to adapter.send_message()."""
        with self._lock:
            s = self._get(session_id)
            proc = s["process"]
            info = s["info"]
            adapter = self._get_adapter(s)
            if not proc.is_running():
                info.status = State.STOPPED
                raise RuntimeError(
                    f"Session {session_id} process is not running (stopped)"
                )
            state_text = s["prev_cleaned"] if s["tui"] else s["buffer"]
            previous_state = self._snapshot_send_state(s, info)
            # 在调用 send_message 之前设置基线，消除 send_message 与 _watch 之间的竞态窗口：
            # send_message 可能异步产出 output，_watch 会立刻读取并用 output_length_at_send
            # 和 prev_state 计算 delta，如果这两个值还是旧的就会包含上一轮的内容。
            self._prime_send_state(s, info, text)
            tool = s.get("tool")
        try:
            adapter.send_message(proc, text, state_text)
        except Exception:
            with self._lock:
                session = self._sessions.get(session_id)
                if session is not None and session.get("process") is proc:
                    self._restore_send_state(session, info, previous_state)
            raise
        self.store.save(info)
        logger.debug(
            "session %d input sent length=%d",
            session_id,
            len(text),
            extra=audit_extra(session_id=session_id, provider=tool),
        )

    def send_key(self, session_id: int, key: str):
        """Send a special key: enter, tab, up, down, ctrl+c, etc."""
        with self._lock:
            s = self._get(session_id)
            proc = s["process"]
            info = s["info"]
            if not proc.is_running():
                info.status = State.STOPPED
                raise RuntimeError(
                    f"Session {session_id} process is not running (stopped)"
                )
        proc.send(key)
        with self._lock:
            info.last_active_at = datetime.now().isoformat(timespec="seconds")
        logger.debug("session %d key: %s", session_id, key)

    def interrupt(self, session_id: int):
        """中断 session 当前正在执行的任务。

        JSON 模式进程: terminate 当前子进程（session 保留，可继续发消息）
        TUI 模式进程: 发送 adapter 配置的 interrupt_keys（如 ESC+ESC、Ctrl+C）
        """
        with self._lock:
            s = self._get(session_id)
            proc = s["process"]
            adapter = self._get_adapter(s)
        # JSON 模式进程（_BaseJsonSessionProcess）有自己的 interrupt 实现（terminate 子进程）
        # TUI 模式进程（CLIProcess）需要传入 adapter 的 interrupt_keys
        if isinstance(proc, CLIProcess):
            proc.interrupt(keys=adapter.interrupt_keys)
        else:
            proc.interrupt()
        logger.info("session %d interrupted", session_id)

    def get_status(self, session_id: int) -> dict:
        with self._lock:
            s = self._get(session_id)
            info = s["info"]
            cleaned = s["prev_cleaned"] if s["tui"] else s["buffer"]
            running = s["process"].is_running()
            last_out_time = s["last_output_time"]
            adapter = self._get_adapter(s)
        state = adapter.detect_state(cleaned, running, last_out_time)
        raw_state = state["state"]
        cap = adapter.capability
        return {
            "session_id": info.id,
            "command": info.command,
            "cwd": info.cwd,
            "tool": s["tool"],
            "running": running,
            "state": raw_state,
            "session_state": state_to_session_state(raw_state).value,
            "turn_state": state_to_turn_state(raw_state).value,
            "subtype": state["subtype"],
            "display_text": state["display_text"],
            "last_user_input": info.last_user_input,
            "last_output_preview": info.last_output_preview,
            "updated_at": info.last_active_at,
            "output_mode": info.output_mode,
            "capability": cap.to_dict() if cap else {},
        }

    def get_output(self, session_id: int) -> str:
        """Return recent cleaned output for display."""
        with self._lock:
            s = self._get(session_id)
            if s["tui"]:
                return s["prev_cleaned"] or ""
            return strip_ansi(s["buffer"])

    def get_screen(self, session_id: int) -> str:
        """Return pyte virtual screen content (TUI) or latest output (non-TUI e.g. opencode/codex)."""
        with self._lock:
            s = self._get(session_id)
            raw = s["process"].get_screen()
            if raw.strip():
                return raw
            # Fallback: show buffer/prev_cleaned when process screen is empty (e.g. no prompt run yet)
            return s["prev_cleaned"] if s["tui"] else strip_ansi(s["buffer"])

    def get_session(self, session_id: int) -> dict:
        with self._lock:
            return self._get(session_id)["info"].to_dict()

    def update_session_output_mode(
        self,
        session_id: int,
        output_mode: str,
        *,
        explicit: bool = True,
    ) -> None:
        with self._lock:
            info = self._get(session_id)["info"]
            info.output_mode = output_mode
            info.output_mode_explicit = explicit
        self.store.save(info)

    def list_sessions(self) -> list[dict]:
        with self._lock:
            return [
                {**s["info"].to_dict(), "tool": s["tool"]}
                for s in self._sessions.values()
            ]

    def get_runtime_summary(self) -> dict[str, int]:
        with self._lock:
            total_sessions = len(self._sessions)
            running_sessions = sum(
                1
                for session in self._sessions.values()
                if session["process"].is_running()
            )
        return {
            "total_sessions": total_sessions,
            "running_sessions": running_sessions,
        }

    def get_logs(self, session_id: int, tail: int = 50) -> str:
        with self._lock:
            info = self._get(session_id)["info"]
            log_path = info.log_path
        if not os.path.exists(log_path):
            return ""
        return strip_ansi(tail_text_file(log_path, tail, encoding="utf-8"))

    def stop(self, session_id: int, preserve_state: bool = False):
        with self._lock:
            s = self._get(session_id)
            task = s.get("task")
            proc = s["process"]
            info = s["info"]
            tool = s.get("tool")
            can_preserve = preserve_state and info.status not in (
                State.STOPPED,
                "stopped",
            )
            restore_info = (
                SessionInfo.from_dict(info.to_dict()) if can_preserve else None
            )
        if restore_info is not None:
            # 恢复用副本不应保留旧进程 PID：恢复时会另起新进程，旧 PID 已被系统复用时
            # 持久化它没有任何意义，且可能与 terminate_stored_pid 这类按 PID 清理的逻辑形成歧义。
            restore_info.process_id = None
            get_session_id = getattr(proc, "get_session_id", None)
            if callable(get_session_id):
                external_session_id = get_session_id()
                if isinstance(external_session_id, str) and external_session_id:
                    restore_info.external_session_id = external_session_id
        stop_error = None
        try:
            proc.stop()
        except Exception as e:
            stop_error = e
            logger.warning("session %d stop failed: %s", session_id, e)
        if stop_error is not None:
            self.store.save(info)
            raise stop_error
        if task is not None:
            try:
                task.cancel()
            except Exception:
                pass
        self.store.delete_tui_snapshot(session_id)
        info.process_id = None
        now = datetime.now().isoformat(timespec="seconds")
        save_restore_state = restore_info is not None
        if save_restore_state:
            assert restore_info is not None
            restore_info.last_active_at = now
            self.store.save(restore_info)
        with self._lock:
            info.status = State.STOPPED
            info.last_active_at = now
            self._watchers.pop(session_id, None)
        if not save_restore_state:
            self.store.save(info)
        logger.info(
            "session %d stopped",
            session_id,
            extra=audit_extra(session_id=session_id, provider=tool),
        )

    def restart(self, session_id: int) -> int:
        with self._lock:
            s = self._get(session_id)
            command = s["info"].command
            cwd = s["info"].cwd
            tool = s["tool"]
        self.stop(session_id)
        new_sid = self.start_cli(command, cwd, tool=tool)
        logger.info("session %d restarted as %d", session_id, new_sid)
        return new_sid

    def kill(self, session_id: int):
        """Stop session and remove it from memory entirely (not listed in /l anymore)."""
        self.stop(session_id)
        with self._lock:
            self._sessions.pop(session_id, None)
        self.store.delete(session_id)
        logger.info("session %d killed and removed", session_id)

    # --- internal ---

    def _get(self, session_id: int) -> dict:
        if session_id not in self._sessions:
            raise KeyError(f"Session {session_id} not found")
        return self._sessions[session_id]
