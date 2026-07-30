import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from typing import Any, cast

import pexpect
import pyte
from .logger import logger

# Special key mappings → escape sequences
KEYS = {
    "enter": "\r",
    "tab": "\t",
    "shift+tab": "\x1b[Z",
    "escape": "\x1b",
    "esc": "\x1b",
    "backspace": "\x7f",
    "delete": "\x1b[3~",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "pageup": "\x1b[5~",
    "pagedown": "\x1b[6~",
    "ctrl+c": "\x03",
    "ctrl+d": "\x04",
    "ctrl+z": "\x1a",
    "ctrl+l": "\x0c",
    "ctrl+a": "\x01",
    "ctrl+e": "\x05",
    "ctrl+u": "\x15",
    "ctrl+k": "\x0b",
    "ctrl+w": "\x17",
    "space": " ",
    "f1": "\x1bOP",
    "f2": "\x1bOQ",
    "f3": "\x1bOR",
    "f4": "\x1bOS",
    "f5": "\x1b[15~",
}

ROWS, COLS = 40, 120

_OPENCODE_TOOL_STATUS = {
    "agent": "Preparing prompt...",
    "bash": "Building command...",
    "edit": "Preparing edit...",
    "fetch": "Writing fetch...",
    "glob": "Finding files...",
    "grep": "Searching content...",
    "ls": "Listing directory...",
    "patch": "Preparing patch...",
    "read": "Reading file...",
    "sourcegraph": "Searching code...",
    "view": "Reading file...",
    "write": "Preparing write...",
}

_CLAUDE_TOOL_STATUS = {
    "AskUserQuestion": "Waiting for user input...",
    "Bash": "Running command...",
    "CronCreate": "Scheduling task...",
    "CronDelete": "Removing scheduled task...",
    "CronList": "Listing scheduled tasks...",
    "Edit": "Preparing edit...",
    "EnterPlanMode": "Entering plan mode...",
    "EnterWorktree": "Entering worktree...",
    "ExitPlanMode": "Exiting plan mode...",
    "ExitWorktree": "Exiting worktree...",
    "Glob": "Finding files...",
    "Grep": "Searching content...",
    "NotebookEdit": "Preparing notebook edit...",
    "Read": "Reading file...",
    "Skill": "Loading skill...",
    "Task": "Preparing prompt...",
    "TaskOutput": "Collecting subagent output...",
    "TaskStop": "Stopping subagent...",
    "TodoWrite": "Updating plan...",
    "ToolSearch": "Searching tools...",
    "WebFetch": "Fetching web content...",
    "WebSearch": "Searching the web...",
    "Write": "Preparing write...",
}

_CODEX_ITEM_STATUS = {
    "collab_tool_call": "Calling collaborative agent...",
    "command_execution": "Running command...",
    "file_change": "Applying file changes...",
    "mcp_tool_call": "Using MCP tool...",
    "todo_list": "Updating plan...",
    "web_search": "Searching the web...",
}


def _command_exists(executable: str) -> bool:
    if os.path.isabs(executable):
        return os.path.exists(executable)
    return shutil.which(executable) is not None


def _json_object(text: str) -> dict[str, object]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _split_command_argv(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


# 在面向用户的工具调用摘要中脱敏常见密钥，避免把 token/API key 回显到消息渠道。
_SECRET_ENV_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)[A-Za-z0-9_]*)=(?:\"[^\"]*\"|\S+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+(?:\"[^\"]*\"|[^\s\"]+)")
_SECRET_FLAG_RE = re.compile(
    r"(?i)(--?[A-Za-z0-9_-]*(?:token|key|secret|password|passwd|credential|auth)[A-Za-z0-9_-]*\s+)(?:\"[^\"]*\"|\S+)"
)


def _redact_secret_text(text: str) -> str:
    """Redact common secret patterns from a command/tool summary string."""
    if not text:
        return text
    original = text
    text = _SECRET_ENV_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} <redacted>", text)
    text = _SECRET_FLAG_RE.sub(lambda m: f"{m.group(1)}<redacted>", text)
    if text != original:
        # 仅在确实发生脱敏时去掉包裹敏感参数的双引号，让摘要更干净，同时不污染正常命令的引号。
        text = text.replace('"', "")
    return text


def _summarize_command_for_log(command: str) -> str:
    return _summarize_argv_for_log(_split_command_argv(command))


def _summarize_argv_for_log(argv: list[str]) -> str:
    if not argv:
        return "executable=<empty> argc=0"
    executable = os.path.basename(argv[0]) or argv[0]
    return f"executable={executable} argc={max(len(argv) - 1, 0)}"


