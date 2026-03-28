import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

# --- ANSI stripping ---

# Cursor right ESC[nC → replace with space
_CURSOR_RIGHT_RE = re.compile(r"\x1b\[(\d+)C")

# All other ANSI/terminal escape sequences → delete
_ANSI_RE = re.compile(r"""
    \x1b
    (?:
        \[ [?]? [\d;]* [A-Za-z]       # CSI sequences
      | \] .*? (?:\x07|\x1b\\)        # OSC sequences
      | [()][AB012]                    # Character set
      | [\x20-\x2f][\x30-\x7e]        # 2-byte
      | .                              # Other single-char
    )
""", re.VERBOSE)

# Orphaned CSI fragments: when ESC was in previous read chunk,
# we get bare "38;2;238;238;238m" or "0m" or "4H" or "14;12H" etc.
# Match: whitespace-bounded token of digits[;digits]*[CSI-terminator-letter]
_ORPHAN_CSI_RE = re.compile(r"(?:^|\s)\d+(?:;\d+)*[HJKmABCDfG](?=\s|$)")

# Box drawing characters → remove
_BOX_RE = re.compile(r"[╭╮╰╯│─┌┐└┘├┤┬┴┼═║╔╗╚╝╠╣╦╩╬▶▷►▹›❯·•━┃╸╺╻╹]+")

# Block elements (full/half/quadrant) + braille spinners + circled indicators
_BLOCK_RE = re.compile(r"[▀▁▂▃▄▅▆▇█▉▊▋▌▍▎▏░▒▓▐▕▖▗▘▙▚▛▜▝▞▟⬝⬛⬜▣▢■□🬀-🬻]+")
_SPINNER_RE = re.compile(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◑◒◓⣾⣽⣻⢿⡿⣟⣯⣷⠿⠾⠽⠻⣀⣄⣆⣇⡇⡏⡟⡿⢀⢁⢃⢇⢏⢟⢿⣿]+")

# Repeated progress dots/dashes/blocks (e.g. "....." or "-----" or "▀▀▀▀▀")
_PROGRESS_LINE_RE = re.compile(r"^[\s.·…\-=─━▀▁▂▃▄▅▆▇█▉▊▋▌▍▎▏░▒▓▐▕]+$")

# TUI chrome lines to strip (keybind hints, tips, version stamps, path-only bars)
_TUI_CHROME_PATTERNS = [
    re.compile(r"^\s*(?:tab|ctrl\+\w|esc|enter|shift\+)\s", re.IGNORECASE),  # keybind hints
    re.compile(r"^\s*●?\s*Tip\s", re.IGNORECASE),                            # tip lines
    re.compile(r"^\s*\d+\.\d+\.\d+\s*$"),                                    # bare version number
    re.compile(r"^[\s/\w.\-:]+\s+\d+\.\d+\.\d+\s*$"),                       # "path  version"
    re.compile(r"^\s*(?:tab\s+agents|ctrl\+p\s+commands|esc\s+interrupt)"),   # opencode footer
    re.compile(r"^\s*Ask anything"),                                          # placeholder prompt
    # Claude Code TUI chrome
    re.compile(r"^\s*\?\s+for shortcuts"),                                    # "? for shortcuts"
    re.compile(r"^\s*\d+\s+tokens\s*$"),                                     # "0 tokens"
    re.compile(r"^\s*(?:current|latest):\s+\d+\.\d+"),                       # "current: 2.1.72 latest: 2.1.72"
    re.compile(r"^\s*No recent activity\s*$"),                                # "No recent activity"
    re.compile(r"^\s*Recent activity\s*$"),                                   # "Recent activity"
    re.compile(r"^\s*(?:Opus|Sonnet|Haiku)\s+\d"),                           # "Opus 4.6 Claude Max ..."
    re.compile(r"^\s*medium\s+/effort\s*$"),                                 # "medium /effort"
    re.compile(r"^\s*\w+@\w+.*Organization\s*$"),                            # "user@email's Organization"
    re.compile(r"^\s*ctrl\+\w\s+to\s+edit\s+in\s+", re.IGNORECASE),         # "ctrl+g to edit in VS Code"
    re.compile(r"^\s*/[\w/.\-]+\s*$"),                                       # bare path line e.g. "/mnt/d/agent_work/codecli"
    # Codex TUI chrome
    re.compile(r"^\s*Find and fix a bug in\s"),                              # codex placeholder prompt
    re.compile(r"^\s*gpt-[\d.]+\s+\w+\s+.*%\s+left", re.IGNORECASE),       # "gpt-5.4 high 100% left /path"
    re.compile(r"^\s*model:\s+gpt-", re.IGNORECASE),                        # "model: gpt-5.4 high /model to change"
    re.compile(r"^\s*directory:\s+/", re.IGNORECASE),                        # "directory: /mnt/..."
    re.compile(r"^\s*Tip:\s", re.IGNORECASE),                               # "Tip: New 2x rate limits..."
]


