import asyncio
import builtins
from collections import OrderedDict
from concurrent.futures import Future
import io
import json
import shlex
import subprocess
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from types import MethodType
from types import SimpleNamespace

import pytest

from cli_orchestrator import manager as manager_module
from cli_orchestrator.chat import (
    Chat,
    OutputDecision,
    _log_deliver_to_user,
    _summarize_inbound_message_for_log,
)
from cli_orchestrator.http_channel import HTTPChannel
from cli_orchestrator.langchain_tool import CodeCLIToolAdapter
from cli_orchestrator.models import SessionInfo, State
from cli_orchestrator.store import SessionStore


class FakeManager:
    def __init__(self):
        self._sessions = {}
        self.started_tools = []
        self.started_commands = []
        self.log_calls = []
        self.sent_messages = []
        self.send_key_calls = []
        self.restart_calls = []
        self.watch_add_calls = []
        self.watch_remove_calls = []
        self.status_state = "idle"
        self.status_display_text = "ready"
        self.status_running = True
        self.output_text = "line 1\nline 2"
        self.screen_text = "screen line 1\nscreen line 2"

    def set_notify(self, callback):
        self.notify = callback

    def set_watch_notify(self, callback):
        self.watch_notify = callback

    def set_turn_complete_notify(self, callback):
        self.turn_complete_notify = callback

    def start_claude(self, cwd, extra_args=None):
        self.started_tools.append(("claude", cwd, extra_args))
        return 1

    def start_cli(self, command, cwd, tool=None):
        self.started_commands.append((command, cwd, tool))
        return 2

    def send(self, session_id, text):
        if session_id not in (1, 2, 3):
            raise KeyError(session_id)
        self.sent_messages.append((session_id, text))

    def get_status(self, sid):
        cwd = None
        if self.started_tools and sid == 1:
            cwd = self.started_tools[-1][1]
        elif self.started_commands and sid == 2:
            cwd = self.started_commands[-1][1]
        elif sid not in (1, 2, 3):
            raise KeyError(sid)
        return {
            "session_id": sid,
            "command": "claude" if sid == 1 else "python -c pass",
            "cwd": cwd or ".",
            "tool": "claude" if sid == 1 else None,
            "running": self.status_running,
            "state": self.status_state,
            "subtype": None,
            "display_text": self.status_display_text,
            "last_user_input": "",
            "last_output_preview": "",
            "updated_at": "",
        }

    def get_logs(self, sid, tail=50):
        if sid not in (1, 2, 3, 5, 7):
            raise KeyError(sid)
        self.log_calls.append((sid, tail))
        return "line 1\nline 2"

    def get_output(self, sid):
        if sid not in (1, 2, 3):
            raise KeyError(sid)
        return self.output_text

    def get_screen(self, sid):
        if sid not in (1, 2, 3):
            raise KeyError(sid)
        return self.screen_text

    def restore_sessions(self):
        return []

    def add_watch(self, sid, channel_key):
        self.watch_add_calls.append((sid, channel_key))

    def remove_watch(self, sid, channel_key):
        self.watch_remove_calls.append((sid, channel_key))

    def interrupt(self, session_id):
        if session_id not in (1, 2):
            raise KeyError(session_id)
        if not hasattr(self, "interrupt_calls"):
            self.interrupt_calls = []
        self.interrupt_calls.append(session_id)

    def send_key(self, session_id, key_name):
        if session_id not in (1, 2, 3):
            raise KeyError(session_id)
        self.send_key_calls.append((session_id, key_name))

    def restart(self, session_id):
        if session_id not in (1, 2):
            raise KeyError(session_id)
        self.restart_calls.append(session_id)
        return 3

    def list_sessions(self):
        return [{"id": 1, "status": "running", "tool": "claude", "command": "claude"},
                {"id": 2, "status": "running", "tool": "codex", "command": "codex"}]

    def stop(self, session_id, preserve_state=False):
        if session_id not in (1, 2):
            raise KeyError(session_id)
        if not hasattr(self, "stop_calls"):
            self.stop_calls = []
        self.stop_calls.append((session_id, preserve_state))

    def get_session(self, sid):
        if sid not in (1, 2):
            raise KeyError(sid)
        return {"id": sid}

    def kill(self, session_id):
        if session_id not in (1, 2):
            raise KeyError(session_id)
        if not hasattr(self, "kill_calls"):
            self.kill_calls = []
        self.kill_calls.append(session_id)

    def kill_all(self):
        self.kill_all_called = True

    def stop_all(self, preserve_state=False):
        self.stop_all_preserve_state = preserve_state

    def set_loop(self, loop):
        self.loop = loop

    def get_runtime_summary(self):
        return {
            "total_sessions": len(self._sessions),
            "running_sessions": sum(
                1
                for session in self._sessions.values()
                if session["process"].is_running()
            ),
        }


class FakeTelegramBot:
    def __init__(self):
        self.sent_documents = []

    def send_document(self, file_path, caption=None):
        self.sent_documents.append((file_path, caption))
        return {"ok": True}


def make_chat(tmp_path: Path, config_overrides: dict | None = None) -> tuple[Chat, FakeManager]:
    config = {
        "default_channel": {"default": "codecli", "chat": "brain_agent"},
        "channels": {"codecli": "codecli", "telegram": {}},
        "cli_path": {},
    }
    if config_overrides:
        config.update(config_overrides)
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(config),
        encoding="utf-8",
    )
    chat = Chat(config_path=str(config_path), boot_ts="0311-1200")
    fake_mgr = FakeManager()
    chat.__dict__["mgr"] = fake_mgr
    return chat, fake_mgr


class FakeRestoredRunningProcess:
    def __init__(self):
        self.session_id = None
        self.sent_lines: list[str] = []

    def is_running(self):
        return True

    def get_screen(self):
        return ""

    def send(self, key):
        return None

    def sendline(self, text):
        self.sent_lines.append(text)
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


