"""Tests for the foreground capture supervisor (cdt.foreground_run)."""

import io
import json
import os
import signal
import stat
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

import cdt.capture_run as capture_module
from cdt import retention as retention_module
from cdt import runs as runs_module
from cdt.cli import app
from cdt.foreground_run import (
    ForegroundCaptureError,
    ForegroundCaptureResult,
    _CaptureSink,
    build_child_command,
    run_captured_child,
)
from cdt.pipeline.registry import _clear_steps_for_tests
from cdt.redaction import SecretRedactor
from cdt.retention import (
    AUTO_PRUNE_KEEP_LAST,
    build_retention_plan,
    execute_retention,
)
from cdt.runs import (
    acquire_run_lock,
    create_run,
    list_runs,
    read_json,
    release_run_lock,
    run_paths,
    write_exit_code,
    write_json_atomic,
)
from cdt.user_settings import RUN_RETENTION, set_experimental_flag
from tests.conftest import FIXED_NOW

_SECRET = "capture-pipeline-secret"
_TOKEN_ENV = "CAPTURE_TOKEN"


def teardown_function():
    # Keep the shared cdt_steps package namespace clean for other test modules.
    sys.modules.pop("cdt_steps.timed", None)
    sys.modules.pop("cdt_steps", None)


def _child_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env[_TOKEN_ENV] = _SECRET
    env.update(extra)
    return env


def _redactor() -> SecretRedactor:
    return SecretRedactor.from_env(_child_env())


def _child_argv(script: str) -> list[str]:
    return [sys.executable, "-u", "-c", textwrap.dedent(script)]


def _log_path(tmp_path: Path) -> Path:
    return tmp_path / "run" / "output.log"


def _run(argv, tmp_path, *, terminal=None, env=None, **overrides) -> ForegroundCaptureResult:
    return run_captured_child(
        argv,
        cwd=tmp_path,
        env=env if env is not None else _child_env(),
        log_path=_log_path(tmp_path),
        redactor=_redactor(),
        terminal=terminal,
        **overrides,
    )


def test_build_child_command_uses_unbuffered_current_python():
    command = build_child_command(["run", "demo", "--input", "key=value"])

    assert command[:4] == [sys.executable, "-u", "-m", "cdt"]
    assert command[4:] == ["run", "demo", "--input", "key=value"]


def test_capture_rejects_unsupported_platform_before_spawn(tmp_path, monkeypatch):
    marker = tmp_path / "child-marker"
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(ForegroundCaptureError, match="POSIX"):
        _run(_child_argv(f"open({str(marker)!r}, 'w').close()"), tmp_path)

    assert not marker.exists()


def test_capture_merges_stdout_stderr_and_shows_only_redacted_text(tmp_path):
    terminal = io.StringIO()
    script = """
        import os, sys
        print("out keeps " + os.environ["CAPTURE_TOKEN"])
        sys.stderr.write("err keeps " + os.environ["CAPTURE_TOKEN"] + "\\n")
        """
    result = _run(_child_argv(script), tmp_path, terminal=terminal)

    assert result.exit_code == 0
    assert result.capture_ok
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    for captured in (saved, terminal.getvalue()):
        assert "out keeps ***" in captured
        assert "err keeps ***" in captured
        assert _SECRET not in captured


def test_capture_runs_child_without_stdin(tmp_path):
    script = """
        import sys
        data = sys.stdin.read()
        print("stdin:" + data + ":end")
        """
    result = _run(_child_argv(script), tmp_path)

    assert result.exit_code == 0
    assert result.capture_ok
    assert "stdin::end" in _log_path(tmp_path).read_text(encoding="utf-8")


def test_capture_with_tiny_chunks_keeps_utf8_and_redacts_split_secret(tmp_path):
    terminal = io.StringIO()
    script = """
        import os
        print("юникод ✓ split:" + os.environ["CAPTURE_TOKEN"] + ":done")
        """
    result = _run(_child_argv(script), tmp_path, terminal=terminal, chunk_size=2)

    assert result.exit_code == 0
    assert result.capture_ok
    for captured in (_log_path(tmp_path).read_text(encoding="utf-8"), terminal.getvalue()):
        assert "юникод ✓ split:***:done" in captured
        assert _SECRET not in captured


