"""TUI-aware pipeline orchestrator.

Runs jobs in parallel via ProcessPoolExecutor, routing output through a
multiprocessing.Manager().Queue() so the Textual app can display per-job logs.

For CI mode (no TUI), jobs write to per-job log files and each file is printed
to stdout when its job ends.

Both modes are thin callback wrappers around :class:`StagePipelineRunner`.
"""

from __future__ import annotations

import contextlib
import multiprocessing as mp
import os
import queue
import sys
import threading
import time
from multiprocessing import resource_tracker
from pathlib import Path
from queue import Empty
from typing import TYPE_CHECKING, Any

from bitrab.console import safe_print
from bitrab.execution.events import EventCollector
from bitrab.execution.fingerprint import FingerprintManager
from bitrab.execution.job import JobExecutor
from bitrab.execution.shell import RunResult, TextWriter
from bitrab.execution.stage_runner import JobOutcome, PipelineCallbacks, StagePipelineRunner, WorkerFunc
from bitrab.models.pipeline import JobConfig, PipelineConfig
from bitrab.mutation import MutationConfig, ParallelBackendConfig, WorktreeConfig
from bitrab.utils import sanitize_job_name

if TYPE_CHECKING:
    from bitrab.tui.app import PipelineApp


# ---------------------------------------------------------------------------
# Queue-based writer (must be module-level for pickling)
# ---------------------------------------------------------------------------


class QueueWriter:
    """File-like object that puts text into a multiprocessing Manager Queue.

    Must be at module level (not nested) to be picklable under spawn context.
    """

    def __init__(self, output_queue: Any, job_name: str) -> None:
        self.queue = output_queue
        self.job_name = job_name

    def write(self, s: str) -> None:
        """Write text to the queue."""
        if s:
            self.queue.put((self.job_name, s))

    def flush(self) -> None:
        """No-op flush to satisfy IO protocol."""


# ---------------------------------------------------------------------------
# Picklable worker functions (module-level)
# ---------------------------------------------------------------------------


def run_single_job_queued(
    job: JobConfig,
    executor: JobExecutor,
    job_dir: Path,
    output_queue: Any = None,
) -> list[RunResult]:
    """Worker function: runs one job, writes all output to the shared queue.

    Sends (job_name, text) tuples while running, then (job_name, None) as sentinel.
    """
    writer = QueueWriter(output_queue, job.name)
    try:
        ctx = executor.build_context(job, job_dir=job_dir, output_writer=writer)
        executor.execute_job(ctx=ctx)
    finally:
        output_queue.put((job.name, None))  # sentinel: job done
    return executor.job_history


def run_single_job_file(
    job: JobConfig,
    executor: JobExecutor,
    job_dir: Path,
    log_path: Any = None,
) -> list[RunResult]:
    """Worker function for CI mode: writes output to a file instead of a queue."""
    job_dir.mkdir(parents=True, exist_ok=True)
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as fh:
        ctx = executor.build_context(job, job_dir=job_dir, output_writer=fh)
        executor.execute_job(ctx=ctx)
    return executor.job_history


# ---------------------------------------------------------------------------
# TUI callbacks
# ---------------------------------------------------------------------------


