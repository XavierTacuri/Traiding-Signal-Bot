import json
import os
import subprocess
import sys

import pytest

from ops.process_lock import LockHeldError, ProcessLock, pid_is_alive


def test_pid_is_alive_true_for_current_process():
    assert pid_is_alive(os.getpid()) is True


def test_pid_is_alive_false_for_implausible_pid():
    assert pid_is_alive(999_999_999) is False


def test_pid_is_alive_false_for_non_positive_pid():
    assert pid_is_alive(0) is False
    assert pid_is_alive(-1) is False


def test_acquire_then_release_allows_reacquire(tmp_path):
    lock = ProcessLock("worker", tmp_path)
    lock.acquire()
    assert lock.path.is_file()
    lock.release()
    assert not lock.path.exists()

    # Released lock can be acquired again without raising.
    lock.acquire()
    lock.release()


def test_acquire_raises_when_held_by_a_live_pid(tmp_path):
    # os.getpid() is the one PID this test can prove is alive without
    # depending on the current process's own identity (acquire() treats
    # "the recorded PID is mine" as an idempotent re-acquire, by design —
    # see ProcessLock.acquire()). A genuinely *different* holder therefore
    # needs a real second process.
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        lock_path = tmp_path / "worker.lock.json"
        lock_path.write_text(json.dumps({"pid": other.pid, "name": "worker"}), encoding="utf-8")

        lock = ProcessLock("worker", tmp_path)
        with pytest.raises(LockHeldError) as exc_info:
            lock.acquire()
        assert exc_info.value.pid == other.pid
    finally:
        other.kill()
        other.wait()


def test_stale_lock_from_dead_pid_is_silently_reclaimed(tmp_path):
    lock_path = tmp_path / "worker.lock.json"
    lock_path.write_text(
        '{"pid": 999999999, "name": "worker", "acquired_at_utc": "2020-01-01T00:00:00+00:00"}',
        encoding="utf-8",
    )
    lock = ProcessLock("worker", tmp_path)
    lock.acquire()  # must not raise: the recorded PID is not alive
    assert lock.path.is_file()
    lock.release()


def test_context_manager_releases_on_exception(tmp_path):
    lock = ProcessLock("worker", tmp_path)
    with pytest.raises(ValueError), lock:
        assert lock.path.is_file()
        raise ValueError("boom")
    assert not lock.path.exists()


def test_release_never_touches_a_lock_held_by_another_pid(tmp_path):
    lock_path = tmp_path / "worker.lock.json"
    lock_path.write_text('{"pid": 999999999, "name": "worker"}', encoding="utf-8")
    lock = ProcessLock("worker", tmp_path)
    lock.release()  # not ours (different recorded pid) — must be a no-op
    assert lock_path.is_file()


def test_current_holder_returns_none_for_corrupt_lock_file(tmp_path):
    lock_path = tmp_path / "worker.lock.json"
    lock_path.write_text("not json", encoding="utf-8")
    lock = ProcessLock("worker", tmp_path)
    assert lock.current_holder() is None
    lock.acquire()  # a corrupt file must be treated as no lock, not an error
    lock.release()


def test_different_names_do_not_collide(tmp_path):
    worker_lock = ProcessLock("worker", tmp_path)
    watchdog_lock = ProcessLock("watchdog", tmp_path)
    worker_lock.acquire()
    watchdog_lock.acquire()  # must not raise: independent names
    worker_lock.release()
    watchdog_lock.release()
