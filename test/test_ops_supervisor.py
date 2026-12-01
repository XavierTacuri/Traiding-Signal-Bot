import sys
import threading
import time

import pytest

from app.monitoring.models import WorkerStatus
from ops.process_lock import LockHeldError
from ops.supervisor import (
    RestartPolicy,
    RestartTracker,
    Supervisor,
    SupervisorStateStore,
)

PYTHON = sys.executable


# ---------------------------------------------------------------------------
# RestartTracker: pure logic, no process involved (mirrors the watchdog's
# evaluate() test style — a fake clock, no real sleeping).
# ---------------------------------------------------------------------------

def test_restart_tracker_backoff_grows_and_caps():
    policy = RestartPolicy(max_restarts=10, window_seconds=600, initial_backoff_seconds=1,
                            max_backoff_seconds=8, backoff_multiplier=2)
    tracker = RestartTracker(policy)
    now = 0.0
    assert tracker.next_backoff_seconds(now) == 1
    tracker.record_restart(now)
    assert tracker.next_backoff_seconds(now) == 2
    tracker.record_restart(now)
    assert tracker.next_backoff_seconds(now) == 4
    tracker.record_restart(now)
    assert tracker.next_backoff_seconds(now) == 8
    tracker.record_restart(now)
    assert tracker.next_backoff_seconds(now) == 8  # capped


def test_restart_tracker_should_give_up_after_max_restarts():
    policy = RestartPolicy(max_restarts=3, window_seconds=600, initial_backoff_seconds=1, max_backoff_seconds=10)
    tracker = RestartTracker(policy)
    now = 0.0
    for _ in range(3):
        assert not tracker.should_give_up(now)
        tracker.record_restart(now)
    assert tracker.should_give_up(now)


def test_restart_tracker_prunes_restarts_outside_window():
    policy = RestartPolicy(max_restarts=2, window_seconds=60, initial_backoff_seconds=1, max_backoff_seconds=10)
    tracker = RestartTracker(policy)
    tracker.record_restart(0.0)
    tracker.record_restart(10.0)
    assert tracker.restarts_in_window(50.0) == 2
    # Both restarts fall outside a 60s window measured from t=100.
    assert tracker.restarts_in_window(100.0) == 0


def test_restart_policy_rejects_invalid_values():
    with pytest.raises(ValueError):
        RestartPolicy(max_restarts=-1)
    with pytest.raises(ValueError):
        RestartPolicy(initial_backoff_seconds=0)
    with pytest.raises(ValueError):
        RestartPolicy(backoff_multiplier=1)


# ---------------------------------------------------------------------------
# SupervisorStateStore: round-trips through JSON on disk.
# ---------------------------------------------------------------------------

def test_state_store_round_trips(tmp_path):
    store = SupervisorStateStore("worker", tmp_path)
    assert store.read() is None  # nothing written yet
    from datetime import UTC, datetime

    from ops.supervisor import SupervisorState
    state = SupervisorState(name="worker", status=WorkerStatus.HEALTHY, pid=1234,
                             updated_at_utc=datetime.now(UTC).isoformat(), restarts_in_window=0)
    store.write(state)
    read_back = store.read()
    assert read_back.status == WorkerStatus.HEALTHY
    assert read_back.pid == 1234


# ---------------------------------------------------------------------------
# Supervisor: exercises real (but trivial, harmless) child processes —
# section 14's "simulación de procesos cuando corresponda" — never main.py,
# never MetaTrader5, never Telegram.
# ---------------------------------------------------------------------------

def test_run_once_clean_exit_releases_lock_and_records_state(tmp_path):
    supervisor = Supervisor("worker", [PYTHON, "-c", "pass"], tmp_path)
    exit_code = supervisor.run_once()
    assert exit_code == 0
    assert not supervisor.lock.path.exists()  # released after exit
    state = supervisor.store.read()
    assert state.last_exit_code == 0


def test_run_once_raises_when_lock_already_held(tmp_path):
    # A real second process, not this test's own PID — acquire() treats its
    # own PID as an idempotent re-acquire by design (see test_process_lock's
    # equivalent case), so "another holder" must genuinely be another PID.
    import subprocess

    other = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(10)"])
    try:
        lock_path = tmp_path / "worker.lock.json"
        lock_path.write_text(f'{{"pid": {other.pid}, "name": "worker"}}', encoding="utf-8")

        supervisor = Supervisor("worker", [PYTHON, "-c", "pass"], tmp_path)
        with pytest.raises(LockHeldError):
            supervisor.run_once()
    finally:
        other.kill()
        other.wait()


def test_request_stop_terminates_a_long_running_child_without_kill(tmp_path):
    supervisor = Supervisor(
        "worker", [PYTHON, "-c", "import time; time.sleep(30)"], tmp_path,
        stop_grace_seconds=10,
    )
    result = {}

    def _runner():
        result["exit_code"] = supervisor.run_once()

    thread = threading.Thread(target=_runner)
    thread.start()
    # Give the child a moment to actually start before asking it to stop.
    for _ in range(50):
        if supervisor._process is not None and supervisor._process.pid:
            break
        time.sleep(0.05)
    supervisor.request_stop()
    thread.join(timeout=15)
    assert not thread.is_alive()
    state = supervisor.store.read()
    assert state.last_stop_reason == "OPERATOR_REQUESTED"
    assert state.status == WorkerStatus.STOPPED


