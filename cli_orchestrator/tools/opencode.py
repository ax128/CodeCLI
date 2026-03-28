"""
OpenCode adapter.

OpenCode is an open-source TUI AI coding tool built with Go + bubbletea.
- GitHub: https://github.com/opencode-ai/opencode (archived Sep 2025)
- Successor: https://github.com/sst/opencode (TypeScript rewrite)
- Docs: https://opencode.ai/docs/zh-cn/tui/

TUI Framework: bubbletea (Go) + lipgloss (styling) + bubblezone (mouse)
- Full terminal UI with alternate screen buffer (tea.WithAltScreen)
- Components: chatPage (editor + messages + sidebar), statusCmp, dialogs
- Header: "⌬ OpenCode <version>" with cwd
- Status bar: model, provider, token usage (with "⚠" at >80% context)
- Footer: keybind hints

Output Modes:
  opencode -p "prompt"              — non-interactive, plain text on stdout
  opencode -p "prompt" -f json      — non-interactive, JSON output (RECOMMENDED)
  opencode -p "prompt" -f json -q   — quiet (suppress spinner)

JSON output format:
  {"response": "the AI response text here"}

Non-interactive mode auto-approves all permissions.

Working/Activity states (visible in TUI chat viewport):
  "Thinking..."                    — default agent processing
  "Waiting for tool response..."   — tool called, awaiting result
  "Building tool call..."          — tool call being constructed
  "Generating..."                  — last message still streaming

Tool action strings (shown while tool call is being built):
  Agent → "Preparing prompt..."    bash → "Building command..."
  edit → "Preparing edit..."       fetch → "Writing fetch..."
  glob → "Finding files..."        grep → "Searching content..."
  ls → "Listing directory..."      sourcegraph → "Searching code..."
  view → "Reading file..."         write → "Preparing write..."
  patch → "Preparing patch..."     (unknown) → "Working..."

Tool display names:
  Agent→"Task"  bash→"Bash"  edit→"Edit"  fetch→"Fetch"  glob→"Glob"
  grep→"Grep"  ls→"List"  sourcegraph→"Sourcegraph"  view→"View"
  write→"Write"  patch→"Patch"

Permission dialog (TUI overlay):
  Title: "Permission Required"
  Buttons: "Allow (a)", "Allow for session (s)", "Deny (d)"
  Dialog size varies: bash/fetch=40%x30%, edit/write=80%x80%, default=70%x50%

Idle detection:
  Help text shows "press enter to send the message" when idle
  Editor shows ">" prompt with active textarea

Compaction (auto at 95% context):
  Centered overlay: "Summarizing" + progress stages

SQLite database at .opencode/opencode.db:
  sessions (id, title, message_count, prompt_tokens, completion_tokens, cost, ...)
  messages (id, session_id, role, parts JSON, model, finished_at, ...)
  files (id, session_id, path, content, version, ...)
  Message parts JSON types: reasoning, text, image_url, binary, tool_call, tool_result, finish

Shortcuts (Ctrl+X prefix):
  C=compress, D=details, E=editor, H=help, I=AGENTS.md, L=sessions,
  M=models, N=new, Q=quit, R=redo, S=share, T=themes, U=undo, X=export
"""

import re
import time

from ..protocol import ProviderCapability
from . import ToolAdapter, register

# Token usage suffix pattern: " 8,749 2% ($0.00)" at end of line
_TOKEN_USAGE_RE = re.compile(r"\s+\d[\d,]*\s+\d+%\s*\(\$[\d.]+\)\s*$")


