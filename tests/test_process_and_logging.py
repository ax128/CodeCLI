import asyncio
import json
import threading
import time
from typing import Any, cast

import pytest

from cli_orchestrator import process as process_module
from cli_orchestrator import manager as manager_module
from cli_orchestrator.manager import SessionManager
from cli_orchestrator.models import SessionInfo, State
from cli_orchestrator.process import (
    ClaudeSessionProcess,
    CLIProcess,
    CodexSessionProcess,
    CursorSessionProcess,
    OpenCodeSessionProcess,
    COLS,
    ROWS,
    _split_command_argv,
    _summarize_argv_for_log,
    _summarize_command_for_log,
)
from cli_orchestrator.tools import ToolAdapter


class FakeSpawn:
    def __init__(self):
        self.size = None
        self.sent = []
        self._alive = True

    def setwinsize(self, rows, cols):
        self.size = (rows, cols)

    def send(self, value):
        self.sent.append(value)

    def isalive(self):
        return self._alive


class FakeHungSpawn:
    def __init__(self):
        self.terminate_calls: list[bool] = []
        self._alive = True

    def isalive(self):
        return self._alive

    def terminate(self, force=False):
        self.terminate_calls.append(force)
        if force:
            self._alive = False
            return True
        return False


class FakeRunningProcess:
    def is_running(self):
        return True


class FakeReader:
    def read_nonblocking(self, size, timeout):
        return b"hello\xffworld"


class FakeJSONPopen:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self.stdout = iter(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_demo", "part": {"type": "step-start"}}) + "\n",
                json.dumps(
                    {
                        "type": "tool_use",
                        "sessionID": "ses_demo",
                        "part": {"type": "tool", "tool": "read"},
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "text",
                        "sessionID": "ses_demo",
                        "part": {"type": "text", "text": "hello from opencode"},
                    }
                )
                + "\n",
            ]
        )

    def poll(self):
        return self.returncode

    def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = -15


def test_process_log_summaries_omit_command_arguments():
    assert _summarize_command_for_log('codex exec --json "secret prompt"') == "executable=codex argc=3"
    assert _summarize_command_for_log('python "unterminated') == "executable=python argc=1"
    assert _summarize_argv_for_log(["/usr/bin/claude", "-p", "secret prompt"]) == "executable=claude argc=2"
    assert _split_command_argv('python "unterminated') == ["python", '"unterminated']


def test_json_session_start_uses_safe_command_parsing(monkeypatch):
    proc = ClaudeSessionProcess('python "unterminated', "/tmp/demo")

    monkeypatch.setattr(process_module, "_command_exists", lambda executable: executable == "python")

    proc.start()

    assert proc.is_running() is True


def test_cliprocess_start_and_raw_send_logging_omit_command_and_payload(monkeypatch):
    proc = CLIProcess('python -c "print(123)"', "/tmp/demo")
    fake_spawn = FakeSpawn()
    info_calls = []
    debug_calls = []

    monkeypatch.setattr(process_module.pexpect, "spawn", lambda *args, **kwargs: fake_spawn)
    monkeypatch.setattr(process_module.logger, "info", lambda message, *args, **kwargs: info_calls.append((message, args)))
    monkeypatch.setattr(process_module.logger, "debug", lambda message, *args, **kwargs: debug_calls.append((message, args)))

    proc.start()
    proc.send("secret payload")

    assert info_calls[0] == ("spawn: %s (cwd=%s)", ("executable=python argc=2", "/tmp/demo"))
    assert debug_calls[-1] == ("send raw len=%d", (len("secret payload"),))


class FakeClaudeJSONPopen:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self.stdout = iter(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": "claude_session_demo"}) + "\n",
                json.dumps(
                    {
                        "type": "stream_event",
                        "session_id": "claude_session_demo",
                        "event": {"type": "message_start", "message": {"role": "assistant", "content": []}},
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "stream_event",
                        "session_id": "claude_session_demo",
                        "event": {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {"type": "tool_use", "name": "Read", "input": {}},
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "stream_event",
                        "session_id": "claude_session_demo",
                        "event": {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "input_json_delta", "partial_json": '{"file_path":"/tmp/work/README.md"}'},
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "stream_event",
                        "session_id": "claude_session_demo",
                        "event": {"type": "content_block_stop", "index": 0},
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "stream_event",
                        "session_id": "claude_session_demo",
                        "event": {
                            "type": "content_block_start",
                            "index": 1,
                            "content_block": {"type": "text", "text": ""},
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "stream_event",
                        "session_id": "claude_session_demo",
                        "event": {
                            "type": "content_block_delta",
                            "index": 1,
                            "delta": {"type": "text_delta", "text": "hello from claude"},
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "result",
                        "session_id": "claude_session_demo",
                        "subtype": "success",
                        "is_error": False,
                        "result": "hello from claude",
                    }
                )
                + "\n",
            ]
        )

    def poll(self):
        return self.returncode

    def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = -15


class FakeCodexJSONPopen:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self.stdout = iter(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread_demo"}) + "\n",
                json.dumps({"type": "turn.started"}) + "\n",
                json.dumps(
                    {
                        "type": "item.started",
                        "item": {
                            "id": "cmd_1",
                            "type": "command_execution",
                            "command": "pwd",
                            "status": "in_progress",
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "cmd_1",
                            "type": "command_execution",
                            "command": "pwd",
                            "status": "completed",
                            "exit_code": 0,
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "item.updated",
                        "item": {
                            "id": "msg_1",
                            "type": "agent_message",
                            "text": "hello",
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "msg_1",
                            "type": "agent_message",
                            "text": "hello from codex",
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "files_1",
                            "type": "file_change",
                            "changes": [{"path": "README.md", "kind": "update"}],
                        },
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5},
                    }
                )
                + "\n",
            ]
        )

    def poll(self):
        return self.returncode

    def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = -15


class FakeHungRequestProc:
    def __init__(self):
        self.returncode = None
        self.terminate_called = False
        self.kill_called = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise process_module.subprocess.TimeoutExpired(cmd=["demo"], timeout=timeout or 0)
        return self.returncode

    def terminate(self):
        self.terminate_called = True

    def kill(self):
        self.kill_called = True
        self.returncode = -9


class FakeInterruptibleJSONPopen:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self._released = threading.Event()
        self.stdout = self

    def __iter__(self):
        return self

    def __next__(self):
        self._released.wait(timeout=1)
        raise StopIteration

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self._released.wait(timeout=timeout)
            if self.returncode is None:
                raise process_module.subprocess.TimeoutExpired(cmd=["demo"], timeout=timeout or 0)
        return self.returncode

    def terminate(self):
        self.returncode = -15
        self._released.set()

    def kill(self):
        self.returncode = -9
        self._released.set()


class FakeCursorJSONPopen:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self.stdout = iter(
            [
                json.dumps({"type": "system", "session_id": "cursor_chat_demo", "model": "gpt-5"}) + "\n",
                json.dumps(
                    {
                        "type": "tool_call",
                        "subtype": "started",
                        "call_id": "read_1",
                        "session_id": "cursor_chat_demo",
                        "tool_call": {"readToolCall": {"args": {"path": "/tmp/work/README.md"}}},
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "assistant",
                        "session_id": "cursor_chat_demo",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "hello from cursor"}]},
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "tool_call",
                        "subtype": "completed",
                        "call_id": "edit_1",
                        "session_id": "cursor_chat_demo",
                        "tool_call": {"editToolCall": {"args": {"path": "/tmp/work/README.md"}, "result": {"success": True}}},
                    }
                )
                + "\n",
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "session_id": "cursor_chat_demo",
                        "is_error": False,
                        "result": "hello from cursor",
                    }
                )
                + "\n",
            ]
        )

    def poll(self):
        return self.returncode

    def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = -15


