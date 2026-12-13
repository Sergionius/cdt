import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import filelock
import pytest
import yaml
from typer.testing import CliRunner

from cdt import agent_release, agent_release_worker
from cdt import retention as retention_module
from cdt.cli import app
from cdt.redaction import SecretRedactor
from cdt.retention import AUTO_PRUNE_KEEP_LAST, build_retention_plan, execute_retention
from cdt.runs import (
    acquire_run_lock,
    create_run,
    list_runs,
    read_json,
    release_run_lock,
    write_exit_code,
    write_json_atomic,
)
from cdt.user_settings import RUN_RETENTION, set_experimental_flag

runner = CliRunner()


class FakeProcess:
    pid = os.getpid()


def _record_worker_popen(monkeypatch):
    """Record worker Popen calls instead of launching real children."""
    spawned = []

    class QuietProcess:
        stdout = io.BytesIO(b"")

        def wait(self):
            return 0

    def fake_popen(cmd, **kwargs):
        spawned.append(list(cmd))
        return QuietProcess()

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", fake_popen)
    return spawned


def _spy_auto_prune(monkeypatch):
    calls = []

    def spy(cwd, **kwargs):
        calls.append(dict(kwargs))
        return None

    monkeypatch.setattr(retention_module, "run_auto_prune", spy)
    return calls


def _worker_argv(run_id, log_path, exit_path, status_path):
    return [
        "agent_release_worker",
        "--pipeline",
        "test",
        "--run-id",
        run_id,
        "--log",
        str(log_path),
        "--exit-file",
        str(exit_path),
        "--status-file",
        str(status_path),
    ]


def _write_config(tmp_path):
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\npipelines:\n  test:\n    steps:\n      - notify.success\n",
        encoding="utf-8",
    )


