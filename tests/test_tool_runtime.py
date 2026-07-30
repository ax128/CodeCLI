import json
from datetime import datetime, timedelta
from types import MethodType

import pytest

from cli_orchestrator import manager as manager_module
from cli_orchestrator.chat import Chat
from cli_orchestrator.models import SessionInfo, State
from cli_orchestrator.store import SessionStore
from cli_orchestrator.tool_runtime import (
    tool_action_from_input,
    tool_kind_from_action,
    tool_next_suggested_commands,
    tool_next_suggested_reason,
)


class ToolRuntimeFakeManager:
    def __init__(self):
        self.status_state = "idle"
        self.status_display_text = "ready"
        self.sent_messages = []

    def set_notify(self, callback):
        self.notify = callback

    def set_watch_notify(self, callback):
        self.watch_notify = callback

    def set_turn_complete_notify(self, callback):
        self.turn_complete_notify = callback

    def set_loop(self, loop):
        self.loop = loop

    def restore_sessions(self):
        return []

    def send(self, session_id, text):
        self.sent_messages.append((session_id, text))

    def get_status(self, sid):
        return {
            "session_id": sid,
            "command": "codex",
            "cwd": ".",
            "tool": "codex",
            "running": True,
            "state": self.status_state,
            "session_state": "ready",
            "turn_state": "completed",
            "subtype": None,
            "display_text": self.status_display_text,
            "last_user_input": "",
            "last_output_preview": "",
            "updated_at": "",
        }


def make_tool_chat(tmp_path, config_overrides=None):
    config = {"default_channel": {"default": "tool"}, "channels": {"telegram": {}}, "cli_path": {}}
    if config_overrides:
        config.update(config_overrides)
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(config),
        encoding="utf-8",
    )
    chat = Chat(config_path=str(config_path), boot_ts="tool-test")
    chat.__dict__["mgr"] = ToolRuntimeFakeManager()
    return chat


class FakeRestoredToolProcess:
    def __init__(self):
        self.session_id = None

    def is_running(self):
        return True

    def get_screen(self):
        return ""

    def send(self, key):
        return None

    def sendline(self, text):
        return None

    def start(self):
        return None

    def stop(self):
        return None

    def interrupt(self):
        return None

    def get_session_id(self):
        return self.session_id

    def set_session_id(self, session_id):
        self.session_id = session_id


def make_restored_tool_chat(tmp_path, monkeypatch, *, output_mode="stream"):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    cwd = tmp_path / "workspace"
    cwd.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    old_store = SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100")
    now = datetime.now()
    old_store.save(
        SessionInfo(
            id=5,
            command="codex",
            cwd=str(cwd),
            tool="codex",
            status=State.RUNNING,
            output_mode=output_mode,
            output_mode_explicit=True,
            created_at=(now - timedelta(minutes=20)).isoformat(timespec="seconds"),
            last_active_at=(now - timedelta(minutes=5)).isoformat(timespec="seconds"),
            external_session_id="codex_tool_restore",
            log_path=str(logs_dir / "old.log"),
        )
    )

    config = {"default_channel": {"default": "tool"}, "channels": {"telegram": {}}, "cli_path": {}}
    config_path = tmp_path / "codecli.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    chat = Chat(config_path=str(config_path), boot_ts="tool-test")

    def fake_start_cli(self, command, cwd, tool=None):
        sid = self._next_id
        self._next_id += 1
        self._sessions[sid] = {
            "info": SessionInfo(
                id=sid,
                command=command,
                cwd=cwd,
                tool=tool,
                status=State.STARTING,
                created_at="2026-03-11T12:00:00",
                last_active_at="2026-03-11T12:00:00",
                log_path=str(logs_dir / f"restored_{sid}.log"),
            ),
            "process": FakeRestoredToolProcess(),
            "task": None,
            "last_output_time": 0.0,
            "buffer": "",
            "rendered": "",
            "prev_cleaned": "",
            "tool": tool,
            "tool_adapter": None,
            "tui": False,
            "last_notify_text": "",
            "output_length_at_send": 0,
            "prev_state": "idle",
            "last_send_time": 0.0,
        }
        return sid

    chat.mgr.start_cli = MethodType(fake_start_cli, chat.mgr)
    restored = chat.mgr.restore_sessions()
    assert restored == [1]
    return chat


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "noop"),
        ("   ", "noop"),
        ("hello world", "send_message"),
        ("/send --output stream hello world", "send_message"),
        ("/mode stream", "configure_output_mode"),
        ("/1 continue", "send_message"),
        ("/fix readme wording", "command"),
        ("/status@demo_bot", "inspect_session"),
        ("/claude /tmp/project", "start_session"),
        ("/bash", "start_session"),
        ("/cursor-plan /tmp/project", "start_session"),
        ("/cursor-ask /tmp/project", "start_session"),
        ("/cursor-resume chat-1 /tmp/project", "start_session"),
        ("/cursor-worktree feature /tmp/project", "start_session"),
        ("/cursor-model gpt-5 /tmp/project", "start_session"),
        ("/unknown", "command"),
        ('/claude "unterminated', "command"),
    ],
)
def test_tool_action_from_input_classifies_common_and_invalid_inputs(text, expected):
    assert tool_action_from_input(text) == expected


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("start_session", "mutation"),
        ("restart_session", "mutation"),
        ("inspect_output", "observation"),
        ("healthcheck", "observation"),
        ("watch_session", "control"),
        ("file_transfer", "control"),
        ("configure_output_mode", "control"),
        ("command", "command"),
        ("unknown", "command"),
    ],
)
def test_tool_kind_from_action_groups_actions_by_intent(action, expected):
    assert tool_kind_from_action(action) == expected