class CLIProcess:
    """CLI process wrapper with pyte virtual terminal."""

    def __init__(self, command: str, cwd: str):
        self.command = command
        self.cwd = cwd
        self.proc: pexpect.spawn | None = None
        # pyte virtual screen
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.Stream(self.screen)

    def start(self):
        logger.info(
            "spawn: %s (cwd=%s)", _summarize_command_for_log(self.command), self.cwd
        )
        self.proc = pexpect.spawn(
            self.command,
            cwd=self.cwd,
            encoding="utf-8",
            codec_errors="replace",
            timeout=None,
            env=cast(Any, os.environ),
        )
        self.proc.setwinsize(ROWS, COLS)

    def get_pid(self) -> int | None:
        """Return OS process ID for session store; None if not running."""
        if self.proc is None:
            return None
        return getattr(self.proc, "pid", None)

    @staticmethod
    def _coerce_output(data: str | bytes) -> str:
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return data

    def _feed_screen(self, text: str):
        if not text:
            return
        try:
            self.stream.feed(text)
        except Exception as e:
            logger.debug("pyte feed error (ignored): %s", e)

    def send(self, key: str):
        """Send a special key or raw text. Accepts key names like 'enter', 'ctrl+c', 'up'."""
        if not self.proc or not self.is_running():
            return
        seq = KEYS.get(key.lower())
        if seq:
            self.proc.send(seq)
            logger.debug("send key: %s", key)
        else:
            # Raw text fallback
            self.proc.send(key)
            logger.debug("send raw len=%d", len(key))

    def sendline(self, text: str):
        """Send a line of text (appends newline for normal CLI, \\r for TUI)."""
        if self.proc and self.is_running():
            self.proc.sendline(text)

    def clear_input(self, clear_keys: list[str] | None = None):
        """Clear the TUI input field using tool-specific key sequence.

        Args:
            clear_keys: list of key names from KEYS dict. Empty/None = skip clearing.
        """
        if not clear_keys or not self.proc or not self.is_running():
            return
        for key in clear_keys:
            seq = KEYS.get(key)
            if seq:
                self.proc.send(seq)
                time.sleep(0.05)
        logger.debug("clear_input: sent %s", clear_keys)

    def send_tui(self, text: str, submit: bool = True, submit_delay: float = 0.15):
        """Send text to a TUI app, then optionally submit with Enter.

        Sends text in small chunks with micro-delays for TUI input stability,
        especially important for multi-byte (CJK) characters.

        Args:
            submit_delay: seconds to wait between text and Enter key.
        """
        if not self.proc or not self.is_running():
            return
        # Send in chunks to avoid overwhelming the TUI input buffer
        chunk_size = 32
        for i in range(0, len(text), chunk_size):
            chunk = text[i : i + chunk_size]
            self.proc.send(chunk)
            if i + chunk_size < len(text):
                time.sleep(0.03)
        if submit:
            time.sleep(submit_delay)
            self.proc.send(KEYS["enter"])

    def read(self, timeout: float = 0.1) -> str:
        """Non-blocking read. Also feeds output into pyte screen."""
        if not self.proc:
            return ""
        try:
            data = self.proc.read_nonblocking(size=4096, timeout=timeout)
            text = self._coerce_output(data)
            self._feed_screen(text)
            return text
        except pexpect.TIMEOUT:
            return ""
        except pexpect.EOF:
            return ""
        except Exception as e:
            logger.warning("CLIProcess.read error: %s", e)
            return ""

    def get_screen(self) -> str:
        """Return current pyte virtual screen content as clean text."""
        try:
            lines = []
            for row in self.screen.display:
                line = row.rstrip()
                if line:
                    lines.append(line)
            return "\n".join(lines)
        except Exception as e:
            logger.debug("get_screen error (ignored): %s", e)
            return ""

    def get_session_id(self) -> str | None:
        return None

    def set_session_id(self, session_id: str | None) -> None:
        pass

    def is_running(self) -> bool:
        if not self.proc:
            return False
        return self.proc.isalive()

    def interrupt(self, keys: list[str] | None = None):
        """Interrupt current task. If keys provided, send key sequence (TUI-aware); else SIGINT."""
        if not self.proc or not self.is_running():
            return
        if keys:
            logger.info(
                "interrupt via keys %s: %s",
                keys,
                _summarize_command_for_log(self.command),
            )
            for key in keys:
                seq = KEYS.get(key.lower())
                if seq:
                    self.proc.send(seq)
                time.sleep(0.1)
        else:
            logger.info(
                "interrupt via SIGINT: %s", _summarize_command_for_log(self.command)
            )
            self.proc.kill(signal.SIGINT)

    def stop(self):
        if not self.proc:
            return
        logger.info("stop: %s", _summarize_command_for_log(self.command))
        if self.is_running():
            try:
                terminated = self.proc.terminate(force=False)
            except Exception as e:
                logger.warning(
                    "graceful stop failed for %s: %s",
                    _summarize_command_for_log(self.command),
                    e,
                )
                terminated = False
            if not terminated and self.is_running():
                try:
                    self.proc.terminate(force=True)
                except Exception as e:
                    logger.warning(
                        "force stop failed for %s: %s",
                        _summarize_command_for_log(self.command),
                        e,
                    )
        self.proc = None


