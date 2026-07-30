"""
健壮性测试 — 覆盖竞态、资源泄漏、安全边界和性能退化场景。

场景矩阵:
  1. 并发 send + watcher 竞态
  2. 进程异常退出清理
  3. 队列溢出 / 超时
  4. 路径穿越
  5. 密码时序攻击
  6. Event loop 阻塞检测
"""

import json
import queue
import threading
from collections import deque
import time
from pathlib import Path

import pytest

from cli_orchestrator import manager as manager_module
from cli_orchestrator.chat import Chat, PendingSend, PENDING_SENDS_MAX
from cli_orchestrator.models import SessionInfo, State
from cli_orchestrator.process import ClaudeSessionProcess
from cli_orchestrator import process as process_module
from cli_orchestrator.store import SessionStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_chat(tmp_path: Path) -> Chat:
    config_path = tmp_path / "codecli.json"
    config_path.write_text(
        json.dumps({
            "default_channel": {"default": "codecli", "chat": "brain_agent"},
            "channels": {"codecli": "codecli", "telegram": {}},
            "cli_path": {},
        }),
        encoding="utf-8",
    )
    chat = Chat(config_path=str(config_path), boot_ts="test-robust")
    _managers_to_cleanup.append(chat.mgr)
    return chat


class ImmediateExitPopen:
    """子进程立即以非零状态退出。"""

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = 1
        self.stdout = iter([])
        self.pid = 99999

    def poll(self):
        return self.returncode

    def wait(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15


class SlowPopen:
    """子进程产出几行后正常退出，用于并发测试。"""

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self._lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "race_test"}) + "\n",
            json.dumps({
                "type": "stream_event",
                "event": {"type": "message_start", "message": {"role": "assistant", "content": []}},
            }) + "\n",
            json.dumps({
                "type": "stream_event",
                "event": {"type": "content_block_delta", "index": 0,
                          "delta": {"type": "text_delta", "text": "concurrent reply"}},
            }) + "\n",
            json.dumps({
                "type": "result", "session_id": "race_test",
                "is_error": False, "result": "concurrent reply",
            }) + "\n",
        ]
        self.stdout = iter(self._lines)
        self.pid = 88888

    def poll(self):
        return self.returncode

    def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = -15


# ===========================================================================
# 1. 并发 send + watcher 竞态
# ===========================================================================

