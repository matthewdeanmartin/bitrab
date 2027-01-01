# Scheduling, timeouts and live output

> **Status: done.** All seven steps were implemented. What differs from the plan:
>
> - Workers poll for cancellation every 0.1 s instead of using a registry of process trees. One mechanism now covers
>   Ctrl-C, SIGTERM and cancelling a single job, with every backend (`execution/cancellation.py`).
> - On Windows, the shell is started suspended and resumed once it belongs to its Job Object. Git's `bash.exe` is a
>   launcher that starts the real bash at once, so being blocked on stdin was not enough.
> - Background processes get one second to finish writing output, not half a second.
> - `dag_scheduler = "batch"` restores the old batching as a way back.
> - Also fixed: with the thread backend, every finished job doubled the run history in memory. Around 30 jobs
>   exhausted it.

A work plan for whoever picks this up. It starts from commit `0117db6`, which fixed the
correctness bugs in the same area, so read the "What already changed" section before the code.

Every problem below was reproduced. Times are from a Windows 11 machine; ratios matter more than
absolute numbers.

## Why this matters

Bitrab's main selling point is running GitLab jobs in parallel inside one machine or one CI job to
save minutes. Today the scheduler gives away much of that time, a stuck job ignores its timeout, and
a failed run leaves no log behind.

| # | Problem | Measured | Should be |
|---|---------|----------|-----------|
| 1 | A `needs:` pipeline waits for whole batches of jobs | 17 s | about 8 s |
| 2 | `needs: []` is treated as if `needs:` were absent | 12 s | about 6 s |
| 3 | `timeout: 2` on a job running `sleep 12` | 12.5 s | about 2 s |
| 4 | `sleep 6 &` followed by `echo done` holds the job open | 6.5 s | under 1 s |
| 5 | A slow `after_script` fails a job that had passed | exit 1 | exit 0 |
| 6 | Output arrives in 1024-character blocks, not live | 4 s late | immediately |
| 7 | A failed run prints no summary and saves no log | nothing | both |
| 8 | CI mode with `needs:` loses one job's log and prints another twice | wrong | one log per job |
| 9 | Non-ASCII output can kill the reader thread on Windows with Python 3.11 to 3.14 | lost output | no loss |

Number 9 was simulated on Python 3.15 with `PYTHONUTF8=0`. The rest were observed directly.

## Ground rules

- `CLAUDE.md` says: create no branches, do not commit. Leave the work in the tree.
- Run tools through `uv run`. Do not use a leading underscore to mean "private"; in this repo it only
  marks unused names. Existing underscore names can stay.
- Write the failing test first. End-to-end tests belong next to those in
  `test/test_gitlab_semantics.py`, which has a small `Project` helper for this.
- Time-based tests must compare against a generous bound (a 2 s timeout should finish in under 6 s
  where the old code needed 20 s). Tight bounds will flake in CI.
- Do the steps in order. Each one leaves the suite green and is useful without the next.

## What already changed in `0117db6`

These affect the code you will edit:

- Jobs share the project directory by default. Worktrees are opt-in.
- `run_bash` starts `bash -c BOOTSTRAP`, which reads the whole script from stdin and only then
  evaluates it with stdin closed. **Nothing in the script runs until stdin is closed.** Step 2 relies
  on that.
- `before_script` and `script` go to one `run_bash` call. `after_script` is a separate one.
- `interrupt_requested` in `execution/job.py` is a process-wide event that stops retries after Ctrl-C.
- DAG skip rules live in `dag_job_is_runnable`. A skipped or manual job blocks the jobs that need it.
- `reset_job_outputs` deletes a job's stored artifacts just before that job runs.

## Step 1: live, loss-free output

File: `bitrab/execution/shell.py`, the nested `stream` function in `run_bash`.