class _BaseJsonSessionProcess:
    """Base class for JSON-mode session processes (Claude, Cursor, Codex, OpenCode).

    Provides shared infrastructure:
    - Per-turn output tracking (_turn_output) for precise delta delivery
    - Message queueing when CLI is busy (_pending_inputs)
    - Common lifecycle methods (start/stop/interrupt/send/read/...)
    """

    _executable_label: str = "CLI"  # Override in subclasses for error messages
    _TERMINATE_WAIT_TIMEOUT = 1.0

    def __init__(self, command: str, cwd: str, session_id: str | None = None):
        self.command = command
        self.cwd = cwd
        self._session_id = session_id
        self._alive = False
        self._lock = threading.Lock()
        self._request_proc: subprocess.Popen[str] | None = None
        self._output_queue: queue.Queue[str] = queue.Queue()
        self._screen_text = ""
        # Per-turn output: reset at each _run_prompt, holds only current turn's output
        self._turn_output = ""
        # Message queue: keep all pending messages instead of overwriting the latest one.
        self._pending_inputs: deque[str] = deque()
        self._pending_input: str | None = None
        self._prompt_running = False
        self._interrupted_procs: set[int] = set()  # track interrupted proc ids

    def start(self):
        argv = self._base_argv()
        executable = argv[0] if argv else self.command
        if not _command_exists(executable):
            raise FileNotFoundError(
                f"{self._executable_label} executable not found: {executable}"
            )
        self._alive = True

    def _base_argv(self) -> list[str]:
        return _split_command_argv(self.command)

    def _push_pending_input(self, text: str) -> int:
        pending_inputs = self._pending_inputs
        pending_inputs.append(text)
        self._pending_input = pending_inputs[-1]
        return len(pending_inputs)

    def _pop_pending_input(self) -> str | None:
        pending_inputs = self._pending_inputs
        if not pending_inputs:
            self._pending_input = None
            return None
        text = pending_inputs.popleft()
        self._pending_input = pending_inputs[-1] if pending_inputs else None
        return text

    def _clear_pending_inputs(self) -> None:
        self._pending_inputs.clear()
        self._pending_input = None

    def _emit(self, text: str, *, include_turn_output: bool = True):
        if not text:
            return
        self._output_queue.put(text)
        if include_turn_output:
            # 同时追加到 per-turn buffer，供 manager 精准提取本轮回复
            with self._lock:
                self._turn_output += text

    def _append_screen(self, text: str):
        if not text:
            return
        self._screen_text = (self._screen_text + text)[-4000:]

    def get_turn_output(self) -> str:
        """Return output produced during the current/last turn only."""
        with self._lock:
            return self._turn_output

    def _reset_turn(self) -> None:
        """Reset per-turn state at the beginning of a new prompt."""
        with self._lock:
            self._turn_output = ""

    def send(self, key: str):
        lowered = key.lower()
        if lowered in {"ctrl+c", "esc", "escape"}:
            self.interrupt()

    def sendline(self, text: str):
        self.send_tui(text)

    def clear_input(self, clear_keys: list[str] | None = None):
        return None

    def send_tui(self, text: str, submit: bool = True, submit_delay: float = 0.15):
        if not self._alive:
            return
        queued_notice = ""
        with self._lock:
            busy = self._prompt_running or (
                self._request_proc and self._request_proc.poll() is None
            )
            if busy:
                queued_count = self._push_pending_input(text)
                queued_notice = (
                    f"(queued: {queued_count} pending, will send after current turn)\n"
                )
            else:
                self._prompt_running = True
        if queued_notice:
            self._emit(queued_notice, include_turn_output=False)
            return
        self._start_prompt_thread(text)

    def _start_prompt_thread(self, text: str) -> None:
        thread = threading.Thread(
            target=self._run_prompt_and_drain, args=(text,), daemon=True
        )
        thread.start()

    def _run_prompt_and_drain(self, text: str) -> None:
        """Run prompt, then drain any pending input queued during execution."""
        current = text
        try:
            while self._alive:
                try:
                    self._run_prompt(current)
                except Exception as e:
                    logger.exception("%s prompt failed: %s", self._executable_label, e)
                    with self._lock:
                        proc = self._request_proc
                        self._request_proc = None
                    if proc and proc.poll() is None:
                        self._terminate_request_proc(
                            proc, reason=f"{self._executable_label} prompt failure"
                        )
                    self._emit(f"Error: {self._executable_label} run failed: {e}\n")
                with self._lock:
                    next_input = self._pop_pending_input()
                    if next_input is None:
                        self._prompt_running = False
                        return
                    current = next_input
                logger.info("draining pending input len=%d", len(current))
        finally:
            with self._lock:
                self._prompt_running = False

    def _run_prompt(self, prompt: str) -> None:
        """Subclasses must implement: execute one prompt, emit output via _emit()."""
        raise NotImplementedError

    def _build_run_argv(self, prompt: str) -> list[str]:
        """Subclasses must implement: build subprocess argv for a prompt."""
        raise NotImplementedError

    def _format_event(self, line: str) -> str:
        """Subclasses must implement: parse one stdout line into human-readable text."""
        raise NotImplementedError

    def read(self, timeout: float = 0.1) -> str:
        if not self._alive:
            return ""
        try:
            first = self._output_queue.get(timeout=timeout)
        except queue.Empty:
            return ""
        chunks = [first]
        while True:
            try:
                chunks.append(self._output_queue.get_nowait())
            except queue.Empty:
                break
        text = "".join(chunks)
        self._append_screen(text)
        return text

    def get_screen(self) -> str:
        return self._screen_text

    def get_pid(self) -> int | None:
        with self._lock:
            proc = self._request_proc
        if proc is not None and proc.poll() is None:
            return getattr(proc, "pid", None)
        return None

    @staticmethod
    def _wait_request_proc(
        proc: subprocess.Popen[str], timeout: float | None = None
    ) -> int | None:
        try:
            if timeout is None:
                return proc.wait()
            return proc.wait(timeout=timeout)
        except TypeError:
            return proc.wait()
        except subprocess.TimeoutExpired:
            return None

    def _spawn_request_proc(
        self,
        argv: list[str],
        *,
        launch_error_prefix: str,
    ) -> subprocess.Popen[str] | None:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=self.cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=cast(Any, os.environ.copy()),
            )
        except OSError as e:
            self._emit(f"Error: {launch_error_prefix}: {e}\n")
            return None

        with self._lock:
            if not self._alive:
                self._terminate_request_proc(
                    proc, reason=f"discard {self._executable_label} request"
                )
                return None
            self._request_proc = proc
        return proc

    @classmethod
    def _terminate_request_proc(
        cls, proc: subprocess.Popen[str], *, reason: str
    ) -> None:
        if proc.poll() is not None:
            cls._wait_request_proc(proc, timeout=0)
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except OSError as e:
            logger.warning("%s terminate failed: %s", reason, e)
            return
        if (
            cls._wait_request_proc(proc, timeout=cls._TERMINATE_WAIT_TIMEOUT)
            is not None
        ):
            return
        kill = getattr(proc, "kill", None)
        if not callable(kill):
            logger.warning("%s did not exit after terminate and has no kill()", reason)
            return
        logger.warning(
            "%s did not exit after %.1fs; killing", reason, cls._TERMINATE_WAIT_TIMEOUT
        )
        try:
            kill()
        except OSError as e:
            logger.warning("%s kill failed: %s", reason, e)
            return
        cls._wait_request_proc(proc, timeout=cls._TERMINATE_WAIT_TIMEOUT)

    def _finalize_request_proc(
        self,
        proc: subprocess.Popen[str],
        *,
        exit_error_prefix: str,
    ) -> None:
        return_code = proc.wait()
        interrupted = id(proc) in self._interrupted_procs
        self._interrupted_procs.discard(id(proc))
        with self._lock:
            if self._request_proc is proc:
                self._request_proc = None
        if return_code != 0 and self._alive and not interrupted:
            self._emit(f"Error: {exit_error_prefix} {return_code}\n")

    def is_running(self) -> bool:
        return self._alive

    def interrupt(self):
        with self._lock:
            proc = self._request_proc
        if proc and proc.poll() is None:
            logger.info(
                "interrupt %s: %s",
                self._executable_label,
                _summarize_command_for_log(self.command),
            )
            self._interrupted_procs.add(id(proc))
            self._terminate_request_proc(
                proc, reason=f"interrupt {self._executable_label}"
            )
            self._emit(f"Interrupted current {self._executable_label} run\n")

    def stop(self):
        self._alive = False
        with self._lock:
            proc = self._request_proc
            self._clear_pending_inputs()
            self._prompt_running = False
        if proc and proc.poll() is None:
            logger.info(
                "stop %s session: %s",
                self._executable_label,
                _summarize_command_for_log(self.command),
            )
            self._terminate_request_proc(proc, reason=f"stop {self._executable_label}")

    def get_session_id(self) -> str | None:
        return self._session_id

    def set_session_id(self, session_id: str | None):
        self._session_id = session_id

    @staticmethod
    def _display_path(path: str) -> str:
        """Extract basename from a file path for concise display."""
        path = path.strip()
        if not path:
            return path
        base = os.path.basename(path.rstrip("/"))
        return base or path

    @staticmethod
    def _coerce_message(value: object) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            nested = value.get("message")
            if isinstance(nested, str):
                return nested
            return json.dumps(value, ensure_ascii=False)
        if value is None:
            return ""
        return str(value)

    @staticmethod
    def _parse_json_event(line: str) -> tuple[str, dict[str, object] | None]:
        stripped = line.strip()
        if not stripped:
            return "", None
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            return stripped + "\n", None
        if not isinstance(event, dict):
            return stripped + "\n", None
        return "", event

    def _format_error_message(self, *values: object) -> str:
        for value in values:
            message = self._coerce_message(value).strip()
            if message:
                return f"Error: {message}\n"
        return "Error\n"

    def _format_result_event(
        self, event: dict[str, object], *, streamed_text: str = ""
    ) -> str:
        if event.get("is_error"):
            return self._format_error_message(event.get("result"), event.get("subtype"))
        result_text = self._coerce_message(event.get("result"))
        lines = []
        if result_text and result_text not in streamed_text:
            lines.append(
                result_text if result_text.endswith("\n") else result_text + "\n"
            )
        lines.append("Task completed\n")
        return "".join(lines)


