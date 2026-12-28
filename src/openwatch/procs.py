"""External process execution with timeout and cancellation.

Every external tool (git, gh, codex, claude) runs through here so that
timeouts, cancellation and captured output behave the same way everywhere.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

POLL_INTERVAL_S = 0.2
TERMINATE_GRACE_S = 5.0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CommandError(RuntimeError):
    def __init__(self, argv: list[str], returncode: int, stderr: str):
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"{' '.join(argv[:3])}... exited {returncode}: {stderr.strip()[:500]}")


def run_simple(argv: list[str], cwd: str | Path | None = None, timeout_s: float = 300,
               env: dict | None = None) -> str:
    """Run a short helper command and return stdout; raise CommandError on failure."""
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout_s, env=env)
    if proc.returncode != 0:
        raise CommandError(argv, proc.returncode, proc.stderr)
    return proc.stdout


@dataclass
class ProcResult:
    argv: list[str]
    exit_code: int | None
    timed_out: bool
    cancelled: bool
    started_at: str
    ended_at: str
    duration_s: float
    stdout_path: Path
    stderr_path: Path
    launch_error: str | None = None
    extra: dict = field(default_factory=dict)

    def stdout(self) -> str:
        return self.stdout_path.read_text(errors="replace") if self.stdout_path.exists() else ""

    def stderr(self) -> str:
        return self.stderr_path.read_text(errors="replace") if self.stderr_path.exists() else ""


def _terminate(proc: subprocess.Popen) -> None:
    """Stop the whole process group: engines spawn their own children."""
    for sig, grace in ((signal.SIGTERM, TERMINATE_GRACE_S), (signal.SIGKILL, TERMINATE_GRACE_S)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


STDIN_CHUNK = 64 * 1024
WRITER_JOIN_S = 5.0


def _feed_stdin(pipe, data: bytes, state: dict) -> None:
    """Write stdin in a helper thread so a child that does not read cannot block the timeout loop."""
    try:
        for start in range(0, len(data), STDIN_CHUNK):
            pipe.write(data[start:start + STDIN_CHUNK])
            state["written"] = start + min(STDIN_CHUNK, len(data) - start)
        pipe.close()
        state["complete"] = True
    except (BrokenPipeError, OSError, ValueError) as exc:
        # The child exited or was stopped before reading everything; record it for diagnostics.
        state["error"] = f"{type(exc).__name__}: {exc}"
        try:
            pipe.close()
        except (BrokenPipeError, OSError, ValueError):
            pass


def run_process(argv: list[str], cwd: str | Path, stdout_path: Path, stderr_path: Path,
                timeout_s: float, env: dict | None = None, stdin_text: str | None = None,
                cancel_event: threading.Event | None = None) -> ProcResult:
    started_at = utc_now()
    t0 = time.monotonic()
    if cancel_event is not None and cancel_event.is_set():
        stdout_path.touch()
        stderr_path.touch()
        return ProcResult(argv, None, False, True, started_at, utc_now(), 0.0, stdout_path, stderr_path,
                          extra={"launched": False})
    timed_out = cancelled = False
    stdin_state: dict = {"written": 0, "complete": stdin_text is None, "error": None}
    writer: threading.Thread | None = None
    with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, stdout=out, stderr=err, env=env,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return ProcResult(argv, None, False, False, started_at, utc_now(),
                              time.monotonic() - t0, stdout_path, stderr_path, launch_error=str(exc))
        if stdin_text is not None:
            writer = threading.Thread(target=_feed_stdin, args=(proc.stdin, stdin_text.encode(), stdin_state),
                                      name="openwatch-stdin", daemon=True)
            writer.start()
        deadline = t0 + timeout_s
        while True:
            try:
                proc.wait(timeout=POLL_INTERVAL_S)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate(proc)
                    break
                if time.monotonic() > deadline:
                    timed_out = True
                    _terminate(proc)
                    break
        if writer is not None:
            # The child is gone, so its end of the pipe is closed and a blocked write fails promptly.
            writer.join(WRITER_JOIN_S)
            if writer.is_alive():
                # Closing here could block on the writer's buffer lock; the daemon thread is abandoned.
                stdin_state["error"] = stdin_state["error"] or "stdin writer did not stop"
            else:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
    extra = {"launched": True}
    if stdin_text is not None:
        extra["stdin"] = {"bytes": len(stdin_text.encode()), "written": stdin_state["written"],
                          "complete": stdin_state["complete"], "error": stdin_state["error"]}
    return ProcResult(argv, proc.returncode, timed_out, cancelled, started_at, utc_now(),
                      round(time.monotonic() - t0, 3), stdout_path, stderr_path, extra=extra)
