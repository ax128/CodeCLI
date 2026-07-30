from __future__ import annotations

import os

from ..protocol import AgentErrorCategory, AgentErrorCode


def _resolve_existing_directory(
    chat, raw_path: str | None, channel_key: str, reply_fn
) -> str | None:
    try:
        target = chat._resolve_dir_path(raw_path)
    except ValueError as e:
        chat._command_error(channel_key, reply_fn, str(e))
        return None
    if not os.path.isdir(target):
        chat._command_error(channel_key, reply_fn, f"Not a directory: {target}")
        return None
    return target


def _list_directory_entries(
    chat, target: str, channel_key: str, reply_fn
) -> tuple[list[str], list[str]] | None:
    try:
        entries = sorted(os.listdir(target))
    except PermissionError:
        chat._command_error(
            channel_key,
            reply_fn,
            f"Permission denied: {target}",
            code=AgentErrorCode.PERMISSION_REQUIRED.value,
            category=AgentErrorCategory.RUNTIME,
        )
        return None
    except OSError as e:
        chat._command_error(
            channel_key,
            reply_fn,
            f"Failed to list directory: {e}",
            code=AgentErrorCode.INTERNAL_ERROR.value,
            category=AgentErrorCategory.RUNTIME,
        )
        return None
    dirs = []
    files = []
    for entry in entries:
        full = os.path.join(target, entry)
        if os.path.isdir(full):
            dirs.append(entry)
        else:
            files.append(entry)
    return dirs, files


def handle_workspace_command(
    chat, cmd: str, parts: list[str], channel_key: str, reply_fn, is_tg: bool
) -> bool:
    if cmd == "/cat":
        chat._handle_cat(parts, channel_key, reply_fn, is_tg)
        return True

    if cmd == "/file":
        chat._handle_file_transfer(parts, channel_key, reply_fn, is_tg)
        return True

    if cmd == "/pwd":
        reply_fn(chat._work_dir)
        return True

    if cmd == "/ls":
        # 解析 --all 标志：默认隐藏 . 开头的文件/目录，并提示可用 /ls --all 查看。
        args = [p for p in parts[1:]]
        show_all = False
        if "--all" in args:
            show_all = True
            args.remove("--all")
        target = _resolve_existing_directory(
            chat, args[0] if args else None, channel_key, reply_fn
        )
        if target is None:
            return True
        listed = _list_directory_entries(chat, target, channel_key, reply_fn)
        if listed is None:
            return True
        dirs, files = listed
        hidden_count = 0
        if not show_all:
            visible_dirs = [d for d in dirs if not d.startswith(".")]
            visible_files = [f for f in files if not f.startswith(".")]
            hidden_count = (len(dirs) - len(visible_dirs)) + (
                len(files) - len(visible_files)
            )
            dirs, files = visible_dirs, visible_files
        chat._reply_directory_listing(
            channel_key,
            target,
            dirs,
            files,
            reply_fn,
            is_tg=is_tg,
            hidden_count=hidden_count,
        )
        return True

    if cmd == "/cd":
        if len(parts) < 2:
            reply_fn(f"Current: {chat._work_dir}")
            return True
        target = _resolve_existing_directory(chat, parts[1], channel_key, reply_fn)
        if target is None:
            return True
        chat._work_dir = target
        chat._ensure_worked_path(target)
        reply_fn(f"Working dir -> {target}")
        return True

    if cmd == "/paths":
        chat._reply_worked_paths(reply_fn, is_tg)
        return True

    if cmd == "/pathadd":
        if len(parts) < 2:
            chat._command_error(channel_key, reply_fn, "Usage: /pathadd <path>")
            return True
        target = _resolve_existing_directory(chat, parts[1], channel_key, reply_fn)
        if target is None:
            return True
        saved_path, added = chat._add_worked_path(target)
        if added:
            reply_fn(f"Added worked path: {saved_path}")
        else:
            reply_fn(f"Worked path already exists: {saved_path}")
        return True

    if cmd == "/pathdel":
        if len(parts) < 2:
            chat._command_error(channel_key, reply_fn, "Usage: /pathdel pN")
            return True
        try:
            removed = chat._delete_worked_path(parts[1])
        except ValueError as e:
            chat._command_error(channel_key, reply_fn, str(e))
            return True
        reply_fn(f"Removed worked path: {removed}")
        return True

    if cmd == "/pathclear":
        removed_count = chat._clear_worked_paths()
        reply_fn(f"Cleared {removed_count} worked path entries.")
        return True

    return False