def test_start_uses_replace_error_handler(monkeypatch, tmp_path):
    seen = {}
    child = FakeSpawn()

    def fake_spawn(command, **kwargs):
        seen["command"] = command
        seen.update(kwargs)
        return child

    monkeypatch.setattr(process_module.pexpect, "spawn", fake_spawn)

    proc = CLIProcess("demo", str(tmp_path))
    proc.start()

    assert seen["command"] == "demo"
    assert seen["encoding"] == "utf-8"
    assert seen["codec_errors"] == "replace"
    assert child.size == (ROWS, COLS)


def test_read_replaces_invalid_utf8_bytes():
    proc = CLIProcess("demo", ".")
    proc.proc = cast(Any, FakeReader())

    output = proc.read()

    assert output == "hello\ufffdworld"


def test_json_session_process_preserves_multiple_queued_messages(tmp_path):
    proc = ClaudeSessionProcess("claude", str(tmp_path))
    proc._alive = True
    executed = []
    first_started = threading.Event()
    release_first = threading.Event()

    def fake_run_prompt(prompt):
        executed.append(prompt)
        if prompt == "first":
            first_started.set()
            release_first.wait(timeout=1)

    proc._run_prompt = fake_run_prompt  # type: ignore[method-assign]

    proc.send_tui("first")
    assert first_started.wait(timeout=1)
    proc.send_tui("second")
    proc.send_tui("third")
    release_first.set()

    deadline = time.time() + 1
    while time.time() < deadline and len(executed) < 3:
        time.sleep(0.01)

    assert executed == ["first", "second", "third"]


def test_json_session_process_continues_draining_after_prompt_exception(tmp_path):
    proc = ClaudeSessionProcess("claude", str(tmp_path))
    proc._alive = True
    executed: list[str] = []
    first_started = threading.Event()
    release_first = threading.Event()

    def fake_run_prompt(prompt):
        executed.append(prompt)
        if prompt == "first":
            first_started.set()
            release_first.wait(timeout=1)
            raise RuntimeError("boom")

    proc._run_prompt = fake_run_prompt  # type: ignore[method-assign]

    proc.send_tui("first")
    assert first_started.wait(timeout=1)
    proc.send_tui("second")
    release_first.set()

    deadline = time.time() + 1
    while time.time() < deadline and executed != ["first", "second"]:
        time.sleep(0.01)

    output_chunks = []
    for _ in range(5):
        chunk = proc.read(timeout=0.01)
        if chunk:
            output_chunks.append(chunk)
        time.sleep(0.01)

    assert executed == ["first", "second"]
    assert "Error: Claude run failed: boom" in "".join(output_chunks)
    assert proc._prompt_running is False


def test_json_session_process_interrupt_kills_hung_child(tmp_path):
    proc = ClaudeSessionProcess("claude", str(tmp_path))
    proc._alive = True
    child = FakeHungRequestProc()
    proc._request_proc = child

    proc.interrupt()

    assert child.terminate_called is True
    assert child.kill_called is True
    assert "Interrupted current Claude run" in proc.read(timeout=0.01)


def test_json_session_process_stop_kills_hung_child_and_clears_pending(tmp_path):
    proc = ClaudeSessionProcess("claude", str(tmp_path))
    proc._alive = True
    child = FakeHungRequestProc()
    proc._request_proc = child
    proc._pending_inputs.extend(["next"])
    proc._pending_input = "next"
    proc._prompt_running = True

    proc.stop()

    assert child.terminate_called is True
    assert child.kill_called is True
    assert proc._alive is False
    assert list(proc._pending_inputs) == []
    assert proc._pending_input is None
    assert proc._prompt_running is False


def test_cli_process_stop_escalates_to_force_terminate_when_graceful_stop_fails():
    proc = CLIProcess("demo", ".")
    child = FakeHungSpawn()
    proc.proc = cast(Any, child)

    proc.stop()

    assert child.terminate_calls == [False, True]
    assert proc.proc is None


def test_tui_log_delta_keeps_repeated_meaningful_lines():
    delta = SessionManager._tui_log_delta("step 1", "step 1\nstep 1")

    assert delta == "step 1\n"


def test_tui_log_delta_handles_scrolling_screen_overlap():
    delta = SessionManager._tui_log_delta("A\nB\nC", "B\nC\nD")

    assert delta == "D\n"


