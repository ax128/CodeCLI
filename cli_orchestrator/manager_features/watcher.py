from __future__ import annotations

import asyncio
import time
from datetime import datetime

from ..io_utils import append_text_with_rotation
from ..logger import audit_extra, logger
from ..models import SessionInfo, State, strip_ansi
from ..protocol import AgentEvent, AgentEventKind

# 单个 session 日志的大小上限与保留份数：长任务（尤其是 /watch 开着的 TUI 会话）
# 会持续追写，不轮转的话日志会无限增长。
SESSION_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
SESSION_LOG_BACKUP_COUNT = 3


class SessionManagerWatcherMixin:

    def _apply_state_transition(
        self,
        sid: int,
        session: dict,
        prev_state: str,
        new_state: str,
        *,
        reset_send_states: set[str],
    ) -> str:
        """Log state change, compute delta preview, send notifications, and return updated prev_state.

        Args:
            reset_send_states: states that should reset last_send_time to 0.
        """
        with self._lock:
            tool = self._sessions.get(sid, {}).get("tool")
        event = AgentEvent(
            kind=AgentEventKind.STATE_CHANGED,
            session_id=sid,
            provider=tool,
            payload={"old_state": prev_state, "new_state": new_state},
        )
        logger.info(
            "state.changed session_id=%s %s -> %s",
            sid,
            prev_state,
            new_state,
            extra=audit_extra(**event.to_dict()),
        )
        notify_preview = self._compute_delta_preview(sid)
        with self._lock:
            full_text = session["prev_cleaned"] if session["tui"] else session["buffer"]
            session["last_notify_text"] = full_text
            session["prev_state"] = new_state
            if new_state in reset_send_states:
                session["last_send_time"] = 0.0
        self._notify(sid, prev_state, new_state, preview_override=notify_preview)
        if notify_preview and new_state in self._notify_states:
            self._enqueue_turn_complete(sid, notify_preview)
        return new_state
    @staticmethod
    def _normalized_screen_lines(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines() if line.strip()]

    @classmethod
    def _tui_log_delta(cls, previous: str, current: str) -> str:
        old_lines = cls._normalized_screen_lines(previous)
        new_lines = cls._normalized_screen_lines(current)
        if not new_lines or new_lines == old_lines:
            return ""

        prefix_len = 0
        prefix_limit = min(len(old_lines), len(new_lines))
        while prefix_len < prefix_limit and old_lines[prefix_len] == new_lines[prefix_len]:
            prefix_len += 1
        if prefix_len:
            delta_lines = new_lines[prefix_len:]
            return "\n".join(delta_lines) + ("\n" if delta_lines else "")

        overlap = min(len(old_lines), len(new_lines))
        while overlap > 0:
            if old_lines[-overlap:] == new_lines[:overlap]:
                delta_lines = new_lines[overlap:]
                return "\n".join(delta_lines) + ("\n" if delta_lines else "")
            overlap -= 1

        return "\n".join(new_lines) + "\n"

    def _refresh_info_pid(self, info: SessionInfo, proc) -> None:
        get_pid = getattr(proc, "get_pid", None)
        if callable(get_pid):
            pid = get_pid()
            if pid is not None:
                info.process_id = pid

    @staticmethod
    def _session_output_text(session: dict) -> str:
        return session["prev_cleaned"] if session["tui"] else session["buffer"]

    def _sync_external_session_id(self, info: SessionInfo, proc) -> None:
        external_session_id_getter = getattr(proc, "get_session_id", None)
        if not callable(external_session_id_getter):
            return
        external_session_id = external_session_id_getter()
        info.external_session_id = external_session_id if isinstance(external_session_id, str) else None

    def _sync_session_preview(
        self,
        info: SessionInfo,
        session: dict,
        *,
        touch_active: bool,
    ) -> None:
        info.last_output_preview = self._session_output_text(session)[-1000:]
        if touch_active:
            info.last_active_at = datetime.now().isoformat(timespec="seconds")

    def _detect_session_state(self, session: dict, proc, adapter) -> dict:
        detect_text = self._session_output_text(session)
        if not session["tui"]:
            get_turn = getattr(proc, "get_turn_output", None)
            if callable(get_turn):
                turn_text = get_turn()
                if turn_text.strip():
                    detect_text = turn_text
        return adapter.detect_state(detect_text, True, session["last_output_time"])

    def _store_detected_state(self, info: SessionInfo, proc, state: dict) -> None:
        info.status = state["state"]
        info.subtype = state["subtype"]
        info.display_text = state["display_text"]
        self._refresh_info_pid(info, proc)
        self.store.save(info)

    def _finalize_watched_session_stop(
        self,
        sid: int,
        session: dict,
        info: SessionInfo,
        prev_state: str,
    ) -> None:
        with self._lock:
            if sid in self._sessions:
                session = self._sessions[sid]
            info.status = State.STOPPED
            info.last_active_at = datetime.now().isoformat(timespec="seconds")
            final_text = (session["prev_cleaned"] if session["tui"] else session["buffer"])[-1200:] or ""
            info.process_id = None
        self.store.delete_tui_snapshot(sid)
        self.store.save(info)
        self._notify(sid, prev_state, "stopped")
        payload = final_text.strip() or "(session stopped)"
        self._enqueue_turn_complete(sid, payload)

    async def _watch(self, sid: int):
        with self._lock:
            session = self._sessions[sid]
        proc = session["process"]
        info: SessionInfo = session["info"]
        adapter = self._get_adapter(session)
        with self._lock:
            prev_state = session.get("prev_state", str(info.status.value if isinstance(info.status, State) else info.status))
        last_state_check = 0.0
        last_watch_push = 0.0
        last_watch_text = ""

        try:
            while proc.is_running():
                with self._lock:
                    prev_state = session.get("prev_state", prev_state)
                try:
                    output = proc.read(timeout=0.1)
                    if output:
                        log_text = None
                        with self._lock:
                            old_buf_len = len(session["buffer"])
                            session["buffer"] = (session["buffer"] + output)[-2000:]
                            trimmed = (old_buf_len + len(output)) - len(session["buffer"])
                            if trimmed > 0 and session.get("output_length_at_send", 0) > 0:
                                session["output_length_at_send"] = max(0, session["output_length_at_send"] - trimmed)
                            if session["tui"]:
                                raw = proc.get_screen()
                                session["rendered"] = raw
                                previous_cleaned = session["prev_cleaned"]
                                cleaned, changed = adapter.process_output(raw, previous_cleaned)
                                if changed:
                                    session["prev_cleaned"] = cleaned
                                    session["last_output_time"] = time.time()
                                    log_text = self._tui_log_delta(previous_cleaned, cleaned)
                            else:
                                log_text = strip_ansi(output)
                                session["last_output_time"] = time.time()
                            self._sync_external_session_id(info, proc)
                            self._sync_session_preview(info, session, touch_active=True)
                            log_path = info.log_path

                        if log_text:
                            try:
                                append_text_with_rotation(
                                    log_path,
                                    log_text,
                                    max_bytes=SESSION_LOG_MAX_BYTES,
                                    backup_count=SESSION_LOG_BACKUP_COUNT,
                                )
                            except OSError as e:
                                logger.warning("session %d log write error: %s", sid, e)

                        if not session["tui"]:
                            with self._lock:
                                state = self._detect_session_state(session, proc, adapter)
                            new_state = state["state"]
                            self._store_detected_state(info, proc, state)
                            if new_state != prev_state:
                                prev_state = self._apply_state_transition(
                                    sid, session, prev_state, new_state,
                                    reset_send_states={"completed", "idle", "error"},
                                )

                    now = time.time()
                    if now - last_state_check >= 1.0:
                        last_state_check = now
                        new_state = prev_state
                        with self._lock:
                            skip_poll = False
                            last_send = session.get("last_send_time", 0.0)
                            if session.get("tui"):
                                if last_send <= 0 or (now - last_send) < 3.0:
                                    skip_poll = True
                            else:
                                if last_send > 0 and (now - last_send) < 3.0:
                                    skip_poll = True

                        if not skip_poll:
                            with self._lock:
                                tui_changed = False
                                if session["tui"]:
                                    raw = proc.get_screen()
                                    session["rendered"] = raw
                                    cleaned, changed = adapter.process_output(raw, session["prev_cleaned"])
                                    if changed:
                                        session["prev_cleaned"] = cleaned
                                        session["last_output_time"] = time.time()
                                        tui_changed = True
                                self._sync_external_session_id(info, proc)
                                self._sync_session_preview(info, session, touch_active=tui_changed)
                                state = self._detect_session_state(session, proc, adapter)

                            new_state = state["state"]
                            self._store_detected_state(info, proc, state)

                        if not skip_poll and new_state != prev_state:
                            skip_notify = False
                            with self._lock:
                                if session.get("tui") and sid in self._sessions:
                                    current_tui = self._sessions[sid]["prev_cleaned"]
                                    snapshot = self.store.load_tui_snapshot(sid)
                                    if (current_tui or "").strip() == (snapshot or "").strip():
                                        skip_notify = True
                                    else:
                                        self.store.save_tui_snapshot(sid, current_tui or "")
                            if skip_notify:
                                prev_state = new_state
                            else:
                                prev_state = self._apply_state_transition(
                                    sid, session, prev_state, new_state,
                                    reset_send_states={"completed", "idle"},
                                )

                    if now - last_watch_push >= 3.0 and self.is_watched(sid):
                        last_watch_push = now
                        with self._lock:
                            current_text = (session["prev_cleaned"] if session["tui"] else session["buffer"])[-2000:]
                        if current_text != last_watch_text:
                            if last_watch_text and current_text.startswith(last_watch_text[:300]):
                                delta = current_text[len(last_watch_text):].strip()
                                push_text = delta[-1500:] if delta else current_text[-800:]
                            else:
                                push_text = current_text[-800:]
                            last_watch_text = current_text
                            if push_text.strip():
                                self._notify_watch(sid, push_text)

                except Exception as e:
                    logger.exception("session %d watcher iteration error: %s", sid, e)
                await asyncio.sleep(0.1)

            self._finalize_watched_session_stop(sid, session, info, prev_state)
        except Exception as e:
            logger.exception("session %d watcher fatal error: %s", sid, e)
            try:
                self._finalize_watched_session_stop(sid, session, info, prev_state)
            except Exception:
                pass
            try:
                if proc.is_running():
                    proc.stop()
            except Exception:
                pass
