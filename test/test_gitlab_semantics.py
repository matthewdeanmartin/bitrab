"""End-to-end checks that bitrab treats ordinary GitLab files the way GitLab does.

Most of these guard against the worst kind of failure for a CI tool: exiting 0
without having done the work, or running a job that should not have run.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from bitrab.config.expressions import evaluate_expression
from bitrab.config.paths import project_root_for, resolve_local_include
from bitrab.config.refs import parse_ref_filter, refs_allow
from bitrab.exceptions import GitlabRunnerError, JobExecutionError
from bitrab.execution.job import JobExecutor
from bitrab.execution.shell import run_bash
from bitrab.execution.variables import VariableManager, expand_variables, normalize_variables
from bitrab.models.pipeline import JobConfig
from bitrab.plan import LocalGitLabRunner, PipelineProcessor


class Project:
    """A temporary project whose jobs leave marks in ``ran.txt``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def run(self, config: str, name: str = ".gitlab-ci.yml", **options) -> list[str]:
        """Write *config*, run it serially and return the marks the jobs left."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(config), encoding="utf-8")
        options.setdefault("maximum_degree_of_parallelism", 1)
        LocalGitLabRunner(project_root_for(path)).run_pipeline(path, **options)
        return self.marks()

    def marks(self) -> list[str]:
        marks = self.root / "ran.txt"
        return marks.read_text(encoding="utf-8").splitlines() if marks.exists() else []


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    for name in ("GITHUB_ACTIONS", "CI_COMMIT_BRANCH", "CI_COMMIT_TAG", "CI_DEFAULT_BRANCH"):
        monkeypatch.delenv(name, raising=False)
    return Project(tmp_path)


# --- success without doing the work -----------------------------------------


@pytest.mark.parametrize("needs", ["", "needs: [flaky],"])
def test_allowed_failure_does_not_stop_later_stages(project: Project, needs: str) -> None:
    marks = project.run(f"""
        stages: [a, b]
        flaky: {{stage: a, script: ["exit 1"], allow_failure: true}}
        deploy: {{stage: b, {needs} script: ["echo deploy >> ran.txt"]}}
        alarm: {{stage: b, when: on_failure, script: ["echo alarm >> ran.txt"]}}
        """)
    assert marks == ["deploy"]


@pytest.mark.parametrize("mode", ["capture", "stream"])
def test_command_reading_stdin_does_not_swallow_the_script(mode: str) -> None:
    result = run_bash("cat\necho still here\nexit 7", mode=mode, check=False)
    assert "still here" in result.stdout
    assert result.returncode == 7


@pytest.mark.parametrize("mode", ["capture", "stream"])
def test_script_text_reaches_bash_unchanged(mode: str) -> None:
    script = "cat <<'EOF'\n\"quoted\" $HOME \\back\\\nEOF\nx=1 # comment\nprintf '%s' \"$x\" | od -c | head -1\n"
    result = run_bash(script, mode=mode)
    assert '"quoted" $HOME \\back\\' in result.stdout
    assert "\\r" not in result.stdout


def test_script_longer_than_a_command_line() -> None:
    result = run_bash("\n".join(f": padding {n}" for n in range(20_000)) + "\necho end", mode="capture")
    assert result.stdout.strip() == "end"


def test_undeclared_stages_use_gitlab_defaults_in_order(project: Project) -> None:
    assert project.run("""
        d: {stage: deploy, script: ["echo deploy >> ran.txt"]}
        b: {stage: build, script: ["echo build >> ran.txt"]}
        """) == ["build", "deploy"]


def test_pre_and_post_stages_bracket_the_pipeline(project: Project) -> None:
    assert project.run("""
        stages: [test]
        last: {stage: .post, script: ["echo post >> ran.txt"]}
        t: {stage: test, script: ["echo test >> ran.txt"]}
        first: {stage: .pre, script: ["echo pre >> ran.txt"]}
        """) == ["pre", "test", "post"]


def test_unknown_stage_is_an_error() -> None:
    with pytest.raises(GitlabRunnerError, match="'typo' does not exist"):
        PipelineProcessor().process_config({"stages": ["test"], "j": {"stage": "typo", "script": ["x"]}})


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("$X == 'main'", True),
        ("$X == $SAME", True),
        ("$X == $OTHER", False),
        ('${X} == "main"', True),
        ("$X =~ /^MAIN$/i", True),
        ("$X =~ /^MAIN$/", False),
        (r"$PATHY =~ /^feature\/x/", True),
        (r"$PATHY !~ /^feature\/x/", False),
        ("$X =~ $PATTERN", True),
        ("($X == 'nope' || $X == 'main') && $SAME", True),
        ("$X == 'nope' || $X == 'main' && $MISSING", False),
        ("$MISSING == null", True),
        ("$X != null && $X != ''", True),
        ("!$MISSING", True),
        ("$X == 'a||b' || $X =~ /a||b/", True),
    ],
)
def test_rule_expressions(expression: str, expected: bool) -> None:
    env = {"X": "main", "SAME": "main", "OTHER": "dev", "PATHY": "feature/x", "PATTERN": "/^ma/"}
    assert evaluate_expression(expression, env) is expected


@pytest.mark.parametrize("expression", ["", "$X ==", "($X", "$X $Y", "$X = 'a'", "$X =~ 'a'", "$X =~ /(/"])
def test_malformed_rule_expressions_are_errors_not_skips(expression: str) -> None:
    with pytest.raises(GitlabRunnerError):
        evaluate_expression(expression, {"X": "a"})


def test_default_branch_is_known(project: Project) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(project.root)], check=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(project.root), *identity, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    assert project.run("""
        j:
          script: ["echo ran >> ran.txt"]
          rules: [{if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH}]
        """) == ["ran"]


def test_default_branch_comes_from_the_github_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"repository": {"default_branch": "trunk"}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert VariableManager(project_dir=tmp_path).gitlab_ci_vars["CI_DEFAULT_BRANCH"] == "trunk"


def test_trigger_job_refuses_to_run_but_others_can(project: Project) -> None:
    config = """
        child: {trigger: {include: child.yml}}
        j: {script: ["echo j >> ran.txt"]}
        """
    with pytest.raises(GitlabRunnerError, match="'child' uses trigger"):
        project.run(config)
    assert project.marks() == []
    assert project.run(config, job_filter=["j"]) == ["j"]


# --- running what should not run --------------------------------------------


def test_manual_job_stays_manual_when_a_rule_matches(project: Project) -> None:
    assert project.run("""
        deploy: {when: manual, script: ["echo deploy >> ran.txt"], rules: [{if: $CI}]}
        auto: {when: manual, script: ["echo auto >> ran.txt"], rules: [{if: $CI, when: on_success}]}
        """) == ["auto"]


def test_dag_skip_propagates_past_a_skipped_job(project: Project) -> None:
    with pytest.raises(JobExecutionError):
        project.run("""
            stages: [a, b, c, d]
            A: {stage: a, script: ["exit 1"]}
            B: {stage: b, needs: [A], script: ["echo B >> ran.txt"]}
            C: {stage: c, needs: [B], script: ["echo C >> ran.txt"]}
            other: {stage: b, needs: [ok], script: ["echo other >> ran.txt"]}
            ok: {stage: a, script: ["echo ok >> ran.txt"]}
            cleanup: {stage: d, needs: [C], when: always, script: ["echo cleanup >> ran.txt"]}
            """)
    assert sorted(project.marks()) == ["cleanup", "ok", "other"]


def test_dag_does_not_run_dependents_of_a_manual_job(project: Project) -> None:
    assert project.run("""
        stages: [a, b]
        deploy: {stage: a, when: manual, script: ["echo deploy >> ran.txt"]}
        verify: {stage: b, needs: [deploy], script: ["echo verify >> ran.txt"]}
        """) == []


def test_ctrl_c_is_not_retried_or_reported_as_a_job_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def interrupt(script: str, **_kwargs) -> None:
        calls.append(script)
        raise KeyboardInterrupt

    monkeypatch.setattr("bitrab.execution.job.run_bash", interrupt)
    executor = JobExecutor(VariableManager(project_dir=tmp_path), project_dir=tmp_path)
    with pytest.raises(KeyboardInterrupt):
        executor.execute_job(JobConfig(name="j", script=["main"], after_script=["after"], retry_max=2))
    assert calls == ["main"]


def test_shell_killed_by_ctrl_c_is_not_retried(project: Project) -> None:
    with pytest.raises(JobExecutionError):
        project.run('j: {retry: 2, script: ["echo try >> ran.txt", "exit 130"]}')
    assert project.marks() == ["try"]


def test_artifacts_of_the_previous_run_are_dropped(project: Project) -> None:
    config = """
        stages: [build, publish]
        build:
          stage: build
          script: ['mkdir -p dist', 'cp VERSION "dist/app-$(cat VERSION).whl"', 'echo "V=a\\$b" > build.env']
          artifacts: {paths: ["dist/*.whl"], reports: {dotenv: build.env}}
        publish: {stage: publish, script: ["ls dist > ran.txt", 'echo "$V" >> ran.txt']}
        """
    (project.root / "VERSION").write_text("1", encoding="utf-8")
    assert project.run(config) == ["app-1.whl", "a$b"]
    (project.root / "dist" / "app-1.whl").unlink()
    (project.root / "VERSION").write_text("2", encoding="utf-8")
    assert project.run(config) == ["app-2.whl", "a$b"]
    assert not (project.root / ".dotenv_report").exists()


# --- ordinary GitLab files --------------------------------------------------


def test_before_script_and_script_share_a_shell(project: Project) -> None:
    assert project.run("""
        j:
          before_script: ["export GREETING=hi", "mkdir sub", "cd sub"]
          script: ['echo "$GREETING" > ../ran.txt']
        """) == ["hi"]


def test_variable_forms() -> None:
    raw = {
        "N": 8080,
        "B": True,
        "E": None,
        "D": {"value": "dev", "description": "x"},
        "R": {"value": "$N", "expand": False},
    }
    normalized = normalize_variables(raw)
    assert normalized == {"N": "8080", "B": "true", "E": "", "D": "dev", "R": "$$N"}
    assert expand_variables(normalized, {})["R"] == "$N"


def test_variables_expand_in_any_order_and_against_the_outside() -> None:
    variables = {"IMAGE": "$REGISTRY/app:${TAG}", "REGISTRY": "$HOST:5000", "TAG": "v1", "PATH": "$PATH:/opt"}
    assert expand_variables(variables, {"HOST": "reg", "PATH": "/bin"}) == {
        "IMAGE": "reg:5000/app:v1",
        "REGISTRY": "reg:5000",
        "TAG": "v1",
        "PATH": "/bin:/opt",
    }
    assert expand_variables({"A": "$B", "B": "$A", "C": "$$5 $nope."}, {})["C"] == "$5 ."


def test_rules_see_job_variables(project: Project) -> None:
    assert project.run("""
        variables: {BASE: "1"}
        j: {variables: {GO: "$BASE"}, script: ["echo ran >> ran.txt"], rules: [{if: $GO == "1"}]}
        """) == ["ran"]


def test_top_level_scripts_are_defaults_and_empty_list_overrides(project: Project) -> None:
    assert project.run("""
        before_script: ["echo before >> ran.txt"]
        after_script: ["echo after >> ran.txt"]
        stages: [a, b]
        inherits: {stage: a, script: ["echo inherits >> ran.txt"]}
        opts_out: {stage: b, before_script: [], after_script: [], script: ["echo opts_out >> ran.txt"]}
        """) == ["before", "inherits", "after", "opts_out"]


def test_local_includes_are_relative_to_the_repository_root(project: Project) -> None:
    (project.root / "ci" / "jobs").mkdir(parents=True)
    (project.root / "ci" / "all.yml").write_text("include: /ci/jobs/a.yml\n", encoding="utf-8")
    (project.root / "ci" / "jobs" / "a.yml").write_text('a: {script: ["echo a >> ran.txt"]}\n', encoding="utf-8")
    assert project.run("include: {local: /ci/all.yml}\n") == ["a"]


def test_include_relative_to_the_including_file_is_a_fallback(tmp_path: Path) -> None:
    including = tmp_path / "ci"
    including.mkdir()
    (including / "x.yml").touch()
    assert resolve_local_include(tmp_path, including, "x.yml") == (including / "x.yml").resolve()
    (tmp_path / "x.yml").touch()
    assert resolve_local_include(tmp_path, including, "x.yml") == (tmp_path / "x.yml").resolve()


def test_nested_script_lists_are_flattened(project: Project) -> None:
    assert project.run("""
        .shared: &shared ["echo one >> ran.txt", "echo two >> ran.txt"]
        j: {script: [*shared, "echo three >> ran.txt"]}
        """) == ["one", "two", "three"]


def test_workflow_is_not_a_job() -> None:
    config = {"workflow": {"rules": [{"when": "always"}]}, "j": {"script": ["x"]}}
    assert [job.name for job in PipelineProcessor().process_config(config).jobs] == ["j"]


def test_project_variables_with_a_relative_base_path(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(project.root)
    env = VariableManager(project_dir=Path(".")).prepare_environment(JobConfig(name="j"))
    assert Path(env["CI_PROJECT_DIR"]) == project.root.resolve()
    assert env["CI_PROJECT_NAME"] == project.root.name


def test_config_in_dot_bitrab_runs_in_the_project_root(project: Project) -> None:
    assert project.run('j: {script: ["echo here >> ran.txt"]}', name=".bitrab/.bitrab-ci.yml") == ["here"]


# --- only / except ----------------------------------------------------------

BRANCH = {"CI_COMMIT_BRANCH": "feature/x", "CI_COMMIT_TAG": "v1", "CI_PIPELINE_SOURCE": "push"}
TAG = {"CI_COMMIT_BRANCH": "", "CI_COMMIT_TAG": "v1", "CI_PIPELINE_SOURCE": "push", "CI_PROJECT_PATH": "g/p"}


@pytest.mark.parametrize(
    ("only", "exclude", "env", "expected"),
    [
        (None, None, BRANCH, True),
        (["tags"], None, BRANCH, False),
        (["tags"], None, TAG, True),
        (["branches"], None, BRANCH, True),
        (["main", "/^FEATURE-?/i"], None, BRANCH, True),
        (["main"], None, BRANCH, False),
        (["pushes"], None, BRANCH, True),
        (["schedules"], None, BRANCH, False),
        (["tags@g/p"], None, TAG, True),
        (["tags@other/p"], None, TAG, False),
        (None, ["/^feature/"], BRANCH, False),
        (["branches"], ["main"], BRANCH, True),
        (["merge_requests"], None, {**BRANCH, "CI_PIPELINE_SOURCE": "merge_request_event"}, True),
    ],
)
def test_ref_filters(only, exclude, env, expected) -> None:
    assert refs_allow(only, exclude, env) is expected


def test_ref_filter_forms() -> None:
    assert parse_ref_filter("tags", "only") == (["tags"], [])
    assert parse_ref_filter({"refs": ["main"], "changes": ["x"]}, "only") == (["main"], ["only: changes"])


def test_tag_only_deploy_does_not_run_and_unknown_filters_are_refused(project: Project) -> None:
    assert project.run("""
        deploy: {only: [tags], script: ["echo deploy >> ran.txt"]}
        t: {script: ["echo t >> ran.txt"]}
        """) == ["t"]
    with pytest.raises(GitlabRunnerError, match="only: variables"):
        project.run('deploy: {only: {variables: [$X]}, script: ["echo deploy >> ran.txt"]}')
    assert project.marks() == ["t"]
