# Bitrab 🐰

Bitrab runs your `.gitlab-ci.yml` on a plain machine so you can find problems before you push, wait, and repeat.

It is built for the expensive part of CI: feedback latency and duplicated setup. Instead of burning build minutes on
every small YAML tweak, you can validate and run the same pipeline definition locally, then reuse that same definition
inside CI when it makes sense.

## Why you might want to use it

- Run GitLab-style pipelines locally and catch failures before pushing.
- Shorten the edit-test-debug loop for CI changes.
- Reuse `.gitlab-ci.yml` outside GitLab on any Python-capable host.
- In CI, run multiple jobs in parallel inside one runner instead of paying full per-job startup overhead every time.
- Keep one build script closer to reality instead of maintaining separate local and CI scripts.

The theme is simple: save developer time, save CI minutes, and stop paying for "push, wait, discover typo, push again".

## Where the savings come from

GitLab CI is great at orchestrating remote jobs, but remote feedback is naturally slower:

- every iteration costs a push or MR update
- every job pays queue and startup overhead
- every "just checking if the YAML works" run consumes minutes
- local and remote scripts can drift when they are maintained separately

Bitrab helps by moving more of that loop earlier:

- validate and dry-run the pipeline locally
- execute jobs directly on your workstation when container isolation is unnecessary
- use the same pipeline file in CI, on GitLab or GitHub, with `bitrab run --no-tui --parallel N`
- optionally keep one source of truth for your build steps

## Quick start

```bash
pipx install bitrab
bitrab validate
bitrab run --serial
```

That checks your pipeline file, then runs its jobs one at a time in your working directory.

## Serial on your machine, parallel in CI

**On your machine, run serially.** Jobs share your working directory, so one at a time is the predictable choice: output
reads top to bottom, formatters and code generators can change files safely, and the first failure stops the run.

```bash
bitrab run --serial
bitrab run --serial --jobs lint test
```

**In CI, run in parallel.** This is where bitrab saves minutes: several jobs share one runner, one checkout and one
installed environment instead of paying for each of those again per job.

```bash
bitrab run --no-tui --parallel 4 --parallel-backend thread
```

To make that the standard for a project, put this in `pyproject.toml`. An explicit `--parallel` overrides it, so CI needs
no other setting:

```toml
[tool.bitrab]
serial = true
```

Jobs that run in parallel must not write the same files. If yours do, `--worktrees` gives each one its own checkout of
`HEAD`. See [Running pipelines](https://bitrab.readthedocs.io/en/latest/running/) for complete GitHub Actions and GitLab
examples.

## What Bitrab is

Bitrab is a local runner for a practical subset of GitLab CI. It executes jobs as native shell processes, supports stage
execution, DAG `needs:`, job filtering, retries, local and remote includes, artifacts, watch mode, graph output, and
optional mutation warnings.

## What Bitrab is not

Bitrab is not a drop-in replacement for GitLab Runner.

- It does not provide container isolation.
- `image:` and `services:` are not executed locally.
- Some GitLab features are ignored, partially supported, or intentionally blocked.
- GitLab-specific server features still need GitLab.

The docs call these differences out explicitly instead of pretending full compatibility.

## Docs

- [Quick start](https://bitrab.readthedocs.io/en/latest/quickstart/)
- [Installation](https://bitrab.readthedocs.io/en/latest/installation/)
- [Running pipelines](https://bitrab.readthedocs.io/en/latest/running/)
- [Key concepts](https://bitrab.readthedocs.io/en/latest/concepts/)
- [Local vs GitLab differences](https://bitrab.readthedocs.io/en/latest/differences/)
- [Upgrading](https://bitrab.readthedocs.io/en/latest/upgrading/)
- [CLI reference](https://bitrab.readthedocs.io/en/latest/cli/)

GITLAB is a trademark of GitLab Inc. Bitrab is not affiliated with, endorsed by, or approved by GitLab Inc.

## Project Links

- [GitHub](https://github.com/matthewdeanmartin/bitrab)
- [Homepage](https://matthewdeanmartin.github.io/bitrab/)
- [PyPI](https://pypi.org/project/bitrab/)
- [Documentation](https://bitrab.readthedocs.io/en/latest/)
- [Bug Tracker](https://github.com/matthewdeanmartin/bitrab/issues)
- [Change Log](https://github.com/matthewdeanmartin/bitrab/blob/main/CHANGELOG.md)
