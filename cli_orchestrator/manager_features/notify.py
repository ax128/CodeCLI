from __future__ import annotations

import queue as queue_module
import time

from ..logger import logger

# 事件丢弃日志节流间隔（秒），避免高频丢弃刷爆日志。与 manager 中的队列常量保持独立，
# 定义在此避免 manager <- manager_features.notify 的循环导入。
EVENT_QUEUE_DROP_LOG_INTERVAL = 5.0


class SessionManagerNotifyMixin:
    def _enqueue_event(self, item) -> None:
        """非阻塞入队统一事件队列；队列满时丢弃最旧事件而不是阻塞生产者线程。

        watcher/notify 在会话线程里运行，若因队列满而阻塞会反过来卡住会话状态推进。
        丢弃最旧事件可保证最新状态/回复始终能进入队列，并用计数 + 节流日志暴露丢弃。
        """
        try:
            self._event_queue.put_nowait(item)
            return
        except queue_module.Full:
            pass
        try:
            self._event_queue.get_nowait()  # 丢弃最旧
        except queue_module.Empty:
            pass
        self._event_queue_dropped = getattr(self, "_event_queue_dropped", 0) + 1
        now = time.time()
        if (
            now - getattr(self, "_event_queue_last_drop_log", 0.0)
            >= EVENT_QUEUE_DROP_LOG_INTERVAL
        ):
            self._event_queue_last_drop_log = now
            logger.warning(
                "event queue full, dropped oldest (total dropped=%s)",
                self._event_queue_dropped,
            )
        try:
            self._event_queue.put_nowait(item)
        except queue_module.Full:
            self._event_queue_dropped += 1

    def _event_worker(self) -> None:
        """Process notify and turn-complete events in order."""
        while True:
            try:
                item = self._event_queue.get()
                if item is None:
                    break
                event_type, payload = item
                if event_type == "notify":
                    sid, old_state, new_state, status = payload
                    self._safe_notify(sid, old_state, new_state, status)
                elif event_type == "turn":
                    sid, delta_text = payload
                    self._safe_turn_complete_notify(sid, delta_text)
                elif event_type == "watch":
                    sid, text, watchers = payload
                    self._safe_watch_notify(sid, text, watchers)
            except Exception as e:
                logger.exception("event_worker error: %s", e)

    def _turn_complete_worker(self) -> None:
        """Legacy placeholder kept for compatibility."""
        pass

    def _enqueue_turn_complete(self, sid: int, delta_text: str) -> None:
        if not self._on_turn_complete:
            return
        try:
            self._enqueue_event(("turn", (sid, delta_text)))
        except Exception as e:
            logger.warning("turn_complete enqueue failed: %s", e)

    def add_watch(self, session_id: int, channel_key: str):
        with self._lock:
            self._get(session_id)
            if session_id not in self._watchers:
                self._watchers[session_id] = set()
            self._watchers[session_id].add(channel_key)

    def remove_watch(self, session_id: int, channel_key: str):
        with self._lock:
            if session_id in self._watchers:
                self._watchers[session_id].discard(channel_key)

    def get_watch_sids(self, channel_key: str) -> list[int]:
        with self._lock:
            return [
                sid
                for sid, channels in self._watchers.items()
                if channel_key in channels
            ]

    def is_watched(self, session_id: int) -> bool:
        with self._lock:
            return bool(self._watchers.get(session_id))

    def _notify(
        self,
        sid: int,
        old_state: str,
        new_state: str,
        preview_override: str | None = None,
    ):
        if not (
            self._on_state_change
            and new_state in self._notify_states
            and old_state != new_state
        ):
            return
        logger.info("notify: session %s %s -> %s", sid, old_state, new_state)
        try:
            status = self.get_status(sid)
            if preview_override is not None:
                status["last_output_preview"] = preview_override
            if self.is_watched(sid) and new_state not in ("completed", "idle"):
                status["last_output_preview"] = ""
            self._enqueue_event(("notify", (sid, old_state, new_state, status)))
        except Exception as e:
            logger.error("notify error: %s", e)

    def _notify_worker(self) -> None:
        """Legacy placeholder kept for compatibility."""
        pass

    def _safe_notify(self, sid: int, old_state: str, new_state: str, status: dict):
        callback = self._on_state_change
        if callback is None:
            return
        try:
            callback(sid, old_state, new_state, status)
        except Exception as e:
            logger.exception("notify delivery error: %s", e)

    def _compute_delta_preview(self, sid: int) -> str:
        with self._lock:
            session = self._sessions[sid]
            proc = session["process"]
            full_text = session["prev_cleaned"] if session["tui"] else session["buffer"]

        get_turn = getattr(proc, "get_turn_output", None)
        if callable(get_turn):
            turn_text = get_turn()
            if turn_text and turn_text.strip():
                return turn_text.strip()[-1200:]

        with self._lock:
            session = self._sessions[sid]
            base_at_send = session.get("output_length_at_send", 0)
            last_notify = session.get("last_notify_text") or ""
        base_len = max(base_at_send, len(last_notify))
        if base_len < len(full_text):
            delta = full_text[base_len:].strip()
            if delta:
                return delta[-1200:]
        if base_len >= len(full_text):
            return ""
        return full_text[-800:].strip() or full_text[-400:]

    def _notify_watch(self, sid: int, text: str):
        if not self._on_watch_output:
            return
        with self._lock:
            watchers = self._watchers.get(sid)
            if not watchers:
                return
            watchers = set(watchers)
        try:
            self._enqueue_event(("watch", (sid, text, watchers)))
        except Exception as e:
            logger.warning("watch notify enqueue failed: %s", e)

    def _safe_watch_notify(self, sid: int, text: str, watchers: set):
        callback = self._on_watch_output
        if callback is None:
            return
        try:
            callback(sid, text, watchers)
        except Exception as e:
            logger.error("watch notify error: %s", e)

    def _safe_turn_complete_notify(self, sid: int, delta_text: str):
        callback = self._on_turn_complete
        if callback is None:
            return
        try:
            callback(sid, delta_text)
        except Exception as e:
            logger.error("turn_complete notify error: %s", e)
