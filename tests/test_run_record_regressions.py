import json
import os
import sys
from pathlib import Path

import pytest
import typer

import cdt.pipeline.lifecycle as lifecycle_module
import cdt.runs as runs_module
from cdt import retention as retention_module
from cdt.pipeline.executor import PipelineExecutionError
from cdt.pipeline.runner import run_configured_pipeline
from cdt.retention import build_retention_plan, execute_retention
from cdt.runs import acquire_run_lock, create_run, list_runs, read_json, release_run_lock, resolve_run, run_paths
from tests.conftest import FIXED_NOW


def test_generated_run_id_collision_retries_without_overwriting(tmp_path, monkeypatch):
    ids = iter(["duplicate", "duplicate", "replacement"])
    monkeypatch.setattr(runs_module, "generate_run_id", lambda pipeline: next(ids))

    first = create_run(tmp_path, "test")
    second = create_run(tmp_path, "test")

    assert (first.run_id, second.run_id) == ("duplicate", "replacement")
    assert read_json(first.manifest)["run_id"] == "duplicate"
    assert read_json(second.manifest)["run_id"] == "replacement"
    assert resolve_run(tmp_path, pipeline="test") == second


def test_explicit_run_id_collision_is_not_retried(tmp_path, monkeypatch):
    original = create_run(tmp_path, "test", run_id="reserved")
    monkeypatch.setattr(runs_module, "generate_run_id", lambda pipeline: pytest.fail("unexpected ID generation"))

    with pytest.raises(FileExistsError):
        create_run(tmp_path, "test", run_id="reserved")

    assert read_json(original.manifest)["run_id"] == "reserved"


def test_pipeline_lookup_does_not_follow_colliding_latest_marker(tmp_path):
    wanted = create_run(tmp_path, "test/ios")
    other = create_run(tmp_path, "test-ios")

    assert resolve_run(tmp_path, pipeline="test/ios") == wanted
    assert resolve_run(tmp_path, pipeline="test-ios") == other
    assert resolve_run(tmp_path, pipeline="test ios") is None


def test_history_tolerates_non_utf8_run_metadata(tmp_path):
    paths = create_run(tmp_path, "test")
    paths.status.write_bytes(b"\xff")
    paths.manifest.write_bytes(b"\xff")

    assert read_json(paths.status) is None
    assert list_runs(tmp_path)[0]["status"] == "unknown"


def test_run_output_recorder_legacy_import_and_usage_contract(tmp_path):
    """RunOutputRecorder stays importable from cdt.runs and keeps its usage
    contract: tee into a redacted log, explicit lines, idempotent close and
    terminal stream restoration."""
    from cdt.redaction import SecretRedactor
    from cdt.run_output import RunOutputRecorder as MovedRunOutputRecorder
    from cdt.runs import RunOutputRecorder

    assert RunOutputRecorder.__module__ == "cdt.run_output"
    assert RunOutputRecorder is MovedRunOutputRecorder
    assert run_configured_pipeline.__module__ == "cdt.pipeline.runner"
    original_stdout, original_stderr = sys.stdout, sys.stderr
    log = tmp_path / "output.log"
    recorder = RunOutputRecorder(log, SecretRedactor.from_env({"RUN_TOKEN": "leaky-secret"}))

    recorder.install()
    print("streamed leaky-secret output")
    sys.stderr.write("streamed leaky-secret error\n")
    recorder.record_line("recorded leaky-secret line")
    recorder.close()
    recorder.close()  # idempotent

    assert sys.stdout is original_stdout
    assert sys.stderr is original_stderr
    saved = log.read_text(encoding="utf-8")
    assert "streamed" in saved
    assert "recorded" in saved
    assert "leaky-secret" not in saved
    assert "***" in saved