Cause: the pipes are opened with `text=True` and read with `pipe.read(1024)`. On a text stream that
call blocks until it has 1024 characters or the pipe closes. Decoding uses the locale encoding, so on
Windows before Python 3.15 a byte that cp1252 does not define raises in the reader thread. The thread
then closes the pipe, which can also break the job itself.

Change:

1. Open the process without `text=True` and read with `os.read(pipe.fileno(), 65536)`, which returns
   as soon as any data is available.
2. Decode with `codecs.getincrementaldecoder("utf-8")(errors="replace")` wrapped in
   `io.IncrementalNewlineDecoder(decoder, translate=True)`. The incremental decoder handles a
   character split across two reads. The newline decoder keeps today's behaviour, where `\r\n` and
   `\r` both become `\n`. Call it with `final=True` at end of file.
3. Keep writing whole lines to the target, and flush after each batch. Do not emit partial lines: the
   TUI and the colour codes both assume complete ones.
4. Give `capture` mode the same decoding. `communicate()` then takes and returns bytes, so encode the
   script with UTF-8 and `\n` line ends. `prepare_stdin` can go away once both modes write bytes.

Tests to add: two lines one second apart arrive at least half a second apart at a recording writer;
bytes `\xe2\x9c\x9d\xc2\x81` survive with `PYTHONUTF8=0` in a subprocess; invalid UTF-8 becomes
replacement characters and the job's exit code is unaffected.

The fakes in `test/test_shell.py` (`TimedPipe`) and `test/test_timeout.py` (`FakeStdin`) imitate the
current pipe interface. Replace them with real bash processes where possible.

Out of our hands: a child such as Python buffers its own output when writing to a pipe. Mention
`PYTHONUNBUFFERED=1` in `docs/running.md`; do not set it for the user.

## Step 2: own the whole process tree

Files: a new `bitrab/execution/process_tree.py`, then `shell.py`, `job.py`, `stage_runner.py` and
`tui/orchestrator.py`.

Cause: the timeout calls `proc.kill()`, which kills only bash. Its children keep the output pipes
open, and `run_bash` joins the reader threads before anything else, so it waits for them. A background
process started by a job that succeeds holds the run open in the same way.

Design: a small class that wraps a started process and offers `terminate()`, covering all descendants.

- **POSIX**: start with `start_new_session=True`. Terminate with `os.killpg` and `SIGTERM`, wait up to
  two seconds, then `SIGKILL`.