def test_capture_flushes_pending_line_at_eof(tmp_path):
    script = """
        import os, sys
        sys.stdout.write("tail without newline " + os.environ["CAPTURE_TOKEN"])
        """
    result = _run(_child_argv(script), tmp_path)

    assert result.exit_code == 0
    assert result.capture_ok
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    assert "tail without newline ***" in saved
    assert _SECRET not in saved


def test_capture_fails_closed_on_oversized_line(tmp_path):
    script = """
        import os, sys
        sys.stdout.write("x" * (2 * 1024 * 1024) + os.environ["CAPTURE_TOKEN"] + "\\n")
        print("visible-after-oversize")
        """
    result = _run(_child_argv(script), tmp_path)

    assert result.exit_code == 0
    assert result.capture_ok
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    assert "CDT redacted oversized output line" in saved
    assert "visible-after-oversize" in saved
    assert _SECRET not in saved
    assert "x" * 4096 not in saved


def test_capture_reports_nonzero_child_exit_code(tmp_path):
    script = """
        import os
        print("before exit " + os.environ["CAPTURE_TOKEN"])
        raise SystemExit(3)
        """
    result = _run(_child_argv(script), tmp_path)

    assert result.exit_code == 3
    assert result.capture_ok
    assert "before exit ***" in _log_path(tmp_path).read_text(encoding="utf-8")


def test_capture_log_has_owner_only_permissions(tmp_path):
    _run(_child_argv("print('permissions')"), tmp_path)

    mode = stat.S_IMODE(_log_path(tmp_path).stat().st_mode)
    assert mode == 0o600


def test_capture_log_open_failure_aborts_before_child_runs(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    marker = tmp_path / "child-marker"

    with pytest.raises(ForegroundCaptureError, match="capture log"):
        run_captured_child(
            _child_argv(f"open({str(marker)!r}, 'w').close()"),
            cwd=tmp_path,
            env=_child_env(),
            log_path=blocker / "output.log",
            redactor=_redactor(),
        )

    assert not marker.exists()


def test_capture_survives_terminal_broken_pipe_and_keeps_redacted_log(tmp_path):
    class BrokenTerminal:
        def write(self, text: str) -> int:
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self) -> None:
            return None

    script = """
        import os
        print("kept for log " + os.environ["CAPTURE_TOKEN"])
        """
    result = _run(_child_argv(script), tmp_path, terminal=BrokenTerminal())

    assert result.exit_code == 0
    assert not result.capture_ok
    assert any("terminal" in error for error in result.capture_errors)
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    assert "kept for log ***" in saved
    assert _SECRET not in saved


