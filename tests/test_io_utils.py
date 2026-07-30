import json

from cli_orchestrator.config import save_config
from cli_orchestrator.io_utils import atomic_write_text, append_text_with_rotation, tail_text_file
from cli_orchestrator.models import SessionInfo, State
from cli_orchestrator.store import SessionStore, terminate_stored_pid
from cli_orchestrator import store as store_module


def test_atomic_write_text_replaces_existing_file(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_text("old", encoding="utf-8")

    atomic_write_text(str(target), "new value", encoding="utf-8")

    assert target.read_text(encoding="utf-8") == "new value"


def test_save_config_writes_valid_json_with_trailing_newline(tmp_path):
    config_path = tmp_path / "config" / "codecli.json"

    save_config({"cli_path": {"codex": "codex"}}, str(config_path))

    raw = config_path.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert json.loads(raw) == {"cli_path": {"codex": "codex"}}


def test_session_store_load_returns_none_for_invalid_json(tmp_path):
    store = SessionStore(base_dir=str(tmp_path / "sessions"), boot_ts="0318-1000")
    broken_path = tmp_path / "sessions" / "session_0318-1000_1.json"
    broken_path.parent.mkdir(parents=True, exist_ok=True)
    broken_path.write_text("{invalid", encoding="utf-8")

    assert store.load(1) is None


def test_session_store_save_persists_json_atomically(tmp_path):
    store = SessionStore(base_dir=str(tmp_path / "sessions"), boot_ts="0318-1000")
    info = SessionInfo(
        id=7,
        command="codex",
        cwd=str(tmp_path),
        status=State.RUNNING,
        created_at="2026-03-18T10:00:00",
        last_active_at="2026-03-18T10:00:01",
        log_path=str(tmp_path / "logs" / "codex.log"),
    )

    store.save(info)

    payload = json.loads((tmp_path / "sessions" / "session_0318-1000_7.json").read_text(encoding="utf-8"))
    assert payload["command"] == "codex"
    assert payload["status"] == "running"


def test_tail_text_file_returns_only_requested_lines(tmp_path):
    path = tmp_path / "large.log"
    path.write_text("".join(f"line {i}\n" for i in range(1, 101)), encoding="utf-8")

    assert tail_text_file(str(path), 3) == "line 98\nline 99\nline 100\n"


def test_append_text_with_rotation_rotates_when_exceeding_limit(tmp_path):
    log_path = tmp_path / "session.log"

    append_text_with_rotation(str(log_path), "a" * 8, max_bytes=10, backup_count=3)
    assert log_path.read_text(encoding="utf-8") == "a" * 8

    # Next write exceeds max_bytes -> rotate current to .1
    append_text_with_rotation(str(log_path), "b" * 5, max_bytes=10, backup_count=3)

    assert log_path.read_text(encoding="utf-8") == "b" * 5
    assert (tmp_path / "session.log.1").read_text(encoding="utf-8") == "a" * 8


def test_session_store_tui_snapshot_round_trip_and_delete(tmp_path):
    store = SessionStore(base_dir=str(tmp_path / "sessions"), boot_ts="0318-1000")

    store.save_tui_snapshot(5, "screen line 1\nscreen line 2")

    assert store.load_tui_snapshot(5) == "screen line 1\nscreen line 2"

    store.delete_tui_snapshot(5)

    assert store.load_tui_snapshot(5) == ""


def test_session_store_load_all_skips_bad_files_and_delete_file_removes_snapshot(tmp_path):
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(base_dir=str(sessions_dir), boot_ts="0318-1000")
    info = SessionInfo(
        id=9,
        command="claude",
        cwd=str(tmp_path),
        status=State.IDLE,
        created_at="2026-03-18T10:00:00",
        last_active_at="2026-03-18T10:00:01",
        log_path=str(tmp_path / "logs" / "claude.log"),
    )
    store.save(info)
    store.save_tui_snapshot(9, "rendered output")
    (sessions_dir / "session_broken.json").write_text("{invalid", encoding="utf-8")

    loaded = store.load_all()

    assert len(loaded) == 1
    assert loaded[0].id == 9
    assert loaded[0]._file_path.endswith("session_0318-1000_9.json")

    store.delete_file(loaded[0]._file_path)

    assert not (sessions_dir / "session_0318-1000_9.json").exists()
    assert not (sessions_dir / "session_0318-1000_9_tui.txt").exists()


def test_terminate_stored_pid_skips_non_positive_pids(monkeypatch):
    calls: list[tuple[int, int]] = []

    def fake_kill(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr(store_module.os, "kill", fake_kill)

    terminate_stored_pid(0)
    terminate_stored_pid(-2)

    assert calls == []


def test_terminate_stored_pid_uses_sigterm_for_valid_pid(monkeypatch):
    calls: list[tuple[int, int]] = []

    def fake_kill(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr(store_module, "_read_process_cmdline", lambda pid: "codex --full-auto")
    monkeypatch.setattr(store_module.os, "kill", fake_kill)

    terminate_stored_pid(1234, expected_tokens={"codex"})

    assert calls == [(1234, store_module.signal.SIGTERM)]


def test_terminate_stored_pid_swallows_expected_os_errors(monkeypatch):
    for error in (ProcessLookupError(), PermissionError(), OSError("boom")):
        monkeypatch.setattr(store_module, "_read_process_cmdline", lambda pid: "codex --full-auto")
        monkeypatch.setattr(
            store_module.os,
            "kill",
            lambda pid, sig, exc=error: (_ for _ in ()).throw(exc),
        )

        terminate_stored_pid(5678, expected_tokens={"codex"})
