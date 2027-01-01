from __future__ import annotations

import os
import signal
import subprocess  # nosec
import time
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bitrab.console import safe_print
from bitrab.exceptions import BitrabError, JobCancelledError, JobExecutionError, JobTimeoutError
from bitrab.execution.cache import cache_root, restore_caches, save_caches
from bitrab.execution.cancellation import is_interrupted
from bitrab.execution.shell import RunResult, TextWriter, run_bash
from bitrab.execution.variables import VariableManager
from bitrab.models.pipeline import JobConfig
from bitrab.utils import sanitize_job_name
from bitrab.utils.filelock import FileLock, FileLockTimeout

# How a shell killed by Ctrl-C reports itself: POSIX signal, shell convention, Windows.
INTERRUPT_EXIT_CODES = frozenset({-int(signal.SIGINT), 128 + int(signal.SIGINT), 0xC000013A})


def was_interrupted(exc: BaseException | None) -> bool:
    """Return True if a failed attempt was caused by Ctrl-C."""
    if is_interrupted():
        return True
    return isinstance(exc, subprocess.CalledProcessError) and exc.returncode in INTERRUPT_EXIT_CODES


# GitLab Runner's default limit for after_script, which is separate from the job's own.
AFTER_SCRIPT_TIMEOUT_SECONDS = 5 * 60.0


@dataclass(frozen=True)
class JobRuntimeContext:
    """Frozen per-job context built once before execution begins.

    Replaces the pattern where :meth:`JobExecutor.execute_job` receives
    scattered parameters and rebuilds the environment on every call.

    Attributes:
        job: The job configuration.
        env: Fully resolved environment dict (os.environ + CI vars + job vars).
        job_dir: Per-job workspace directory (e.g. ``.bitrab/<job>/``).
        project_dir: The project root directory (used as cwd for scripts).
        output_writer: File-like sink for job output; ``None`` → sys.stdout.
        timeout: Maximum seconds the job may run; ``None`` → no limit.
    """

    job: JobConfig
    env: dict[str, str] = field(default_factory=dict)
    job_dir: Path = field(default_factory=Path)
    project_dir: Path = field(default_factory=Path)
    output_writer: Any | None = None
    timeout: float | None = None


