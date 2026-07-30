import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


START_SCRIPT = Path(__file__).parents[1] / "start.sh"


def _copy_start_script(tmp_path: Path) -> Path:
    script = tmp_path / "start.sh"
    script.write_text(START_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    script.chmod(0o755)
    (tmp_path / "logs").mkdir()
    return script


def _run_start_script(
    script: Path, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script)],
        cwd=script.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def _start_codecli_process(tmp_path: Path) -> subprocess.Popen[bytes]:
    (tmp_path / "main.py").write_text(
        "import time\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, "main.py"],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cmdline_path = Path("/proc") / str(process.pid) / "cmdline"
    for _ in range(50):
        if cmdline_path.exists() and b"main.py" in cmdline_path.read_bytes():
            return process
        time.sleep(0.02)
    process.kill()
    process.wait(timeout=5)
    pytest.fail("test CodeCLI process did not start")


def _process_start_time(pid: int) -> str:
    stat_line = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
    stat_fields = stat_line.rsplit(") ", 1)[1].split()
    return stat_fields[19]


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="start.sh requires Linux /proc")
def test_start_script_refuses_unverified_live_pid(tmp_path: Path):
    script = _copy_start_script(tmp_path)
    pid_file = tmp_path / "logs" / "codecli.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    result = _run_start_script(script)

    assert result.returncode != 0
    assert "Refusing to stop PID" in result.stderr
    assert "Starting CodeCLI" not in result.stdout
    assert pid_file.read_text(encoding="utf-8") == str(os.getpid())


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="start.sh requires Linux /proc")
def test_start_script_rejects_main_py_substring_from_other_process(tmp_path: Path):
    script = _copy_start_script(tmp_path)
    (tmp_path / "main.py").write_text("not executable\n", encoding="utf-8")
    process = subprocess.Popen(
        ["tail", "-f", "main.py"],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        (tmp_path / "logs" / "codecli.pid").write_text(
            str(process.pid), encoding="utf-8"
        )

        result = _run_start_script(script)

        assert result.returncode != 0
        assert "Refusing to stop PID" in result.stderr
        assert process.poll() is None
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="start.sh requires Linux /proc")
def test_start_script_rejects_reused_pid_with_wrong_start_time(tmp_path: Path):
    script = _copy_start_script(tmp_path)
    process = _start_codecli_process(tmp_path)
    try:
        pid_file = tmp_path / "logs" / "codecli.pid"
        pid_file.write_text(f"{process.pid} 0\n", encoding="utf-8")

        result = _run_start_script(script)

        assert result.returncode != 0
        assert "process identity changed during verification" in result.stderr
        assert process.poll() is None
        assert pid_file.read_text(encoding="utf-8") == f"{process.pid} 0\n"
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="start.sh requires Linux /proc")
def test_start_script_replaces_verified_codecli_process(tmp_path: Path):
    script = _copy_start_script(tmp_path)
    process = _start_codecli_process(tmp_path)
    try:
        start_time = _process_start_time(process.pid)
        (tmp_path / "logs" / "codecli.pid").write_text(
            f"{process.pid} {start_time}\n",
            encoding="utf-8",
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        for name in ("python", "tail"):
            fake_command = fake_bin / name
            fake_command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_command.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

        result = _run_start_script(script, env=env)

        assert result.returncode == 0
        assert f"Stopping previous CodeCLI (PID {process.pid})" in result.stdout
        process.wait(timeout=5)
        new_pid_data = (tmp_path / "logs" / "codecli.pid").read_text(
            encoding="utf-8"
        )
        new_pid, new_start_time = new_pid_data.split()
        assert new_pid.isdigit()
        assert new_start_time.isdigit()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
