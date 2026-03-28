from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Collection
from dataclasses import dataclass


START_COMMAND_USAGE = (
    "Usage: /start <tool|cmd...> [--cwd path]\n"
    "Ex: /start claude /workspace\n"
    "Ex: /start python -m http.server --cwd /tmp"
)


@dataclass(frozen=True)
class StartCommandSpec:
    command: str
    cwd: str
    tool_name: str | None
    tool_args: list[str]
    cwd_explicit: bool


def parse_optional_launch_cwd(
    args: list[str],
    *,
    default_cwd: str,
    resolve_dir_path: Callable[[str | None], str],
) -> str:
    if not args:
        return default_cwd
    if len(args) > 1:
        raise ValueError(
            "Only one optional path is supported here. "
            "If you need extra launch args, use /start <tool> ... [--cwd path]."
        )
    return resolve_dir_path(args[0])


def parse_start_command(
    parts: list[str],
    *,
    default_cwd: str,
    resolve_dir_path: Callable[[str | None], str],
    known_tools: Collection[str],
) -> StartCommandSpec:
    if len(parts) < 2:
        raise ValueError(START_COMMAND_USAGE)

    cwd = default_cwd
    cwd_explicit = False
    cmd_parts: list[str] = []
    index = 1
    while index < len(parts):
        token = parts[index]
        if token == "--cwd":
            if index + 1 >= len(parts):
                raise ValueError(START_COMMAND_USAGE)
            cwd = resolve_dir_path(parts[index + 1])
            cwd_explicit = True
            index += 2
            continue
        cmd_parts.append(token)
        index += 1

    if not cmd_parts:
        raise ValueError("Usage: /start <tool|cmd...> [--cwd path]")

    known_tool_names = set(known_tools)
    tool_name = cmd_parts[0] if cmd_parts[0] in known_tool_names else None
    command = cmd_parts[0] if len(cmd_parts) == 1 else shlex.join(cmd_parts)
    # Only documented tool shorthands support "/start <tool> <cwd>".
    # Generic commands must keep their arguments intact unless --cwd is used.
    legacy_cwd = resolve_dir_path(cmd_parts[1]) if tool_name and len(cmd_parts) == 2 else None
    if legacy_cwd and os.path.isdir(legacy_cwd):
        command = cmd_parts[0]
        cwd = legacy_cwd
        cwd_explicit = True

    return StartCommandSpec(
        command=command,
        cwd=cwd,
        tool_name=tool_name,
        tool_args=cmd_parts[1:] if tool_name else [],
        cwd_explicit=cwd_explicit,
    )