- **Windows**: create a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` through `ctypes` and assign
  the process to it. Terminate with `TerminateJobObject`. Prefer this to `taskkill /T`, which follows
  parent links that Git Bash breaks when an intermediate process exits. Assign **before** writing the
  script to stdin: bash is blocked in `read` until then, so no child can escape.

Then in `run_bash`:

1. On timeout, terminate the tree and raise `JobTimeoutError`.
2. After bash exits by itself, give the readers half a second to drain. If they are still alive,
   something in the background holds the pipes. Terminate the tree, then join. GitLab also kills what
   a job leaves behind.
3. On `KeyboardInterrupt`, terminate the tree and re-raise.

**Trap: Ctrl-C.** In a new session, children no longer receive the terminal's Ctrl-C. Today they die
from it directly, and that is how thread workers notice. Keep a module-level, lock-protected registry
of live trees in the new module. Where `run_jobs_parallel` sets `interrupt_requested`, also terminate
every registered tree. Process workers receive the signal themselves and handle it in `run_bash`.
Check by hand in a real terminal on both systems and with both backends: no orphan `sleep` may remain.

**Fix "Cancel job" in the TUI at the same time.** `cancel_job` kills the PID that the worker recorded
with `os.getpid()`. With the thread backend that PID is bitrab itself. With the process backend it
breaks the whole `ProcessPoolExecutor`, which fails every other running job. Key the registry by job
name. For thread workers, terminate that job's tree directly. For process workers, pass a shared
"cancelled jobs" dict next to `worker_pids` and let the worker poll it from the thread that already
waits for the timeout.

## Step 3: `after_script` cannot change the result

File: `bitrab/execution/job.py`, `_execute_with_context_unlocked`.

Cause: `after_script` runs in a `finally` block with the job's own deadline. After a timeout no time is
left, so it never runs. After a success, running past the deadline raises out of the `finally` and
fails the job.

Change:

1. Give it its own limit of five minutes, which is GitLab Runner's default. Put it in a named constant.
2. Catch every `Exception` from it, print a warning, and leave the job's result alone.
3. Set `CI_JOB_STATUS` to `success` or `failed` in its environment. GitLab scripts commonly test it.
4. Take it out of `finally`. An explicit "attempt, then `after_script`, then decide on a retry"
   sequence is easier to follow and removes the `interrupted` flag.

Tests: it runs after a timeout; it sees the right status in both cases; its failure or timeout leaves
a passed job passed; it does not run after Ctrl-C (there is a test for that already).

## Step 4: schedule each job as soon as it is ready

File: `bitrab/execution/stage_runner.py`.

Cause: `DagPipelineRunner.execute_pipeline` takes the ready set, runs it as a batch with `run_batch`,
and waits for all of it before asking for more. One slow job delays everything unrelated to it. Each
batch and each stage also starts a new pool, which costs about 0.2 s with the process backend.

Change:

1. Split `dispatch_parallel` into `submit_job(pool, job)` and `finish_job(future)`. The code inside
   stays as it is: memoization, reset, injection, worker arguments, collection, fingerprint, callbacks.
2. Rewrite the DAG loop: submit everything ready, wait with `FIRST_COMPLETED` and the existing 0.05 s
   poll, finish what is done, call `ts.done()`, repeat. A memoized or skipped job completes at once and
   may release others, so loop until nothing new becomes ready before waiting.
3. Keep one pool for the whole run, in stage mode too. Create it on first use so that serial runs and
   dry runs never pay for it. Keep the `KeyboardInterrupt` handling around the whole loop.
4. With a parallelism of 1, keep running in the calling process, one ready job at a time.
5. Check for cancellation on every pass, not only between batches.

A job waiting for a `resource_group` lock occupies a worker while it waits. Leave that, but add a test
that two such jobs plus one free job still finish with two workers.

### Trap: artifacts depend on timing

`inject_dependencies` and `load_dotenv_reports` use `completed_jobs`, meaning "whatever has finished so
far", when `dependencies:` is absent. With batches that is repeatable. With a real DAG it becomes a
race. Compute the sources from the configuration instead:

- `dependencies:` present: those jobs, as now
- otherwise `needs:` present: only the needed jobs (GitLab's rule), minus any with `artifacts: false`
- otherwise: all jobs in earlier stages (`jobs_in_earlier_stages` already computes this)

Intersect with the jobs that ran or were memoized in this run, and keep pipeline order. Put this in one
function and use it from the serial, parallel and worktree paths.

### Trap: injecting into a shared directory

Without worktrees, injection copies stored files over the same paths in the live project directory
while other jobs run. Usually the file there is already identical. Skip the copy when size and
modification time match (`copy2` preserves both). That avoids pointless writes and torn reads.

## Step 5: `needs: []` means "start now"

Cause: `JobConfig.needs` is a list, so "absent" and "empty" look the same.

Change it to `list[str] | None`, where `None` means absent, and run `mypy`: it is strict now and will
find most of the places. The ones that need thought:

- `has_dag_jobs`: `job.needs is not None`
- `build_dag`: an empty list adds the job with no dependencies
- `dag_job_is_runnable`: `job.needs or earlier` is wrong for an empty list. A job with `needs: []`
  answers for nothing, so it runs even if an unrelated job failed.
- `FingerprintManager.prepare`, `select_changed_jobs`, `graph.py`, `resolve_expanded_needs`, and
  `rules: needs` (an empty list there is meaningful too)
- the source selection from step 4: `needs: []` means no artifacts

`test_needs_empty_list_falls_back_to_stages` in `test/test_dag_execution.py` has a name that describes
the old behaviour and a docstring that describes the new one. Rename it and add a timing assertion.

**Trap: our own pipeline.** `.bitrab-ci.yml` gives `pytest` a `needs: []` that has never had any effect.
On GitHub the `install` job does run, and it runs `uv sync`. Once this step works, pytest would start
while the environment is being changed underneath it. Remove that `needs: []` in the same change.

## Step 6: always leave a log

Files: `bitrab/execution/scheduler.py`, `bitrab/tui/orchestrator.py`, `bitrab/plan.py`.

Cause: the runner raises on failure, and the code that prints the summary and calls `persist_run_log`
comes after that call.

Change:

1. Print the summary in a `finally` block in `StageOrchestrator.execute_pipeline` and
   `TUIOrchestrator.execute_pipeline_ci`.
2. Do the same for `persist_run_log` in `LocalGitLabRunner.run_pipeline`, including the TUI branch,
   which raises `RuntimeError` before the collector is read.
3. Persisting must never hide the original exception. It already swallows its own errors.

Tests: a failed run exits non-zero, prints `FAIL`, and shows up in `bitrab logs` as `FAIL`; the same in
CI mode; Ctrl-C leaves a log too.

## Step 7: CI mode prints one log per job

File: `bitrab/tui/orchestrator.py`, `CIFileCallbacks`.

Cause: it prints at the end of a stage from `current_stage_jobs`, which the next `on_stage_start`
overwrites. A DAG batch covering two stages calls `on_stage_start` twice before either completes. After
step 4 stages overlap all the time, so this has to change with it.

Change: print a job's log in `on_job_complete` and keep `log_paths` for the whole run. Close the serial
writer before reading the file. Show a warning sign, not a tick, for an allowed failure. Logs then
appear in completion order, one job at a time and never interleaved.

Define the stage callbacks for overlapping stages: `on_stage_start` fires once, when a stage's first job
starts, and `on_stage_complete` fires once, when its last job has settled. `EventCollector` records
stage timings from these, and the TUI shows the stage name, so check both. Also update
`StreamingCallbacks.on_stage_complete`: "Stopping pipeline" is not true in a DAG, where unrelated jobs
carry on.

## Order and dependencies

1 and 3 are independent. 2 should follow 1, because both rewrite `run_bash`. 4, 5 and 7 belong
together. 6 can go anywhere. If time is short, 2, 4 and 6 are worth the most.

## Done when

- Every row of the first table has a test and meets its target.
- These all pass on Windows and Linux, on Python 3.11 and 3.15:
  - `uv run pytest test -n 8 --dist=loadfile`
  - `bash scripts/lint.sh`, `mypy.sh`, `bandit.sh` and `check_docs.sh`, with `CI=true PACKAGE_DIR=bitrab`
  - `uv run bitrab run --no-tui --parallel 4 --parallel-backend thread`, bitrab's own pipeline
- The TUI has been tried by hand: run, cancel one job, cancel the pipeline, restart.
- Ctrl-C has been tried by hand as described in step 2.
- `docs/differences.md`, `docs/running.md` and `docs/concepts.md` describe the new behaviour, and the
  changelog has entries (`uv run kaclm add -t fixed -m "..."`).

Do not run `pytest` with `-vv`: `pytest-sugar` crashes with the current pytest at that level.

## Seen, but not part of this work

- `default:` supports only scripts, variables and cache. `default: retry`, `timeout`, `artifacts` and
  others are ignored without a warning.
- A `when: manual` job cannot be started from the command line, not even by naming it with `--jobs`.
- Watch mode reacts only to "modified" events. Editors that save by renaming a temporary file may not
  trigger it.
- Two runs of the same project with worktrees use the same directory names and can delete each other's
  checkouts.
- `artifacts: paths` and `include: local` do not support everything GitLab does: variables in the
  former, wildcards in the latter.