def test_run_forever_gives_up_after_max_restarts_without_hanging(tmp_path):
    policy = RestartPolicy(max_restarts=2, window_seconds=600,
                            initial_backoff_seconds=0.01, max_backoff_seconds=0.02)
    supervisor = Supervisor(
        "worker", [PYTHON, "-c", "import sys; sys.exit(1)"], tmp_path, policy=policy,
    )
    exit_code = supervisor.run_forever()
    assert exit_code == 1
    state = supervisor.store.read()
    assert state.last_stop_reason == "MAX_RESTARTS_EXCEEDED"
    assert state.status == WorkerStatus.UNHEALTHY


def test_run_forever_stops_cleanly_on_operator_request(tmp_path):
    supervisor = Supervisor(
        "worker", [PYTHON, "-c", "import time; time.sleep(30)"], tmp_path, stop_grace_seconds=10,
    )
    result = {}

    def _runner():
        result["exit_code"] = supervisor.run_forever()

    thread = threading.Thread(target=_runner)
    thread.start()
    for _ in range(50):
        if supervisor._process is not None and supervisor._process.pid:
            break
        time.sleep(0.05)
    supervisor.request_stop()
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert result["exit_code"] == 0
    assert not supervisor.stop_sentinel.exists()  # cleaned up after an orderly stop


def test_run_once_spawn_failure_marks_unhealthy_and_releases_lock(tmp_path):
    supervisor = Supervisor("worker", ["definitely-not-a-real-executable-xyz.exe"], tmp_path)
    with pytest.raises(OSError):
        supervisor.run_once()
    assert not supervisor.lock.path.exists()  # released even on a failed spawn
    state = supervisor.store.read()
    assert state.status == WorkerStatus.UNHEALTHY


def test_run_forever_restarts_a_repeatedly_clean_exit_until_stopped(tmp_path):
    # Covers the "exit_code == 0, no stop requested -> keep restarting"
    # branch: a command that always exits 0 would loop forever without an
    # external stop request, so one is issued from a background thread.
    supervisor = Supervisor("worker", [PYTHON, "-c", "pass"], tmp_path)
    result = {}

    def _runner():
        result["exit_code"] = supervisor.run_forever()

    thread = threading.Thread(target=_runner)
    thread.start()
    time.sleep(0.3)  # let it restart a few times on its own
    supervisor.request_stop()
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert result["exit_code"] == 0


def test_build_parser_parses_required_and_default_arguments():
    from ops.supervisor import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["--name", "watchdog", "--state-dir", "custom_state"])
    assert args.name == "watchdog"
    assert args.state_dir == "custom_state"
    assert args.max_restarts == 5
    assert args.window_seconds == 600.0


def test_build_parser_rejects_unknown_name():
    from ops.supervisor import _build_parser

    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--name", "not-a-real-target"])


def test_command_json_overrides_the_default_command(tmp_path, monkeypatch):
    # A single JSON-array argument, not argparse nargs, specifically because
    # a value starting with '-' (like Python's own '-c') would otherwise be
    # misread as another flag — this is the regression that motivated it.
    # run_forever() itself is stubbed out: this test only checks that main()
    # builds the right command from --command-json, not the run loop again
    # (already covered elsewhere) — a real run_forever() here would need an
    # external stop request or it would restart the "pass" command forever.
    import json

    import ops.supervisor as module

    captured = {}
    original_init = module.Supervisor.__init__

    def _spy_init(self, name, command, state_dir, **kwargs):
        captured["command"] = command
        original_init(self, name, command, state_dir, **kwargs)

    monkeypatch.setattr(module.Supervisor, "__init__", _spy_init)
    monkeypatch.setattr(module.Supervisor, "run_forever", lambda self: 0)

    override = json.dumps([PYTHON, "-c", "pass"])
    exit_code = module.main(["--name", "worker", "--state-dir", str(tmp_path), "--command-json", override])
    assert captured["command"] == [PYTHON, "-c", "pass"]
    assert exit_code == 0


def test_main_cli_runs_a_patched_harmless_command_until_stopped(tmp_path, monkeypatch):
    import ops.supervisor as module

    monkeypatch.setattr(module, "_COMMANDS", {
        "worker": [PYTHON, "-c", "import time; time.sleep(30)"],
        "watchdog": [PYTHON, "-c", "pass"],
    })
    result = {}
    state_dir = tmp_path / "state"

    def _runner():
        result["exit_code"] = module.main(["--name", "worker", "--state-dir", str(state_dir)])

    thread = threading.Thread(target=_runner)
    thread.start()
    for _ in range(100):
        if (state_dir / "worker.lock.json").exists():
            break
        time.sleep(0.05)
    (state_dir / "worker.stop").touch()
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert result["exit_code"] == 0
