import json
import subprocess
from collections import deque

import pexpect

from cli_orchestrator import process as process_module
from cli_orchestrator.process import (
    CLIProcess,
    ClaudeSessionProcess,
    CodexSessionProcess,
    CursorSessionProcess,
    OpenCodeSessionProcess,
    _BaseJsonSessionProcess,
    _command_exists,
    _json_object,
)


class FakeCliSpawn:
    def __init__(self):
        self.sent: list[str] = []
        self.lines: list[str] = []
        self.kill_calls: list[int] = []
        self.terminate_calls: list[bool] = []
        self.alive = True
        self.pid = 321
        self.read_values: list[object] = []

    def isalive(self):
        return self.alive

    def send(self, data):
        self.sent.append(data)

    def sendline(self, text):
        self.lines.append(text)

    def kill(self, sig):
        self.kill_calls.append(sig)

    def terminate(self, force=False):
        self.terminate_calls.append(force)
        if force:
            self.alive = False
        return force

    def read_nonblocking(self, size, timeout):
        value = self.read_values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class DummyJsonProcess(_BaseJsonSessionProcess):
    _executable_label = "Dummy"

    def __init__(self):
        super().__init__("dummy", ".")
        self.runs: list[str] = []
        self.raise_error = False

    def _run_prompt(self, prompt: str) -> None:
        self.runs.append(prompt)
        if self.raise_error:
            raise RuntimeError("boom")
        self._emit(f"ran:{prompt}\n")

    def _build_run_argv(self, prompt: str) -> list[str]:
        return ["dummy", prompt]

    def _format_event(self, line: str) -> str:
        return line


class FakeWaitProc:
    def __init__(self, *, result=None, error: Exception | None = None):
        self.result = result
        self.error = error
        self.wait_calls: list[object] = []

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if timeout is None and isinstance(self.error, TypeError):
            return self.result
        if self.error is not None:
            raise self.error
        return self.result


class FakeRequestProc:
    def __init__(self, *, returncode=None, pid=111):
        self.returncode = returncode
        self.pid = pid
        self.terminated = False
        self.killed = False
        self.wait_calls: list[object] = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakeNoKillRequestProc:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.terminated = True


def test_process_basic_helpers_handle_paths_json_and_messages(monkeypatch):
    monkeypatch.setattr(process_module.os.path, "exists", lambda path: path == "/tmp/demo")
    monkeypatch.setattr(process_module.shutil, "which", lambda executable: "/usr/bin/demo" if executable == "demo" else None)

    assert _command_exists("/tmp/demo") is True
    assert _command_exists("/tmp/missing") is False
    assert _command_exists("demo") is True
    assert _command_exists("missing") is False

    assert _json_object('{"ok": 1}') == {"ok": 1}
    assert _json_object('["x"]') == {}
    assert _json_object("{broken") == {}

    assert DummyJsonProcess._display_path("/tmp/work/file.txt") == "file.txt"
    assert DummyJsonProcess._display_path("/tmp/work/dir/") == "dir"
    assert DummyJsonProcess._display_path("  ") == ""

    assert DummyJsonProcess._coerce_message("hello") == "hello"
    assert DummyJsonProcess._coerce_message({"message": "nested"}) == "nested"
    assert DummyJsonProcess._coerce_message({"x": 1}) == '{"x": 1}'
    assert DummyJsonProcess._coerce_message(None) == ""
    assert DummyJsonProcess._coerce_message(7) == "7"


