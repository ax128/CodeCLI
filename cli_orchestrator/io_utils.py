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


def tail_text_file(path: str, line_count: int, *, encoding: str = "utf-8", chunk_size: int = 8192) -> str:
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