class OpenCodeAdapter(ToolAdapter):
    def __init__(self):
        super().__init__(
            name="opencode",
            command="opencode",
            capability=ProviderCapability(
                allow_file_write=True,
                allow_command=True,
                allow_network=False,
                supports_resume=False,
                supports_tool_events=False,
                supports_usage=False,
                supports_json_mode=True,
            ),
            args=[],
            tui=False,
            clear_keys=[],          # bubbletea auto-clears; Ctrl+A/U would corrupt input
            submit_delay=0.2,       # bubbletea needs more time before Enter
            interrupt_keys=["esc"],  # OpenCode: ESC 中断当前 session（不退出应用）
            prompt_re=r"[>❯]\s*$",
            patterns={
                "need_confirmation": [
                    r"\(y/n\)",
                    r"\[Y/n\]",
                    r"Approve",
                    r"Apply changes",
                    r"Do you want to",
                    r"Confirm",
                    r"Permission Required",            # bubbletea dialog title
                    r"Allow \(a\)",                    # permission dialog button
                    r"Deny \(d\)",                     # permission dialog button
                ],
                "completed": [
                    r"Done",
                    r"Completed",
                    r"Finished",
                    r"Ready for",
                    r"What.*next",
                    r"Step finished:\s*stop",  # opencode run JSON step_finish reason=stop
                ],
                "error": [
                    r"(?:^|\s)Error[:!]",
                    r"Failed to (?:connect|load|start)",
                    r"API\s+(?:error|failed|timeout)",
                    r"connection\s+(?:refused|timeout)",
                    r"✖",                              # error icon in tool responses
                ],
                "waiting_input": [
                    r"Enter.*(?:message|prompt|query)",
                    r"[>❯]\s*$",
                    r"Type your",
                    r"press enter to send the message", # bubbletea help text = idle
                ],
                "running": [
                    r"Thinking\.\.\.",                 # default agent processing
                    r"Thinking:",                      # "Thinking: description of reasoning"
                    r"Generating\.\.\.",               # streaming response
                    r"Building tool call\.\.\.",        # tool construction
                    r"Waiting for tool response\.\.\.", # tool execution
                    r"Preparing prompt\.\.\.",          # Agent tool
                    r"Building command\.\.\.",          # bash tool
                    r"Preparing edit\.\.\.",            # edit tool
                    r"Finding files\.\.\.",             # glob tool
                    r"Searching content\.\.\.",         # grep tool
                    r"Reading file\.\.\.",              # view tool
                    r"Preparing write\.\.\.",           # write tool
                    r"Preparing patch\.\.\.",           # patch tool
                    r"Listing directory\.\.\.",         # ls tool
                    r"Searching code\.\.\.",            # sourcegraph tool
                    r"Writing fetch\.\.\.",             # fetch tool
                    r"Working\.\.\.",                   # unknown tool fallback
                    r"Summarizing",                    # auto-compaction
                    r"Initializing LSP\.\.\.",          # LSP startup
                    r"✱\s+\w+",                        # "✱ Glob", "✱ Read" tool call markers
                    r"→\s+\w+",                        # "→ Read README.md" tool execution
                ],
            },
            chrome_patterns=[
                # OpenCode bubbletea TUI chrome
                re.compile(r"^\s*⌬\s*OpenCode"),                                         # header icon
                re.compile(r"^\s*(?:tab\s+agents|ctrl\+p\s+commands|esc\s+interrupt)"),   # footer
                re.compile(r"^\s*Ask anything"),                                          # placeholder
                re.compile(r"^\s*press enter to send the message"),                       # help text
                re.compile(r"^\s*press esc to exit cancel"),                              # busy help text
                re.compile(r"^\s*(?:tab|ctrl\+\w|esc|enter|shift\+)\s", re.IGNORECASE),  # keybind hints
                re.compile(r"^\s*●?\s*Tip\s", re.IGNORECASE),                            # tip lines
                re.compile(r"^\s*\d+\.\d+\.\d+\s*$"),                                    # bare version
                re.compile(r"^[\s/\w.\-:]+\s+\d+\.\d+\.\d+\s*$"),                       # path + version
                re.compile(r"^\s*cwd:\s+/"),                                              # cwd display
                re.compile(r"^\s*https?://github\.com/"),                                 # repo link
                # Status bar: model/provider/token usage
                re.compile(r"^\s*Build\s+\S+", re.IGNORECASE),                           # "Build gpt-5.4", "Build GPT-5.4 agentop"
                re.compile(r"^\s*\d[\d,]*\s+\d+%\s*\(\$[\d.]+\)"),                      # "8,749 2% ($0.00)" token usage
                re.compile(r"^\s*\$[\d.]+\s*$"),                                         # bare cost "$0.00"
                re.compile(r"^\s*\d[\d,]*\s+tokens?\s", re.IGNORECASE),                  # "1234 tokens ..."
                re.compile(r"^\s*⚠\s*\d+%\s*context", re.IGNORECASE),                   # "⚠ 95% context"
                re.compile(r"^\s*# New session\s"),                                       # session marker
            ],
        )

    def supports_json_mode(self) -> bool:
        return True

    def create_process(self, command: str, cwd: str):
        from ..process import OpenCodeSessionProcess

        return OpenCodeSessionProcess(command, cwd)

    def json_command(self, prompt: str, cwd: str) -> list[str]:
        """Build non-interactive JSON command.

        Output: {"response": "the AI response text here"}
        All permissions auto-approved in non-interactive mode.
        Add -q to suppress spinner animation.
        """
        return [
            "opencode", "run", "--format", "json", prompt,
        ]

    def process_output(self, raw_screen: str, prev_cleaned: str) -> tuple[str, bool]:
        """OpenCode-specific: also strips inline token usage suffixes."""
        from ..models import clean_tui_screen
        cleaned = clean_tui_screen(raw_screen)
        cleaned = self._filter_chrome(cleaned)
        # Strip trailing token usage like " 8,749 2% ($0.00)" from content lines
        out_lines = []
        for line in cleaned.splitlines():
            line = _TOKEN_USAGE_RE.sub("", line).rstrip()
            if line:
                out_lines.append(line)
        cleaned = "\n".join(out_lines)
        changed = (cleaned != prev_cleaned)
        return cleaned, changed

    def detect_state(self, cleaned_text: str, alive: bool, last_output_time: float) -> dict:
        """OpenCode-specific state detection.

        OpenCode's bubbletea status bar refreshes frequently without content change,
        causing false idle detection. We scan more lines for running indicators
        and treat streaming response content as RUNNING.
        """
        from . import _make_result, State

        if not alive:
            return _make_result(State.STOPPED)

        elapsed = time.time() - last_output_time if last_output_time else 999

        if not cleaned_text.strip():
            return _make_result(State.RUNNING if elapsed < 2 else State.IDLE)

        lines = cleaned_text.strip().splitlines()
        # Check more lines (last 15) for running indicators — OpenCode mixes
        # tool markers with response text, so 5 lines is often too few
        check_text = "\n".join(lines[-15:])

        compiled = self._get_compiled()

        # Priority 1: ERROR, NEED_CONFIRMATION (check last 5 lines only)
        last_5 = "\n".join(lines[-5:])
        for state in (State.ERROR, State.NEED_CONFIRMATION):
            if state in compiled:
                for pat in compiled[state]:
                    if pat.search(last_5):
                        return _make_result(state)

        # Priority 2: COMPLETED, WAITING_INPUT (last 5 lines) — before RUNNING so
        # "Done" at end of buffer wins over "Thinking..." earlier in same output
        for state in (State.COMPLETED, State.WAITING_INPUT):
            if state in compiled:
                for pat in compiled[state]:
                    if pat.search(last_5):
                        return _make_result(state)

        # Priority 3: RUNNING — check broader window (last 15 lines)
        if State.RUNNING in compiled:
            for pat in compiled[State.RUNNING]:
                if pat.search(check_text):
                    return _make_result(State.RUNNING)

        # Fallback: if content changed recently, still running
        return _make_result(State.RUNNING if elapsed < 5 else State.IDLE)

    def clean_output(self, text: str) -> str:
        """OpenCode-specific output cleaning.

        bubbletea renders full-screen with header/footer/status bars.
        Must aggressively filter chrome to extract meaningful content.
        Also strips inline token usage suffixes like " 8,749 2% ($0.00)".
        """
        lines = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if any(pat.search(stripped) for pat in self.chrome_patterns):
                continue
            # Strip trailing token usage from content lines
            stripped = _TOKEN_USAGE_RE.sub("", stripped).rstrip()
            if not stripped:
                continue
            # Skip decorative lines (low alphanumeric ratio)
            alnum = sum(1 for c in stripped if c.isalnum() or c in ' .,;:!?\'"-()[]{}')
            if len(stripped) > 3 and alnum / len(stripped) < 0.3:
                continue
            lines.append(stripped)
        return "\n".join(lines)


# Register
_adapter = OpenCodeAdapter()
register(_adapter)
