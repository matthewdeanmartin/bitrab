# Upgrading

## From 0.5

This release fixes many cases where bitrab behaved differently from GitLab. Some pipelines that passed will now fail, and
in most cases they were passing without doing all of their work. The changes you are most likely to notice:

| What you see | Why | What to do |
|---|---|---|
| "stage ... does not exist" | The job was silently skipped before | Add the stage to `stages:` |
| "Invalid rules expression" | The rule counted as "no match" before | Fix the expression |
| "Not supported locally" | `trigger:` jobs were reported as passed, and `only: variables` was ignored | Select other jobs with `--jobs` or `--stage` |
| A job fails where it used to pass | Commands that read stdin could swallow the rest of the script | Fix the failure; it was there before |
| Later jobs run after an allowed failure | They were skipped by mistake | Nothing |
| A deploy job no longer runs locally | `when: manual` and `only: [tags]` are respected | Nothing |
| A variable with `$` in it changed | References are expanded as in GitLab | Write `$$` for a literal `$` |
| Parallel jobs overwrite each other's files | Jobs share the project directory by default | Use `--serial`, `--worktrees`, or separate the files |
| A `needs:` job does not find a file | Jobs no longer wait for unrelated ones | Add the missing job to `needs:`; `dag_scheduler = "batch"` is a stopgap |
| A server started by a job is gone | Background processes end with their script | Start it outside bitrab |

`bitrab lint` is gone. It never did anything; use `bitrab validate`.

The recommended setup is new as well: [serial on your machine, parallel in CI](running.md#serial-or-parallel).