class ClaudeSessionProcess(_BaseJsonSessionProcess):
    """Persistent wrapper around `claude -p` stream-json mode.

    Claude Code documents `-p/--print` plus `--output-format stream-json` as
    the supported non-interactive interface, with `--resume` for continuing a
    previous session by id. This wrapper keeps the session id and sends each
    prompt through that documented path instead of scraping the interactive TUI.
    """

    _executable_label = "Claude"

    def __init__(self, command: str, cwd: str, session_id: str | None = None):
        super().__init__(command, cwd, session_id)
        self._blocks: dict[int, dict[str, object]] = {}
        self._streamed_text = ""

    def _build_run_argv(self, prompt: str) -> list[str]:
        argv = self._run_argv_prefix()
        if self._session_id:
            argv.extend(["--resume", self._session_id])
        argv.extend(
            [
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
                "--permission-mode",
                "acceptEdits",
                "--allowedTools",
                "Read,Write,Edit,Glob,Grep",
            ]
        )
        return argv

    def _run_argv_prefix(self) -> list[str]:
        argv = self._base_argv()
        cleaned: list[str] = []
        i = 0
        while i < len(argv):
            token = argv[i]
            if token in {
                "-p",
                "--print",
                "--verbose",
                "--include-partial-messages",
                "--continue",
            }:
                i += 1
                continue
            if token in {
                "--permission-mode",
                "--allowedTools",
                "--output-format",
                "--resume",
            }:
                i += 2 if i + 1 < len(argv) else 1
                continue
            cleaned.append(token)
            i += 1
        return cleaned

    def _summarize_tool_call(self, tool_name: str, input_json: str) -> str:
        payload = _json_object(input_json) if input_json else {}

        if tool_name == "Read":
            file_path = payload.get("file_path")
            if isinstance(file_path, str) and file_path:
                return f"Read {self._display_path(file_path)}\n"
        if tool_name in {"Edit", "Write", "NotebookEdit"}:
            file_path = payload.get("file_path") or payload.get("notebook_path")
            if isinstance(file_path, str) and file_path:
                return f"Updated {self._display_path(file_path)}\n"
        if tool_name == "Bash":
            command = payload.get("command")
            if isinstance(command, str) and command.strip():
                return f"Running {_redact_secret_text(command.strip())}\n"
        if tool_name == "Glob":
            pattern = payload.get("pattern")
            if isinstance(pattern, str) and pattern.strip():
                return f"Finding files: {pattern.strip()}\n"
        if tool_name == "Grep":
            pattern = payload.get("pattern")
            if isinstance(pattern, str) and pattern.strip():
                return f"Searching content: {pattern.strip()}\n"
        if tool_name == "WebFetch":
            url = payload.get("url")
            if isinstance(url, str) and url.strip():
                return f"Fetching {url.strip()}\n"
        if tool_name == "WebSearch":
            query = payload.get("query")
            if isinstance(query, str) and query.strip():
                return f"Searching the web: {query.strip()}\n"
        if tool_name == "Task":
            description = payload.get("description") or payload.get("prompt")
            if isinstance(description, str) and description.strip():
                return f"Delegating task: {description.strip()}\n"
        if tool_name == "TodoWrite":
            return "Updating plan...\n"
        if tool_name == "AskUserQuestion":
            question = payload.get("question") or payload.get("prompt")
            if isinstance(question, str) and question.strip():
                return f"Waiting for user input: {question.strip()}\n"

        label = _CLAUDE_TOOL_STATUS.get(tool_name)
        if label:
            return label + "\n"
        if tool_name:
            return f"Using {tool_name}\n"
        return "Working...\n"

    def _handle_stream_event(self, event: dict[str, object]) -> str:
        inner = event.get("event")
        if not isinstance(inner, dict):
            return ""

        event_type = str(inner.get("type") or "")

        if event_type == "message_start":
            self._blocks.clear()
            self._streamed_text = ""
            return "Thinking...\n"

        if event_type == "content_block_start":
            index = inner.get("index")
            if isinstance(index, int):
                content_block = inner.get("content_block")
                if isinstance(content_block, dict):
                    self._blocks[index] = {
                        "type": str(content_block.get("type") or ""),
                        "tool_name": str(content_block.get("name") or ""),
                        "input_json": "",
                    }
            return ""

        if event_type == "content_block_delta":
            index = inner.get("index")
            delta = inner.get("delta")
            if not isinstance(delta, dict):
                return ""
            delta_type = str(delta.get("type") or "")
            if delta_type == "text_delta":
                text = self._coerce_message(delta.get("text"))
                self._streamed_text += text
                return text
            if delta_type == "input_json_delta" and isinstance(index, int):
                block = self._blocks.get(index)
                if block is not None:
                    partial_json = self._coerce_message(delta.get("partial_json"))
                    block["input_json"] = (
                        self._coerce_message(block.get("input_json")) + partial_json
                    )
            return ""

        if event_type == "content_block_stop":
            index = inner.get("index")
            if not isinstance(index, int):
                return ""
            block = self._blocks.pop(index, None)
            if not isinstance(block, dict):
                return ""
            if block.get("type") != "tool_use":
                return ""
            tool_name = self._coerce_message(block.get("tool_name"))
            input_json = self._coerce_message(block.get("input_json"))
            return self._summarize_tool_call(tool_name, input_json)

        return ""

    def _format_event(self, line: str) -> str:
        fallback, event = self._parse_json_event(line)
        if event is None:
            return fallback

        session_id = event.get("session_id")
        if isinstance(session_id, str) and session_id:
            self._session_id = session_id

        event_type = str(event.get("type") or "")
        if event_type == "system" and event.get("subtype") == "init":
            return ""
        if event_type == "stream_event":
            return self._handle_stream_event(event)
        if event_type == "result":
            return self._format_result_event(event, streamed_text=self._streamed_text)
        if event_type == "error":
            return self._format_error_message(event.get("message"), event.get("error"))
        return ""

    def _run_prompt(self, prompt: str):
        self._reset_turn()
        argv = self._build_run_argv(prompt)
        logger.info(
            "claude print: %s (cwd=%s)", _summarize_argv_for_log(argv), self.cwd
        )
        proc = self._spawn_request_proc(
            argv,
            launch_error_prefix="failed to launch Claude print mode",
        )
        if proc is None:
            return

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                text = self._format_event(line)
                if text:
                    self._emit(text)
        finally:
            self._finalize_request_proc(
                proc, exit_error_prefix="Claude print mode exited with status"
            )


