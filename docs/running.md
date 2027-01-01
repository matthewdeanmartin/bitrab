# Running pipelines

## Basic usage

Run from the directory that contains your `.gitlab-ci.yml` or `.bitrab-ci.yml`:

```bash
bitrab
```

or explicitly:

```bash
bitrab run
```

If both files exist, bitrab prefers `.bitrab-ci.yml` unless you pass `-c` explicitly.[^loader][^cli]

## Pick a config file

```bash
bitrab run -c path/to/my-ci.yml
```

## Dry run

```bash
bitrab run --dry-run
```

Dry run shows what would execute without launching job scripts.[^cli]

## Serial or parallel

Run serially on your machine, and in parallel in CI.

### On your machine: serial

```bash
bitrab run --serial
```

Jobs run one at a time, in pipeline order, in your working directory. Output reads top to bottom, jobs may change files
freely, and every job sees your uncommitted work.

### In CI: parallel

```bash
bitrab run --no-tui --parallel 4
```

Up to four jobs run at once. Without `needs:`, the jobs of one stage run together and the next stage waits for all of
them. With `needs:`, each job starts as soon as the jobs it names are done and a worker is free, whatever its stage.
`needs: []` starts at once.[^stage]

`--parallel-backend thread` starts faster than the default process backend. Jobs are separate shell processes either
way, so it is a good choice for most pipelines.

### One setting for both

```toml
[tool.bitrab]
serial = true
```

With this in `pyproject.toml`, plain `bitrab run` is serial and an explicit `--parallel N` overrides it.[^cli]

### When parallel jobs collide

Parallel jobs share one directory. Two rules keep that safe:

- Jobs that can overlap must not write the same files. If they have to, use `--worktrees`, which gives each parallel job
  its own checkout of `HEAD`. Uncommitted changes and files from earlier jobs are not visible there, apart from
  artifacts.
- Declare what you rely on. If a job reads another job's output, list that job in `needs:`. Otherwise the order is not
  guaranteed.

If a `needs:` pipeline relies on an order it does not declare, `dag_scheduler = "batch"` under `[tool.bitrab]` brings
back the scheduler of bitrab 0.5, which waited for each batch of jobs. Treat it as a stopgap while you add the missing
`needs:`.

## Timeouts, cancelling and background processes

`timeout:`, Ctrl-C and "Cancel job" in the TUI stop a job together with everything it started. On Linux and macOS,
processes get two seconds to react to `SIGTERM` first.

Background processes also end when the script that started them ends, as they would with a GitLab runner. To keep a
development server running, start it outside bitrab.

`after_script` has its own limit of five minutes. It runs after failures and timeouts, sees the outcome in
`CI_JOB_STATUS`, and cannot change it.[^job]

## Filters

Run only named jobs:

```bash
bitrab run --jobs lint test
```

Run only selected stages:

```bash
bitrab run --stage build test
```

You can combine both. Unknown names generate warnings instead of crashing.[^plan][^cli]

## Output

```bash
bitrab run --no-tui
```

Bitrab uses a Textual TUI in interactive mode, but plain output is usually the better choice for CI logs, shell
transcripts, and LLM-driven sessions. CI mode also disables the TUI automatically when `CI=true` is present.[^cli][^tui]

Output appears line by line as jobs produce it. Programs that buffer when they write to a pipe can still delay it; for
Python, set `PYTHONUNBUFFERED: "1"` under `variables:`. In CI mode each job's log is printed in one piece when the job
ends, so parallel jobs never interleave.

## Run bitrab inside CI

Put the pipeline in `.bitrab-ci.yml` and let one CI job run all of it. That job pays for one runner, one checkout and one
environment.

On GitHub Actions, which needs no GitLab at all:

```yaml
jobs:
  ci:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: pipx install bitrab
      - run: bitrab run --no-tui --parallel 4 --parallel-backend thread
```

On GitLab, in `.gitlab-ci.yml`:

```yaml
ci:
  image: python:3.14
  script:
    - pip install bitrab
    - bitrab -c .bitrab-ci.yml run --no-tui --parallel 4 --parallel-backend thread
```

Keep the two files separate there: if the `ci` job were part of the pipeline that bitrab runs, it would start itself.