def strip_ansi(text: str) -> str:
    """Remove ANSI escapes, box drawing, convert cursor moves to spaces."""
    # Cursor right → spaces
    text = _CURSOR_RIGHT_RE.sub(lambda m: " " * int(m.group(1)), text)
    # Strip remaining escapes
    text = _ANSI_RE.sub("", text)
    # Strip orphaned CSI fragments (from split reads): "38;2;238;238;238m", "0m", "4H", "14;12H", etc.
    text = _ORPHAN_CSI_RE.sub("", text)
    # Strip box drawing, block elements, and spinners
    text = _BOX_RE.sub("", text)
    text = _BLOCK_RE.sub("", text)
    text = _SPINNER_RE.sub("", text)
    # Collapse spaces, drop empty/progress-only lines
    lines = []
    for line in text.splitlines():
        line = re.sub(r"  +", " ", line).strip()
        if line and not _PROGRESS_LINE_RE.match(line):
            lines.append(line)
    return "\n".join(lines)


def clean_tui_screen(text: str) -> str:
    """Clean pyte screen output: strip TUI chrome, keep meaningful content only.

    Used for notifications and previews of TUI apps like opencode/cursor/codex.
    """
    # First do standard ANSI/box stripping
    text = strip_ansi(text)
    # Then remove TUI chrome lines
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Skip lines matching TUI chrome patterns
        if any(pat.search(stripped) for pat in _TUI_CHROME_PATTERNS):
            continue
        # Skip lines that are mostly non-alphanumeric (decorative)
        alnum = sum(1 for c in stripped if c.isalnum() or c in ' .,;:!?\'"-()[]{}')
        if len(stripped) > 3 and alnum / len(stripped) < 0.3:
            continue
        lines.append(stripped)
    return "\n".join(lines)


class State(str, Enum):
    """Legacy single-layer state; prefer SessionState + TurnState for API."""
    STARTING = "starting"
    RUNNING = "running"
    NEED_CONFIRMATION = "need_confirmation"
    WAITING_INPUT = "waiting_input"
    IDLE = "idle"
    COMPLETED = "completed"
    ERROR = "error"
    STOPPED = "stopped"
    UNKNOWN = "unknown"


# --- P1-1: 拆分状态机 SessionState + TurnState ---

class SessionState(str, Enum):
    """Session lifecycle: created -> ready <-> busy -> stopped/error."""
    CREATED = "created"
    READY = "ready"
    BUSY = "busy"
    STOPPED = "stopped"
    ERROR = "error"


class TurnState(str, Enum):
    """Per-turn execution state."""
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_INPUT = "awaiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def state_to_session_state(state: State | str) -> SessionState:
    """Map legacy State to SessionState for API."""
    s = state.value if isinstance(state, State) else state
    if s in ("stopped",):
        return SessionState.STOPPED
    if s in ("error",):
        return SessionState.ERROR
    if s in ("starting", "running", "need_confirmation", "waiting_input"):
        return SessionState.BUSY
    if s in ("idle", "completed", "unknown"):
        return SessionState.READY
    return SessionState.READY


def state_to_turn_state(state: State | str) -> TurnState:
    """Map legacy State to TurnState for API."""
    s = state.value if isinstance(state, State) else state
    if s == "need_confirmation":
        return TurnState.AWAITING_APPROVAL
    if s == "waiting_input":
        return TurnState.AWAITING_INPUT
    if s == "running" or s == "starting":
        return TurnState.RUNNING
    if s == "completed":
        return TurnState.COMPLETED
    if s == "error":
        return TurnState.FAILED
    if s == "stopped":
        return TurnState.CANCELLED
    if s == "idle":
        return TurnState.COMPLETED
    return TurnState.QUEUED


@dataclass
class SessionInfo:
    id: int
    command: str
    cwd: str
    tool: Optional[str] = None
    external_session_id: Optional[str] = None
    status: str = State.STARTING
    subtype: Optional[str] = None
    display_text: str = ""
    created_at: str = ""
    last_active_at: str = ""
    last_user_input: str = ""
    last_output_preview: str = ""
    log_path: str = ""
    process_id: Optional[int] = None
    output_mode: str = "result"
    output_mode_explicit: bool = False
    _file_path: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "command": self.command,
            "cwd": self.cwd,
            "tool": self.tool,
            "external_session_id": self.external_session_id,
            "status": self.status.value if isinstance(self.status, State) else self.status,
            "subtype": self.subtype,
            "display_text": self.display_text,
            "created_at": self.created_at,
            "last_active_at": self.last_active_at,
            "last_user_input": self.last_user_input,
            "last_output_preview": self.last_output_preview,
            "log_path": self.log_path,
            "process_id": self.process_id,
            "output_mode": self.output_mode,
            "output_mode_explicit": self.output_mode_explicit,
        }

    @staticmethod
    def from_dict(d: dict) -> "SessionInfo":
        return SessionInfo(**{k: v for k, v in d.items() if k in SessionInfo.__dataclass_fields__})