class TUICallbacks(PipelineCallbacks):
    """Callbacks that route status updates to the Textual app."""

    def __init__(
        self,
        app: PipelineApp,
        output_queue: Any,
        cancel_event: threading.Event,
        backend_label: str = "",
    ) -> None:
        self.app = app
        self.output_queue = output_queue
        self.cancel_event = cancel_event
        self.backend_label = backend_label
        self.active_jobs: set[str] = set()
        self.serial_drain_stop: threading.Event | None = None
        self.serial_drain_thread: threading.Thread | None = None

    def on_stage_start(self, stage: str, jobs: list[JobConfig]) -> None:
        self.app.call_from_thread(self.app.update_stage_status, stage, len(jobs), self.backend_label)

    def on_job_start(self, job: JobConfig) -> None:
        from bitrab.tui.app import JobStatusChanged

        self.app.call_from_thread(self.app.post_message, JobStatusChanged(job.name, "running"))
        self.active_jobs.add(job.name)
        self.start_serial_drain()

    def start_serial_drain(self) -> None:
        """Start a background thread that continuously drains the output queue.

        Only one drain thread runs at a time; starting a second is a no-op.
        Used during serial job execution where poll_during_parallel is never called.
        """
        if self.serial_drain_thread is not None and self.serial_drain_thread.is_alive():
            return
        self.serial_drain_stop = threading.Event()
        stop = self.serial_drain_stop

        def drain_loop() -> None:
            from bitrab.tui.app import JobOutput

            while not stop.is_set():
                try:
                    while True:
                        job_name, text = self.output_queue.get(timeout=0.02)
                        if text is not None:
                            self.app.call_from_thread(self.app.post_message, JobOutput(job_name, text))
                except Empty:
                    pass
                except RuntimeError:
                    return  # the app has been closed

        self.serial_drain_thread = threading.Thread(target=drain_loop, daemon=True)
        self.serial_drain_thread.start()

    def stop_serial_drain(self) -> None:
        if self.serial_drain_stop is not None:
            self.serial_drain_stop.set()
        if self.serial_drain_thread is not None:
            self.serial_drain_thread.join(timeout=0.5)
        self.serial_drain_stop = None
        self.serial_drain_thread = None

    def on_job_complete(self, outcome: JobOutcome) -> None:
        from bitrab.tui.app import JobStatusChanged

        self.stop_serial_drain()
        if outcome.memoized:
            status = "cached"
        elif outcome.allowed_failure:
            status = "warned"
        elif outcome.success:
            status = "success"
        else:
            status = "failed"
        self.app.call_from_thread(self.app.post_message, JobStatusChanged(outcome.job.name, status))

    def on_pipeline_awaiting_manual(self) -> None:
        self.app.call_from_thread(self.app.on_pipeline_awaiting_manual)

    def on_pipeline_complete(self, success: bool) -> None:
        if self.cancel_event.is_set():
            self.app.call_from_thread(self.app.on_pipeline_cancelled)
        else:
            self.app.call_from_thread(self.app.on_pipeline_complete, success)

    def on_cancelled(self) -> None:
        self.app.call_from_thread(self.app.on_pipeline_cancelled)

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def make_output_writer(self, job: JobConfig, job_dir: Path) -> TextWriter | None:
        return QueueWriter(self.output_queue, job.name)

    def get_worker_func(self) -> WorkerFunc:
        return run_single_job_queued

    def make_worker_args(self, job: JobConfig, job_dir: Path) -> dict[str, Any]:
        return {"output_queue": self.output_queue}

    def on_stage_complete(self, stage: str, outcomes: list[JobOutcome]) -> None:
        # Drain any remaining queue items after serial execution
        self.drain_remaining()

    def poll_during_parallel(self, futures: dict[Any, JobConfig]) -> None:
        """Drain the output queue while parallel futures are running.

        Bounded in time: a job that never stops printing must not keep the
        scheduler from noticing that other jobs are done.
        """
        from bitrab.tui.app import JobOutput

        stop_at = time.monotonic() + 0.1
        try:
            while time.monotonic() < stop_at:
                job_name, text = self.output_queue.get(timeout=0.02)
                if text is None:
                    self.active_jobs.discard(job_name)
                else:
                    self.app.call_from_thread(self.app.post_message, JobOutput(job_name, text))
        except Empty:
            pass

    def drain_remaining(self) -> None:
        """Drain any remaining items from the output queue."""
        from bitrab.tui.app import JobOutput

        while True:
            try:
                job_name, text = self.output_queue.get_nowait()
                if text is not None:
                    self.app.call_from_thread(self.app.post_message, JobOutput(job_name, text))
            except Empty:
                break


# ---------------------------------------------------------------------------
# CI-file callbacks
# ---------------------------------------------------------------------------


