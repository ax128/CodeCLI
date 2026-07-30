from __future__ import annotations

import hmac
import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .io_utils import atomic_write_json
from .logger import logger


class HTTPChannel:
    def __init__(
        self,
        name: str,
        *,
        bind: str,
        port: int,
        channel_id: str,
        auth_token: str,
        sender_field: str = "sender",
        message_field: str = "text",
        message_path: str = "/message",
        events_path: str = "/events",
        events_store_path: str | None = None,
        max_events_per_sender: int = 100,
    ):
        self.name = name
        self.bind = bind
        self._port = port
        self.channel_id = channel_id
        self._auth_token = auth_token
        self.sender_field = sender_field
        self.message_field = message_field
        self.message_path = message_path
        self.events_path = events_path
        self._events_store_path = events_store_path
        self._max_events_per_sender = max(1, max_events_per_sender)
        self._lock = threading.RLock()
        self._server: ThreadingHTTPServer | None = None
        self._on_message: Callable[[str, str], None] | None = None
        self._events: dict[str, list[dict[str, str]]] = {}
        self._dropped_events: dict[str, int] = {}
        self._load_persisted_events()

    # ---- 事件持久化：跨实例/重启保留未消费的事件 ----

    def _load_persisted_events(self) -> None:
        if not self._events_store_path:
            return
        try:
            with open(self._events_store_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        events = data.get("events")
        dropped = data.get("dropped")
        if isinstance(events, dict):
            for sender, items in events.items():
                if isinstance(sender, str) and isinstance(items, list):
                    self._events[sender] = [e for e in items if isinstance(e, dict)]
        if isinstance(dropped, dict):
            for sender, count in dropped.items():
                if isinstance(sender, str) and isinstance(count, int):
                    self._dropped_events[sender] = count

    def _persist_events(self) -> None:
        if not self._events_store_path:
            return
        try:
            atomic_write_json(
                self._events_store_path,
                {"events": self._events, "dropped": self._dropped_events},
            )
        except OSError as e:
            logger.warning("http events persist failed: %s", e)

    def discard_sender(self, sender: str) -> None:
        """彻底移除某个 sender 的未消费事件与丢弃计数，并持久化。"""
        normalized_sender = self._require_non_empty_string(sender, field_name="sender")
        with self._lock:
            self._events.pop(normalized_sender, None)
            self._dropped_events.pop(normalized_sender, None)
            self._persist_events()

    @property
    def listening_port(self) -> int:
        with self._lock:
            if self._server is None:
                return 0
            return int(self._server.server_address[1])

    def channel_key_for_sender(self, sender: str) -> str:
        normalized_sender = self._require_non_empty_string(sender, field_name="sender")
        return f"remote:http:{self.channel_id}:{normalized_sender}"

    def reply_callback(self, sender: str):
        normalized_sender = self._require_non_empty_string(sender, field_name="sender")
        channel_key = self.channel_key_for_sender(normalized_sender)

        def reply(text: str, **kwargs) -> None:
            rendered = str(text).strip()
            if not rendered:
                return
            event = {
                "channel_key": channel_key,
                "sender": normalized_sender,
                "text": rendered,
            }
            with self._lock:
                queue = self._events.setdefault(normalized_sender, [])
                queue.append(event)
                # 超过每 sender 上限时丢弃最旧的事件，保留最新，并记录丢弃计数。
                while len(queue) > self._max_events_per_sender:
                    queue.pop(0)
                    self._dropped_events[normalized_sender] = (
                        self._dropped_events.get(normalized_sender, 0) + 1
                    )
                self._persist_events()

        return reply

    def drain_events(self, sender: str) -> list[dict[str, str]]:
        normalized_sender = self._require_non_empty_string(sender, field_name="sender")
        with self._lock:
            events = list(self._events.pop(normalized_sender, []))
            # 消费后同时清理该 sender 的丢弃计数，避免长期残留。
            self._dropped_events.pop(normalized_sender, None)
            self._persist_events()
            return events

    def serve_forever(self, on_message: Callable[[str, str], None]) -> None:
        with self._lock:
            if self._server is not None:
                raise RuntimeError("HTTP channel is already running.")
        self._on_message = on_message
        server = ThreadingHTTPServer((self.bind, self._port), self._build_handler())
        with self._lock:
            self._server = server
        try:
            server.serve_forever()
        finally:
            server.server_close()
            with self._lock:
                self._server = None

    def shutdown(self) -> None:
        with self._lock:
            server = self._server
        if server is not None:
            server.shutdown()

    def _build_handler(self):
        channel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args) -> None:  # noqa: A003
                return None

            def do_POST(self) -> None:  # noqa: N802
                channel._handle_post(self)

            def do_GET(self) -> None:  # noqa: N802
                channel._handle_get(self)

        return Handler

    def _handle_post(self, handler: BaseHTTPRequestHandler) -> None:
        parsed = urlparse(handler.path)
        if parsed.path != self.message_path:
            self._send_json(handler, 404, {"ok": False, "error": "not found"})
            return
        if not self._is_authorized(handler):
            self._send_json(handler, 401, {"ok": False, "error": "unauthorized"})
            return
        try:
            payload = self._read_json_body(handler)
        except ValueError as exc:
            self._send_json(handler, 400, {"ok": False, "error": str(exc)})
            return
        if not isinstance(payload, dict):
            self._send_json(
                handler, 400, {"ok": False, "error": "JSON body must be an object"}
            )
            return

        try:
            sender = self._require_non_empty_string(
                payload.get(self.sender_field), field_name=self.sender_field
            )
            text = self._require_non_empty_string(
                payload.get(self.message_field), field_name=self.message_field
            )
        except ValueError as exc:
            self._send_json(handler, 400, {"ok": False, "error": str(exc)})
            return

        if self._on_message is None:
            self._send_json(
                handler, 503, {"ok": False, "error": "channel is not ready"}
            )
            return

        try:
            self._on_message(sender, text)
        except SystemExit:
            # /exit、/reboot 在这个请求线程里 raise SystemExit。此时 Chat.request_shutdown()
            # 已经调过 shutdown()，serve_forever 正在收尾；让异常继续冒泡只会杀掉当前请求线程，
            # 客户端看到的是连接被重置。这里正常回 200，退出交给 runner 完成。
            pass
        except Exception as exc:
            self._send_json(handler, 500, {"ok": False, "error": str(exc)})
            return

        self._send_json(
            handler,
            200,
            {
                "ok": True,
                "accepted": True,
                "channel_key": self.channel_key_for_sender(sender),
            },
        )

    def _handle_get(self, handler: BaseHTTPRequestHandler) -> None:
        parsed = urlparse(handler.path)
        if parsed.path != self.events_path:
            self._send_json(handler, 404, {"ok": False, "error": "not found"})
            return
        if not self._is_authorized(handler):
            self._send_json(handler, 401, {"ok": False, "error": "unauthorized"})
            return

        query = parse_qs(parsed.query, keep_blank_values=True)
        sender = ""
        for key in (self.sender_field, "sender"):
            values = query.get(key)
            if values:
                sender = values[0]
                break
        try:
            events = self.drain_events(sender)
        except ValueError as exc:
            self._send_json(handler, 400, {"ok": False, "error": str(exc)})
            return
        self._send_json(handler, 200, {"ok": True, "events": events})

    def _is_authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        token = (handler.headers.get("X-CodeCLI-Token") or "").strip()
        if not token:
            auth_header = (handler.headers.get("Authorization") or "").strip()
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
        if not token:
            return False
        return hmac.compare_digest(token, self._auth_token)

    _MAX_BODY_SIZE = 1024 * 1024  # 1 MB

    @staticmethod
    def _read_json_body(handler: BaseHTTPRequestHandler):
        raw_length = handler.headers.get("Content-Length") or "0"
        try:
            content_length = int(raw_length)
        except ValueError:
            raise ValueError("Content-Length must be an integer.") from None
        if content_length < 0:
            raise ValueError("Content-Length must be non-negative.")
        if content_length > HTTPChannel._MAX_BODY_SIZE:
            raise ValueError(
                f"Content-Length {content_length} exceeds maximum allowed size "
                f"({HTTPChannel._MAX_BODY_SIZE} bytes)."
            )
        body = handler.rfile.read(content_length)
        if len(body) != content_length:
            raise ValueError("Request body is shorter than Content-Length.")
        if not body:
            return {}
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                "Invalid JSON body: request body must be valid UTF-8."
            ) from exc
        try:
            return json.loads(decoded)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON body: {exc.msg}") from exc

    @staticmethod
    def _send_json(
        handler: BaseHTTPRequestHandler, status_code: int, payload: dict[str, object]
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(status_code)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    @staticmethod
    def _require_non_empty_string(value: object, *, field_name: str) -> str:
        if not isinstance(value, str):
            raise ValueError(f"'{field_name}' must be a non-empty string.")
        normalized = value.strip()
        if not normalized:
            raise ValueError(f"'{field_name}' must be a non-empty string.")
        return normalized