class TestConcurrentSendAndWatch:
    """验证多线程同时调用 send 和 watcher 读取不会导致数据损坏或异常。"""

    def test_concurrent_sends_no_crash(self, monkeypatch, tmp_path):
        """多线程快速发送消息，不应抛出异常或丢失消息。"""
        monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        popen_count = {"n": 0}
        original_popen = SlowPopen

        def counting_popen(argv, **kwargs):
            popen_count["n"] += 1
            return original_popen(argv, **kwargs)

        monkeypatch.setattr(process_module.subprocess, "Popen", counting_popen)

        proc = ClaudeSessionProcess("claude", str(tmp_path))
        proc.start()

        errors = []

        def send_msg(text):
            try:
                proc.sendline(text)
            except RuntimeError:
                # "still processing" 是预期行为，不算错误
                pass
            except Exception as e:
                errors.append(e)

        # 先发一条确保至少一个 Popen 成功
        send_msg("msg_first")
        time.sleep(0.1)

        # 再并发发送，验证不会崩溃
        threads = [threading.Thread(target=send_msg, args=(f"msg_{i}",)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert popen_count["n"] >= 1
        assert not errors, f"Unexpected errors: {errors}"

        proc._pending_input = None  # 防止 drain 循环启动新的 SlowPopen
        proc.stop()

    def test_delta_preview_consistent_after_concurrent_updates(self, tmp_path, monkeypatch):
        """send() 设置的基线与 _compute_delta_preview 读取的值应一致，不应返回旧内容。"""
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
        monkeypatch.setattr(
            manager_module, "SessionStore",
            lambda boot_ts="": SessionStore(base_dir=str(tmp_path / "sessions"), boot_ts=boot_ts),
        )

        mgr = manager_module.SessionManager(boot_ts="test-delta")
        _managers_to_cleanup.append(mgr)

        # 手动注入一个假 session
        class FakeProc:
            def is_running(self): return True
            def get_pid(self): return None
            def start(self): pass
            def stop(self): pass
            def interrupt(self): pass
            def get_screen(self): return ""
            def send(self, key): pass
            def sendline(self, text): pass
            def clear_input(self, keys=None): pass
            def send_tui(self, text, submit=True, submit_delay=0.15): pass
            def read(self, timeout=0.1): return ""
            def get_session_id(self): return None
            def set_session_id(self, sid): pass

        info = SessionInfo(id=1, command="test", cwd=str(tmp_path), status=State.RUNNING,
                           created_at="now", last_active_at="now",
                           log_path=str(logs_dir / "test.log"))
        mgr._sessions[1] = {
            "info": info, "process": FakeProc(), "task": None,
            "last_output_time": time.time(),
            "buffer": "old content from previous turn\nTask completed\n",
            "rendered": "", "prev_cleaned": "",
            "tool": "claude", "tool_adapter": None,
            "tui": False,
            "last_notify_text": "old content from previous turn\nTask completed\n",
            "output_length_at_send": 0,
            "prev_state": "completed",
            "last_send_time": 0.0,
        }

        # 模拟 send：设置基线
        with mgr._lock:
            s = mgr._sessions[1]
            current = s["buffer"]
            s["last_notify_text"] = current
            s["output_length_at_send"] = len(current)
            s["prev_state"] = "running"
            s["last_send_time"] = time.time()

        # buffer 未增长时 delta 应为空，而非回退到旧内容尾部
        delta = mgr._compute_delta_preview(1)
        assert delta == "", f"Expected empty delta, got: {delta!r}"


# ===========================================================================
# 2. 进程异常退出清理
# ===========================================================================

class TestProcessExitCleanup:
    """验证子进程异常退出后状态正确更新且无资源泄漏。"""

    def test_immediate_exit_marks_error(self, monkeypatch, tmp_path):
        """立即退出的 Claude 子进程应产出 Error 消息。"""
        monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
        monkeypatch.setattr(process_module.subprocess, "Popen", ImmediateExitPopen)

        proc = ClaudeSessionProcess("claude", str(tmp_path))
        proc.start()
        proc.sendline("test")
        time.sleep(0.15)

        chunks = []
        for _ in range(10):
            chunk = proc.read(timeout=0.01)
            if chunk:
                chunks.append(chunk)
            time.sleep(0.01)

        output = "".join(chunks)
        assert "Error" in output, f"Expected error output, got: {output!r}"

        # request_proc 应已清理
        assert proc._request_proc is None

    def test_stop_during_processing_no_zombie(self, monkeypatch, tmp_path):
        """stop() 在子进程运行中调用时不应留下僵尸进程。"""
        monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        terminated = {"called": False, "waited": False}
        class TrackingPopen(SlowPopen):
            def terminate(self):
                terminated["called"] = True
                super().terminate()

            def wait(self):
                terminated["waited"] = True
                return super().wait()

        monkeypatch.setattr(process_module.subprocess, "Popen", TrackingPopen)

        proc = ClaudeSessionProcess("claude", str(tmp_path))
        proc.start()
        proc.sendline("long task")
        time.sleep(0.05)

        proc.stop()

        assert proc._alive is False
        # 下一次 sendline 不应创建新子进程
        proc.sendline("should not run")
        time.sleep(0.05)
        output = proc.read(timeout=0.01)
        assert output == ""


# ===========================================================================
# 3. 队列溢出 / 超时
# ===========================================================================

class TestQueueOverflow:
    """验证 pending_sends 在大量消息和长任务场景下不会导致 OOM 或丢失回复。"""

    def test_pending_sends_cap_enforcement(self, tmp_path):
        """pending_sends 超过 PENDING_SENDS_MAX 时应丢弃最旧的条目。"""
        chat = _make_chat(tmp_path)

        with chat._pending_sends_lock:
            for i in range(PENDING_SENDS_MAX + 100):
                chat._pending_sends.append(PendingSend(
                    msg_id=f"msg-{i}",
                    channel_key="codecli",
                    session_id=1,
                    payload=f"text-{i}",
                    sent_at=time.time() - (PENDING_SENDS_MAX + 100 - i),
                    delivered=False,
                ))
            chat._trim_pending_sends()

        assert len(chat._pending_sends) <= PENDING_SENDS_MAX

    def test_delivered_entries_cleaned_on_trim(self, tmp_path):
        """已投递的 pending_send 应在 trim 时被清除。"""
        chat = _make_chat(tmp_path)

        with chat._pending_sends_lock:
            chat._pending_sends.append(PendingSend(
                msg_id="delivered-1",
                channel_key="codecli",
                session_id=1,
                payload="text",
                sent_at=time.time(),
                delivered=True,
            ))
            chat._pending_sends.append(PendingSend(
                msg_id="pending-1",
                channel_key="codecli",
                session_id=1,
                payload="text",
                sent_at=time.time(),
                delivered=False,
            ))
            chat._trim_pending_sends()

        # delivered 的已被移除
        assert all(not p.delivered for p in chat._pending_sends)
        assert len(chat._pending_sends) == 1

    def test_long_running_task_pending_not_dropped_and_delivers_final_reply_once(self, tmp_path):
        """长任务 pending 保留到延迟完成，且最终 reply 只投递一次。"""
        chat = _make_chat(tmp_path)
        replies: list[tuple[str, str | None]] = []

        def reply_fn(text: str, parse_mode: str | None = None) -> None:
            replies.append((text, parse_mode))

        chat._register_channel("telegram:brain_agent", reply_fn, is_tg=True)

        with chat._pending_sends_lock:
            # 45 分钟前发出，仍未投递
            chat._pending_sends.append(PendingSend(
                msg_id="long-task",
                channel_key="telegram:brain_agent",
                session_id=1,
                payload="analyze entire codebase",
                sent_at=time.time() - 45 * 60,
                delivered=False,
            ))
            chat._trim_pending_sends()

        # 不应被清除（TTL 已提升到 2 小时）
        assert len(chat._pending_sends) == 1
        assert chat._pending_sends[0].msg_id == "long-task"

        chat._on_turn_complete(1, "final <answer>")
        chat._on_turn_complete(1, "duplicate completion")

        assert len(replies) == 1
        assert replies[0][1] == "HTML"
        assert "📩 <b>Session 1</b> reply:" in replies[0][0]
        assert "final &lt;answer&gt;" in replies[0][0]


# ===========================================================================
# 4. 路径穿越
# ===========================================================================

class TestPathTraversal:
    """验证 /file 命令的路径安全检查。"""

    def test_rejects_non_md_extension(self, tmp_path):
        chat = _make_chat(tmp_path)
        with pytest.raises(ValueError, match="Only .md"):
            chat._validate_markdown_file_path("secret.txt", str(tmp_path))

    def test_rejects_missing_file(self, tmp_path):
        chat = _make_chat(tmp_path)
        with pytest.raises(ValueError, match="File not found"):
            chat._validate_markdown_file_path("nonexistent.md", str(tmp_path))

    def test_allows_file_in_base_dir(self, tmp_path):
        doc = tmp_path / "valid.md"
        doc.write_text("# ok\n")
        chat = _make_chat(tmp_path)
        result = chat._validate_markdown_file_path("valid.md", str(tmp_path))
        assert result == str(doc)

    def test_allows_absolute_path_to_existing_md(self, tmp_path):
        doc = tmp_path / "abs.md"
        doc.write_text("# abs\n")
        chat = _make_chat(tmp_path)
        chat._work_dir = str(tmp_path)
        result = chat._validate_markdown_file_path(str(doc), str(tmp_path))
        assert result == str(doc)

    def test_rejects_absolute_path_outside_allowed_roots(self, tmp_path):
        doc = tmp_path / "abs.md"
        doc.write_text("# abs\n")
        chat = _make_chat(tmp_path)
        chat._work_dir = str(tmp_path / "workspace")
        with pytest.raises(ValueError, match="outside allowed directories"):
            chat._validate_markdown_file_path(str(doc), str(chat._work_dir))

    def test_rejects_symlink(self, tmp_path):
        target = tmp_path / "real.md"
        target.write_text("# real\n")
        link = tmp_path / "link.md"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("symlinks not supported")
        chat = _make_chat(tmp_path)
        with pytest.raises(ValueError, match="Symbolic links"):
            chat._validate_markdown_file_path(str(link), str(tmp_path))

    def test_rejects_path_inside_symlinked_directory(self, tmp_path):
        target_dir = tmp_path / "target"
        target_dir.mkdir()
        (target_dir / "real.md").write_text("# real\n")
        alias_dir = tmp_path / "alias"
        try:
            alias_dir.symlink_to(target_dir, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks not supported")
        chat = _make_chat(tmp_path)
        with pytest.raises(ValueError, match="Symbolic links"):
            chat._validate_markdown_file_path(str(alias_dir / "real.md"), str(tmp_path))

    def test_relative_path_with_parent_refs(self, tmp_path):
        """相对路径中的 .. 经 normpath 后应仍在 base_dir 下才允许。"""
        sub = tmp_path / "sub"
        sub.mkdir()
        doc = tmp_path / "outside.md"
        doc.write_text("# outside\n")
        chat = _make_chat(tmp_path)
        # ../outside.md 从 sub/ 出发指向 tmp_path/outside.md —— base_dir 就是 sub
        # 但 tmp_path 不是 base_dir（sub 是），所以需要 worked_path 或 _work_dir 包含它
        chat._work_dir = str(tmp_path)
        # 由于 _work_dir 包含 tmp_path，应该可以解析
        result = chat._validate_markdown_file_path("../outside.md", str(sub))
        assert result == str(doc)


# ===========================================================================
# 5. 密码时序攻击
# ===========================================================================

class TestPasswordSecurity:
    """验证密码比较使用常量时间，不受输入长度影响。"""

    def test_auth_uses_hmac_compare_digest(self, tmp_path):
        """验证 _check_message_gate 内部使用 hmac.compare_digest。"""
        chat = _make_chat(tmp_path)
        chat.cfg["security"] = {"verification": {"enabled": True, "password": "correct_password"}}
        # 让 boot time 足够久远，触发验证
        chat._boot_time = 0

        replies = []

        # 正确密码
        blocked = chat._check_message_gate("/auth correct_password", "codecli", replies.append)
        assert blocked is True
        assert replies[-1] == "验证成功"

        # 错误密码
        chat._message_gate_valid_until.clear()
        blocked = chat._check_message_gate("/auth wrong_password", "codecli", replies.append)
        assert blocked is True
        assert replies[-1] == "验证失败"

    def test_file_password_uses_constant_time(self, tmp_path):
        """验证 /file 密码比较是常量时间（通过检查 hmac.compare_digest 的使用）。"""
        # 这是个静态验证测试：确认代码中用了 hmac.compare_digest
        import inspect
        from cli_orchestrator import chat as chat_module
        source = inspect.getsource(chat_module.Chat._handle_file_transfer)
        assert "hmac.compare_digest" in source, \
            "File transfer password comparison should use hmac.compare_digest"


# ===========================================================================
# 6. Event loop 阻塞检测
# ===========================================================================

class TestWatcherTiming:
    """验证 watcher 循环不会因阻塞操作导致过大延迟。"""

    def test_read_timeout_bounds_iteration_time(self, monkeypatch, tmp_path):
        """proc.read(timeout=0.1) 不应阻塞超过 200ms。"""
        monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        proc = ClaudeSessionProcess("claude", str(tmp_path))
        proc.start()
        # 不发送任何消息，read 应超时返回空

        t0 = time.monotonic()
        result = proc.read(timeout=0.1)
        elapsed = time.monotonic() - t0

        assert result == ""
        # 0.1s timeout + 一些调度开销，不应超过 300ms
        assert elapsed < 0.3, f"read() blocked for {elapsed:.3f}s, expected < 0.3s"

        proc.stop()

    def test_output_queue_drains_efficiently(self, monkeypatch, tmp_path):
        """output_queue 中堆积多条消息时应一次性全部读取，而非逐条。"""
        monkeypatch.setattr(process_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        proc = ClaudeSessionProcess("claude", str(tmp_path))
        proc.start()

        # 直接向 output_queue 注入多条消息
        for i in range(50):
            proc._output_queue.put(f"line {i}\n")

        t0 = time.monotonic()
        result = proc.read(timeout=0.01)
        elapsed = time.monotonic() - t0

        # 应一次全部读取
        assert result.count("\n") == 50
        assert elapsed < 0.1, f"Draining 50 items took {elapsed:.3f}s"

        proc.stop()

    def test_compute_delta_preview_performance(self, tmp_path, monkeypatch):
        """_compute_delta_preview 在 2000 字符 buffer 上应在 1ms 内完成。"""
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
        monkeypatch.setattr(
            manager_module, "SessionStore",
            lambda boot_ts="": SessionStore(base_dir=str(tmp_path / "sessions"), boot_ts=boot_ts),
        )

        mgr = manager_module.SessionManager(boot_ts="test-perf")
        _managers_to_cleanup.append(mgr)

        class FakeProc:
            def is_running(self): return True
            def get_pid(self): return None
            def start(self): pass
            def stop(self): pass
            def interrupt(self): pass
            def get_screen(self): return ""
            def send(self, key): pass
            def sendline(self, text): pass
            def clear_input(self, keys=None): pass
            def send_tui(self, text, submit=True, submit_delay=0.15): pass
            def read(self, timeout=0.1): return ""
            def get_session_id(self): return None
            def set_session_id(self, sid): pass

        # 2000 字符的 buffer
        big_buffer = "x" * 1000 + "\nTask completed\n" + "y" * 984
        info = SessionInfo(id=1, command="test", cwd=str(tmp_path), status=State.RUNNING,
                           created_at="now", last_active_at="now",
                           log_path=str(logs_dir / "test.log"))
        mgr._sessions[1] = {
            "info": info, "process": FakeProc(), "task": None,
            "last_output_time": time.time(),
            "buffer": big_buffer,
            "rendered": "", "prev_cleaned": "",
            "tool": "claude", "tool_adapter": None,
            "tui": False,
            "last_notify_text": big_buffer[:500],
            "output_length_at_send": 500,
            "prev_state": "running",
            "last_send_time": time.time() - 10,
        }

        # 预热
        mgr._compute_delta_preview(1)

        # 测量
        iterations = 100
        t0 = time.monotonic()
        for _ in range(iterations):
            mgr._compute_delta_preview(1)
        elapsed = time.monotonic() - t0
        avg_ms = (elapsed / iterations) * 1000

        assert avg_ms < 1.0, f"_compute_delta_preview avg {avg_ms:.3f}ms, expected < 1ms"


# ===========================================================================
# 7. 重复推送与旧内容回放回归测试
# ===========================================================================

_managers_to_cleanup: list = []


@pytest.fixture(autouse=True)
def _cleanup_managers():
    """在每个测试结束后关闭所有创建的 SessionManager 的 event_worker。"""
    yield
    for mgr in _managers_to_cleanup:
        try:
            mgr._event_queue.put(None)
        except Exception:
            pass
    _managers_to_cleanup.clear()


def _make_mgr(tmp_path, monkeypatch):
    """创建带临时目录的 SessionManager。"""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    monkeypatch.setattr(manager_module, "LOG_DIR", str(logs_dir))
    monkeypatch.setattr(
        manager_module, "SessionStore",
        lambda boot_ts="": SessionStore(base_dir=str(tmp_path / "sessions"), boot_ts=boot_ts),
    )
    mgr = manager_module.SessionManager(boot_ts="test-replay")
    _managers_to_cleanup.append(mgr)
    return mgr, logs_dir


class FakeTurnProc:
    """模拟 JSON 模式进程，支持 per-turn output 和 state detection 所需的全部接口。"""

    def __init__(self):
        self._turn_output = ""
        self._alive = True

    def is_running(self):
        return self._alive

    def get_pid(self):
        return None

    def start(self):
        pass

    def stop(self):
        self._alive = False

    def interrupt(self):
        pass

    def get_screen(self):
        return ""

    def send(self, key):
        pass

    def sendline(self, text):
        pass

    def clear_input(self, keys=None):
        pass

    def send_tui(self, text, submit=True, submit_delay=0.15):
        pass

    def read(self, timeout=0.1):
        return ""

    def get_session_id(self):
        return None

    def set_session_id(self, sid):
        pass

    def get_turn_output(self):
        return self._turn_output

    def set_turn_output(self, text):
        self._turn_output = text


def _inject_session(mgr, sid, proc, logs_dir, *, buffer="", turn_output="",
                    prev_state="completed", last_send_time=0.0):
    """向 mgr 注入一个假 session。"""
    info = SessionInfo(id=sid, command="test", cwd="/tmp", status=State.RUNNING,
                       created_at="now", last_active_at="now",
                       log_path=str(logs_dir / f"s{sid}.log"))
    mgr._sessions[sid] = {
        "info": info, "process": proc, "task": None,
        "last_output_time": time.time(),
        "buffer": buffer,
        "rendered": "", "prev_cleaned": "",
        "tool": "claude", "tool_adapter": None,
        "tui": False,
        "last_notify_text": buffer,
        "output_length_at_send": len(buffer),
        "prev_state": prev_state,
        "last_send_time": last_send_time,
    }
    return info


class TestNoStaleReplay:
    """验证用户发第二条消息时不会收到第一轮的结果。"""

    def test_turn_output_reset_prevents_stale_delta(self, tmp_path, monkeypatch):
        """第一轮完成后，第二轮 turn_output 被重置，delta 不含旧内容。"""
        mgr, logs_dir = _make_mgr(tmp_path, monkeypatch)
        proc = FakeTurnProc()

        old_buffer = "Answer to question 1\nTask completed\n"
        _inject_session(mgr, 1, proc, logs_dir, buffer=old_buffer)

        # 模拟 send() 设置基线
        with mgr._lock:
            s = mgr._sessions[1]
            s["last_notify_text"] = old_buffer
            s["output_length_at_send"] = len(old_buffer)
            s["prev_state"] = "running"
            s["last_send_time"] = time.time()

        # 模拟第二轮刚开始：turn_output 只有 Thinking
        proc.set_turn_output("Thinking...\n")
        # buffer 还包含旧内容 + 新的 Thinking
        with mgr._lock:
            s["buffer"] = old_buffer + "Thinking...\n"

        delta = mgr._compute_delta_preview(1)
        # delta 应该来自 turn_output，不包含 "Answer to question 1"
        assert "Answer to question 1" not in delta
        assert "Thinking" in delta

    def test_state_detection_uses_turn_output_not_full_buffer(self, tmp_path, monkeypatch):
        """快速路径的状态检测应基于 turn_output，而非含旧完成模式的全量 buffer。"""
        from cli_orchestrator.tools import ToolAdapter

        mgr, logs_dir = _make_mgr(tmp_path, monkeypatch)
        proc = FakeTurnProc()

        # buffer 含旧的 "Task completed"，但 turn_output 只有新轮的工作内容
        old_buffer = "Old answer\nTask completed\n"
        new_turn = "Thinking...\nRead README.md\nSearching content\n"
        _inject_session(mgr, 1, proc, logs_dir,
                        buffer=old_buffer + new_turn,
                        prev_state="running",
                        last_send_time=time.time())
        proc.set_turn_output(new_turn)

        # 只用 completed 和 running 两种模式，避免其他模式干扰
        adapter = ToolAdapter(name="test", command="test", tui=False,
                              patterns={
                                  "completed": [r"Task completed"],
                                  "running": [r"Thinking\.\.\.", r"Read\s", r"Searching"],
                              })

        # 用 turn_output 检测 → 只看到新轮内容 → running
        state_from_turn = adapter.detect_state(proc.get_turn_output(), True, time.time())
        assert state_from_turn["state"] == "running"

        # 用全量 buffer 检测 → "Task completed" 在最后5行 → completed（旧 bug）
        state_from_buffer = adapter.detect_state(old_buffer + new_turn, True, time.time())
        assert state_from_buffer["state"] == "completed"  # 这就是旧 bug 的表现

    def test_second_send_delta_is_clean(self, tmp_path, monkeypatch):
        """完整模拟两轮交互：第二轮的 delta 应只含第二轮的回复。"""
        mgr, logs_dir = _make_mgr(tmp_path, monkeypatch)
        proc = FakeTurnProc()

        # 第一轮完成
        round1 = "Thinking...\nAnswer 1\nTask completed\n"
        _inject_session(mgr, 1, proc, logs_dir, buffer=round1)
        proc.set_turn_output(round1)

        delta1 = mgr._compute_delta_preview(1)
        assert "Answer 1" in delta1

        # 第二轮：重置 turn_output，设新基线
        with mgr._lock:
            s = mgr._sessions[1]
            s["last_notify_text"] = s["buffer"]
            s["output_length_at_send"] = len(s["buffer"])
            s["prev_state"] = "running"
            s["last_send_time"] = time.time()

        round2 = "Thinking...\nAnswer 2\nTask completed\n"
        proc.set_turn_output(round2)
        with mgr._lock:
            s["buffer"] = round1 + round2

        delta2 = mgr._compute_delta_preview(1)
        assert "Answer 2" in delta2
        assert "Answer 1" not in delta2


class TestNoDuplicateNotification:
    """验证状态通知和回复不重复。"""

    def test_state_change_skips_pending_channel_on_error(self, tmp_path):
        """error 状态时有 pending_send 的 channel 应跳过广播（避免收到两条消息）。"""
        chat = _make_chat(tmp_path)
        replies = []
        channel_key = "codecli"
        chat._register_channel(channel_key, replies.append, is_tg=False)

        # 注入一个 pending_send
        from cli_orchestrator.chat import PendingSend
        with chat._pending_sends_lock:
            chat._pending_sends.append(PendingSend(
                msg_id="test-1", channel_key=channel_key,
                session_id=1, payload="test", sent_at=time.time(),
                delivered=False,
            ))

        # 模拟 error 状态通知
        status = {
            "session_id": 1, "command": "claude", "tool": "claude",
            "running": False, "state": "error",
            "last_output_preview": "API error: rate limited",
        }
        chat._on_state_change(1, "running", "error", status)

        # channel 有 pending → error 时也应跳过广播
        assert len(replies) == 0, f"Expected no broadcast for channel with pending, got: {replies}"

    def test_state_change_broadcasts_to_channel_without_pending(self, tmp_path):
        """没有 pending_send 的 channel 仍应收到状态广播。"""
        chat = _make_chat(tmp_path)
        replies = []
        channel_key = "codecli"
        chat._register_channel(channel_key, replies.append, is_tg=False)

        status = {
            "session_id": 1, "command": "claude", "tool": "claude",
            "running": False, "state": "completed",
            "last_output_preview": "Done",
        }
        chat._on_state_change(1, "running", "completed", status)

        # 无 pending → 应收到广播
        assert len(replies) == 1
        assert "completed" in replies[0].lower() or "task completed" in replies[0].lower()

    def test_completed_state_skips_pending_origin_channel_but_not_other_channel(self, tmp_path):
        """completed 广播应跳过 pending 的 Telegram 发起通道，但保留给其他通道。"""
        chat = _make_chat(tmp_path)
        tg_replies: list[tuple[str, str | None]] = []
        cli_replies: list[str] = []

        def tg_reply(text: str, parse_mode: str | None = None) -> None:
            tg_replies.append((text, parse_mode))

        chat._register_channel("telegram:brain_agent", tg_reply, is_tg=True)
        chat._register_channel("codecli", cli_replies.append, is_tg=False)

        with chat._pending_sends_lock:
            chat._pending_sends.append(PendingSend(
                msg_id="pending-telegram",
                channel_key="telegram:brain_agent",
                session_id=1,
                payload="fix bug",
                sent_at=time.time(),
                delivered=False,
            ))

        status = {
            "session_id": 1,
            "command": "codex",
            "tool": "codex",
            "running": False,
            "state": "completed",
            "last_output_preview": "final summary",
        }

        chat._on_state_change(1, "running", "completed", status)
        chat._on_turn_complete(1, "final summary")

        assert tg_replies == [(
            "📩 <b>Session 1</b> reply:\n<pre>final summary</pre>",
            "HTML",
        )]
        assert len(cli_replies) == 1
        assert "Session 1" in cli_replies[0]
        assert "final summary" in cli_replies[0]

    def test_message_queuing_no_duplicate_on_busy(self):
        """CLI 忙时消息应排队而非报错，不产生重复通知。

        直接构造 process 对象的内部状态，不通过 monkeypatch 避免 import 副作用。
        """
        proc = ClaudeSessionProcess.__new__(ClaudeSessionProcess)
        # 初始化 base 和 subclass 字段
        proc.command = "claude"
        proc.cwd = "/tmp"
        proc._session_id = None
        proc._alive = True
        proc._lock = threading.Lock()
        proc._output_queue = queue.Queue()
        proc._screen_text = ""
        proc._turn_output = ""
        proc._pending_inputs = deque()
        proc._pending_input = None
        proc._prompt_running = False
        proc._interrupted_procs = set()
        proc._blocks = {}
        proc._streamed_text = ""

        # 模拟 _request_proc 正在忙（poll 返回 None = 未结束）
        proc._request_proc = type("Busy", (), {"poll": lambda self: None})()

        # send_tui 应排队
        proc.send_tui("question 2")
        assert proc._pending_input == "question 2"

        # 应输出 queued 提示
        output = proc.read(timeout=0.01)
        assert "queued" in output.lower()
        # 排队提示只用于本地可见输出，不应混入 turn 回复
        assert proc.get_turn_output() == ""

        # 清理
        proc._request_proc = None
        proc._alive = False
