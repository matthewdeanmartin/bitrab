"""Timing, process control and reporting, checked with real shells.

Time limits are generous: each one sits far below what the old behaviour needed,
not close to what the new behaviour takes.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from bitrab.exceptions import GitlabRunnerError, JobCancelledError, JobExecutionError, JobTimeoutError
from bitrab.execution.artifacts import inject_dependencies
from bitrab.execution.shell import run_bash
from bitrab.execution.stage_runner import StagePipelineRunner
from bitrab.folder import list_runs
from bitrab.models.pipeline import JobConfig
from bitrab.mutation import ParallelBackendConfig, load_parallel_config
from bitrab.plan import LocalGitLabRunner, PipelineProcessor, parse_needs


def run(root: Path, config: str, **options) -> float:
    """Run *config* in *root* with four threads and return how long it took."""
    (root / ".gitlab-ci.yml").write_text(textwrap.dedent(config), encoding="utf-8")
    options = {"maximum_degree_of_parallelism": 4, "parallel_backend": "thread", **options}
    started = time.monotonic()
    try:
        LocalGitLabRunner(root).run_pipeline(**options)
    finally:
        elapsed = time.monotonic() - started
    return elapsed


class Recorder:
    """A writer that remembers when each piece of text arrived."""

    def __init__(self) -> None:
        self.writes: list[tuple[float, str]] = []

    def write(self, text: str) -> None:
        self.writes.append((time.monotonic(), text))

    def flush(self) -> None:
        pass

    def arrival(self, text: str) -> float:
        return next(at for at, written in self.writes if text in written)


# --- output -----------------------------------------------------------------


def test_output_is_live() -> None:
    recorder = Recorder()
    run_bash("echo first; sleep 1; echo second", stdout_target=recorder)
    assert recorder.arrival("second") - recorder.arrival("first") > 0.5


@pytest.mark.parametrize("mode", ["stream", "capture"])
def test_output_decoding(mode: str) -> None:
    script = r"""printf 'ok \xe2\x9c\x9d\xc2\x81\n'; printf 'bad \xff byte\n'; printf 'a\r\nno newline'"""
    result = run_bash(script, mode=mode, stdout_target=Recorder(), force_color=False)
    assert result.stdout == "ok \u271d\x81\nbad \ufffd byte\na\nno newline"


def test_output_does_not_depend_on_the_locale() -> None:
    code = r"""from bitrab.execution.shell import run_bash
