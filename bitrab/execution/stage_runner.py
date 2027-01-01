"""Shared stage-loop engine used by all pipeline execution modes.

The three execution modes (streaming, TUI, CI-file) differ only in:
  - How output is routed (stdout, queue, file)
  - How status is reported (print, Textual message, none)
  - Whether cancellation is supported

This module provides :class:`StagePipelineRunner` which implements the shared
stage-iteration, job-directory creation, serial/parallel dispatching, failure
propagation, and job-history merging.  Callers customise behaviour via a
:class:`PipelineCallbacks` protocol.
"""

from __future__ import annotations

import copy
import dataclasses
import heapq
import multiprocessing as mp
import os
import subprocess  # nosec
import sys
from collections import deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from bitrab.exceptions import JobExecutionError
from bitrab.execution.artifacts import (
    collect_artifacts,
    collect_dotenv_report,
    inject_dependencies,
    load_dotenv_reports,
    reset_job_outputs,
)
from bitrab.execution.cancellation import (
    clear_interrupt,
    initialize_worker,
    request_interrupt,
    share_interrupt_with_workers,
)
from bitrab.execution.fingerprint import FingerprintManager
from bitrab.execution.job import JobExecutor, JobRuntimeContext
from bitrab.execution.shell import RunResult, TextWriter
from bitrab.execution.variables import escape_references
from bitrab.folder import ensure_bitrab_dir
from bitrab.git_worktree import can_use_worktrees, job_worktree
from bitrab.models.pipeline import JobConfig, PipelineConfig
from bitrab.mutation import MutationConfig, MutationSnapshot, ParallelBackendConfig, WorktreeConfig
from bitrab.utils import sanitize_job_name

# Windows cannot wait on more than 63 handles, and ProcessPoolExecutor refuses more than 61 workers.
MAX_PROCESS_WORKERS = 61

WorkerFunc = Callable[[JobConfig, JobExecutor, Path], list[RunResult]]

# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class JobOutcome:
    """Result of running a single job."""

    job: JobConfig
    success: bool
    error: BaseException | None = None
    history: list[RunResult] = field(default_factory=list)
    allowed_failure: bool = False  # True if job failed but allow_failure was set
    memoized: bool = False  # True if the job was skipped via --incremental fingerprint match


# ---------------------------------------------------------------------------
# Callbacks protocol
# ---------------------------------------------------------------------------


class PipelineCallbacks:
    """Override any of these hooks to customise pipeline behaviour.

    Every method has a no-op default so callers only need to override what they
    care about.
    """

    # pylint: disable=unused-argument

    def on_pipeline_start(self, pipeline: PipelineConfig, max_workers: int) -> None:
        """Called once before any stages run."""

    def on_pipeline_complete(self, success: bool) -> None:
        """Called once after all stages finish (or after a failure stops the run)."""

    def on_stage_start(self, stage: str, jobs: list[JobConfig]) -> None:
        """Called at the beginning of each non-empty stage."""

    def on_stage_skip(self, stage: str) -> None:
        """Called when a stage has no jobs and is skipped."""

    def on_stage_complete(
        self,
        stage: str,
        outcomes: list[JobOutcome],
    ) -> None:
        """Called after all jobs in a stage have finished (or failed)."""

    def on_job_start(self, job: JobConfig) -> None:
        """Called just before a job begins executing."""

    def on_job_complete(self, outcome: JobOutcome) -> None:
        """Called when a single job finishes (success or failure)."""

    def is_cancelled(self) -> bool:
        """Return True to abort the pipeline before the next stage."""
        return False

    def make_output_writer(self, job: JobConfig, job_dir: Path) -> TextWriter | None:
        """Return an output writer for this job, or None for default (sys.stdout)."""
        return None

    def make_worker_args(self, job: JobConfig, job_dir: Path) -> dict[str, Any]:
        """Return extra kwargs passed to the parallel worker function.

        The returned dict is merged into the arguments of the module-level
        worker function.  Override this when you need to pass a queue, log
        path, or PID dict to the worker.
        """
        return {}

    def get_worker_func(self) -> WorkerFunc | None:
        """Return the module-level function to call in parallel workers.

        Must be picklable (module-level, not a closure).  Signature must be:
            func(job, executor, job_dir, **extra) -> list[RunResult]
        where **extra comes from :meth:`make_worker_args`.

        Return None to use the default worker.
        """
        return None

    def poll_during_parallel(self, futures: dict[Any, JobConfig]) -> None:
        """Called repeatedly while parallel futures are running.

        Use this to drain queues, update progress, etc.  The default
        implementation does nothing.  Implementations should be non-blocking
        or use a very short timeout.
        """

    def on_cancelled(self) -> None:
        """Called when the pipeline is aborted due to cancellation."""

    def on_pipeline_awaiting_manual(self) -> None:
        """Called when all automatically-runnable jobs have finished but one or
        more manual jobs remain.  The pipeline is considered successful at this
        point; the TUI should stay open in interactive use so the operator can
        trigger manual jobs, but tests may choose to close via
        ``close_on_completion``.
        """

    def enrich_context(self, ctx: JobRuntimeContext) -> JobRuntimeContext:
        """Optionally transform the context before it is passed to a worker.

        The default implementation returns *ctx* unchanged.  Override this to
        swap the output writer, inject extra env vars, etc.
        """
        return ctx