def test_cli_process_key_input_read_interrupt_and_stop(monkeypatch):
    fake_proc = FakeCliSpawn()
    fake_proc.read_values = [b"hello", pexpect.TIMEOUT("timeout"), pexpect.EOF("eof"), RuntimeError("boom")]
    sleeps: list[float] = []

    monkeypatch.setattr(process_module.time, "sleep", sleeps.append)

    proc = CLIProcess("demo", ".")
    proc.proc = fake_proc

    proc.send("enter")
    proc.send("raw-text")
    proc.sendline("line one")
    proc.clear_input(["ctrl+c", "missing", "esc"])
    proc.send_tui("x" * 40, submit=True, submit_delay=0.2)

    assert proc.get_pid() == 321
    assert proc.read() == "hello"
    assert proc.read() == ""
    assert proc.read() == ""
    assert proc.read() == ""
    assert proc.send("ignored") is None
    assert fake_proc.sent[:2] == ["\r", "raw-text"]
    assert fake_proc.lines == ["line one"]
    assert fake_proc.sent[2:4] == ["\x03", "\x1b"]
    assert fake_proc.sent[4:7] == ["x" * 32, "x" * 8, "\r"]

    proc.interrupt(keys=["enter", "esc"])
    proc.interrupt()
    assert fake_proc.kill_calls == [process_module.signal.SIGINT]

    proc.stop()
    assert fake_proc.terminate_calls == [False, True]
    assert proc.proc is None
    assert sleeps == [0.05, 0.05, 0.03, 0.2, 0.1, 0.1]


def test_cli_process_handles_screen_and_idle_edge_cases():
    proc = CLIProcess("demo", ".")

    assert proc.get_pid() is None
    assert proc.read() == ""
    assert proc.is_running() is False
    assert proc.get_screen() == ""

    class BrokenScreen:
        @property
        def display(self):
            raise RuntimeError("screen failed")

    proc.screen = BrokenScreen()
    assert proc.get_screen() == ""


def test_base_json_send_queue_and_drain_pending_inputs():
    proc = DummyJsonProcess()
    proc._alive = True
    proc._prompt_running = True

    proc.send_tui("queued task")

    assert proc._pending_input == "queued task"
    assert list(proc._pending_inputs) == ["queued task"]
    assert "queued: 1 pending" in proc.read(timeout=0)

    proc._pending_inputs = deque(["second"])
    proc._pending_input = "second"
    proc._prompt_running = True

    proc._run_prompt_and_drain("first")

    assert proc.runs == ["first", "second"]
    assert proc._pending_input is None
    assert proc._prompt_running is False
    assert proc.get_turn_output() == "ran:first\nran:second\n"


def test_base_json_handles_prompt_failures_and_interrupt_stop():
    proc = DummyJsonProcess()
    proc._alive = True
    proc.raise_error = True
    fake_request = FakeRequestProc(returncode=None)
    terminated: list[str] = []
    proc._request_proc = fake_request
    proc._terminate_request_proc = lambda child, reason: terminated.append(reason)

    proc._run_prompt_and_drain("first")

    output = proc.read(timeout=0)
    assert "Error: Dummy run failed: boom" in output
    assert terminated == ["Dummy prompt failure"]
    assert proc._prompt_running is False

    proc._request_proc = FakeRequestProc(returncode=None)
    proc.interrupt()
    assert "Interrupted current Dummy run" in proc.read(timeout=0)

    proc._pending_inputs.extend(["a", "b"])
    proc.stop()
    assert proc.is_running() is False
    assert list(proc._pending_inputs) == []
    assert proc._pending_input is None


