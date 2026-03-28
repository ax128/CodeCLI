import re
import time
from .models import State

# ---- Generic fallback patterns ----
_GENERIC = {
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
        r"(?:^|\s)error[:!]\s",           # "error: ..." or "error! ..."
        r"(?:^|\s)fatal\s+error",
        r"\btraceback\s*\(",              # Python traceback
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

# ---- Pattern cache ----
_cache: dict[str, dict[State, list[re.Pattern]]] = {}


def _get_patterns(tool: str | None, adapter_patterns: dict | None) -> dict[State, list[re.Pattern]]:
    """Build and cache compiled patterns for a tool."""
    key = tool or "__generic__"
    if key in _cache:
        return _cache[key]

    # Start from generic
    merged: dict[str, list[str]] = {k: list(v) for k, v in _GENERIC.items()}

    # Overlay tool-specific patterns
    if adapter_patterns:
        for state_key, pats in adapter_patterns.items():
            if state_key in merged:
                merged[state_key] = pats + merged[state_key]  # tool patterns first
            else:
                merged[state_key] = pats

    compiled = {}
    for state_key, pats in merged.items():
        state = _STATE_MAP.get(state_key)
        if state and pats:
            compiled[state] = [re.compile(p, re.IGNORECASE) for p in pats]

    _cache[key] = compiled
    return compiled


# ---- Detection priority order ----
# IMPORTANT: COMPLETED and WAITING_INPUT must be checked before RUNNING,
# because TUI screens retain "Running/Reading/Writing" history lines
# that would mask the real prompt/completion state at the bottom.
_CHECK_ORDER = (
    State.ERROR,
    State.NEED_CONFIRMATION,
    State.COMPLETED,
    State.WAITING_INPUT,
    State.RUNNING,
)


def detect(text: str, alive: bool, last_output_time: float,
           tool: str | None = None, adapter_patterns: dict | None = None) -> dict:
    """Detect CLI state from recent output.

    Args:
        text: buffered output text
        alive: whether the process is alive
        last_output_time: timestamp of last output
        tool: tool name (e.g. "claude", "codex")
        adapter_patterns: tool-specific patterns dict from adapter config
    """
    if not alive:
        return _result(State.STOPPED)

    elapsed = time.time() - last_output_time if last_output_time else 999

    if not text.strip():
        return _result(State.RUNNING if elapsed < 2 else State.IDLE)

    # Keyword matching on last few lines
    last_lines = "\n".join(text[-500:].strip().splitlines()[-5:])
    patterns = _get_patterns(tool, adapter_patterns)

    if tool == "cursor":
        completed_patterns = patterns.get(State.COMPLETED, [])
        for pat in completed_patterns:
            if pat.search(last_lines) and "follow-up" in pat.pattern.lower():
                return _result(State.COMPLETED)

    for state in _CHECK_ORDER:
        if state in patterns:
            for pat in patterns[state]:
                if pat.search(last_lines):
                    return _result(state)

    # Time-based fallback
    return _result(State.RUNNING if elapsed < 2 else State.IDLE)


def _result(state: State) -> dict:
    return {
        "state": state.value,
        "subtype": _SUBTYPES.get(state),
        "display_text": _DISPLAY.get(state, ""),
    }