class CursorSessionProcess(_BaseJsonSessionProcess):
    """Persistent wrapper around `agent -p --output-format stream-json`.

    Cursor CLI exposes a documented headless interface with structured events and
    `--resume` support. This wrapper keeps the returned chat id so CodeCLI can
    resume the same Cursor thread after `/reboot` or process restoration.
    """

    _executable_label = "Cursor"

    def __init__(self, command: str, cwd: str, session_id: str | None = None):
        super().__init__(command, cwd, session_id)
        self._assistant_text = ""
        self._tool_calls: dict[str, dict[str, object]] = {}

    def _run_argv_prefix(self) -> list[str]:
        argv = list(self._base_argv())
        if not self._session_id:
            return argv

        cleaned: list[str] = []
        i = 0
        while i < len(argv):
            token = argv[i]
            if token == "--continue":
                i += 1
                continue
            if token == "--resume":
                i += 2 if i + 1 < len(argv) else 1
                continue
            cleaned.append(token)
            i += 1
        return cleaned

    def _build_run_argv(self, prompt: str) -> list[str]:
        argv = self._run_argv_prefix()
        if self._session_id:
            argv.extend(["--resume", self._session_id])
        argv.extend(
            [
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--stream-partial-output",
                "--force",
            ]
        )
        return argv

    @staticmethod
    def _text_delta(previous: str, current: str) -> str:
        if not previous:
            return current
        if current.startswith(previous):
            return current[len(previous) :]
        return current

    @classmethod
    def _path_from_args(cls, args: dict[str, object]) -> str:
        for key in ("path", "filePath", "targetPath", "cwd"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return cls._display_path(value)
        return ""

    @staticmethod
    def _extract_assistant_text(message: object) -> str:
        if not isinstance(message, dict):
            return ""
        content = message.get("content")
        if not isinstance(content, list):
            return ""
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "text":
                continue
            text = item.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        return "".join(parts)

    @staticmethod
    def _tool_payload(event: dict[str, object]) -> tuple[str, dict[str, object]]:
        tool_call = event.get("tool_call")
        if not isinstance(tool_call, dict):
            return "", {}
        for key, value in tool_call.items():
            if key.endswith("ToolCall") and isinstance(value, dict):
                return key, value
        return "", {}

    def _summarize_tool_call(
        self, tool_name: str, subtype: str, args: dict[str, object]
    ) -> str:
        path = self._path_from_args(args)

        if tool_name == "shellToolCall":
            command = args.get("command")
            if subtype == "started" and isinstance(command, str) and command.strip():
                return f"Running {_redact_secret_text(command.strip())}\n"
            return ""

        if tool_name == "readToolCall":
            return f"Read {path}\n" if subtype == "started" and path else ""

        if tool_name == "writeToolCall":
            if subtype == "completed" and path:
                return f"Updated {path}\n"
            return f"Writing {path}\n" if subtype == "started" and path else ""

        if tool_name == "editToolCall":
            if subtype == "completed" and path:
                return f"Updated {path}\n"
            return f"Editing {path}\n" if subtype == "started" and path else ""

        if tool_name == "deleteToolCall":
            if subtype == "completed" and path:
                return f"Deleted {path}\n"
            return f"Deleting {path}\n" if subtype == "started" and path else ""

        if tool_name == "grepToolCall":
            pattern = args.get("pattern")
            if subtype == "started" and isinstance(pattern, str) and pattern.strip():
                return f"Searching content: {pattern.strip()}\n"
            return ""

        if tool_name == "globToolCall":
            pattern = args.get("pattern")
            if subtype == "started" and isinstance(pattern, str) and pattern.strip():
                return f"Finding files: {pattern.strip()}\n"
            return ""

        if tool_name == "lsToolCall":
            return (
                f"Listing directory: {path}\n"
                if subtype == "started" and path
                else "Listing directory\n"
                if subtype == "started"
                else ""
            )

        if tool_name in {"todoToolCall", "updateTodosToolCall"}:
            return "Updating plan...\n" if subtype == "started" else ""

        if subtype == "started":
            label = tool_name.removesuffix("ToolCall") or "tool"
            return f"Using {label}\n"
        return ""

    def _format_tool_event(self, event: dict[str, object]) -> str:
        subtype = str(event.get("subtype") or "")
        tool_name, payload = self._tool_payload(event)
        if not tool_name:
            return ""

        call_id = self._coerce_message(event.get("call_id")) or tool_name
        state = self._tool_calls.setdefault(call_id, {})
        args = payload.get("args")
        args_dict = args if isinstance(args, dict) else {}

        if subtype == "started":
            state["started"] = True
            return self._summarize_tool_call(tool_name, subtype, args_dict)
        if subtype == "completed" and not state.get("completed"):
            state["completed"] = True
            return self._summarize_tool_call(tool_name, subtype, args_dict)
        return ""

    def _format_event(self, line: str) -> str:
        fallback, event = self._parse_json_event(line)
        if event is None:
            return fallback

        session_id = event.get("session_id")
        if isinstance(session_id, str) and session_id:
            self._session_id = session_id

        event_type = str(event.get("type") or "")
        if event_type in {"system", "user"}:
            return ""
        if event_type == "assistant":
            text = self._extract_assistant_text(event.get("message"))
            if not text:
                return ""
            delta = self._text_delta(self._assistant_text, text)
            if text.startswith(self._assistant_text):
                self._assistant_text = text
            else:
                self._assistant_text += text
            return delta
        if event_type == "tool_call":
            return self._format_tool_event(event)
        if event_type == "result":
            return self._format_result_event(event, streamed_text=self._assistant_text)
        if event_type == "error":
            return self._format_error_message(event.get("message"), event.get("error"))
        return ""

    def _run_prompt(self, prompt: str):
        self._reset_turn()
        self._assistant_text = ""
        self._tool_calls.clear()
        argv = self._build_run_argv(prompt)
        logger.info(
            "cursor print: %s (cwd=%s)", _summarize_argv_for_log(argv), self.cwd
        )
        proc = self._spawn_request_proc(
            argv,
            launch_error_prefix="failed to launch Cursor print mode",
        )
        if proc is None:
            return

        self._emit("Thinking...\n")

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                text = self._format_event(line)
                if text:
                    self._emit(text)
        finally:
            self._finalize_request_proc(
                proc, exit_error_prefix="Cursor print mode exited with status"
            )


class OpenCodeSessionProcess(_BaseJsonSessionProcess):
    """Persistent wrapper around `opencode run --format json`.

    OpenCode's TUI does not accept our PTY Enter injection reliably, so this
    process keeps a logical session alive and executes each prompt through the
    documented non-interactive CLI.
    """

    _executable_label = "OpenCode"

    def _build_run_argv(self, prompt: str) -> list[str]:
        argv = [*self._base_argv(), "run", "--format", "json"]
        if self._session_id:
            argv.extend(["--session", self._session_id])
        argv.append(prompt)
        return argv

    def _format_event(self, line: str) -> str:
        fallback, event = self._parse_json_event(line)
        if event is None:
            return fallback

        part_value = event.get("part")
        part: dict[str, object] = part_value if isinstance(part_value, dict) else {}
        session_id = event.get("sessionID") or part.get("sessionID")
        if isinstance(session_id, str) and session_id:
            self._session_id = session_id

        event_type = str(event.get("type") or "")
        part_type = str(part.get("type") or "")

        if event_type == "step_start" or part_type == "step-start":
            return "Thinking...\n"
        if event_type == "tool_use" or part_type == "tool":
            tool_name = str(part.get("tool") or "")
            return _OPENCODE_TOOL_STATUS.get(tool_name, "Working...") + "\n"
        if event_type == "text" or part_type == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                return text if text.endswith("\n") else text + "\n"
            return ""
        if event_type == "step_finish" or part_type == "step-finish":
            reason = part.get("reason")
            if reason == "stop":
                return "Done\n"
            if reason == "tool-calls":
                return ""
            if reason:
                return f"Step finished: {reason}\n"
            return ""
        if event_type == "error" or part_type == "error":
            return self._format_error_message(
                part.get("error"),
                event.get("error"),
                part.get("message"),
                event.get("message"),
            )
        return ""

    def _run_prompt(self, prompt: str):
        self._reset_turn()
        argv = self._build_run_argv(prompt)
        logger.info(
            "opencode run: %s (cwd=%s)", _summarize_argv_for_log(argv), self.cwd
        )
        proc = self._spawn_request_proc(
            argv,
            launch_error_prefix="failed to launch OpenCode run",
        )
        if proc is None:
            return

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                text = self._format_event(line)
                if text:
                    self._emit(text)
        finally:
            # 中断/stop 属于预期控制流，不应被误报为 OpenCode 执行错误。
            self._finalize_request_proc(
                proc, exit_error_prefix="OpenCode run exited with status"
            )


class CodexSessionProcess(_BaseJsonSessionProcess):
    """Persistent wrapper around `codex exec --json`.

    Instead of driving Codex's TUI through a PTY, this wrapper keeps the Codex
    thread id and sends each prompt through `codex exec` / `codex exec resume`.
    That makes message delivery and session restoration much more reliable.
    """

    _executable_label = "Codex"

    def __init__(self, command: str, cwd: str, thread_id: str | None = None):
        super().__init__(command, cwd, session_id=thread_id)
        self._thread_id = thread_id
        self._item_state: dict[str, dict[str, object]] = {}

    def _build_run_argv(self, prompt: str) -> list[str]:
        argv = [*self._run_argv_prefix(), "exec"]
        if self._thread_id:
            argv.append("resume")
        argv.extend(["--json", "--full-auto", "--skip-git-repo-check"])
        if self._thread_id:
            argv.extend([self._thread_id, prompt])
        else:
            argv.append(prompt)
        return argv

    def _run_argv_prefix(self) -> list[str]:
        argv = self._base_argv()
        cleaned: list[str] = []
        i = 0
        while i < len(argv):
            token = argv[i]
            if token in {
                "exec",
                "resume",
                "--json",
                "--full-auto",
                "--skip-git-repo-check",
            }:
                i += 1
                continue
            cleaned.append(token)
            i += 1
        return cleaned

    @staticmethod
    def _text_delta(previous: str, current: str) -> str:
        if not previous:
            return current
        prefix_len = 0
        prefix_limit = min(len(previous), len(current))
        while prefix_len < prefix_limit and previous[prefix_len] == current[prefix_len]:
            prefix_len += 1
        return current[prefix_len:]

    @staticmethod
    def _format_change(change: object) -> str:
        if not isinstance(change, dict):
            return ""
        path = change.get("path")
        if not isinstance(path, str) or not path:
            return ""
        verb = {
            "add": "Added",
            "delete": "Deleted",
            "update": "Updated",
        }.get(str(change.get("kind") or "update"), "Changed")
        return f"{verb} {path}"

    def _get_item_state(self, item_id: str) -> dict[str, object]:
        return self._item_state.setdefault(item_id, {})

    def _format_agent_message(
        self, event_type: str, item_id: str, item: dict[str, object]
    ) -> str:
        state = self._get_item_state(item_id)
        text = self._coerce_message(item.get("text"))
        previous = state.get("text")
        previous_text = previous if isinstance(previous, str) else ""
        delta = self._text_delta(previous_text, text)
        state["text"] = text
        if (
            event_type == "item.completed"
            and text
            and not text.endswith("\n")
            and delta
            and not delta.endswith("\n")
        ):
            delta += "\n"
        return delta

    def _format_command_execution(
        self, event_type: str, item_id: str, item: dict[str, object]
    ) -> str:
        state = self._get_item_state(item_id)
        command = _redact_secret_text(self._coerce_message(item.get("command")).strip())
        if event_type in {"item.started", "item.updated"}:
            announced = state.get("command_announced")
            if command and announced != command:
                state["command_announced"] = command
                return f"Running {command}\n"
            if not command and not state.get("started_announced"):
                state["started_announced"] = True
                return "Running command...\n"
            return ""

        exit_code = item.get("exit_code")
        if command:
            if exit_code in (None, 0):
                return f"Ran {command}\n"
            return f"Command failed ({exit_code}): {command}\n"
        if exit_code in (None, 0):
            return ""
        return f"Command failed ({exit_code})\n"

    def _format_file_change(self, item_id: str, item: dict[str, object]) -> str:
        self._get_item_state(item_id)
        changes = item.get("changes")
        if not isinstance(changes, list):
            return "Applied file changes\n"
        lines = [self._format_change(change) for change in changes[:5]]
        lines = [line for line in lines if line]
        if not lines:
            return "Applied file changes\n"
        return "\n".join(lines) + "\n"

    def _format_mcp_tool_call(
        self, event_type: str, item_id: str, item: dict[str, object]
    ) -> str:
        state = self._get_item_state(item_id)
        server = self._coerce_message(item.get("server")).strip()
        tool = self._coerce_message(item.get("tool")).strip()
        label = ".".join(part for part in (server, tool) if part)
        if event_type in {"item.started", "item.updated"} and not state.get(
            "started_announced"
        ):
            state["started_announced"] = True
            return f"Using MCP tool {label}\n" if label else "Using MCP tool...\n"
        if event_type == "item.completed":
            error = self._coerce_message(item.get("error")).strip()
            if error:
                return f"MCP tool failed: {error}\n"
        return ""

    def _format_web_search(
        self, event_type: str, item_id: str, item: dict[str, object]
    ) -> str:
        state = self._get_item_state(item_id)
        query = self._coerce_message(item.get("query")).strip()
        if event_type in {"item.started", "item.updated"} and not state.get(
            "started_announced"
        ):
            state["started_announced"] = True
            return (
                f"Searching the web: {query}\n" if query else "Searching the web...\n"
            )
        if event_type == "item.completed" and query:
            return f"Searched the web: {query}\n"
        return ""

    def _format_collab_tool_call(
        self, event_type: str, item_id: str, item: dict[str, object]
    ) -> str:
        state = self._get_item_state(item_id)
        tool = self._coerce_message(item.get("tool")).strip()
        if event_type in {"item.started", "item.updated"} and not state.get(
            "started_announced"
        ):
            state["started_announced"] = True
            return (
                f"Calling collaborative agent {tool}\n"
                if tool
                else "Calling collaborative agent...\n"
            )
        return ""

    def _format_todo_list(self, event_type: str, item_id: str) -> str:
        state = self._get_item_state(item_id)
        if event_type in {"item.started", "item.updated"} and not state.get(
            "started_announced"
        ):
            state["started_announced"] = True
            return "Updating plan...\n"
        return ""

    def _format_item_event(self, event_type: str, item: dict[str, object]) -> str:
        item_id = str(item.get("id") or "")
        item_type = str(item.get("type") or "")

        if item_type == "agent_message":
            return self._format_agent_message(event_type, item_id, item)
        if item_type == "reasoning":
            self._get_item_state(item_id)
            return ""
        if item_type == "command_execution":
            return self._format_command_execution(event_type, item_id, item)
        if item_type == "file_change" and event_type == "item.completed":
            return self._format_file_change(item_id, item)
        if item_type == "mcp_tool_call":
            return self._format_mcp_tool_call(event_type, item_id, item)
        if item_type == "web_search":
            return self._format_web_search(event_type, item_id, item)
        if item_type == "collab_tool_call":
            return self._format_collab_tool_call(event_type, item_id, item)
        if item_type == "todo_list":
            return self._format_todo_list(event_type, item_id)
        if item_type == "error":
            message = self._coerce_message(
                item.get("message") or item.get("error")
            ).strip()
            return f"Error: {message}\n" if message else "Error\n"

        if event_type in {"item.started", "item.updated"}:
            state = self._get_item_state(item_id)
            if not state.get("started_announced"):
                state["started_announced"] = True
                label = _CODEX_ITEM_STATUS.get(item_type)
                if label:
                    return label + "\n"
        return ""

    def _format_event(self, line: str) -> str:
        fallback, event = self._parse_json_event(line)
        if event is None:
            return fallback

        event_type = str(event.get("type") or "")
        if event_type == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str) and thread_id:
                self._thread_id = thread_id
            return ""
        if event_type == "turn.started":
            self._item_state.clear()
            return "Thinking...\n"
        if event_type in {"item.started", "item.updated", "item.completed"}:
            item = event.get("item")
            if isinstance(item, dict):
                return self._format_item_event(event_type, item)
            return ""
        if event_type == "turn.completed":
            return "Completed.\n"
        if event_type == "turn.failed":
            return self._format_error_message(event.get("error"), event.get("message"))
        if event_type == "error":
            return self._format_error_message(event.get("message"), event.get("error"))
        return ""

    def _run_prompt(self, prompt: str):
        self._reset_turn()
        self._item_state.clear()
        argv = self._build_run_argv(prompt)
        logger.info("codex exec: %s (cwd=%s)", _summarize_argv_for_log(argv), self.cwd)
        proc = self._spawn_request_proc(
            argv,
            launch_error_prefix="failed to launch Codex exec",
        )
        if proc is None:
            return

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                text = self._format_event(line)
                if text:
                    self._emit(text)
        finally:
            self._finalize_request_proc(
                proc, exit_error_prefix="Codex exec exited with status"
            )

    def get_session_id(self) -> str | None:
        return self._thread_id

    def set_session_id(self, session_id: str | None):
        self._thread_id = session_id
        self._session_id = session_id
