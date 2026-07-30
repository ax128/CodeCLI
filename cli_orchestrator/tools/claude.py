"""
Claude Code adapter.

Claude Code (by Anthropic) is an ink-based (React for terminal) TUI CLI.
- GitHub: https://github.com/anthropics/claude-code
- Docs: https://code.claude.com/docs/en/cli-reference

TUI Framework: ink (React for terminals, Yoga flexbox layout)
- Space-padded lines (ink doesn't use ANSI erase-to-EOL \\x1b[K])
- High scroll event rate (4000-6700/s in multiplexers like tmux)
- ink auto-clears input after submit — no clear_keys needed

Output Modes:
- Interactive TUI: `claude` (manual use only)
- Programmatic mode: `claude -p "query" --output-format stream-json --verbose`
  plus `--include-partial-messages` for token streaming (RECOMMENDED)
- Resume a prior print-mode session: `claude --resume <session-id> -p "query"`

Stream-JSON (NDJSON) event types:
  {"type": "system", "subtype": "init", "session_id": "..."}
  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "..."}}}
  {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Read"}}}
  {"type": "stream_event", "event": {"type": "input_json_delta", "partial_json": "..."}}
  {"type": "assistant", "message": {"content": [{"type": "text", "text": "..."}], ...}}
  {"type": "result", "result": "...", "session_id": "...", "cost_usd": ..., "duration_ms": ...}

stream_event subtypes: message_start, content_block_start, content_block_delta,
  content_block_stop, message_delta, message_stop

Observed built-in tools in current CLI docs/runtime include: Read, Write, Edit,
  NotebookEdit, Bash, Glob, Grep, WebSearch, WebFetch, TodoWrite,
  AskUserQuestion, Task, Skill, ToolSearch, and worktree/plan helpers.

Programmatic mode supports session continuation with `--continue` / `--resume`.
We keep the returned `session_id` and resume that exact Claude conversation.

Permission system: prompts for file modifications and command execution.
We launch with `--permission-mode acceptEdits` plus an explicit `--allowedTools`
allowlist (see CLAUDE_PERMISSION_ARGS below) rather than `bypassPermissions`:
the allowlist is auditable and keeps anything outside it going through a
confirmation prompt, which CodeCLI surfaces as `need_confirmation`.
The allowlist must cover the tools an autonomous run actually needs -- notably
`Bash`, without which the agent cannot run builds or tests in print mode
(`-p`), where there is no human to answer the permission prompt.

Agent SDK (preferred for programmatic use):
  Python: claude-agent-sdk  |  TS: @anthropic-ai/claude-agent-sdk
  Provides async streaming, hooks (PreToolUse, PostToolUse, Stop), session resume.

jq recipes:
  # Extract streaming text:
  claude -p "q" --output-format stream-json --verbose | \\
    jq -rj 'select(.type == "stream_event" and .event.delta.type? == "text_delta") | .event.delta.text'
  # Detect tool use:
  jq 'select(.event.type? == "content_block_start" and .event.content_block.type? == "tool_use") | .event.content_block.name'
"""

import re

from ..protocol import ProviderCapability
from . import ToolAdapter, register

# Claude 启动时的权限参数。这里是唯一定义点：交互启动（ClaudeAdapter.args）、
# print 模式（ClaudeAdapter.json_command）和会话进程（process.ClaudeSessionProcess）
# 必须共用同一套，否则三条路径的权限行为会静默地不一致。
CLAUDE_ALLOWED_TOOLS = "Read,Write,Edit,Glob,Grep,Bash,WebFetch"
CLAUDE_PERMISSION_ARGS: tuple[str, ...] = (
    "--permission-mode",
    "acceptEdits",
    "--allowedTools",
    CLAUDE_ALLOWED_TOOLS,
)


