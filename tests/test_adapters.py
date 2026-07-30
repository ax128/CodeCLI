import shlex

from cli_orchestrator import adapters


def test_build_command_adds_default_claude_launch_flags(monkeypatch):
    monkeypatch.setattr(adapters, "_load_cli_paths", lambda: {})

    command = adapters.build_command("claude")

    assert shlex.split(command) == [
        "claude",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash,WebFetch",
    ]


def test_build_command_adds_default_codex_launch_flags(monkeypatch):
    monkeypatch.setattr(adapters, "_load_cli_paths", lambda: {})

    command = adapters.build_command("codex")

    assert shlex.split(command) == ["codex", "--full-auto"]


def test_build_command_keeps_default_flags_when_cli_path_is_overridden(monkeypatch):
    monkeypatch.setattr(
        adapters,
        "_load_cli_paths",
        lambda: {"claude": "/opt/bin/claude-custom", "codex": "/opt/bin/codex-custom"},
    )

    claude_command = adapters.build_command("claude")
    codex_command = adapters.build_command("codex")

    assert shlex.split(claude_command) == [
        "/opt/bin/claude-custom",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash,WebFetch",
    ]
    assert shlex.split(codex_command) == ["/opt/bin/codex-custom", "--full-auto"]


def test_build_command_respects_cursor_cli_path_override(monkeypatch):
    monkeypatch.setattr(
        adapters,
        "_load_cli_paths",
        lambda: {"cursor": "cursor"},
    )

    command = adapters.build_command("cursor")

    assert shlex.split(command) == ["cursor"]