def make_restored_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    output_mode: str = "stream",
    output_mode_explicit: bool = True,
) -> tuple[Chat, FakeRestoredRunningProcess]:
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
            id=7,
            command="codex",
            cwd=str(cwd),
            tool="codex",
            status=State.RUNNING,
            output_mode=output_mode,
            output_mode_explicit=output_mode_explicit,
            created_at=(now - timedelta(minutes=20)).isoformat(timespec="seconds"),
            last_active_at=(now - timedelta(minutes=5)).isoformat(timespec="seconds"),
            last_user_input="continue",
            last_output_preview="restored preview",
            external_session_id="codex_restore_demo",
            log_path=str(logs_dir / "old.log"),
        )
    )

    config = {
        "default_channel": {"default": "codecli", "chat": "brain_agent"},
        "channels": {"codecli": "codecli", "telegram": {}},
        "cli_path": {},
    }
    config_path = tmp_path / "codecli.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    chat = Chat(config_path=str(config_path), boot_ts="0311-1200")
    restored_processes: list[FakeRestoredRunningProcess] = []

    def fake_start_cli(self, command, cwd, tool=None):
        sid = self._next_id
        self._next_id += 1
        process = FakeRestoredRunningProcess()
        info = SessionInfo(
            id=sid,
            command=command,
            cwd=cwd,
            tool=tool,
            status=State.STARTING,
            created_at="2026-03-11T12:00:00",
            last_active_at="2026-03-11T12:00:00",
            log_path=str(logs_dir / f"restored_{sid}.log"),
        )
        self._sessions[sid] = {
            "info": info,
            "process": process,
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
        restored_processes.append(process)
        return sid

    chat.mgr.start_cli = MethodType(fake_start_cli, chat.mgr)
    restored = chat.mgr.restore_sessions()

    assert restored == [1]
    return chat, restored_processes[0]


class FakeHTTPHandler:
    def __init__(self, path: str, *, headers: dict[str, str] | None = None, body: bytes = b""):
        self.path = path
        self.headers = headers or {}
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status_code: int | None = None
        self.response_headers: dict[str, str] = {}

    def send_response(self, status_code: int) -> None:
        self.status_code = status_code

    def send_header(self, key: str, value: str) -> None:
        self.response_headers[key] = value

    def end_headers(self) -> None:
        return None

    def json_body(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def test_quick_start_resolves_quoted_relative_paths(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    target = work_dir / "dir with spaces"
    target.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command('/claude "dir with spaces"', "codecli", replies.append, is_tg=False)

    started_cwds = [cwd for _, cwd, _ in fake_mgr.started_tools]
    started_cwds.extend(cwd for _, cwd, _ in fake_mgr.started_commands)
    assert started_cwds == [str(target)]
    assert replies


def test_start_command_preserves_shell_grouping(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()

    chat, fake_mgr = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command('/start python -c "print(\'hello world\')"', "codecli", replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["python", "-c", "print('hello world')"]
    assert cwd == str(work_dir)
    assert tool is None


def test_start_command_keeps_existing_directory_argument_for_generic_commands(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    script_dir = work_dir / "scripts"
    script_dir.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command("/start python scripts", "codecli", replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["python", "scripts"]
    assert cwd == str(work_dir)
    assert tool is None


def test_quick_start_rejects_unexpected_extra_args(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command("/claude project unexpected", "codecli", replies.append, is_tg=False)

    assert fake_mgr.started_tools == []
    assert fake_mgr.started_commands == []
    assert replies[-1] == (
        "Only one optional path is supported here. "
        "If you need extra launch args, use /start <tool> ... [--cwd path]."
    )


def test_start_cursor_command_uses_adapter_entrypoint_and_args(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command('/start cursor --plan --cwd p1', 'codecli', replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--plan"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_cursor_plan_shortcut_starts_cursor_with_plan_mode(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    replies = []

    chat._handle_command('/cursor-plan p1', 'codecli', replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--plan"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_cursor_resume_shortcut_accepts_chat_id_and_cwd(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    replies = []

    chat._handle_command('/cursor-resume chat_123 --cwd p1', 'codecli', replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--resume", "chat_123"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_cursor_worktree_shortcut_passes_worktree_name(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    replies = []

    chat._handle_command('/cursor-worktree feature-a --cwd p1', 'codecli', replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--worktree", "feature-a"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_cursor_model_shortcut_passes_model_name(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    replies = []

    chat._handle_command('/cursor-model gpt-5 p1', 'codecli', replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--model", "gpt-5"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_start_cursor_workspace_flag_resolves_saved_alias(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command('/start cursor --workspace p1 --cwd p1', 'codecli', replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--workspace", str(project)]
    assert cwd == str(project)
    assert tool == "cursor"


def test_cursor_ls_runs_one_shot_subcommand(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    replies = []

    def fake_run(argv, **kwargs):
        assert argv == ["agent", "ls"]
        return SimpleNamespace(returncode=0, stdout="chat-a\nchat-b\n", stderr="")

    monkeypatch.setattr("cli_orchestrator.chat_features.provider.subprocess.run", fake_run)

    chat._handle_command('/cursor-ls', 'codecli', replies.append, is_tg=False)

    assert replies[-1] == "[Cursor Chats]\nchat-a\nchat-b"


def test_cursor_models_runs_one_shot_subcommand(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    replies = []

    def fake_run(argv, **kwargs):
        assert argv == ["agent", "models"]
        return SimpleNamespace(returncode=0, stdout="gpt-5\nsonnet-4\n", stderr="")

    monkeypatch.setattr("cli_orchestrator.chat_features.provider.subprocess.run", fake_run)

    chat._handle_command('/cursor-models', 'codecli', replies.append, is_tg=False)

    assert replies[-1] == "[Cursor Models]\ngpt-5\nsonnet-4"


def test_cursor_plan_requires_explicit_path_in_tool_mode(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    result = chat.handle_tool_message_structured("/cursor-plan", channel_key="tool:default")

    assert result["status"] == "error"
    assert "working directory" in result["reply_text"].lower() or "path" in result["reply_text"].lower()
    assert fake_mgr.started_commands == []


def test_cursor_model_accepts_explicit_path_in_tool_mode(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()

    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command(f'/cursor-model gpt-5 "{project}"', "tool:default", replies.append, is_tg=False)

    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--model", "gpt-5"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_logs_single_number_uses_active_session_tail(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 7
    replies = []

    chat._handle_command("/log 50", "codecli", replies.append, is_tg=False)

    assert fake_mgr.log_calls == [(7, 50)]
    assert replies[-1].startswith("[session 7]")


def test_logs_without_active_session_shows_usage_error(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/logs", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "No active session. /logs <id> [lines]"


def test_logs_with_explicit_session_and_tail_uses_both_values(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/logs 5 10", "codecli", replies.append, is_tg=False)

    assert fake_mgr.log_calls == [(5, 10)]
    assert replies[-1].startswith("[session 5]")


def test_logs_reports_when_session_has_no_logs(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    replies = []

    monkeypatch.setattr(fake_mgr, "get_logs", lambda sid, tail=50: "")

    chat._handle_command("/logs", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "(session 1: no logs yet)"


def test_kill_by_id_stops_session_and_clears_active(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/kill 2", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "kill_calls", []) == [2]
    assert "Session 2 killed" in replies[-1]
    assert chat._active.get("codecli") is None


def test_kill_all_stops_all_and_clears_active(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    chat._active["telegram:brain_agent"] = 2
    replies = []

    chat._handle_command("/kill all", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "kill_all_called", False) is True
    assert "All sessions killed" in replies[-1]
    assert chat._active == {}


def test_kill_usage_without_arg(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/kill", "codecli", replies.append, is_tg=False)

    assert "Usage" in replies[-1] and "all" in replies[-1]


def test_kill_usage_with_invalid_arg(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/kill nope", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Usage: /kill <id>  or  /kill all"


def test_ls_resolves_relative_paths_from_work_dir(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    target = work_dir / "folder with spaces"
    target.mkdir(parents=True)
    (target / "demo.txt").write_text("ok", encoding="utf-8")

    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command('/ls "folder with spaces"', "codecli", replies.append, is_tg=False)

    assert replies
    assert str(target) in replies[-1]
    assert "demo.txt" in replies[-1]


def test_watch_uses_stable_channel_keys(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 5
    replies = []

    chat._handle_command("/watch", "telegram:brain_agent", replies.append, is_tg=True)
    chat._handle_command("/unwatch", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.watch_add_calls == [(5, "telegram:brain_agent")]
    assert fake_mgr.watch_remove_calls == [(5, "telegram:brain_agent")]


def test_direct_session_target_without_payload_shows_status(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/1", "codecli", replies.append, is_tg=False)

    assert replies[-1].startswith("[Status] Session 1 [claude]")


def test_direct_session_target_with_payload_sends_message(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/1 continue please", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "continue please")]
    assert replies[-1] == "-> session 1"


def test_direct_session_target_runtime_error_is_reported(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(chat, "send_to_session", lambda sid, payload, channel: (_ for _ in ()).throw(RuntimeError("busy")))

    chat._handle_command("/1 continue", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Session 1: busy"


def test_send_command_uses_active_session_when_id_omitted(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send continue please", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "continue please")]
    assert replies[-1] == "Sent -> session 2"


def test_send_command_accepts_one_off_output_override(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send --output stream continue please", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "continue please")]
    assert replies[-1] == "Sent -> session 2"
    assert len(chat._pending_sends) == 1
    assert chat._pending_sends[0].output_mode == "stream"


def test_send_command_rejects_invalid_output_override(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send --output verbose continue please", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "Invalid output mode: verbose. Expected: result, stream."


def test_send_command_requires_payload_after_output_override(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send --output stream", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "Usage: /send [id|#id] [--output result|stream] <text>  |  /send [id] -- <text>"


def test_one_off_output_override_does_not_persist_to_next_send(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []
    chat._register_channel("codecli", replies.append, is_tg=False)

    chat._handle_command("/send --output stream first task", "codecli", replies.append, is_tg=False)

    assert chat._pending_sends[0].output_mode == "stream"

    chat._on_turn_complete(2, "first done")
    chat._handle_command("/send second task", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "first task"), (2, "second task")]
    assert len(chat._pending_sends) == 1
    assert chat._pending_sends[0].output_mode == "result"


def test_output_policy_resolver_reports_mode_and_source_precedence(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)

    monkeypatch.setattr(
        chat,
        "_resolve_automatic_output_decision",
        lambda sid, payload, channel_key, command_mode="direct_text": (
            OutputDecision(mode="stream", source="automatic") if payload == "auto task" else None
        ),
        raising=False,
    )

    explicit = chat._resolve_output_mode(2, output_mode="stream", payload="auto task", channel_key="codecli")
    assert explicit.mode == "stream"
    assert explicit.source == "explicit"

    chat._set_session_output_mode(2, "result")
    session_default = chat._resolve_output_mode(2, payload="auto task", channel_key="codecli")
    assert session_default.mode == "result"
    assert session_default.source == "session"

    chat._clear_session_output_mode(2)
    automatic = chat._resolve_output_mode(2, payload="auto task", channel_key="codecli")
    assert automatic.mode == "stream"
    assert automatic.source == "automatic"

    fallback = chat._resolve_output_mode(2, payload="plain task", channel_key="codecli")
    assert fallback.mode == "result"
    assert fallback.source == "default"


@pytest.mark.parametrize(
    "payload",
    [
        "pytest -q tests/test_chat_commands.py",
        "python -m pytest tests/test_chat_commands.py",
        "rg output_mode cli_orchestrator",
        "搜索整个仓库里和 output mode 相关的地方",
        "跑所有测试并告诉我哪里失败了",
    ],
)
def test_automatic_output_mode_matches_high_confidence_stream_payloads(tmp_path: Path, payload: str):
    chat, _ = make_chat(tmp_path)

    assert chat._resolve_automatic_output_mode(2, payload, "codecli") == "stream"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("y", "result"),
        ("n", "result"),
        ("/model", "result"),
        ("解释一下这个函数", "result"),
        ("只修这个测试，不要跑全量", "result"),
        ("plain short task", None),
    ],
)
def test_automatic_output_mode_uses_result_guards_and_default_fallback(
    tmp_path: Path,
    payload: str,
    expected: str | None,
):
    chat, _ = make_chat(tmp_path)

    assert chat._resolve_automatic_output_mode(2, payload, "telegram:brain_agent") == expected


def test_explicit_send_and_session_mode_stay_above_automatic_policy(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    monkeypatch.setattr(
        chat,
        "_resolve_automatic_output_decision",
        lambda *args, **kwargs: Chat.__dict__["_resolve_builtin_automatic_output_decision"](chat, "pytest -q tests/test_chat_commands.py"),
        raising=False,
    )

    chat._handle_command("/mode result", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send session-priority", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send --output stream explicit-priority", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "session-priority"), (2, "explicit-priority")]
    assert chat._pending_sends[0].output_mode == "result"
    assert chat._pending_sends[0].output_source == "session"
    assert chat._pending_sends[1].output_mode == "stream"
    assert chat._pending_sends[1].output_source == "explicit"


def test_explicit_and_session_output_stay_above_real_automatic_matcher(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat._handle_command("/mode result", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send pytest -q tests/test_chat_commands.py", "codecli", replies.append, is_tg=False)
    chat._handle_command(
        "/send --output result pytest -q tests/test_chat_commands.py",
        "codecli",
        replies.append,
        is_tg=False,
    )

    assert fake_mgr.sent_messages == [
        (2, "pytest -q tests/test_chat_commands.py"),
        (2, "pytest -q tests/test_chat_commands.py"),
    ]
    assert chat._pending_sends[0].output_mode == "result"
    assert chat._pending_sends[0].output_source == "session"
    assert chat._pending_sends[1].output_mode == "result"
    assert chat._pending_sends[1].output_source == "explicit"


def test_send_to_session_freezes_resolved_output_decision_for_in_flight_turn(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)

    monkeypatch.setattr(
        chat,
        "_resolve_automatic_output_decision",
        lambda *args, **kwargs: Chat.__dict__["_resolve_builtin_automatic_output_decision"](chat, "pytest -q tests/test_chat_commands.py"),
        raising=False,
    )

    resolved = chat._resolve_output_mode(2, payload="run tests", channel_key="codecli")
    chat.send_to_session(2, "run tests", "codecli")

    assert resolved.mode == "stream"
    assert resolved.source == "automatic"
    assert chat._pending_sends[0].output_mode == "stream"
    assert chat._pending_sends[0].output_source == "automatic"

    chat._set_session_output_mode(2, "result")
    monkeypatch.setattr(chat, "_resolve_automatic_output_decision", lambda *args, **kwargs: None, raising=False)

    effective = chat._get_effective_output_decision(2)
    assert effective.mode == "stream"
    assert effective.source == "automatic"


def test_configured_output_policy_rule_matches_provider_command_mode_and_template(tmp_path: Path):
    chat, fake_mgr = make_chat(
        tmp_path,
        config_overrides={
            "output_policy": {
                "rules": [
                    {
                        "name": "claude-send-tests",
                        "mode": "stream",
                        "provider": "claude",
                        "commandMode": "send_command",
                        "template": "test_command",
                    }
                ]
            }
        },
    )
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_command("/send pytest -q tests/test_chat_commands.py", "codecli", replies.append, is_tg=False)
    chat._handle_command("/status 1", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "pytest -q tests/test_chat_commands.py")]
    assert chat._pending_sends[0].output_source == "automatic"
    assert chat._pending_sends[0].output_rule_name == "config:claude-send-tests"
    assert "Effective output: stream (source: automatic:config:claude-send-tests)" in replies[-1]


def test_configured_output_policy_rule_does_not_override_session_or_explicit_output(tmp_path: Path):
    chat, fake_mgr = make_chat(
        tmp_path,
        config_overrides={
            "output_policy": {
                "rules": [
                    {
                        "name": "claude-send-tests",
                        "mode": "stream",
                        "provider": "claude",
                        "commandMode": "send_command",
                        "template": "test_command",
                    }
                ]
            }
        },
    )
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_command("/mode result", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send pytest -q tests/test_chat_commands.py", "codecli", replies.append, is_tg=False)
    chat._handle_command(
        "/send --output result pytest -q tests/test_chat_commands.py",
        "codecli",
        replies.append,
        is_tg=False,
    )

    assert fake_mgr.sent_messages == [
        (1, "pytest -q tests/test_chat_commands.py"),
        (1, "pytest -q tests/test_chat_commands.py"),
    ]
    assert chat._pending_sends[0].output_source == "session"
    assert chat._pending_sends[0].output_rule_name is None
    assert chat._pending_sends[1].output_source == "explicit"
    assert chat._pending_sends[1].output_rule_name is None


def test_send_command_errors_without_active_session(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/send continue", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "No active session. /send <id> <text>"


def test_send_command_treats_leading_number_as_session_id(tmp_path: Path):
    """前导数字始终是 session id，不因是否存在活跃会话而改变语义。"""
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send 1 First step", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "First step")]
    assert replies[-1] == "Sent -> session 1"


def test_send_command_supports_explicit_numeric_session_target_with_separator(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send 1 -- First step", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "First step")]
    assert replies[-1] == "Sent -> session 1"


def test_send_command_keeps_double_dash_inside_payload(tmp_path: Path):
    """非开头位置的 `--` 是普通正文，不得被当成分隔符而报 usage。"""
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command(
        "/send git checkout -- .", "codecli", replies.append, is_tg=False
    )

    assert fake_mgr.sent_messages == [(2, "git checkout -- .")]
    assert replies[-1] == "Sent -> session 2"


def test_send_command_leading_separator_sends_numeric_payload_to_active_session(
    tmp_path: Path,
):
    """`/send -- <text>` 用于向活跃会话发送以数字开头的正文。"""
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command(
        "/send -- 3 files changed", "codecli", replies.append, is_tg=False
    )

    assert fake_mgr.sent_messages == [(2, "3 files changed")]
    assert replies[-1] == "Sent -> session 2"


def test_send_command_supports_hash_session_target(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/send #1 hello", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "hello")]
    assert replies[-1] == "Sent -> session 1"


def test_send_command_without_arguments_shows_usage(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/send", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "Usage: /send [id|#id] [--output result|stream] <text>  |  /send [id] -- <text>"


def test_send_command_reports_missing_explicit_session(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/send 99 continue", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Session 99 not found."


@pytest.mark.parametrize(("command", "expected"), [("/y", "y"), ("/n", "n")])
def test_confirmation_commands_send_to_active_session(tmp_path: Path, command: str, expected: str):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    replies = []

    chat._handle_command(command, "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, expected)]
    assert replies[-1] == f"Sent '{expected}' -> session 1"


def test_key_command_without_name_shows_usage(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/key", "codecli", replies.append, is_tg=False)

    assert replies[-1].startswith("Usage: /key [id] <name>")
    assert "ctrl+c" in replies[-1]


def test_key_command_sends_named_key_to_active_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/key enter", "codecli", replies.append, is_tg=False)

    assert fake_mgr.send_key_calls == [(2, "enter")]
    assert replies[-1] == "Key [enter] -> session 2"


def test_key_command_errors_without_active_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/key enter", "codecli", replies.append, is_tg=False)

    assert fake_mgr.send_key_calls == []
    assert replies[-1] == "No active session. /key <id> <name>"


def test_key_command_rejects_unknown_key_name(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    chat._handle_command("/key nope", "codecli", replies.append, is_tg=False)

    assert fake_mgr.send_key_calls == []
    assert replies[-1].startswith("Unknown key: nope")


def test_key_command_with_explicit_id_reports_missing_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/key 99 enter", "codecli", replies.append, is_tg=False)

    assert fake_mgr.send_key_calls == []
    assert replies[-1] == "Session 99 not found."


def test_key_command_reports_runtime_error(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []

    monkeypatch.setattr(
        fake_mgr,
        "send_key",
        lambda session_id, key_name: (_ for _ in ()).throw(RuntimeError("busy")),
    )

    chat._handle_command("/key enter", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Session 2: busy"


def test_send_command_rejects_empty_payload(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/send 1", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "Usage: /send [id|#id] [--output result|stream] <text>  |  /send [id] -- <text>"


def test_mode_command_sets_and_reads_session_default_output_mode(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat._handle_command("/mode stream", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send follow up", "codecli", replies.append, is_tg=False)
    chat._handle_command("/mode", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "follow up")]
    assert chat._pending_sends[0].output_mode == "stream"
    assert replies[0] == "Session 2 output mode set to stream."
    assert replies[-1] == "Session 2 output mode: stream"


def test_mode_command_rejects_invalid_mode(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat._handle_command("/mode verbose", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Invalid output mode: verbose. Expected: result, stream."


def test_mode_command_requires_active_session_or_explicit_id(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies: list[str] = []

    chat._handle_command("/mode", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "No active session. /mode <id> [result|stream]"


def test_output_command_returns_recent_output(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    fake_mgr.output_text = "alpha\nbeta\n"
    replies = []

    chat._handle_command("/output", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "alpha\nbeta"


def test_output_command_returns_placeholder_when_empty(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    fake_mgr.output_text = ""
    replies = []

    chat._handle_command("/output", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "(no output)"


def test_output_command_in_telegram_wraps_html_preformatted_text(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    fake_mgr.output_text = "line <1>\nline &2"
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_command("/output", "telegram:brain_agent", reply_fn, is_tg=True)

    assert replies == [
        ("<pre>line &lt;1&gt;\nline &amp;2</pre>", "HTML")
    ]


def test_output_command_reports_missing_session(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/output 99", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Session 99 not found."


def test_screen_command_reports_empty_screen(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    fake_mgr.screen_text = "   "
    replies = []

    chat._handle_command("/screen", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "No output yet. Send a message to run a prompt."


def test_screen_command_in_telegram_wraps_html_preformatted_text(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    fake_mgr.screen_text = "line <1>\nline &2"
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_command("/screen", "telegram:brain_agent", reply_fn, is_tg=True)

    assert replies == [
        ("<pre>line &lt;1&gt;\nline &amp;2</pre>", "HTML")
    ]


def test_send_channel_message_falls_back_when_parse_mode_not_supported(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies: list[str] = []

    chat._register_channel("telegram:brain_agent", replies.append, is_tg=True)

    chat._send_channel_message("telegram:brain_agent", "hello", parse_mode="HTML")

    assert replies == ["hello"]


def test_send_channel_message_does_not_retry_after_reply_function_typeerror(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    calls: list[str | None] = []

    def reply_fn(text, parse_mode=None):
        calls.append(parse_mode)
        if parse_mode is not None:
            raise TypeError("transport bug")

    chat._register_channel("telegram:brain_agent", reply_fn, is_tg=True)

    with pytest.raises(TypeError, match="transport bug"):
        chat._send_channel_message("telegram:brain_agent", "hello", parse_mode="HTML")

    assert calls == ["HTML"]


def test_send_channel_message_ignores_parse_mode_for_remote_stub_channel(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    calls: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        calls.append((text, parse_mode))

    chat._register_channel("remote:stub", reply_fn, is_tg=False)

    chat._send_channel_message("remote:stub", "hello", parse_mode="HTML")

    assert calls == [("hello", None)]


def test_list_and_use_commands_manage_active_session(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/use 2", "codecli", replies.append, is_tg=False)
    chat._handle_command("/list", "codecli", replies.append, is_tg=False)

    assert chat._active["codecli"] == 2
    assert replies[0].startswith("[Switched] Session 2")
    assert "[2] codex | running *" in replies[-1]


def test_telegram_codex_start_sets_active_session_and_replies_started_status(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    project = work_dir / "project"
    project.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(project)]
    chat._work_dir = str(work_dir)
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_message("/codex p1", "telegram:brain_agent", reply_fn, is_tg=True)

    assert fake_mgr.started_tools == []
    assert fake_mgr.sent_messages == []
    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command)[0] == "codex"
    assert cwd == str(project)
    assert tool == "codex"
    assert chat._active["telegram:brain_agent"] == 2
    ownership = chat._get_session_ownership(2)
    assert ownership is not None
    assert ownership.control_channel_key == "telegram:brain_agent"
    assert ownership.result_channel_key == "telegram:brain_agent"
    assert ownership.claimable is False
    assert replies[-1][1] == "HTML"
    assert "Started" in replies[-1][0]
    assert "Session 2" in replies[-1][0]


def test_telegram_use_and_list_commands_manage_active_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_message("/list", "telegram:brain_agent", reply_fn, is_tg=True)
    chat._handle_message("/use 2", "telegram:brain_agent", reply_fn, is_tg=True)
    chat._handle_message("/list", "telegram:brain_agent", reply_fn, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert replies[0][1] == "HTML"
    assert "<code>[1]</code> claude - <b>running</b> ◀" in replies[0][0]
    assert chat._active["telegram:brain_agent"] == 2
    assert replies[1][1] == "HTML"
    assert "Switched" in replies[1][0]
    assert "Session 2" in replies[1][0]
    assert replies[2][1] == "HTML"
    assert "<code>[2]</code> codex - <b>running</b> ◀" in replies[2][0]


@pytest.mark.parametrize(
    ("command", "expected"),
    [("/y", "y"), ("/n", "n"), ("/a", "y"), ("/q", "n")],
)
def test_telegram_confirmation_commands_route_through_shared_handler(
    tmp_path: Path, command: str, expected: str
):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    replies: list[str] = []

    chat._handle_message(command, "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == [(1, expected)]
    assert replies[-1] == f"Sent '{expected}' -> session 1"


def test_telegram_watch_and_unwatch_commands_use_stable_channel_keys(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    replies: list[str] = []

    chat._handle_message("/watch", "telegram:brain_agent", replies.append, is_tg=True)
    chat._handle_message("/unwatch", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert fake_mgr.watch_add_calls == [(1, "telegram:brain_agent")]
    assert fake_mgr.watch_remove_calls == [(1, "telegram:brain_agent")]
    assert replies == [
        "Watching session 1. /unwatch 1 to stop.",
        "Stopped watching session 1.",
    ]


def test_telegram_logs_command_wraps_html_from_handle_message(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    replies: list[tuple[str, str | None]] = []

    fake_mgr.get_logs = lambda sid, tail=50: "line <1>\nline &2"

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_message("/logs", "telegram:brain_agent", reply_fn, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert replies == [
        ("Session 1:\n<pre>line &lt;1&gt;\nline &amp;2</pre>", "HTML")
    ]


def test_telegram_clis_command_returns_shared_provider_markup(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    calls = []

    def reply(text, **kwargs):
        calls.append((text, kwargs))

    chat._handle_message("/clis", "telegram:brain_agent", reply, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert calls == [("选择要启动的 CLI 工具：", {"reply_markup": chat._tg_clis_reply_markup()})]


def test_telegram_direct_session_target_sends_model_payload_verbatim(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[str] = []

    chat._handle_message("/1 /model", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == [(1, "/model")]
    assert replies[-1] == "-> session 1"


def test_telegram_direct_session_target_with_botname_normalizes_before_routing(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[str] = []

    chat._handle_message("/1@codecli_bot /model", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == [(1, "/model")]
    assert replies[-1] == "-> session 1"


def test_telegram_direct_session_target_keeps_literal_confirmation_payload(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[str] = []

    chat._handle_message("/1 /y", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == [(1, "/y")]
    assert replies[-1] == "-> session 1"


def test_telegram_plain_text_routes_to_active_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[str] = []

    chat._handle_message("fix readme wording", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == [(2, "fix readme wording")]
    assert replies == []


def test_cli_plain_text_routes_to_active_session_and_keeps_session_sent_ack(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat._handle_message("fix readme wording", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "fix readme wording")]
    assert replies[-1] == "[session 2] sent"


def test_telegram_known_slash_command_does_not_route_to_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_message("/help", "telegram:brain_agent", reply_fn, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert replies
    assert replies[-1][1] == "HTML"
    assert "<b>Quick Start</b>" in replies[-1][0]


def test_telegram_known_slash_command_with_botname_normalizes_before_routing(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_message("/help@codecli_bot", "telegram:brain_agent", reply_fn, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert replies[-1][1] == "HTML"
    assert "<b>Quick Start</b>" in replies[-1][0]


def test_telegram_unknown_slash_falls_back_to_active_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[str] = []

    chat._handle_message("/fix readme wording", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == [(2, "/fix readme wording")]
    assert replies == []
    assert all("Unknown:" not in reply for reply in replies)


def test_telegram_turn_complete_reply_uses_session_context_and_delivers_once(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[tuple[str, str | None]] = []

    def reply_fn(text: str, parse_mode: str | None = None) -> None:
        replies.append((text, parse_mode))

    chat._register_channel("telegram:brain_agent", reply_fn, is_tg=True)

    chat._handle_message("fix bug", "telegram:brain_agent", reply_fn, is_tg=True)

    assert fake_mgr.sent_messages == [(2, "fix bug")]
    assert replies == []

    chat._on_turn_complete(2, "fixed <tag>\nTask completed")

    assert len(replies) == 1
    assert replies[0][1] == "HTML"
    assert replies[0][0].startswith("📩 <b>Session 2</b> reply:\n<pre>")
    assert "fixed &lt;tag&gt;" in replies[0][0]
    assert "Task completed" not in replies[0][0]

    chat._on_turn_complete(2, "duplicate delivery")

    assert len(replies) == 1


def test_turn_complete_routes_fifo_per_session_and_only_to_origin_channel(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    tg_replies: list[tuple[str, str | None]] = []
    cli_replies: list[str] = []
    ops_replies: list[tuple[str, str | None]] = []

    def tg_reply(text: str, parse_mode: str | None = None) -> None:
        tg_replies.append((text, parse_mode))

    def cli_reply(text: str, **_kwargs) -> None:
        cli_replies.append(text)

    def ops_reply(text: str, parse_mode: str | None = None) -> None:
        ops_replies.append((text, parse_mode))

    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)
    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("telegram:ops", ops_reply, is_tg=True)

    chat.send_to_session(2, "first job", "telegram:brain_agent")
    chat.send_to_session(2, "second job", "codecli")
    chat.send_to_session(3, "third job", "telegram:ops")

    with chat._pending_sends_lock:
        chat._pending_sends[0].sent_at = 1.0
        chat._pending_sends[1].sent_at = 2.0
        chat._pending_sends[2].sent_at = 3.0

    chat._on_turn_complete(2, "first result")
    chat._on_turn_complete(3, "third result")
    chat._on_turn_complete(2, "second result")

    assert len(tg_replies) == 1
    assert tg_replies[0][1] == "HTML"
    assert "📩 <b>Session 2</b> reply:" in tg_replies[0][0]
    assert "first result" in tg_replies[0][0]

    assert cli_replies == ["[session 2 reply]\nsecond result"]

    assert len(ops_replies) == 1
    assert ops_replies[0][1] == "HTML"
    assert "📩 <b>Session 3</b> reply:" in ops_replies[0][0]
    assert "third result" in ops_replies[0][0]


def test_telegram_plain_message_without_auto_match_stays_quiet_until_turn_complete(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[tuple[str, str | None]] = []

    def tg_reply(text: str, parse_mode: str | None = None) -> None:
        replies.append((text, parse_mode))

    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)
    monkeypatch.setattr(chat, "_resolve_automatic_output_decision", lambda *args, **kwargs: None, raising=False)

    chat._handle_message("plain short task", "telegram:brain_agent", tg_reply, is_tg=True)
    chat._on_state_change(
        2,
        "running",
        "running",
        {
            "command": "codex",
            "tool": None,
            "last_output_preview": "preview that should stay quiet",
        },
    )

    assert fake_mgr.sent_messages == [(2, "plain short task")]
    assert replies == []

    chat._on_turn_complete(2, "final answer")

    assert replies == [("📩 <b>Session 2</b> reply:\n<pre>final answer</pre>", "HTML")]


def test_telegram_automatic_stream_message_pushes_preview_without_registering_watch(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[tuple[str, str | None]] = []

    def tg_reply(text: str, parse_mode: str | None = None) -> None:
        replies.append((text, parse_mode))

    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)

    chat._handle_message("pytest -q tests/test_chat_commands.py", "telegram:brain_agent", tg_reply, is_tg=True)

    assert fake_mgr.sent_messages == [(2, "pytest -q tests/test_chat_commands.py")]
    assert replies == []
    assert chat._pending_sends[0].output_mode == "stream"
    assert chat._pending_sends[0].output_source == "automatic"

    chat._on_state_change(
        2,
        "running",
        "running",
        {
            "command": "codex",
            "tool": None,
            "last_output_preview": "stream preview",
        },
    )

    assert any("stream preview" in text for text, _ in replies)
    assert fake_mgr.watch_add_calls == []
    assert fake_mgr.watch_remove_calls == []

    chat._on_turn_complete(2, "stream final")

    assert any("stream final" in text for text, _ in replies)


def test_telegram_automatic_result_message_stays_quiet_until_turn_complete(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    replies: list[tuple[str, str | None]] = []

    def tg_reply(text: str, parse_mode: str | None = None) -> None:
        replies.append((text, parse_mode))

    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)

    chat._handle_message("解释一下这个函数", "telegram:brain_agent", tg_reply, is_tg=True)

    assert fake_mgr.sent_messages == [(2, "解释一下这个函数")]
    assert replies == []
    assert chat._pending_sends[0].output_mode == "result"
    assert chat._pending_sends[0].output_source == "automatic"

    chat._on_state_change(
        2,
        "running",
        "running",
        {
            "command": "codex",
            "tool": None,
            "last_output_preview": "preview that should stay quiet",
        },
    )

    assert replies == []

    chat._on_turn_complete(2, "final answer")

    assert replies == [("📩 <b>Session 2</b> reply:\n<pre>final answer</pre>", "HTML")]


def test_active_session_pointer_and_owner_are_separate_states(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["codecli"] = 2
    chat._active["remote:http:ops_bridge:alice"] = 2
    chat._set_session_owner(2, "codecli")
    replies: list[str] = []

    chat._handle_command("/owner 2", "remote:http:ops_bridge:alice", replies.append, is_tg=False)

    ownership = chat._get_session_ownership(2)
    assert ownership is not None
    assert ownership.control_channel_key == "codecli"
    assert ownership.result_channel_key == "codecli"
    assert chat._active["remote:http:ops_bridge:alice"] == 2
    assert "Owner: codecli" in replies[-1]
    assert "Claimable: no" in replies[-1]


def test_telegram_unknown_slash_without_active_session_reports_standard_error(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies: list[str] = []

    chat._handle_message("/fix readme wording", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "No active session. /help for commands."


def test_cli_unknown_slash_still_reports_unknown_command(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat._handle_message("/fix readme wording", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "Unknown: /fix. /help"


def test_remote_stub_unknown_slash_still_reports_unknown_command(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["remote:stub"] = 2
    replies: list[str] = []

    chat._handle_message("/fix readme wording", "remote:stub", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == []
    assert replies[-1] == "Unknown: /fix. /help"


def test_list_command_reports_no_sessions(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(fake_mgr, "list_sessions", lambda: [])

    chat._handle_command("/list", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "No sessions."


def test_use_command_requires_numeric_id(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/use nope", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Usage: /use <id>"


def test_all_command_replies_each_session_status_and_skips_missing(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    replies = []
    real_reply_status = chat._reply_status

    def flaky_reply_status(sid, reply_fn, is_tg, header="Status"):
        if sid == 2:
            raise KeyError(sid)
        return real_reply_status(sid, reply_fn, is_tg, header=header)

    monkeypatch.setattr(chat, "_reply_status", flaky_reply_status)

    chat._handle_command("/all", "codecli", replies.append, is_tg=False)

    assert len(replies) == 1
    assert replies[0].startswith("[Status] Session 1")


def test_all_command_reports_no_sessions(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(fake_mgr, "list_sessions", lambda: [])

    chat._handle_command("/all", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "No sessions."


@pytest.mark.parametrize("command", ["/enter", "/esc", "/tab", "/up", "/down", "/space"])
def test_shortcut_key_commands_send_expected_keys(tmp_path: Path, command: str):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    replies = []

    chat._handle_command(command, "codecli", replies.append, is_tg=False)

    key_name = command.lstrip("/")
    assert fake_mgr.send_key_calls == [(1, key_name)]
    assert replies[-1] == f"[{key_name}] -> session 1"


def test_interrupt_and_stop_commands_call_manager_interrupt(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    replies = []

    chat._handle_command("/interrupt", "codecli", replies.append, is_tg=False)
    chat._handle_command("/stop", "codecli", replies.append, is_tg=False)

    assert fake_mgr.interrupt_calls == [1, 1]
    assert replies == ["Ctrl+C -> session 1", "Stopped current task -> session 1"]


def test_interrupt_command_reports_missing_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/interrupt 99", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "interrupt_calls", []) == []
    assert replies[-1] == "Session 99 not found."


def test_restart_command_replaces_active_session(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    chat._set_session_owner(1, "codecli")
    chat._set_session_output_mode(1, "stream")
    replies = []

    chat._handle_command("/restart", "codecli", replies.append, is_tg=False)

    assert fake_mgr.restart_calls == [1]
    assert chat._active["codecli"] == 3
    assert chat._get_session_ownership(1) is None
    assert 1 not in chat._session_output_modes
    assert chat._get_session_output_mode(3) == "stream"
    ownership = chat._get_session_ownership(3)
    assert ownership is not None
    assert ownership.control_channel_key == "codecli"
    assert replies[-1].startswith("[Restarted] Session 3")


def test_logs_command_in_telegram_wraps_html(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    replies: list[tuple[str, str | None]] = []

    fake_mgr.get_logs = lambda sid, tail=50: "line <1>\nline &2"

    def reply_fn(text, parse_mode=None):
        replies.append((text, parse_mode))

    chat._handle_command("/logs", "telegram:brain_agent", reply_fn, is_tg=True)

    assert replies == [
        ("Session 1:\n<pre>line &lt;1&gt;\nline &amp;2</pre>", "HTML")
    ]


def test_ls_tg_escapes_html_sensitive_names(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    target = work_dir / "folder"
    target.mkdir(parents=True)
    (target / "a<b>&c.txt").write_text("ok", encoding="utf-8")
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(work_dir)

    chat._handle_command('/ls "folder"', "telegram:brain_agent", tg_reply, is_tg=True)

    assert replies
    text, kwargs = replies[-1]
    assert kwargs["parse_mode"] == "HTML"
    assert "a&lt;b&gt;&amp;c.txt" in text
    assert "a<b>&c.txt" not in text


def test_ls_returns_structured_error_on_oserror(tmp_path: Path, monkeypatch):
    work_dir = tmp_path / "workspace"
    target = work_dir / "folder"
    target.mkdir(parents=True)

    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    monkeypatch.setattr("cli_orchestrator.commands.workspace.os.listdir", lambda path: (_ for _ in ()).throw(OSError("boom")))

    chat._handle_command('/ls "folder"', "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Failed to list directory: boom"


def test_ls_reports_permission_denied(tmp_path: Path, monkeypatch):
    work_dir = tmp_path / "workspace"
    target = work_dir / "folder"
    target.mkdir(parents=True)

    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    monkeypatch.setattr(
        "cli_orchestrator.commands.workspace.os.listdir",
        lambda path: (_ for _ in ()).throw(PermissionError("no access")),
    )

    chat._handle_command('/ls "folder"', "codecli", replies.append, is_tg=False)

    assert replies[-1] == f"Permission denied: {target}"


def test_ls_rejects_non_directory_targets(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    doc = work_dir / "demo.txt"
    doc.write_text("ok", encoding="utf-8")

    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command("/ls demo.txt", "codecli", replies.append, is_tg=False)

    assert replies[-1] == f"Not a directory: {doc}"


def test_ls_hides_dotfiles_by_default_and_supports_all_flag(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    target = work_dir / "folder"
    target.mkdir(parents=True)
    (target / ".env").write_text("secret", encoding="utf-8")
    (target / "visible.txt").write_text("ok", encoding="utf-8")

    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(work_dir)
    replies = []

    chat._handle_command('/ls "folder"', "codecli", replies.append, is_tg=False)
    assert "visible.txt" in replies[-1]
    assert ".env" not in replies[-1]
    assert "hidden; use /ls --all" in replies[-1]

    replies.clear()
    chat._handle_command('/ls --all "folder"', "codecli", replies.append, is_tg=False)
    assert "visible.txt" in replies[-1]
    assert ".env" in replies[-1]
    assert "hidden; use /ls --all" not in replies[-1]


def test_file_command_sends_markdown_via_telegram(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.md"
    doc.write_text("# demo\n", encoding="utf-8")
    chat._work_dir = str(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    fake_bot = FakeTelegramBot()
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = fake_bot
    replies = []

    chat._handle_command(f"/file {doc} 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_bot.sent_documents == [(str(doc), None)]
    assert replies[-1] == f"Sent Markdown file: {doc}"


def test_file_command_rejects_wrong_password(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.md"
    doc.write_text("# demo\n", encoding="utf-8")
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = FakeTelegramBot()
    replies = []

    chat._handle_command(f"/file {doc} 9999", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1] == "Invalid file transfer password."


def test_file_command_rejects_non_markdown_files(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.txt"
    doc.write_text("hello\n", encoding="utf-8")
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = FakeTelegramBot()
    replies = []

    chat._handle_command(f"/file {doc} 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1] == "Only .md files can be transferred."


def test_file_command_relative_path_resolved_against_cwd(tmp_path: Path):
    """相对路径或仅文件名在 /cd 当前目录下解析。"""
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.md"
    doc.write_text("# demo\n", encoding="utf-8")
    chat._work_dir = str(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    fake_bot = FakeTelegramBot()
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = fake_bot
    replies = []

    chat._handle_command("/file demo.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_bot.sent_documents == [(str(doc), None)]
    assert replies[-1] == f"Sent Markdown file: {doc}"


def test_file_command_relative_path_file_not_found(tmp_path: Path):
    """相对路径指向不存在文件时提示 File not found。"""
    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = FakeTelegramBot()
    replies = []

    chat._handle_command("/file nonexistent.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert "File not found" in replies[-1]


def test_file_command_rejects_absolute_path_outside_allowed_roots(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "outside.md"
    doc.write_text("# outside\n", encoding="utf-8")
    chat._work_dir = str(tmp_path / "workspace")
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = FakeTelegramBot()
    replies = []

    chat._handle_command(f"/file {doc} 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert "outside allowed directories" in replies[-1]


def test_file_command_path_alias_p1_subpath(tmp_path: Path):
    """/file p1 readme.md 密码：用 paths 别名 p1 拼接子路径。"""
    doc = tmp_path / "readme.md"
    doc.write_text("# readme\n", encoding="utf-8")
    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(tmp_path)]
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    fake_bot = FakeTelegramBot()
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = fake_bot
    replies = []

    chat._handle_command("/file p1 readme.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert fake_bot.sent_documents == [(str(doc), None)]
    assert replies[-1] == f"Sent Markdown file: {doc}"


def test_file_command_path_alias_unknown_rejected(tmp_path: Path):
    """/file p99 x.md 密码 在 p99 不存在时提示错误。"""
    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(tmp_path)]
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = FakeTelegramBot()
    replies = []

    chat._handle_command("/file p99 readme.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert "Unknown path alias" in replies[-1] or "Invalid path alias" in replies[-1]


def test_file_command_is_telegram_only(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/file /tmp/demo.md 1234", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "/file is only available in Telegram."


def test_remote_stub_file_command_is_still_telegram_only(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/file demo.md pass", "remote:stub", replies.append, is_tg=False)

    assert replies[-1] == "/file is only available in Telegram."


def test_file_command_requires_valid_argument_count(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    replies = []

    chat._handle_command("/file demo.md", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1].startswith("Usage: /file <path> <password>")


def test_file_command_requires_password_configuration(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/file demo.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1] == "fileTransferPassword is not configured for this Telegram chat."


def test_file_command_rejects_placeholder_password(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "CHANGE_ME",
    }
    replies = []

    chat._handle_command(
        "/file demo.md CHANGE_ME",
        "telegram:brain_agent",
        replies.append,
        is_tg=True,
    )

    assert replies[-1] == (
        "fileTransferPassword must be changed from the CHANGE_ME placeholder."
    )


def test_file_command_requires_ready_telegram_bot(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.md"
    doc.write_text("# demo\n", encoding="utf-8")
    chat._work_dir = str(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }
    replies = []

    chat._handle_command("/file demo.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1] == "Telegram bot is not ready for file transfers."


def test_file_command_reports_read_failures_from_telegram_bot(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.md"
    doc.write_text("# demo\n", encoding="utf-8")
    chat._work_dir = str(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }

    class ReadFailBot:
        def send_document(self, file_path, caption=None):
            raise OSError("disk error")

    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = ReadFailBot()
    replies = []

    chat._handle_command("/file demo.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1] == "Failed to read file: disk error"


def test_file_command_reports_send_failures_from_telegram_bot(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    doc = tmp_path / "demo.md"
    doc.write_text("# demo\n", encoding="utf-8")
    chat._work_dir = str(tmp_path)
    chat.cfg["channels"]["telegram"]["brain_agent"] = {
        "enabled": True,
        "fileTransferPassword": "1234",
    }

    class SendFailBot:
        def send_document(self, file_path, caption=None):
            raise RuntimeError("telegram offline")

    chat.__dict__["_telegram_bots"]["telegram:brain_agent"] = SendFailBot()
    replies = []

    chat._handle_command("/file demo.md 1234", "telegram:brain_agent", replies.append, is_tg=True)

    assert replies[-1] == "Failed to send file: telegram offline"


def test_message_verification_is_disabled_without_password(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_message("/ping", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Online. 0 sessions, 0 running."


def test_send_to_session_records_pending_and_turn_complete_delivers_to_channel(tmp_path: Path):
    """Message center: send_to_session records after mgr.send; _on_turn_complete delivers once and marks delivered."""
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []
    chat._register_channel("codecli", replies.append, is_tg=False)

    chat.send_to_session(2, "hello", "codecli")

    assert fake_mgr.sent_messages == [(2, "hello")]
    assert len(chat._pending_sends) == 1
    assert not chat._pending_sends[0].delivered
    assert chat._pending_sends[0].channel_key == "codecli"
    assert chat._pending_sends[0].session_id == 2

    chat._on_turn_complete(2, "output line one\nline two")

    assert any("output line one" in r and "session 2 reply" in r for r in replies)
    assert len(chat._pending_sends) == 0

    replies.clear()
    chat._on_turn_complete(2, "no duplicate")

    assert not any("no duplicate" in r for r in replies)


def test_turn_complete_drops_pending_when_channel_missing(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies = []
    chat._register_channel("codecli", replies.append, is_tg=False)

    chat.send_to_session(2, "hello", "codecli")
    chat._unregister_channel("codecli")
    chat._on_turn_complete(2, "output line one")

    assert fake_mgr.sent_messages == [(2, "hello")]
    assert len(chat._pending_sends) == 0
    assert replies == []

    chat._register_channel("codecli", replies.append, is_tg=False)
    chat.send_to_session(2, "hello again", "codecli")
    chat._on_turn_complete(2, "second reply")

    assert any("second reply" in message for message in replies)
    assert len(chat._pending_sends) == 0


def test_turn_complete_keeps_pending_after_delivery_failure_and_allows_retry(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["codecli"] = 2
    delivered: list[str] = []
    attempts = {"count": 0}

    def flaky_reply(text: str, **kwargs) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("temporary send failure")
        delivered.append(text)

    chat._register_channel("codecli", flaky_reply, is_tg=False)
    chat.send_to_session(2, "hello", "codecli")

    chat._on_turn_complete(2, "output line one")

    assert len(chat._pending_sends) == 1
    assert not chat._pending_sends[0].delivered

    chat._on_turn_complete(2, "output line one")

    assert attempts["count"] == 2
    assert any("output line one" in message for message in delivered)
    assert len(chat._pending_sends) == 0


def test_turn_complete_drops_dead_letter_after_repeated_delivery_failures(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    max_failures = 3
    chat._active["remote:broken"] = 2
    chat._active["codecli"] = 2
    delivered: list[str] = []
    failed_attempts = {"count": 0}

    def broken_reply(text: str, **kwargs) -> None:
        failed_attempts["count"] += 1
        raise RuntimeError("permanent send failure")

    def healthy_reply(text: str, **kwargs) -> None:
        delivered.append(text)

    chat._register_channel("remote:broken", broken_reply, is_tg=False)
    chat._register_channel("codecli", healthy_reply, is_tg=False)

    chat.send_to_session(2, "first message", "remote:broken")
    chat.send_to_session(2, "second message", "codecli")

    with chat._pending_sends_lock:
        chat._pending_sends[0].sent_at = 1.0
        chat._pending_sends[1].sent_at = 2.0

    for _ in range(max_failures):
        chat._on_turn_complete(2, "first result")

    assert failed_attempts["count"] == max_failures
    assert len(chat._pending_sends) == 1
    assert chat._pending_sends[0].channel_key == "codecli"
    assert not chat._pending_sends[0].delivered

    chat._on_turn_complete(2, "second result")

    assert delivered == ["[session 2 reply]\nsecond result"]
    assert len(chat._pending_sends) == 0


def test_remote_stub_reuses_shared_send_watch_and_turn_complete_flow(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["remote:stub"] = 2
    remote_replies: list[tuple[str, dict]] = []
    other_replies: list[tuple[str, dict]] = []

    def remote_reply(text: str, **kwargs) -> None:
        remote_replies.append((text, kwargs))

    def other_reply(text: str, **kwargs) -> None:
        other_replies.append((text, kwargs))

    chat._register_channel("remote:stub", remote_reply, is_tg=False)
    chat._register_channel("codecli", other_reply, is_tg=False)
    chat._register_channel("remote:ops", other_reply, is_tg=False)

    chat._handle_message("fix readme wording", "remote:stub", remote_reply, is_tg=False)

    assert fake_mgr.sent_messages == [(2, "fix readme wording")]
    assert len(chat._pending_sends) == 1
    assert chat._pending_sends[0].channel_key == "remote:stub"
    assert chat._pending_sends[0].session_id == 2
    assert remote_replies == [("[session 2] sent", {})]

    chat._on_watch_output(2, "watch line", {"remote:stub"})

    assert remote_replies[-1] == ("[watch:2]\nwatch line", {})
    assert other_replies == []

    chat._on_turn_complete(2, "remote final result")

    assert any(
        text == "[session 2 reply]\nremote final result" and kwargs == {}
        for text, kwargs in remote_replies
    )
    assert other_replies == []
    assert len(chat._pending_sends) == 0


def test_prune_ephemeral_channels_evicts_stale_and_overflow_entries(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    activity = OrderedDict(
        [
            ("remote:http:ops_bridge:alice", 1.0),
            ("remote:http:ops_bridge:bob", 2.0),
            ("remote:http:ops_bridge:carl", 9.0),
            ("remote:http:ops_bridge:dora", 9.5),
        ]
    )
    registered_keys = set(activity.keys())
    evicted: list[str] = []

    chat._prune_ephemeral_channels(
        activity,
        registered_keys,
        max_entries=1,
        idle_ttl_seconds=5,
        on_evict=evicted.append,
        now=10.0,
    )

    assert evicted == [
        "remote:http:ops_bridge:alice",
        "remote:http:ops_bridge:bob",
        "remote:http:ops_bridge:carl",
    ]
    assert list(activity.items()) == [("remote:http:ops_bridge:dora", 9.5)]
    assert registered_keys == {"remote:http:ops_bridge:dora"}


def test_observe_background_delivery_future_logs_failure(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    logged: list[str] = []

    monkeypatch.setattr(
        "cli_orchestrator.chat.logger.error",
        lambda message, *args: logged.append(message % args if args else message),
    )

    future = Future()
    chat._observe_background_delivery_future(future, label="Weixin send to alice")
    future.set_exception(RuntimeError("boom"))

    assert logged == ["Weixin send to alice failed: boom"]


def test_second_channel_http_bootstrap_reuses_shared_command_and_turn_complete_flow(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    channel_key = "remote:http:ops_bridge:alice"
    chat._active[channel_key] = 2
    replies: list[tuple[str, dict]] = []

    def reply_fn(text: str, **kwargs) -> None:
        replies.append((text, kwargs))

    chat._register_channel(
        channel_key,
        reply_fn,
        kind="remote",
        metadata={"adapter": "http", "channel_name": "ops_bridge", "sender": "alice"},
    )

    chat._handle_message("/list", channel_key, reply_fn, is_tg=False)
    chat._handle_message("fix phase five", channel_key, reply_fn, is_tg=False)

    assert replies[0][0].startswith("Sessions:\n")
    assert fake_mgr.sent_messages == [(2, "fix phase five")]
    assert chat._pending_sends[0].channel_key == channel_key

    chat._on_turn_complete(2, "phase five finished")

    assert replies[-1] == ("[session 2 reply]\nphase five finished", {})


def test_turn_complete_prefers_pending_origin_over_default_owner(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    cli_replies: list[str] = []
    remote_replies: list[tuple[str, dict]] = []

    def cli_reply(text: str, **_kwargs) -> None:
        cli_replies.append(text)

    def remote_reply(text: str, **kwargs) -> None:
        remote_replies.append((text, kwargs))

    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("remote:http:ops_bridge:alice", remote_reply, is_tg=False)
    chat._active["remote:http:ops_bridge:alice"] = 2
    chat._set_session_owner(2, "codecli")

    chat._handle_message("run from remote", "remote:http:ops_bridge:alice", remote_reply, is_tg=False)
    chat._on_turn_complete(2, "remote result")

    assert any(text == "[session 2 reply]\nremote result" for text, _ in remote_replies)
    assert cli_replies == []


def test_second_channel_http_does_not_inherit_telegram_only_capabilities(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    channel_key = "remote:http:ops_bridge:alice"
    chat._active[channel_key] = 2
    replies: list[tuple[str, dict]] = []

    def reply_fn(text: str, parse_mode=None, reply_markup=None) -> None:
        kwargs = {}
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        replies.append((text, kwargs))

    chat._register_channel(
        channel_key,
        reply_fn,
        kind="remote",
        metadata={"adapter": "http", "channel_name": "ops_bridge", "sender": "alice"},
    )

    chat._send_channel_message(
        channel_key,
        "hello",
        parse_mode="HTML",
        reply_markup={"keyboard": [[{"text": "/codex"}]]},
    )
    chat._handle_message("/fix readme wording", channel_key, reply_fn, is_tg=False)
    chat._handle_command("/file demo.md pass", channel_key, reply_fn, is_tg=False)

    assert replies[0] == ("hello", {})
    assert fake_mgr.sent_messages == []
    assert replies[1] == ("Unknown: /fix. /help", {})
    assert replies[2] == ("/file is only available in Telegram.", {})


def test_http_channel_adapter_accepts_messages_and_drains_polled_events():
    channel = HTTPChannel(
        name="ops_bridge",
        bind="127.0.0.1",
        port=0,
        channel_id="ops_bridge",
        auth_token="secret",
    )
    received: list[tuple[str, str]] = []
    channel._on_message = lambda sender, text: (
        received.append((sender, text)),
        channel.reply_callback(sender)(f"echo:{text}"),
    )
    payload = json.dumps({"sender": "alice", "text": "hello"}).encode("utf-8")
    accepted_handler = FakeHTTPHandler(
        "/message",
        headers={"X-CodeCLI-Token": "secret", "Content-Length": str(len(payload))},
        body=payload,
    )
    events_handler = FakeHTTPHandler("/events?sender=alice", headers={"X-CodeCLI-Token": "secret"})
    drained_handler = FakeHTTPHandler("/events?sender=alice", headers={"X-CodeCLI-Token": "secret"})

    channel._handle_post(accepted_handler)
    channel._handle_get(events_handler)
    channel._handle_get(drained_handler)

    assert accepted_handler.status_code == 200
    assert accepted_handler.json_body() == {
        "ok": True,
        "accepted": True,
        "channel_key": "remote:http:ops_bridge:alice",
    }
    assert received == [("alice", "hello")]
    assert events_handler.status_code == 200
    assert events_handler.json_body() == {
        "ok": True,
        "events": [
            {
                "channel_key": "remote:http:ops_bridge:alice",
                "sender": "alice",
                "text": "echo:hello",
            }
        ],
    }
    assert drained_handler.status_code == 200
    assert drained_handler.json_body() == {"ok": True, "events": []}


def test_http_channel_adapter_rejects_bad_token():
    channel = HTTPChannel(
        name="ops_bridge",
        bind="127.0.0.1",
        port=0,
        channel_id="ops_bridge",
        auth_token="secret",
    )
    payload = json.dumps({"sender": "alice", "text": "hello"}).encode("utf-8")
    handler = FakeHTTPHandler(
        "/message",
        headers={"X-CodeCLI-Token": "wrong-token", "Content-Length": str(len(payload))},
        body=payload,
    )

    channel._handle_post(handler)

    assert handler.status_code == 401
    assert handler.json_body() == {"ok": False, "error": "unauthorized"}


def test_message_verification_blocks_unverified_messages(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["messageVerification"] = {"enabled": True, "password": "secret"}
    replies = []

    chat._handle_message("hello", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "请先验证：发送 /auth <密码>"


def test_message_verification_success_discards_auth_message_and_unlocks_channel(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["messageVerification"] = {"enabled": True, "password": "secret", "ttlSeconds": 3600}
    chat._active["codecli"] = 1
    replies = []

    chat._handle_message("/auth secret", "codecli", replies.append, is_tg=False)
    chat._handle_message("continue", "codecli", replies.append, is_tg=False)

    assert replies[0] == "验证成功"
    assert fake_mgr.sent_messages == [(1, "continue")]
    assert replies[-1] == "[session 1] sent"


def test_message_verification_failure_discards_auth_message(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["messageVerification"] = {"enabled": True, "password": "secret"}
    chat._active["codecli"] = 1
    replies = []

    chat._handle_message("/auth nope", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "验证失败"
    assert fake_mgr.sent_messages == []


def test_message_verification_expires_after_ttl(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["messageVerification"] = {"enabled": True, "password": "secret", "ttlSeconds": 3600}
    chat._active["codecli"] = 1
    replies = []
    now = {"value": 10_000.0}

    monkeypatch.setattr(chat, "_now_ts", lambda: now["value"])

    chat._handle_message("/auth secret", "codecli", replies.append, is_tg=False)
    chat._handle_message("hello", "codecli", replies.append, is_tg=False)
    now["value"] += 3601
    chat._handle_message("again", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "hello")]
    assert replies[-1] == "请先验证：发送 /auth <密码>"


def test_message_verification_activity_refreshes_ttl_for_commands_and_messages(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["messageVerification"] = {"enabled": True, "password": "secret", "ttlSeconds": 10}
    chat._active["codecli"] = 1
    replies = []
    now = {"value": 1_000.0}

    monkeypatch.setattr(chat, "_now_ts", lambda: now["value"])

    chat._handle_message("/auth secret", "codecli", replies.append, is_tg=False)
    now["value"] += 5
    chat._handle_message("/help", "codecli", replies.append, is_tg=False)
    now["value"] += 9
    chat._handle_message("hello", "codecli", replies.append, is_tg=False)
    now["value"] += 11
    chat._handle_message("blocked", "codecli", replies.append, is_tg=False)

    assert replies[0] == "验证成功"
    assert any("Start:  /claude /cursor /codex /opencode /bash [cwd]" in reply for reply in replies)
    assert fake_mgr.sent_messages == [(1, "hello")]
    assert replies[-1] == "请先验证：发送 /auth <密码>"


def test_message_verification_activity_during_startup_grace_refreshes_ttl(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["security"] = {
        "verification": {
            "enabled": True,
            "password": "secret",
            "ttl_seconds": 3600,
            "startup_grace_seconds": 3600,
        }
    }
    chat._active["codecli"] = 1
    replies = []
    now = {"value": 10_000.0}

    monkeypatch.setattr(chat, "_now_ts", lambda: now["value"])
    chat._boot_time = now["value"]

    chat._handle_message("hello", "codecli", replies.append, is_tg=False)
    now["value"] += 3599
    chat._handle_message("/help", "codecli", replies.append, is_tg=False)
    now["value"] += 2
    chat._handle_message("again", "codecli", replies.append, is_tg=False)
    now["value"] += 3601
    chat._handle_message("blocked", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "hello"), (1, "again")]
    assert any("Start:  /claude /cursor /codex /opencode /bash [cwd]" in reply for reply in replies)
    assert replies[-1] == "请先验证：发送 /auth <密码>"


def test_message_verification_during_startup_grace_extends_past_grace(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["security"] = {
        "verification": {
            "enabled": True,
            "password": "secret",
            "ttl_seconds": 3600,
            "startup_grace_seconds": 3600,
        }
    }
    chat._active["codecli"] = 1
    replies = []
    now = {"value": 20_000.0}

    monkeypatch.setattr(chat, "_now_ts", lambda: now["value"])
    chat._boot_time = now["value"]

    now["value"] += 1800
    chat._handle_message("/auth secret", "codecli", replies.append, is_tg=False)
    now["value"] = chat._boot_time + 3601
    chat._handle_message("hello", "codecli", replies.append, is_tg=False)
    now["value"] += 3599
    chat._handle_message("hello again", "codecli", replies.append, is_tg=False)
    now["value"] += 3601
    chat._handle_message("blocked", "codecli", replies.append, is_tg=False)

    assert replies[0] == "验证成功"
    assert fake_mgr.sent_messages == [(1, "hello"), (1, "hello again")]
    assert replies[-1] == "请先验证：发送 /auth <密码>"


def test_message_verification_supports_security_config_shape(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["security"] = {
        "verification": {"enabled": True, "ttl_seconds": 3600, "password": "secret"}
    }
    chat._active["codecli"] = 1
    replies = []
    now = {"value": 20_000.0}

    monkeypatch.setattr(chat, "_now_ts", lambda: now["value"])

    chat._handle_message("/auth secret", "codecli", replies.append, is_tg=False)
    chat._handle_message("hello", "codecli", replies.append, is_tg=False)
    now["value"] += 3601
    chat._handle_message("hello again", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [(1, "hello")]
    assert replies[0] == "验证成功"
    assert replies[-1] == "请先验证：发送 /auth <密码>"


def test_handle_tool_message_routes_through_shared_message_handler(tmp_path: Path):
    chat, _ = make_chat(tmp_path)

    reply = chat.handle_tool_message("/ping")

    assert reply == "Online. 0 sessions, 0 running."


def test_handle_tool_message_returns_structured_payload_and_bypasses_gate(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["messageVerification"] = {"enabled": True, "password": "secret"}

    result = chat.handle_tool_message_structured("/ping")

    assert result["kind"] == "observation"
    assert result["action"] == "healthcheck"
    assert result["status"] == "ok"
    assert result["reply_text"] == "Online. 0 sessions, 0 running."
    assert result["gate_bypassed"] is True
    assert result["replies"] == ["Online. 0 sessions, 0 running."]
    assert result["active_session"] is None
    assert result["next_suggested_commands"] == [
        "/claude <path>",
        "/codex <path>",
        "/help",
    ]
    assert "system is reachable" in result["next_suggested_reason"].lower()


def test_handle_tool_message_structured_marks_start_session_actions(tmp_path: Path):
    """Tool mode requires path when starting a session; with path a session is created."""
    chat, _ = make_chat(tmp_path)
    cwd = str(tmp_path)
    # Quote path so shlex.split preserves it on Windows (backslashes)
    result = chat.handle_tool_message_structured(f'/claude "{cwd}"')

    assert result["action"] == "start_session"
    assert result["kind"] == "mutation"
    assert result["status"] == "ok"
    assert result["active_session"] is not None
    assert result["next_suggested_commands"] == ["/status", "/output", "/logs 50"]
    assert "new session was just created" in result["next_suggested_reason"].lower()


def test_tool_mode_requires_path_when_starting_session(tmp_path: Path):
    """In tool mode, start commands without path return a clear message and do not create a session."""
    chat, _ = make_chat(tmp_path)

    result = chat.handle_tool_message_structured("/claude", channel_key="tool:default")

    assert result["action"] == "start_session"
    assert result["status"] == "error"
    assert "working directory" in result["reply_text"].lower() or "path" in result["reply_text"].lower()
    assert result["active_session"] is None
    assert result["error"] is not None


def test_tool_mode_requires_explicit_cwd_for_cursor_resume_with_chat_id(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)

    result = chat.handle_tool_message_structured("/cursor-resume chat_123", channel_key="tool:default")

    assert result["status"] == "error"
    assert "working directory" in result["reply_text"].lower() or "path" in result["reply_text"].lower()
    assert fake_mgr.started_commands == []


def test_tool_mode_requires_explicit_cwd_for_cursor_worktree_with_name(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)

    result = chat.handle_tool_message_structured("/cursor-worktree feature-a", channel_key="tool:default")

    assert result["status"] == "error"
    assert "working directory" in result["reply_text"].lower() or "path" in result["reply_text"].lower()
    assert fake_mgr.started_commands == []


def test_tool_mode_allows_cursor_resume_with_explicit_cwd(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()

    chat, fake_mgr = make_chat(tmp_path)

    result = chat.handle_tool_message_structured(
        f'/cursor-resume chat_123 --cwd "{project}"',
        channel_key="tool:default",
    )

    assert result["status"] == "ok"
    assert len(fake_mgr.started_commands) == 1
    command, cwd, tool = fake_mgr.started_commands[0]
    assert shlex.split(command) == ["agent", "--resume", "chat_123"]
    assert cwd == str(project)
    assert tool == "cursor"


def test_inbound_message_log_summary_omits_message_body():
    assert _summarize_inbound_message_for_log('/auth "secret token"') == (
        "kind=command command=/auth argc=1 len=20"
    )
    assert _summarize_inbound_message_for_log("plain text body") == "kind=text len=15"


def test_deliver_to_user_logging_omits_message_body(monkeypatch):
    captured = {}

    def fake_info(message, *args, **kwargs):
        captured["message"] = message
        captured["args"] = args
        captured["kwargs"] = kwargs

    monkeypatch.setattr("cli_orchestrator.chat.logger.info", fake_info)

    _log_deliver_to_user(7, "tool:default", "sensitive output line")

    assert captured["message"] == "deliver_to_user session_id=%s channel=%s message_length=%s"
    assert captured["args"] == (7, "tool:default", len("sensitive output line"))
    assert "sensitive output line" not in str(captured)


def test_tool_adapter_returns_langchain_compatible_tool(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    adapter = CodeCLIToolAdapter(chat=chat)

    fake_langchain = types.ModuleType("langchain")
    fake_tools = types.ModuleType("langchain.tools")

    class FakeToolRuntime:
        def __init__(self):
            self.events = []

        def stream_writer(self, message: str):
            self.events.append(message)

    class FakeLangChainTool:
        def __init__(self, fn, name, description=None, args_schema=None, response_format="content"):
            self._fn = fn
            self.name = name
            self.description = description or fn.__doc__ or ""
            self.args_schema = args_schema
            self.response_format = response_format

        def invoke(self, payload):
            if isinstance(payload, dict):
                return self._fn(**payload)
            return self._fn(payload)

    def fake_tool(name, description=None, args_schema=None, response_format="content", **kwargs):
        def decorator(fn):
            return FakeLangChainTool(
                fn,
                name,
                description=description,
                args_schema=args_schema,
                response_format=response_format,
            )

        return decorator

    setattr(fake_tools, "tool", fake_tool)
    setattr(fake_tools, "ToolRuntime", FakeToolRuntime)
    setattr(fake_langchain, "tools", fake_tools)
    monkeypatch.setitem(sys.modules, "langchain", fake_langchain)
    monkeypatch.setitem(sys.modules, "langchain.tools", fake_tools)

    tool = adapter.as_langchain_tool(name="codecli_runtime")
    runtime = FakeToolRuntime()
    result = tool.invoke({"message": "/ping", "runtime": runtime})

    assert tool.name == "codecli_runtime"
    assert tool.args_schema is not None
    assert tool.response_format == "content"
    assert result["action"] == "healthcheck"
    assert result["reply_text"] == "Online. 0 sessions, 0 running."
    assert result["gate_bypassed"] is True
    assert runtime.events[0] == "CodeCLI received input (5 chars)"
    assert any("action=healthcheck" in event for event in runtime.events)
    assert result["langchain_runtime"]["tool_call_id"] is None


def test_tool_adapter_supports_content_and_artifact_mode_with_runtime_metadata(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    adapter = CodeCLIToolAdapter(chat=chat)

    fake_langchain = types.ModuleType("langchain")
    fake_tools = types.ModuleType("langchain.tools")

    class FakeToolRuntime:
        def __init__(self):
            self.events = []
            self.tool_call_id = "call_123"
            self.context = {"channel": "tool"}
            self.state = {"turn": 1}
            self.store = object()

        def stream_writer(self, message: str):
            self.events.append(message)

    class FakeLangChainTool:
        def __init__(self, fn, name, description=None, args_schema=None, response_format="content"):
            self._fn = fn
            self.func = fn
            self.name = name
            self.description = description or fn.__doc__ or ""
            self.args_schema = args_schema
            self.response_format = response_format

        def invoke(self, payload):
            if isinstance(payload, dict):
                return self._fn(**payload)
            return self._fn(payload)

    def fake_tool(name, description=None, args_schema=None, response_format="content", **kwargs):
        def decorator(fn):
            return FakeLangChainTool(
                fn,
                name,
                description=description,
                args_schema=args_schema,
                response_format=response_format,
            )

        return decorator

    setattr(fake_tools, "tool", fake_tool)
    setattr(fake_tools, "ToolRuntime", FakeToolRuntime)
    setattr(fake_langchain, "tools", fake_tools)
    monkeypatch.setitem(sys.modules, "langchain", fake_langchain)
    monkeypatch.setitem(sys.modules, "langchain.tools", fake_tools)

    tool = adapter.as_langchain_tool(name="codecli_runtime", response_format="content_and_artifact")
    runtime = FakeToolRuntime()
    content, artifact = tool.invoke({"message": "/ping", "runtime": runtime})

    assert tool.response_format == "content_and_artifact"
    assert content == "Online. 0 sessions, 0 running."
    assert artifact["reply_text"] == content
    assert artifact["langchain_runtime"] == {
        "tool_call_id": "call_123",
        "has_context": True,
        "has_state": True,
        "has_store": True,
    }
    assert runtime.events[0] == "CodeCLI received input (5 chars)"


def test_real_langchain_tool_exposes_message_schema_and_structured_content_mode(tmp_path: Path):
    pytest.importorskip("langchain")
    chat, _ = make_chat(tmp_path)

    tool = CodeCLIToolAdapter(chat=chat).as_langchain_tool(name="codecli_runtime", description="Run CodeCLI.")
    schema = tool.args_schema.model_json_schema()

    assert tool.response_format == "content"
    assert "message" in schema["properties"]
    assert "CodeCLI command" in schema["properties"]["message"]["description"]

    result = tool.invoke({"message": "/ping"})

    assert result["status"] == "ok"
    assert result["reply_text"] == "Online. 0 sessions, 0 running."


def test_real_langchain_tool_supports_content_and_artifact_mode(tmp_path: Path):
    pytest.importorskip("langchain")
    chat, _ = make_chat(tmp_path)

    tool = CodeCLIToolAdapter(chat=chat).as_langchain_tool(
        name="codecli_runtime",
        description="Run CodeCLI.",
        response_format="content_and_artifact",
    )

    invoke_result = tool.invoke({"message": "/ping"})
    content, artifact = tool.func("/ping")

    assert tool.response_format == "content_and_artifact"
    assert invoke_result == "Online. 0 sessions, 0 running."
    assert content == invoke_result
    assert artifact["reply_text"] == invoke_result
    assert artifact["status"] == "ok"


def test_tool_adapter_includes_active_session_status_hint(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["tool:default"] = 1

    result = CodeCLIToolAdapter(chat=chat).invoke("/status")

    assert result["kind"] == "observation"
    assert result["action"] == "inspect_session"
    assert result["active_session"]["session_id"] == 1
    assert result["active_session"]["state"] == "idle"
    assert "Session 1 is idle." in result["status_hint"]
    assert result["next_suggested_commands"] == ["send your next task", "/watch", "/status"]
    assert "ready for more work" in result["next_suggested_reason"].lower()


def test_tool_suggestions_prioritize_confirmation_state(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["tool:default"] = 1
    fake_mgr.status_state = "need_confirmation"
    fake_mgr.status_display_text = "needs confirmation"

    result = chat.handle_tool_message_structured("/status")

    assert result["next_suggested_commands"] == ["/y", "/n", "/status", "/output"]
    assert "waiting for an explicit yes/no confirmation" in result["next_suggested_reason"].lower()


def test_tool_suggestions_prioritize_waiting_input_state(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["tool:default"] = 1
    fake_mgr.status_state = "waiting_input"
    fake_mgr.status_display_text = "waiting for user input"

    result = chat.handle_tool_message_structured("/status")

    assert result["next_suggested_commands"] == ["send your next task", "/status", "/output"]
    assert "waiting for the next user instruction" in result["next_suggested_reason"].lower()


def test_tool_suggestions_prioritize_completed_state(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["tool:default"] = 1
    fake_mgr.status_state = "completed"
    fake_mgr.status_display_text = "task completed"

    result = chat.handle_tool_message_structured("/status")

    assert result["next_suggested_commands"] == ["send your next task", "/logs 50", "/stop"]
    assert "reports completion" in result["next_suggested_reason"].lower()


def test_tool_adapter_invoke_text_returns_reply_only(tmp_path: Path):
    chat, _ = make_chat(tmp_path)

    result = CodeCLIToolAdapter(chat=chat).invoke_text("/ping")

    assert result == "Online. 0 sessions, 0 running."


def test_tool_error_suggests_help_and_start(tmp_path: Path):
    chat, _ = make_chat(tmp_path)

    result = chat.handle_tool_message_structured("/use 99")

    assert result["status"] == "error"
    assert result["next_suggested_commands"] == [
        "/claude <path>",
        "/codex <path>",
        "/help",
    ]
    assert "looks unsuccessful" in result["next_suggested_reason"].lower()


def test_reboot_stops_sessions_without_preserving_restore_state(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []
    spawned = []

    monkeypatch.setattr("cli_orchestrator.commands.system.subprocess.Popen", lambda argv, cwd=None: spawned.append((argv, cwd)))

    with pytest.raises(SystemExit):
        chat._handle_command("/reboot", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "stop_all_preserve_state", False) is False
    assert replies[:2] == ["Stopping all sessions...", "Rebooting..."]
    assert spawned


def test_reboot_reports_spawn_failure_without_stopping_sessions(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(
        "cli_orchestrator.commands.system.subprocess.Popen",
        lambda argv, cwd=None: (_ for _ in ()).throw(OSError("spawn failed")),
    )

    chat._handle_command("/reboot", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "stop_all_preserve_state", False) is False
    # spawn 失败时不应先回“Stopping all sessions...”——会话其实一个都没停。
    assert replies == ["Reboot failed: spawn failed"]


def test_info_command_includes_active_session_for_cli(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(tmp_path)
    chat._active["codecli"] = 2
    chat._set_session_owner(2, "codecli")
    chat._set_session_output_mode(2, "stream")
    replies = []

    chat._handle_command("/info", "codecli", replies.append, is_tg=False)

    assert replies[-1] == (
        f"Boot: 0311-1200\n"
        f"Dir: {tmp_path}\n"
        "Sessions: 2 total, 2 active\n"
        "Active: session 2\n"
        "Active output: session 2 (stream, source: session)\n"
        "Owned: session 2"
    )


def test_restore_info_command_uses_persisted_session_output_source(tmp_path: Path, monkeypatch):
    chat, _ = make_restored_chat(tmp_path, monkeypatch, output_mode="stream")
    chat._work_dir = str(tmp_path)
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_command("/info", "codecli", replies.append, is_tg=False)

    assert "Active: session 1" in replies[-1]
    assert "Active output: session 1 (stream, source: session)" in replies[-1]


def test_info_command_uses_html_for_telegram(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    chat._set_session_owner(1, "telegram:brain_agent")
    chat._set_session_output_mode(1, "stream")
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/info", "telegram:brain_agent", tg_reply, is_tg=True)

    text, kwargs = replies[-1]
    parts = [p for p in str(tmp_path).replace("\\", "/").split("/") if p]
    expected_dir = str(tmp_path) if len(parts) <= 2 else ".../" + "/".join(parts[-2:])
    assert kwargs["parse_mode"] == "HTML"
    assert f"Dir: <code>{expected_dir}</code>" in text
    assert "Active: <code>session 1</code>" in text
    assert "Active output: <code>session 1 (stream, source: session)</code>" in text
    assert "Owned: <code>session 1</code>" in text


def test_telegram_info_command_uses_html_from_handle_message(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._work_dir = str(tmp_path)
    chat._active["telegram:brain_agent"] = 1
    chat._set_session_owner(1, "telegram:brain_agent")
    chat._set_session_output_mode(1, "stream")
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_message("/info", "telegram:brain_agent", tg_reply, is_tg=True)

    text, kwargs = replies[-1]
    parts = [p for p in str(tmp_path).replace("\\", "/").split("/") if p]
    expected_dir = str(tmp_path) if len(parts) <= 2 else ".../" + "/".join(parts[-2:])
    assert fake_mgr.sent_messages == []
    assert kwargs["parse_mode"] == "HTML"
    assert f"Dir: <code>{expected_dir}</code>" in text
    assert "Active: <code>session 1</code>" in text
    assert "Active output: <code>session 1 (stream, source: session)</code>" in text
    assert "Owned: <code>session 1</code>" in text


def test_status_command_includes_ownership_details_for_cli(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["codecli"] = 2
    chat._set_session_owner(2, "remote:http:ops_bridge:alice")
    chat._set_session_output_mode(2, "result")
    chat.send_to_session(2, "hello", "codecli", output_mode="stream")
    replies: list[str] = []

    chat._handle_command("/status 2", "codecli", replies.append, is_tg=False)

    assert "Owner: remote:http:ops_bridge:alice" in replies[-1]
    assert "Result owner: remote:http:ops_bridge:alice" in replies[-1]
    assert "Claimable: no" in replies[-1]
    assert "Default output: result (source: session)" in replies[-1]
    assert "Effective output: stream (source: explicit)" in replies[-1]


def test_restore_status_command_uses_persisted_session_output_source(tmp_path: Path, monkeypatch):
    chat, _ = make_restored_chat(tmp_path, monkeypatch, output_mode="stream")
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_command("/status 1", "codecli", replies.append, is_tg=False)

    assert "Default output: stream (source: session)" in replies[-1]
    assert "Effective output: stream (source: session)" in replies[-1]


def test_status_command_includes_ownership_details_for_telegram(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["telegram:brain_agent"] = 2
    chat._set_session_owner(2, "telegram:brain_agent")
    chat._set_session_output_mode(2, "stream")
    replies: list[tuple[str, dict]] = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/status 2", "telegram:brain_agent", tg_reply, is_tg=True)

    text, kwargs = replies[-1]
    assert kwargs["parse_mode"] == "HTML"
    assert "Owner: telegram:brain_agent" in text
    assert "Result owner: telegram:brain_agent" in text
    assert "Claimable: no" in text
    assert "Default output: stream (source: session)" in text
    assert "Effective output: stream (source: session)" in text


def test_status_command_shows_default_and_automatic_sources_for_cli(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat.send_to_session(2, "pytest -q tests/test_chat_commands.py", "codecli")
    chat._handle_command("/status 2", "codecli", replies.append, is_tg=False)

    assert "Default output: result (source: default)" in replies[-1]
    assert "Effective output: stream (source: automatic:builtin:test_command)" in replies[-1]


def test_restore_send_uses_persisted_session_output_mode_on_first_send(tmp_path: Path, monkeypatch):
    chat, restored_process = make_restored_chat(tmp_path, monkeypatch, output_mode="stream")
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_message("continue after restore", "codecli", replies.append, is_tg=False)

    assert restored_process.sent_lines == ["continue after restore"]
    assert replies[-1] == "[session 1] sent"
    assert len(chat._pending_sends) == 1
    assert chat._pending_sends[0].output_mode == "stream"
    assert chat._pending_sends[0].output_source == "session"


def test_restore_session_default_stays_above_automatic_and_below_explicit_on_send(tmp_path: Path, monkeypatch):
    chat, restored_process = make_restored_chat(tmp_path, monkeypatch, output_mode="result")
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_command("/send pytest -q tests/test_chat_commands.py", "codecli", replies.append, is_tg=False)
    chat._handle_command(
        "/send --output stream pytest -q tests/test_chat_commands.py",
        "codecli",
        replies.append,
        is_tg=False,
    )

    assert restored_process.sent_lines == [
        "pytest -q tests/test_chat_commands.py",
        "pytest -q tests/test_chat_commands.py",
    ]
    assert len(chat._pending_sends) == 2
    assert chat._pending_sends[0].output_mode == "result"
    assert chat._pending_sends[0].output_source == "session"
    assert chat._pending_sends[1].output_mode == "stream"
    assert chat._pending_sends[1].output_source == "explicit"


def test_restore_telegram_result_path_keeps_quiet_result(tmp_path: Path, monkeypatch):
    chat, restored_process = make_restored_chat(tmp_path, monkeypatch, output_mode="result")
    chat._active["telegram:brain_agent"] = 1
    replies: list[tuple[str, dict]] = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_message("continue after restore", "telegram:brain_agent", tg_reply, is_tg=True)

    assert restored_process.sent_lines == ["continue after restore"]
    assert replies == []
    assert len(chat._pending_sends) == 1
    assert chat._pending_sends[0].output_mode == "result"
    assert chat._pending_sends[0].output_source == "session"


def test_restore_stream_send_does_not_register_watch(tmp_path: Path, monkeypatch):
    chat, restored_process = make_restored_chat(tmp_path, monkeypatch, output_mode="stream")
    chat._active["codecli"] = 1
    replies: list[str] = []

    chat._handle_message("run after restore", "codecli", replies.append, is_tg=False)

    assert restored_process.sent_lines == ["run after restore"]
    assert replies[-1] == "[session 1] sent"
    assert chat.mgr._watchers == {}


def test_configured_output_policy_rule_can_override_builtin_matcher_without_changing_precedence(tmp_path: Path):
    chat, fake_mgr = make_chat(
        tmp_path,
        {
            "output_policy": {
                "rules": [
                    {
                        "name": "send-short-qa-stream",
                        "mode": "stream",
                        "commandMode": "send_command",
                        "template": "short_qa",
                    }
                ]
            }
        },
    )
    chat._active["codecli"] = 2
    replies: list[str] = []

    chat._handle_command("/send explain this function", "codecli", replies.append, is_tg=False)
    chat._handle_command("/status 2", "codecli", replies.append, is_tg=False)
    chat._handle_command("/mode result", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send explain this function", "codecli", replies.append, is_tg=False)
    chat._handle_command("/send --output result explain this function", "codecli", replies.append, is_tg=False)

    assert fake_mgr.sent_messages == [
        (2, "explain this function"),
        (2, "explain this function"),
        (2, "explain this function"),
    ]
    assert chat._pending_sends[0].output_mode == "stream"
    assert chat._pending_sends[0].output_source == "automatic"
    assert "Effective output: stream (source: automatic:config:send-short-qa-stream)" in replies[1]
    assert chat._pending_sends[1].output_mode == "result"
    assert chat._pending_sends[1].output_source == "session"
    assert chat._pending_sends[2].output_mode == "result"
    assert chat._pending_sends[2].output_source == "explicit"


def test_stopall_interrupts_each_listed_session_and_ignores_missing(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(
        fake_mgr,
        "list_sessions",
        lambda: [{"id": 1, "status": "running"}, {"id": 99, "status": "running"}, {"id": 2, "status": "idle"}],
    )

    chat._handle_command("/stopall", "codecli", replies.append, is_tg=False)

    assert fake_mgr.interrupt_calls == [1, 2]
    assert replies[-1] == "Stopped 2 running tasks."


def test_exit_command_is_rejected_in_tool_mode(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)

    result = chat.handle_tool_message_structured("/exit")

    assert result["status"] == "error"
    assert result["reply_text"] == (
        "Embedded tool mode cannot terminate the host process. "
        "Use /stopall to stop managed sessions."
    )
    assert getattr(fake_mgr, "stop_all_preserve_state", None) is None


def test_exit_command_stops_sessions_and_exits_in_cli_mode(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 1
    replies = []

    with pytest.raises(SystemExit):
        chat._handle_command("/exit", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "stop_all_preserve_state", False) is False
    assert replies == ["Stopping all sessions...", "All sessions stopped. Shutting down."]
    assert chat._active == {}


def test_help_unknown_topic_reports_error(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/help unknown", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Unknown help topic. Try /help or /help cursor."


@pytest.mark.asyncio
async def test_run_cli_does_not_restore_sessions_on_startup(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)

    monkeypatch.setattr(fake_mgr, "restore_sessions", lambda: (_ for _ in ()).throw(AssertionError("should not restore")))
    monkeypatch.setattr(builtins, "input", lambda prompt="": (_ for _ in ()).throw(EOFError()))

    await chat.run_cli()

    assert getattr(fake_mgr, "stop_all_preserve_state", False) is False


@pytest.mark.asyncio
async def test_run_tool_does_not_restore_sessions_on_startup(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    wait_calls = []

    monkeypatch.setattr(fake_mgr, "restore_sessions", lambda: (_ for _ in ()).throw(AssertionError("should not restore")))
    monkeypatch.setattr(builtins, "input", lambda prompt="": (_ for _ in ()).throw(EOFError()))
    monkeypatch.setattr(chat, "_wait_tool_shutdown", lambda: wait_calls.append("wait") or asyncio.sleep(0))

    await chat.run_tool()

    assert getattr(fake_mgr, "stop_all_preserve_state", False) is False
    assert wait_calls == ["wait"]


@pytest.mark.asyncio
async def test_run_tool_does_not_read_stdin(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)

    monkeypatch.setattr(builtins, "input", lambda prompt="": (_ for _ in ()).throw(AssertionError("input should not be called")))
    monkeypatch.setattr(chat, "_wait_tool_shutdown", lambda: asyncio.sleep(0))

    await chat.run_tool()


@pytest.mark.asyncio
async def test_run_accepts_cli_alias_and_tool_channel(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    calls = []

    async def fake_run_cli():
        calls.append("cli")

    async def fake_run_tool():
        calls.append("tool")

    async def fake_run_http(channel_name: str = "ops_bridge"):
        calls.append(("http", channel_name))

    monkeypatch.setattr(chat, "run_cli", fake_run_cli)
    monkeypatch.setattr(chat, "run_tool", fake_run_tool)
    monkeypatch.setattr(chat, "run_http", fake_run_http)

    await chat.run("cli")
    await chat.run("tool")
    await chat.run("http:ops_bridge")
    chat.cfg["default_channel"]["default"] = "tool"
    await chat.run(None)
    chat.cfg["default_channel"]["default"] = "http"
    chat.cfg["default_channel"]["http"] = "ops_bridge"
    await chat.run(None)

    assert calls == ["cli", "tool", ("http", "ops_bridge"), "tool", ("http", "ops_bridge")]


@pytest.mark.asyncio
async def test_run_http_registers_remote_channel_and_routes_messages(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["remote:http:ops_bridge:alice"] = 2
    replies: list[tuple[str, str, dict]] = []

    class FakeHTTPChannel:
        def __init__(self, **kwargs):
            self.channel_id = kwargs["channel_id"]
            self.bind = kwargs["bind"]
            self.listening_port = kwargs["port"]

        def channel_key_for_sender(self, sender: str) -> str:
            return f"remote:http:{self.channel_id}:{sender}"

        def reply_callback(self, sender: str):
            def reply(text: str, **kwargs) -> None:
                replies.append((sender, text, kwargs))

            return reply

        def serve_forever(self, on_message):
            on_message("alice", "ship phase 5")

        def shutdown(self):
            replies.append(("system", "shutdown", {}))

    monkeypatch.setattr(
        "cli_orchestrator.chat.load_http_channel_config",
        lambda name, path: {
            "name": name,
            "enabled": True,
            "bind": "127.0.0.1",
            "port": 8787,
            "channel_id": "ops_bridge",
            "auth_token": "secret",
            "auth_token_env": "",
            "sender_field": "sender",
            "message_field": "text",
            "message_path": "/message",
            "events_path": "/events",
            "events_store_path": "",
            "max_events_per_sender": 100,
        },
    )
    monkeypatch.setattr("cli_orchestrator.chat.HTTPChannel", FakeHTTPChannel)

    await chat.run_http("ops_bridge")

    assert fake_mgr.sent_messages == [(2, "ship phase 5")]
    assert ("alice", "[session 2] sent", {}) in replies
    assert ("system", "shutdown", {}) in replies
    assert chat._channels.get("remote:http:ops_bridge:alice") is None


def test_reply_list_tg_escapes_tool_names(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._reply_list_tg(
        [{"id": 3, "status": "idle", "tool": 'agent<beta>&test', "command": 'agent<beta>&test'}],
        "telegram:brain_agent",
        tg_reply,
    )

    assert replies
    text, kwargs = replies[-1]
    assert kwargs["parse_mode"] == "HTML"
    assert "agent&lt;beta&gt;&amp;test" in text
    assert "agent<beta>&test" not in text


def test_state_change_routes_to_all_registered_channels(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    cli_replies = []
    tg_replies = []

    def cli_reply(text, **kwargs):
        cli_replies.append((text, kwargs))

    def tg_reply(text, **kwargs):
        tg_replies.append((text, kwargs))

    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)

    chat._on_state_change(
        9,
        "running",
        "completed",
        {
            "command": 'agent<beta>&test',
            "tool": None,
            "last_output_preview": "done <ok>",
        },
    )

    assert cli_replies
    assert tg_replies
    assert "Session 9" in cli_replies[-1][0]
    assert tg_replies[-1][1]["parse_mode"] == "HTML"
    assert "agent&lt;beta&gt;&amp;test" in tg_replies[-1][0]
    assert "done &lt;ok&gt;" in tg_replies[-1][0]


def test_state_change_routes_only_to_session_owner_when_ownership_exists(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    cli_replies = []
    tg_replies = []

    def cli_reply(text, **kwargs):
        cli_replies.append((text, kwargs))

    def tg_reply(text, **kwargs):
        tg_replies.append((text, kwargs))

    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)
    chat._set_session_owner(9, "codecli")

    chat._on_state_change(
        9,
        "running",
        "completed",
        {
            "command": "codex",
            "tool": None,
            "last_output_preview": "done",
        },
    )

    assert cli_replies
    assert tg_replies == []


def test_stream_output_mode_pushes_preview_to_pending_origin_without_registering_watch(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    cli_replies: list[tuple[str, dict]] = []
    remote_replies: list[tuple[str, dict]] = []

    def cli_reply(text, **kwargs):
        cli_replies.append((text, kwargs))

    def remote_reply(text, **kwargs):
        remote_replies.append((text, kwargs))

    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("remote:stub", remote_reply, is_tg=False)
    chat._set_session_owner(2, "codecli")
    chat.send_to_session(2, "run from remote", "remote:stub", output_mode="stream")

    chat._on_state_change(
        2,
        "running",
        "running",
        {
            "command": "codex",
            "tool": None,
            "last_output_preview": "stream preview",
        },
    )

    assert any("stream preview" in text for text, _ in remote_replies)
    assert fake_mgr.watch_add_calls == []
    assert fake_mgr.watch_remove_calls == []

    chat._on_turn_complete(2, "stream final")

    assert any(text == "[session 2 reply]\nstream final" for text, _ in remote_replies)
    assert cli_replies == [] or all("stream final" not in text for text, _ in cli_replies)


def test_claim_and_handoff_require_explicit_transfer(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._active["codecli"] = 2
    chat._active["remote:http:ops_bridge:alice"] = 2
    chat._set_session_owner(2, "codecli")
    cli_replies: list[str] = []
    remote_replies: list[str] = []

    chat._handle_command("/claim 2", "remote:http:ops_bridge:alice", remote_replies.append, is_tg=False)
    chat._handle_command("/handoff 2", "codecli", cli_replies.append, is_tg=False)
    chat._handle_command("/claim 2", "remote:http:ops_bridge:alice", remote_replies.append, is_tg=False)
    chat._handle_message("normal text should not switch owner", "codecli", cli_replies.append, is_tg=False)

    ownership = chat._get_session_ownership(2)
    assert "owned by codecli" in remote_replies[0]
    assert cli_replies[0] == "Session 2 is now available for claim."
    assert remote_replies[1] == "Claimed session 2."
    assert ownership is not None
    assert ownership.control_channel_key == "remote:http:ops_bridge:alice"
    assert ownership.claimable is False
    assert any(message == "[session 2] sent" for message in cli_replies)
    final_ownership = chat._get_session_ownership(2)
    assert final_ownership is not None
    assert final_ownership.control_channel_key == "remote:http:ops_bridge:alice"


def test_watch_remains_explicit_and_does_not_depend_on_owner(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["remote:http:ops_bridge:alice"] = 2
    chat._set_session_owner(2, "codecli")
    replies: list[str] = []

    chat._handle_command("/watch 2", "remote:http:ops_bridge:alice", replies.append, is_tg=False)
    chat._handle_command("/unwatch 2", "remote:http:ops_bridge:alice", replies.append, is_tg=False)

    assert fake_mgr.watch_add_calls == [(2, "remote:http:ops_bridge:alice")]
    assert fake_mgr.watch_remove_calls == [(2, "remote:http:ops_bridge:alice")]
    assert replies == [
        "Watching session 2. /unwatch 2 to stop.",
        "Stopped watching session 2.",
    ]


def test_watch_output_routes_only_to_subscribed_registered_channel(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    cli_replies = []
    tg_replies = []

    def cli_reply(text, **kwargs):
        cli_replies.append((text, kwargs))

    def tg_reply(text, **kwargs):
        tg_replies.append((text, kwargs))

    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)

    chat._on_watch_output(4, "watch line <1>", {"telegram:brain_agent"})

    assert not cli_replies
    assert tg_replies
    assert tg_replies[-1][1]["parse_mode"] == "HTML"
    assert "watch line &lt;1&gt;" in tg_replies[-1][0]


def test_tg_quick_reply_markup_uses_auto_send_keyboard(tmp_path: Path):
    chat, _ = make_chat(tmp_path)

    markup = chat._tg_quick_reply_markup()
    buttons = [button["text"] for row in markup["keyboard"] for button in row]

    assert "inline_keyboard" not in markup
    assert buttons == ["/claude", "/help", "/paths"]
    assert markup["resize_keyboard"] is True


def test_help_cli_shows_common_commands_and_points_to_cursor_topic(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/help", "codecli", replies.append, is_tg=False)

    assert replies
    text = replies[-1]
    assert "Commands that show [id] can target a session" in text
    assert "All commands support [id]" not in text
    assert "Start:  /claude /cursor /codex /opencode /bash [cwd]" in text
    assert "Send:   /1 text | /2 text | direct text | /send [id|#id] [--output result|stream] text | /send <id> -- text" in text
    assert "Mode:   /mode [id] [result|stream] — session 默认 output mode" in text
    assert "Owner:  /owner [id] | /claim [id] | /handoff [id]" in text
    assert "More:   /help cursor" in text
    assert "/cursor-plan" not in text


def test_help_cli_shows_message_gate_ttl_from_config(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["security"] = {
        "verification": {"enabled": True, "password": "secret", "ttl_seconds": 7200}
    }
    replies = []

    chat._handle_command("/help", "codecli", replies.append, is_tg=False)

    assert "Verify: /auth <password> - access lasts 2h after verification" in replies[-1]


def test_help_cursor_cli_shows_advanced_cursor_commands(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/help cursor", "codecli", replies.append, is_tg=False)

    assert replies
    text = replies[-1]
    assert "Cursor advanced commands:" in text
    assert "/cursor-plan [cwd]" in text
    assert "/cursor-models - List available Cursor models" in text


def test_help_tg_shows_common_commands_and_cursor_topic(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/help", "telegram:brain_agent", tg_reply, is_tg=True)

    assert replies
    text, kwargs = replies[-1]
    assert kwargs["parse_mode"] == "HTML"
    assert "<code>/send [id|#id] [--output result|stream] text</code> - 发送消息" in text
    assert "<code>/send &lt;id&gt; -- text</code>" in text
    assert "<code>/mode [id] [result|stream]</code> - 查看或设置 session 默认 output mode" in text
    assert "<code>/owner [id]</code> - 查看当前 owner / result-owner" in text
    assert "<code>/claim [id]</code> - 显式接管可认领会话" in text
    assert "<code>/handoff [id]</code> - 释放 owner，允许其他通道 claim" in text
    assert "未知 <code>/...</code> 会按原文发到当前会话" in text
    assert "<code>/help cursor</code> - Cursor advanced commands" in text
    assert "/cursor-plan [cwd]" not in text


def test_help_weixin_shows_compact_mobile_commands(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    def wx_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/help", "weixin:user_weixin:alice", wx_reply, is_tg=False)

    assert replies
    text, kwargs = replies[-1]
    assert kwargs == {}
    assert "微信常用命令" in text
    assert "启动: /claude [cwd] | /codex [cwd] | /cursor [cwd]" in text
    assert "发送: 直接发文本 | /1 text | /2 text | /send [id|#id] text | /send <id> -- text" in text
    assert "说明: 微信默认静默发送，只在完成/确认节点回结果" in text
    assert "更多: /help cursor" in text
    assert "Mode:" not in text
    assert "/cursor-plan [cwd]" not in text


def test_kill_command_clears_session_ownership(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._active["codecli"] = 2
    chat._set_session_owner(2, "codecli")
    chat._set_session_output_mode(2, "stream")
    replies: list[str] = []

    chat._handle_command("/kill 2", "codecli", replies.append, is_tg=False)

    assert getattr(fake_mgr, "kill_calls", []) == [2]
    assert chat._get_session_ownership(2) is None
    assert 2 not in chat._session_output_modes
    assert replies[-1] == "Session 2 killed."


def test_state_change_falls_back_when_owned_channel_is_unregistered(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    cli_replies: list[tuple[str, dict]] = []
    tg_replies: list[tuple[str, dict]] = []

    def cli_reply(text, **kwargs):
        cli_replies.append((text, kwargs))

    def tg_reply(text, **kwargs):
        tg_replies.append((text, kwargs))

    chat._register_channel("codecli", cli_reply, is_tg=False)
    chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)
    chat._set_session_owner(2, "codecli")
    chat._unregister_channel("codecli")

    chat._on_state_change(
        2,
        "running",
        "completed",
        {
            "command": "codex",
            "tool": None,
            "last_output_preview": "done",
        },
    )

    assert cli_replies == []
    assert tg_replies


def test_help_tg_shows_message_gate_ttl_from_config(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["security"] = {
        "verification": {"enabled": True, "password": "secret", "ttl_seconds": 7200}
    }
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/help", "telegram:brain_agent", tg_reply, is_tg=True)

    text, _ = replies[-1]
    assert "验证（验证一次 2 小时有效）" in text


def test_help_weixin_shows_message_gate_ttl_from_config(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["security"] = {
        "verification": {"enabled": True, "password": "secret", "ttl_seconds": 7200}
    }
    replies = []

    def wx_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/help", "weixin:user_weixin:alice", wx_reply, is_tg=False)

    text, _ = replies[-1]
    assert "验证: /auth <password>（一次有效 2 小时）" in text


def test_help_cursor_tg_shows_advanced_cursor_commands(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/help cursor", "telegram:brain_agent", tg_reply, is_tg=True)

    assert replies
    text, kwargs = replies[-1]
    assert kwargs["parse_mode"] == "HTML"
    assert "<b>Cursor Advanced</b>" in text
    assert "<code>/cursor-plan [cwd]</code>" in text
    assert "<code>/cursor-models</code>" in text


def test_help_cursor_weixin_shows_plain_advanced_commands(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    def wx_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_command("/help cursor", "weixin:user_weixin:alice", wx_reply, is_tg=False)

    assert replies
    text, kwargs = replies[-1]
    assert kwargs == {}
    assert "Cursor 高级命令" in text
    assert "/cursor-plan [cwd] - 计划模式" in text
    assert "/cursor-models - 列出可用模型" in text
    assert "返回: /help" in text


def test_worked_path_current_directory_is_saved_once(tmp_path: Path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps(
            {
                "default_channel": {"default": "codecli", "chat": "brain_agent"},
                "channels": {"codecli": "codecli", "telegram": {}},
                "cli_path": {},
                "worked_path": ["/mnt/d/agent_work/codecli", "/mnt/d/agent_work/codecli"],
            }
        ),
        encoding="utf-8",
    )

    chat = Chat(config_path=str(config_path), boot_ts="0311-1200")

    assert chat.cfg["worked_path"].count("/mnt/d/agent_work/codecli") == 1


def test_claude_accepts_saved_path_alias(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    target = work_dir / "project"
    target.mkdir(parents=True)

    chat, fake_mgr = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(target)]
    replies = []

    chat._handle_command("/claude p1", "codecli", replies.append, is_tg=False)

    started_cwds = [cwd for _, cwd, _ in fake_mgr.started_tools]
    started_cwds.extend(cwd for _, cwd, _ in fake_mgr.started_commands)
    assert started_cwds == [str(target)]


def test_cd_accepts_saved_path_alias(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    target = work_dir / "project"
    target.mkdir(parents=True)

    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(target)]
    replies = []

    chat._handle_command("/cd p1", "codecli", replies.append, is_tg=False)

    assert chat._work_dir == str(target)
    assert replies[-1] == f"Working dir -> {target}"


def test_cd_without_arguments_shows_current_directory(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat._work_dir = str(tmp_path)
    replies = []

    chat._handle_command("/cd", "codecli", replies.append, is_tg=False)

    assert replies[-1] == f"Current: {tmp_path}"


def test_paths_command_lists_aliases(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = ["/tmp/one", "/tmp/two"]
    replies = []

    chat._handle_command("/paths", "codecli", replies.append, is_tg=False)

    assert replies[-1].startswith("Worked paths:")
    assert "p1: /tmp/one" in replies[-1]
    assert "p2: /tmp/two" in replies[-1]


def test_pathadd_adds_directory_once(tmp_path: Path):
    target = tmp_path / "workspace" / "project"
    target.mkdir(parents=True)

    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = []
    replies = []

    chat._handle_command(f'/pathadd "{target}"', "codecli", replies.append, is_tg=False)
    chat._handle_command(f'/pathadd "{target}"', "codecli", replies.append, is_tg=False)

    assert chat.cfg["worked_path"] == [str(target)]
    assert replies[0] == f"Added worked path: {target}"
    assert replies[1] == f"Worked path already exists: {target}"


def test_pathadd_accepts_saved_alias(tmp_path: Path):
    target = tmp_path / "workspace" / "project"
    target.mkdir(parents=True)

    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(target)]
    replies = []

    chat._handle_command("/pathadd p1", "codecli", replies.append, is_tg=False)

    assert chat.cfg["worked_path"] == [str(target)]
    assert replies[-1] == f"Worked path already exists: {target}"


def test_pathadd_requires_argument(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/pathadd", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Usage: /pathadd <path>"


def test_pathdel_removes_alias_and_persists(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = ["/tmp/one", "/tmp/two", "/tmp/three"]
    replies = []

    chat._handle_command("/pathdel p2", "codecli", replies.append, is_tg=False)

    assert chat.cfg["worked_path"] == ["/tmp/one", "/tmp/three"]
    assert replies[-1] == "Removed worked path: /tmp/two"


def test_pathclear_clears_saved_aliases(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = ["/tmp/one", "/tmp/two"]
    replies = []

    chat._handle_command("/pathclear", "codecli", replies.append, is_tg=False)

    assert chat.cfg["worked_path"] == []
    assert replies[-1] == "Cleared 2 worked path entries."


def test_pathdel_requires_alias_format(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    chat.cfg["worked_path"] = ["/tmp/one"]
    replies = []

    chat._handle_command("/pathdel 1", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Invalid path alias: 1. Use p1, p2, ..."


def test_pathdel_requires_argument(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    replies = []

    chat._handle_command("/pathdel", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Usage: /pathdel pN"


def test_cursor_ls_reports_provider_errors(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(chat, "_run_tool_once", lambda tool, args: (5, "permission denied"))

    chat._handle_command("/cursor-ls", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "permission denied"


def test_cursor_resume_reports_parse_errors(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(chat, "_parse_cursor_resume", lambda args: (_ for _ in ()).throw(ValueError("bad resume spec")))

    chat._handle_command("/cursor-resume broken", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "bad resume spec"
    assert fake_mgr.started_commands == []


def test_cursor_worktree_reports_parse_errors(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(chat, "_parse_cursor_worktree", lambda args: (_ for _ in ()).throw(ValueError("bad worktree spec")))

    chat._handle_command("/cursor-worktree broken", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "bad worktree spec"
    assert fake_mgr.started_commands == []


def test_cursor_model_requires_model_name(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/cursor-model", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Usage: /cursor-model <model> [cwd]"
    assert fake_mgr.started_commands == []


def test_cursor_model_reports_invalid_alias_path(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/cursor-model gpt-5 p9", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Unknown path alias: p9"
    assert fake_mgr.started_commands == []


def test_start_command_reports_missing_arguments(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._handle_command("/start", "codecli", replies.append, is_tg=False)

    assert replies[-1].startswith("Usage: /start <tool|cmd...> [--cwd path]")
    assert fake_mgr.started_commands == []


def test_start_command_requires_explicit_cwd_in_tool_mode(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)

    result = chat.handle_tool_message_structured("/start codex", channel_key="tool:default")

    assert result["status"] == "error"
    assert "working directory" in result["reply_text"].lower() or "path" in result["reply_text"].lower()
    assert fake_mgr.started_commands == []


def test_start_command_rejects_missing_directory(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    chat._work_dir = str(tmp_path)
    replies = []

    chat._handle_command("/start python -V --cwd missing-dir", "codecli", replies.append, is_tg=False)

    assert replies[-1] == f"Directory not found: {tmp_path / 'missing-dir'}"
    assert fake_mgr.started_commands == []


def test_start_command_reports_startup_failures(tmp_path: Path, monkeypatch):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(fake_mgr, "start_cli", lambda command, cwd, tool=None: (_ for _ in ()).throw(RuntimeError("boom")))

    chat._handle_command("/start python -V", "codecli", replies.append, is_tg=False)

    assert replies[-1] == "Failed: boom"


def test_clis_command_returns_telegram_markup(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    calls = []

    def reply(text, **kwargs):
        calls.append((text, kwargs))

    chat._handle_command("/clis", "telegram:brain_agent", reply, is_tg=True)

    assert calls == [("选择要启动的 CLI 工具：", {"reply_markup": chat._tg_clis_reply_markup()})]


def test_clis_command_keeps_reply_markup_telegram_only_for_remote_stub(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    calls = []

    def reply(text, **kwargs):
        calls.append((text, kwargs))

    chat._handle_command("/clis", "remote:stub", reply, is_tg=False)

    assert calls == [
        ("Available CLI tools: bash, claude, codex, cursor, opencode\nUse /<tool> [path] to start.", {})
    ]


def test_start_tool_session_reports_missing_directory(tmp_path: Path):
    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    chat._start_tool_session("codex", str(tmp_path / "missing"), "codecli", replies.append, False)

    assert replies[-1] == f"Directory not found: {tmp_path / 'missing'}"
    assert fake_mgr.started_commands == []


def test_start_tool_session_reports_provider_start_errors(tmp_path: Path, monkeypatch):
    target = tmp_path / "project"
    target.mkdir()

    chat, fake_mgr = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(fake_mgr, "start_cli", lambda command, cwd, tool=None: (_ for _ in ()).throw(RuntimeError("start failed")))

    chat._start_tool_session("codex", str(target), "codecli", replies.append, False)

    assert replies[-1] == "Failed: start failed"


def test_run_tool_once_handles_timeout(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["agent", "ls"], timeout=30)

    monkeypatch.setattr("cli_orchestrator.chat_features.provider.subprocess.run", fake_run)

    assert chat._run_tool_once("cursor", ["ls"]) == (124, "Command timed out after 30s")


def test_run_tool_once_handles_os_error(tmp_path: Path, monkeypatch):
    chat, _ = make_chat(tmp_path)

    monkeypatch.setattr(
        "cli_orchestrator.chat_features.provider.subprocess.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("missing executable")),
    )

    assert chat._run_tool_once("cursor", ["ls"]) == (1, "missing executable")


def test_reply_command_output_formats_telegram_failures(tmp_path: Path):
    chat, _ = make_chat(tmp_path)
    calls = []

    def reply(text, **kwargs):
        calls.append((text, kwargs))

    chat._reply_command_output("Cursor Models", 2, "", reply, True)

    assert calls == [
        (
            "<b>Cursor Models failed (2)</b>\n<pre>(no output)</pre>",
            {"parse_mode": "HTML"},
        )
    ]