def _write_inputs_config(tmp_path):
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  test:",
                "    inputs:",
                "      version:",
                "      channel:",
                "    steps:",
                "      - notify.success",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_agent_release_start_creates_metadata_without_streaming_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return FakeProcess()

    monkeypatch.setattr(agent_release.subprocess, "Popen", fake_popen)

    result = runner.invoke(app, ["agent-release", "start", "test", "--id", "BRH-471", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["schema_version"] == 1
    assert payload["status"] == "running"
    assert payload["pipeline"] == "test"
    assert payload["run_id"]
    run_dir = tmp_path / ".cdt" / "runs" / payload["run_id"]
    assert payload["log"] == str(run_dir / "output.log")
    assert (run_dir / "pid").read_text(encoding="utf-8").strip() == str(os.getpid())
    meta = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert meta["ids"] == ["BRH-471"]
    assert meta["command"] == ["cdt", "run", "test", "--id", "BRH-471"]
    assert meta["worker_command"] == calls[-1][0]
    assert (tmp_path / ".cdt" / "runs" / "latest-test").read_text(encoding="utf-8").strip() == payload["run_id"]
    assert calls[-1][1]["stdout"] == agent_release.subprocess.DEVNULL
    assert calls[-1][1]["stderr"] == agent_release.subprocess.DEVNULL


def test_agent_release_start_failure_creates_terminal_redacted_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("START_TOKEN", "start-secret")
    _write_config(tmp_path)

    def fail_popen(*args, **kwargs):
        raise OSError("cannot spawn with start-secret")

    monkeypatch.setattr(agent_release.subprocess, "Popen", fail_popen)

    result = runner.invoke(app, ["agent-release", "start", "test", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 1
    assert payload["status"] == "failed"
    assert payload["exit_code"] == 1
    assert "cannot spawn with ***" in payload["error"]
    run_dir = tmp_path / ".cdt" / "runs" / payload["run_id"]
    assert all("start-secret" not in path.read_text(encoding="utf-8") for path in run_dir.iterdir())


def test_agent_release_status_is_compact_and_does_not_read_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cdt_dir = tmp_path / ".cdt"
    cdt_dir.mkdir()
    (cdt_dir / "agent-release-test.pid").write_text("999999\n", encoding="utf-8")
    (cdt_dir / "agent-release-test.exit").write_text("0\n", encoding="utf-8")
    (cdt_dir / "agent-release-test.log").write_text("very noisy log\n", encoding="utf-8")
    (cdt_dir / "agent-release-test.status.json").write_text(
        json.dumps(
            {
                "current_step": None,
                "completed_steps": ["flutter.pub_get"],
                "running_steps": ["ios.flutter_build_ipa"],
                "parallel_completed": [],
                "parallel_failed": [],
                "artifacts": [],
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["agent-release", "status", "test"])

    assert result.exit_code == 0
    parsed = yaml.safe_load(result.output)
    assert parsed["status"] == "success"
    assert parsed["completed_steps"] == ["flutter.pub_get"]
    assert parsed["running_steps"] == ["ios.flutter_build_ipa"]
    assert "very noisy log" not in result.output


def test_agent_release_wait_returns_final_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cdt_dir = tmp_path / ".cdt"
    cdt_dir.mkdir()
    (cdt_dir / "agent-release-test.exit").write_text("1\n", encoding="utf-8")

    result = runner.invoke(app, ["agent-release", "status", "test", "--wait", "--timeout", "1s", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["status"] == "failed"
    assert payload["exit_code"] == 1


def test_agent_release_wait_timeout_preserves_running_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cdt_dir = tmp_path / ".cdt"
    cdt_dir.mkdir()
    (cdt_dir / "agent-release-test.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

    result = runner.invoke(app, ["agent-release", "status", "test", "--wait", "--timeout", "0", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["status"] == "running"
    assert payload["wait_status"] == "timeout"


def test_agent_release_worker_writes_terminal_redacted_status_when_popen_fails(tmp_path, monkeypatch):
    log_path = tmp_path / ".cdt" / "agent-release-test.log"
    exit_path = tmp_path / ".cdt" / "agent-release-test.exit"
    status_path = tmp_path / ".cdt" / "agent-release-test.status.json"
    monkeypatch.setenv("DEMO_TOKEN", "worker-secret")
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        [
            "agent_release_worker",
            "--pipeline",
            "test",
            "--log",
            str(log_path),
            "--exit-file",
            str(exit_path),
            "--status-file",
            str(status_path),
        ],
    )

    def fail_popen(*args, **kwargs):
        raise OSError("cannot start with worker-secret")

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", fail_popen)

    assert agent_release_worker.main() == 1
    assert exit_path.read_text(encoding="utf-8") == "1\n"
    log = log_path.read_text(encoding="utf-8")
    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert "cannot start with ***" in log
    assert "worker-secret" not in log
    assert payload["status"] == "failed"
    assert "cannot start with ***" in payload["error"]
    assert "worker-secret" not in status_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("child_exit", [0, 7])
def test_agent_release_worker_marks_missing_terminal_child_status_failed(tmp_path, monkeypatch, child_exit):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEMO_TOKEN", "worker-secret")
    record = create_run(tmp_path, "test", run_id="run-1", detached=True)
    record.status.write_text(json.dumps({"status": "running"}), encoding="utf-8")
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("run-1", record.log, record.exit, record.status),
    )

    class CrashedProcess:
        stdout = io.BytesIO(b"abrupt child exit with worker-secret\n")

        def wait(self):
            return child_exit

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", lambda *args, **kwargs: CrashedProcess())

    assert agent_release_worker.main() == (1 if child_exit == 0 else child_exit)
    payload = json.loads(record.status.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    expected_error = (
        "CDT subprocess exited without writing a terminal status"
        if child_exit == 0
        else f"CDT subprocess exited with code {child_exit} before writing a terminal status"
    )
    assert payload["error"] == expected_error
    assert record.exit.read_text(encoding="utf-8") == (f"{child_exit}\n" if child_exit else "1\n")
    log = record.log.read_text(encoding="utf-8")
    assert "abrupt child exit with ***" in log
    assert "worker-secret" not in log


def test_agent_release_worker_preserves_recorded_terminal_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record = create_run(tmp_path, "test", run_id="done-run", detached=True)
    recorded = {"status": "failed", "error": "already recorded", "finished_at": "T1"}
    record.status.write_text(json.dumps(recorded), encoding="utf-8")
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("done-run", record.log, record.exit, record.status),
    )

    class QuietProcess:
        stdout = io.BytesIO(b"")

        def wait(self):
            return 0

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", lambda *args, **kwargs: QuietProcess())

    assert agent_release_worker.main() == 0
    assert json.loads(record.status.read_text(encoding="utf-8")) == recorded
    assert record.exit.read_text(encoding="utf-8") == "0\n"


def test_agent_release_worker_initializes_redactor_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []
    original_from_env = SecretRedactor.from_env

    def spy_from_env(env):
        calls.append(dict(env))
        return original_from_env(env)

    monkeypatch.setattr(agent_release_worker.SecretRedactor, "from_env", staticmethod(spy_from_env))
    log_path = tmp_path / ".cdt" / "redactor.log"
    exit_path = tmp_path / ".cdt" / "redactor.exit"
    status_path = tmp_path / ".cdt" / "redactor.status.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(json.dumps({"status": "success"}), encoding="utf-8")
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        [
            "agent_release_worker",
            "--pipeline",
            "test",
            "--log",
            str(log_path),
            "--exit-file",
            str(exit_path),
            "--status-file",
            str(status_path),
        ],
    )

    class QuietProcess:
        stdout = io.BytesIO(b"")

        def wait(self):
            return 0

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", lambda *args, **kwargs: QuietProcess())

    assert agent_release_worker.main() == 0

    assert len(calls) == 1


def test_agent_release_worker_refuses_vanished_run_record_without_launching_child(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    record_dir = tmp_path / ".cdt" / "runs" / "ghost-run"
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("ghost-run", record_dir / "output.log", record_dir / "exit-code", record_dir / "status.json"),
    )
    spawned = _record_worker_popen(monkeypatch)
    prune_calls = _spy_auto_prune(monkeypatch)

    assert agent_release_worker.main() == 1

    assert spawned == []
    assert not record_dir.exists()
    captured = capsys.readouterr()
    assert "ghost-run" in captured.err
    assert "refusing" in captured.err
    assert prune_calls == []


def test_agent_release_worker_refuses_record_owned_by_another_owner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record = create_run(tmp_path, "test", run_id="owned-run", detached=True)
    status_before = record.status.read_bytes()
    owner = acquire_run_lock(record)
    assert owner is not None
    # Fault injection: the handover gives up immediately instead of waiting.
    monkeypatch.setattr(agent_release_worker, "RUN_LOCK_HANDOVER_TIMEOUT", 0)
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("owned-run", record.log, record.exit, record.status),
    )
    spawned = _record_worker_popen(monkeypatch)
    prune_calls = _spy_auto_prune(monkeypatch)

    try:
        assert agent_release_worker.main() == 1
        # The handover failed while the real owner still held the lock.
        assert acquire_run_lock(record) is None
    finally:
        release_run_lock(owner)

    assert spawned == []
    assert record.status.read_bytes() == status_before
    assert not record.exit.exists()
    assert prune_calls == []


class _BusyProjectLock:
    def __enter__(self):
        raise filelock.Timeout("runs.lock")

    def __exit__(self, *exc_info):
        return False


def test_agent_release_worker_refuses_when_project_lock_stays_busy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record = create_run(tmp_path, "test", run_id="busy-run", detached=True)
    status_before = record.status.read_bytes()
    monkeypatch.setattr(agent_release_worker, "project_lock", lambda cwd: _BusyProjectLock())
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("busy-run", record.log, record.exit, record.status),
    )
    spawned = _record_worker_popen(monkeypatch)
    prune_calls = _spy_auto_prune(monkeypatch)

    assert agent_release_worker.main() == 1

    assert spawned == []
    assert record.status.read_bytes() == status_before
    assert not record.exit.exists()
    lock = acquire_run_lock(record)
    assert lock is not None  # the lifecycle lock stayed free for the real owner
    release_run_lock(lock)
    assert prune_calls == []


def test_agent_release_worker_legacy_mode_runs_without_lifecycle_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record = create_run(tmp_path, "test", run_id="legacy-run", detached=True)
    owner = acquire_run_lock(record)
    assert owner is not None  # a lock held elsewhere must not block legacy calls
    log_path = tmp_path / ".cdt" / "legacy.log"
    exit_path = tmp_path / ".cdt" / "legacy.exit"
    status_path = tmp_path / ".cdt" / "legacy.status.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(json.dumps({"status": "success"}), encoding="utf-8")
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        [
            "agent_release_worker",
            "--pipeline",
            "test",
            "--log",
            str(log_path),
            "--exit-file",
            str(exit_path),
            "--status-file",
            str(status_path),
        ],
    )
    spawned = _record_worker_popen(monkeypatch)
    prune_calls = _spy_auto_prune(monkeypatch)

    try:
        assert agent_release_worker.main() == 0
    finally:
        release_run_lock(owner)

    assert len(spawned) == 1
    assert exit_path.read_text(encoding="utf-8") == "0\n"
    assert json.loads(status_path.read_text(encoding="utf-8")) == {"status": "success"}
    assert prune_calls == []  # legacy mode never schedules auto-prune


def test_agent_release_worker_releases_lock_on_preparation_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEMO_TOKEN", "worker-secret")
    record = create_run(tmp_path, "test", run_id="prep-run", detached=True)

    def broken_env(cwd):
        raise OSError("env load failed with worker-secret")

    monkeypatch.setattr(agent_release_worker, "_load_project_env", broken_env)
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("prep-run", record.log, record.exit, record.status),
    )
    spawned = _record_worker_popen(monkeypatch)
    prune_calls = _spy_auto_prune(monkeypatch)

    assert agent_release_worker.main() == 1

    assert spawned == []
    payload = json.loads(record.status.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert "env load failed with ***" in payload["error"]
    assert "worker-secret" not in record.status.read_text(encoding="utf-8")
    assert record.exit.read_text(encoding="utf-8") == "1\n"
    lock = acquire_run_lock(record)
    assert lock is not None  # the acquired lock was released despite the failure
    release_run_lock(lock)
    assert prune_calls == []


def test_agent_release_worker_finalization_failure_releases_lock_and_skips_auto_prune(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEMO_TOKEN", "worker-secret")
    record = create_run(tmp_path, "test", run_id="final-run", detached=True)
    status_before = record.status.read_bytes()

    def broken_status_write(path, payload):
        raise OSError("status write failed with worker-secret")

    monkeypatch.setattr(agent_release_worker, "write_json_atomic", broken_status_write)

    class CrashedProcess:
        stdout = io.BytesIO(b"abrupt child exit\n")

        def wait(self):
            return 7

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", lambda *args, **kwargs: CrashedProcess())
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        _worker_argv("final-run", record.log, record.exit, record.status),
    )
    prune_calls = _spy_auto_prune(monkeypatch)

    assert agent_release_worker.main() == 1

    # The finalization failed, so the failed outcome must not be persisted and
    # the run must not be pruned; the diagnostics stay redacted on stderr.
    assert record.status.read_bytes() == status_before
    assert record.exit.read_text(encoding="utf-8") == "1\n"
    assert "worker-secret" not in record.log.read_text(encoding="utf-8")
    assert "status write failed with ***" in record.log.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert "worker-secret" not in captured.err
    assert "***" in captured.err
    lock = acquire_run_lock(record)
    assert lock is not None  # the lock was released despite the finalization failure
    release_run_lock(lock)
    assert prune_calls == []  # a failed finalization is never a reason to clean up


def test_agent_release_worker_owns_lifecycle_lock_until_finalized(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    record = create_run(tmp_path, "test", run_id="worker-run", detached=True)

    observed = {}
    original_release = agent_release_worker.release_run_lock

    def spy_release(lock):
        if lock is not None and "run_id" not in observed:
            lock_file = Path(lock.lock_file)
            observed["run_id"] = lock_file.parent.name
            observed["lock_file"] = lock_file
            plan = build_retention_plan(tmp_path, now=datetime.now(timezone.utc), keep_last=0)
            result = execute_retention(tmp_path, plan)
            observed["deleted"] = [item.run_id for item in result.deleted]
            observed["skipped"] = {skip.run_id: skip.reason for skip in result.skipped}
        original_release(lock)

    monkeypatch.setattr(agent_release_worker, "release_run_lock", spy_release)

    class CrashedProcess:
        stdout = io.BytesIO(b"abrupt child exit\n")

        def wait(self):
            return 7

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", lambda *args, **kwargs: CrashedProcess())
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        [
            "agent_release_worker",
            "--pipeline",
            "test",
            "--run-id",
            "worker-run",
            "--log",
            str(record.log),
            "--exit-file",
            str(record.exit),
            "--status-file",
            str(record.status),
        ],
    )

    assert agent_release_worker.main() == 7

    assert observed["run_id"] == "worker-run"
    assert observed["lock_file"] == record.lock
    assert observed["lock_file"].is_file()
    assert observed["deleted"] == []
    assert observed["skipped"] == {"worker-run": "run is active (lifecycle lock held by its owner)"}

    # The worker released the lock after writing the final exit code.
    owner = acquire_run_lock(record)
    assert owner is not None
    release_run_lock(owner)

    plan = build_retention_plan(tmp_path, now=datetime.now(timezone.utc), keep_last=0)
    outcome = execute_retention(tmp_path, plan)
    assert [item.run_id for item in outcome.deleted] == ["worker-run"]
    assert not record.root.exists()


def test_agent_release_stop_handles_missing_pid(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["agent-release", "stop", "test", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["status"] == "unknown"
    assert payload["stop_result"] == "missing_pid"


def test_agent_release_start_propagates_inputs_to_worker_and_manifest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_inputs_config(tmp_path)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append(cmd)
        return FakeProcess()

    monkeypatch.setattr(agent_release.subprocess, "Popen", fake_popen)

    result = runner.invoke(
        app,
        ["agent-release", "start", "test", "--input", "version=0.5.2", "--id", "BRH-1", "--json"],
    )
    payload = json.loads(result.output)

    assert result.exit_code == 0
    run_dir = tmp_path / ".cdt" / "runs" / payload["run_id"]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["inputs"] == {"version": "0.5.2"}
    assert manifest["command"] == ["cdt", "run", "test", "--input", "version=0.5.2", "--id", "BRH-1"]
    worker_cmd = calls[-1]
    assert worker_cmd[worker_cmd.index("--input") + 1] == "version=0.5.2"
    initial_status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert initial_status["inputs"] == {"version": "0.5.2"}


def test_agent_release_start_rejects_unknown_input(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)

    result = runner.invoke(app, ["agent-release", "start", "test", "--input", "version=0.5.2"])

    assert result.exit_code != 0
    assert "Unknown pipeline input" in result.output
    assert not (tmp_path / ".cdt" / "runs").exists()


def test_agent_release_start_requires_declared_input(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  test:",
                "    inputs:",
                "      version:",
                "        required: true",
                "    steps:",
                "      - notify.success",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["agent-release", "start", "test"])

    assert result.exit_code != 0
    assert "Missing required pipeline input" in result.output
    assert not (tmp_path / ".cdt" / "runs").exists()


def test_agent_release_worker_passes_inputs_to_cdt_run(tmp_path, monkeypatch):
    log_path = tmp_path / ".cdt" / "agent-release-test.log"
    exit_path = tmp_path / ".cdt" / "agent-release-test.exit"
    status_path = tmp_path / ".cdt" / "agent-release-test.status.json"
    captured = {}

    def fail_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        raise OSError("stop before start")

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", fail_popen)
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        [
            "agent_release_worker",
            "--pipeline",
            "test",
            "--log",
            str(log_path),
            "--exit-file",
            str(exit_path),
            "--status-file",
            str(status_path),
            "--input",
            "version=0.5.2",
            "--input",
            "channel=beta",
        ],
    )

    assert agent_release_worker.main() == 1

    cmd = captured["cmd"]
    inputs = [cmd[index + 1] for index, flag in enumerate(cmd) if flag == "--input"]
    assert inputs == ["version=0.5.2", "channel=beta"]


def test_agent_release_status_includes_inputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cdt_dir = tmp_path / ".cdt"
    cdt_dir.mkdir()
    (cdt_dir / "agent-release-test.exit").write_text("0\n", encoding="utf-8")
    (cdt_dir / "agent-release-test.status.json").write_text(
        json.dumps({"status": "success", "inputs": {"version": "0.5.2"}}),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["agent-release", "status", "test", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["inputs"] == {"version": "0.5.2"}


def test_release_status_passes_build_timings_through_and_stays_optional(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cdt_dir = tmp_path / ".cdt"
    cdt_dir.mkdir()
    (cdt_dir / "agent-release-test.exit").write_text("0\n", encoding="utf-8")
    timings = {
        "1": {
            "name": "ios.flutter_build_ipa",
            "started_at": "2026-10-03T10:00:00+00:00",
            "finished_at": "2026-10-03T10:05:00+00:00",
            "duration_seconds": 300.0,
            "outcome": "success",
        }
    }
    (cdt_dir / "agent-release-test.status.json").write_text(
        json.dumps({"status": "success", "build_timings": timings}),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["agent-release", "status", "test", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["build_timings"] == timings
    assert "ios.flutter_build_ipa" in runner.invoke(app, ["agent-release", "status", "test"]).output

    # Old status files without the field keep working: the key stays absent.
    (cdt_dir / "agent-release-test.status.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")
    legacy = json.loads(runner.invoke(app, ["agent-release", "status", "test", "--json"]).output)
    assert "build_timings" not in legacy


def test_capture_child_reuses_record_without_competing_for_supervisor_files(tmp_path, monkeypatch):

    from cdt.runs import create_run

    for module_name in ("cdt_steps", "cdt_steps.demo"):
        sys.modules.pop(module_name, None)
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "demo.py").write_text(
        "from cdt.sdk import step\n\n@step('demo.ok')\ndef ok(ctx):\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\nplugins:\n  - cdt_steps.demo\npipelines:\n  test:\n    steps:\n      - demo.ok\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    paths = create_run(tmp_path, "test", run_id="capture-child-run", detached=False, capture_output=True)
    paths.pid.write_text("supervisor-pid\n", encoding="utf-8")

    result = runner.invoke(app, ["run", "test", "--run-id", "capture-child-run", "--capture-child"])

    assert result.exit_code == 0, result.output
    assert "Run:" not in result.output
    assert paths.pid.read_text(encoding="utf-8").strip() == "supervisor-pid"
    assert not paths.exit.exists()
    status = json.loads(paths.status.read_text(encoding="utf-8"))
    assert status["status"] == "success"


def _seed_old_success(root: Path, pipeline: str, *, started: datetime) -> str:
    paths = create_run(root, pipeline, detached=True)
    manifest = read_json(paths.manifest)
    manifest["started_at"] = started.isoformat()
    write_json_atomic(paths.manifest, manifest)
    payload = read_json(paths.status)
    payload.update({"status": "success", "started_at": started.isoformat(), "finished_at": started.isoformat()})
    write_json_atomic(paths.status, payload)
    write_exit_code(paths.exit, 0)
    return paths.run_id


def test_agent_release_worker_runs_auto_prune_once_after_finalization(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    set_experimental_flag(RUN_RETENTION, True)
    record = create_run(tmp_path, "test", run_id="worker-run", detached=True)
    started = datetime.now(timezone.utc) - timedelta(days=40)
    old_ids = {_seed_old_success(tmp_path, "test", started=started) for _ in range(AUTO_PRUNE_KEEP_LAST + 3)}

    calls = []
    original = retention_module.run_auto_prune

    def spy(cwd, **kwargs):
        calls.append(dict(kwargs))
        return original(cwd, **kwargs)

    monkeypatch.setattr(retention_module, "run_auto_prune", spy)

    class CrashedProcess:
        stdout = io.BytesIO(b"abrupt child exit\n")

        def wait(self):
            return 7

    monkeypatch.setattr(agent_release_worker.subprocess, "Popen", lambda *args, **kwargs: CrashedProcess())
    monkeypatch.setattr(
        agent_release_worker.sys,
        "argv",
        [
            "agent_release_worker",
            "--pipeline",
            "test",
            "--run-id",
            "worker-run",
            "--log",
            str(record.log),
            "--exit-file",
            str(record.exit),
            "--status-file",
            str(record.status),
        ],
    )

    # The worker failed its child, yet still owns the finalization: the failed
    # outcome is unchanged and the auto-prune runs exactly once afterwards.
    assert agent_release_worker.main() == 7

    payload = json.loads(record.status.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert len(calls) == 1
    assert calls[0] == {"exclude_run_id": "worker-run"}
    runs = list_runs(tmp_path)
    assert len(runs) == AUTO_PRUNE_KEEP_LAST
    remaining_ids = {item["run_id"] for item in runs}
    assert "worker-run" in remaining_ids
    # Thirteen old records plus the worker's own run: the four oldest records
    # beyond the protected window are gone, its own record survives.
    assert len(old_ids - remaining_ids) == 4

    # The lifecycle lock was released before pruning: the record can be
    # reclaimed by a later owner.
    lock = acquire_run_lock(record)
    assert lock is not None
    release_run_lock(lock)
