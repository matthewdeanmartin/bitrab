# Local vs GitLab differences

Bitrab is useful because it reuses GitLab CI syntax. It is trustworthy because it does not pretend to implement all of
GitLab.

## Biggest difference: no container boundary

GitLab Runner commonly gives each job a fresh container or VM context. Bitrab runs jobs directly in your shell on your
machine instead.[^stage][^job]

That changes the economics and the tradeoffs:

- startup is cheaper
- local debugging is easier
- queueing disappears when you run on your workstation
- isolation is weaker
- parallel jobs share the project directory, so they can interfere unless you opt in to worktrees

## Support matrix

| Feature                                              | GitLab CI                     | Bitrab today                             |
|------------------------------------------------------|-------------------------------|------------------------------------------|
| `stages`                                             | Ordered execution groups      | Supported                                |
| `script`, `before_script`, `after_script`            | Run in runner environment     | Supported in your shell                  |
| `variables`                                          | Runner env injection          | Supported                                |
| `needs:`                                             | DAG scheduling                | Supported                                |
| `rules: if`                                          | Conditional evaluation        | Supported                                |
| `rules: exists`                                      | File existence rules          | Supported                                |
| `rules: when`, `allow_failure`, `variables`, `needs` | Rule-side overrides           | Supported                                |
| `rules: changes`                                     | Event-specific git comparison | Supported with local baseline semantics  |
| `when:`                                              | Scheduling behavior           | Supported for local scheduling           |
| `allow_failure:`                                     | Non-blocking failures         | Supported                                |
| `retry:`                                             | Retry policy                  | Supported                                |
| `timeout:`                                           | Job timeout                   | Supported                                |
| `artifacts:`                                         | Persist and publish artifacts | Supported locally only                   |
| `dependencies:`                                      | Artifact download selection   | Supported locally only                   |
| `parallel:`                                          | Fan-out jobs                  | Supported                                |
| `parallel: matrix:`                                  | Matrix expansion              | Supported                                |
| `extends:`                                           | Template inheritance          | Supported                                |
| `!reference`                                         | Reuse merged configuration    | Supported (nested, depth-limited)         |
| `include: local`                                     | Merge local config            | Supported                                |
| `include: remote` / `include: url`                   | Fetch remote config           | Supported; TTL cache and vendor snapshots |
| `include: template`                                  | GitLab template catalog       | Warned and skipped                       |
| `include: project`                                   | Cross-project config reuse    | Warned and skipped                       |
| `include: component`                                 | CI component includes         | Error                                    |
| `image:`                                             | Pull and run container image  | Ignored                                  |
| `services:`                                          | Sidecar containers            | Ignored                                  |
| `cache:`                                             | Shared cache semantics        | Supported locally (subset; see Cache)    |
| `workflow: rules`                                    | Pipeline-level creation rules | Supported; skipped runs exit 3            |
| `trigger:`                                           | Child or downstream pipelines | Error; select other jobs with `--jobs`   |
| `resource_group:`                                    | Cross-run mutex               | Supported with local file locks           |
| `environment:`                                       | Deployment metadata           | Ignored                                  |
| `release:`                                           | GitLab release creation       | Ignored                                  |
| `pages` job                                          | GitLab Pages deployment       | Script runs, no deployment               |
| `inputs:`                                            | Pipeline/component inputs     | Error                                    |
| `only:` / `except:` refs                             | Legacy ref filters            | Supported                                |
| `only:` / `except:` other forms                      | Variables, changes, ...       | Error; the job is refused                |

## Includes

This is one place where "GitLab-like" and "GitLab-identical" are different:

- bitrab supports local includes
- bitrab can also fetch remote URL includes
- `bitrab vendor` locks remote includes locally; `--offline` changes resolution semantics by forbidding network fetches
  and requiring every remote URL to have a hash-valid snapshot
- GitLab-managed include types such as `template`, `project`, and `component` are not available in the same way
  locally[^loader][^capabilities]