# ---------------------------------------------------------------------------
# Default (picklable) worker
# ---------------------------------------------------------------------------


def is_failure_allowed(job: JobConfig, exc: BaseException) -> bool:
    """Check if the job's failure should be treated as a warning (not a hard failure)."""
    if not job.allow_failure:
        return False
    if not job.allow_failure_exit_codes:
        return True  # allow_failure: true with no exit_codes => all failures allowed
    # allow_failure with specific exit_codes: only allowed if the exit code matches
    if isinstance(exc, subprocess.CalledProcessError):
        return exc.returncode in job.allow_failure_exit_codes
    # For JobExecutionError, check the cause chain
    cause = exc.__cause__
    if isinstance(cause, subprocess.CalledProcessError):
        return cause.returncode in job.allow_failure_exit_codes
    return False


def filter_jobs_by_when(jobs: list[JobConfig], prior_had_failure: bool) -> list[JobConfig]:
    """Filter jobs based on their ``when`` condition and prior pipeline state.

    - ``on_success`` (default): run if no prior hard failure
    - ``on_failure``: run only if a prior stage had a failure
    - ``always``: always run
    - ``manual``: skip (requires explicit ``--jobs`` selection — not yet wired)
    - ``never``: skip entirely
    """
    result = []
    for job in jobs:
        when = job.when
        if when in {"never", "manual"}:
            continue
        if when == "always":
            result.append(job)
        elif when == "on_failure":
            if prior_had_failure:
                result.append(job)
        else:  # on_success (default)
            if not prior_had_failure:
                result.append(job)
    return result


def default_worker(
    job: JobConfig,
    executor: JobExecutor,
    job_dir: Path,
) -> list[RunResult]:
    """Module-level worker: run one job, return its history."""
    ctx = executor.build_context(job, job_dir=job_dir)
    executor.execute_job(ctx=ctx)
    return executor.job_history


def with_dotenv_variables(job: JobConfig, dotenv_vars: dict[str, str]) -> JobConfig:
    """Return *job* with upstream dotenv values added below its own variables.

    The values are data, not references, so they are escaped against expansion.
    """
    literals = {name: escape_references(value) for name, value in dotenv_vars.items()}
    return dataclasses.replace(job, variables={**literals, **job.variables})


def report_manual_skip(job: JobConfig) -> None:
    """Tell the user a manual job was left out.

    GitLab pauses and shows a Play button; streaming and CI runs cannot wait for
    input, so without this the user is left wondering why the job never ran.
    """
    from bitrab.console import safe_print

    safe_print(f"⚠️  Job '{job.name}' (when: manual) skipped — bitrab does not pause for manual gating.")


def scope_executor_to_worktree(executor: JobExecutor, worktree_path: Path) -> JobExecutor:
    """Return a shallow copy of *executor* whose ``project_dir`` is the worktree.

    ``JobExecutor`` is not a dataclass, but it's a plain container object — a
    shallow copy with a rebound ``project_dir`` is enough to redirect all
    script execution and context building into the worktree.  The variable
    manager's ``project_dir`` is left alone on purpose: dotenv / git metadata
    should still be read from the canonical project root (the worktree shares
    the same commit anyway).

    ``in_worktree`` is set to ``True`` so that the scoped executor activates
    cache restore/save — each worktree is a fresh checkout that has no
    pre-installed dependencies, unlike the shared-filesystem case.
    """
    scoped = copy.copy(executor)
    scoped.project_dir = worktree_path
    scoped.job_history = []  # fresh per-worker history
    scoped.in_worktree = True  # enable cache in fresh worktree checkouts
    return scoped