@pytest.mark.parametrize(
    ("action", "active_session", "status", "expected_commands", "reason_fragment"),
    [
        (
            "inspect_output",
            None,
            "error",
            ["/claude <path>", "/codex <path>", "/help"],
            "looks unsuccessful",
        ),
        (
            "inspect_session",
            {"turn_state": "awaiting_approval", "session_state": "busy"},
            "ok",
            ["/y", "/n", "/status", "/output"],
            "yes/no confirmation",
        ),
        (
            "send_message",
            {"turn_state": "running", "session_state": "busy"},
            "ok",
            ["/status", "/output", "/logs 50", "/watch"],
            "still running",
        ),
        (
            "inspect_session",
            {"state": "idle", "turn_state": "completed", "session_state": "ready"},
            "ok",
            ["send your next task", "/watch", "/status"],
            "ready for more work",
        ),
        (
            "inspect_output",
            None,
            "ok",
            ["/claude <path>", "/codex <path>", "/help"],
            "inspection step",
        ),
        (
            "set_workdir",
            None,
            "ok",
            [
                "/claude <path>",
                "/codex <path>",
                "/start <tool> --cwd <path>",
            ],
            "working directory is ready",
        ),
        (
            "healthcheck",
            None,
            "ok",
            ["/claude <path>", "/codex <path>", "/help"],
            "system is reachable",
        ),
        (
            "command",
            {"turn_state": "queued", "session_state": "ready"},
            "ok",
            ["/status", "/output", "/logs 50"],
            "active session exists",
        ),
        (
            "command",
            None,
            "ok",
            ["/claude <path>", "/codex <path>", "/help"],
            "no active session",
        ),
        (
            "configure_output_mode",
            {"turn_state": "completed", "session_state": "ready"},
            "ok",
            ["send your next task", "/status", "/watch"],
            "output mode was updated",
        ),
    ],
)
def test_tool_runtime_suggests_next_steps_for_key_session_states(
    action,
    active_session,
    status,
    expected_commands,
    reason_fragment,
):
    assert tool_next_suggested_commands(action, active_session, status) == expected_commands
    assert reason_fragment in tool_next_suggested_reason(action, active_session, status).lower()


def test_tool_runtime_handles_failed_and_starting_legacy_states():
    failed_session = {"state": "error", "turn_state": "queued", "session_state": "ready"}
    starting_session = {"state": "starting", "turn_state": "queued", "session_state": "busy"}

    assert tool_next_suggested_commands("inspect_session", failed_session, "ok") == [
        "/logs 50",
        "/output",
        "/restart",
    ]
    assert "error state" in tool_next_suggested_reason("inspect_session", failed_session, "ok").lower()

    assert tool_next_suggested_commands("inspect_session", starting_session, "ok") == [
        "/status",
        "/output",
        "/watch",
    ]
    assert "not ready yet" in tool_next_suggested_reason("inspect_session", starting_session, "ok").lower()


def test_tool_runtime_structured_status_exposes_output_mode_and_source(tmp_path):
    chat = make_tool_chat(tmp_path)
    chat._active["tool:default"] = 2
    chat.send_to_session(2, "pytest -q tests/test_tool_runtime.py", "tool:default")

    result = chat.handle_tool_message_structured("/status")

    assert result["status"] == "ok"
    assert result["active_session"]["default_output_mode"] == "result"
    assert result["active_session"]["default_output_source"] == "default"
    assert result["active_session"]["default_output_rule"] is None
    assert result["active_session"]["effective_output_mode"] == "stream"
    assert result["active_session"]["effective_output_source"] == "automatic"
    assert result["active_session"]["effective_output_rule"] == "builtin:test_command"


def test_tool_runtime_structured_status_distinguishes_configured_automatic_source(tmp_path):
    chat = make_tool_chat(
        tmp_path,
        {
            "output_policy": {
                "rules": [
                    {
                        "name": "tool-short-qa-stream",
                        "mode": "stream",
                        "commandMode": "send_command",
                        "template": "short_qa",
                    }
                ]
            }
        },
    )
    chat._active["tool:default"] = 2

    result = chat.handle_tool_message_structured("/send explain this function")

    assert result["status"] == "ok"
    assert result["active_session"]["effective_output_mode"] == "stream"
    assert result["active_session"]["effective_output_source"] == "automatic"
    assert result["active_session"]["effective_output_rule"] == "config:tool-short-qa-stream"


def test_restore_tool_runtime_structured_status_uses_persisted_session_output_source(tmp_path, monkeypatch):
    chat = make_restored_tool_chat(tmp_path, monkeypatch, output_mode="stream")
    chat._active["tool:default"] = 1

    result = chat.handle_tool_message_structured("/status")

    assert result["status"] == "ok"
    assert result["active_session"]["default_output_mode"] == "stream"
    assert result["active_session"]["default_output_source"] == "session"
    assert result["active_session"]["default_output_rule"] is None
    assert result["active_session"]["effective_output_mode"] == "stream"
    assert result["active_session"]["effective_output_source"] == "session"
    assert result["active_session"]["effective_output_rule"] is None