class ClaudeAdapter(ToolAdapter):
    def __init__(self):
        super().__init__(
            name="claude",
            command="claude",
            capability=ProviderCapability(
                allow_file_write=True,
                allow_command=True,
                allow_network=True,
                supports_resume=True,
                supports_tool_events=True,
                supports_usage=True,
                supports_json_mode=True,
            ),
            args=list(CLAUDE_PERMISSION_ARGS),
            tui=False,
            clear_keys=[],
            submit_delay=0.15,
            interrupt_keys=["esc", "esc"],  # Claude Code: 连按两次 ESC 中断当前任务
            prompt_re=r"[>❯]\s*$",
            patterns={
                "need_confirmation": [
                    r"Do you want to proceed",
                    r"Allow\s+\w+",  # permission prompt
                    r"approve this",
                    r"\(y/n\)",
                    r"\[Y/n\]",
                    r"\[yes/no\]",
                    r"Do you want to",
                    r"permission",  # permission mode prompts
                ],
                "completed": [
                    r"Task completed",
                    r"I've (?:finished|completed|done)",
                    r"is ready",
                    r"Let me know if",
                    r"anything else",
                    r"waiting for your",
                ],
                "error": [
                    r"Error:",
                    r"API error",
                    r"rate limit(?:ed)?",
                    r"context.+(?:overflow|too long|exceeded)",
                    r"connection.+(?:failed|refused|timeout)",
                    r"authentication.+(?:failed|expired|invalid)",
                    r"invalid API key",
                    r"(?:model|server)\s+(?:is\s+)?overloaded",
                    r"permission denied",
                ],
                "waiting_input": [
                    r"Waiting for user input",
                    r"What would you like",
                    r"How can I help",
                    r"Enter your prompt",
                    r"[>❯]\s*$",
                ],
                "running": [
                    r"Thinking\.\.\.",
                    r"Read\s",
                    r"Running\s",
                    r"Preparing\s",
                    r"Finding files",
                    r"Searching content",
                    r"Searching the web",
                    r"Fetching\s",
                    r"Delegating task",
                    r"Updating plan",
                    r"Loading skill",
                ],
            },
            chrome_patterns=[
                # Claude Code TUI chrome
                re.compile(r"^\s*\?\s+for shortcuts"),  # "? for shortcuts"
                re.compile(r"^\s*\d+\s+tokens\s*$"),  # "0 tokens"
                re.compile(r"^\s*(?:current|latest):\s+\d+\.\d+"),  # version info
                re.compile(r"^\s*No recent activity\s*$"),
                re.compile(r"^\s*Recent activity\s*$"),
                re.compile(r"^\s*(?:Opus|Sonnet|Haiku)\s+\d"),  # model info
                re.compile(r"^\s*medium\s+/effort\s*$"),  # effort level
                re.compile(r"^\s*\w+@\w+.*Organization\s*$"),  # org info
                re.compile(
                    r"^\s*ctrl\+\w\s+to\s+edit\s+in\s+", re.IGNORECASE
                ),  # editor hint
                re.compile(r"^\s*/[\w/.\-]+\s*$"),  # bare path line
                # Generic TUI chrome
                re.compile(
                    r"^\s*(?:tab|ctrl\+\w|esc|enter|shift\+)\s", re.IGNORECASE
                ),  # keybind hints
                re.compile(r"^\s*●?\s*Tip\s", re.IGNORECASE),  # tip lines
                re.compile(r"^\s*\d+\.\d+\.\d+\s*$"),  # bare version
            ],
        )

    def supports_json_mode(self) -> bool:
        return True

    def create_process(self, command: str, cwd: str):
        from ..process import ClaudeSessionProcess

        return ClaudeSessionProcess(command, cwd)

    def json_command(self, prompt: str, cwd: str) -> list[str]:
        """Build non-interactive NDJSON streaming command.

        Output: one JSON object per line (NDJSON).
        Event flow: system(init) → stream_event(message_start) → stream_event(content_block_*)
          → assistant(complete message) → [tool exec → more streaming] → result(final)

        Parse: for line in proc.stdout: event = json.loads(line)
        Detect text:   event["type"] == "stream_event" and event["event"]["delta"]["type"] == "text_delta"
        Detect tool:   event["event"]["content_block"]["type"] == "tool_use"
        Detect done:   event["type"] == "result"
        """
        return [
            "claude",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            *CLAUDE_PERMISSION_ARGS,
        ]

    def clean_output(self, text: str) -> str:
        """Claude-specific output cleaning.

        Handles ink's space-padding and Claude-specific chrome.
        """
        lines = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if any(pat.search(stripped) for pat in self.chrome_patterns):
                continue
            # Skip lines that are mostly non-alphanumeric (decorative)
            alnum = sum(1 for c in stripped if c.isalnum() or c in " .,;:!?'\"-()[]{}")
            if len(stripped) > 3 and alnum / len(stripped) < 0.3:
                continue
            lines.append(stripped)
        return "\n".join(lines)


# Register
_adapter = ClaudeAdapter()
register(_adapter)