Remote includes use a transparent ten-minute cache under `.bitrab/include-cache/`; `--no-include-cache` bypasses it.
Fetches retry transient connection/read/5xx failures and reject responses larger than 5 MiB. This cache is only a
freshness optimization. In contrast, `bitrab vendor` is an explicit, hash-locked reproducibility boundary.

## Workflow and shared resources

`workflow:rules` uses the same local rule evaluator as jobs. A matching `when: never` rule skips execution with run exit
code 3 while validation still succeeds; matching workflow variables are merged into pipeline and job variables.

Jobs sharing `resource_group:` acquire `.bitrab/locks/<group>.lock`, so they serialize across threads, worker processes,
worktrees, and concurrent bitrab invocations. Lock acquisition uses the job timeout when one is configured.

`!reference` resolves after includes merge and before `extends`, including nested list splicing and scalar lookups. Nested
references are depth-limited and circular references fail clearly.

## Rules and branch context

Bitrab can evaluate local `rules:` expressions and `exists:` checks, but it does not have GitLab's full pipeline
context. That means GitLab-only variables or diff-driven logic can be absent or meaningless on your
machine.[^rules][^vars]

Rule expressions support the full GitLab syntax: both quote styles, `null`, comparing two variables, parentheses, regex
flags, and patterns stored in variables. An expression that does not parse is an error, never a silent skip. Unset and
empty variables are treated alike, so `$CI_COMMIT_TAG == null` works as it does on GitLab.

`only:` and `except:` work for refs: branch and tag names, `/regex/`, `branches`, `tags`, and pipeline sources such as
`schedules`. When a branch is checked out, the run counts as a branch pipeline even if its `HEAD` is tagged, so tag-only
release jobs stay out. A job using another form (`variables:`, `changes:`, `kubernetes:`) is refused.[^plan]

`when: manual` jobs never start on their own, including when a matching rule has no `when:` of its own. In a DAG, jobs
that need a manual or skipped job are skipped too.

## Variables

Values may be numbers, booleans, or the `{value:, description:, expand:}` form. `$NAME` and `${NAME}` references are
expanded before the job starts, in any order; an unknown name expands to nothing, and `$$` gives a literal `$`.

### Baseline selection for `rules: changes`

GitLab chooses a comparison ref from the pipeline event type. A local run has no push or merge-request event, so bitrab
uses an explicit, conservative ladder:

1. `--changes-base <ref>` wins, followed by `[tool.bitrab] changes_base` in `pyproject.toml`. A rule's
   `changes:compare_to` overrides the run default for that rule.
2. Otherwise bitrab computes `git merge-base HEAD <default-branch>`. It detects the default branch from `origin/HEAD`,
   then tries `origin/main`, `origin/master`, and local `main`.
3. The changed set unions committed differences from that baseline, staged and unstaged edits, and untracked
   non-ignored files. This deliberately catches files you forgot to commit before pushing.
4. Outside a git repository, or when no baseline resolves, `changes:` matches with a warning. Running extra jobs is
   safer than silently skipping a necessary one.

Patterns are relative to the project root. `*` does not cross `/`; `**` does. `bitrab run --changed` applies the same
change set independently of `rules:`, selecting jobs whose declared fingerprint or `changes:` patterns intersect it,
jobs with unknown inputs, and transitive `needs:` dependents.

## Cache

Bitrab executes `cache:` locally: matched paths are restored into the job's working directory before
`before_script` and saved back after scripts, into `.bitrab/cache/<key>/` under the project root (shared by
parallel worktree jobs). Supported subset:

- `paths:` (glob patterns), `key:` (literal, with `$VAR` expansion), `key: files:` (max 2 files) with
  `prefix:`, `policy:` (`pull-push`/`pull`/`push`), `when:` (`on_success`/`on_failure`/`always`), a list of up
  to 4 cache entries, and job-level wholesale override of the top-level/default `cache:` (with `cache: []` /
  `cache: {}` disabling caching for a job).