def worktree_worker(
    job: JobConfig,
    executor: JobExecutor,
    job_dir: Path,
    *,
    inner_worker: Callable[..., list[RunResult]],
    project_dir: str,
    worktree_root: str | None = None,
    completed_jobs: list[str],
    **extra: Any,
) -> tuple[list[RunResult], str]:
    """Parallel worker that isolates execution inside a git worktree.

    The shim owns the full per-job lifecycle so the outer stage runner doesn't
    have to reach into the worktree after it's gone:

    1. Create a detached-HEAD worktree at ``.bitrab/worktrees/<job>/``.
    2. Inject upstream artifacts into the worktree.
    3. Run the underlying worker (default / queue / file) with an executor
       whose ``project_dir`` points at the worktree.
    4. Collect this job's artifacts + dotenv report from the worktree into the
       stable store under the real ``project_dir/.bitrab/artifacts/``.
    5. Remove the worktree — even if the job failed.

    Returns ``(history, worktree_path_str)``.  The path is returned purely for
    diagnostics; artifacts are already copied out by the time the caller sees it.
    """
    pdir = Path(project_dir)
    root = Path(worktree_root) if worktree_root is not None else None
    with job_worktree(pdir, job.name, root=root) as wt_path:
        scoped_executor = scope_executor_to_worktree(executor, wt_path)

        # Upstream artifacts land in the worktree so the job can consume them.
        inject_dependencies(job, pdir, completed_jobs, effective_dir=wt_path)
        dotenv_vars = load_dotenv_reports(job, pdir, completed_jobs)
        if dotenv_vars:
            job = with_dotenv_variables(job, dotenv_vars)

        succeeded = True
        history: list[RunResult] = []
        try:
            history = inner_worker(job, scoped_executor, job_dir, **extra)
        except BaseException:
            succeeded = False
            raise
        finally:
            # Best-effort collection even on failure so ``artifacts: when: always``
            # and ``on_failure`` keep working under worktree isolation.
            try:
                collect_artifacts(job, pdir, succeeded, effective_dir=wt_path)
                collect_dotenv_report(job, pdir, succeeded, effective_dir=wt_path)
            except OSError as exc:
                if succeeded:
                    raise JobExecutionError(f"Job {job.name}: could not store its artifacts: {exc}") from exc
                print(f"⚠️ Failed to collect job outputs for {job.name}: {exc}", file=sys.stderr)

        return history, str(wt_path)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def organize_jobs_by_stage(pipeline: PipelineConfig) -> dict[str, list[JobConfig]]:
    """Group pipeline jobs by their stage."""
    jobs_by_stage: dict[str, list[JobConfig]] = {}
    for job in pipeline.jobs:
        jobs_by_stage.setdefault(job.stage, []).append(job)
    return jobs_by_stage


# ---------------------------------------------------------------------------
# Core engine
# ---------------------------------------------------------------------------


