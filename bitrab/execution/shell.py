"""
A subprocess/bash runner that supports **streaming** (threads for real-time output)
*and* a **captured** mode that plays perfectly with pytest and CI.

- Streaming mode: returns captured stdout/stderr while also forwarding complete lines
  to the targets (default: sys.stdout/sys.stderr) as they arrive.
- Captured mode: returns stdout/stderr without writing to live streams. Ideal for unit
  tests.
- Color handling respects NO_COLOR; can be forced on/off.
- Windows CRLF normalization for scripts fed via stdin.
- Optional `check` raises on non-zero return code.

Usage:

    result = run_bash(
        "echo hello && echo oops >&2",
        mode="capture",  # or "stream"
        check=False,
    )
    assert result.stdout.strip() == "hello"
    assert "oops" in result.stderr

In pytest with capsys (streaming):

    def test_streaming(capsys):
        run_bash("echo hi", mode="stream")
        captured = capsys.readouterr()
        assert "hi" in captured.out

Deterministic (captured) tests:

    def test_captured():
        res = run_bash("printf '%s' foo", mode="capture")
        assert res.stdout == "foo"
"""

from __future__ import annotations

import codecs
import io
import os
import re
import shutil
import subprocess  # nosec
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import IO, Any, Protocol, runtime_checkable

from bitrab.console import safe_print
from bitrab.exceptions import BitrabError, JobCancelledError, JobTimeoutError
from bitrab.execution.process_tree import ProcessTree


@runtime_checkable
class TextWriter(Protocol):
    """Minimal write/flush interface for job output targets."""

    def write(self, s: str) -> Any: ...
    def flush(self) -> Any: ...


# ---------- Color helpers ----------
GREEN = "\033[92m"
RED = "\033[91m"
RESET = "\033[0m"
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


def colors_enabled(force: bool | None) -> bool:
    if force is True:
        return True
    if force is False:
        return False
    return not bool(os.getenv("NO_COLOR"))


# ---------- Result container ----------
@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def stdout_clean(self) -> str:
        return ANSI_ESCAPE_RE.sub("", self.stdout)

    @property
    def stderr_clean(self) -> str:
        return ANSI_ESCAPE_RE.sub("", self.stderr)

    def check_returncode(self) -> RunResult:
        if self.returncode != 0:
            print(self.stderr)
            print(self.stdout)
            raise subprocess.CalledProcessError(self.returncode, "<bash stdin>", self.stdout, self.stderr)
        return self


