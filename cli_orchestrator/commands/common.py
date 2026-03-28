from __future__ import annotations


ALIASES = {
    "/s": "/status",
    "/l": "/list",
    "/log": "/logs",
    "/lg": "/logs",
    "/path": "/paths",
    "/o": "/output",
    "/i": "/interrupt",
    "/r": "/restart",
    "/a": "/y",
    "/q": "/n",
}

QUICK_TOOLS = {"claude", "cursor", "codex", "opencode", "bash"}

BARE_COMMANDS = (
    QUICK_TOOLS
    | {"help", "paths", "clis", "status", "list", "info", "ping"}
    | {"y", "n", "stop", "stopall", "exit", "reboot", "pwd"}
    | {"pathadd", "pathdel", "pathclear", "cat"}
)

REQUIRE_CWD_IN_TOOL_MODE_MSG = (
    "In tool mode, a working directory (path) is required when starting a session. "
    "Use: /claude <path>, /cursor <path>, /codex <path>, /opencode <path>, or /start <tool> --cwd <path>. "
    "Examples: /claude /workspace/project, /start claude --cwd /workspace/project."
)

CURSOR_SHORTCUTS = {
    "/cursor-plan": ["--plan"],
    "/cursor-ask": ["--mode", "ask"],
}