class BaseRunner:
    """Common state and job dispatch for stage and DAG execution.

    The two execution modes differ only in how they decide which jobs may run next.
    Either runs jobs one at a time in this process (:meth:`run_jobs_serial`) or hands
    them to one pool that lives as long as the run (:meth:`start_job` and
    :meth:`finish_jobs`).
    """

    def __init__(
        self,
        job_executor: JobExecutor,
        callbacks: PipelineCallbacks | None = None,
        maximum_degree_of_parallelism: int | None = None,
        mp_ctx: Any = None,
        mutation_config: MutationConfig | None = None,
        parallel_backend: ParallelBackendConfig | None = None,
        worktree_config: WorktreeConfig | None = None,
        fingerprints: FingerprintManager | None = None,
    ) -> None:
        self.job_executor = job_executor
        self.callbacks = callbacks or PipelineCallbacks()
        cpu_cnt = os.cpu_count() or 1
        self.maximum_degree_of_parallelism = (
            cpu_cnt if maximum_degree_of_parallelism is None else max(1, maximum_degree_of_parallelism)
        )
        if mp_ctx is None:
            mp_ctx = mp.get_context("spawn")
        self.mp_ctx = mp_ctx
        self.mutation_config = mutation_config or MutationConfig()
        self.parallel_backend = parallel_backend or ParallelBackendConfig()
        self.worktree_config = worktree_config or WorktreeConfig()
        # Cache the one-time "is this repo worktree-capable?" check so we
        # don't shell out to git per job.
        self.worktrees_available: bool | None = None
        # Tracks names of all jobs that have completed (for artifact injection)
        self.completed_jobs: list[str] = []
        # --incremental fingerprint memoization; None when the feature is off.
        self.fingerprints = fingerprints
        # Created when the first parallel job starts.
        self.pool: ProcessPoolExecutor | ThreadPoolExecutor | None = None
        self.running: dict[Future[Any], JobConfig] = {}
        # Jobs in stages before each job's own, in pipeline order.
        self.earlier_jobs: dict[str, list[str]] = {}
        self.job_order: dict[str, int] = {}

    def execute_pipeline(self, pipeline: PipelineConfig) -> None:
        """Run *pipeline*, raising the first hard failure after everything has settled."""
        clear_interrupt()
        self.earlier_jobs = jobs_in_earlier_stages(pipeline)
        self.job_order = {job.name: index for index, job in enumerate(pipeline.jobs)}
        if self.fingerprints is not None:
            self.fingerprints.prepare(pipeline)
        try:
            self.run_pipeline(pipeline)
        finally:
            # Jobs are still running only if the loop was interrupted or broke.
            if self.running:
                request_interrupt()
            if self.pool is not None:
                self.pool.shutdown(wait=True, cancel_futures=True)
                self.pool = None
            self.running = {}

    def run_pipeline(self, pipeline: PipelineConfig) -> None:
        """Decide what runs when.  Implemented by the execution modes."""
        raise NotImplementedError

    def artifact_sources(self, job: JobConfig) -> list[str]:
        """Return the jobs whose outputs *job* gets when it has no ``dependencies:``.

        This follows from the configuration, never from which jobs happen to have
        finished: with ``needs:`` the needed jobs, otherwise all earlier stages.
        """
        wanted = (
            set(self.earlier_jobs.get(job.name, []))
            if job.needs is None
            else set(job.needs) - set(job.needs_without_artifacts)
        )
        return sorted(wanted.intersection(self.completed_jobs), key=lambda name: self.job_order.get(name, 0))

    def store_outputs(self, job: JobConfig, succeeded: bool) -> Exception | None:
        """Save artifacts and the dotenv report.  Jobs downstream rely on them, so an error counts."""
        if self.job_executor.dry_run:
            return None
        try:
            collect_artifacts(job, self.job_executor.project_dir, succeeded)
            collect_dotenv_report(job, self.job_executor.project_dir, succeeded)
        except OSError as exc:
            return JobExecutionError(f"Job {job.name}: could not store its artifacts: {exc}")
        return None

    def use_worktrees(self) -> bool:
        """Return True if we should create per-job worktrees for parallel jobs."""
        if not self.worktree_config.enabled:
            return False
        if self.job_executor.dry_run:
            return False
        if self.worktrees_available is None:
            self.worktrees_available = can_use_worktrees(self.job_executor.project_dir)
        return self.worktrees_available

    def make_job_dir(self, job: JobConfig) -> Path:
        """Create and return the per-job working directory under ``.bitrab/temp/``."""
        if not self.job_executor.dry_run:
            ensure_bitrab_dir(self.job_executor.project_dir)
        job_dir = self.job_executor.project_dir / ".bitrab" / "temp" / sanitize_job_name(job.name)
        if not self.job_executor.dry_run:
            job_dir.mkdir(parents=True, exist_ok=True)
        return job_dir

    def check_memoized(self, job: JobConfig) -> JobOutcome | None:
        """Return a memoized :class:`JobOutcome` if *job* can be skipped, else None.

        Only active under ``--incremental``.  A hit means the recorded
        fingerprint matches the freshly computed one *and* the job's previous
        outputs are still present in the artifact store, so downstream
        ``dependencies:`` injection keeps working without re-running the job.
        ``--refresh`` and any fingerprint mismatch fall through to a real run.
        """
        if self.fingerprints is None:
            return None
        decision = self.fingerprints.check(job)
        if not decision.hit:
            return None
        return JobOutcome(job=job, success=True, memoized=True)

    def record_fingerprint(self, job: JobConfig, succeeded: bool, mutations: list[str] | None = None) -> None:
        """Record *job*'s fingerprint after a genuine, trustworthy success.

        Never records for failed jobs, dry runs, or jobs that tripped mutation
        detection (their outputs are untrustworthy).
        """
        if self.fingerprints is None or self.job_executor.dry_run:
            return
        if not succeeded or mutations:
            return
        self.fingerprints.record(job)

    def complete_memoized(self, outcome: JobOutcome) -> None:
        """Emit callbacks and bookkeeping for a memoized (skipped) job."""
        cb = self.callbacks
        cb.on_job_start(outcome.job)
        self.completed_jobs.append(outcome.job.name)
        cb.on_job_complete(outcome)

    def make_pool(self) -> ProcessPoolExecutor | ThreadPoolExecutor:
        """Create the executor pool that the backend configuration asks for."""
        max_workers = self.maximum_degree_of_parallelism
        if self.parallel_backend.backend == "thread":
            return ThreadPoolExecutor(max_workers=max_workers)
        interrupt = self.mp_ctx.Event()
        share_interrupt_with_workers(interrupt)
        return ProcessPoolExecutor(
            max_workers=min(max_workers, MAX_PROCESS_WORKERS),
            mp_context=self.mp_ctx,
            initializer=initialize_worker,
            initargs=(interrupt,),
        )

    def has_free_worker(self) -> bool:
        """Return True if another job can start right away."""
        return len(self.running) < self.maximum_degree_of_parallelism

    def settle(
        self, job: JobConfig, error: Exception | None, history: list[RunResult], mutations: list[str]
    ) -> JobOutcome:
        """Turn the result of an executed job into an outcome and announce it."""
        allowed = error is not None and is_failure_allowed(job, error)
        outcome = JobOutcome(
            job=job,
            success=error is None or allowed,
            error=error,
            history=history,
            allowed_failure=allowed,
        )
        self.completed_jobs.append(job.name)
        self.record_fingerprint(job, error is None, mutations)
        self.callbacks.on_job_complete(outcome)
        return outcome

    def run_job_here(self, job: JobConfig) -> JobOutcome:
        """Execute one job in the calling thread."""
        memoized = self.check_memoized(job)
        if memoized is not None:
            self.complete_memoized(memoized)
            return memoized

        cb = self.callbacks
        executor = self.job_executor
        job_dir = self.make_job_dir(job)
        cb.on_job_start(job)
        dotenv_vars: dict[str, str] = {}
        if not executor.dry_run:
            reset_job_outputs(job.name, executor.project_dir)
            sources = self.artifact_sources(job)
            inject_dependencies(job, executor.project_dir, sources)
            dotenv_vars = load_dotenv_reports(job, executor.project_dir, sources)
        writer = cb.make_output_writer(job, job_dir)
        ctx = executor.build_context(job, job_dir=job_dir, output_writer=writer, extra_env=dotenv_vars or None)
        ctx = cb.enrich_context(ctx)

        snap: MutationSnapshot | None = None
        if self.mutation_config.enabled and not executor.dry_run:
            snap = MutationSnapshot(project_dir=executor.project_dir, config=self.mutation_config)
            snap.take()

        history_start = len(executor.job_history)
        error: Exception | None = None
        try:
            executor.execute_job(ctx=ctx)
        except Exception as exc:
            error = exc
        error = self.store_outputs(job, error is None) or error

        mutations: list[str] = []
        if snap is not None:
            mutations = snap.mutations()
            report_mutations(job.name, mutations, writer)
        return self.settle(job, error, executor.job_history[history_start:], mutations)

    def start_job(self, job: JobConfig) -> JobOutcome | None:
        """Hand *job* to the pool.  Returns an outcome only if it did not need to run."""
        memoized = self.check_memoized(job)
        if memoized is not None:
            self.complete_memoized(memoized)
            return memoized

        if self.pool is None:
            self.pool = self.make_pool()
        cb = self.callbacks
        job_dir = self.make_job_dir(job)
        cb.on_job_start(job)
        extra = cb.make_worker_args(job, job_dir)
        worker = cb.get_worker_func() or default_worker
        # Its own history: threads would otherwise append to one shared list, and
        # processes would be sent the output of every job so far.
        executor = copy.copy(self.job_executor)
        executor.job_history = []

        prepared = job
        sources: list[str] = []
        if not executor.dry_run:
            reset_job_outputs(job.name, executor.project_dir)
            sources = self.artifact_sources(job)
        future: Future[Any]
        if self.use_worktrees():
            # worktree_worker injects and collects inside the isolated checkout.
            root = self.worktree_config.root
            future = self.pool.submit(
                worktree_worker,
                job,
                executor,
                job_dir,
                inner_worker=worker,
                project_dir=str(executor.project_dir),
                worktree_root=str(root) if root is not None else None,
                completed_jobs=sources,
                **extra,
            )
        else:
            if not executor.dry_run:
                inject_dependencies(job, executor.project_dir, sources)
                # Baked into the job so that they survive the process boundary.
                dotenv_vars = load_dotenv_reports(job, executor.project_dir, sources)
                if dotenv_vars:
                    prepared = with_dotenv_variables(job, dotenv_vars)
            future = self.pool.submit(worker, prepared, executor, job_dir, **extra)
        self.running[future] = job
        return None

    def finish_jobs(self) -> list[JobOutcome]:
        """Wait briefly for running jobs and settle those that are done."""
        self.callbacks.poll_during_parallel(self.running)
        done, _pending = wait(self.running, timeout=0.05, return_when=FIRST_COMPLETED)
        outcomes: list[JobOutcome] = []
        for future in done:
            job = self.running.pop(future)
            history: list[RunResult] = []
            error: Exception | None = None
            try:
                result = future.result()
                history = result[0] if self.use_worktrees() else result
            except Exception as exc:
                error = exc
            if not self.use_worktrees():
                error = self.store_outputs(job, error is None) or error
            self.job_executor.job_history.extend(history)
            outcomes.append(self.settle(job, error, history, []))
        return outcomes


