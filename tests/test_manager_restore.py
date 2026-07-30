from datetime import datetime, timedelta
from types import MethodType

import pytest

from cli_orchestrator import manager as manager_module
from cli_orchestrator.models import SessionInfo, State
from cli_orchestrator.store import SessionStore


class FakeRestoredProcess:
    def __init__(self):
        self.session_id = None

    def set_session_id(self, session_id):
        self.session_id = session_id

    def is_running(self):
        return True

    def get_screen(self):
        return ""


class FakePersistentProcess:
    def __init__(self, session_id):
        self.session_id = session_id
        self.stopped = False

    def get_session_id(self):
        return self.session_id

    def stop(self):
        self.stopped = True


class FakeFailingStopProcess:
    def __init__(self, session_id):
        self.session_id = session_id
        self.stop_calls = 0

    def get_session_id(self):
        return self.session_id

    def stop(self):
        self.stop_calls += 1
        raise RuntimeError("stop failed")


class FakeRunningProcess:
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
        return None

    def set_session_id(self, session_id):
        return None


class FailingAdapter:
    tui = False

    def send_message(self, proc, text, state_text):
        raise RuntimeError("send failed")


def test_restore_sessions_relaunches_only_non_stopped_sessions(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    old_store = SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100")
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    now = datetime.now()
    running_created_at = (now - timedelta(minutes=40)).isoformat(timespec="seconds")
    running_last_active_at = (now - timedelta(minutes=10)).isoformat(timespec="seconds")
    stopped_created_at = (now - timedelta(minutes=35)).isoformat(timespec="seconds")
    stopped_last_active_at = (now - timedelta(minutes=20)).isoformat(timespec="seconds")

    running = SessionInfo(
        id=3,
        command="claude",
        cwd=str(cwd),
        status=State.RUNNING,
        output_mode="stream",
        output_mode_explicit=True,
        created_at=running_created_at,
        last_active_at=running_last_active_at,
        last_user_input="continue",
        last_output_preview="last preview",
        external_session_id="claude_session_demo",
        log_path=str(logs_dir / "old_running.log"),
    )
    stopped = SessionInfo(
        id=4,
        command="codex",
        cwd=str(cwd),
        status=State.STOPPED,
        created_at=stopped_created_at,
        last_active_at=stopped_last_active_at,
        log_path=str(logs_dir / "old_stopped.log"),
    )
    old_store.save(running)
    old_store.save(stopped)

    mgr = manager_module.SessionManager(boot_ts="0311-1200")
    started = []

    def fake_start_cli(self, command, cwd, tool=None):
        sid = self._next_id
        self._next_id += 1
        info = SessionInfo(
            id=sid,
            command=command,
            cwd=cwd,
            status=State.STARTING,
            created_at="2026-03-11T12:00:00",
            last_active_at="2026-03-11T12:00:00",
            log_path=str(logs_dir / f"restored_{sid}.log"),
        )
        self._sessions[sid] = {
            "info": info,
            "tool": tool,
            "process": FakeRestoredProcess(),
            "task": None,
            "last_output_time": 0.0,
            "buffer": "",
            "rendered": "",
            "prev_cleaned": "",
            "tool_adapter": None,
            "tui": False,
            "last_notify_text": "",
            "output_length_at_send": 0,
            "prev_state": "idle",
            "last_send_time": 0.0,
        }
        started.append((command, cwd, tool))
        return sid

    mgr.start_cli = MethodType(fake_start_cli, mgr)

    restored = mgr.restore_sessions()

    assert restored == [1]
    assert started == [("claude", str(cwd), "claude")]
    assert mgr._sessions[1]["info"].last_user_input == "continue"
    assert mgr._sessions[1]["info"].last_output_preview == "last preview"
    assert mgr._sessions[1]["info"].external_session_id == "claude_session_demo"
    assert mgr._sessions[1]["info"].output_mode == "stream"
    assert mgr._sessions[1]["info"].output_mode_explicit is True
    assert mgr.get_session(1)["output_mode"] == "stream"
    assert mgr.get_session(1)["output_mode_explicit"] is True
    assert mgr.get_status(1)["output_mode"] == "stream"
    assert mgr._sessions[1]["process"].session_id == "claude_session_demo"
    assert not (sessions_dir / "session_0311-1100_3.json").exists()
    assert not (sessions_dir / "session_0311-1100_4.json").exists()
    assert (sessions_dir / "session_0311-1200_1.json").exists()


def test_restore_sessions_skips_broken_entry_and_continues(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()
    old_store = SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100")
    now = datetime.now()
    broken_created_at = (now - timedelta(minutes=20)).isoformat(timespec="seconds")
    broken_last_active_at = (now - timedelta(minutes=10)).isoformat(timespec="seconds")
    healthy_created_at = (now - timedelta(minutes=15)).isoformat(timespec="seconds")
    healthy_last_active_at = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    old_store.save(
        SessionInfo(
            id=3,
            command="missing-cli",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at=broken_created_at,
            last_active_at=broken_last_active_at,
            log_path=str(logs_dir / "broken.log"),
        )
    )
    old_store.save(
        SessionInfo(
            id=4,
            command="claude",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at=healthy_created_at,
            last_active_at=healthy_last_active_at,
            log_path=str(logs_dir / "healthy.log"),
        )
    )

    mgr = manager_module.SessionManager(boot_ts="0311-1200")
    started = []

    def fake_start_cli(self, command, cwd, tool=None):
        if command == "missing-cli":
            raise FileNotFoundError("missing-cli not found")
        sid = self._next_id
        self._next_id += 1
        info = SessionInfo(
            id=sid,
            command=command,
            cwd=cwd,
            status=State.STARTING,
            created_at="2026-03-11T12:00:00",
            last_active_at="2026-03-11T12:00:00",
            log_path=str(logs_dir / f"restored_{sid}.log"),
        )
        self._sessions[sid] = {
            "info": info,
            "tool": tool,
            "process": FakeRestoredProcess(),
            "task": None,
            "last_output_time": 0.0,
            "buffer": "",
            "rendered": "",
            "prev_cleaned": "",
            "tool_adapter": None,
            "tui": False,
            "last_notify_text": "",
            "output_length_at_send": 0,
            "prev_state": "idle",
            "last_send_time": 0.0,
        }
        started.append((command, cwd, tool))
        return sid

    mgr.start_cli = MethodType(fake_start_cli, mgr)

    restored = mgr.restore_sessions()

    assert restored == [1]
    assert started == [("claude", str(cwd), "claude")]
    assert (sessions_dir / "session_0311-1100_3.json").exists()
    assert not (sessions_dir / "session_0311-1100_4.json").exists()


def test_stop_preserve_state_saves_latest_external_session_id(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    mgr = manager_module.SessionManager(boot_ts="0311-1200")
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(cwd),
        status=State.RUNNING,
        output_mode="stream",
        created_at="2026-03-11T12:00:00",
        last_active_at="2026-03-11T12:05:00",
        log_path=str(logs_dir / "codex.log"),
        process_id=4321,
    )
    proc = FakePersistentProcess("thread_saved")
    mgr._sessions[1] = {
        "info": info,
        "process": proc,
        "task": None,
    }

    mgr.stop(1, preserve_state=True)

    saved = mgr.store.load(1)

    assert proc.stopped is True
    assert saved is not None
    assert saved.external_session_id == "thread_saved"
    assert saved.command == "codex"
    assert saved.output_mode == "stream"
    assert saved.process_id is None
    assert mgr._sessions[1]["info"].status == State.STOPPED
    assert mgr._sessions[1]["info"].process_id is None


def test_stop_keeps_session_state_consistent_when_process_stop_fails(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    mgr = manager_module.SessionManager(boot_ts="0311-1200")
    info = SessionInfo(
        id=1,
        command="codex",
        cwd=str(cwd),
        status=State.RUNNING,
        created_at="2026-03-11T12:00:00",
        last_active_at="2026-03-11T12:05:00",
        log_path=str(logs_dir / "codex.log"),
        process_id=1234,
    )
    proc = FakeFailingStopProcess("thread_saved")
    mgr._sessions[1] = {
        "info": info,
        "process": proc,
        "task": None,
    }
    mgr._watchers[1] = {"codecli"}
    mgr.store.save_tui_snapshot(1, "snapshot")

    with pytest.raises(RuntimeError, match="stop failed"):
        mgr.stop(1)

    saved = mgr.store.load(1)

    assert proc.stop_calls == 1
    assert saved is not None
    assert saved.status == State.RUNNING
    assert saved.process_id == 1234
    assert mgr._sessions[1]["info"].status == State.RUNNING
    assert mgr._sessions[1]["info"].process_id == 1234
    assert mgr._watchers[1] == {"codecli"}
    assert (sessions_dir / "session_0311-1200_1_tui.txt").exists()


def test_send_rolls_back_session_state_when_adapter_send_fails(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    mgr = manager_module.SessionManager(boot_ts="0311-1200")
    info = SessionInfo(
        id=1,
        command="claude",
        cwd=str(cwd),
        status=State.IDLE,
        created_at="2026-03-11T12:00:00",
        last_active_at="2026-03-11T12:05:00",
        last_user_input="previous",
        log_path=str(logs_dir / "claude.log"),
    )
    proc = FakeRunningProcess()
    mgr._sessions[1] = {
        "info": info,
        "process": proc,
        "task": None,
        "last_output_time": 100.0,
        "buffer": "existing output\n",
        "rendered": "",
        "prev_cleaned": "",
        "tool": "claude",
        "tool_adapter": FailingAdapter(),
        "tui": False,
        "last_notify_text": "existing output\n",
        "output_length_at_send": 7,
        "prev_state": "idle",
        "last_send_time": 50.0,
    }

    save_calls: list[dict] = []
    monkeypatch.setattr(mgr.store, "save", lambda session_info: save_calls.append(session_info.to_dict()))

    with pytest.raises(RuntimeError, match="send failed"):
        mgr.send(1, "new prompt")

    session = mgr._sessions[1]
    assert save_calls == []
    assert info.last_user_input == "previous"
    assert info.status == State.IDLE
    assert info.last_active_at == "2026-03-11T12:05:00"
    assert session["last_output_time"] == 100.0
    assert session["last_notify_text"] == "existing output\n"
    assert session["output_length_at_send"] == 7
    assert session["prev_state"] == "idle"
    assert session["last_send_time"] == 50.0


def test_session_manager_does_not_kill_stored_pid_on_boot(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()
    recent = datetime.now().isoformat(timespec="seconds")
    SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100").save(
        SessionInfo(
            id=9,
            command="codex",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at=recent,
            last_active_at=recent,
            log_path=str(logs_dir / "recent.log"),
            process_id=424242,
        )
    )

    kill_calls = []
    monkeypatch.setattr("os.kill", lambda pid, sig: kill_calls.append((pid, sig)))

    manager_module.SessionManager(boot_ts="0311-1200")

    assert kill_calls == []
    assert (sessions_dir / "session_0311-1100_9.json").exists()


def test_cleanup_persisted_sessions_removes_invalid_last_active_timestamp(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100").save(
        SessionInfo(
            id=10,
            command="codex",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at="2026-03-11T11:00:00",
            last_active_at="not-a-date",
            log_path=str(logs_dir / "broken.log"),
        )
    )

    manager_module.SessionManager(boot_ts="0311-1200")

    assert not (sessions_dir / "session_0311-1100_10.json").exists()


def test_cleanup_persisted_sessions_handles_timezone_aware_timestamp(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100").save(
        SessionInfo(
            id=11,
            command="codex",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at="2026-03-11T11:00:00+00:00",
            last_active_at="2026-03-11T11:00:00+00:00",
            log_path=str(logs_dir / "aware.log"),
        )
    )

    manager_module.SessionManager(boot_ts="0311-1200")

    assert not (sessions_dir / "session_0311-1100_11.json").exists()


def test_cleanup_persisted_sessions_removes_missing_last_active_timestamp(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    SessionStore(base_dir=str(sessions_dir), boot_ts="0311-1100").save(
        SessionInfo(
            id=12,
            command="codex",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at="2026-03-11T11:00:00",
            last_active_at="",
            log_path=str(logs_dir / "missing.log"),
        )
    )

    manager_module.SessionManager(boot_ts="0311-1200")

    assert not (sessions_dir / "session_0311-1100_12.json").exists()


def test_cleanup_persisted_sessions_removes_non_string_last_active_timestamp(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    bad_file = sessions_dir / "session_0311-1100_13.json"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    bad_file.write_text(
        """
{
  "id": 13,
  "command": "codex",
  "cwd": "/tmp/demo",
  "status": "running",
  "created_at": "2026-03-11T11:00:00",
  "last_active_at": 123,
  "log_path": "broken.log"
}
""".strip()
        + "\n",
        encoding="utf-8",
    )

    manager_module.SessionManager(boot_ts="0311-1200")

    assert not bad_file.exists()


def test_kill_all_keeps_failed_sessions_registered_and_persisted(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module,
        "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(sessions_dir), boot_ts=boot_ts),
    )

    cwd = tmp_path / "workspace"
    cwd.mkdir()

    mgr = manager_module.SessionManager(boot_ts="0311-1200")
    mgr._sessions[1] = {
        "info": SessionInfo(
            id=1,
            command="codex",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at="2026-03-11T12:00:00",
            last_active_at="2026-03-11T12:05:00",
            log_path=str(logs_dir / "failed.log"),
        ),
        "process": FakeFailingStopProcess("thread_failed"),
        "task": None,
    }
    mgr._sessions[2] = {
        "info": SessionInfo(
            id=2,
            command="claude",
            cwd=str(cwd),
            status=State.RUNNING,
            created_at="2026-03-11T12:00:00",
            last_active_at="2026-03-11T12:05:00",
            log_path=str(logs_dir / "ok.log"),
        ),
        "process": FakePersistentProcess("thread_ok"),
        "task": None,
    }

    mgr.kill_all()

    assert 1 in mgr._sessions
    assert 2 not in mgr._sessions
    assert (sessions_dir / "session_0311-1200_1.json").exists()
    assert not (sessions_dir / "session_0311-1200_2.json").exists()
