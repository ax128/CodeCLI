"""Tests for /cat command — file viewing with line numbers, pagination, and grep."""

import json
from pathlib import Path

from cli_orchestrator.chat import Chat


class FakeManager:
    def __init__(self):
        self._sessions = {}

    def set_notify(self, cb): pass
    def set_watch_notify(self, cb): pass
    def set_turn_complete_notify(self, cb): pass
    def set_loop(self, loop): pass
    def stop_all(self, preserve_state=False): pass


def make_chat(tmp_path: Path) -> Chat:
    config_path = tmp_path / "codecli.json"
    config_path.write_text(json.dumps({
        "default_channel": {"default": "codecli", "chat": "brain_agent"},
        "channels": {"codecli": "codecli", "telegram": {}},
        "cli_path": {},
    }), encoding="utf-8")
    chat = Chat(config_path=str(config_path), boot_ts="test-cat")
    chat.__dict__["mgr"] = FakeManager()
    chat._work_dir = str(tmp_path)
    return chat


# ---------------------------------------------------------------------------
# 基本功能
# ---------------------------------------------------------------------------

def test_cat_small_file_shows_with_line_numbers(tmp_path):
    doc = tmp_path / "hello.py"
    doc.write_text("print('hello')\nprint('world')\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat hello.py", "codecli", replies.append)

    assert len(replies) == 1
    assert "hello.py" in replies[0]
    assert "1│ print('hello')" in replies[0]
    assert "2│ print('world')" in replies[0]