class StagePipelineRunner(BaseRunner):
    """Execute a pipeline stage-by-stage with pluggable callbacks.

    This class contains all the logic that was previously duplicated across
    ``StageOrchestrator``, ``TUIOrchestrator.execute_pipeline_tui()``, and
    ``TUIOrchestrator.execute_pipeline_ci()``.
    """

    def execute_pipeline(self, pipeline: PipelineConfig) -> None:
        """Run all stages in order, or switch to :class:`DagPipelineRunner` if any job has ``needs:``."""
        if not has_dag_jobs(pipeline):
            super().execute_pipeline(pipeline)
            return
        DagPipelineRunner(
            job_executor=self.job_executor,
            callbacks=self.callbacks,
            maximum_degree_of_parallelism=self.maximum_degree_of_parallelism,
            mp_ctx=self.mp_ctx,
            mutation_config=self.mutation_config,
            parallel_backend=self.parallel_backend,
            worktree_config=self.worktree_config,
            fingerprints=self.fingerprints,
        ).execute_pipeline(pipeline)

    def run_pipeline(self, pipeline: PipelineConfig) -> None:
        """Run stages one after another; jobs within a stage run in parallel."""
        cb = self.callbacks
        cb.on_pipeline_start(pipeline, self.maximum_degree_of_parallelism)

        jobs_by_stage = organize_jobs_by_stage(pipeline)
        success = True
        prior_had_failure = False
        first_error: BaseException | None = None
        has_manual_skipped = False

        try:
            for stage in pipeline.stages:
                if cb.is_cancelled():
                    cb.on_cancelled()
                    success = False
                    return

                all_stage_jobs = jobs_by_stage.get(stage, [])
                stage_jobs = filter_jobs_by_when(all_stage_jobs, prior_had_failure)

                manual_skipped = [j for j in all_stage_jobs if j.when == "manual"]
                if manual_skipped:
                    has_manual_skipped = True
                    for job in manual_skipped:
                        report_manual_skip(job)

                if not stage_jobs:
                    cb.on_stage_skip(stage)
                    continue

                cb.on_stage_start(stage, stage_jobs)
                outcomes = self.run_stage(stage_jobs)
                cb.on_stage_complete(stage, outcomes)

                hard_failures = [o for o in outcomes if not o.success]
                if hard_failures:
                    prior_had_failure = True
                    success = False
                    if first_error is None:
                        first_error = hard_failures[0].error

            if cb.is_cancelled():
                cb.on_cancelled()
                success = False

            if first_error is not None:
                raise first_error
        except BaseException:
            success = False
            raise
        finally:
            if has_manual_skipped and success:
                cb.on_pipeline_awaiting_manual()
            cb.on_pipeline_complete(success)

    def run_stage(self, stage_jobs: list[JobConfig]) -> list[JobOutcome]:
        """Execute all jobs in a single stage, serial or parallel."""
        outcomes: list[JobOutcome] = []
        if self.maximum_degree_of_parallelism == 1 or len(stage_jobs) == 1:
            for job in stage_jobs:
                if self.callbacks.is_cancelled():
                    break
                outcomes.append(self.run_job_here(job))
                if not outcomes[-1].success:
                    break  # stop stage on first hard failure
            return outcomes

        waiting = deque(stage_jobs)
        while waiting or self.running:
            if self.callbacks.is_cancelled():
                waiting.clear()
            while waiting and self.has_free_worker():
                outcome = self.start_job(waiting.popleft())
                if outcome is not None:
                    outcomes.append(outcome)
            if self.running:
                outcomes.extend(self.finish_jobs())
        return outcomes


