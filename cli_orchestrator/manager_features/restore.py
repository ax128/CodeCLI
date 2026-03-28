from __future__ import annotations

from datetime import datetime

from ..adapters import get_adapter
from ..logger import logger
from ..models import State


class SessionManagerRestoreMixin:
    @staticmethod
    def _session_age_seconds(last_active_at: str | None) -> float | None:
        if not last_active_at:
            return None
        last = datetime.fromisoformat(last_active_at)
        now = datetime.now(last.tzinfo) if last.tzinfo else datetime.now()
        return (now - last).total_seconds()

    def _cleanup_persisted_sessions(self) -> None:
        for info in self.store.load_all():
            file_path = getattr(info, "_file_path", None)
            if not file_path:
                continue
            if info.status in (State.STOPPED, "stopped"):
                self.store.delete_file(file_path)
                logger.debug("cleaned stopped session file: %s", file_path)
                continue
            try:
                age_seconds = self._session_age_seconds(info.last_active_at)
            except (TypeError, ValueError):
                self.store.delete_file(file_path)
                logger.warning(
                    "cleaned invalid session file: %s (bad last_active_at=%r)",
                    file_path,
                    info.last_active_at,
                )
                continue
            if age_seconds is None:
                self.store.delete_file(file_path)
                logger.warning(
                    "cleaned invalid session file: %s (missing last_active_at)",
                    file_path,
                )
                continue
            if age_seconds > self._restore_ttl_seconds:
                self.store.delete_file(file_path)
                logger.debug(
                    "cleaned stale session file: %s (inactive >%ss)",
                    file_path,
                    self._restore_ttl_seconds,
                )

    def _stop_sessions_best_effort(
        self,
        sids: list[int],
        *,
        preserve_state: bool = False,
    ) -> tuple[list[int], list[int]]:
        stopped: list[int] = []
        failed: list[int] = []
        for sid in sids:
            try:
                self.stop(sid, preserve_state=preserve_state)
            except Exception as e:
                failed.append(sid)
                logger.warning("session %d stop failed during bulk operation: %s", sid, e)
            else:
                stopped.append(sid)
        return stopped, failed

    def kill_all(self):
        with self._lock:
            sids = list(self._sessions.keys())
        stopped, failed = self._stop_sessions_best_effort(sids)
        protected_files = {self.store.path_for_session(sid) for sid in failed}
        with self._lock:
            for sid in stopped:
                self._sessions.pop(sid, None)
                self._watchers.pop(sid, None)
        for info in self.store.load_all():
            file_path = getattr(info, "_file_path", None)
            if file_path and file_path not in protected_files:
                self.store.delete_file(file_path)
        if failed:
            logger.warning("kill_all completed with failures; kept sessions: %s", failed)
        else:
            logger.info("all sessions killed and removed")

    def stop_all(self, preserve_state: bool = False):
        with self._lock:
            sids = list(self._sessions.keys())
        _, failed = self._stop_sessions_best_effort(sids, preserve_state=preserve_state)
        if failed:
            logger.warning("stop_all completed with failures: %s", failed)

    def restore_sessions(self) -> list[int]:
        restored: list[int] = []
        saved = sorted(self.store.load_all(), key=lambda info: (info.created_at, info.id))
        for info in saved:
            if info.status in (State.STOPPED, "stopped"):
                continue
            tool = info.tool
            if not tool:
                argv = self._command_argv(info.command)
                base = argv[0] if argv else ""
                tool = base if get_adapter(base) else None
            # 隔离单条恢复失败，避免一个坏 session 阻断其余可恢复会话。
            try:
                sid = self.start_cli(info.command, info.cwd, tool=tool)
            except Exception as e:
                logger.warning(
                    "restore skipped for session file %s: %s",
                    getattr(info, "_file_path", "<unknown>"),
                    e,
                )
                continue
            with self._lock:
                session = self._sessions[sid]
                session["info"].tool = tool
                session["info"].last_user_input = info.last_user_input
                session["info"].last_output_preview = info.last_output_preview
                session["info"].external_session_id = info.external_session_id
                session["info"].output_mode = info.output_mode
                session["info"].output_mode_explicit = info.output_mode_explicit
                set_session_id = getattr(session["process"], "set_session_id", None)
                if callable(set_session_id):
                    set_session_id(info.external_session_id)
            self.store.save(session["info"])
            file_path = getattr(info, "_file_path", None)
            if file_path:
                self.store.delete_file(file_path)
            restored.append(sid)
        return restored
