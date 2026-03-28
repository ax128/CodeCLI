"""
Compatibility bridge — delegates to cli_orchestrator.tools.

This module preserves the existing get_adapter() / build_command() API
used by manager.py, chat.py, and detector.py, but now sources all
configuration from the per-tool adapter modules in cli_orchestrator/tools/.
"""

import shlex

from .config import load_cli_paths as _shared_load_cli_paths
from .tools import get_tool_adapter, list_tool_names, get_all_adapters


def _adapter_to_dict(adapter) -> dict:
    """Convert a ToolAdapter to the legacy dict format."""
    return {
        "command": adapter.command,
        "args": list(adapter.args),
        "tui": adapter.tui,
        "clear_keys": list(adapter.clear_keys),
        "submit_delay": adapter.submit_delay,
        "prompt": adapter.prompt_re,
        "patterns": dict(adapter.patterns),
    }


# Build legacy ADAPTERS dict from registered tool modules
ADAPTERS: dict[str, dict] = {
    name: _adapter_to_dict(adapter)
    for name, adapter in get_all_adapters().items()
}


def get_adapter(tool: str) -> dict | None:
    adapter = get_tool_adapter(tool)
    if adapter is None:
        return None
    return _adapter_to_dict(adapter)


def list_tools() -> list[str]:
    return list_tool_names()


def _load_cli_paths() -> dict[str, str]:
    """Load sanitized custom CLI paths from config/codecli.json if available."""
    return _shared_load_cli_paths()


def build_command(tool: str, extra_args: list[str] | None = None) -> str:
    """Build the full launch command string for a tool."""
    adapter = get_tool_adapter(tool)
    if not adapter:
        raise ValueError(f"Unknown tool: {tool}. Available: {list_tools()}")
    cli_paths = _load_cli_paths()
    cmd = cli_paths.get(tool, adapter.command)
    parts = [cmd] + list(adapter.args)
    if extra_args:
        parts.extend(extra_args)
    return shlex.join(parts)