# ---------------------------------------------------------------------------
# DAG helpers
# ---------------------------------------------------------------------------


def has_dag_jobs(pipeline: PipelineConfig) -> bool:
    """Return True if any job in the pipeline declares ``needs:``."""
    return any(job.needs is not None for job in pipeline.jobs)


def jobs_in_earlier_stages(pipeline: PipelineConfig) -> dict[str, list[str]]:
    """Map each job name to the names of all jobs in strictly earlier stages."""
    jobs_by_stage = organize_jobs_by_stage(pipeline)
    earlier: list[str] = []
    result: dict[str, list[str]] = {}
    for stage in pipeline.stages:
        names = [job.name for job in jobs_by_stage.get(stage, [])]
        result.update({name: list(earlier) for name in names})
        earlier.extend(names)
    return result


def dag_job_is_runnable(job: JobConfig, earlier: list[str], failed: set[str], blocked: set[str]) -> bool:
    """Decide whether a job whose dependencies have all settled should run.

    A job with ``needs:`` answers only for the jobs it names, and does not run if
    any of them was itself skipped.  Other jobs answer for all earlier stages.
    """
    if job.when == "always":
        return True
    upstream_failed = any(name in failed for name in (earlier if job.needs is None else job.needs))
    if job.when == "on_failure":
        return upstream_failed
    return not upstream_failed and not any(name in blocked for name in job.needs or [])


