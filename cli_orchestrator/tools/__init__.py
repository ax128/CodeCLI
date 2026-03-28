"""
Per-tool adapter modules for CLI orchestrator.

Each tool module defines a ToolAdapter subclass with tool-specific:
- Command config (launch command, args, TUI settings)
- Output processing: process_output() — clean raw screen, detect content changes
- State detection: detect_state() — determine current CLI state
- Input handling: send_message() — tool-specific send logic
- Notification formatting
"""

import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from ..models import State, clean_tui_screen
from ..protocol import ProviderCapability


# ---- Generic fallback patterns (shared) ----

GENERIC_PATTERNS: dict[str, list[str]] = {
    "need_confirmation": [
        r"\(y/n\)", r"\[y/n\]", r"\[yes/no\]",
        r"yes/no", r"continue\?", r"proceed\?",
        r"are you sure", r"\(yes, no\)",
        r"Do you trust", r"Trust this",
        r"Press enter to (?:select|continue)",
        r"Enter to select",
    ],
    "completed": [
        r"\bdone\b", r"\bcompleted\b", r"\bfinished\b",
        r"all set", r"waiting for your next",
        r"what would you like",
    ],
    "error": [
        r"(?:^|\s)error[:!]\s",
        r"(?:^|\s)fatal\s+error",
        r"\btraceback\s*\(",
        r"\bunhandled\s+exception\b",
        r"permission denied",
        r"command not found",
        r"segmentation fault",
    ],
    "waiting_input": [
        r"enter input", r"please provide", r"input:",
        r">>>\s*$", r"\.\.\.\s*$",
    ],
    "running": [],
}

_STATE_MAP = {
    "need_confirmation": State.NEED_CONFIRMATION,
    "completed": State.COMPLETED,
    "error": State.ERROR,
    "waiting_input": State.WAITING_INPUT,
    "running": State.RUNNING,
}

_CHECK_ORDER = (
    State.ERROR,
    State.NEED_CONFIRMATION,
    State.COMPLETED,
    State.WAITING_INPUT,
    State.RUNNING,
)

_SUBTYPES = {
    State.NEED_CONFIRMATION: "yes_no",
    State.COMPLETED: "task_done",
    State.ERROR: "error",
    State.WAITING_INPUT: "prompt",
    State.RUNNING: "processing",
}

_DISPLAY = {
    State.STARTING:          "CLI is starting",
    State.RUNNING:           "CLI is processing",
    State.NEED_CONFIRMATION: "CLI is waiting for confirmation",
    State.WAITING_INPUT:     "CLI is waiting for user input",
    State.IDLE:              "CLI is idle, ready for next instruction",
    State.COMPLETED:         "CLI has completed the current task",
    State.ERROR:             "CLI encountered an error",
    State.STOPPED:           "CLI process has stopped",
    State.UNKNOWN:           "CLI state is unknown",
}


def _build_compiled_patterns(tool_patterns: dict[str, list[str]]) -> dict[State, list[re.Pattern]]:
    """Merge tool-specific patterns with generic, compile and return."""
    merged: dict[str, list[str]] = {k: list(v) for k, v in GENERIC_PATTERNS.items()}
    for state_key, pats in tool_patterns.items():
        if state_key in merged:
            merged[state_key] = pats + merged[state_key]  # tool patterns first
        else:
            merged[state_key] = pats
    compiled = {}
    for state_key, pats in merged.items():
        state = _STATE_MAP.get(state_key)
        if state and pats:
            compiled[state] = [re.compile(p, re.IGNORECASE) for p in pats]
    return compiled


def _make_result(state: State) -> dict:
    return {
        "state": state.value,
        "subtype": _SUBTYPES.get(state),
        "display_text": _DISPLAY.get(state, ""),
    }


