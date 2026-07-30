from __future__ import annotations

import json
import os
import tempfile
from typing import Any


def atomic_write_text(path: str, content: str, *, encoding: str = "utf-8") -> None:
    """Write text atomically to avoid truncating the target file on partial writes."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, errors="replace") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json(
    path: str,
    payload: Any,
    *,
    ensure_ascii: bool = False,
    indent: int = 2,
) -> None:
    content = json.dumps(payload, ensure_ascii=ensure_ascii, indent=indent)
    atomic_write_text(path, content + "\n")


def append_text_with_rotation(
    path: str,
    content: str,
    *,
    max_bytes: int,
    backup_count: int = 3,
    encoding: str = "utf-8",
) -> None:
    """Append text to a log file, rotating it aside once it would exceed ``max_bytes``.

    When appending would push the file over ``max_bytes`` the current file is rotated to
    ``<path>.1`` (existing ``.1`` -> ``.2`` and so on, keeping at most ``backup_count``
    backups) and the new content starts a fresh file. Otherwise the content is appended.
    """
    data = content.encode(encoding, errors="replace")
    existing = os.path.getsize(path) if os.path.exists(path) else 0
    if existing > 0 and existing + len(data) > max_bytes:
        _rotate_numbered_backups(path, backup_count)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    with open(path, "a", encoding=encoding, errors="replace") as handle:
        handle.write(content)


def _rotate_numbered_backups(path: str, backup_count: int) -> None:
    """Shift ``<path>.N`` backups up by one and move ``path`` to ``<path>.1``."""
    if backup_count <= 0:
        try:
            os.remove(path)
        except OSError:
            pass
        return
    oldest = f"{path}.{backup_count}"
    if os.path.exists(oldest):
        try:
            os.remove(oldest)
        except OSError:
            pass
    for index in range(backup_count - 1, 0, -1):
        src = f"{path}.{index}"
        dst = f"{path}.{index + 1}"
        if os.path.exists(src):
            try:
                os.replace(src, dst)
            except OSError:
                pass
    if os.path.exists(path):
        try:
            os.replace(path, f"{path}.1")
        except OSError:
            pass


def tail_text_file(
    path: str, line_count: int, *, encoding: str = "utf-8", chunk_size: int = 8192
) -> str:
    """Read the tail of a text file without loading the entire file into memory."""
    if line_count <= 0:
        return ""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        file_size = handle.tell()
        if file_size <= 0:
            return ""

        blocks: list[bytes] = []
        newline_count = 0
        position = file_size
        while position > 0 and newline_count <= line_count:
            read_size = min(chunk_size, position)
            position -= read_size
            handle.seek(position)
            chunk = handle.read(read_size)
            blocks.append(chunk)
            newline_count += chunk.count(b"\n")

    text = b"".join(reversed(blocks)).decode(encoding, errors="replace")
    lines = text.splitlines(True)
    return "".join(lines[-line_count:])
