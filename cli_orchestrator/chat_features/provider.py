from __future__ import annotations

import os
import shlex
import subprocess
import time

from ..adapters import build_command
from ..logger import logger


class ChatProviderMixin:
    def _handle_bash(self, parts: list[str], raw_text: str, channel_key: str, reply_fn, is_tg: bool) -> None:
        """启动交互式 bash session（和 /claude /codex 一样的 session 模式）。"""
        cwd = self._work_dir
        initial_cmd = None

        if len(parts) >= 2:
            candidate = parts[1]
            try:
                resolved = self._resolve_dir_path(candidate)
                if os.path.isdir(resolved):
                    cwd = resolved
                    if len(parts) >= 3:
                        initial_cmd = " ".join(parts[2:])
                else:
                    idx = raw_text.lower().find("bash")
                    if idx >= 0:
                        initial_cmd = raw_text[idx + 4:].strip()
            except ValueError:
                idx = raw_text.lower().find("bash")
                if idx >= 0:
                    initial_cmd = raw_text[idx + 4:].strip()

        self._start_tool_session("bash", cwd, channel_key, reply_fn, is_tg, header="Bash started")

        if initial_cmd:
            sid = self._active.get(channel_key)
            if sid:
                try:
                    time.sleep(0.3)
                    self.send_to_session(sid, initial_cmd, channel_key, command_mode="provider_init")
                except Exception as e:
                    logger.warning("bash initial command failed: %s", e)

    def _start_tool_session(
        self,
        tool: str,
        cwd: str,
        channel_key: str,
        reply_fn,
        is_tg: bool,
        extra_args: list[str] | None = None,
        header: str = "Started",
    ) -> None:
        if not os.path.isdir(cwd):
            self._command_error(channel_key, reply_fn, f"Directory not found: {cwd}")
            return
        try:
            command = build_command(tool, self._normalize_tool_args(tool, extra_args or []))
            self._ensure_worked_path(cwd)
            sid = self.mgr.start_cli(command, cwd, tool=tool)
            self._active[channel_key] = sid
            self._set_session_owner(sid, channel_key)
            self._reply_status(sid, reply_fn, is_tg, header=header)
        except Exception as e:
            logger.error("start failed: %s", e)
            self._raise_or_reply_exception(channel_key, reply_fn, e, message=f"Failed: {e}", provider=tool)

    def _normalize_tool_args(self, tool: str | None, args: list[str]) -> list[str]:
        if not tool or not args:
            return list(args)
        normalized: list[str] = []
        i = 0
        while i < len(args):
            token = args[i]
            normalized.append(token)
            if tool == "cursor" and token == "--workspace" and i + 1 < len(args):
                normalized.append(self._resolve_dir_path(args[i + 1]))
                i += 2
                continue
            i += 1
        return normalized

    def _run_tool_once(self, tool: str, args: list[str], cwd: str | None = None) -> tuple[int, str]:
        command = build_command(tool, self._normalize_tool_args(tool, args))
        argv = shlex.split(command)
        run_cwd = cwd or self._work_dir
        try:
            proc = subprocess.run(
                argv,
                cwd=run_cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            return 124, "Command timed out after 30s"
        except OSError as e:
            return 1, str(e)
        output = "\n".join(part for part in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if part)
        return proc.returncode, output

    def _reply_command_output(self, title: str, returncode: int, output: str, reply_fn, is_tg: bool) -> None:
        body = output or "(no output)"
        header = title if returncode == 0 else f"{title} failed ({returncode})"
        channel_key = "telegram:fallback" if is_tg else "codecli"
        if self._channel_kind(channel_key, reply_fn=reply_fn, is_tg=is_tg) == "telegram":
            prefix = self._format_bold(header, channel_key, is_tg=is_tg)
            self._reply_channel_message(
                channel_key,
                reply_fn,
                f"{prefix}\n{self._format_pre(body, channel_key, limit=3000, is_tg=is_tg)}",
                parse_mode="HTML",
                is_tg=is_tg,
            )
            return
        reply_fn(f"[{header}]\n{body}")