@pytest.mark.parametrize("prior", [None, "missing.json", "invalid.json"])
def test_rejected_resume_has_terminal_run_record(tmp_path, prior):
    (tmp_path / "cdt.yaml").write_text("version: 1\npipelines:\n  test:\n    steps: []\n")
    (tmp_path / "invalid.json").write_text(json.dumps({"completed_steps": "invalid"}))
    stdout, stderr = sys.stdout, sys.stderr

    with pytest.raises(typer.BadParameter):
        run_configured_pipeline(
            tmp_path,
            {},
            "test",
            skip_completed=True,
            resume_status_file=tmp_path / prior if prior else None,
        )

    records = list_runs(tmp_path)
    assert len(records) == 1
    assert records[0]["status"] == "failed"
    paths = run_paths(tmp_path, records[0]["run_id"])
    status = read_json(paths.status)
    assert status["status"] == "failed"
    assert status["error"]
    assert status["finished_at"]
    assert status["failed_step"] is None
    assert paths.exit.read_text() == "1\n"
    assert "CDT run failed" in paths.log.read_text()
    assert sys.stdout is stdout
    assert sys.stderr is stderr


def test_direct_run_owns_lifecycle_lock_until_record_is_final(tmp_path, monkeypatch, freeze_datetime):
    (tmp_path / "cdt.yaml").write_text("version: 1\npipelines:\n  test:\n    steps: []\n")
    # The recorded process is long gone: only the owner's lifecycle lock can
    # still protect the terminal-looking record from a concurrent prune.
    monkeypatch.setattr(os, "kill", lambda pid, signal: (_ for _ in ()).throw(ProcessLookupError))
    # Record creation, planning and the deletion recheck all share the moment.
    freeze_datetime(runs_module, FIXED_NOW)
    freeze_datetime(retention_module, FIXED_NOW)

    observed = {}
    original_release = lifecycle_module.release_run_lock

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

    monkeypatch.setattr(lifecycle_module, "release_run_lock", spy_release)

    completed = run_configured_pipeline(tmp_path, {}, "test")

    assert completed == observed["run_id"]
    assert observed["lock_file"] == run_paths(tmp_path, completed).lock
    assert observed["lock_file"].is_file()
    assert observed["deleted"] == []
    assert observed["skipped"] == {completed: "run is active (lifecycle lock held by its owner)"}

    # The owner released the lock after finalizing the record.
    paths = run_paths(tmp_path, completed)
    owner = acquire_run_lock(paths)
    assert owner is not None
    release_run_lock(owner)

    plan = build_retention_plan(tmp_path, now=FIXED_NOW, keep_last=0)
    result = execute_retention(tmp_path, plan)
    assert [record.run_id for record in result.deleted] == [completed]
    assert not paths.root.exists()
    assert resolve_run(tmp_path, run_id=completed) is None


def test_detached_worker_child_does_not_reacquire_the_owner_lock(tmp_path, monkeypatch):
    (tmp_path / "cdt.yaml").write_text("version: 1\npipelines:\n  test:\n    steps: []\n")
    supervisor = create_run(tmp_path, "test", run_id="detached-run", detached=True)
    acquired = []
    original_acquire = lifecycle_module.acquire_run_lock

    def spy_acquire(paths, **kwargs):
        acquired.append(paths.run_id)
        return original_acquire(paths, **kwargs)

    monkeypatch.setattr(lifecycle_module, "acquire_run_lock", spy_acquire)

    run_configured_pipeline(tmp_path, {}, "test", run_id="detached-run", detached=True)

    assert acquired == []  # the owner is the detached worker, not its child
    assert not supervisor.lock.exists()


def test_record_run_false_writes_no_records_locks_or_owner_files(tmp_path, monkeypatch):
    (tmp_path / "cdt.yaml").write_text("version: 1\npipelines:\n  test:\n    steps: []\n")

    def fail(*args, **kwargs):
        raise AssertionError("record_run=False must not touch run records")

    monkeypatch.setattr(lifecycle_module, "ensure_run", fail)
    status_file = tmp_path / "status.json"

    completed = run_configured_pipeline(tmp_path, {}, "test", record_run=False, status_file=status_file)

    assert completed is None
    assert list_runs(tmp_path) == []
    assert not (tmp_path / ".cdt" / "runs").exists()
    status = json.loads(status_file.read_text(encoding="utf-8"))
    assert status["status"] == "success"
    assert status["run_id"] is None


