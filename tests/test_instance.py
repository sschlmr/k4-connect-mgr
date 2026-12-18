"""One `k4cm-server run` per data directory."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from k4cm.server.instance import AlreadyRunning, InstanceLock
from k4cm.server.main import app


def test_a_second_lock_on_the_same_directory_is_refused(tmp_path):
    first = InstanceLock(tmp_path).acquire()
    try:
        with pytest.raises(AlreadyRunning):
            InstanceLock(tmp_path).acquire()
    finally:
        first.release()


def test_the_lock_is_free_again_once_released(tmp_path):
    InstanceLock(tmp_path).acquire().release()
    InstanceLock(tmp_path).acquire().release()


def test_a_leftover_lock_file_does_not_block_a_start(tmp_path):
    """A crash leaves the file behind but not the OS lock."""
    (tmp_path / "k4cm-server.lock").write_text("99999\n")
    InstanceLock(tmp_path).acquire().release()


def test_run_refuses_while_another_server_holds_the_directory(tmp_path):
    held = InstanceLock(tmp_path).acquire()
    try:
        result = CliRunner().invoke(app, ["run", "--data-dir", str(tmp_path)])
    finally:
        held.release()
    assert result.exit_code == 3
    assert "already running" in result.output
    log = (tmp_path / "logs" / "k4cm-server.log").read_text(encoding="utf-8")
    assert "cannot start: another k4cm-server is already running" in log
    # Stopped before touching anything else: no config or database was created.
    assert not (tmp_path / "server.toml").exists()
    assert not list(tmp_path.glob("*.db"))


def test_a_second_server_process_is_refused_while_the_first_runs(tmp_path):
    """End to end, in real processes: the lock must stay held for the life of
    `run`, not just at the moment it is taken."""
    import socket
    import subprocess
    import sys
    import time

    import httpx

    def k4cm_server(*args):
        return [sys.executable, "-c", "from k4cm.server.main import app; app()", *args]

    data = str(tmp_path / "site")
    subprocess.run(
        k4cm_server("init", "--data-dir", data, "--hostname", "localhost", "--admin", "ADMIN"),
        check=True, capture_output=True, timeout=60,
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    run = ["run", "--data-dir", data, "--host", "127.0.0.1", "--port", str(port), "--no-tls"]
    first = subprocess.Popen(k4cm_server(*run), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert first.poll() is None, "the first server exited"
            assert time.monotonic() < deadline, "the first server never answered"
            time.sleep(0.2)

        second = subprocess.run(k4cm_server(*run), capture_output=True, text=True, timeout=60, check=False)
        assert second.returncode == 3, second.stderr
        assert "already running" in second.stderr
        assert first.poll() is None, "the first server must be unaffected"
    finally:
        first.terminate()
        first.wait(timeout=15)