On GitHub, bitrab maps the `GITHUB_*` variables to their `CI_*` names, so scripts and rules written for GitLab keep
working. What you give up compared with separate CI jobs is isolation: see
[When parallel jobs collide](#when-parallel-jobs-collide).[^stage][^plan]

## Changed jobs (`--changed`)

```bash
bitrab run --changed
bitrab run --changed --incremental --no-tui
bitrab run --changed --changes-base origin/develop
```

Changed-job selection uses the same committed-plus-working-tree baseline described in
[Local vs GitLab](differences.md#baseline-selection-for-rules-changes). Jobs with matching fingerprint or
`rules:changes` patterns run, as do jobs without declared inputs and transitive `needs:` dependents. Combining it with
`--incremental` lets unchanged fingerprints skip even within that conservative selection.

Install that fast path before every push with `bitrab install-hook`.

## Incremental runs (`--incremental`)

```bash
bitrab run --incremental
```

With `--incremental`, bitrab skips any job whose *fingerprint* matches its last successful run — a
Turborepo-style memoization for pipelines, with no containers. Skipped jobs are reported with a distinct
`cached` status and counted separately in the summary. Memoized jobs still satisfy `needs:` and their
previously collected artifacts under `.bitrab/artifacts/<job>/` are still injected into downstream jobs; if
that artifact directory is gone, the job runs again. This is always opt-in — without the flag, nothing
changes.[^fingerprint]

### What the fingerprint sees

A job's fingerprint is a SHA-256 digest over:

1. The resolved `before_script`, `script`, and `after_script`.
2. The job's `variables:` (resolved values).
3. The values of environment variables you declare in `pyproject.toml`:

   ```toml
   [tool.bitrab]
   fingerprint_env = ["CC", "TOOLCHAIN_HOME"]
   ```

   This is an explicit salt for shared-environment inputs (toolchain paths, compiler versions) that scripts
   read but bitrab cannot infer.
4. A content digest of the job's input files. Precedence:
   - `variables: BITRAB_FINGERPRINT_PATHS: "src/**,pyproject.toml"` (comma-separated globs) — explicit wins;
   - `cache: key: files:` entries;
   - fallback: all **git-tracked** files, using git's own blob hashes (`git ls-files -s`) plus a hash of
     `git diff` for dirty working-tree state — nothing is re-hashed. Outside a git repository the fallback is
     inert: only scripts, variables, and explicitly declared paths are fingerprinted.
5. The fingerprints of every job this one `needs:`/depends on — an upstream change transitively re-runs
   downstream jobs.
6. The bitrab version and a schema version, so upgrades invalidate cleanly.

### What the fingerprint does NOT see

The outside world. Network resources, system package upgrades, tool installs, database state — none of these
change the fingerprint, so a "cached" job may be stale if its behaviour depends on them. Escape hatches:

- `bitrab run --incremental --refresh` — run everything, record fresh fingerprints;
- `bitrab clean --what fingerprints` — drop the store entirely.

Untracked files are also invisible to the git fallback; declare them via `BITRAB_FINGERPRINT_PATHS` if a job
depends on them.

Only successful jobs record a fingerprint; failed jobs (and jobs flagged by mutation detection) always re-run.
`bitrab run --dry-run --incremental` reports which jobs *would* be memoized without touching the store. The
store lives at `.bitrab/fingerprints/` under the project root and is safe against concurrent runs.

## Watch mode

```bash
bitrab watch
```

Watch mode reruns the pipeline when the root config file or any local include file changes.[^watch]

## Logs, graph, and cleanup

```bash
bitrab logs
bitrab graph
bitrab clean --dry-run
```

Run logs are stored under `.bitrab/logs/`, for failed runs too, graph output can be rendered as text or Graphviz DOT, and cleanup commands
remove artifacts, job directories, and logs under `.bitrab/`.[^cli][^graph]

[^loader]:
Source: [bitrab/config/loader.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/config/loader.py)
[^cli]: Source: [bitrab/cli.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/cli.py)
[^job]: Source: [bitrab/execution/job.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/job.py)
[^plan]: Source: [bitrab/plan.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/plan.py)
[^stage]:
Source: [bitrab/execution/stage_runner.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/stage_runner.py)
[^tui]:
Source: [bitrab/tui/orchestrator.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/tui/orchestrator.py)
and [bitrab/tui/ci_mode.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/tui/ci_mode.py)
[^watch]: Source: [bitrab/watch.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/watch.py)
[^fingerprint]:
Source: [bitrab/execution/fingerprint.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/fingerprint.py)
[^graph]: Source: [bitrab/graph.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/graph.py)
and [bitrab/folder.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/folder.py)