def test_capture_child_reuses_existing_record_without_owner_resources(tmp_path, monkeypatch):
    """The supervised capture child reuses the supervisor's record: exactly one
    run record stays, and pid, exit code, lifecycle lock and the log recorder
    remain owned by the capture supervisor, not the child."""
    (tmp_path / "cdt.yaml").write_text("version: 1\npipelines:\n  test:\n    steps: []\n")
    create_run(tmp_path, "test", run_id="capture-run")
    acquired = []
    original_acquire = lifecycle_module.acquire_run_lock

    def spy_acquire(paths, **kwargs):
        acquired.append(paths.run_id)
        return original_acquire(paths, **kwargs)

    monkeypatch.setattr(lifecycle_module, "acquire_run_lock", spy_acquire)

    completed = run_configured_pipeline(tmp_path, {}, "test", run_id="capture-run", capture_child=True)

    assert completed == "capture-run"
    assert acquired == []  # the owner is the capture supervisor, not its child
    records = list_runs(tmp_path)
    assert [record["run_id"] for record in records] == ["capture-run"]
    paths = run_paths(tmp_path, "capture-run")
    assert not paths.pid.exists()
    assert not paths.exit.exists()
    assert not paths.lock.exists()
    # create_run touches the log for the supervisor; the child installs no
    # recorder and must not write into it.
    assert paths.log.read_text(encoding="utf-8") == ""
    assert read_json(paths.status)["status"] == "success"
    # The record is free for its owner to take over after the child finished.
    owner = acquire_run_lock(paths)
    assert owner is not None
    release_run_lock(owner)


def test_direct_run_finalizes_status_exit_and_log_before_releasing_owner_resources(tmp_path, monkeypatch):
    """A failing direct run writes the final status, exit code and terminal log
    line while still holding its lifecycle lock, then releases the owner's
    resources; the original step error — never a cleanup error — propagates."""
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "demo.py").write_text(
        "import typer\nfrom cdt.sdk import step\n\n@step('demo.fail')\ndef fail(ctx):\n"
        "    raise typer.BadParameter('boom')\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\nplugins:\n  - cdt_steps.demo\npipelines:\n  test:\n    steps:\n      - step: demo.fail\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    observed = {}
    original_release = lifecycle_module.release_run_lock

    def spy_release(lock):
        if lock is not None and "exit" not in observed:
            run_dir = Path(lock.lock_file).parent
            observed["status"] = read_json(run_dir / "status.json")
            observed["exit"] = (run_dir / "exit-code").read_text(encoding="utf-8")
            observed["log"] = (run_dir / "output.log").read_text(encoding="utf-8")
        original_release(lock)

    monkeypatch.setattr(lifecycle_module, "release_run_lock", spy_release)

    try:
        with pytest.raises(PipelineExecutionError, match="boom"):
            run_configured_pipeline(tmp_path, {}, "test")
    finally:
        sys.modules.pop("cdt_steps.demo", None)
        sys.modules.pop("cdt_steps", None)

    # Final status, exit code and terminal log line were already on disk while
    # the owner still held the lifecycle lock (retention sees a final record).
    assert observed["status"]["status"] == "failed"
    assert observed["status"]["finished_at"]
    assert observed["exit"] == "1\n"
    assert "Pipeline failed at step" in observed["log"]
    assert "boom" in observed["log"]
    # After the release the record is free for a new owner.
    completed = list_runs(tmp_path)[0]["run_id"]
    owner = acquire_run_lock(run_paths(tmp_path, completed))
    assert owner is not None
    release_run_lock(owner)