class CIFileCallbacks(PipelineCallbacks):
    """Callbacks that write job output to files and print each file when its job ends.

    Jobs run at the same time but their logs never interleave.
    """

    def __init__(self) -> None:
        self.log_paths: dict[str, Path] = {}
        self.open_writers: dict[str, Any] = {}

    def on_pipeline_start(self, pipeline: PipelineConfig, max_workers: int) -> None:
        safe_print("🚀 Starting pipeline (CI mode: each job's log is printed when it ends)")
        safe_print(f"📋 Stages: {', '.join(pipeline.stages)}")

    def on_pipeline_complete(self, success: bool) -> None:
        if success:
            safe_print("\n🎉 Pipeline completed successfully!")

    def on_stage_start(self, stage: str, jobs: list[JobConfig]) -> None:
        safe_print(f"\n🎯 Stage: {stage} ({len(jobs)} job(s))")

    def on_stage_skip(self, stage: str) -> None:
        safe_print(f"⏭️  Skipping empty stage: {stage}")

    def on_job_start(self, job: JobConfig) -> None:
        safe_print(f"  ▶ {job.name}", flush=True)

    def on_job_complete(self, outcome: JobOutcome) -> None:
        job = outcome.job
        writer = self.open_writers.pop(job.name, None)
        if writer is not None:
            with contextlib.suppress(OSError):
                writer.close()

        if outcome.memoized:
            status = "↷"
        elif outcome.allowed_failure:
            status = "⚠️"
        else:
            status = "✅" if outcome.success else "❌"
        safe_print(f"\n{'=' * 60}")
        safe_print(f"{status} Job: {job.name} (stage: {job.stage})")
        safe_print(f"{'=' * 60}")
        log_path = self.log_paths.get(job.name)
        if outcome.memoized:
            safe_print("(cached — fingerprint unchanged, execution skipped)")
        elif log_path is not None and log_path.exists():
            safe_print(log_path.read_text(encoding="utf-8"))
        else:
            safe_print("(no output)")
        if outcome.error is not None:
            safe_print(f"{status} {outcome.error}")
        sys.stdout.flush()

    def on_stage_complete(self, stage: str, outcomes: list[JobOutcome]) -> None:
        if any(not outcome.success for outcome in outcomes):
            safe_print(f"\n🛑 Failures in stage: {stage}")

    def make_output_writer(self, job: JobConfig, job_dir: Path) -> Any:
        log_path = job_dir / "output.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_paths[job.name] = log_path
        writer = open(log_path, "w", encoding="utf-8")  # noqa: SIM115  # pylint: disable=consider-using-with
        self.open_writers[job.name] = writer
        return writer

    def get_worker_func(self) -> WorkerFunc:
        return run_single_job_file

    def make_worker_args(self, job: JobConfig, job_dir: Path) -> dict[str, Any]:
        log_path = job_dir / "output.log"
        self.log_paths[job.name] = log_path
        return {"log_path": str(log_path)}


# ---------------------------------------------------------------------------
# TUI Orchestrator (preserves original public API)
# ---------------------------------------------------------------------------