# ---------- Env merge ----------
def merge_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a merged environment where `env` overrides current process env."""
    current_env = os.environ.copy()
    if env:
        return {**current_env, **env}
    return current_env


# ---------- Core runner ----------
class OutputReader(threading.Thread):
    """Copies one pipe to a target as complete lines, and keeps a copy.

    Lines are forwarded as soon as they arrive.  Bytes that are not UTF-8 become
    replacement characters: a job's output must never be able to break the job.
    """

    def __init__(self, pipe: IO[bytes], target: TextWriter | None, color: str, reset: str) -> None:
        super().__init__(daemon=True)
        self.pipe = pipe
        self.target = target
        self.color = color
        self.reset = reset
        self.parts: list[str] = []
        self.start()

    def run(self) -> None:
        """Read until every process holding the other end has closed it."""
        # Also turns \\r\\n and \\r into \\n, and handles characters split across reads.
        decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True)
        partial: list[str] = []
        with self.pipe, suppress(OSError):
            while True:
                data = os.read(self.pipe.fileno(), 65536)
                text = decoder.decode(data, final=not data)
                complete, newline, rest = text.rpartition("\n")
                if newline:
                    self.emit("".join(partial) + complete + newline)
                    partial = []
                partial.append(rest)
                if not data:
                    break
        self.emit("".join(partial))

    def emit(self, text: str) -> None:
        """Record *text* and pass it on."""
        if not text:
            return
        if self.color:
            text = "".join(f"{self.color}{line}{self.reset}" for line in text.splitlines(keepends=True))
        self.parts.append(text)
        if self.target is None:
            return
        try:
            safe_print(text, end="", file=self.target, flush=True)
        except (OSError, ValueError):
            # The target is gone.  Keep reading, or the job would block on a full pipe.
            self.target = None

    def abandon(self) -> None:
        """Stop forwarding.  For a pipe held open by a process that escaped termination."""
        self.target = None

    def getvalue(self) -> str:
        return "".join(self.parts)


BASH_WINDOWS_CANDIDATES = [
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    r"C:\msys64\usr\bin\bash.exe",
    r"C:\msys\usr\bin\bash.exe",
]


def windows_bash_candidates() -> list[str]:
    """Return Windows bash candidate paths, including %PROGRAMFILES% expansions.

    Hardcoded ``C:\\Program Files\\...`` paths miss installations on other
    drives (e.g. Git for Windows installed to D:).  We probe the environment
    so the actual ProgramFiles location is honoured first.
    """
    candidates: list[str] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(os.path.join(base, "Git", "bin", "bash.exe"))
    candidates.extend(BASH_WINDOWS_CANDIDATES)
    # de-duplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for c in candidates:
        norm = os.path.normcase(c)
        if norm not in seen:
            seen.add(norm)
            unique.append(c)
    return unique


CACHED_BASH_PATH: str | None = None


def is_wsl_bash(path: str) -> bool:
    # System32\bash.exe and the Store alias (WindowsApps\bash.exe) are WSL shims.
    # They can't see Windows-style paths like C:\Users\...\tmp\pytest-of-...
    # so jobs driven by bitrab (which pass Windows cwd/env) break inside WSL.
    norm = path.replace("/", "\\").lower()
    return "\\system32\\bash.exe" in norm or "\\windowsapps\\bash.exe" in norm


def find_bash_windows() -> str:
    """Find bash on Windows: env override → PATH → common locations.

    Skips WSL's bash.exe shim and raises if nothing usable exists, so callers
    get a clear error instead of a cryptic Popen failure later.
    """
    global CACHED_BASH_PATH
    if CACHED_BASH_PATH:
        return CACHED_BASH_PATH

    override = os.environ.get("BITRAB_BASH_PATH")
    if override:
        CACHED_BASH_PATH = override
        return override
    on_path = shutil.which("bash")
    if on_path and not is_wsl_bash(on_path):
        CACHED_BASH_PATH = on_path
        return on_path
    for candidate in windows_bash_candidates():
        if os.path.isfile(candidate):
            CACHED_BASH_PATH = candidate
            return candidate

    raise BitrabError(
        "Could not locate a usable bash.exe on Windows. Install Git for Windows (provides C:\\Program Files\\Git\\bin\\bash.exe) or set BITRAB_BASH_PATH to a Git Bash / MSYS bash executable. WSL's bash.exe is not supported because it cannot see Windows-style paths."
    )


def pick_bash(login_shell: bool) -> list[str]:
    cmd = [find_bash_windows()] if os.name == "nt" else ["bash"]
    if login_shell:
        cmd.append("-l")
    return cmd


# The script travels over stdin, which avoids command-line length limits.  bash must
# read all of it before running anything: if bash read it line by line, any command
# that reads stdin (cat, ssh, ffmpeg, ...) would swallow the rest of the script and the
# job would still exit 0.  ``read`` is a builtin, so this does not depend on PATH.
BOOTSTRAP = "IFS= read -r -d '' BITRAB_SCRIPT; eval \"$BITRAB_SCRIPT\" </dev/null"


# How often a running job checks for cancellation.
POLL_SECONDS = 0.1

# After the shell exits, how long background processes may keep writing output before
# they are stopped.  Long enough for ``> >(tee log)`` to finish.
DRAIN_SECONDS = 1.0


def wait_for_exit(
    process: subprocess.Popen[bytes],
    timeout: float | None,
    cancelled: Callable[[], bool] | None,
) -> int:
    """Wait for *process*, raising if it overruns *timeout* or the job is cancelled."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        remaining = POLL_SECONDS if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            raise JobTimeoutError(f"Job timed out after {timeout:.1f}s")
        with suppress(subprocess.TimeoutExpired):
            return process.wait(timeout=min(POLL_SECONDS, remaining))
        if cancelled is not None and cancelled():
            raise JobCancelledError("Job was cancelled")


