"""Tests for /bash command — interactive bash session (same as /claude /codex)."""

import json
from pathlib import Path

from cli_orchestrator.chat import Chat


class FakeManager:
    def __init__(self):
        self._sessions = {}
        self.started_tools = []
        self.started_commands = []
        self.sent_messages = []

    def set_notify(self, cb): pass
    def set_watch_notify(self, cb): pass
    def set_turn_complete_notify(self, cb): pass
    def set_loop(self, loop): pass
    def stop_all(self, preserve_state=False): pass

    def start_cli(self, command, cwd, tool=None):
        self.started_commands.append((command, cwd, tool))
        return 1

    def send(self, session_id, text):
        self.sent_messages.append((session_id, text))

    def get_status(self, sid):
        cwd = self.started_commands[-1][1] if self.started_commands else "."
        return {
            "session_id": sid, "command": "bash", "cwd": cwd,
            "tool": "bash", "running": True, "state": "idle",
            "subtype": None, "display_text": "ready",
            "last_user_input": "", "last_output_preview": "", "updated_at": "",
        }

    def list_sessions(self):
        return [{"id": 1, "status": "running", "tool": "bash", "command": "bash"}]

    def interrupt(self, sid): pass


def make_chat(tmp_path: Path):
    config_path = tmp_path / "codecli.json"
    config_path.write_text(json.dumps({
        "default_channel": {"default": "codecli", "chat": "brain_agent"},
        "channels": {"codecli": "codecli", "telegram": {}},
        "cli_path": {},
    }), encoding="utf-8")
    chat = Chat(config_path=str(config_path), boot_ts="test-bash")
    fake = FakeManager()
    chat.__dict__["mgr"] = fake
    chat._work_dir = str(tmp_path)
    return chat, fake


# ---------------------------------------------------------------------------
# Session 启动
# ---------------------------------------------------------------------------

def test_bash_starts_session(tmp_path):
    """/bash 启动一个 bash session。"""
    chat, fake = make_chat(tmp_path)
    replies = []
    chat._handle_message("/bash", "codecli", replies.append)

    assert len(fake.started_commands) == 1
    cmd, cwd, tool = fake.started_commands[0]
    assert tool == "bash"
    assert "bash" in cmd.lower()
    assert cwd == str(tmp_path)
    assert chat._active.get("codecli") == 1


def test_bash_with_cwd(tmp_path):
    """/bash <目录> 在指定目录启动。"""
    sub = tmp_path / "project"
    sub.mkdir()
    chat, fake = make_chat(tmp_path)
    replies = []
    chat._handle_message(f"/bash {sub}", "codecli", replies.append)

    cmd, cwd, tool = fake.started_commands[0]
    assert tool == "bash"
    assert cwd == str(sub)


def test_bash_with_path_alias(tmp_path):
    """/bash pN 用路径别名。"""
    sub = tmp_path / "aliased"
    sub.mkdir()
    chat, fake = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(sub)]
    replies = []
    chat._handle_message("/bash p1", "codecli", replies.append)

    cmd, cwd, tool = fake.started_commands[0]
    assert cwd == str(sub)


def test_bash_with_initial_command(tmp_path, monkeypatch):
    """/bash ls -la 启动后立即发送 ls -la。"""
    chat, fake = make_chat(tmp_path)
    replies = []
    # 消除 sleep 延迟
    monkeypatch.setattr("time.sleep", lambda _: None)

    chat._handle_message("/bash ls -la", "codecli", replies.append)

    # 启动了 session
    assert len(fake.started_commands) == 1
    assert fake.started_commands[0][2] == "bash"
    # 发送了初始命令
    assert len(fake.sent_messages) == 1
    assert fake.sent_messages[0] == (1, "ls -la")


def test_bash_unknown_alias_falls_back_to_inline_command(tmp_path, monkeypatch):
    """/bash pN 中别名不存在时，将输入当作初始命令而不是中断。"""
    chat, fake = make_chat(tmp_path)
    replies = []
    monkeypatch.setattr("time.sleep", lambda _: None)

    chat._handle_message("/bash p9 echo hi", "codecli", replies.append)

    assert len(fake.started_commands) == 1
    assert fake.started_commands[0][1] == str(tmp_path)
    assert fake.sent_messages == [(1, "p9 echo hi")]


def test_bash_initial_command_failure_does_not_abort_session(tmp_path, monkeypatch):
    """首条命令发送失败时，session 仍然已经成功建立。"""
    chat, fake = make_chat(tmp_path)
    replies = []
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(chat, "send_to_session", lambda sid, text, channel: (_ for _ in ()).throw(RuntimeError("busy")))

    chat._handle_message("/bash ls", "codecli", replies.append)

    assert len(fake.started_commands) == 1
    assert fake.sent_messages == []
    assert chat._active.get("codecli") == 1


def test_bash_with_cwd_and_initial_command(tmp_path, monkeypatch):
    """/bash <目录> <命令> 在指定目录启动并立即执行命令。"""
    sub = tmp_path / "myproject"
    sub.mkdir()
    chat, fake = make_chat(tmp_path)
    monkeypatch.setattr("time.sleep", lambda _: None)
    replies = []

    chat._handle_message(f"/bash {sub} conda activate base", "codecli", replies.append)

    cmd, cwd, tool = fake.started_commands[0]
    assert cwd == str(sub)
    assert fake.sent_messages[0] == (1, "conda activate base")


def test_bash_bare_command(tmp_path):
    """不加 / 也能用。"""
    chat, fake = make_chat(tmp_path)
    replies = []
    chat._handle_message("bash", "codecli", replies.append)

    assert len(fake.started_commands) == 1
    assert fake.started_commands[0][2] == "bash"


def test_bash_in_quick_tools():
    """bash 在 QUICK_TOOLS 中注册。"""
    from cli_orchestrator.command_dispatch import QUICK_TOOLS
    assert "bash" in QUICK_TOOLS


def test_bash_adapter_registered():
    """bash adapter 已注册。"""
    from cli_orchestrator.tools import get_tool_adapter
    adapter = get_tool_adapter("bash")
    assert adapter is not None
    assert adapter.name == "bash"
    assert adapter.tui is True
    assert adapter.interrupt_keys == ["ctrl+c"]


def test_bash_shows_in_list(tmp_path):
    """启动后 /l 能看到 bash session。"""
    chat, fake = make_chat(tmp_path)
    replies = []
    chat._handle_message("/bash", "codecli", replies.append)

    # 验证 session 被创建
    assert chat._active.get("codecli") == 1
    sessions = fake.list_sessions()
    assert any(s["tool"] == "bash" for s in sessions)