def test_capture_sink_disables_only_failing_log_destination():
    class FlakyLog(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def write(self, text: str) -> int:
            self.calls += 1
            if self.calls > 1:
                raise OSError(28, "No space left on device")
            return super().write(text)

    log = FlakyLog()
    terminal = io.StringIO()
    sink = _CaptureSink(log, terminal)

    sink.emit("first ***\n")
    sink.emit("second ***\n")
    sink.emit("third ***\n", final=True)

    assert "first ***" in log.getvalue()
    assert "second" not in log.getvalue()
    assert terminal.getvalue() == "first ***\nsecond ***\nthird ***\n"
    assert not sink.ok
    assert any("capture log" in error for error in sink.errors)


_CHILD_INTERRUPT_SCRIPT = """
    import os, signal, sys, time
    def cleanup(signum, frame):
        print("cleanup-started", flush=True)
        time.sleep(0.2)
        print("cleanup-done", flush=True)
        raise SystemExit(130)
    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)
    with open(os.environ["CHILD_READY_FILE"], "w") as handle:
        handle.write("ready")
    print("child-ready", flush=True)
    while True:
        time.sleep(0.05)
    """


def _signal_after_ready(ready_file: Path, signal_number: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not ready_file.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    os.kill(os.getpid(), signal_number)


@pytest.mark.parametrize("signal_number", [signal.SIGINT, signal.SIGTERM], ids=["sigint", "sigterm"])
def test_capture_cancellation_lets_child_clean_up_then_exits(tmp_path, signal_number):
    ready_file = tmp_path / "child-ready"
    terminal = io.StringIO()
    sender = threading.Thread(target=_signal_after_ready, args=(ready_file, signal_number), daemon=True)
    sender.start()
    started = time.monotonic()
    try:
        result = _run(
            _child_argv(_CHILD_INTERRUPT_SCRIPT),
            tmp_path,
            terminal=terminal,
            env=_child_env(CHILD_READY_FILE=str(ready_file)),
            interrupt_grace=2.0,
            eof_grace=2.0,
        )
    finally:
        sender.join(timeout=25)
    elapsed = time.monotonic() - started

    assert result.interrupted
    assert result.exit_code == 130
    assert result.capture_ok
    assert elapsed < 30
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    for marker in ("child-ready", "cleanup-started", "cleanup-done"):
        assert marker in saved
        assert marker in terminal.getvalue()


def test_capture_escalates_to_kill_when_child_ignores_signals(tmp_path):
    terminal = io.StringIO()
    script = """
        import os, signal, time
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open(os.environ["CHILD_READY_FILE"], "w") as handle:
            handle.write("ready")
        print("still-alive", flush=True)
        while True:
            time.sleep(0.05)
        """
    ready_file = tmp_path / "child-ready"
    sender = threading.Thread(
        target=_signal_after_ready,
        args=(ready_file, signal.SIGINT),
        daemon=True,
    )
    sender.start()
    started = time.monotonic()
    try:
        result = _run(
            _child_argv(script),
            tmp_path,
            terminal=terminal,
            env=_child_env(CHILD_READY_FILE=str(ready_file)),
            interrupt_grace=0.3,
            eof_grace=2.0,
        )
    finally:
        sender.join(timeout=25)
    elapsed = time.monotonic() - started

    assert result.interrupted
    assert result.exit_code == -signal.SIGKILL
    assert elapsed < 30
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    assert "still-alive" in saved
    assert "still-alive" in terminal.getvalue()


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _assert_eventually_gone(pid: int | None) -> None:
    assert pid is not None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"grandchild {pid} survived the bounded cleanup")


_GRANDCHILD_SCRIPT = textwrap.dedent(
    """
    import signal, sys, time
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    print("grandchild-ready", flush=True)
    time.sleep(120)
    """
)

_CHILD_SPAWNING_SCRIPT = textwrap.dedent(
    """
    import os, subprocess, sys
    grandchild = subprocess.Popen([sys.executable, "-u", "-c", os.environ["GRANDCHILD_SCRIPT"]])
    with open(os.environ["GRANDCHILD_PID_FILE"], "w") as handle:
        handle.write(str(grandchild.pid))
    print("leader-exiting", flush=True)
    """
)


class _FailingDestination(io.StringIO):
    """Destination that fails on the first write, simulating a dead output."""

    def write(self, text: str) -> int:
        raise OSError(28, "simulated destination failure")

    def flush(self) -> None:
        return None


def test_capture_stops_child_when_both_destinations_fail(tmp_path, monkeypatch):
    """Regression: once nothing can be captured, the child must be stopped.

    With the capture log and the terminal both dead, continuing to read the
    pipe would leave the child running unobserved and potentially forever.
    The supervisor must reuse the bounded SIGINT -> TERM -> KILL escalation
    and report the forced, incomplete capture.
    """
    monkeypatch.setattr("cdt.foreground_run._open_capture_log", lambda path: _FailingDestination(), raising=True)
    marker = tmp_path / "child-ready"
    later = tmp_path / "later-action"
    script = """
        import os, signal, time
        from pathlib import Path
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path({marker!r}).write_text("ready")
        print("child-ready", flush=True)
        time.sleep(30)
        Path({later!r}).write_text("should never run")
        """.format(marker=str(marker), later=str(later))
    started = time.monotonic()

    result = _run(_child_argv(script), tmp_path, terminal=_FailingDestination(), interrupt_grace=0.05, eof_grace=0.05)

    elapsed = time.monotonic() - started
    assert elapsed < 10, "capture teardown after both destinations failed was not bounded"
    assert marker.exists()  # the child started
    assert not later.exists(), "child kept executing after capture became impossible"
    assert result.exit_code == -signal.SIGKILL
    assert not result.capture_ok
    assert any("both capture destinations failed" in error for error in result.capture_errors)


def test_capture_survives_terminal_only_failure_and_keeps_log(tmp_path):
    """Only the terminal copy dying must not stop the run: the log still captures."""
    terminal = _FailingDestination()
    result = _run(_child_argv("print('kept for the log')"), tmp_path, terminal=terminal)

    assert result.exit_code == 0
    assert not result.capture_ok
    assert "kept for the log" in _log_path(tmp_path).read_text(encoding="utf-8")


def test_capture_bounds_wait_for_grandchild_holding_pipe(tmp_path):
    """Regression: a grandchild inheriting the pipe must not hang the supervisor.

    The leader exits immediately while its grandchild keeps the pipe write end
    open and ignores SIGTERM. The supervisor must stop draining after the
    bounded EOF grace, terminate the leftover group (escalating to SIGKILL),
    and report the forced teardown instead of reporting a clean capture.
    """
    pid_file = tmp_path / "grandchild-pid"
    terminal = io.StringIO()
    started = time.monotonic()
    try:
        result = _run(
            _child_argv(_CHILD_SPAWNING_SCRIPT),
            tmp_path,
            terminal=terminal,
            env=_child_env(
                GRANDCHILD_SCRIPT=_GRANDCHILD_SCRIPT,
                GRANDCHILD_PID_FILE=str(pid_file),
            ),
            interrupt_grace=0.5,
            eof_grace=1.0,
        )
    finally:
        leftover_pid = _read_pid(pid_file)
        if leftover_pid is not None:
            try:
                os.kill(leftover_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    elapsed = time.monotonic() - started

    assert result.exit_code == 0
    assert elapsed < 30
    assert not result.residual_processes
    assert any("capture stream" in error for error in result.capture_errors)
    saved = _log_path(tmp_path).read_text(encoding="utf-8")
    assert "leader-exiting" in saved
    assert "grandchild-ready" in saved
    assert "grandchild-ready" in terminal.getvalue()
    _assert_eventually_gone(_read_pid(pid_file))


def test_require_posix_capture_rejects_windows(monkeypatch):
    from cdt.foreground_run import require_posix_capture

    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(ForegroundCaptureError, match="POSIX"):
        require_posix_capture()


# -- Integration: capture of a build-marked SDK leaf -------------------------------

_TIMED_SECRET = "timed-build-token-4kq"
_cli = CliRunner()


def _write_timed_build_project(tmp_path: Path) -> None:
    """Plugin with one risk="build" leaf: emits secret lines, counts starts, can fail."""
    for module_name in ("cdt_steps", "cdt_steps.timed"):
        sys.modules.pop(module_name, None)
    _clear_steps_for_tests()
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "timed.py").write_text(
        "\n".join(
            [
                "import os",
                "import subprocess",
                "import sys",
                "from pathlib import Path",
                "",
                "from cdt.sdk import step",
                "",
                "@step('timed.build', risk='build')",
                "def build(ctx):",
                "    secret = os.environ['TIMED_TOKEN']",
                "    print('python-line value=' + secret, flush=True)",
                "    os.write(1, b'os-write-line value=' + secret.encode() + b'\\n')",
                "    code = \"print('subprocess-line value=' + __import__('os').environ['TIMED_TOKEN'])\"",
                "    subprocess.run([sys.executable, '-c', code], check=False)",
                "    marker = Path(os.environ['TIMED_MARKER'])",
                "    count = int(marker.read_text(encoding='utf-8')) if marker.exists() else 0",
                "    marker.write_text(str(count + 1), encoding='utf-8')",
                "    if os.environ.get('TIMED_FAIL') == '1':",
                "        raise RuntimeError('timed build failed on purpose')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\nplugins:\n  - cdt_steps.timed\npipelines:\n  demo:\n    steps:\n      - timed.build\n",
        encoding="utf-8",
    )


def _timed_project(tmp_path, monkeypatch) -> Path:
    _write_timed_build_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("TIMED_TOKEN", _TIMED_SECRET)
    monkeypatch.setenv("TIMED_MARKER", str(tmp_path / "starts.txt"))
    return tmp_path


def test_capture_build_run_keeps_output_status_and_timing_in_one_record(tmp_path, monkeypatch):
    _timed_project(tmp_path, monkeypatch)

    result = _cli.invoke(app, ["run", "demo", "--capture-output"])
    runs = list_runs(tmp_path)

    assert result.exit_code == 0, result.output
    # Exactly one run record owns the redacted output, the terminal status, and the timing.
    assert len(runs) == 1
    assert runs[0]["status"] == "success"
    paths = run_paths(tmp_path, runs[0]["run_id"])
    saved = paths.log.read_text(encoding="utf-8")
    for line in ("python-line value=***", "os-write-line value=***", "subprocess-line value=***"):
        assert line in saved
        assert line in result.output
    assert _TIMED_SECRET not in saved
    assert _TIMED_SECRET not in result.output
    status = read_json(paths.status)
    assert status["status"] == "success"
    assert paths.exit.read_text(encoding="utf-8").strip() == "0"
    timing = status["build_timings"]["0"]
    assert timing["name"] == "timed.build"
    assert timing["outcome"] == "success"
    assert timing["started_at"] and timing["finished_at"]
    assert timing["duration_seconds"] >= 0.0


def test_capture_failed_build_leaf_records_failed_timing_and_exit(tmp_path, monkeypatch):
    _timed_project(tmp_path, monkeypatch)
    monkeypatch.setenv("TIMED_FAIL", "1")

    result = _cli.invoke(app, ["run", "demo", "--capture-output"])
    runs = list_runs(tmp_path)

    assert result.exit_code != 0
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    paths = run_paths(tmp_path, runs[0]["run_id"])
    status = read_json(paths.status)
    assert status["status"] == "failed"
    assert paths.exit.read_text(encoding="utf-8").strip() != "0"
    timing = status["build_timings"]["0"]
    assert timing["outcome"] == "failed"
    assert timing["finished_at"] and timing["duration_seconds"] >= 0.0
    # The failed leaf actually started: the measurement exists, the marker proves the start.
    assert (tmp_path / "starts.txt").read_text(encoding="utf-8") == "1"


def test_capture_resume_skips_completed_build_leaf_without_new_timing(tmp_path, monkeypatch):
    _timed_project(tmp_path, monkeypatch)

    first = _cli.invoke(app, ["run", "demo", "--capture-output"])
    assert first.exit_code == 0, first.output
    first_run = list_runs(tmp_path)[0]
    first_status = tmp_path / ".cdt" / "runs" / first_run["run_id"] / "status.json"
    assert json.loads(first_status.read_text(encoding="utf-8"))["build_timings"]["0"]["outcome"] == "success"

    second = _cli.invoke(
        app,
        [
            "run",
            "demo",
            "--capture-output",
            "--resume-status-file",
            str(first_status),
            "--skip-completed",
        ],
    )
    runs = list_runs(tmp_path)

    assert second.exit_code == 0, second.output
    assert len(runs) == 2
    # The completed build leaf did not execute again.
    assert (tmp_path / "starts.txt").read_text(encoding="utf-8") == "1"
    second_record = next(record for record in runs if record["run_id"] != first_run["run_id"])
    assert second_record["status"] == "success"
    status = read_json(run_paths(tmp_path, second_record["run_id"]).status)
    # The new run record contains only its own measurements: the skipped leaf has none.
    assert status["build_timings"] == {}
    assert status["completed_steps"] == ["0"]


def test_capture_supervisor_holds_lifecycle_lock_until_finalization(tmp_path, monkeypatch, freeze_datetime):
    _timed_project(tmp_path, monkeypatch)
    # The recorded process is already reaped: only the supervisor's lifecycle
    # lock can still protect the terminal-looking record from a concurrent prune.
    monkeypatch.setattr(os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError))
    # Record creation, planning and the deletion recheck all share the moment.
    freeze_datetime(runs_module, FIXED_NOW)
    freeze_datetime(retention_module, FIXED_NOW)

    observed = {}
    original_release = capture_module.release_run_lock

    def spy_release(lock):
        if lock is not None and "run_id" not in observed:
            lock_file = Path(lock.lock_file)
            observed["run_id"] = lock_file.parent.name
            observed["lock_file"] = lock_file
            plan = build_retention_plan(tmp_path, now=FIXED_NOW, keep_last=0)
            result = execute_retention(tmp_path, plan)
            observed["deleted"] = [record.run_id for record in result.deleted]
            observed["skipped"] = {skip.run_id: skip.reason for skip in result.skipped}
        original_release(lock)

    monkeypatch.setattr(capture_module, "release_run_lock", spy_release)

    result = _cli.invoke(app, ["run", "demo", "--capture-output"])

    assert result.exit_code == 0, result.output
    runs = list_runs(tmp_path)
    assert len(runs) == 1
    assert observed["run_id"] == runs[0]["run_id"]
    assert observed["lock_file"] == run_paths(tmp_path, runs[0]["run_id"]).lock
    assert observed["lock_file"].is_file()
    assert observed["deleted"] == []
    assert observed["skipped"] == {runs[0]["run_id"]: "run is active (lifecycle lock held by its owner)"}

    # The supervisor released the lock after finalizing status and exit code.
    paths = run_paths(tmp_path, runs[0]["run_id"])
    owner = acquire_run_lock(paths)
    assert owner is not None
    release_run_lock(owner)

    plan = build_retention_plan(tmp_path, now=FIXED_NOW, keep_last=0)
    outcome = execute_retention(tmp_path, plan)
    assert [record.run_id for record in outcome.deleted] == [runs[0]["run_id"]]
    assert not paths.root.exists()


def test_capture_startup_failure_finalizes_one_record_and_prunes_once(tmp_path, monkeypatch, freeze_datetime):
    """A child that never starts still yields exactly one finalized failed
    record, a free lifecycle lock and exactly one auto-prune call."""
    _timed_project(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    set_experimental_flag(RUN_RETENTION, True)
    # Record creation, planning and the recheck all share the fixed moment.
    freeze_datetime(runs_module, FIXED_NOW)
    freeze_datetime(retention_module, FIXED_NOW)

    calls = []
    original = retention_module.run_auto_prune

    def spy(cwd, **kwargs):
        calls.append(dict(kwargs))
        return original(cwd, **kwargs)

    monkeypatch.setattr(retention_module, "run_auto_prune", spy)

    def fail_child(*args, **kwargs):
        raise ForegroundCaptureError("capture log open failed: permission denied")

    monkeypatch.setattr(capture_module, "run_captured_child", fail_child)

    result = _cli.invoke(app, ["run", "demo", "--capture-output"])

    assert result.exit_code == 1
    # Exactly one record: the supervisor's, finalized as a safe failure.
    assert result.output.count("Run: ") == 1
    runs = list_runs(tmp_path)
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    paths = run_paths(tmp_path, runs[0]["run_id"])
    status = read_json(paths.status)
    assert status["status"] == "failed"
    assert "capture log open failed" in status["error"]
    assert paths.exit.read_text(encoding="utf-8").strip() == "1"
    # The supervisor released the lifecycle lock before returning.
    owner = acquire_run_lock(paths)
    assert owner is not None
    release_run_lock(owner)
    # The supervisor, not the never-started child, pruned exactly once.
    assert len(calls) == 1
    assert calls[0] == {"exclude_run_id": runs[0]["run_id"]}


def _seed_old_success(root: Path, pipeline: str, *, started: datetime) -> str:
    """Record a finished-looking run with a controlled start time."""
    paths = create_run(root, pipeline)
    manifest = read_json(paths.manifest)
    manifest["started_at"] = started.isoformat()
    write_json_atomic(paths.manifest, manifest)
    payload = read_json(paths.status)
    payload.update({"status": "success", "started_at": started.isoformat(), "finished_at": started.isoformat()})
    write_json_atomic(paths.status, payload)
    write_exit_code(paths.exit, 0)
    return paths.run_id


def test_capture_supervisor_runs_auto_prune_once_and_keeps_its_own_record(tmp_path, monkeypatch, freeze_datetime):
    _timed_project(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    set_experimental_flag(RUN_RETENTION, True)
    # Record creation, planning and the recheck all share the fixed moment.
    freeze_datetime(runs_module, FIXED_NOW)
    freeze_datetime(retention_module, FIXED_NOW)
    started = FIXED_NOW - timedelta(days=40)
    old_ids = {_seed_old_success(tmp_path, "demo", started=started) for _ in range(AUTO_PRUNE_KEEP_LAST + 3)}

    calls = []
    original = retention_module.run_auto_prune

    def spy(cwd, **kwargs):
        calls.append(dict(kwargs))
        return original(cwd, **kwargs)

    monkeypatch.setattr(retention_module, "run_auto_prune", spy)

    result = _cli.invoke(app, ["run", "demo", "--capture-output"])

    assert result.exit_code == 0, result.output
    # The supervisor, not the supervised child, pruned exactly once.
    assert len(calls) == 1
    runs = list_runs(tmp_path)
    assert len(runs) == AUTO_PRUNE_KEEP_LAST
    assert runs[0]["status"] == "success"
    assert runs[0]["run_id"] not in old_ids
    assert calls[0] == {"exclude_run_id": runs[0]["run_id"]}