def test_cat_absolute_path(tmp_path):
    doc = tmp_path / "abs.txt"
    doc.write_text("line1\nline2\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message(f"/cat {doc}", "codecli", replies.append)

    assert "1│ line1" in replies[0]


def test_cat_path_alias(tmp_path):
    sub = tmp_path / "project"
    sub.mkdir()
    (sub / "main.py").write_text("import os\n")
    chat = make_chat(tmp_path)
    chat.cfg["worked_path"] = [str(sub)]
    replies = []

    chat._handle_message("/cat p1/main.py", "codecli", replies.append)

    assert "1│ import os" in replies[0]


def test_cat_nonexistent_file(tmp_path):
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat nonexistent.py", "codecli", replies.append)

    assert "不存在" in replies[0]


def test_cat_directory_rejected(tmp_path):
    (tmp_path / "subdir").mkdir()
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat subdir", "codecli", replies.append)

    assert "不是文件" in replies[0]


def test_cat_no_args_shows_usage(tmp_path):
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat", "codecli", replies.append)

    assert "用法" in replies[0]


def test_cat_symlink_rejected(tmp_path):
    target = tmp_path / "real.txt"
    target.write_text("secret\n")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except OSError:
        import pytest
        pytest.skip("symlinks not supported")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message(f"/cat {link}", "codecli", replies.append)

    assert "符号链接" in replies[0]


def test_cat_rejects_binary_files(tmp_path):
    doc = tmp_path / "binary.bin"
    doc.write_bytes(b"abc\x00def")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat binary.bin", "codecli", replies.append)

    assert "二进制" in replies[0]


# ---------------------------------------------------------------------------
# 大文件 → 提示
# ---------------------------------------------------------------------------

def test_cat_large_file_prompts_user(tmp_path):
    doc = tmp_path / "big.py"
    doc.write_text("\n".join(f"line {i}" for i in range(200)) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)

    assert "200 行" in replies[0]
    assert "100 行限制" in replies[0]
    assert "y" in replies[0]
    assert "from" in replies[0]
    assert "grep" in replies[0]
    # 应有 pending 状态
    assert "codecli" in chat._pending_cat


# ---------------------------------------------------------------------------
# 确认交互
# ---------------------------------------------------------------------------

def test_cat_confirm_y_shows_all(tmp_path):
    doc = tmp_path / "big.py"
    lines = [f"line {i}" for i in range(150)]
    doc.write_text("\n".join(lines) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    # 第一次触发提示
    chat._handle_message("/cat big.py", "codecli", replies.append)
    assert "codecli" in chat._pending_cat
    replies.clear()

    # 用户回复 y
    chat._handle_message("y", "codecli", replies.append)
    assert "codecli" not in chat._pending_cat
    assert "1│ line 0" in replies[0]
    assert "150│ line 149" in replies[0]


def test_cat_confirm_uses_original_resolved_path_after_cd(tmp_path):
    original = tmp_path / "alpha"
    original.mkdir()
    other = tmp_path / "beta"
    other.mkdir()
    (original / "big.py").write_text("\n".join(f"alpha {i}" for i in range(150)) + "\n")
    (other / "big.py").write_text("\n".join(f"beta {i}" for i in range(150)) + "\n")
    chat = make_chat(tmp_path)
    chat._work_dir = str(original)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)
    assert chat._pending_cat["codecli"]["path"] == str(original / "big.py")

    replies.clear()
    chat._handle_message(f"/cd {other}", "codecli", replies.append)
    assert f"Working dir -> {other}" in replies[0]

    replies.clear()
    chat._handle_message("y", "codecli", replies.append)
    assert "alpha 0" in replies[0]
    assert "beta 0" not in replies[0]


def test_cat_confirm_from(tmp_path):
    doc = tmp_path / "big.py"
    lines = [f"line {i}" for i in range(200)]
    doc.write_text("\n".join(lines) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)
    replies.clear()

    # from 50
    chat._handle_message("from 50", "codecli", replies.append)
    assert "codecli" not in chat._pending_cat
    assert "50│ line 49" in replies[0]  # 第 50 行 = lines[49]
    assert "149│ line 148" in replies[0]  # 50+100-1=149
    assert "还有" in replies[0]


def test_cat_confirm_invalid_from_keeps_pending(tmp_path):
    doc = tmp_path / "big.py"
    doc.write_text("\n".join(f"line {i}" for i in range(200)) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)
    replies.clear()

    chat._handle_message("from nope", "codecli", replies.append)

    assert replies[-1] == "用法: from <行号>"
    assert "codecli" in chat._pending_cat


def test_cat_confirm_grep(tmp_path):
    doc = tmp_path / "big.py"
    lines = [f"line {i}" for i in range(200)]
    lines[100] = "SPECIAL_MARKER here"
    doc.write_text("\n".join(lines) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)
    replies.clear()

    chat._handle_message("grep SPECIAL_MARKER", "codecli", replies.append)
    assert "codecli" not in chat._pending_cat
    assert "SPECIAL_MARKER" in replies[0]
    assert "1 匹配" in replies[0]


def test_cat_confirm_n_cancels(tmp_path):
    doc = tmp_path / "big.py"
    doc.write_text("\n".join(f"line {i}" for i in range(200)) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)
    replies.clear()

    chat._handle_message("n", "codecli", replies.append)
    assert "取消" in replies[0]
    assert "codecli" not in chat._pending_cat


def test_cat_pending_does_not_block_commands(tmp_path):
    """pending cat 状态下，不匹配的输入（如 /pwd）应正常路由。"""
    doc = tmp_path / "big.py"
    doc.write_text("\n".join(f"line {i}" for i in range(200)) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py", "codecli", replies.append)
    replies.clear()

    chat._handle_message("/pwd", "codecli", replies.append)
    assert str(tmp_path) in replies[0]
    # pending 仍在
    assert "codecli" in chat._pending_cat


# ---------------------------------------------------------------------------
# 直接子命令（不经过 pending）
# ---------------------------------------------------------------------------

def test_cat_from_directly(tmp_path):
    doc = tmp_path / "big.py"
    doc.write_text("\n".join(f"line {i}" for i in range(200)) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat big.py from 190", "codecli", replies.append)

    assert "190│ line 189" in replies[0]
    assert "200│ line 199" in replies[0]
    # 不应产生 pending
    assert "codecli" not in chat._pending_cat


def test_cat_grep_directly(tmp_path):
    doc = tmp_path / "code.py"
    lines = ["def hello():", "    pass", "def world():", "    return 42"]
    doc.write_text("\n".join(lines) + "\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat code.py grep def", "codecli", replies.append)

    assert "2 匹配" in replies[0]
    assert "def hello" in replies[0]
    assert "def world" in replies[0]


def test_cat_grep_no_match(tmp_path):
    doc = tmp_path / "simple.txt"
    doc.write_text("hello\nworld\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat simple.txt grep nonexistent", "codecli", replies.append)

    assert "未" in replies[0] and "找到" in replies[0]


def test_cat_from_exceeds_total(tmp_path):
    doc = tmp_path / "small.txt"
    doc.write_text("a\nb\nc\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat small.txt from 999", "codecli", replies.append)

    assert "超出" in replies[0]


def test_cat_rejects_non_numeric_from_argument(tmp_path):
    doc = tmp_path / "small.txt"
    doc.write_text("a\nb\nc\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("/cat small.txt from nope", "codecli", replies.append)

    assert replies[-1] == "from 参数必须是数字: nope"


def test_cat_rejects_file_over_size_limit(tmp_path, monkeypatch):
    doc = tmp_path / "big.txt"
    doc.write_text("small\n", encoding="utf-8")
    chat = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr("cli_orchestrator.chat_features.files.os.path.getsize", lambda path: 2 * 1024 * 1024 + 1)

    chat._handle_message("/cat big.txt", "codecli", replies.append)

    assert "文件过大" in replies[-1]


def test_cat_reports_getsize_failure(tmp_path, monkeypatch):
    doc = tmp_path / "demo.txt"
    doc.write_text("hello\n", encoding="utf-8")
    chat = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(
        "cli_orchestrator.chat_features.files.os.path.getsize",
        lambda path: (_ for _ in ()).throw(OSError("stat failed")),
    )

    chat._handle_message("/cat demo.txt", "codecli", replies.append)

    assert replies[-1] == "无法读取: stat failed"


def test_cat_reports_permission_error_when_reading(tmp_path, monkeypatch):
    doc = tmp_path / "secret.txt"
    doc.write_text("top secret\n", encoding="utf-8")
    chat = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(
        "builtins.open",
        lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("denied")),
    )

    chat._handle_message("/cat secret.txt", "codecli", replies.append)

    assert replies[-1] == f"无权限读取: {doc}"


def test_cat_reports_oserror_when_reading(tmp_path, monkeypatch):
    doc = tmp_path / "broken.txt"
    doc.write_text("broken\n", encoding="utf-8")
    chat = make_chat(tmp_path)
    replies = []

    monkeypatch.setattr(
        "builtins.open",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("io broken")),
    )

    chat._handle_message("/cat broken.txt", "codecli", replies.append)

    assert replies[-1] == "读取失败: io broken"


def test_cat_grep_segments_insert_ellipsis_between_distant_matches(tmp_path):
    chat = make_chat(tmp_path)
    all_lines = [f"line {i}" for i in range(250)]

    rendered = chat._format_grep_segments(all_lines, [0, 200], len(all_lines))

    assert "···" in rendered
    assert "1 > line 0" in rendered
    assert "201 > line 200" in rendered


# ---------------------------------------------------------------------------
# 裸词命令
# ---------------------------------------------------------------------------

def test_cat_bare_command(tmp_path):
    doc = tmp_path / "test.txt"
    doc.write_text("content\n")
    chat = make_chat(tmp_path)
    replies = []

    chat._handle_message("cat test.txt", "codecli", replies.append)

    assert "1│ content" in replies[0]


# ---------------------------------------------------------------------------
# Telegram HTML
# ---------------------------------------------------------------------------

def test_cat_telegram_uses_pre(tmp_path):
    doc = tmp_path / "test.txt"
    doc.write_text("line1\nline2\n")
    chat = make_chat(tmp_path)
    replies = []

    def tg_reply(text, **kwargs):
        replies.append((text, kwargs))

    chat._handle_message("/cat test.txt", "codecli", tg_reply, is_tg=True)

    text, kwargs = replies[0]
    assert kwargs.get("parse_mode") == "HTML"
    assert "<pre>" in text
