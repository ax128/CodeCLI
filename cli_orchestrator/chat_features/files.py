from __future__ import annotations

import hmac
import os

from ..logger import logger
from ..protocol import AgentErrorCategory, AgentErrorCode


class ChatFileMixin:
    _CAT_LINE_LIMIT = 100
    _CAT_CONTEXT = 50

    @staticmethod
    def _format_lines_with_number(lines: list[str], start: int = 1) -> str:
        if not lines:
            return "(empty)"
        width = len(str(start + len(lines) - 1))
        return "\n".join(
            f"{str(start + i).rjust(width)}│ {line}" for i, line in enumerate(lines)
        )

    def _handle_cat(
        self, parts: list[str], channel_key: str, reply_fn, is_tg: bool
    ) -> None:
        if len(parts) < 2:
            self._command_error(
                channel_key,
                reply_fn,
                "用法: /cat <文件路径> [from N] [grep 关键词]\n路径支持: 绝对路径、相对路径（基于 /cd）、pN/子路径",
            )
            return

        file_arg = parts[1]
        from_line = None
        grep_pattern = None
        i = 2
        while i < len(parts):
            token = parts[i].lower()
            if token == "from" and i + 1 < len(parts):
                try:
                    from_line = int(parts[i + 1])
                except ValueError:
                    self._command_error(
                        channel_key, reply_fn, f"from 参数必须是数字: {parts[i + 1]}"
                    )
                    return
                i += 2
            elif token == "grep" and i + 1 < len(parts):
                grep_pattern = " ".join(parts[i + 1 :])
                break
            else:
                i += 1

        self._cat_file(
            file_arg,
            channel_key,
            reply_fn,
            is_tg,
            from_line=from_line,
            grep_pattern=grep_pattern,
        )

    def _handle_cat_confirm(
        self, text: str, channel_key: str, reply_fn, is_tg: bool
    ) -> bool:
        pending = self._pending_cat.get(channel_key)
        if not pending:
            return False

        stripped = text.strip().lower()
        path = pending["path"]

        if stripped in ("y", "yes"):
            self._pending_cat.pop(channel_key, None)
            self._cat_file(path, channel_key, reply_fn, is_tg, force_all=True)
            return True

        if stripped.startswith("from "):
            try:
                from_line = int(stripped.split(None, 1)[1])
            except (ValueError, IndexError):
                reply_fn("用法: from <行号>")
                return True
            self._pending_cat.pop(channel_key, None)
            self._cat_file(path, channel_key, reply_fn, is_tg, from_line=from_line)
            return True

        if stripped.startswith("grep "):
            pattern = text.strip()[5:].strip()
            if not pattern:
                reply_fn("用法: grep <关键词>")
                return True
            self._pending_cat.pop(channel_key, None)
            self._cat_file(path, channel_key, reply_fn, is_tg, grep_pattern=pattern)
            return True

        if stripped in ("n", "no", "cancel"):
            self._pending_cat.pop(channel_key, None)
            reply_fn("已取消查看。")
            return True

        return False

    def _cat_file(
        self,
        raw_path: str,
        channel_key: str,
        reply_fn,
        is_tg: bool,
        *,
        from_line: int | None = None,
        grep_pattern: str | None = None,
        force_all: bool = False,
    ) -> None:
        file_path = self._resolve_cat_file_path(raw_path, channel_key, reply_fn)
        if file_path is None:
            return
        all_lines = self._read_cat_file_lines(file_path, channel_key, reply_fn)
        if all_lines is None:
            return

        total = len(all_lines)
        display_name = os.path.basename(file_path)

        if grep_pattern is not None:
            self._reply_cat_grep(
                display_name,
                all_lines,
                grep_pattern,
                total,
                channel_key,
                reply_fn,
                is_tg,
            )
            return

        if from_line is not None:
            self._reply_cat_from(
                display_name, all_lines, from_line, total, channel_key, reply_fn, is_tg
            )
            return

        if total <= self._CAT_LINE_LIMIT or force_all:
            header = f"📄 {display_name} ({total} 行)"
            body = self._format_lines_with_number(all_lines)
            self._cat_reply(channel_key, header, body, reply_fn, is_tg)
            return

        self._pending_cat[channel_key] = {"path": file_path, "total": total}
        reply_fn(
            f"📄 {display_name} 共 {total} 行，超过 {self._CAT_LINE_LIMIT} 行限制。\n"
            f"请选择:\n"
            f"  y — 全部显示\n"
            f"  from <N> — 从第 N 行开始显示 {self._CAT_LINE_LIMIT} 行\n"
            f"  grep <关键词> — 搜索关键词，显示匹配行前后各 {self._CAT_CONTEXT} 行\n"
            f"  n — 取消"
        )

    def _resolve_cat_file_path(
        self, raw_path: str, channel_key: str, reply_fn
    ) -> str | None:
        try:
            file_path = self._resolve_file_path(raw_path)
        except ValueError as e:
            self._command_error(channel_key, reply_fn, str(e))
            return None

        if not os.path.exists(file_path):
            self._command_error(channel_key, reply_fn, f"文件不存在: {file_path}")
            return None
        if not os.path.isfile(file_path):
            self._command_error(channel_key, reply_fn, f"不是文件: {file_path}")
            return None
        if os.path.islink(file_path):
            self._command_error(channel_key, reply_fn, "不允许查看符号链接文件")
            return None
        try:
            size = os.path.getsize(file_path)
        except OSError as e:
            self._command_error(channel_key, reply_fn, f"无法读取: {e}")
            return None
        if size > 2 * 1024 * 1024:
            self._command_error(
                channel_key, reply_fn, f"文件过大 ({size:,} bytes)，上限 2MB"
            )
            return None
        return file_path

    def _read_cat_file_lines(
        self, file_path: str, channel_key: str, reply_fn
    ) -> list[str] | None:
        try:
            with open(file_path, "rb") as f:
                raw = f.read()
        except PermissionError:
            self._command_error(channel_key, reply_fn, f"无权限读取: {file_path}")
            return None
        except OSError as e:
            self._command_error(channel_key, reply_fn, f"读取失败: {e}")
            return None
        # 含 NUL 字节基本可判定为二进制文件，不适合按文本行展示。
        if b"\x00" in raw:
            self._command_error(
                channel_key, reply_fn, f"拒绝查看二进制文件: {file_path}"
            )
            return None
        text = raw.decode("utf-8", errors="replace")
        # 只按 \n 切分：str.splitlines() 还会在 \x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029 处断行，
        # 含换页符的源码会因此与编辑器行号对不上，而 /cat 的价值就在于行号定位。
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()  # 末尾换行不算一行，与 readlines() 语义保持一致
        return [line.rstrip("\r") for line in lines]

    def _reply_cat_from(
        self,
        display_name: str,
        all_lines: list[str],
        from_line: int,
        total: int,
        channel_key: str,
        reply_fn,
        is_tg: bool,
    ) -> None:
        start = max(1, from_line)
        end = min(total, start + self._CAT_LINE_LIMIT - 1)
        if start > total:
            reply_fn(f"{display_name} 共 {total} 行，起始行 {start} 超出范围")
            return
        subset = all_lines[start - 1 : end]
        header = f"📄 {display_name} — 行 {start}-{end} / {total}"
        body = self._format_lines_with_number(subset, start)
        if end < total:
            header += f"\n💡 还有 {total - end} 行，可继续: from {end + 1}"
        self._cat_reply(channel_key, header, body, reply_fn, is_tg)

    def _reply_cat_grep(
        self,
        display_name: str,
        all_lines: list[str],
        grep_pattern: str,
        total: int,
        channel_key: str,
        reply_fn,
        is_tg: bool,
    ) -> None:
        matches = self._grep_line_numbers(all_lines, grep_pattern)
        if not matches:
            reply_fn(f"未在 {display_name} ({total} 行) 中找到匹配: {grep_pattern}")
            return
        header = f"📄 {display_name} — grep '{grep_pattern}' ({len(matches)} 匹配, {total} 行)"
        body = self._format_grep_segments(all_lines, matches, total)
        self._cat_reply(channel_key, header, body, reply_fn, is_tg)

    @staticmethod
    def _grep_line_numbers(all_lines: list[str], grep_pattern: str) -> list[int]:
        pattern_lower = grep_pattern.lower()
        return [
            idx for idx, line in enumerate(all_lines) if pattern_lower in line.lower()
        ]

    def _format_grep_segments(
        self, all_lines: list[str], matches: list[int], total: int
    ) -> str:
        show_set: set[int] = set()
        for match_idx in matches:
            for line_idx in range(
                max(0, match_idx - self._CAT_CONTEXT),
                min(total, match_idx + self._CAT_CONTEXT + 1),
            ):
                show_set.add(line_idx)
        show_indices = sorted(show_set)
        segments: list[str] = []
        prev_idx = -2
        width = len(str(total))
        for idx in show_indices:
            if idx != prev_idx + 1 and segments:
                segments.append("  ···")
            marker = " >" if idx in matches else "  "
            segments.append(f"{str(idx + 1).rjust(width)}{marker} {all_lines[idx]}")
            prev_idx = idx
        return "\n".join(segments)

    def _cat_reply(
        self, channel_key: str, header: str, body: str, reply_fn, is_tg: bool
    ) -> None:
        self._reply_preformatted(
            channel_key, reply_fn, body, header=header, limit=3200, is_tg=is_tg
        )

    def _get_file_transfer_channel_config(
        self, channel_key: str, is_tg: bool = False
    ) -> dict | None:
        if not self._channel_allows_file_transfer(channel_key, is_tg=is_tg):
            return None
        chat_name = self._channel_chat_name(channel_key, is_tg=is_tg)
        if not chat_name:
            return None
        tg_channels = self.cfg.get("channels", {}).get("telegram", {})
        if not isinstance(tg_channels, dict):
            return None
        tg_cfg = tg_channels.get(chat_name)
        return tg_cfg if isinstance(tg_cfg, dict) else None

    def _get_file_transfer_password(self, channel_key: str, is_tg: bool = False) -> str:
        tg_cfg = self._get_file_transfer_channel_config(channel_key, is_tg=is_tg)
        password = tg_cfg.get("fileTransferPassword") if tg_cfg else None
        return password.strip() if isinstance(password, str) else ""

    def _validate_markdown_file_path(self, raw_path: str, base_dir: str) -> str:
        candidate = os.path.expanduser(raw_path.strip())
        if not os.path.isabs(candidate):
            candidate = os.path.normpath(os.path.join(base_dir, candidate))
        normalized = os.path.normpath(candidate)
        if not normalized.lower().endswith(".md"):
            raise ValueError("Only .md files can be transferred.")
        if os.path.islink(normalized):
            raise ValueError("Symbolic links are not allowed for file transfer.")
        if not os.path.exists(normalized):
            raise ValueError(f"File not found: {normalized}")
        if not os.path.isfile(normalized):
            raise ValueError(f"Not a file: {normalized}")
        real_path = os.path.realpath(normalized)
        if real_path != normalized:
            raise ValueError("Symbolic links are not allowed in file paths.")

        allowed_roots = {
            os.path.realpath(os.path.normpath(base_dir)),
            os.path.realpath(os.path.normpath(self._work_dir)),
            *(
                os.path.realpath(os.path.normpath(path))
                for path in self._get_worked_paths()
            ),
        }

        def _is_within_root(root: str) -> bool:
            try:
                return os.path.commonpath([root, real_path]) == root
            except ValueError:
                return False

        if not any(_is_within_root(root) for root in allowed_roots):
            raise ValueError(
                "File path is outside allowed directories. "
                "Use the current /cd directory or a saved worked_path alias."
            )
        return real_path

    def _handle_file_transfer(
        self, parts: list[str], channel_key: str, reply_fn, is_tg: bool
    ) -> None:
        if not self._channel_allows_file_transfer(
            channel_key, reply_fn=reply_fn, is_tg=is_tg
        ):
            self._command_error(
                channel_key, reply_fn, "/file is only available in Telegram."
            )
            return
        if len(parts) not in (3, 4):
            self._command_error(
                channel_key,
                reply_fn,
                "Usage: /file <path> <password>  or  /file pN <subpath> <password>  "
                "(path: absolute, relative to /cd, or p1/p2... + subpath)",
            )
            return
        password = self._get_file_transfer_password(channel_key, is_tg=is_tg)
        if not password:
            self._command_error(
                channel_key,
                reply_fn,
                "fileTransferPassword is not configured for this Telegram chat.",
                code=AgentErrorCode.CONFIG_ERROR.value,
                category=AgentErrorCategory.CONFIG,
            )
            return
        if password == "CHANGE_ME":
            self._command_error(
                channel_key,
                reply_fn,
                "fileTransferPassword must be changed from the CHANGE_ME placeholder.",
                code=AgentErrorCode.CONFIG_ERROR.value,
                category=AgentErrorCategory.CONFIG,
            )
            return

        if len(parts) == 4:
            alias, subpath, password_arg = parts[1], parts[2], parts[3]
            if not hmac.compare_digest(password_arg, password):
                self._command_error(
                    channel_key, reply_fn, "Invalid file transfer password."
                )
                return
            try:
                base_dir = self._resolve_worked_path_alias(alias)
                if base_dir is None:
                    self._command_error(
                        channel_key,
                        reply_fn,
                        f"Invalid path alias: {alias}. Use p1, p2, ... for /file pN <subpath> <password>",
                    )
                    return
            except ValueError as e:
                self._command_error(channel_key, reply_fn, str(e))
                return
            candidate = os.path.normpath(os.path.join(base_dir, subpath))
            try:
                file_path = self._validate_markdown_file_path(candidate, self._work_dir)
            except ValueError as e:
                self._command_error(channel_key, reply_fn, str(e))
                return
        else:
            if not hmac.compare_digest(parts[2], password):
                self._command_error(
                    channel_key, reply_fn, "Invalid file transfer password."
                )
                return
            try:
                file_path = self._validate_markdown_file_path(parts[1], self._work_dir)
            except ValueError as e:
                self._command_error(channel_key, reply_fn, str(e))
                return

        bot = self._telegram_bots.get(channel_key)
        if bot is None:
            self._command_error(
                channel_key,
                reply_fn,
                "Telegram bot is not ready for file transfers.",
                code=AgentErrorCode.INTERNAL_ERROR.value,
                category=AgentErrorCategory.RUNTIME,
            )
            return

        try:
            bot.send_document(file_path)
        except OSError as e:
            logger.error("telegram file read failed: %s", e)
            self._raise_or_reply_exception(
                channel_key, reply_fn, e, message=f"Failed to read file: {e}"
            )
            return
        except Exception as e:
            logger.error("telegram file transfer failed: %s", e)
            self._raise_or_reply_exception(
                channel_key, reply_fn, e, message=f"Failed to send file: {e}"
            )
            return

        reply_fn(f"Sent Markdown file: {file_path}")

    def _split_cursor_cwd_flag(self, args: list[str]) -> tuple[list[str], str | None]:
        """从参数中拆出 --cwd <path>，返回（剩余位置参数, 显式cwd或None）。"""
        positional: list[str] = []
        explicit_cwd: str | None = None
        index = 0
        while index < len(args):
            token = args[index]
            if token == "--cwd":
                if index + 1 >= len(args):
                    raise ValueError("Usage: --cwd <path>")
                explicit_cwd = self._resolve_dir_path(args[index + 1])
                index += 2
                continue
            positional.append(token)
            index += 1
        return positional, explicit_cwd

    def _parse_cursor_resume(self, args: list[str]) -> tuple[list[str], str]:
        positional, explicit_cwd = self._split_cursor_cwd_flag(args)
        if not positional:
            return ["--continue"], explicit_cwd or self._work_dir
        if len(positional) == 1:
            candidate = self._resolve_dir_path(positional[0])
            if os.path.isdir(candidate):
                return ["--continue"], explicit_cwd or candidate
            return ["--resume", positional[0]], explicit_cwd or self._work_dir
        if len(positional) == 2:
            return ["--resume", positional[0]], explicit_cwd or self._resolve_dir_path(
                positional[1]
            )
        raise ValueError(
            "Usage: /cursor-resume [chat-id] [cwd]  |  /cursor-resume [chat-id] --cwd <path>"
        )

    def _parse_cursor_worktree(self, args: list[str]) -> tuple[list[str], str]:
        positional, explicit_cwd = self._split_cursor_cwd_flag(args)
        if not positional:
            return ["--worktree"], explicit_cwd or self._work_dir
        if len(positional) == 1:
            candidate = self._resolve_dir_path(positional[0])
            if os.path.isdir(candidate):
                return ["--worktree"], explicit_cwd or candidate
            return ["--worktree", positional[0]], explicit_cwd or self._work_dir
        if len(positional) == 2:
            return [
                "--worktree",
                positional[0],
            ], explicit_cwd or self._resolve_dir_path(positional[1])
        raise ValueError(
            "Usage: /cursor-worktree [name] [cwd]  |  /cursor-worktree [name] --cwd <path>"
        )