def build_dag(pipeline: PipelineConfig) -> TopologicalSorter[str]:
    """Build a TopologicalSorter from pipeline jobs.

    Mixed mode: jobs without ``needs:`` get synthetic dependencies on every job
    in all prior stages, preserving stage ordering.  Jobs with ``needs:`` only
    depend on the explicitly listed jobs (ignoring stages).
    """
    jobs_by_stage = organize_jobs_by_stage(pipeline)
    # Build a set of jobs in each stage, ordered by pipeline.stages
    prior_stage_jobs: list[str] = []

    ts: TopologicalSorter[str] = TopologicalSorter()
    for stage in pipeline.stages:
        stage_jobs = jobs_by_stage.get(stage, [])
        for job in stage_jobs:
            if job.needs is not None:
                # Explicit DAG dependencies — ignore stage ordering
                ts.add(job.name, *job.needs)
            else:
                # Stage-based ordering: depend on all jobs from prior stages
                if prior_stage_jobs:
                    ts.add(job.name, *prior_stage_jobs)
                else:
                    ts.add(job.name)
        # Accumulate prior stage jobs for next iteration
        prior_stage_jobs.extend(j.name for j in stage_jobs)

    return ts


# ---------------------------------------------------------------------------
# DAG Pipeline Runner
# ---------------------------------------------------------------------------


def report_mutations(job_name: str, changed: list[str], writer: Any) -> None:
    """Emit a warning for each unexpected mutation detected after a job ran."""
    from bitrab.console import safe_print

    if changed:
        printer = (lambda msg: safe_print(msg, file=writer)) if writer else safe_print
        printer(f"⚠️  [mutation] Job '{job_name}' modified {len(changed)} unexpected file(s):")
        for path in changed:
            printer(f"   • {path}")
        printer("   If these are intentional, add the pattern(s) to [tool.bitrab.mutation] whitelist in pyproject.toml")


