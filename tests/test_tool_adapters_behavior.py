import re

import pytest

from cli_orchestrator.process import ClaudeSessionProcess, CodexSessionProcess, OpenCodeSessionProcess
from cli_orchestrator.tools import (
    ToolAdapter,
    _build_compiled_patterns,
    get_all_adapters,
    get_tool_adapter,
    list_tool_names,
)
from cli_orchestrator.tools.claude import ClaudeAdapter
from cli_orchestrator.tools.codex import CodexAdapter
from cli_orchestrator.tools.opencode import OpenCodeAdapter


class FakeProc:
    def __init__(self):
        self.clear_calls = []
        self.tui_calls = []
        self.lines = []
        self.hooks = []

    def clear_input(self, keys):
        self.clear_calls.append(list(keys))

    def send_tui(self, text, submit_delay):
        self.tui_calls.append((text, submit_delay))

    def sendline(self, text):
        self.lines.append(text)


class HookedToolAdapter(ToolAdapter):
    def pre_send_hook(self, proc, text: str, state_text: str) -> None:
        proc.hooks.append((text, state_text))


def test_tool_registry_exposes_known_adapters():
    names = list_tool_names()
    adapters = get_all_adapters()

    assert "claude" in names
    assert "codex" in names
    assert "opencode" in names
    assert get_tool_adapter("claude") is adapters["claude"]
    assert get_tool_adapter("missing") is None


def test_base_tool_adapter_filters_sends_and_formats_notifications(monkeypatch):
    adapter = HookedToolAdapter(
        name="demo",
        command="demo",
        clear_keys=["esc"],
        submit_delay=0.25,
        chrome_patterns=[re.compile(r"^skip me$")],
        patterns={"completed": [r"all done"], "custom": [r"ignored"]},
    )
    proc = FakeProc()

    monkeypatch.setattr("cli_orchestrator.tools.time.time", lambda: 100.0)
    compiled = _build_compiled_patterns(adapter.patterns)
    cleaned, changed = adapter.process_output("skip me\n%%%%\nhello world\n", "")
    stopped = adapter.detect_state("anything", False, 0)
    running = adapter.detect_state("", True, 99.0)
    completed = adapter.detect_state("all done", True, 0)

    adapter.send_message(proc, "ship it", "idle")
    adapter.tui = False
    adapter.send_message(proc, "plain text", "idle")

    assert cleaned == "hello world"
    assert changed is True
    assert "custom" not in {state.value for state in compiled}
    assert stopped["state"] == "stopped"
    assert running["state"] == "running"
    assert completed["state"] == "completed"
    assert proc.hooks == [("ship it", "idle")]
    assert proc.clear_calls == [["esc"]]
    assert proc.tui_calls == [("ship it", 0.25)]
    assert proc.lines == ["plain text"]
    assert adapter.clean_output("skip me\nok") == "ok"
    assert adapter.format_notification(7, "completed", "done") == "✅ [Demo #7] completed\ndone"
    assert adapter.supports_json_mode() is False
    with pytest.raises(NotImplementedError):
        adapter.json_command("prompt", ".")


def test_claude_adapter_builds_json_command_and_cleans_output():
    adapter = ClaudeAdapter()

    command = adapter.json_command("fix bug", ".")
    cleaned = adapter.clean_output("? for shortcuts\n0 tokens\nAnswer line\n%%%%\n")

    assert adapter.supports_json_mode() is True
    assert isinstance(adapter.create_process("claude", "."), ClaudeSessionProcess)
    assert command[:4] == ["claude", "-p", "fix bug", "--output-format"]
    assert "--include-partial-messages" in command
    assert "--allowedTools" in command
    assert cleaned == "Answer line"


def test_codex_adapter_builds_json_command_and_cleans_output():
    adapter = CodexAdapter()

    command = adapter.json_command("fix bug", ".")
    cleaned = adapter.clean_output("Ask anything\nmodel: gpt-5\nAnswer line\n%%%%\n")

    assert adapter.supports_json_mode() is True
    assert isinstance(adapter.create_process("codex", "."), CodexSessionProcess)
    assert command == ["codex", "exec", "--json", "--full-auto", "--skip-git-repo-check", "fix bug"]
    assert cleaned == "Answer line"


def test_opencode_adapter_cleans_output_and_detects_states(monkeypatch):
    adapter = OpenCodeAdapter()

    cleaned = adapter.clean_output("⌬ OpenCode 1.0\nAnswer 8,749 2% ($0.00)\n%%%%\n")
    processed, changed = adapter.process_output(
        "Build GPT-5.4 agentop\nAnswer 8,749 2% ($0.00)\n",
        "",
    )

    monkeypatch.setattr("cli_orchestrator.tools.opencode.time.time", lambda: 100.0)
    completed = adapter.detect_state("Thinking...\nintermediate\nDone", True, 99.0)
    running = adapter.detect_state("some output", True, 96.0)
    idle = adapter.detect_state("some output", True, 90.0)
    stopped = adapter.detect_state("Done", False, 0)

    assert adapter.supports_json_mode() is True
    assert isinstance(adapter.create_process("opencode", "."), OpenCodeSessionProcess)
    assert adapter.json_command("fix bug", ".") == ["opencode", "run", "--format", "json", "fix bug"]
    assert cleaned == "Answer"
    assert processed == "Answer"
    assert changed is True
    assert completed["state"] == "completed"
    assert running["state"] == "running"
    assert idle["state"] == "idle"
    assert stopped["state"] == "stopped"