class JobExecutor:
    """
    Executes individual jobs.

    Attributes:
        variable_manager: The VariableManager instance for managing variables.
    """

    def __init__(
        self,
        variable_manager: VariableManager,
        dry_run: bool = False,
        project_dir: Path | None = None,
        cache_enabled: bool = True,
    ):
        self.variable_manager = variable_manager
        self.job_history: list[RunResult] = []
        self.dry_run = dry_run
        self.project_dir = project_dir or Path.cwd()
        self.state_root = self.project_dir
        # Cache store anchored to the *original* project root.  When the
        # stage runner scopes a copy of this executor to a worktree it
        # rebinds project_dir but leaves cache_store_dir alone, so parallel
        # worktree jobs share one cache under <project>/.bitrab/cache/.
        self.cache_enabled = cache_enabled
        self.cache_store_dir: Path = cache_root(self.project_dir)
        # Cache is only meaningful inside git worktrees (each worktree is a
        # fresh checkout with no .venv / node_modules / etc.).  In the default
        # shared-filesystem mode every job already sees the live working
        # directory, so restore/save would redundantly copy files that are
        # already there — and could hit ETXTBSY when overwriting a running
        # interpreter.  scope_executor_to_worktree() flips this to True.
        self.in_worktree: bool = False
        # Names of jobs the user asked to stop.  With the process backend this is a
        # multiprocessing proxy, so that a request reaches jobs in worker processes.
        self.cancelled_jobs: MutableMapping[str, bool] = {}

    # ---- retry helpers ----

    @staticmethod
    def env_delay_seconds() -> int:
        try:
            return max(0, int(os.getenv("BITRAB_RETRY_DELAY_SECONDS", "0")))
        except Exception:
            return 0

    @staticmethod
    def env_strategy() -> str:
        val = os.getenv("BITRAB_RETRY_STRATEGY", "exponential").lower().strip()
        return val if val in {"exponential", "constant"} else "exponential"

    @staticmethod
    def should_retry_when(when: list[str] | None, exc: BaseException) -> bool:
        normalized = [str(w).strip().lower() for w in (when or []) if isinstance(w, (str, int))]
        if not normalized:
            return True  # default to retry on any failure if max>0 was requested
        if "always" in normalized:
            return True
        return bool("script_failure" in normalized and isinstance(exc, subprocess.CalledProcessError))

    @staticmethod
    def should_retry_exit_codes(exit_codes: list[int], exc: BaseException) -> bool:
        if not exit_codes:
            return True  # no restriction by codes
        return isinstance(exc, subprocess.CalledProcessError) and exc.returncode in exit_codes

    @staticmethod
    def compute_delay_seconds(strategy: str, base: int, attempt_index: int) -> float:
        if base <= 0:
            return 0.0
        if strategy == "constant":
            return float(base)
        # exponential (default)
        return base * 2.0 ** (attempt_index - 1)

    def build_context(
        self,
        job: JobConfig,
        job_dir: Path | None = None,
        output_writer: Any | None = None,
        timeout: float | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> JobRuntimeContext:
        """Build a :class:`JobRuntimeContext` for *job*.

        This resolves the environment once via :pyattr:`variable_manager` and
        wires in ``CI_JOB_DIR``.  The returned context is frozen and can be
        passed to :meth:`execute_job`.

        Args:
            job: The job configuration.
            job_dir: Optional custom directory for job execution.
            output_writer: Optional writer for job output.
            timeout: Optional maximum duration for the job.
            extra_env: Additional variables injected *before* job-level
                ``variables:`` (so job variables still win).  Used by the
                stage runner to pass dotenv-report variables from upstream
                jobs — simulating GitLab's pipeline variable passing via
                ``artifacts: reports: dotenv:``.
        """
        env = self.variable_manager.prepare_environment(
            job,
            extra_env=extra_env,
            project_dir=self.project_dir if self.in_worktree else None,
        )
        if job_dir is not None:
            env["CI_JOB_DIR"] = str(job_dir)

        job_timeout = job.timeout if job.timeout is not None else timeout
        return JobRuntimeContext(
            job=job,
            env=env,
            job_dir=job_dir or self.project_dir,
            project_dir=self.project_dir,
            output_writer=output_writer,
            timeout=job_timeout,
        )

    def execute_job(
        self,
        job: JobConfig | None = None,
        job_dir: Path | None = None,
        output_writer: TextWriter | None = None,
        timeout: float | None = None,
        *,
        ctx: JobRuntimeContext | None = None,
    ) -> None:
        """Execute a single job.

        May be called in two ways:

        1. **Legacy (scattered params)**::

               executor.execute_job(job, job_dir=..., output_writer=...)

        2. **New (context)**::

               ctx = executor.build_context(job, ...)
               executor.execute_job(ctx=ctx)

        When *ctx* is provided, *job*, *job_dir*, *output_writer*, and
        *timeout* are ignored.

        Raises:
            JobExecutionError: If the job fails to execute successfully.
        """
        if ctx is None:
            if job is None:
                raise ValueError("Either 'job' or 'ctx' must be provided")
            ctx = self.build_context(job, job_dir=job_dir, output_writer=output_writer, timeout=timeout)

        self.execute_with_context(ctx)

    def execute_with_context(self, ctx: JobRuntimeContext) -> None:
        """Execute with optional cross-process ``resource_group`` serialization."""
        group = ctx.job.resource_group
        if not group or self.dry_run:
            self._execute_with_context_unlocked(ctx)
            return
        writer = ctx.output_writer
        job_print = (lambda message: safe_print(message, file=writer)) if writer else safe_print
        lock = self.state_root / ".bitrab" / "locks" / f"{sanitize_job_name(group)}.lock"
        timeout = ctx.timeout if ctx.timeout is not None else 365 * 24 * 60 * 60
        job_print(f"  🔒 Waiting for resource_group {group!r}...")
        try:
            with FileLock(lock, timeout=timeout):
                job_print(f"  🔓 Acquired resource_group {group!r}")
                self._execute_with_context_unlocked(ctx)
        except FileLockTimeout as exc:
            raise JobExecutionError(f"Job {ctx.job.name} timed out waiting for resource_group {group!r}") from exc

    def _execute_with_context_unlocked(self, ctx: JobRuntimeContext) -> None:
        """Core execution loop driven by a :class:`JobRuntimeContext`."""
        job = ctx.job
        output_writer = ctx.output_writer
        # Always run scripts from project_dir so relative paths (e.g. ./scripts/foo.sh)
        # resolve correctly. job_dir is exposed as CI_JOB_DIR for scripts that need
        # an isolated workspace, but it is NOT used as cwd.
        execution_dir = ctx.project_dir
        env = dict(ctx.env)  # mutable copy (frozen dataclass stores the original)

        job_print = (lambda msg: safe_print(msg, file=output_writer)) if output_writer else safe_print
        job_print(f"🔧 Running job: {job.name} (stage: {job.stage})")

        job_timeout = ctx.timeout
        deadline: float | None = (time.monotonic() + job_timeout) if job_timeout is not None else None

        # cache: restore (pull) before before_script; save (push) after
        # scripts.  Active only inside a git worktree — in the default
        # shared-filesystem mode the working directory already contains every
        # file the cache would copy back, so restore/save is a no-op at best
        # and risks ETXTBSY when overwriting a running interpreter at worst.
        # Skipped entirely under --dry-run and --no-cache regardless.
        use_cache = bool(job.cache) and self.cache_enabled and self.in_worktree and not self.dry_run
        if use_cache:
            job_print("  📦 Restoring cache...")
            restore_caches(job, self.cache_store_dir, execution_dir, env)

        max_attempts = 1 + max(0, int(job.retry_max))
        base_delay = self.env_delay_seconds()
        strategy = self.env_strategy()
        skip_sleep = os.getenv("BITRAB_RETRY_NO_SLEEP") == "1"

        error: Exception | None = None
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            if max_attempts > 1:
                job_print(f"  🔁 Attempt {attempt}/{max_attempts}")

            error = self.run_attempt(ctx, env, deadline)
            if isinstance(error, JobCancelledError):
                job_print("  🛑 Cancelled")
                break
            self.run_after_script(ctx, env, succeeded=error is None)
            if error is None or isinstance(error, JobTimeoutError) or attempt >= max_attempts:
                break

            if was_interrupted(error):
                job_print("  🛑 Interrupted; will not retry.")
                break
            # honor exit_codes restriction first; then when
            if not self.should_retry_exit_codes(job.retry_exit_codes, error):
                job_print("  ↩️  Retry blocked by exit_codes; will not retry.")
                break
            if not self.should_retry_when(job.retry_when, error):
                job_print("  ↩️  Retry conditions not met (when); will not retry.")
                break

            delay = self.compute_delay_seconds(strategy, base_delay, attempt)
            if delay > 0 and not skip_sleep:
                job_print(f"  ⏳ Waiting {delay:.2f}s before retry...")
                time.sleep(delay)

            job_print("  🔄 Retrying job...")

        if use_cache and not isinstance(error, JobCancelledError):
            job_print("  📦 Saving cache...")
            save_caches(job, self.cache_store_dir, execution_dir, env, succeeded=error is None)
        if error is None:
            return
        if isinstance(error, (JobTimeoutError, JobCancelledError)):
            raise error
        detail = (
            f" with exit code {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else f": {error}"
        )
        raise JobExecutionError(f"Job {job.name} failed after {attempt} attempt(s){detail}") from error

    def run_attempt(self, ctx: JobRuntimeContext, env: dict[str, str], deadline: float | None) -> Exception | None:
        """Run ``before_script`` and ``script`` once; return what went wrong, if anything."""
        job = ctx.job
        job_print = (lambda msg: safe_print(msg, file=ctx.output_writer)) if ctx.output_writer else safe_print
        try:
            # One shell for both, so exports, cd and activated virtualenvs carry over.
            if job.before_script or job.script:
                self.execute_scripts(
                    job.script,
                    env,
                    ctx.project_dir,
                    output_writer=ctx.output_writer,
                    deadline=deadline,
                    before_script=job.before_script,
                    job_name=job.name,
                )
        except JobCancelledError as exc:
            return exc
        except JobTimeoutError as exc:
            job_print(f"  ⏱️ Job {job.name} timed out after {ctx.timeout}s")
            return exc
        except subprocess.CalledProcessError as exc:
            job_print(f"  ❗ Job step failed with exit code {exc.returncode}")
            return exc
        except Exception as exc:
            job_print(f"  ❗ Job step raised an exception: {exc!r}")
            return exc
        job_print(f"✅ Job {job.name} completed successfully")
        return None

    def run_after_script(self, ctx: JobRuntimeContext, env: dict[str, str], succeeded: bool) -> None:
        """Run ``after_script`` in its own shell.  Whatever happens here, the job's result stands."""
        job = ctx.job
        if not job.after_script or is_interrupted():
            return
        job_print = (lambda msg: safe_print(msg, file=ctx.output_writer)) if ctx.output_writer else safe_print
        job_print("  📋 Running after_script...")
        try:
            self.execute_scripts(
                job.after_script,
                {**env, "CI_JOB_STATUS": "success" if succeeded else "failed"},
                ctx.project_dir,
                output_writer=ctx.output_writer,
                deadline=time.monotonic() + AFTER_SCRIPT_TIMEOUT_SECONDS,
                job_name=job.name,
            )
        except subprocess.CalledProcessError as exc:
            job_print(f"  ⚠️ after_script failed with exit code {exc.returncode}; the job's result is unchanged")
        except Exception as exc:
            job_print(f"  ⚠️ after_script failed: {exc}; the job's result is unchanged")

    def execute_scripts(
        self,
        scripts: list[str],
        env: dict[str, str],
        cwd: Path | None = None,
        output_writer: TextWriter | None = None,
        deadline: float | None = None,
        before_script: list[str] | None = None,
        job_name: str = "",
    ) -> None:
        """
        Execute a list of script commands in one shell.

        Args:
            scripts: The list of scripts to execute.
            before_script: Commands to run first, in the same shell.
            job_name: Name under which the user can cancel these scripts.
            env: The environment variables for the scripts.
            cwd: Optional working directory.
            output_writer: Optional file-like object to direct all output into.
            deadline: monotonic clock deadline; if set, remaining time is passed
                      as the timeout to run_bash.

        Raises:
            subprocess.CalledProcessError: If a script exits with a non-zero code.
            JobTimeoutError: If the deadline is reached before the script finishes.
        """
        job_print = (lambda msg: safe_print(msg, file=output_writer)) if output_writer else safe_print

        lines: list[str] = []
        sections = [("  📋 Running before_script...", before_script), ("  🚀 Running script...", scripts)]
        for header, commands in sections:
            if before_script is not None and commands:
                job_print(header)
            for command in commands or []:
                if not isinstance(command, str):
                    raise BitrabError(f"{command} is not a string")
                if command.strip():
                    lines.append(command)
                    job_print(f"    $ {command}")

        full_script = "\n".join(lines)

        target_cwd = cwd or self.project_dir

        if self.dry_run:
            job_print("    ↪ dry-run preview only")
            result = RunResult(0, "", "")
        else:
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise JobTimeoutError("Job timeout before script start")

            result = run_bash(
                full_script,
                env=env,
                cwd=target_cwd,
                check=False,
                stdout_target=output_writer,
                stderr_target=output_writer,
                timeout=remaining,
                cancelled=lambda: is_interrupted() or job_name in self.cancelled_jobs,
            )
        self.job_history.append(result)

        if result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, full_script)