- Saves are atomic (staged writes published via a generation pointer) and guarded by per-key advisory locks;
  a lock timeout skips the cache step with a warning instead of failing the job.
- `bitrab run --no-cache` bypasses restore and save; `bitrab clean --what cache` deletes the store.

Not supported (ignored with a validation warning): `untracked:`, `unprotect:`, `fallback_keys:`. A
cross-runner distributed cache is meaningless locally.

## Fingerprint memoization is a bitrab-only feature

GitLab always re-runs every job in a pipeline. `bitrab run --incremental` skips jobs whose inputs — resolved
scripts, variables, declared environment salt, input files, and upstream job fingerprints — have not changed
since their last successful local run, reporting them with a distinct `cached` status. The fingerprint cannot
see outside-world changes (network resources, system packages, tool upgrades); `--refresh` and
`bitrab clean --what fingerprints` are the escape hatches, and the feature is strictly opt-in. See
[Incremental runs](running.md#incremental-runs-incremental) for the full contract.

## Artifacts are local, not uploaded

Bitrab stores artifacts in `.bitrab/artifacts/<job_name>/` and copies them between local jobs. It does not upload them
to GitLab or attach them to a pipeline record.[^artifacts]

## Parallel execution is lighter-weight, not runner-isolated

Parallelism in bitrab is about faster execution on a single host, not strict runner isolation. Run serially on your own
machine and in parallel in CI; [Serial or parallel](running.md#serial-or-parallel) explains why. By
default, jobs share the project directory: startup is fast and every job sees your uncommitted changes, but jobs that
write the same files can collide. Pass `--worktrees`, or set `use_git_worktrees = true`, to give each parallel job its own
checkout of `HEAD` instead.[^stage][^cli]

## Defaults that are only partly supported

Under `default:`, bitrab applies `before_script`, `after_script` and `cache`. Other keys, such as `retry`, `timeout` and
`artifacts`, are ignored there; set them on the jobs or share them with `extends:`.

## Mutation detection is a bitrab-only feature

GitLab does not natively warn that a supposedly read-only job rewrote part of your repository. Bitrab can.

When `warn_on_mutation = true` is enabled, bitrab snapshots the filesystem before each job that runs by itself, compares it afterward, and
reports unexpected changes outside a whitelist. Built-in cache patterns such as `.pytest_cache/**`, `.mypy_cache/**`,
`__pycache__`, `.bitrab/**`, and common coverage outputs are ignored by default.[^mutation]

This is useful for keeping `verify`, `check`, and other non-mutating workflows honest.[^mutation]

## Validation behavior

`bitrab validate` combines three checks:

1. GitLab schema validation
2. local capability diagnostics
3. structural validation of the parsed pipeline

So the tool can tell you both "this YAML is malformed" and "this YAML is valid GitLab syntax but bitrab will ignore or
block part of it locally".[^cli][^validate]

[^stage]:
Source: [bitrab/execution/stage_runner.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/stage_runner.py)
[^job]: Source: [bitrab/execution/job.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/job.py)
[^loader]:
Source: [bitrab/config/loader.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/config/loader.py)
[^capabilities]:
Source: [bitrab/config/capabilities.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/config/capabilities.py)
[^rules]: Source: [bitrab/config/rules.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/config/rules.py)
[^vars]:
Source: [bitrab/execution/variables.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/variables.py)
[^plan]: Source: [bitrab/plan.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/plan.py)
[^artifacts]:
Source: [bitrab/execution/artifacts.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/artifacts.py)
[^mutation]: Source: [bitrab/mutation.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/mutation.py)
and [bitrab/execution/stage_runner.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/execution/stage_runner.py)
[^cli]: Source: [bitrab/cli.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/cli.py)
[^validate]:
Source: [bitrab/config/validate_pipeline.py](https://github.com/matthewdeanmartin/bitrab/blob/main/bitrab/config/validate_pipeline.py)
