"""Telegram Bot — 直接复用 telegram_reminder.py 的轻量实现，仅 stdlib。"""

import hmac
import json
import mimetypes
import os
import ssl
import sys
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramBot:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id).strip()

    def _read_response(self, req: Request, read_timeout: int = 60) -> dict:
        try:
            with urlopen(
                req, timeout=read_timeout, context=ssl.create_default_context()
            ) as resp:
                out = json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            if e.code == 409:
                raise ValueError(
                    "409: 其它程序正在收该 Bot 更新，请关闭后再试。"
                ) from e
            try:
                desc = json.loads(e.fp.read().decode("utf-8")).get(
                    "description", e.reason
                )
            except Exception:
                desc = e.reason
            raise RuntimeError(desc) from e
        except URLError as e:
            raise RuntimeError(f"网络错误: {e.reason}") from e
        except TimeoutError as e:
            raise RuntimeError(f"请求超时: {e}") from e
        if not out.get("ok"):
            raise RuntimeError(out.get("description", str(out)))
        return out

    def _req(self, method: str, **params) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        if params:
            body = json.dumps(params).encode("utf-8")
            req = Request(
                url,
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
        else:
            req = Request(url, method="GET")
        return self._read_response(req)

    def _req_multipart(
        self,
        method: str,
        *,
        fields: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
    ) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        boundary = f"----CodeCLI{uuid.uuid4().hex}"
        body = bytearray()

        for name, value in fields.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            )
            body.extend(str(value).encode("utf-8"))
            body.extend(b"\r\n")

        for field_name, (filename, content, content_type) in files.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            disposition = f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            body.extend(disposition.encode("utf-8"))
            body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
            body.extend(content)
            body.extend(b"\r\n")

        body.extend(f"--{boundary}--\r\n".encode("utf-8"))
        req = Request(
            url,
            data=bytes(body),
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        return self._read_response(req)

    def get_updates(self, offset: int | None = None, timeout: int = 25) -> list:
        q = f"timeout={timeout}" + (f"&offset={offset}" if offset is not None else "")
        return (self._req("getUpdates?" + q)).get("result") or []

    def send_msg(
        self,
        text: str,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
    ) -> dict:
        params: dict[str, object] = {"chat_id": self.chat_id, "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        last_error: RuntimeError | None = None
        for attempt in range(max_retries + 1):
            try:
                return self._req("sendMessage", **params)
            except RuntimeError as e:
                last_error = e
                err_str = str(e).lower()
                # 客户端错误不重试
                if any(
                    kw in err_str
                    for kw in (
                        "bad request",
                        "chat not found",
                        "forbidden",
                        "not found",
                    )
                ):
                    raise
                if attempt < max_retries:
                    time.sleep(base_delay * (2**attempt))
        raise last_error  # type: ignore[misc]

    def send_document(self, file_path: str, caption: str | None = None) -> dict:
        filename = os.path.basename(file_path)
        with open(file_path, "rb") as f:
            content = f.read()
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if filename.lower().endswith(".md"):
            content_type = "text/markdown"
        fields = {"chat_id": self.chat_id}
        if caption:
            fields["caption"] = caption
        return self._req_multipart(
            "sendDocument",
            fields=fields,
            files={"document": (filename, content, content_type)},
        )

    def discover_chat_id(self, timeout: int = 60, bind_token: str | None = None) -> str:
        """等待第一条消息，返回 chat_id。用于配置文件中 chatId 为空时自动获取。

        若配置了 bind_token，则只接受文本为 ``/bind <token>`` 且 token 匹配的消息，
        防止自动发现期间被他人抢先绑定；未配置 bind_token 时沿用“任意消息即可发现”。
        """
        if bind_token:
            print(
                f"[Telegram] chatId 未配置，请向 Bot 发送 /bind <token> (等待 {timeout}s)..."
            )
        else:
            print(
                f"[Telegram] chatId 未配置，请在 Telegram 中向 Bot 发送任意消息 (等待 {timeout}s)..."
            )
        # 先清空旧消息
        updates = self.get_updates(timeout=0)
        next_offset = (updates[-1]["update_id"] + 1) if updates else None

        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(1, int(deadline - time.time()))
            poll_timeout = min(remaining, 25)
            try:
                updates = self.get_updates(offset=next_offset, timeout=poll_timeout)
            except Exception as e:
                print(f"[Telegram] 轮询出错: {e}", file=sys.stderr)
                break
            for u in updates:
                next_offset = u["update_id"] + 1
                msg = u.get("message") or u.get("channel_post")
                if not (msg and "chat" in msg):
                    continue
                if bind_token and not self._bind_token_matches(msg, bind_token):
                    continue
                chat_id = str(msg["chat"]["id"])
                chat_title = (
                    msg["chat"].get("title") or msg["chat"].get("first_name") or chat_id
                )
                print(f"[Telegram] 已获取 chatId: {chat_id} ({chat_title})")
                self.chat_id = chat_id
                return chat_id
        raise RuntimeError(f"等待 {timeout}s 内未收到任何消息，无法自动获取 chatId")

    @staticmethod
    def _bind_token_matches(msg: dict, bind_token: str) -> bool:
        """Return True when the message text is `/bind <token>` and the token matches."""
        text = str(msg.get("text") or "").strip()
        if not text.startswith("/bind"):
            return False
        provided = text[len("/bind") :].strip()
        if not provided:
            return False
        # 比较 bytes 而非 str：compare_digest 对含非 ASCII 的 str 会抛 TypeError，
        # 那会让一个含中文的 bindToken 直接打断 discover_chat_id。
        return hmac.compare_digest(provided.encode("utf-8"), bind_token.encode("utf-8"))

    def set_commands(self):
        """注册 Bot 命令菜单，输入 / 时显示补全列表。"""
        commands = [
            ("clis", "选择并启动 CLI 工具"),
            ("claude", "启动 Claude"),
            ("cursor", "启动 Cursor"),
            ("codex", "启动 Codex"),
            ("opencode", "启动 OpenCode"),
            ("s", "当前会话状态"),
            ("o", "最近输出"),
            ("screen", "TUI 屏幕截图"),
            ("l", "列出所有会话"),
            ("all", "所有会话详情"),
            ("lg", "查看日志"),
            ("watch", "订阅实时输出"),
            ("unwatch", "取消订阅"),
            ("paths", "工作目录别名"),
            ("pathadd", "添加工作目录别名"),
            ("pathdel", "删除工作目录别名"),
            ("pathclear", "清空工作目录别名"),
            ("y", "确认 (yes)"),
            ("n", "拒绝 (no)"),
            ("send", "发送消息"),
            ("bash", "启动 Bash 终端"),
            ("cat", "查看文件内容（带行号）"),
            ("file", "发送 Markdown 文件"),
            ("enter", "发送回车键"),
            ("esc", "发送 Esc 键"),
            ("tab", "发送 Tab 键"),
            ("key", "发送指定按键"),
            ("use", "切换活跃会话"),
            ("i", "中断 (Ctrl+C)"),
            ("r", "重启会话"),
            ("stop", "中断当前任务"),
            ("stopall", "中断所有任务"),
            ("kill", "销毁会话"),
            ("start", "启动自定义命令"),
            ("cd", "设置工作目录"),
            ("pwd", "当前工作目录"),
            ("ls", "文件列表"),
            ("info", "系统信息"),
            ("ping", "连通测试"),
            ("reboot", "重启系统"),
            ("exit", "退出"),
            ("help", "帮助"),
        ]
        try:
            self._req(
                "setMyCommands",
                commands=[{"command": c, "description": d} for c, d in commands],
            )
        except Exception as e:
            print(f"[Telegram] setMyCommands failed: {e}", file=sys.stderr)

    def flush_pending(self):
        """Consume all pending updates so old messages don't replay on restart."""
        updates = self.get_updates(timeout=0)
        if updates:
            # Set offset past the last update
            last_id = updates[-1]["update_id"]
            self.get_updates(offset=last_id + 1, timeout=0)

    def run_receive_loop(
        self,
        on_message,
        timeout_sec: int = 25,
        retry_delay: float = 1.0,
        max_retry_delay: float = 30.0,
    ):
        """长轮询收消息，每条调用 on_message(chat_id, text)。"""
        next_offset = None
        current_delay = retry_delay
        while True:
            try:
                for u in self.get_updates(offset=next_offset, timeout=timeout_sec):
                    next_offset = u["update_id"] + 1
                    msg = (
                        u.get("message")
                        or u.get("edited_message")
                        or u.get("channel_post")
                    )
                    if msg and "chat" in msg:
                        on_message(
                            str(msg["chat"]["id"]), (msg.get("text") or "").strip()
                        )
                current_delay = retry_delay
            except ValueError as e:
                print(e, file=sys.stderr)
                raise
            except RuntimeError as e:
                print(e, file=sys.stderr)
                time.sleep(current_delay)
                current_delay = min(current_delay * 2, max_retry_delay)