def test_base_json_process_wait_spawn_terminate_and_finalize(monkeypatch):
    proc = DummyJsonProcess()
    proc._alive = True

    assert _BaseJsonSessionProcess._wait_request_proc(FakeWaitProc(result=7), timeout=0.5) == 7
    assert _BaseJsonSessionProcess._wait_request_proc(FakeWaitProc(result=8, error=TypeError("legacy")), timeout=0.5) == 8
    assert _BaseJsonSessionProcess._wait_request_proc(
        FakeWaitProc(error=subprocess.TimeoutExpired(cmd=["demo"], timeout=0.1)),
        timeout=0.1,
    ) is None

    monkeypatch.setattr(
        process_module.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("spawn failed")),
    )
    assert proc._spawn_request_proc(["demo"], launch_error_prefix="failed launch") is None
    assert "Error: failed launch: spawn failed" in proc.read(timeout=0)

    discarded = FakeRequestProc(returncode=None)
    proc._alive = False
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *args, **kwargs: discarded)
    terminated: list[str] = []
    proc._terminate_request_proc = lambda child, reason: terminated.append(reason)
    assert proc._spawn_request_proc(["demo"], launch_error_prefix="failed") is None
    assert terminated == ["discard Dummy request"]

    exited = FakeRequestProc(returncode=0)
    _BaseJsonSessionProcess._terminate_request_proc(exited, reason="already exited")
    assert exited.wait_calls == [0]

    no_kill = FakeNoKillRequestProc()
    monkeypatch.setattr(
        _BaseJsonSessionProcess,
        "_wait_request_proc",
        classmethod(lambda cls, child, timeout=None: None),
    )
    _BaseJsonSessionProcess._terminate_request_proc(no_kill, reason="no kill path")
    assert no_kill.terminated is True

    fin = DummyJsonProcess()
    fin._alive = True
    running = FakeRequestProc(returncode=2)
    fin._request_proc = running
    fin._finalize_request_proc(running, exit_error_prefix="dummy exited with status")
    assert "Error: dummy exited with status 2" in fin.read(timeout=0)
    assert fin._request_proc is None

    fin._alive = True
    interrupted = FakeRequestProc(returncode=2)
    fin._request_proc = interrupted
    fin._interrupted_procs.add(id(interrupted))
    fin._finalize_request_proc(interrupted, exit_error_prefix="ignored")
    assert fin.read(timeout=0) == ""


