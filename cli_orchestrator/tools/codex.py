"""
OpenAI Codex CLI adapter.

Codex CLI is OpenAI's TUI interactive coding tool.
- GitHub: https://github.com/openai/codex
- Docs: https://developers.openai.com/codex/cli

TUI Framework: ratatui + crossterm (Rust native TUI, NOT ink/bubbletea)
- Alternate screen mode with synchronized updates
- codex-cli/bin/codex.js is a thin Node.js launcher that spawns the Rust binary
- Syntax highlighting via syntect

Output Modes:
  codex exec "prompt"                — human-readable, final message only on stdout
  codex exec --json "prompt"         — JSONL streaming events on stdout (RECOMMENDED)
  codex exec -o result.txt "prompt"  — write final message to file
  codex exec --output-schema s.json "prompt"  — structured output with JSON Schema

JSONL streaming event types (--json):
  {"type": "thread.started", "thread_id": "..."}
  {"type": "turn.started"}
  {"type": "item.started", "item": {"id": "...", "type": "agent_message", "text": ""}}
  {"type": "item.updated", "item": {"id": "...", "type": "agent_message", "text": "partial..."}}
  {"type": "item.completed", "item": {"id": "...", "type": "agent_message", "text": "full text"}}
  {"type": "turn.completed", "usage": {"input_tokens": N, "cached_input_tokens": N, "output_tokens": N}}
  {"type": "turn.failed", "error": {"message": "..."}}
  {"type": "error", "message": "..."}

ThreadItem types (item.type field):
  agent_message      — text response
  reasoning          — thinking/reasoning content
  command_execution  — shell command: {command, aggregated_output, exit_code, status}
  file_change        — file modification: {changes: [{path, kind}], status}
  mcp_tool_call      — MCP tool: {server, tool, arguments, result, error, status}
  collab_tool_call   — collaborative agents: {tool, sender_thread_id, ...}
  web_search         — web search: {query, action}
  todo_list          — task list: {items: [{text, completed}]}
  error              — error: {message}

Status values: in_progress, completed, failed, declined
PatchChangeKind: add, delete, update

Approval modes:
  Auto (default) — file read/write within workspace auto-approved,
    actions outside scope or network access require confirmation
  Read-only — modifications need confirmation
  Full Access — everything auto-approved (--yolo / --dangerously-bypass-approvals-and-sandbox)

Sandbox policies:
  --full-auto  → workspace-write (network-disabled, cwd-confined)
  --yolo       → danger-full-access
  macOS: Apple Seatbelt  |  Linux: Docker / Landlock+seccomp

Error codes (CodexErrorInfo):
  contextWindowExceeded, usageLimitExceeded, serverOverloaded,
  unauthorized, badRequest, sandboxError, httpConnectionFailed, ...

In `codex exec`, the default sandbox is read-only.
Use `--full-auto` for sandboxed autonomous execution.
"""

import re

from ..protocol import ProviderCapability
from . import ToolAdapter, register


class CodexAdapter(ToolAdapter):
    def __init__(self):
        super().__init__(
            name="codex",
            command="codex",
            capability=ProviderCapability(
                allow_file_write=True,
                allow_command=True,
                allow_network=False,
                supports_resume=True,
                supports_tool_events=True,
                supports_usage=True,
                supports_json_mode=True,
            ),
            args=["--full-auto"],
            tui=False,
            clear_keys=[],
            submit_delay=0.15,
            interrupt_keys=["esc"],  # Codex: ESC 中断当前任务
            prompt_re=r"[>❯]\s*$",
            patterns={
                "need_confirmation": [
                    r"approve",                        # approval mode prompt
                    r"\(y/n\)",
                    r"\[Y/n\]",
                    r"allow",
                    r"Do you want to",
                    r"Do you trust",
                    r"Proceed\?",
                    r"confirm",
                    r"outside.*scope",                 # auto mode: action outside workspace
                    r"network access",                 # auto mode: network access approval
                ],
                "completed": [
                    r"Done",
                    r"Completed",
                    r"Finished",
                    r"What.*(?:next|else)",
                ],
                "error": [
                    r"(?:^|\s)Error[:!]",
                    r"Failed to (?:connect|load|execute)",
                    r"Command failed \(",
                    r"API\s+(?:error|key|limit)",
                    r"Traceback \(most recent",
                    r"unhandled\s+exception",
                    r"sandbox\s+(?:denied|blocked)",   # sandbox policy violation
                    r"contextWindowExceeded",
                    r"usageLimitExceeded",
                    r"serverOverloaded",
                ],
                "waiting_input": [
                    r"Enter.*(?:prompt|instruction)",
                    r"How can I",
                    r"What would you",
                    r"[>❯]\s*$",
                ],
                "running": [
                    r"Thinking\.\.\.",
                    r"Running\s",
                    r"Applying\s",
                    r"Using MCP tool",
                    r"Calling collaborative agent",
                    r"Searching the web",
                    r"Updating plan",
                ],
            },
            chrome_patterns=[
                # Codex ratatui TUI chrome
                re.compile(r"^\s*Find and fix a bug in\s"),                              # placeholder prompt
                re.compile(r"^\s*gpt-[\d.]+\s+\w+\s+.*%\s+left", re.IGNORECASE),       # status bar
                re.compile(r"^\s*model:\s+gpt-", re.IGNORECASE),                        # model selector
                re.compile(r"^\s*directory:\s+/", re.IGNORECASE),                        # directory bar
                re.compile(r"^\s*Tip:\s", re.IGNORECASE),                               # tip lines
                # Generic TUI chrome
                re.compile(r"^\s*(?:tab|ctrl\+\w|esc|enter|shift\+)\s", re.IGNORECASE),
                re.compile(r"^\s*●?\s*Tip\s", re.IGNORECASE),
                re.compile(r"^\s*\d+\.\d+\.\d+\s*$"),                                    # bare version
                re.compile(r"^\s*Ask anything", re.IGNORECASE),                          # placeholder
            ],
        )

    def supports_json_mode(self) -> bool:
        return True

    def create_process(self, command: str, cwd: str):
        from ..process import CodexSessionProcess

        return CodexSessionProcess(command, cwd)

    def json_command(self, prompt: str, cwd: str) -> list[str]:
        """Build non-interactive JSONL streaming command.

        Parse: for line in proc.stdout: event = json.loads(line)
        Detect text:   event["type"] == "item.updated" and event["item"]["type"] == "agent_message"
        Detect tool:   event["item"]["type"] == "command_execution"
        Detect done:   event["type"] == "turn.completed"
        Detect error:  event["type"] in ("error", "turn.failed")
        Exit code: 0 = success, 1 = error encountered
        """
        return [
            "codex", "exec", "--json", "--full-auto", "--skip-git-repo-check", prompt,
        ]

    def clean_output(self, text: str) -> str:
        """Codex-specific output cleaning.

        Handles ratatui TUI chrome, status bars, model info.
        """
        lines = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if any(pat.search(stripped) for pat in self.chrome_patterns):
                continue
            # Skip decorative lines (low alphanumeric ratio)
            alnum = sum(1 for c in stripped if c.isalnum() or c in ' .,;:!?\'"-()[]{}')
            if len(stripped) > 3 and alnum / len(stripped) < 0.3:
                continue
            lines.append(stripped)
        return "\n".join(lines)


# Register
_adapter = CodexAdapter()
register(_adapter)
