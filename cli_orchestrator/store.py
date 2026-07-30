import json
import os
import signal
import glob
from .models import SessionInfo
from .io_utils import atomic_write_json, atomic_write_text
from .logger import logger

DEFAULT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "sessions")


# Tokens that identify a process as one of the CLIs CodeCLI manages. Used to avoid
# terminating an unrelated process when a stored PID has been recycled by the OS.
# Deliberately only tool-specific names: generic tokens like "bash" or "agent" match
# almost any shell / ssh-agent / gpg-agent on the host and would make the guard useless.
# Trade-off: a stored `/bash` session PID therefore cannot be verified and is left alone.
DEFAULT_STORED_PID_TOKENS = ("codex", "claude", "opencode", "cursor")


def _read_process_cmdline(pid: int) -> str | None:
    """Read a process command line via ``/proc``.

    Returns the command line, ``""`` when the process is gone, or ``None`` when the
    command line cannot be determined at all (e.g. no ``/proc`` on this platform) --
    the caller must distinguish "not a managed CLI" from "cannot verify".
    """
    if not os.path.isdir("/proc"):
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        return raw.strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        return None


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def terminate_stored_pid(pid: int, expected_tokens: set[str] | None = None) -> None:
    """Try to terminate a process by PID (e.g. from last run). No-op if process already gone.

    The stored PID may have been recycled by the OS for an unrelated process. To avoid
    killing the wrong process we only signal the PID when its current command line still
    looks like a managed CLI (one of ``expected_tokens``).

    Identity verification currently relies on ``/proc`` and is therefore Linux-only. On
    platforms without ``/proc`` the identity cannot be established, and this fails closed
    (does not signal) -- leaving a stale process behind is preferable to killing an
    unrelated one that inherited the recycled PID.
    """
    if not pid or pid <= 0:
        return
    tokens = (
        expected_tokens
        if expected_tokens is not None
        else set(DEFAULT_STORED_PID_TOKENS)
    )
    if tokens:
        cmdline = _read_process_cmdline(pid)
        if cmdline is None:
            # 无法核实身份。只有进程确实还活着时才值得提醒运维，否则静默跳过。
            if _pid_is_alive(pid):
                logger.warning(
                    "skip terminate pid=%s: cannot verify process identity on this "
                    "platform (/proc unavailable); terminate it manually if stale",
                    pid,
                )
            return
        if not any(token.lower() in cmdline.lower() for token in tokens):
            logger.debug(
                "skip terminate pid=%s: cmdline does not match expected tokens", pid
            )
            return
    try:
        os.kill(pid, signal.SIGTERM)
        logger.info("terminated stored process pid=%s", pid)
    except ProcessLookupError:
        logger.debug("stored pid=%s already gone", pid)
    except PermissionError:
        logger.warning("no permission to terminate pid=%s", pid)
    except OSError as e:
        logger.debug("terminate pid=%s: %s", pid, e)


class SessionStore:
    def __init__(self, base_dir: str = DEFAULT_DIR, boot_ts: str = ""):
        self.base_dir = base_dir
        self.boot_ts = boot_ts  # e.g. "0311-0905"
        os.makedirs(self.base_dir, exist_ok=True)

    def _path(self, sid: int) -> str:
        return os.path.join(self.base_dir, f"session_{self.boot_ts}_{sid}.json")

    def path_for_session(self, sid: int) -> str:
        """Public path accessor for the current boot session file."""
        return self._path(sid)

    def _tui_snapshot_path(self, sid: int) -> str:
        """Path to per-session TUI history snapshot (sessions dir). Cleared on session stop/cleanup."""
        return os.path.join(self.base_dir, f"session_{self.boot_ts}_{sid}_tui.txt")

    def load_tui_snapshot(self, sid: int) -> str:
        """Load last TUI snapshot for session; empty string if missing."""
        try:
            p = self._tui_snapshot_path(sid)
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    return f.read()
        except OSError as e:
            logger.debug("load_tui_snapshot sid=%s: %s", sid, e)
        return ""

    def save_tui_snapshot(self, sid: int, content: str) -> None:
        """Persist TUI snapshot for session (used by watch to detect real updates)."""
        try:
            p = self._tui_snapshot_path(sid)
            atomic_write_text(p, content, encoding="utf-8")
        except OSError as e:
            logger.warning("save_tui_snapshot sid=%s: %s", sid, e)

    def delete_tui_snapshot(self, sid: int) -> None:
        """Remove TUI snapshot file when session is stopped or cleaned."""
        try:
            p = self._tui_snapshot_path(sid)
            if os.path.exists(p):
                os.remove(p)
                logger.debug("deleted tui snapshot: %s", p)
        except OSError as e:
            logger.debug("delete_tui_snapshot sid=%s: %s", sid, e)

    def save(self, info: SessionInfo):
        try:
            atomic_write_json(
                self._path(info.id), info.to_dict(), ensure_ascii=False, indent=2
            )
            logger.debug("saved session %s_%d", self.boot_ts, info.id)
        except OSError as e:
            logger.warning("session store save failed (id=%s): %s", info.id, e)

    def load(self, sid: int) -> SessionInfo | None:
        p = self._path(sid)
        if not os.path.exists(p):
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                return SessionInfo.from_dict(json.load(f))
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
            logger.warning("session store load failed (sid=%s): %s", sid, e)
            return None

    def load_all(self) -> list[SessionInfo]:
        """Load all session files across all boot timestamps."""
        results = []
        for path in glob.glob(os.path.join(self.base_dir, "session_*.json")):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    info = SessionInfo.from_dict(json.load(f))
                    info._file_path = path  # attach source path for targeted cleanup
                    results.append(info)
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                logger.warning("skipped bad session file: %s", path)
        return results

    def delete(self, sid: int):
        """Delete session file — only delete for current boot_ts."""
        try:
            p = self._path(sid)
            if os.path.exists(p):
                os.remove(p)
        except OSError as e:
            logger.warning("session store delete failed (sid=%s): %s", sid, e)

    def delete_file(self, path: str):
        """Delete a specific session file by path; also remove its TUI snapshot if present."""
        try:
            if os.path.exists(path):
                os.remove(path)
            # Remove associated TUI snapshot (session_*_<sid>.json -> session_*_<sid>_tui.txt)
            if path.endswith(".json"):
                tui_path = path[:-5] + "_tui.txt"
                if os.path.exists(tui_path):
                    os.remove(tui_path)
                    logger.debug("deleted tui snapshot: %s", tui_path)
        except OSError as e:
            logger.warning("session store delete file %s: %s", path, e)