def run_bash(
    script: str,
    *,
    env: dict[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    mode: str = "stream",
    check: bool = True,
    login_shell: bool = False,
    force_color: bool | None = None,
    stdout_target: TextWriter | None = None,
    stderr_target: TextWriter | None = None,
    timeout: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> RunResult:
    """Run a bash script.  The script's own stdin is empty, as in GitLab.

    Nothing the script starts outlives this call: background processes are stopped
    when the shell exits, when *timeout* expires, and when *cancelled* returns True.
    """
    if mode not in {"stream", "capture"}:
        raise ValueError("mode must be 'stream' or 'capture'")
    streaming = mode == "stream"
    green, red, reset = (GREEN, RED, RESET) if streaming and colors_enabled(force_color) else ("", "", "")

    bash = [*pick_bash(login_shell or bool(os.environ.get("BITRAB_RUN_LOAD_BASHRC"))), "-c", BOOTSTRAP]
    normalized = script.replace("\r\n", "\n") if os.name == "nt" else script
    payload = f"unset BITRAB_SCRIPT\nset -eo pipefail\n{normalized}".encode()

    tree = ProcessTree(bash, merge_env(env), str(cwd) if cwd is not None else None)
    process = tree.process
    if process.stdin is None or process.stdout is None or process.stderr is None:
        raise BitrabError("The shell was started without pipes")
    readers = [
        OutputReader(process.stdout, (stdout_target or sys.stdout) if streaming else None, green, reset),
        OutputReader(process.stderr, (stderr_target or sys.stderr) if streaming else None, red, reset),
    ]
    try:
        # If bash is already gone, its exit code says more than a broken pipe would.
        with suppress(OSError):
            process.stdin.write(payload)
        with suppress(OSError):
            process.stdin.close()
        returncode = wait_for_exit(process, timeout, cancelled)
        drained_by = time.monotonic() + DRAIN_SECONDS
        for reader in readers:
            reader.join(timeout=max(0.0, drained_by - time.monotonic()))
    finally:
        tree.terminate()
        for reader in readers:
            reader.join(timeout=DRAIN_SECONDS)
            if reader.is_alive():
                reader.abandon()
        tree.close()

    result = RunResult(returncode, readers[0].getvalue(), readers[1].getvalue())
    if check:
        result.check_returncode()
    return result


ENV_MODE = "BITRAB_SUBPROC_MODE"


def auto_mode() -> str:
    mode = os.getenv(ENV_MODE)
    if mode in {"stream", "capture"}:
        return mode
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("CI"):
        return "capture"
    return "stream"


def run_colored(
    script: str,
    env: dict[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    mode: str | None = None,
) -> RunResult:
    """
    Backward-compatible wrapper. Keeps streaming default in dev,
    but auto-switches to capture in pytest/CI, unless overridden via BITRAB_SUBPROC_MODE.
    """
    if mode is None:
        mode = auto_mode()
    return run_bash(
        script,
        env=env,
        cwd=cwd,
        mode=mode,
        check=True,
        force_color=None,
    )


@contextmanager
def force_subproc_mode(mode: str) -> Iterator[None]:
    """Temporarily force 'stream' or 'capture' without changing call sites."""
    if mode not in {"stream", "capture"}:
        raise ValueError("mode must be 'stream' or 'capture'")
    prev = os.getenv(ENV_MODE)
    os.environ[ENV_MODE] = mode
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(ENV_MODE, None)
        else:
            os.environ[ENV_MODE] = prev
