from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RuleConfig:
    """
    Configuration for a single rule in a job.

    Attributes:
        if_expr: Expression to evaluate (e.g. '$CI_COMMIT_TAG').
        when: Condition to apply if rule matches.
        allow_failure: Override allow_failure if rule matches.
        variables: Variables to inject if rule matches.
        needs: Override needs if rule matches.
        needs_without_artifacts: The ``needs`` entries marked ``artifacts: false``.
        changes: Project-relative patterns matched against the local git change set.
        compare_to: Optional git ref overriding the local changes baseline for this rule.
    """

    if_expr: str | None = None
    when: str | None = None
    allow_failure: bool | None = None
    variables: dict[str, str] = field(default_factory=dict)
    needs: list[str] | None = None
    needs_without_artifacts: list[str] = field(default_factory=list)
    exists: list[str] | None = None
    changes: list[str] | None = None
    compare_to: str | None = None


@dataclass
class CacheConfig:
    """
    Configuration for a single ``cache:`` entry on a job.

    GitLab allows a job to declare up to four cache entries; each entry has
    its own key, paths, policy, and when-condition.

    Attributes:
        paths: Glob patterns (relative to the project dir) to cache.
        key: Literal cache key; may contain ``$VAR`` / ``${VAR}`` references
            expanded against the job's environment. ``None`` when the key is
            derived from ``key_files`` or left as GitLab's ``default``.
        key_files: ``key: files:`` — the key is a SHA of these files'
            contents (GitLab allows at most two files).
        key_prefix: ``key: prefix:`` — prepended to the computed file hash.
        policy: ``pull-push`` (default), ``pull`` (restore only), or
            ``push`` (save only).
        when: ``on_success`` (default), ``on_failure``, or ``always`` —
            controls whether the cache is saved after the job.
    """

    paths: list[str] = field(default_factory=list)
    key: str | None = None
    key_files: list[str] = field(default_factory=list)
    key_prefix: str = ""
    policy: str = "pull-push"  # pull-push | pull | push
    when: str = "on_success"  # on_success | on_failure | always


@dataclass
class JobConfig:
    """
    Configuration for a single job.

    Attributes:
        name: The name of the job.
        stage: The stage the job belongs to.
        script: The main script to execute for the job.
        variables: Environment variables specific to the job.
        before_script: Scripts to run before the main script.
        after_script: Scripts to run after the main script.
    """

    name: str
    stage: str = "test"
    script: list[str] = field(default_factory=list)
    variables: dict[str, str] = field(default_factory=dict)
    before_script: list[str] = field(default_factory=list)
    after_script: list[str] = field(default_factory=list)

    # GitLab-aligned retry fields
    retry_max: int = 0
    retry_when: list[str] = field(default_factory=list)
    retry_exit_codes: list[int] = field(default_factory=list)  # empty => not used

    # allow_failure: job failure doesn't fail the pipeline
    allow_failure: bool = False
    allow_failure_exit_codes: list[int] = field(default_factory=list)

    # when: controls job execution condition
    when: str = "on_success"  # on_success | on_failure | always | manual | never

    # rules: list of conditional rules
    rules: list[RuleConfig] = field(default_factory=list)

    # DAG execution: explicit job dependencies (bypasses stage ordering).
    # None = keyword absent, wait for all earlier stages; [] = start immediately.
    needs: list[str] | None = None
    # the needs entries marked `artifacts: false`
    needs_without_artifacts: list[str] = field(default_factory=list)

    # timeout: maximum seconds the job may run (None = no limit)
    timeout: float | None = None

    # artifacts: files to preserve after job completion
    artifacts_paths: list[str] = field(default_factory=list)
    artifacts_when: str = "on_success"  # on_success | on_failure | always
    # artifacts: reports: dotenv: — path to a dotenv file produced by the job
    # whose variables are injected into downstream jobs (GitLab pipeline variable passing)
    artifacts_dotenv: str | None = None

    # dependencies: named jobs whose artifacts to copy before this job runs
    # None = inherit all (GitLab default); [] = no artifacts
    dependencies: list[str] | None = None

    # cache: entries restored before before_script and saved after scripts.
    # Job-level cache: overrides the top-level default wholesale (no merge);
    # an empty list means caching is disabled for this job.
    cache: list[CacheConfig] = field(default_factory=list)

    # only/except: deprecated ref filters (None = keyword not used)
    only_refs: list[str] | None = None
    except_refs: list[str] | None = None

    # unsupported: keywords that make this job impossible to run faithfully here.
    # A run that would start such a job is refused.
    unsupported: list[str] = field(default_factory=list)

    # resource_group: jobs sharing a name serialize across runs/processes.
    resource_group: str | None = None

    # parallel: job duplication / matrix expansion
    # parallel_total: total number of parallel instances (set by parallel: N or matrix expansion)
    # parallel_index: 1-based index of this instance within the parallel group
    # These are populated after matrix expansion; the original job has both as 0.
    parallel_total: int = 0
    parallel_index: int = 0


@dataclass
class DefaultConfig:
    """
    Default configuration that can be inherited by jobs.

    Attributes:
        before_script: Default scripts to run before job scripts.
        after_script: Default scripts to run after job scripts.
        variables: Default environment variables for jobs.
    """

    before_script: list[str] = field(default_factory=list)
    after_script: list[str] = field(default_factory=list)
    variables: dict[str, str] = field(default_factory=dict)


@dataclass
class PipelineConfig:
    """
    Complete pipeline configuration.

    Attributes:
        stages: List of pipeline stages.
        variables: Global environment variables for the pipeline.
        default: Default configuration for jobs.
        jobs: List of job configurations.
    """

    stages: list[str] = field(default_factory=lambda: ["test"])
    variables: dict[str, str] = field(default_factory=dict)
    default: DefaultConfig = field(default_factory=DefaultConfig)
    jobs: list[JobConfig] = field(default_factory=list)
    workflow_skipped: bool = False