def test_opencode_session_process_uses_json_run_mode(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return FakeJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = OpenCodeSessionProcess("opencode", str(tmp_path))
    proc.start()
    proc.sendline("Check README")
    time.sleep(0.05)

    chunks = []
    for _ in range(5):
        chunk = proc.read(timeout=0.01)
        if chunk:
            chunks.append(chunk)
        time.sleep(0.01)

    output = "".join(chunks)

    assert seen["argv"] == ["opencode", "run", "--format", "json", "Check README"]
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    assert "Thinking..." in output
    assert "Reading file..." in output
    assert "hello from opencode" in output
    assert proc.get_session_id() == "ses_demo"


def test_opencode_session_process_reuses_existing_session_id(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return FakeJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = OpenCodeSessionProcess("opencode", str(tmp_path), session_id="ses_existing")
    proc.start()
    proc.sendline("Continue")
    time.sleep(0.05)

    assert seen["argv"] == ["opencode", "run", "--format", "json", "--session", "ses_existing", "Continue"]


def test_opencode_interrupt_does_not_emit_exit_error(monkeypatch, tmp_path):
    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", FakeInterruptibleJSONPopen)

    proc = OpenCodeSessionProcess("opencode", str(tmp_path))
    proc.start()
    proc.sendline("Check README")
    time.sleep(0.05)
    proc.interrupt()
    time.sleep(0.05)

    output = []
    for _ in range(5):
        chunk = proc.read(timeout=0.01)
        if chunk:
            output.append(chunk)
        time.sleep(0.01)

    joined = "".join(output)
    assert "Interrupted current OpenCode run" in joined
    assert "OpenCode run exited with status" not in joined


def test_claude_session_process_uses_print_stream_mode(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return FakeClaudeJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = ClaudeSessionProcess("claude", str(tmp_path))
    proc.start()
    proc.sendline("Inspect README")
    time.sleep(0.05)

    chunks = []
    for _ in range(5):
        chunk = proc.read(timeout=0.01)
        if chunk:
            chunks.append(chunk)
        time.sleep(0.01)

    output = "".join(chunks)

    assert seen["argv"] == [
        "claude",
        "-p",
        "Inspect README",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash,WebFetch",
    ]
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    assert "Thinking..." in output
    assert "Read README.md" in output
    assert "hello from claude" in output
    assert "Task completed" in output
    assert proc.get_session_id() == "claude_session_demo"


def test_claude_session_process_reuses_existing_session_id(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return FakeClaudeJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = ClaudeSessionProcess("claude", str(tmp_path), session_id="claude_existing")
    proc.start()
    proc.sendline("Continue")
    time.sleep(0.05)

    assert seen["argv"] == [
        "claude",
        "--resume",
        "claude_existing",
        "-p",
        "Continue",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash,WebFetch",
    ]


def test_claude_session_process_strips_conflicting_launch_flags(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return FakeClaudeJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = ClaudeSessionProcess(
        "claude --permission-mode bypassPermissions --model sonnet",
        str(tmp_path),
    )
    proc.start()
    proc.sendline("Inspect README")
    time.sleep(0.05)

    assert seen["argv"] == [
        "claude",
        "--model",
        "sonnet",
        "-p",
        "Inspect README",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash,WebFetch",
    ]


def test_codex_session_process_uses_exec_json_mode(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return FakeCodexJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = CodexSessionProcess("codex", str(tmp_path))
    proc.start()
    proc.sendline("Inspect README")
    time.sleep(0.05)

    chunks = []
    for _ in range(5):
        chunk = proc.read(timeout=0.01)
        if chunk:
            chunks.append(chunk)
        time.sleep(0.01)

    output = "".join(chunks)

    assert seen["argv"] == [
        "codex",
        "exec",
        "--json",
        "--full-auto",
        "--skip-git-repo-check",
        "Inspect README",
    ]
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    assert "Thinking..." in output
    assert "Running pwd" in output
    assert "Ran pwd" in output
    assert "hello from codex" in output
    assert "Updated README.md" in output
    assert proc.get_session_id() == "thread_demo"


def test_codex_session_process_reuses_existing_thread_id(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return FakeCodexJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = CodexSessionProcess("codex", str(tmp_path), thread_id="thread_existing")
    proc.start()
    proc.sendline("Continue")
    time.sleep(0.05)

    assert seen["argv"] == [
        "codex",
        "exec",
        "resume",
        "--json",
        "--full-auto",
        "--skip-git-repo-check",
        "thread_existing",
        "Continue",
    ]


def test_codex_session_process_strips_conflicting_launch_flags(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return FakeCodexJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = CodexSessionProcess("codex --full-auto --model gpt-5", str(tmp_path))
    proc.start()
    proc.sendline("Inspect README")
    time.sleep(0.05)

    assert seen["argv"] == [
        "codex",
        "--model",
        "gpt-5",
        "exec",
        "--json",
        "--full-auto",
        "--skip-git-repo-check",
        "Inspect README",
    ]


def test_cursor_session_process_uses_print_stream_mode(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return FakeCursorJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = CursorSessionProcess("agent", str(tmp_path))
    proc.start()
    proc.sendline("Inspect README")
    time.sleep(0.05)

    chunks = []
    for _ in range(5):
        chunk = proc.read(timeout=0.01)
        if chunk:
            chunks.append(chunk)
        time.sleep(0.01)

    output = "".join(chunks)

    assert seen["argv"] == [
        "agent",
        "-p",
        "Inspect README",
        "--output-format",
        "stream-json",
        "--stream-partial-output",
        "--force",
    ]
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    assert "Thinking..." in output
    assert "Read README.md" in output
    assert "hello from cursor" in output
    assert "Updated README.md" in output
    assert "Task completed" in output
    assert proc.get_session_id() == "cursor_chat_demo"


def test_cursor_session_process_reuses_existing_session_id(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return FakeCursorJSONPopen(argv, **kwargs)

    monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(process_module.subprocess, "Popen", fake_popen)

    proc = CursorSessionProcess("agent", str(tmp_path), session_id="cursor_existing")
    proc.start()
    proc.sendline("Continue")
    time.sleep(0.05)

    assert seen["argv"] == [
        "agent",
        "--resume",
        "cursor_existing",
        "-p",
        "Continue",
        "--output-format",
        "stream-json",
        "--stream-partial-output",
        "--force",
    ]


def test_session_manager_get_logs_returns_tail_lines(tmp_path, monkeypatch):
    logs_dir = tmp_path / "logs"
    sessions_dir = tmp_path / "sessions"
    logs_dir.mkdir()
    store_cls = manager_module.SessionStore

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": store_cls(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    mgr = SessionManager(boot_ts="0318-2200")
    log_path = logs_dir / "session.log"
    log_path.write_text("line 1\nline 2\nline 3\nline 4\n", encoding="utf-8")
    mgr._sessions[1] = {
        "info": SessionInfo(
            id=1,
            command="codex",
            cwd=str(tmp_path),
            status=State.RUNNING,
            created_at="2026-03-18T22:00:00",
            last_active_at="2026-03-18T22:00:01",
            log_path=str(log_path),
        ),
        "process": FakeRunningProcess(),
        "tool": "codex",
        "tui": False,
        "buffer": "",
        "prev_cleaned": "",
    }

    assert mgr.get_logs(1, tail=2) == "line 3\nline 4"


def test_watch_notifications_run_on_event_worker(tmp_path, monkeypatch):
    logs_dir = tmp_path / "logs"
    sessions_dir = tmp_path / "sessions"
    logs_dir.mkdir()
    store_cls = manager_module.SessionStore

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": store_cls(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    mgr = SessionManager(boot_ts="0318-2210")
    try:
        delivered: list[tuple[int, str, set[str], str]] = []
        ready = threading.Event()

        def on_watch(sid, text, watchers):
            delivered.append((sid, text, watchers, threading.current_thread().name))
            ready.set()

        mgr.set_watch_notify(on_watch)
        mgr._watchers[7] = {"telegram:brain_agent"}

        mgr._notify_watch(7, "delta output")

        assert ready.wait(timeout=1.0), "watch notification was not delivered"
        assert delivered == [
            (7, "delta output", {"telegram:brain_agent"}, "event-worker")
        ]
    finally:
        mgr._event_queue.put(None)


def test_event_queue_is_bounded_and_drops_newest_without_blocking(tmp_path, monkeypatch):
    """队列满时丢弃当前事件，保留已入队序列的因果顺序（state_change 先于 turn_complete）。"""
    logs_dir = tmp_path / "logs"
    sessions_dir = tmp_path / "sessions"
    logs_dir.mkdir()
    store_cls = manager_module.SessionStore

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": store_cls(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    mgr = SessionManager(boot_ts="0318-2211")
    try:
        # Stop the event worker so the queue won't be consumed during the test.
        mgr._event_queue.put(None)
        mgr._event_worker_thread.join(timeout=1.0)

        import queue as queue_module

        mgr._event_queue = queue_module.Queue(maxsize=1)
        mgr._event_queue_dropped = 0
        mgr._event_queue_last_drop_log = 0.0

        mgr.set_turn_complete_notify(lambda *_args, **_kwargs: None)
        mgr._event_queue.put_nowait(("turn", (1, "old")))

        done = threading.Event()

        def enqueue():
            mgr._enqueue_turn_complete(1, "new")
            done.set()

        thread = threading.Thread(target=enqueue, daemon=True)
        thread.start()
        assert done.wait(timeout=1.0), "enqueue should not block on a full queue"

        assert mgr._event_queue.qsize() == 1
        assert mgr._event_queue_dropped >= 1

        event_type, payload = mgr._event_queue.get_nowait()
        assert event_type == "turn"
        assert payload[1] == "old"
    finally:
        # If the worker is still running for any reason, shut it down without blocking.
        try:
            mgr._event_queue.put_nowait(None)
        except Exception:
            pass


def test_tui_poll_refreshes_last_active_at_on_meaningful_screen_change(tmp_path, monkeypatch):
    logs_dir = tmp_path / "logs"
    sessions_dir = tmp_path / "sessions"
    logs_dir.mkdir()
    store_cls = manager_module.SessionStore

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": store_cls(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    mgr = SessionManager(boot_ts="0318-2215")
    original_last_active_at = "2026-03-18T22:00:00"

    class FakeTuiPollProcess:
        def __init__(self):
            self._screen = "Result line\n"

        def is_running(self):
            return True

        def read(self, timeout=0.1):
            return ""

        def get_screen(self):
            return self._screen

        def get_pid(self):
            return None

        def get_session_id(self):
            return None

        def set_session_id(self, session_id):
            return None

    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T21:59:00",
        last_active_at=original_last_active_at,
        log_path=str(logs_dir / "session.log"),
    )
    mgr._sessions[1] = {
        "info": info,
        "process": FakeTuiPollProcess(),
        "task": None,
        "last_output_time": time.time() - 5,
        "buffer": "",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=True),
        "tui": True,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": time.time() - 5,
    }

    async def cancel_after_first_sleep(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr("cli_orchestrator.manager_features.watcher.asyncio.sleep", cancel_after_first_sleep)

    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(mgr._watch(1))
    finally:
        mgr._event_queue.put(None)

    assert info.last_output_preview == "Result line"
    assert info.last_active_at != original_last_active_at


def _make_test_manager(tmp_path, monkeypatch, boot_ts: str = "0318-2300"):
    logs_dir = tmp_path / "logs"
    sessions_dir = tmp_path / "sessions"
    logs_dir.mkdir()
    store_cls = manager_module.SessionStore

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": store_cls(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    mgr = SessionManager(boot_ts=boot_ts)
    return mgr, logs_dir, sessions_dir


class _HelperProcess:
    def __init__(self, *, running: bool = True, session_id: str | None = None, turn_output: str = ""):
        self._running = running
        self._session_id = session_id
        self._turn_output = turn_output

    def is_running(self):
        return self._running

    def get_session_id(self):
        return self._session_id

    def get_turn_output(self):
        return self._turn_output


def test_apply_state_transition_delivers_notification_and_turn_delta(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2301")
    delivered: list[tuple[str, str]] = []
    ready = threading.Event()
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
    )
    session = {
        "info": info,
        "process": _HelperProcess(),
        "task": None,
        "last_output_time": time.time(),
        "buffer": "old output\nnew answer\n",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "old output\n",
        "output_length_at_send": len("old output\n"),
        "prev_state": "running",
        "last_send_time": 123.0,
    }
    mgr._sessions[1] = session

    def on_state(_sid, _old, _new, status):
        delivered.append(("state", status["last_output_preview"]))
        if len(delivered) == 2:
            ready.set()

    def on_turn(_sid, delta_text):
        delivered.append(("turn", delta_text))
        if len(delivered) == 2:
            ready.set()

    mgr.set_notify(on_state)
    mgr.set_turn_complete_notify(on_turn)

    try:
        new_state = mgr._apply_state_transition(
            1,
            session,
            "running",
            "completed",
            reset_send_states={"completed"},
        )

        assert new_state == "completed"
        assert ready.wait(timeout=1.0), "state transition callbacks were not delivered"
        assert delivered == [("state", "new answer"), ("turn", "new answer")]
        assert session["prev_state"] == "completed"
        assert session["last_notify_text"] == "old output\nnew answer\n"
        assert session["last_send_time"] == 0.0
    finally:
        mgr._event_queue.put(None)


def test_apply_state_transition_preserves_state_turn_then_watch_order(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2301b")
    delivered: list[tuple[str, str]] = []
    ready = threading.Event()
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
    )
    session = {
        "info": info,
        "process": _HelperProcess(),
        "task": None,
        "last_output_time": time.time(),
        "buffer": "old output\nnew answer\n",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "old output\n",
        "output_length_at_send": len("old output\n"),
        "prev_state": "running",
        "last_send_time": 123.0,
    }
    mgr._sessions[1] = session
    mgr._watchers[1] = {"telegram:brain_agent"}

    def on_state(_sid, _old, _new, status):
        delivered.append(("state", status["last_output_preview"]))
        if len(delivered) == 3:
            ready.set()

    def on_turn(_sid, delta_text):
        delivered.append(("turn", delta_text))
        if len(delivered) == 3:
            ready.set()

    def on_watch(_sid, text, _watchers):
        delivered.append(("watch", text))
        if len(delivered) == 3:
            ready.set()

    mgr.set_notify(on_state)
    mgr.set_turn_complete_notify(on_turn)
    mgr.set_watch_notify(on_watch)

    try:
        new_state = mgr._apply_state_transition(
            1,
            session,
            "running",
            "completed",
            reset_send_states={"completed"},
        )
        mgr._notify_watch(1, "stream delta")

        assert new_state == "completed"
        assert ready.wait(timeout=1.0), "ordered callbacks were not delivered"
        assert delivered == [
            ("state", "new answer"),
            ("turn", "new answer"),
            ("watch", "stream delta"),
        ]
    finally:
        mgr._event_queue.put(None)


def test_notify_clears_preview_when_session_is_watched(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2302")
    delivered: list[str] = []
    ready = threading.Event()
    mgr._sessions[1] = {"info": None}
    mgr._watchers[1] = {"telegram:brain_agent"}

    def fake_get_status(_sid):
        return {"last_output_preview": "original"}

    def on_state(_sid, _old, _new, status):
        delivered.append(status["last_output_preview"])
        ready.set()

    monkeypatch.setattr(mgr, "get_status", fake_get_status)
    mgr.set_notify(on_state)

    try:
        mgr._notify(1, "running", "error", preview_override="delta preview")

        assert ready.wait(timeout=1.0), "watched notification was not delivered"
        assert delivered == [""]
    finally:
        mgr._event_queue.put(None)


def test_safe_notify_helpers_swallow_callback_errors(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2303")

    mgr.set_notify(lambda *_args: (_ for _ in ()).throw(RuntimeError("notify failed")))
    mgr.set_watch_notify(lambda *_args: (_ for _ in ()).throw(RuntimeError("watch failed")))
    mgr.set_turn_complete_notify(lambda *_args: (_ for _ in ()).throw(RuntimeError("turn failed")))

    try:
        mgr._safe_notify(1, "running", "completed", {"last_output_preview": "delta"})
        mgr._safe_watch_notify(1, "delta output", {"telegram:brain_agent"})
        mgr._safe_turn_complete_notify(1, "delta output")
    finally:
        mgr._event_queue.put(None)


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        ("Header\nOne", "Header\nOne\nTwo", "Two\n"),
        ("One\nTwo", "Two\nThree", "Three\n"),
        ("One\nTwo", "Three\nFour", "Three\nFour\n"),
    ],
)
def test_tui_log_delta_returns_only_meaningful_new_lines(previous, current, expected):
    assert SessionManager._tui_log_delta(previous, current) == expected


def test_sync_external_session_id_and_preview_helpers(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2304")
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(tmp_path / "session.log"),
    )
    session = {"tui": True, "prev_cleaned": "clean screen", "buffer": "raw buffer"}

    try:
        mgr._sync_external_session_id(info, _HelperProcess(session_id="sess-1"))
        assert info.external_session_id == "sess-1"

        mgr._sync_external_session_id(info, _HelperProcess(session_id=None))
        assert info.external_session_id is None

        previous_active_at = info.last_active_at
        mgr._sync_session_preview(info, session, touch_active=False)
        assert info.last_output_preview == "clean screen"
        assert info.last_active_at == previous_active_at

        mgr._sync_session_preview(info, session, touch_active=True)
        assert info.last_active_at != previous_active_at
    finally:
        mgr._event_queue.put(None)


def test_detect_session_state_prefers_turn_output_for_non_tui_sessions(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2305")
    adapter = ToolAdapter(
        name="demo",
        command="demo",
        tui=False,
        patterns={
            "completed": [r"Task completed"],
            "running": [r"Searching files"],
        },
    )
    session = {
        "tui": False,
        "buffer": "Old answer\nTask completed\nSearching files\n",
        "prev_cleaned": "",
        "last_output_time": time.time(),
    }

    try:
        state = mgr._detect_session_state(
            session,
            _HelperProcess(turn_output="Searching files\n"),
            adapter,
        )
    finally:
        mgr._event_queue.put(None)

    assert state["state"] == "running"


def test_finalize_watched_session_stop_removes_snapshot_and_emits_final_delta(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2306")
    ready = threading.Event()
    delivered: list[tuple[str, str]] = []
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
        process_id=4321,
    )
    session = {
        "info": info,
        "process": _HelperProcess(running=False),
        "task": None,
        "last_output_time": time.time(),
        "buffer": "final answer\n",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": 0.0,
    }
    mgr._sessions[1] = session
    mgr.store.save_tui_snapshot(1, "old screen")

    def on_state(_sid, _old, _new, status):
        delivered.append(("state", status["state"]))
        if len(delivered) == 2:
            ready.set()

    def on_turn(_sid, delta_text):
        delivered.append(("turn", delta_text))
        if len(delivered) == 2:
            ready.set()

    mgr.set_notify(on_state)
    mgr.set_turn_complete_notify(on_turn)

    try:
        mgr._finalize_watched_session_stop(1, session, info, "running")

        assert ready.wait(timeout=1.0), "final stop notifications were not delivered"
        assert info.status == State.STOPPED
        assert info.process_id is None
        assert mgr.store.load_tui_snapshot(1) == ""
        assert delivered == [("state", "stopped"), ("turn", "final answer")]
    finally:
        mgr._event_queue.put(None)


class _ManagerTransportProc:
    def __init__(
        self,
        *,
        running: bool = True,
        screen: str = "",
        session_id: str | None = None,
        pid: int | None = None,
    ):
        self.running = running
        self.screen = screen
        self.session_id = session_id
        self.pid = pid
        self.started = False
        self.stopped = False
        self.sent_keys: list[str] = []
        self.sent_lines: list[str] = []
        self.interrupt_calls: list[object] = []

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        self.running = False

    def is_running(self):
        return self.running

    def interrupt(self, keys=None):
        self.interrupt_calls.append(keys)

    def get_screen(self):
        return self.screen

    def send(self, key):
        self.sent_keys.append(key)

    def sendline(self, text):
        self.sent_lines.append(text)

    def get_session_id(self):
        return self.session_id

    def set_session_id(self, session_id):
        self.session_id = session_id

    def get_pid(self):
        return self.pid


class _BrokenTransportProc:
    def start(self):
        return None

    def stop(self):
        return None

    def is_running(self):
        return True

    def interrupt(self):
        return None

    def get_screen(self):
        return ""

    def send(self, key):
        return None

    def get_session_id(self):
        return None

    def set_session_id(self, session_id):
        return None


def test_manager_send_state_helpers_snapshot_prime_and_restore(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2307")
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.IDLE,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        last_user_input="old task",
        log_path=str(tmp_path / "session.log"),
    )
    session = {
        "tui": True,
        "buffer": "raw buffer",
        "prev_cleaned": "clean output",
        "last_output_time": 12.0,
        "last_notify_text": "old preview",
        "output_length_at_send": 3,
        "prev_state": "idle",
        "last_send_time": 4.0,
    }

    try:
        snapshot = mgr._snapshot_send_state(session, info)

        mgr._prime_send_state(session, info, "new task")

        assert info.last_user_input == "new task"
        assert info.status == State.RUNNING
        assert session["last_notify_text"] == "clean output"
        assert session["output_length_at_send"] == len("clean output")
        assert session["prev_state"] == "running"
        assert session["last_send_time"] > 0

        mgr._restore_send_state(session, info, snapshot)

        assert info.last_user_input == "old task"
        assert info.status == State.IDLE
        assert info.last_active_at == "2026-03-18T23:00:01"
        assert session["last_output_time"] == 12.0
        assert session["last_notify_text"] == "old preview"
        assert session["output_length_at_send"] == 3
        assert session["prev_state"] == "idle"
        assert session["last_send_time"] == 4.0
    finally:
        mgr._event_queue.put(None)


def test_manager_send_logging_omits_input_body(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2310")
    proc = _ManagerTransportProc()
    send_calls: list[tuple[object, str, str]] = []

    class _Adapter:
        def send_message(self, proc_obj, text: str, state_text: str):
            send_calls.append((proc_obj, text, state_text))

    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.IDLE,
        created_at="2026-03-18T23:10:00",
        last_active_at="2026-03-18T23:10:00",
        log_path=str(tmp_path / "session.log"),
    )
    mgr._sessions[1] = {
        "info": info,
        "process": proc,
        "tool": "codex",
        "tool_adapter": _Adapter(),
        "tui": False,
        "buffer": "existing output",
        "rendered": "",
        "prev_cleaned": "",
        "last_output_time": 0.0,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "idle",
        "last_send_time": 0.0,
    }

    captured = {}

    def fake_debug(message, *args, **kwargs):
        captured["message"] = message
        captured["args"] = args
        captured["kwargs"] = kwargs

    monkeypatch.setattr(manager_module.logger, "debug", fake_debug)

    try:
        mgr.send(1, "very secret prompt")
    finally:
        mgr._event_queue.put(None)

    assert send_calls == [(proc, "very secret prompt", "existing output")]
    assert captured["message"] == "session %d input sent length=%d"
    assert captured["args"] == (1, len("very secret prompt"))
    assert "very secret prompt" not in str(captured)


def test_manager_command_argv_and_transport_validation():
    assert SessionManager._command_argv('python -c "print(1)"') == ["python", "-c", "print(1)"]
    assert SessionManager._command_argv('python "unterminated') == ["python", '"unterminated']

    with pytest.raises(TypeError, match="sendline"):
        SessionManager._ensure_transport(_BrokenTransportProc())


def test_start_cli_infers_tool_builds_command_and_drops_stopped_sessions(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2308")
    fake_proc = _ManagerTransportProc(pid=4321)
    fake_tool_adapter = ToolAdapter(name="codex", command="codex", tui=False)
    started_watchers: list[int] = []

    fake_tool_adapter.create_process = lambda command, cwd: fake_proc
    monkeypatch.setattr(manager_module, "get_adapter", lambda name: object() if name == "codex" else None)
    monkeypatch.setattr(manager_module, "get_tool_adapter", lambda tool: fake_tool_adapter if tool == "codex" else None)
    monkeypatch.setattr(manager_module, "build_command", lambda tool_name, extra_args=None: f"{tool_name} --full-auto")
    monkeypatch.setattr(mgr, "_start_watcher", lambda sid: started_watchers.append(sid))

    mgr._sessions[99] = {
        "info": SessionInfo(
            id=99,
            command="old",
            cwd=str(tmp_path),
            status=State.STOPPED,
            created_at="2026-03-18T20:00:00",
            last_active_at="2026-03-18T20:00:01",
            log_path=str(logs_dir / "old.log"),
        ),
        "process": _ManagerTransportProc(running=False),
    }

    try:
        sid = mgr.start_cli("codex", str(tmp_path))

        assert sid == 1
        assert fake_proc.started is True
        assert started_watchers == [1]
        assert 99 not in mgr._sessions
        assert mgr._sessions[1]["info"].command == "codex --full-auto"
        assert mgr._sessions[1]["info"].tool == "codex"
        assert mgr._sessions[1]["info"].process_id == 4321
        assert mgr._sessions[1]["tool_adapter"] is fake_tool_adapter
    finally:
        mgr._event_queue.put(None)


def test_start_cli_rejects_when_session_limit_reached(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2308")
    monkeypatch.setattr(manager_module, "MAX_SESSIONS", 2)

    mgr._sessions[1] = {
        "info": SessionInfo(
            id=1,
            command="codex",
            cwd=str(tmp_path),
            status=State.RUNNING,
            created_at="2026-03-18T20:00:00",
            last_active_at="2026-03-18T20:00:01",
            log_path=str(logs_dir / "s1.log"),
        ),
        "process": _ManagerTransportProc(running=True),
    }
    mgr._sessions[2] = {
        "info": SessionInfo(
            id=2,
            command="codex",
            cwd=str(tmp_path),
            status=State.RUNNING,
            created_at="2026-03-18T20:00:00",
            last_active_at="2026-03-18T20:00:01",
            log_path=str(logs_dir / "s2.log"),
        ),
        "process": _ManagerTransportProc(running=True),
    }

    try:
        with pytest.raises(RuntimeError, match="Too many sessions"):
            mgr.start_cli("codex", str(tmp_path))
    finally:
        mgr._event_queue.put(None)


def test_start_cli_cleans_up_process_when_watcher_setup_fails(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2309")
    fake_proc = _ManagerTransportProc()

    monkeypatch.setattr(manager_module, "get_adapter", lambda name: None)
    monkeypatch.setattr(manager_module, "get_tool_adapter", lambda tool: None)
    monkeypatch.setattr(manager_module, "CLIProcess", lambda command, cwd: fake_proc)
    monkeypatch.setattr(mgr, "_start_watcher", lambda sid: (_ for _ in ()).throw(RuntimeError("watch failed")))

    try:
        with pytest.raises(RuntimeError, match="watch failed"):
            mgr.start_cli("python demo.py", str(tmp_path))

        assert fake_proc.started is True
        assert fake_proc.stopped is True
        assert mgr._sessions == {}
    finally:
        mgr._event_queue.put(None)


def test_start_cli_preserves_original_setup_error_when_rollback_stop_fails(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2310")

    class _FailingStopTransportProc(_ManagerTransportProc):
        def stop(self):
            super().stop()
            raise RuntimeError("stop cleanup failed")

    fake_proc = _FailingStopTransportProc()

    monkeypatch.setattr(manager_module, "get_adapter", lambda name: None)
    monkeypatch.setattr(manager_module, "get_tool_adapter", lambda tool: None)
    monkeypatch.setattr(manager_module, "CLIProcess", lambda command, cwd: fake_proc)
    monkeypatch.setattr(mgr, "_start_watcher", lambda sid: (_ for _ in ()).throw(RuntimeError("watch failed")))

    try:
        with pytest.raises(RuntimeError, match="watch failed"):
            mgr.start_cli("python demo.py", str(tmp_path))

        assert fake_proc.started is True
        assert fake_proc.stopped is True
        assert mgr._sessions == {}
    finally:
        mgr._event_queue.put(None)


def test_send_and_send_key_mark_session_stopped_when_process_is_not_running(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2311")
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
    )
    mgr._sessions[1] = {
        "info": info,
        "process": _ManagerTransportProc(running=False),
        "task": None,
        "last_output_time": time.time(),
        "buffer": "",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "idle",
        "last_send_time": 0.0,
    }

    try:
        with pytest.raises(RuntimeError, match="not running"):
            mgr.send(1, "hello")
        assert info.status == State.STOPPED

        info.status = State.RUNNING
        with pytest.raises(RuntimeError, match="not running"):
            mgr.send_key(1, "enter")
        assert info.status == State.STOPPED
    finally:
        mgr._event_queue.put(None)


def test_interrupt_accessors_and_runtime_summary_cover_manager_core_paths(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2311")

    class _CliProcLike(_ManagerTransportProc):
        pass

    cli_proc = _CliProcLike(running=True, screen="raw screen")
    non_cli_proc = _ManagerTransportProc(running=False, screen="")
    monkeypatch.setattr(manager_module, "CLIProcess", _CliProcLike)

    mgr._sessions[1] = {
        "info": SessionInfo(
            id=1,
            command="bash",
            cwd=str(tmp_path),
            status=State.RUNNING,
            created_at="2026-03-18T23:00:00",
            last_active_at="2026-03-18T23:00:01",
            log_path=str(logs_dir / "bash.log"),
        ),
        "process": cli_proc,
        "task": None,
        "last_output_time": time.time(),
        "buffer": "alpha\x1b[31mbeta\n",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "bash",
        "tool_adapter": ToolAdapter(name="bash", command="bash", tui=False, interrupt_keys=["esc", "esc"]),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": 0.0,
    }
    mgr._sessions[2] = {
        "info": SessionInfo(
            id=2,
            command="codex",
            cwd=str(tmp_path),
            status=State.IDLE,
            created_at="2026-03-18T23:00:00",
            last_active_at="2026-03-18T23:00:01",
            log_path=str(logs_dir / "missing.log"),
        ),
        "process": non_cli_proc,
        "task": None,
        "last_output_time": time.time(),
        "buffer": "plain\x1b[32m text\n",
        "rendered": "",
        "prev_cleaned": "clean preview",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=True),
        "tui": True,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "idle",
        "last_send_time": 0.0,
    }

    try:
        mgr.interrupt(1)
        mgr.interrupt(2)

        assert cli_proc.interrupt_calls == [["esc", "esc"]]
        assert non_cli_proc.interrupt_calls == [None]
        assert mgr.get_output(1) == "alphabeta"
        assert mgr.get_output(2) == "clean preview"
        assert mgr.get_screen(1) == "raw screen"
        assert mgr.get_screen(2) == "clean preview"
        assert mgr.get_session(1)["id"] == 1
        assert [session["tool"] for session in mgr.list_sessions()] == ["bash", "codex"]
        assert mgr.get_runtime_summary() == {"total_sessions": 2, "running_sessions": 1}
        assert mgr.get_logs(2) == ""
    finally:
        mgr._event_queue.put(None)


def test_stop_restart_and_kill_cover_lifecycle_helpers(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2312")

    class _CancelRaises:
        def cancel(self):
            raise RuntimeError("cancel failed")

    info = SessionInfo(
        id=1,
        command="codex --full-auto",
        cwd=str(tmp_path),
        tool="codex",
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
        process_id=111,
    )
    mgr._sessions[1] = {
        "info": info,
        "process": _ManagerTransportProc(running=True, session_id="thread-1"),
        "task": _CancelRaises(),
        "last_output_time": time.time(),
        "buffer": "",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": 0.0,
    }
    mgr._watchers[1] = {"codecli"}

    stop_calls: list[int] = []
    start_calls: list[tuple[str, str, str | None]] = []
    delete_calls: list[int] = []

    real_stop = mgr.stop
    monkeypatch.setattr(mgr.store, "delete", lambda sid: delete_calls.append(sid))

    try:
        real_stop(1)
        assert mgr._sessions[1]["info"].status == State.STOPPED
        assert mgr._sessions[1]["info"].process_id is None
        assert mgr._watchers == {}

        monkeypatch.setattr(mgr, "stop", lambda sid: stop_calls.append(sid))
        monkeypatch.setattr(
            mgr,
            "start_cli",
            lambda command, cwd, tool=None: start_calls.append((command, cwd, tool)) or 5,
        )

        restarted = mgr.restart(1)
        assert restarted == 5
        assert stop_calls == [1]
        assert start_calls == [("codex --full-auto", str(tmp_path), "codex")]

        monkeypatch.setattr(mgr, "stop", lambda sid: stop_calls.append(100 + sid))
        mgr.kill(1)
        assert stop_calls[-1] == 101
        assert 1 not in mgr._sessions
        assert delete_calls == [1]
    finally:
        mgr._event_queue.put(None)


def test_watcher_refresh_info_pid_and_session_output_text_helpers(tmp_path, monkeypatch):
    mgr, _, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2313")
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(tmp_path / "session.log"),
    )

    class ProcWithPid:
        def get_pid(self):
            return 987

    try:
        mgr._refresh_info_pid(info, ProcWithPid())
        assert info.process_id == 987
        assert mgr._session_output_text({"tui": False, "buffer": "raw", "prev_cleaned": "clean"}) == "raw"
        assert mgr._session_output_text({"tui": True, "buffer": "raw", "prev_cleaned": "clean"}) == "clean"
        mgr._sync_external_session_id(info, object())
        assert info.external_session_id is None
    finally:
        mgr._event_queue.put(None)


def test_non_tui_watcher_writes_log_updates_state_and_adjusts_trimmed_baseline(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2314")
    output_text = "x" * 20 + " done\x1b[31m!\n"

    class NonTuiProc:
        def __init__(self):
            self.running = True
            self.read_count = 0

        def is_running(self):
            return self.running

        def read(self, timeout=0.1):
            self.read_count += 1
            if self.read_count == 1:
                self.running = False
                return output_text
            return ""

        def get_screen(self):
            return ""

        def get_pid(self):
            return 654

        def get_session_id(self):
            return "thread-9"

        def set_session_id(self, session_id):
            return None

    proc = NonTuiProc()
    log_path = logs_dir / "session.log"
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(log_path),
    )
    session = {
        "info": info,
        "process": proc,
        "task": None,
        "last_output_time": 1.0,
        "buffer": "a" * 1990,
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(
            name="codex",
            command="codex",
            tui=False,
            patterns={"completed": [r"done"]},
        ),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 50,
        "prev_state": "running",
        "last_send_time": 0.0,
    }
    mgr._sessions[1] = session
    transitions: list[tuple[str, str]] = []

    def fake_apply(_sid, _session, prev_state, new_state, *, reset_send_states):
        transitions.append((prev_state, new_state))
        _session["prev_state"] = new_state
        return new_state

    monkeypatch.setattr(mgr, "_apply_state_transition", fake_apply)

    asyncio.run(mgr._watch(1))

    assert transitions == [("running", "completed")]
    assert "done!" in log_path.read_text(encoding="utf-8")
    assert info.external_session_id == "thread-9"
    assert info.status == State.STOPPED
    assert info.process_id is None
    trimmed = (1990 + len(output_text)) - 2000
    assert session["output_length_at_send"] == max(0, 50 - trimmed)


def test_tui_watcher_skips_duplicate_snapshot_notifications(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2315")

    class TuiProc:
        def __init__(self):
            self.running = True
            self.read_count = 0

        def is_running(self):
            return self.running

        def read(self, timeout=0.1):
            self.read_count += 1
            if self.read_count >= 1:
                self.running = False
            return ""

        def get_screen(self):
            return "new screen"

        def get_pid(self):
            return None

        def get_session_id(self):
            return None

        def set_session_id(self, session_id):
            return None

    proc = TuiProc()
    info = SessionInfo(
        id=1,
        command="cursor",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
    )
    session = {
        "info": info,
        "process": proc,
        "task": None,
        "last_output_time": 0.0,
        "buffer": "",
        "rendered": "",
        "prev_cleaned": "old screen",
        "tool": "cursor",
        "tool_adapter": ToolAdapter(name="cursor", command="cursor", tui=True),
        "tui": True,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": 10.0,
    }
    mgr._sessions[1] = session
    apply_calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        session["tool_adapter"],
        "process_output",
        lambda raw, previous: ("new screen", True),
    )
    monkeypatch.setattr(
        session["tool_adapter"],
        "detect_state",
        lambda cleaned, alive, last_output_time: {
            "state": "completed",
            "subtype": "task_done",
            "display_text": "done",
        },
    )
    monkeypatch.setattr(mgr.store, "load_tui_snapshot", lambda sid: "new screen")
    monkeypatch.setattr(mgr.store, "save_tui_snapshot", lambda sid, content: (_ for _ in ()).throw(AssertionError("should not save snapshot")))
    monkeypatch.setattr(
        mgr,
        "_apply_state_transition",
        lambda *_args, **_kwargs: apply_calls.append(("called", "called")) or "completed",
    )
    time_values = iter([100.0, 100.0, 100.2])
    monkeypatch.setattr("cli_orchestrator.manager_features.watcher.time.time", lambda: next(time_values))

    asyncio.run(mgr._watch(1))

    assert apply_calls == []
    assert session["prev_state"] == "running"


def test_watcher_pushes_watch_delta_and_handles_iteration_errors(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2316")

    class WatchProc:
        def __init__(self):
            self.running = True
            self.read_count = 0

        def is_running(self):
            return self.running

        def read(self, timeout=0.1):
            self.read_count += 1
            if self.read_count == 1:
                return "alpha\nbeta\n"
            if self.read_count == 2:
                self.running = False
                raise RuntimeError("loop error")
            return ""

        def get_screen(self):
            return ""

        def get_pid(self):
            return None

        def get_session_id(self):
            return None

        def set_session_id(self, session_id):
            return None

    proc = WatchProc()
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
    )
    session = {
        "info": info,
        "process": proc,
        "task": None,
        "last_output_time": 0.0,
        "buffer": "",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": 99.5,
    }
    mgr._sessions[1] = session
    pushes: list[str] = []

    monkeypatch.setattr(mgr, "is_watched", lambda sid: True)
    monkeypatch.setattr(mgr, "_notify_watch", lambda sid, text: pushes.append(text))
    monkeypatch.setattr(
        session["tool_adapter"],
        "detect_state",
        lambda cleaned, alive, last_output_time: {
            "state": "running",
            "subtype": "processing",
            "display_text": "running",
        },
    )
    time_values = iter([103.5, 103.5, 103.7, 107.1, 107.1, 107.3])
    monkeypatch.setattr("cli_orchestrator.manager_features.watcher.time.time", lambda: next(time_values))

    asyncio.run(mgr._watch(1))

    assert pushes == ["alpha\nbeta\n"]


def test_watcher_fatal_error_finalizes_session_and_stops_live_process(tmp_path, monkeypatch):
    mgr, logs_dir, _ = _make_test_manager(tmp_path, monkeypatch, boot_ts="0318-2317")

    class FatalProc:
        def __init__(self):
            self.running = True
            self.stop_called = False

        def is_running(self):
            return self.running

        def read(self, timeout=0.1):
            return ""

        def get_screen(self):
            return ""

        def get_pid(self):
            return None

        def get_session_id(self):
            return None

        def set_session_id(self, session_id):
            return None

        def stop(self):
            self.stop_called = True
            self.running = False

    proc = FatalProc()
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T23:00:00",
        last_active_at="2026-03-18T23:00:01",
        log_path=str(logs_dir / "session.log"),
    )
    mgr._sessions[1] = {
        "info": info,
        "process": proc,
        "task": None,
        "last_output_time": 0.0,
        "buffer": "",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "codex",
        "tool_adapter": ToolAdapter(name="codex", command="codex", tui=False),
        "tui": False,
        "last_notify_text": "",
        "output_length_at_send": 0,
        "prev_state": "running",
        "last_send_time": 0.0,
    }
    finalized: list[str] = []

    monkeypatch.setattr(mgr, "_finalize_watched_session_stop", lambda sid, session, info, prev_state: finalized.append(prev_state))

    async def boom(_delay):
        raise RuntimeError("sleep failed")

    monkeypatch.setattr("cli_orchestrator.manager_features.watcher.asyncio.sleep", boom)

    asyncio.run(mgr._watch(1))

    assert finalized == ["idle"]
    assert proc.stop_called is True