class StageProgress:
    """Derives stage callbacks for a DAG, where several stages can be active at once.

    A stage starts with its first job and completes when its last job has settled.
    """

    def __init__(self, pipeline: PipelineConfig, callbacks: PipelineCallbacks) -> None:
        self.callbacks = callbacks
        self.jobs = organize_jobs_by_stage(pipeline)
        self.unsettled = {stage: {job.name for job in jobs} for stage, jobs in self.jobs.items()}
        self.started: set[str] = set()
        self.outcomes: dict[str, list[JobOutcome]] = {stage: [] for stage in self.jobs}

    def starting(self, job: JobConfig) -> None:
        """Note that *job* is about to run."""
        if job.stage not in self.started:
            self.started.add(job.stage)
            due = [other for other in self.jobs[job.stage] if other.when not in {"never", "manual"}]
            self.callbacks.on_stage_start(job.stage, due)

    def settled(self, job: JobConfig, outcome: JobOutcome | None = None) -> None:
        """Note that *job* finished with *outcome*, or will not run."""
        self.unsettled[job.stage].discard(job.name)
        if outcome is not None:
            self.outcomes[job.stage].append(outcome)
        if self.unsettled[job.stage]:
            return
        if job.stage in self.started:
            self.callbacks.on_stage_complete(job.stage, self.outcomes[job.stage])
        else:
            self.callbacks.on_stage_skip(job.stage)


class DagPipelineRunner(BaseRunner):
    """Execute a pipeline based on ``needs:`` dependencies.

    Each job starts as soon as its own dependencies have settled and a worker is
    free.  Jobs that become ready together start in pipeline order.
    """

    def run_pipeline(self, pipeline: PipelineConfig) -> None:
        """Run all jobs respecting DAG dependencies."""
        cb = self.callbacks
        cb.on_pipeline_start(pipeline, self.maximum_degree_of_parallelism)
        jobs = {job.name: job for job in pipeline.jobs}
        progress = StageProgress(pipeline, cb)
        failed: set[str] = set()
        blocked: set[str] = set()  # jobs that were due but never ran
        ready: list[tuple[int, str]] = []
        has_manual_skipped = False
        first_error: BaseException | None = None
        success = False

        try:
            sorter = build_dag(pipeline)
            sorter.prepare()  # raises CycleError

            while sorter.is_active():
                # Jobs that will not run settle at once and may release others.
                names = sorter.get_ready()
                for name in names:
                    job = jobs.get(name)
                    if job is None:  # needs a job that is not in this pipeline
                        sorter.done(name)
                        continue
                    if job.when == "manual":
                        has_manual_skipped = True
                        report_manual_skip(job)
                    elif job.when != "never" and dag_job_is_runnable(job, self.earlier_jobs[name], failed, blocked):
                        heapq.heappush(ready, (self.job_order[name], name))
                        continue
                    if job.when != "never":  # excluded by rules: nothing waits for it
                        blocked.add(name)
                    progress.settled(job)
                    sorter.done(name)
                if names and sorter.is_active():
                    continue

                outcomes: list[JobOutcome] = []
                cancelled = cb.is_cancelled()
                hold = cancelled or (self.parallel_backend.dag_batches and bool(self.running))
                while ready and not hold and self.has_free_worker():
                    job = jobs[heapq.heappop(ready)[1]]
                    progress.starting(job)
                    if self.maximum_degree_of_parallelism == 1:
                        outcomes.append(self.run_job_here(job))
                        break
                    outcome = self.start_job(job)
                    if outcome is not None:
                        outcomes.append(outcome)
                if self.running:
                    outcomes.extend(self.finish_jobs())
                elif cancelled:
                    break

                for outcome in outcomes:
                    if not outcome.success:
                        failed.add(outcome.job.name)
                        first_error = first_error or outcome.error
                    progress.settled(outcome.job, outcome)
                    sorter.done(outcome.job.name)

            if cb.is_cancelled():
                cb.on_cancelled()
            elif first_error is None:
                success = True
            if first_error is not None:
                raise first_error
        finally:
            if has_manual_skipped and success:
                cb.on_pipeline_awaiting_manual()
            cb.on_pipeline_complete(success)