class TUIOrchestrator:
    """Pipeline orchestrator that feeds output to the Textual TUI or CI log files.

    Attributes:
        job_executor: The JobExecutor used to run individual jobs.
        maximum_degree_of_parallelism: Max parallel jobs per stage.
    """

    def __init__(
        self,
        job_executor: JobExecutor,
        maximum_degree_of_parallelism: int | None = None,
        mp_ctx: Any = None,
        mutation_config: MutationConfig | None = None,
        parallel_backend: ParallelBackendConfig | None = None,
        worktree_config: WorktreeConfig | None = None,
        fingerprints: FingerprintManager | None = None,
    ) -> None:
        self.job_executor = job_executor
        self.fingerprints = fingerprints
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

        # Cancel/control state
        self.cancel_event: threading.Event = threading.Event()
        # Structured event collector (populated per execution)
        self.event_collector_instance: EventCollector | None = None

    @property
    def event_collector(self) -> EventCollector | None:
        """Access the structured event collector from the last execution."""
        return self.event_collector_instance

    def is_running(self) -> bool:
        """Return True if the pipeline is actively running (not cancelled, not done)."""
        return not self.cancel_event.is_set()

    def reset(self) -> None:
        """Reset orchestrator state for a fresh pipeline run."""
        self.cancel_event.clear()
        self.job_executor.cancelled_jobs = {}

    def cancel_pipeline(self) -> None:
        """Signal the pipeline to stop after the current stage completes."""
        self.cancel_event.set()

    def cancel_job(self, job_name: str) -> None:
        """Ask one running job to stop, along with everything it started."""
        self.job_executor.cancelled_jobs[job_name] = True

    def run_job_inline(self, job: JobConfig, app: PipelineApp) -> None:
        """Run a single job inline in the calling thread (for restart-job)."""
        from bitrab.tui.app import JobOutput, JobStatusChanged

        self.job_executor.cancelled_jobs.pop(job.name, None)
        output_queue: Any = queue.Queue()
        job_dir = self.job_executor.project_dir / ".bitrab" / sanitize_job_name(job.name)
        job_dir.mkdir(parents=True, exist_ok=True)
        app.call_from_thread(app.post_message, JobStatusChanged(job.name, "running"))
        writer = QueueWriter(output_queue, job.name)

        stop_drain = threading.Event()

        def drain_loop() -> None:
            while not stop_drain.is_set():
                try:
                    while True:
                        job_name, text = output_queue.get(timeout=0.02)
                        if text is not None:
                            app.call_from_thread(app.post_message, JobOutput(job_name, text))
                except Empty:
                    pass

        drain_thread = threading.Thread(target=drain_loop, daemon=True)
        drain_thread.start()

        try:
            ctx = self.job_executor.build_context(job, job_dir=job_dir, output_writer=writer)
            self.job_executor.execute_job(ctx=ctx)
            app.call_from_thread(app.post_message, JobStatusChanged(job.name, "success"))
        except Exception:
            app.call_from_thread(app.post_message, JobStatusChanged(job.name, "failed"))
        finally:
            stop_drain.set()
            drain_thread.join(timeout=0.5)
            self.drain_queue_sync(output_queue, app, JobOutput)

    def prepare_for_tui(self) -> None:
        """Start multiprocessing's helper process.  Must be called before the app runs.

        On POSIX, starting worker processes needs this helper, and starting the helper
        needs a real ``sys.stderr``.  Textual replaces that with an object that has no
        file descriptor, so doing it later fails.
        """
        if sys.platform != "win32" and self.parallel_backend.backend == "process":
            resource_tracker.ensure_running()

    def execute_pipeline_tui(self, pipeline: PipelineConfig, app: PipelineApp) -> None:
        """Execute pipeline with live output routed to Textual TUI."""
        use_threads = self.parallel_backend.backend == "thread"

        if use_threads:
            # Threads share memory — a plain queue.Queue avoids the Manager
            # process hop and gives lower-latency streaming to the TUI.
            output_queue: Any = queue.Queue()
            self.job_executor.cancelled_jobs = {}
            mgr = None
        else:
            mgr = self.mp_ctx.Manager()
            output_queue = mgr.Queue()
            self.job_executor.cancelled_jobs = mgr.dict()

        mdop = self.maximum_degree_of_parallelism
        if mdop == 1:
            backend_label = "serial"
        elif use_threads:
            backend_label = f"threads × {mdop}"
        else:
            backend_label = f"processes × {mdop}"

        tui_callbacks = TUICallbacks(app, output_queue, self.cancel_event, backend_label)
        self.event_collector_instance = EventCollector(inner=tui_callbacks)

        try:
            runner = StagePipelineRunner(
                job_executor=self.job_executor,
                callbacks=self.event_collector_instance,
                maximum_degree_of_parallelism=self.maximum_degree_of_parallelism,
                mp_ctx=self.mp_ctx,
                mutation_config=self.mutation_config,
                parallel_backend=self.parallel_backend,
                worktree_config=self.worktree_config,
                fingerprints=self.fingerprints,
            )
            runner.execute_pipeline(pipeline)
        finally:
            if mgr is not None:
                # The proxies die with the manager; restarting a single job still works.
                self.job_executor.cancelled_jobs = {}
                mgr.shutdown()

    def execute_pipeline_ci(self, pipeline: PipelineConfig) -> None:
        """Execute pipeline in CI mode: jobs write to files, printed when done."""
        ci_callbacks = CIFileCallbacks()
        self.event_collector_instance = EventCollector(inner=ci_callbacks)
        runner = StagePipelineRunner(
            job_executor=self.job_executor,
            callbacks=self.event_collector_instance,
            maximum_degree_of_parallelism=self.maximum_degree_of_parallelism,
            mp_ctx=self.mp_ctx,
            mutation_config=self.mutation_config,
            parallel_backend=self.parallel_backend,
            worktree_config=self.worktree_config,
            fingerprints=self.fingerprints,
        )
        try:
            runner.execute_pipeline(pipeline)
        finally:
            safe_print(self.event_collector_instance.summary().format_text())

    def drain_queue_sync(self, output_queue: Any, app: PipelineApp, job_output_cls: Any) -> None:
        """Drain remaining items from queue after single-job inline execution."""
        while True:
            try:
                job_name, text = output_queue.get_nowait()
                if text is not None:
                    app.call_from_thread(app.post_message, job_output_cls(job_name, text))
            except Empty:
                break
