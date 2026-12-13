import argparse
import codecs
import os
import subprocess
import sys
import traceback
from pathlib import Path

import filelock

from .config import _load_project_env
from .redaction import SecretRedactor, StreamingRedactor
from .retention import auto_prune_after_run
from .runs import (
    RUN_LOCK_HANDOVER_TIMEOUT,
    RUN_SCHEMA_VERSION,
    acquire_run_lock,
    now,
    project_lock,
    read_json,
    release_run_lock,
    run_paths,
    write_exit_code,
    write_json_atomic,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pipeline", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--log", required=True)
    parser.add_argument("--exit-file", required=True)
    parser.add_argument("--status-file", required=True)
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--input", action="append", default=[])
    parser.add_argument("--confirm")
    args = parser.parse_args()

    cmd = [sys.executable, "-m", "cdt", "run", args.pipeline, "--status-file", args.status_file]
    if args.run_id is not None:
        cmd.extend(["--run-id", args.run_id])
    for task_id in args.id:
        cmd.extend(["--id", task_id])
    for entry in args.input:
        cmd.extend(["--input", entry])
    if args.confirm is not None:
        cmd.extend(["--confirm", args.confirm])

    log_path = Path(args.log)
    exit_file = Path(args.exit_file)
    status_path = Path(args.status_file)
    cwd = Path.cwd()

    # Take the lifecycle lock over from the detached parent, which released it
    # when it exited. The spawned `cdt run` child never acquires it itself: the
    # worker stays the single owner until status, exit code and log are final.
    # The handover must succeed before this worker touches any file: a missing
    # record or a lock still held by another owner means this worker must not
    # launch the pipeline, write into the record or prune anything.
    lifecycle: filelock.FileLock | None = None
    if args.run_id is not None:
        try:
            record = run_paths(cwd, args.run_id)
        except ValueError:
            print(f"agent_release_worker: invalid run id {args.run_id!r}; refusing to start", file=sys.stderr)
            return 1
        if not record.root.is_dir():
            print(
                f"agent_release_worker: run record {args.run_id} disappeared before handover; refusing to start",
                file=sys.stderr,
            )
            return 1
        try:
            with project_lock(cwd):
                lifecycle = acquire_run_lock(record, timeout=RUN_LOCK_HANDOVER_TIMEOUT)
        except filelock.Timeout:
            print(
                f"agent_release_worker: project lock stayed busy; refusing to start {args.pipeline} for {args.run_id}",
                file=sys.stderr,
            )
            return 1
        if lifecycle is None:
            print(
                f"agent_release_worker: lifecycle handover for {args.run_id} unavailable; refusing to start",
                file=sys.stderr,
            )
            return 1

    # Legacy invocations without --run-id keep working exactly as before: no
    # lifecycle lock is required or acquired, and no auto-prune is scheduled.
    exit_code = 1
    finalized = False
    redactor: SecretRedactor | None = None
    try:
        redactor = SecretRedactor.from_env(_load_project_env(cwd))
        stream = StreamingRedactor(redactor)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        exit_file.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log:
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if process.stdout is None:
                raise RuntimeError("Release worker did not receive a subprocess output stream")
            while chunk := process.stdout.read(65536):
                log.write(stream.feed(decoder.decode(chunk)))
                log.flush()
            log.write(stream.feed(decoder.decode(b"", final=True), final=True))
            log.flush()
            exit_code = process.wait()
            payload = read_json(status_path) or {}
            if payload.get("status") not in {"success", "failed", "cancelled", "blocked"}:
                if exit_code == 0:
                    exit_code = 1
                    error = "CDT subprocess exited without writing a terminal status"
                else:
                    error = f"CDT subprocess exited with code {exit_code} before writing a terminal status"
                payload.update(
                    {
                        "schema_version": RUN_SCHEMA_VERSION,
                        "run_id": args.run_id,
                        "pipeline": args.pipeline,
                        "status": "failed",
                        "error": error,
                        "finished_at": now(),
                        "updated_at": now(),
                    }
                )
                write_json_atomic(status_path, redactor.redact_data(payload))
        finalized = True
    except Exception:
        # Startup or finalization failure: the result stays non-zero and the
        # diagnostics stay redacted. A failing storage must never be promoted
        # to a persisted status promise; whatever is still writable is kept.
        if redactor is None:
            redactor = SecretRedactor.from_env(dict(os.environ))
        message = redactor.redact(
            "\nagent_release_worker failed before or during cdt run startup:\n" + traceback.format_exc()
        )
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as log:
                log.write(message)
            payload = read_json(status_path) or {
                "schema_version": RUN_SCHEMA_VERSION,
                "run_id": args.run_id,
                "pipeline": args.pipeline,
            }
            # Keep the child's terminal result as evidence even when the
            # supervising worker fails. Its own failure is recorded in exit/log.
            if payload.get("status") not in {"success", "failed", "cancelled", "blocked"}:
                payload.update(
                    {"status": "failed", "error": message.strip(), "finished_at": now(), "updated_at": now()}
                )
                write_json_atomic(status_path, redactor.redact_data(payload))
        except Exception:
            print(message.strip(), file=sys.stderr)
        exit_code = 1
        finalized = False
    finally:
        # Finalization must never block the lock release: every step here is
        # guarded, so an acquired lifecycle lock is always freed.
        try:
            write_exit_code(exit_file, exit_code)
        except Exception:
            print(f"agent_release_worker: failed to write exit code to {exit_file}", file=sys.stderr)
            exit_code = 1
            finalized = False
        release_run_lock(lifecycle)
        if lifecycle is not None and finalized:
            # The worker is the detached owner: after successful finalization
            # and lock release it runs the experimental auto-prune exactly
            # once, excluding the just-finished record. A failed finalization
            # is never a reason to clean up.
            auto_prune_after_run(cwd, args.run_id)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