result = run_bash(r"printf '\xe2\x9c\x9d\xc2\x81'; echo \xe9 | cat >/dev/null; exit 4", mode="capture", check=False)
print(ascii(result.stdout), result.returncode)"""
    env = {**os.environ, "PYTHONUTF8": "0", "LC_ALL": "C"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == r"'\u271d\x81' 4"


def test_large_output_without_newlines() -> None:
    assert len(run_bash("head -c 3000000 /dev/zero | tr '\\0' x", mode="capture").stdout) == 3_000_000


def test_broken_output_target_does_not_break_the_job() -> None:
    class Closed(Recorder):
        def write(self, text: str) -> None:
            raise ValueError("I/O operation on closed file")

    assert run_bash("seq 1 50000; exit 3", stdout_target=Closed(), check=False).returncode == 3


# --- process control --------------------------------------------------------


def assert_stays_away(path: Path, seconds: float) -> None:
    """Fail if a process that should be dead creates *path*."""
    time.sleep(seconds)
    assert not path.exists()


def test_timeout_stops_children(tmp_path: Path) -> None:
    started = time.monotonic()
    with pytest.raises(JobTimeoutError):
        run_bash("bash -c 'sleep 3; touch late' & sleep 20", cwd=tmp_path, mode="capture", timeout=1)
    assert time.monotonic() - started < 8
    assert_stays_away(tmp_path / "late", 3)


def test_background_processes_end_with_the_script(tmp_path: Path) -> None:
    started = time.monotonic()
    result = run_bash(
        "(sleep 15; touch late) & (sleep 3; touch quiet) >/dev/null 2>&1 & echo done", cwd=tmp_path, mode="capture"
    )
    assert result.stdout == "done\n"
    assert time.monotonic() - started < 8
    assert_stays_away(tmp_path / "quiet", 3)


def test_output_of_a_process_substitution_is_not_cut_off() -> None:
    assert run_bash("echo logged > >(sleep 0.3; cat)", mode="capture").stdout == "logged\n"


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM to react to")
def test_processes_get_a_chance_to_clean_up(tmp_path: Path) -> None:
    script = "trap 'touch cleaned; exit 1' TERM; while true; do sleep 0.1; done"
    with pytest.raises(JobTimeoutError):
        run_bash(script, cwd=tmp_path, mode="capture", timeout=1)
    assert (tmp_path / "cleaned").exists()


def test_cancel_stops_a_running_script() -> None:
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(JobCancelledError):
        run_bash("sleep 20", mode="capture", cancelled=cancel.is_set)
    assert time.monotonic() - started < 8


@pytest.mark.parametrize("backend", ["thread", "process"])
def test_cancelling_one_job_leaves_the_others_alone(tmp_path: Path, backend: str) -> None:
    from bitrab.tui.orchestrator import TUIOrchestrator

    config = {
        "stuck": {"script": ["touch started", "sleep 30"], "retry": 2},
        "fine": {"script": ["sleep 2", "touch fine"]},
    }
    runner = LocalGitLabRunner(tmp_path)
    (tmp_path / ".gitlab-ci.yml").write_text(json.dumps(config), encoding="utf-8")
    pipeline = PipelineProcessor().process_config(config)

    class App:
        """Stands in for the Textual app."""

        def call_from_thread(self, function, *args):
            function(*args)

        def __getattr__(self, _name):
            return lambda *args: None

    from bitrab.execution.job import JobExecutor
    from bitrab.execution.variables import VariableManager

    executor = JobExecutor(VariableManager(project_dir=tmp_path), project_dir=runner.base_path)
    orchestrator = TUIOrchestrator(executor, 2, parallel_backend=ParallelBackendConfig(backend=backend))

    def cancel_when_started() -> None:
        while not (tmp_path / "started").exists():
            time.sleep(0.05)
        orchestrator.cancel_job("stuck")

    threading.Thread(target=cancel_when_started, daemon=True).start()
    started = time.monotonic()
    with pytest.raises(JobCancelledError):
        orchestrator.execute_pipeline_tui(pipeline, App())
    assert time.monotonic() - started < 20
    assert (tmp_path / "fine").exists()


@pytest.mark.parametrize("backend", ["thread", "process"])
def test_quitting_the_tui_stops_running_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    from bitrab.tui.app import PipelineApp

    async def quit_when_started(pilot) -> None:
        while not (tmp_path / "started").exists():
            await pilot.pause(0.05)
        await pilot.press("q")

    headless_run = PipelineApp.run
    monkeypatch.setattr(PipelineApp, "run", lambda app: headless_run(app, headless=True, auto_pilot=quit_when_started))
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="Pipeline failed"):
        run(
            tmp_path,
            'a: {script: ["touch started", "sleep 30"]}\nb: {script: ["sleep 30"]}',
            use_tui=True,
            parallel_backend=backend,
        )
    assert time.monotonic() - started < 20
    assert [record.success for record in list_runs(tmp_path)] == [False]


@pytest.mark.parametrize("backend", ["thread", "process"])
def test_tui_runs_a_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    """On POSIX the TUI could not start worker processes at all, and showed nothing."""
    from bitrab.tui.app import PipelineApp

    headless_run = PipelineApp.run
    monkeypatch.setattr(PipelineApp, "run", lambda app: headless_run(app, headless=True))
    run(
        tmp_path,
        'a: {script: ["touch a"]}\nb: {script: ["touch b"]}',
        use_tui=True,
        parallel_backend=backend,
        exit_on_completion=True,
    )
    assert (tmp_path / "a").exists()
    assert (tmp_path / "b").exists()


def test_tui_shows_internal_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bitrab.tui.app import PipelineApp
    from bitrab.tui.orchestrator import TUIOrchestrator

    def break_down(*_args) -> None:
        raise OSError("no more handles")

    headless_run = PipelineApp.run
    monkeypatch.setattr(PipelineApp, "run", lambda app: headless_run(app, headless=True))
    monkeypatch.setattr(TUIOrchestrator, "execute_pipeline_tui", break_down)
    with pytest.raises(OSError, match="no more handles"):
        run(tmp_path, 'a: {script: ["true"]}', use_tui=True)


INTERRUPT_CONFIG = """
a: {retry: 2, script: ["touch a", "sleep 6", "touch late"], after_script: ["touch after"]}
b: {retry: 2, script: ["touch b", "sleep 6", "touch late"]}
c: {script: ["touch c"]}
"""


@pytest.mark.skipif(os.name == "nt", reason="A test cannot send Ctrl-C to one process on Windows")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("options", [["--serial"], ["--parallel-backend", "thread"], ["--parallel-backend", "process"]])
def test_interrupting_bitrab_leaves_nothing_behind(tmp_path: Path, signum: int, options: list[str]) -> None:
    (tmp_path / ".gitlab-ci.yml").write_text(INTERRUPT_CONFIG, encoding="utf-8")
    command = [sys.executable, "-m", "bitrab", "run", "--no-tui", "-j", "2", *options]
    env = {key: value for key, value in os.environ.items() if key != "CI"}
    process = subprocess.Popen(
        command, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    last = "a" if options == ["--serial"] else "b"
    deadline = time.monotonic() + 20
    while not (tmp_path / last).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    interrupted_at = time.monotonic()
    process.send_signal(signum)
    output, _ = process.communicate(timeout=20)
    assert time.monotonic() - interrupted_at < 5, output
    assert process.returncode == 130, output
    assert "Traceback" not in output
    assert "Attempt 2" not in output
    assert_stays_away(tmp_path / "late", 6.5)
    assert not (tmp_path / "c").exists()
    assert not (tmp_path / "after").exists()
    assert [record.success for record in list_runs(tmp_path)] == [False]


# --- after_script -----------------------------------------------------------


@pytest.mark.parametrize(("command", "status"), [("true", "success"), ("exit 1", "failed"), ("sleep 20", "failed")])
def test_after_script_always_runs_and_knows_the_status(tmp_path: Path, command: str, status: str) -> None:
    config = f"""
        j: {{timeout: 2, script: ["{command}"], after_script: ['echo "$CI_JOB_STATUS" >> status.txt']}}
        """
    if status == "success":
        run(tmp_path, config)
    else:
        with pytest.raises(JobExecutionError):
            run(tmp_path, config)
    assert (tmp_path / "status.txt").read_text(encoding="utf-8").split() == [status]


def test_after_script_cannot_fail_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bitrab.execution.job.AFTER_SCRIPT_TIMEOUT_SECONDS", 1.0)
    run(
        tmp_path,
        """
        slow: {timeout: 1, script: ["true"], after_script: ["sleep 20"]}
        broken: {script: ["true"], after_script: ["exit 9"]}
        """,
    )


# --- scheduling -------------------------------------------------------------


def test_dag_jobs_do_not_wait_for_unrelated_ones(tmp_path: Path) -> None:
    elapsed = run(
        tmp_path,
        """
        stages: [a, b, c]
        slow: {stage: a, script: ["sleep 4"]}
        quick: {stage: a, script: ["true"]}
        second: {stage: b, needs: [quick], script: ["sleep 2"]}
        third: {stage: c, needs: [second], script: ["sleep 2"]}
        """,
    )
    assert elapsed < 7  # batches need 8


def test_batch_scheduler_is_still_available(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.bitrab]\ndag_scheduler = "batch"\n', encoding="utf-8")
    assert load_parallel_config(tmp_path).dag_batches
    run(
        tmp_path,
        """
        stages: [a, b]
        slow: {stage: a, script: ["sleep 1", "touch undeclared"]}
        quick: {stage: a, script: ["true"]}
        sloppy: {stage: b, needs: [quick], script: ["test -e undeclared"]}
        """,
    )


def test_empty_needs_starts_immediately_and_ignores_failures(tmp_path: Path) -> None:
    with pytest.raises(JobExecutionError, match="broken"):
        run(
            tmp_path,
            """
            stages: [a, b]
            broken: {stage: a, script: ["sleep 1", "touch over", "exit 1"]}
            eager: {stage: b, needs: [], script: ["test ! -e over", "touch eager"]}
            patient: {stage: b, script: ["touch patient"]}
            """,
        )
    assert (tmp_path / "eager").exists()
    assert not (tmp_path / "patient").exists()


def test_serial_dag_runs_ready_jobs_in_pipeline_order(tmp_path: Path) -> None:
    run(
        tmp_path,
        """
        stages: [a, b, c]
        c1: {stage: c, needs: [a1], script: ["echo c1 >> order"]}
        a1: {stage: a, script: ["echo a1 >> order"]}
        b1: {stage: b, needs: [a1], script: ["echo b1 >> order"]}
        a2: {stage: a, script: ["echo a2 >> order"]}
        """,
        maximum_degree_of_parallelism=1,
    )
    assert (tmp_path / "order").read_text(encoding="utf-8").split()[0] == "a1"
    assert sorted((tmp_path / "order").read_text(encoding="utf-8").split()) == ["a1", "a2", "b1", "c1"]


def test_one_pool_serves_all_stages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[int] = []
    make_pool = StagePipelineRunner.make_pool
    monkeypatch.setattr(StagePipelineRunner, "make_pool", lambda self: created.append(1) or make_pool(self))
    stages = "\n".join(f"x{n}: {{stage: s{n}, script: [a]}}\ny{n}: {{stage: s{n}, script: [a]}}" for n in range(3))
    run(tmp_path, f"stages: [s0, s1, s2]\n{stages}", dry_run=True)
    assert created == [1]


def test_never_more_jobs_than_workers(tmp_path: Path) -> None:
    script = '["mkdir busy.$CI_JOB_NAME", "ls -d busy.* | wc -l >> counts", "sleep 0.3", "rmdir busy.$CI_JOB_NAME"]'
    run(tmp_path, "\n".join(f"j{n}: {{script: {script}}}" for n in range(6)), maximum_degree_of_parallelism=2)
    counts = [int(line) for line in (tmp_path / "counts").read_text(encoding="utf-8").split()]
    assert len(counts) == 6
    assert max(counts) <= 2


def test_resource_group_waits_do_not_deadlock(tmp_path: Path) -> None:
    run(
        tmp_path,
        """
        one: {resource_group: db, script: ["sleep 0.5"]}
        two: {resource_group: db, script: ["sleep 0.5"]}
        free: {script: ["touch free"]}
        """,
        maximum_degree_of_parallelism=2,
    )
    assert (tmp_path / "free").exists()


def test_history_holds_each_job_once(tmp_path: Path) -> None:
    """With threads, every job used to double the history; about 30 jobs exhausted memory."""
    (tmp_path / ".gitlab-ci.yml").write_text(
        "".join(f"j{n}: {{script: ['true']}}\n" for n in range(24)), encoding="utf-8"
    )
    runner = LocalGitLabRunner(tmp_path)
    runner.run_pipeline(parallel_backend="thread", maximum_degree_of_parallelism=4)
    assert runner.job_executor is not None
    assert len(runner.job_executor.job_history) == 24


# --- artifacts in a DAG -----------------------------------------------------


def test_needs_decides_which_artifacts_a_job_gets(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(tmp_path), *identity, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    outputs = "artifacts: {paths: ['*.txt'], reports: {dotenv: d.env}}"
    run(
        tmp_path,
        f"""
        stages: [a, b, c]
        one: {{stage: a, script: ["echo 1 > one.txt", "echo ONE=1 > d.env"], {outputs}}}
        two: {{stage: a, script: ["echo 2 > two.txt", "echo TWO=2 > d.env"], {outputs}}}
        late:
          stage: b
          needs: [one, {{job: two, artifacts: false}}]
          script: ['echo "$(ls *.txt) ONE=$ONE TWO=$TWO" > seen.log']
          artifacts: {{paths: [seen.log]}}
        """,
        use_worktrees=True,
    )
    seen = (tmp_path / ".bitrab" / "artifacts" / "late" / "seen.log").read_text(encoding="utf-8")
    assert seen.split() == ["one.txt", "ONE=1", "TWO="]


def test_needs_parsing() -> None:
    assert parse_needs(None) == (None, [])
    assert parse_needs([]) == ([], [])
    raw = ["a", {"job": "b", "artifacts": False}, {"job": "x", "project": "g/p"}, {"pipeline": "$ID", "job": "y"}]
    assert parse_needs(raw) == (["a", "b"], ["b"])


def test_injection_leaves_identical_files_alone(tmp_path: Path) -> None:
    stored = tmp_path / ".bitrab" / "artifacts" / "build" / "out.txt"
    stored.parent.mkdir(parents=True)
    stored.write_text("data", encoding="utf-8")
    job = JobConfig(name="j")
    inject_dependencies(job, tmp_path, ["build"])
    target = tmp_path / "out.txt"
    target.chmod(0o444)  # copying over it again would raise
    inject_dependencies(job, tmp_path, ["build"])
    target.chmod(0o644)
    target.write_text("changed since", encoding="utf-8")
    inject_dependencies(job, tmp_path, ["build"])
    assert target.read_text(encoding="utf-8") == "data"


# --- reporting --------------------------------------------------------------


@pytest.mark.parametrize("ci_mode", [False, True])
def test_failed_run_prints_a_summary_and_keeps_its_log(tmp_path: Path, capsys, ci_mode: bool) -> None:
    with pytest.raises(JobExecutionError):
        run(tmp_path, 'bad: {script: ["exit 1"]}\ngood: {script: ["true"]}', ci_mode=ci_mode)
    assert "[FAIL] bad" in capsys.readouterr().out
    assert [record.success for record in list_runs(tmp_path)] == [False]


def test_cyclic_needs_fail_cleanly(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cycle"):
        run(tmp_path, "a: {needs: [b], script: [x]}\nb: {needs: [a], script: [x]}")
    assert [record.success for record in list_runs(tmp_path)] == [False]


def test_ci_mode_prints_every_log_once_with_its_own_stage(tmp_path: Path, capsys) -> None:
    run(
        tmp_path,
        """
        stages: [a, b]
        ja: {stage: a, script: ["echo out-$CI_JOB_NAME"]}
        jb: {stage: b, needs: [ja], script: ["echo out-$CI_JOB_NAME"]}
        jc: {stage: a, needs: [ja], script: ["echo out-$CI_JOB_NAME"]}
        meh: {stage: a, allow_failure: true, script: ["exit 1"]}
        """,
        ci_mode=True,
    )
    out = capsys.readouterr().out
    for name, stage in (("ja", "a"), ("jb", "b"), ("jc", "a")):
        assert out.count(f"out-{name}") == 1
        assert out.count(f"✅ Job: {name} (stage: {stage})") == 1
    assert "⚠️ Job: meh" in out
    assert out.count("🎯 Stage: a") == 1


# --- serial locally, parallel in CI -----------------------------------------


def test_parallel_option_overrides_serial_in_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.bitrab]\nserial = true\n", encoding="utf-8")
    config = 'a: {script: ["touch a", "sleep 1", "test -e b"]}\nb: {script: ["touch b", "sleep 1", "test -e a"]}'
    (tmp_path / ".gitlab-ci.yml").write_text(config, encoding="utf-8")
    command = [sys.executable, "-m", "bitrab", "run", "--no-tui", "--parallel-backend", "thread"]
    assert (
        "Serial mode"
        in subprocess.run(command, cwd=tmp_path, capture_output=True, encoding="utf-8", check=False).stdout
    )
    for mark in ("a", "b"):
        (tmp_path / mark).unlink(missing_ok=True)
    assert subprocess.run([*command, "-j", "2"], cwd=tmp_path, capture_output=True, check=False).returncode == 0


def test_unknown_needs_still_reject_bad_stage() -> None:
    with pytest.raises(GitlabRunnerError):
        PipelineProcessor().process_config({"stages": ["a"], "j": {"stage": "b", "needs": [], "script": ["x"]}})