@dataclass
class ToolAdapter:
    """Base adapter — every CLI tool can override any method below."""

    name: str
    command: str
    args: list[str] = field(default_factory=list)
    tui: bool = True
    clear_keys: list[str] = field(default_factory=list)
    submit_delay: float = 0.15
    prompt_re: str = r"[>❯]\s*$"

    # State detection patterns (tool-specific, prepended to generic)
    patterns: dict[str, list[str]] = field(default_factory=dict)

    # TUI chrome patterns to strip (tool-specific)
    chrome_patterns: list[re.Pattern] = field(default_factory=list)

    # 中断当前任务的按键序列（TUI 模式下使用，JSON 模式用 proc.terminate）
    # 每个元素是 KEYS 字典中的 key name，按顺序发送
    # 例: ["esc", "esc"] 表示连按两次 ESC
    interrupt_keys: list[str] = field(default_factory=lambda: ["ctrl+c"])

    # P1-2: Explicit provider capability for routing and risk control
    capability: Optional[ProviderCapability] = field(default_factory=ProviderCapability, repr=False)

    # Compiled patterns (built lazily)
    _compiled: dict | None = field(default=None, repr=False)

    # ---- Output processing ----

    def process_output(self, raw_screen: str, prev_cleaned: str) -> tuple[str, bool]:
        """Clean raw pyte screen output, return (cleaned, content_changed).

        Args:
            raw_screen: raw pyte screen text (for TUI) or raw buffer (for non-TUI)
            prev_cleaned: previous cleaned text for change detection

        Returns:
            (cleaned_text, content_changed) — content_changed controls whether
            last_output_time should be updated (prevents TUI redraw noise).
        """
        cleaned = clean_tui_screen(raw_screen)
        cleaned = self._filter_chrome(cleaned)
        changed = (cleaned != prev_cleaned)
        return cleaned, changed

    def _filter_chrome(self, text: str) -> str:
        """Remove tool-specific chrome lines + low-alphanumeric decorative lines."""
        if not self.chrome_patterns:
            return text
        lines = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if any(pat.search(stripped) for pat in self.chrome_patterns):
                continue
            alnum = sum(1 for c in stripped if c.isalnum() or c in ' .,;:!?\'"-()[]{}')
            if len(stripped) > 3 and alnum / len(stripped) < 0.3:
                continue
            lines.append(stripped)
        return "\n".join(lines)

    # ---- State detection ----

    def detect_state(self, cleaned_text: str, alive: bool, last_output_time: float) -> dict:
        """Detect CLI state from cleaned output text.

        Override for tool-specific detection logic.
        Default: pattern matching on last 5 lines + time-based fallback.
        """
        if not alive:
            return _make_result(State.STOPPED)

        elapsed = time.time() - last_output_time if last_output_time else 999

        if not cleaned_text.strip():
            return _make_result(State.RUNNING if elapsed < 2 else State.IDLE)

        last_lines = "\n".join(cleaned_text.strip().splitlines()[-5:])
        compiled = self._get_compiled()

        for state in _CHECK_ORDER:
            if state in compiled:
                for pat in compiled[state]:
                    if pat.search(last_lines):
                        return _make_result(state)

        return _make_result(State.RUNNING if elapsed < 2 else State.IDLE)

    def _get_compiled(self) -> dict[State, list[re.Pattern]]:
        if self._compiled is None:
            self._compiled = _build_compiled_patterns(self.patterns)
        return self._compiled

    # ---- Input handling ----

    def send_message(self, proc, text: str, state_text: str) -> None:
        """Send a text message to the CLI process.

        Handles pre-send hooks, input clearing, chunked TUI sending.
        Override for tool-specific send behavior.
        """
        if self.tui:
            self.pre_send_hook(proc, text, state_text)
            proc.clear_input(self.clear_keys)
            proc.send_tui(text, submit_delay=self.submit_delay)
        else:
            proc.sendline(text)

    def create_process(self, command: str, cwd: str) -> Any:
        """Create the process wrapper used by SessionManager.

        Most tools use the default interactive PTY process. Tools with a more
        reliable non-TUI automation path can override this.
        """
        from ..process import CLIProcess

        return CLIProcess(command, cwd)

    def pre_send_hook(self, proc, text: str, state_text: str) -> None:
        """Called before sending text. Override for tool-specific behavior."""
        pass

    # ---- Notification ----

    def format_notification(self, sid: int, state: str, preview: str) -> str:
        tool_label = self.name.capitalize()
        state_emoji = {
            "need_confirmation": "⚠️",
            "completed": "✅",
            "error": "❌",
            "stopped": "🛑",
            "idle": "💤",
        }.get(state, "ℹ️")
        return f"{state_emoji} [{tool_label} #{sid}] {state}\n{preview[:800]}"

    # ---- JSON mode ----

    def supports_json_mode(self) -> bool:
        return False

    def json_command(self, prompt: str, cwd: str) -> list[str]:
        raise NotImplementedError

    # ---- Legacy compat: clean_output (used by get_output) ----

    def clean_output(self, text: str) -> str:
        """Legacy: clean already-stripped text. Delegates to _filter_chrome."""
        return self._filter_chrome(text)


# Registry
_ADAPTERS: dict[str, ToolAdapter] = {}


def register(adapter: ToolAdapter):
    _ADAPTERS[adapter.name] = adapter


def get_tool_adapter(name: str) -> Optional[ToolAdapter]:
    return _ADAPTERS.get(name)


def list_tool_names() -> list[str]:
    return list(_ADAPTERS.keys())


def get_all_adapters() -> dict[str, ToolAdapter]:
    return dict(_ADAPTERS)


# Auto-register all tool modules on import
from . import claude, cursor, codex, opencode, bash  # noqa: E402, F401