def test_claude_process_helpers_cover_prefix_summary_and_event_parsing():
    proc = ClaudeSessionProcess(
        "claude --print --verbose --include-partial-messages --permission-mode acceptEdits --allowedTools Bash --output-format stream-json --resume old --continue",
        ".",
    )

    assert proc._run_argv_prefix() == ["claude"]
    assert proc._build_run_argv("fix bug")[:3] == ["claude", "-p", "fix bug"]
    assert proc._summarize_tool_call("Read", '{"file_path":"/tmp/demo/README.md"}') == "Read README.md\n"
    assert proc._summarize_tool_call("Bash", '{"command":"pwd"}') == "Running pwd\n"
    assert (
        proc._summarize_tool_call(
            "Bash",
            json.dumps({"command": 'curl -H "Authorization: Bearer sk-123" https://example.com'}),
        )
        == 'Running curl -H "Authorization: Bearer <redacted>" https://example.com\n'
    )
    assert (
        proc._summarize_tool_call(
            "Bash",
            json.dumps({"command": "OPENAI_API_KEY=sk-123 python script.py"}),
        )
        == "Running OPENAI_API_KEY=<redacted> python script.py\n"
    )
    assert proc._summarize_tool_call("TodoWrite", "{}") == "Updating plan...\n"
    assert proc._summarize_tool_call("UnknownTool", "{}") == "Using UnknownTool\n"

    assert proc._handle_stream_event({"event": {"type": "message_start"}}) == "Thinking...\n"
    assert proc._handle_stream_event(
        {"event": {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "name": "Read"}}}
    ) == ""
    assert proc._handle_stream_event(
        {"event": {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"file_path":"/tmp/demo/app.py"}'}}}
    ) == ""
    assert proc._handle_stream_event({"event": {"type": "content_block_stop", "index": 0}}) == "Read app.py\n"
    assert proc._handle_stream_event(
        {"event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "hello"}}}
    ) == "hello"

    assert proc._format_event("not-json") == "not-json\n"
    assert proc._format_event(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"})) == ""
    assert proc.get_session_id() == "sess-1"
    assert proc._format_event(json.dumps({"type": "result", "is_error": False, "result": "hello"})) == "Task completed\n"
    assert proc._format_event(json.dumps({"type": "result", "is_error": True, "result": "failed"})) == "Error: failed\n"
    assert proc._format_event(json.dumps({"type": "error", "message": "boom"})) == "Error: boom\n"


def test_cursor_process_helpers_cover_text_paths_tools_and_results():
    proc = CursorSessionProcess("agent --resume old --continue", ".", session_id="existing")

    assert proc._run_argv_prefix() == ["agent"]
    assert proc._build_run_argv("ship it")[:3] == ["agent", "--resume", "existing"]
    assert proc._text_delta("hello", "hello world") == " world"
    assert proc._text_delta("mismatch", "world") == "world"
    assert proc._path_from_args({"path": "/tmp/demo/a.py"}) == "a.py"
    assert proc._path_from_args({"cwd": "/tmp/demo/work"}) == "work"
    assert proc._path_from_args({}) == ""
    assert proc._extract_assistant_text({"content": [{"type": "text", "text": "a"}, {"type": "code", "text": "b"}]}) == "a"
    assert proc._extract_assistant_text({"content": "bad"}) == ""
    assert proc._tool_payload({"tool_call": {"readToolCall": {"args": {"path": "/tmp/a.py"}}}}) == (
        "readToolCall",
        {"args": {"path": "/tmp/a.py"}},
    )
    assert proc._summarize_tool_call("shellToolCall", "started", {"command": "curl --token sk-123"}) == (
        "Running curl --token <redacted>\n"
    )

    started = {"subtype": "started", "call_id": "1", "tool_call": {"editToolCall": {"args": {"path": "/tmp/demo/a.py"}}}}
    completed = {"subtype": "completed", "call_id": "1", "tool_call": {"editToolCall": {"args": {"path": "/tmp/demo/a.py"}}}}
    assert proc._format_tool_event(started) == "Editing a.py\n"
    assert proc._format_tool_event(completed) == "Updated a.py\n"
    assert proc._format_tool_event(completed) == ""

    assert proc._format_event(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}})) == "hello"
    assert proc._format_event(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hello world"}]}})) == " world"
    assert proc._format_event(json.dumps({"type": "result", "is_error": False, "result": "hello world"})) == "Task completed\n"
    assert proc._format_event(json.dumps({"type": "result", "is_error": True, "result": "failed"})) == "Error: failed\n"
    assert proc._format_event(json.dumps({"type": "error", "message": "boom"})) == "Error: boom\n"


def test_opencode_process_formats_step_tool_text_and_error_events():
    proc = OpenCodeSessionProcess("opencode", ".")

    assert proc._build_run_argv("hello") == ["opencode", "run", "--format", "json", "hello"]
    proc.set_session_id("sess-1")
    assert proc._build_run_argv("hello") == ["opencode", "run", "--format", "json", "--session", "sess-1", "hello"]

    assert proc._format_event(json.dumps({"type": "step_start"})) == "Thinking...\n"
    assert proc._format_event(json.dumps({"type": "tool_use", "part": {"tool": "read"}})) == "Reading file...\n"
    assert proc._format_event(json.dumps({"type": "text", "part": {"type": "text", "text": "answer"}})) == "answer\n"
    assert proc._format_event(json.dumps({"type": "step_finish", "part": {"reason": "stop"}})) == "Done\n"
    assert proc._format_event(json.dumps({"type": "step_finish", "part": {"reason": "tool-calls"}})) == ""
    assert proc._format_event(json.dumps({"type": "step_finish", "part": {"reason": "cancelled"}})) == "Step finished: cancelled\n"
    assert proc._format_event(json.dumps({"type": "error", "message": "boom"})) == "Error: boom\n"
    assert proc._format_event(json.dumps(["not", "an", "object"])) == '["not", "an", "object"]\n'
    assert proc._format_event("plain line") == "plain line\n"


def test_codex_process_helpers_cover_item_and_event_formatting():
    proc = CodexSessionProcess("codex exec --json --full-auto --skip-git-repo-check", ".")

    assert proc._run_argv_prefix() == ["codex"]
    assert proc._build_run_argv("fix bug") == ["codex", "exec", "--json", "--full-auto", "--skip-git-repo-check", "fix bug"]
    assert proc._text_delta("hello", "hello world") == " world"
    assert proc._format_change({"path": "a.py", "kind": "add"}) == "Added a.py"
    assert proc._format_change({"path": "a.py", "kind": "delete"}) == "Deleted a.py"
    assert proc._format_change({"path": "a.py", "kind": "update"}) == "Updated a.py"
    assert proc._format_change({"path": "", "kind": "update"}) == ""

    assert proc._format_command_execution("item.started", "cmd1", {"command": "pwd"}) == "Running pwd\n"
    assert proc._format_command_execution("item.started", "cmd2", {}) == "Running command...\n"
    assert proc._format_command_execution("item.completed", "cmd1", {"command": "pwd", "exit_code": 0}) == "Ran pwd\n"
    assert (
        proc._format_command_execution("item.started", "cmd4", {"command": "curl --token sk-123"})
        == "Running curl --token <redacted>\n"
    )
    assert (
        proc._format_command_execution("item.completed", "cmd4", {"command": "curl --token sk-123", "exit_code": 0})
        == "Ran curl --token <redacted>\n"
    )
    assert (
        proc._format_command_execution("item.completed", "cmd5", {"command": "curl --token sk-123", "exit_code": 2})
        == "Command failed (2): curl --token <redacted>\n"
    )
    assert proc._format_command_execution("item.completed", "cmd3", {"exit_code": 2}) == "Command failed (2)\n"
    assert proc._format_file_change("files1", {"changes": [{"path": "a.py", "kind": "update"}]}) == "Updated a.py\n"
    assert proc._format_file_change("files2", {}) == "Applied file changes\n"
    assert proc._format_mcp_tool_call("item.started", "mcp1", {"server": "fs", "tool": "read"}) == "Using MCP tool fs.read\n"
    assert proc._format_mcp_tool_call("item.completed", "mcp2", {"error": "denied"}) == "MCP tool failed: denied\n"
    assert proc._format_web_search("item.started", "web1", {"query": "pytest"}) == "Searching the web: pytest\n"
    assert proc._format_web_search("item.completed", "web2", {"query": "pytest"}) == "Searched the web: pytest\n"
    assert proc._format_collab_tool_call("item.started", "collab1", {"tool": "researcher"}) == "Calling collaborative agent researcher\n"
    assert proc._format_todo_list("item.started", "todo1") == "Updating plan...\n"
    assert proc._format_item_event("item.started", {"id": "err1", "type": "error", "message": "boom"}) == "Error: boom\n"
    assert proc._format_item_event("item.started", {"id": "web3", "type": "web_search", "query": "ai"}) == "Searching the web: ai\n"
    assert proc._format_item_event("item.started", {"id": "x", "type": "file_change"}) == "Applying file changes...\n"

    assert proc._format_event(json.dumps({"type": "thread.started", "thread_id": "thread-1"})) == ""
    assert proc.get_session_id() == "thread-1"
    assert proc._format_event(json.dumps({"type": "turn.started"})) == "Thinking...\n"
    assert proc._format_event(json.dumps({"type": "item.completed", "item": {"id": "msg1", "type": "agent_message", "text": "hello"}})) == "hello\n"
    assert proc._format_event(json.dumps({"type": "turn.completed"})) == "Completed.\n"
    assert proc._format_event(json.dumps({"type": "turn.failed", "error": "denied"})) == "Error: denied\n"
    assert proc._format_event(json.dumps({"type": "error", "message": "boom"})) == "Error: boom\n"
    assert proc._format_event("plain line") == "plain line\n"
