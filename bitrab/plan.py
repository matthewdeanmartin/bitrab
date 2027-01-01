from __future__ import annotations

import copy
import dataclasses
import itertools
import re
import time
from pathlib import Path
from typing import Any

from bitrab.config.loader import ConfigurationLoader
from bitrab.config.refs import parse_ref_filter
from bitrab.config.rules import evaluate_rules
from bitrab.console import safe_print
from bitrab.exceptions import GitlabRunnerError
from bitrab.execution.job import JobExecutor
from bitrab.execution.scheduler import StageOrchestrator
from bitrab.execution.variables import VariableManager, normalize_variables, stringify_variable
from bitrab.models.pipeline import CacheConfig, DefaultConfig, JobConfig, PipelineConfig, RuleConfig

DURATION_RE = re.compile(
    r"""
    (?:(\d+)\s*w(?:eeks?)?)?\s*
    (?:(\d+)\s*d(?:ays?)?)?\s*
    (?:(\d+)\s*h(?:ours?)?)?\s*
    (?:(\d+)\s*m(?:in(?:utes?)?)?)?\s*
    (?:(\d+)\s*s(?:ec(?:onds?)?)?)?
    """,
    re.IGNORECASE | re.VERBOSE,
)


def parse_duration(value: Any) -> float | None:
    """Parse a GitLab CI timeout string or numeric seconds to float seconds.

    Supports formats like "30m", "1h 30m", "2h", "3600", 3600.
    Returns None if value is None or empty.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    m = DURATION_RE.fullmatch(s)
    if m:
        weeks, days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
        total = weeks * 7 * 86400 + days * 86400 + hours * 3600 + minutes * 60 + seconds
        if total > 0:
            return float(total)
    # fall back: try plain number string
    try:
        return float(s)
    except ValueError:
        return None


def parse_needs(raw: Any) -> tuple[list[str] | None, list[str]]:
    """Return ``(needed job names, those marked artifacts: false)``; None means no ``needs:``.

    Entries that point into other projects or pipelines are left out, because
    nothing local can satisfy them.
    """
    if not isinstance(raw, list):
        return None, []
    names: list[str] = []
    without_artifacts: list[str] = []
    for item in raw:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and "job" in item and not {"project", "pipeline"} & item.keys():
            names.append(str(item["job"]))
            if item.get("artifacts") is False:
                without_artifacts.append(names[-1])
    return names, without_artifacts


def parse_rule_configs(rules_raw: Any) -> list[RuleConfig]:
    """Parse job or workflow rule mappings into shared ``RuleConfig`` objects."""
    rules: list[RuleConfig] = []
    if not isinstance(rules_raw, list):
        return rules
    for raw in rules_raw:
        if not isinstance(raw, dict):
            continue
        rule_needs, rule_needs_without_artifacts = parse_needs(raw.get("needs"))

        rule_exists: list[str] | None = None
        if "exists" in raw:
            exists_raw = raw["exists"]
            if isinstance(exists_raw, list):
                rule_exists = [str(pattern) for pattern in exists_raw]
            elif isinstance(exists_raw, str):
                rule_exists = [exists_raw]

        rule_changes: list[str] | None = None
        rule_compare_to: str | None = None
        if "changes" in raw:
            changes_raw = raw["changes"]
            if isinstance(changes_raw, list):
                rule_changes = [str(pattern) for pattern in changes_raw]
            elif isinstance(changes_raw, dict):
                paths_raw = changes_raw.get("paths", [])
                if isinstance(paths_raw, list):
                    rule_changes = [str(pattern) for pattern in paths_raw]
                elif isinstance(paths_raw, str):
                    rule_changes = [paths_raw]
                compare_raw = changes_raw.get("compare_to")
                if compare_raw is not None:
                    rule_compare_to = str(compare_raw)

        variables = normalize_variables(raw.get("variables"))
        rules.append(
            RuleConfig(
                if_expr=str(raw["if"]) if raw.get("if") is not None else None,
                when=str(raw["when"]) if raw.get("when") is not None else None,
                allow_failure=raw.get("allow_failure") if isinstance(raw.get("allow_failure"), bool) else None,
                variables=variables,
                needs=rule_needs,
                needs_without_artifacts=rule_needs_without_artifacts,
                exists=rule_exists,
                changes=rule_changes,
                compare_to=rule_compare_to,
            )
        )
    return rules


def apply_workflow_rules(
    raw_config: dict[str, Any],
    project_dir: Path,
    change_resolver: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Apply ``workflow:rules`` and return ``(config, skipped)``."""
    workflow = raw_config.get("workflow")
    if not isinstance(workflow, dict) or "rules" not in workflow:
        return raw_config, False
    rules = parse_rule_configs(workflow.get("rules"))
    variables = normalize_variables(raw_config.get("variables"))
    manager = VariableManager(variables, project_dir=project_dir)
    workflow_job = JobConfig(name="workflow", rules=rules)
    env = manager.rules_environment(workflow_job)
    evaluate_rules(workflow_job, env, project_dir=project_dir, change_resolver=change_resolver)
    if workflow_job.when == "never":
        return raw_config, True
    result = copy.deepcopy(raw_config)
    result["variables"] = {**variables, **workflow_job.variables}
    return result, False


def filter_pipeline(
    pipeline: PipelineConfig,
    jobs: list[str] | None = None,
    stages: list[str] | None = None,
) -> PipelineConfig:
    """Return a copy of *pipeline* with jobs and stages filtered.

    Args:
        pipeline: The original pipeline configuration.
        jobs: If given, only keep jobs whose name is in this list.
              Unknown names are silently ignored (callers should warn first).
        stages: If given, only keep jobs whose stage is in this list.
                Both filters are applied when both are provided.

    Returns:
        A new PipelineConfig with filtered jobs and trimmed stage list.
    """
    filtered = list(pipeline.jobs)

    if jobs is not None:
        job_set = set(jobs)
        filtered = [j for j in filtered if j.name in job_set]

    if stages is not None:
        stage_set = set(stages)
        filtered = [j for j in filtered if j.stage in stage_set]

    # Keep only stages that still have jobs, preserving original order
    active_stages = {j.stage for j in filtered}
    trimmed_stages = [s for s in pipeline.stages if s in active_stages]

    return PipelineConfig(
        stages=trimmed_stages,
        variables=pipeline.variables,
        default=pipeline.default,
        jobs=filtered,
    )


class PipelineProcessor:
    """
    Processes raw configuration into structured pipeline configuration.

    Attributes:
        RESERVED_KEYWORDS: Reserved keywords in GitLab CI configuration.
    """

    RESERVED_KEYWORDS = frozenset(
        {
            "stages",
            "variables",
            "default",
            "include",
            "image",
            "services",
            "before_script",
            "after_script",
            "cache",
            "artifacts",
            "extends",
            "workflow",
        }
    )

    # Used when the file has no `stages:`.
    DEFAULT_STAGES = ("build", "test", "deploy")
    # Always available, and always first and last, whether or not they are listed.
    FIRST_STAGE = ".pre"
    LAST_STAGE = ".post"

    def process_config(self, raw_config: dict[str, Any]) -> PipelineConfig:
        """
        Process raw configuration into structured pipeline config.

        Args:
            raw_config: The raw configuration dictionary.

        Returns:
            A structured PipelineConfig object.
        """
        # Deep-copy to avoid mutating the caller's dict (BUG-4)
        raw_config = copy.deepcopy(raw_config)

        # Resolve extends: directives before building job objects
        raw_config = self.resolve_extends(raw_config)

        # Extract global configuration
        global_variables = normalize_variables(raw_config.get("variables"))
        default_config = self.process_default_config(raw_config)

        # Default cache: `default: cache:` wins over the (older) top-level
        # `cache:` alias; both act as the per-job default that a job-level
        # `cache:` overrides wholesale.
        raw_default = raw_config.get("default", {})
        raw_cache = raw_default.get("cache") if isinstance(raw_default, dict) and "cache" in raw_default else None
        if raw_cache is None:
            raw_cache = raw_config.get("cache")
        global_cache = self.parse_cache_entries(raw_cache)

        # Process jobs — skip reserved keywords and hidden templates (`.name`)
        jobs = []
        for name, job_data in raw_config.items():
            if name not in self.RESERVED_KEYWORDS and not name.startswith(".") and isinstance(job_data, dict):
                job = self.process_job(name, job_data, default_config, global_variables, global_cache=global_cache)
                jobs.append(job)

        stages = self.resolve_stages(raw_config.get("stages"), jobs)

        # Expand parallel: N and parallel: matrix: directives
        jobs = self.expand_parallel_jobs(jobs, raw_config)

        # Resolve needs references to expanded matrix/parallel jobs
        jobs = self.resolve_expanded_needs(jobs)

        return PipelineConfig(stages=stages, variables=global_variables, default=default_config, jobs=jobs)

    def resolve_stages(self, declared: Any, jobs: list[JobConfig]) -> list[str]:
        """Return the ordered stage list, rejecting jobs whose stage does not exist.

        Such a job would otherwise never be scheduled, and the run would succeed
        without it.  Implicit stages are listed only when a job uses them.
        """
        used = {job.stage for job in jobs}
        implicit = {self.FIRST_STAGE, self.LAST_STAGE}
        middle = (
            [str(stage) for stage in declared if stage not in implicit]
            if declared
            else [stage for stage in self.DEFAULT_STAGES if stage in used] or ["test"]
        )

        available = {*(middle if declared else self.DEFAULT_STAGES), *implicit}
        for job in jobs:
            if job.stage not in available:
                names = ", ".join([self.FIRST_STAGE, *(middle if declared else self.DEFAULT_STAGES), self.LAST_STAGE])
                raise GitlabRunnerError(
                    f"Job '{job.name}': stage '{job.stage}' does not exist; available stages are {names}"
                )

        first = [self.FIRST_STAGE] if self.FIRST_STAGE in used else []
        last = [self.LAST_STAGE] if self.LAST_STAGE in used else []
        return [*first, *middle, *last]

    def resolve_extends(self, raw_config: dict[str, Any]) -> dict[str, Any]:
        """Resolve all ``extends:`` directives in *raw_config*.

        GitLab semantics:
        - ``extends:`` may be a string (single parent) or list (multiple
          parents; later entries take precedence, child overrides all).
        - Hidden jobs (keys starting with ``.``) are valid base templates.
        - Circular references raise ``GitlabRunnerError``.
        - ``extends:`` is removed from each job after resolution.

        Args:
            raw_config: The deep-copied configuration dictionary (will be
                mutated in-place and returned).

        Returns:
            The same dict with all ``extends:`` chains resolved.
        """
        # Collect all job-like blocks (real jobs and hidden templates)
        all_jobs: dict[str, dict[str, Any]] = {
            name: data
            for name, data in raw_config.items()
            if isinstance(data, dict) and name not in self.RESERVED_KEYWORDS
        }

        resolved: dict[str, dict[str, Any]] = {}

        def resolve_one(name: str, chain: list[str]) -> dict[str, Any]:
            if name in resolved:
                return resolved[name]
            if name in chain:
                raise GitlabRunnerError(f"`extends:` circular reference detected: {' -> '.join([*chain, name])}")
            if name not in all_jobs:
                raise GitlabRunnerError(f"`extends:` references unknown job or template: {name!r}")

            job_data = dict(all_jobs[name])
            parents_raw = job_data.pop("extends", None)
            if parents_raw is None:
                resolved[name] = job_data
                return job_data

            parents: list[str] = [parents_raw] if isinstance(parents_raw, str) else list(parents_raw)

            merged: dict[str, Any] = {}
            for parent in parents:
                parent_resolved = resolve_one(parent, [*chain, name])
                merged = self.deep_merge(merged, parent_resolved)

            resolved[name] = self.deep_merge(merged, job_data)
            return resolved[name]

        for name in list(all_jobs):
            resolve_one(name, [])

        raw_config.update(resolved)

        return raw_config

    @staticmethod
    def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
        """Deep-merge *overlay* on top of *base*.

        Dicts are merged recursively. All other types (lists, scalars) are
        fully replaced by the overlay value, matching GitLab ``extends:``
        semantics where a child list completely replaces the parent list.

        Args:
            base: The base dictionary.
            overlay: The overlay dictionary whose values take precedence.

        Returns:
            A new merged dictionary.
        """
        result = base.copy()
        for key, value in overlay.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = PipelineProcessor.deep_merge(result[key], value)
            else:
                result[key] = value
        return result

    def process_default_config(self, raw_config: dict[str, Any]) -> DefaultConfig:
        """
        Process the ``default:`` block and its older top-level equivalents.

        Args:
            raw_config: The whole configuration; ``default: before_script`` wins
                over a top-level ``before_script``, and likewise ``after_script``.

        Returns:
            A DefaultConfig object.
        """
        default_data = raw_config.get("default") or {}
        return DefaultConfig(
            before_script=self.ensure_list(default_data.get("before_script", raw_config.get("before_script"))),
            after_script=self.ensure_list(default_data.get("after_script", raw_config.get("after_script"))),
            variables=normalize_variables(default_data.get("variables")),
        )

    # GitLab allows at most 4 cache entries per job and 2 files per key.
    MAX_CACHE_ENTRIES = 4
    MAX_CACHE_KEY_FILES = 2

    @classmethod
    def parse_cache_entries(cls, raw: Any) -> list[CacheConfig]:
        """Parse a raw ``cache:`` block into a list of :class:`CacheConfig`.

        Accepts a single mapping or a list of mappings (GitLab caps the list
        at four entries; extras are dropped).  ``cache: []`` / ``cache: {}``
        disable caching and yield an empty list.  Entries without ``paths:``
        are skipped — there is nothing to cache.  Unsupported sub-keys such
        as ``untracked:`` or ``fallback_keys:`` are ignored here; the
        capability checker surfaces a WARNING for them.
        """
        if isinstance(raw, dict):
            entries: list[Any] = [raw]
        elif isinstance(raw, list):
            if len(raw) > cls.MAX_CACHE_ENTRIES:
                safe_print(
                    f"⚠️  cache: defines {len(raw)} entries but GitLab allows at most {cls.MAX_CACHE_ENTRIES} — extra entries are ignored."
                )
            entries = raw[: cls.MAX_CACHE_ENTRIES]
        else:
            return []

        result: list[CacheConfig] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            paths_val = entry.get("paths", [])
            paths = [str(p) for p in paths_val if isinstance(p, str)] if isinstance(paths_val, list) else []
            if not paths:
                continue

            key: str | None = None
            key_files: list[str] = []
            key_prefix = ""
            key_raw = entry.get("key")
            if isinstance(key_raw, str):
                key = key_raw
            elif isinstance(key_raw, (int, float)):
                key = str(key_raw)
            elif isinstance(key_raw, dict):
                files_val = key_raw.get("files", [])
                if isinstance(files_val, list):
                    files = [str(f) for f in files_val if isinstance(f, str)]
                    if len(files) > cls.MAX_CACHE_KEY_FILES:
                        safe_print(
                            f"⚠️  cache: key: files: lists {len(files)} files but GitLab allows at most {cls.MAX_CACHE_KEY_FILES} — extra files are ignored."
                        )
                    key_files = files[: cls.MAX_CACHE_KEY_FILES]
                prefix_val = key_raw.get("prefix")
                if isinstance(prefix_val, str):
                    key_prefix = prefix_val

            policy = entry.get("policy", "pull-push")
            if policy not in {"pull-push", "pull", "push"}:
                policy = "pull-push"

            when = entry.get("when", "on_success")
            if when not in {"on_success", "on_failure", "always"}:
                when = "on_success"

            result.append(
                CacheConfig(
                    paths=paths,
                    key=key,
                    key_files=key_files,
                    key_prefix=key_prefix,
                    policy=policy,
                    when=when,
                )
            )
        return result

    def process_job(
        self,
        name: str,
        job_data: dict[str, Any],
        default: DefaultConfig,
        global_vars: dict[str, str],
        global_cache: list[CacheConfig] | None = None,
    ) -> JobConfig:
        """
        Process a single job configuration.

        Args:
            name: The name of the job.
            job_data: The job configuration dictionary.
            default: The default configuration.
            global_vars: Global environment variables.
            global_cache: Parsed top-level/default ``cache:`` entries used
                when the job does not define its own ``cache:`` key.

        Returns:
            A JobConfig object.
        """
        # Merge variables with precedence: job > default > global
        variables: dict[str, str] = {}
        variables.update(global_vars)
        variables.update(default.variables)
        variables.update(normalize_variables(job_data.get("variables")))

        # Scripts: a job-level key replaces the default, even when it is an empty list
        before_script, after_script = (
            default_value if job_data.get(key) is None else self.ensure_list(job_data[key])
            for key, default_value in (
                ("before_script", default.before_script),
                ("after_script", default.after_script),
            )
        )

        # GitLab-aligned retry parsing
        retry_cfg = job_data.get("retry", 0)
        retry_max = 0
        retry_when: list[str] = []
        retry_exit_codes: list[int] = []

        if isinstance(retry_cfg, int):
            retry_max = max(0, int(retry_cfg))
        elif isinstance(retry_cfg, dict):
            # GitLab uses "max"
            retry_max = int(retry_cfg.get("max", 0) or 0)
            when_val = retry_cfg.get("when", [])
            if isinstance(when_val, str):
                retry_when = [when_val]
            elif isinstance(when_val, list):
                retry_when = [str(x) for x in when_val if isinstance(x, (str, int))]

            codes_val = retry_cfg.get("exit_codes", [])
            if isinstance(codes_val, int):
                retry_exit_codes = [int(codes_val)]
            elif isinstance(codes_val, list):
                retry_exit_codes = [int(c) for c in codes_val if isinstance(c, (int, str)) and str(c).isdigit()]

        # GitLab-aligned allow_failure parsing
        af_cfg = job_data.get("allow_failure", False)
        allow_failure = False
        allow_failure_exit_codes: list[int] = []

        if isinstance(af_cfg, bool):
            allow_failure = af_cfg
        elif isinstance(af_cfg, dict):
            allow_failure = True
            codes_val = af_cfg.get("exit_codes", [])
            if isinstance(codes_val, int):
                allow_failure_exit_codes = [int(codes_val)]
            elif isinstance(codes_val, list):
                allow_failure_exit_codes = [int(c) for c in codes_val if isinstance(c, (int, str)) and str(c).isdigit()]

        # needs: DAG dependencies
        needs, needs_without_artifacts = parse_needs(job_data.get("needs"))

        # timeout: maximum seconds the job may run
        timeout = parse_duration(job_data.get("timeout"))

        # artifacts
        artifacts_paths: list[str] = []
        artifacts_when = "on_success"
        artifacts_dotenv: str | None = None
        artifacts_raw = job_data.get("artifacts", {})
        if isinstance(artifacts_raw, dict):
            paths_val = artifacts_raw.get("paths", [])
            if isinstance(paths_val, list):
                artifacts_paths = [str(p) for p in paths_val if isinstance(p, str)]
            when_val = artifacts_raw.get("when", "on_success")
            if when_val in {"on_success", "on_failure", "always"}:
                artifacts_when = when_val
            # artifacts: reports: dotenv: — pipeline variable passing via dotenv file
            reports_val = artifacts_raw.get("reports", {})
            if isinstance(reports_val, dict):
                dotenv_val = reports_val.get("dotenv")
                if isinstance(dotenv_val, str) and dotenv_val:
                    artifacts_dotenv = dotenv_val
                elif isinstance(dotenv_val, list) and dotenv_val:
                    # GitLab accepts a list; we take the first entry
                    artifacts_dotenv = str(dotenv_val[0])

        # cache: job-level cache overrides the top-level default wholesale
        # (no merge, matching GitLab); cache: [] / cache: {} disables.
        cache = (
            self.parse_cache_entries(job_data.get("cache"))
            if "cache" in job_data
            else list(global_cache) if global_cache else []
        )

        # dependencies: None means "inherit all" (GitLab default)
        dependencies: list[str] | None = None
        deps_raw = job_data.get("dependencies")
        if deps_raw is not None:
            dependencies = [str(d) for d in deps_raw if isinstance(d, (str, int))] if isinstance(deps_raw, list) else []

        # rules: conditional execution
        rules = parse_rule_configs(job_data.get("rules", []))

        # only/except and other keywords that decide whether the job may run at all
        only_refs, only_problems = parse_ref_filter(job_data.get("only"), "only")
        except_refs, except_problems = parse_ref_filter(job_data.get("except"), "except")
        unsupported = [*only_problems, *except_problems]
        if "trigger" in job_data:
            unsupported.append("trigger")

        # when keyword
        when = job_data.get("when", "on_success")
        if when not in {"on_success", "on_failure", "always", "manual", "never", "delayed"}:
            when = "on_success"
        if when == "delayed":
            # GitLab honours `start_in:` and waits before launching. Bitrab has
            # no scheduler so we run it immediately as on_success — flag it so
            # users don't think their deploy gate is doing anything.
            start_in = job_data.get("start_in")
            extra = f" (start_in={start_in!r})" if start_in else ""
            safe_print(f"⚠️  Job '{name}' uses when: delayed{extra} — bitrab ignores start_in and runs it immediately.")

        return JobConfig(
            name=name,
            stage=job_data.get("stage", "test"),
            script=self.ensure_list(job_data.get("script", [])),
            variables=variables,
            before_script=before_script,
            after_script=after_script,
            retry_max=retry_max,
            retry_when=retry_when,
            retry_exit_codes=retry_exit_codes,
            allow_failure=allow_failure,
            allow_failure_exit_codes=allow_failure_exit_codes,
            when=when,
            rules=rules,
            needs=needs,
            needs_without_artifacts=needs_without_artifacts,
            timeout=timeout,
            artifacts_paths=artifacts_paths,
            artifacts_when=artifacts_when,
            artifacts_dotenv=artifacts_dotenv,
            dependencies=dependencies,
            cache=cache,
            only_refs=only_refs,
            except_refs=except_refs,
            unsupported=unsupported,
            resource_group=(str(job_data["resource_group"]) if job_data.get("resource_group") is not None else None),
        )

    def expand_parallel_jobs(
        self,
        jobs: list[JobConfig],
        raw_config: dict[str, Any],
    ) -> list[JobConfig]:
        """Expand jobs that use ``parallel: N`` or ``parallel: matrix:`` into multiple jobs.

        GitLab CI semantics:
        - ``parallel: N`` creates N copies named ``job_name N/N`` with
          ``CI_NODE_INDEX`` (1-based) and ``CI_NODE_TOTAL`` set.
        - ``parallel: matrix: [...]`` computes the Cartesian product of the
          variable lists and creates one job per combination, named
          ``job_name: [VAR1=val1, VAR2=val2]``.
        """
        expanded: list[JobConfig] = []

        for job in jobs:
            raw_job = raw_config.get(job.name, {})
            parallel_raw = raw_job.get("parallel") if isinstance(raw_job, dict) else None

            if parallel_raw is None:
                expanded.append(job)
                continue

            if isinstance(parallel_raw, int):
                # parallel: N — create N copies
                n = max(1, min(parallel_raw, 200))
                for idx in range(1, n + 1):
                    clone = dataclasses.replace(
                        job,
                        name=f"{job.name} {idx}/{n}",
                        parallel_total=n,
                        parallel_index=idx,
                        variables={**job.variables, "CI_NODE_INDEX": str(idx), "CI_NODE_TOTAL": str(n)},
                    )
                    expanded.append(clone)

            elif isinstance(parallel_raw, dict) and "matrix" in parallel_raw:
                matrix_entries = parallel_raw["matrix"]
                if not isinstance(matrix_entries, list):
                    expanded.append(job)
                    continue

                # Each matrix entry is a dict where values can be scalars or lists.
                # We compute the Cartesian product within each entry, then concatenate
                # all entries to get the full set of combinations.
                all_combos: list[dict[str, str]] = []
                for entry in matrix_entries:
                    if not isinstance(entry, dict):
                        continue
                    keys = sorted(entry.keys())
                    value_lists: list[list[str]] = []
                    for key in keys:
                        val = entry[key]
                        if isinstance(val, list):
                            value_lists.append([stringify_variable(v) for v in val])
                        else:
                            value_lists.append([stringify_variable(val)])
                    for combo in itertools.product(*value_lists):
                        all_combos.append(dict(zip(keys, combo, strict=False)))

                if not all_combos:
                    expanded.append(job)
                    continue

                total = len(all_combos)
                for idx, matrix_combo in enumerate(all_combos, 1):
                    # GitLab names matrix jobs as: "job_name: [K1=V1, K2=V2]"
                    label = ", ".join(f"{k}={v}" for k, v in sorted(matrix_combo.items()))
                    clone = dataclasses.replace(
                        job,
                        name=f"{job.name}: [{label}]",
                        parallel_total=total,
                        parallel_index=idx,
                        variables={
                            **job.variables,
                            **matrix_combo,
                            "CI_NODE_INDEX": str(idx),
                            "CI_NODE_TOTAL": str(total),
                        },
                    )
                    expanded.append(clone)
            else:
                expanded.append(job)

        return expanded

    @staticmethod
    def resolve_expanded_needs(jobs: list[JobConfig]) -> list[JobConfig]:
        """Rewrite ``needs`` entries that reference a job that was expanded by ``parallel:``.

        If job A has ``needs: [B]`` but B was expanded into ``B 1/3``, ``B 2/3``,
        ``B 3/3``, then A's needs list is rewritten to depend on all three
        expanded instances.  References that match an existing job name are left
        unchanged.
        """
        existing_names = {j.name for j in jobs}

        # Build a map: original_name -> list of expanded names
        # Expanded jobs have parallel_total > 0 and their name differs from
        # the original.  We derive the original name by stripping the suffix.
        expanded_map: dict[str, list[str]] = {}
        for job in jobs:
            if job.parallel_total > 0:
                # Parallel: N pattern: "original N/N"
                # Matrix pattern: "original: [KEY=VAL]"
                # We need the original name. We can infer it:
                #   - For "name K/N": everything before " K/N"
                #   - For "name: [...]": everything before ": ["
                if ": [" in job.name:
                    orig = job.name.split(": [")[0]
                elif "/" in job.name:
                    # "original 1/3" -> strip " 1/3"
                    parts = job.name.rsplit(" ", 1)
                    orig = parts[0] if len(parts) == 2 and "/" in parts[1] else job.name
                else:
                    continue
                expanded_map.setdefault(orig, []).append(job.name)

        if not expanded_map:
            return jobs

        def resolve(names: list[str]) -> list[str]:
            resolved: list[str] = []
            for name in names:
                if name not in existing_names and name in expanded_map:
                    resolved.extend(expanded_map[name])
                else:
                    resolved.append(name)
            return resolved

        for job in jobs:
            if job.needs is not None:
                job.needs = resolve(job.needs)
                job.needs_without_artifacts = resolve(job.needs_without_artifacts)
            if job.dependencies is not None:
                job.dependencies = resolve(job.dependencies)
            for rule in job.rules:
                if rule.needs is not None:
                    rule.needs = resolve(rule.needs)
                    rule.needs_without_artifacts = resolve(rule.needs_without_artifacts)

        return jobs

    def ensure_list(self, value: Any) -> list[str]:
        """
        Ensure a script value is a flat list.

        Args:
            value: A string, or a list that may contain nested lists (YAML
                anchors used as list items produce those).

        Returns:
            The commands in order.
        """
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [
                command for item in value for command in (self.ensure_list(item) if isinstance(item, list) else [item])
            ]
        return []


def reject_unsupported_jobs(pipeline: PipelineConfig) -> None:
    """Refuse a run that would start jobs bitrab cannot run faithfully.

    Running them anyway would report success for work that never happened, or start
    a deploy whose filter was not understood.
    """
    problems = [
        f"'{job.name}' uses {', '.join(job.unsupported)}"
        for job in pipeline.jobs
        if job.unsupported and job.when not in {"never", "manual"}
    ]
    if problems:
        raise GitlabRunnerError(
            f"Not supported locally: {'; '.join(problems)}. Use --jobs or --stage to run the other jobs."
        )


class LocalGitLabRunner:
    """
    Main runner class that orchestrates the entire pipeline execution.

    Attributes:
        base_path: The base path for resolving configuration files.
        loader: The ConfigurationLoader instance for loading configurations.
        processor: The PipelineProcessor instance for processing configurations.
    """

    def __init__(self, base_path: Path | None = None):
        self.base_path = (base_path or Path.cwd()).resolve()
        self.loader = ConfigurationLoader(self.base_path)
        self.processor = PipelineProcessor()
        self.job_executor: JobExecutor | None = None
        self.orchestrator: StageOrchestrator | None = None

    def run_pipeline(
        self,
        config_path: Path | None = None,
        maximum_degree_of_parallelism: int | None = None,
        dry_run: bool = False,
        use_tui: bool = False,
        ci_mode: bool = False,
        job_filter: list[str] | None = None,
        stage_filter: list[str] | None = None,
        parallel_backend: str | None = None,
        serial: bool | None = None,
        use_worktrees: bool | None = None,
        exit_on_completion: bool = False,
        input_values: dict[str, Any] | None = None,
        prompt_missing_inputs: bool = False,
        no_cache: bool = False,
        incremental: bool = False,
        refresh: bool = False,
        offline: bool = False,
        changed: bool = False,
        changes_base: str | None = None,
        no_include_cache: bool = False,
    ) -> bool:
        """
        Run the complete pipeline.

        Args:
            config_path: Path to the pipeline configuration file.
            maximum_degree_of_parallelism: How many jobs can run at same time.
            dry_run: Do we really run jobs.
            use_tui: Use Textual TUI with per-job tabs.
            ci_mode: CI mode - jobs write to files, output printed after each stage.
            job_filter: If given, only run jobs whose names are in this list.
            stage_filter: If given, only run jobs whose stages are in this list.
            parallel_backend: Backend name (e.g., 'multiprocessing', 'threading', 'sequential').
            serial: Run jobs one at a time, safe for mutating jobs.
            use_worktrees: Use git to run all jobs in parallel even if some of them mutate the file system
            exit_on_completion: Close TUI automatically when the pipeline finishes.
            input_values: Root pipeline input values for ``spec:inputs``.
            prompt_missing_inputs: Prompt interactively for missing required root inputs.
            no_cache: Bypass ``cache:`` restore and save for this run.
            incremental: Skip jobs whose fingerprint matches a recorded
                success (fingerprint memoization).
            refresh: With *incremental*: run every job anyway but record
                fresh fingerprints.  Implies *incremental*.
            offline: Resolve remote includes only from the vendor snapshot.
            changed: Run jobs affected by the local changed-file set.
            changes_base: Explicit git ref used as the local changes baseline.
            no_include_cache: Bypass transparent remote-include cache reads and writes.

        Raises:
            GitLabCIError: If there is an error in the pipeline configuration.
            Exception: For unexpected errors.
        """
        # Load and process configuration
        self.loader.offline = offline
        self.loader.no_include_cache = no_include_cache
        raw_config = self.loader.load_config_with_inputs(
            config_path=config_path,
            input_values=input_values,
            prompt_missing_inputs=prompt_missing_inputs,
        )
        from bitrab.changes import ChangeResolver, select_changed_jobs

        change_resolver = ChangeResolver(self.base_path, changes_base)
        raw_config, workflow_skipped = apply_workflow_rules(raw_config, self.base_path, change_resolver)
        if workflow_skipped:
            safe_print("⏭️  Pipeline skipped by workflow:rules (run exit code 3).")
            return False
        pipeline = self.processor.process_config(raw_config)
        if changed:
            changed_names = select_changed_jobs(pipeline, change_resolver.resolve())
            pipeline = filter_pipeline(pipeline, jobs=sorted(changed_names))
            if not pipeline.jobs:
                safe_print("✅ No jobs are affected by the changed-file set.")
                return True
            safe_print(f"🧭 Changed-file selection kept {len(pipeline.jobs)} job(s).")

        # Apply job/stage filters with warnings for unknown names
        if job_filter is not None or stage_filter is not None:
            if job_filter is not None:
                known_jobs = {j.name for j in pipeline.jobs}
                for name in job_filter:
                    if name not in known_jobs:
                        safe_print(f"⚠️  Unknown job: '{name}' (not found in pipeline)")
            if stage_filter is not None:
                known_stages = set(pipeline.stages)
                for name in stage_filter:
                    if name not in known_stages:
                        safe_print(f"⚠️  Unknown stage: '{name}' (not found in pipeline)")
            pipeline = filter_pipeline(pipeline, jobs=job_filter, stages=stage_filter)
            if not pipeline.jobs:
                safe_print("⚠️  No jobs match the given filter — nothing to run.")
                return True

        # Set up execution components
        variable_manager = VariableManager(pipeline.variables, project_dir=self.base_path)

        for job in pipeline.jobs:
            evaluate_rules(
                job,
                variable_manager.rules_environment(job),
                project_dir=self.base_path,
                change_resolver=change_resolver,
            )
        reject_unsupported_jobs(pipeline)

        self.job_executor = JobExecutor(
            variable_manager, dry_run=dry_run, project_dir=self.base_path, cache_enabled=not no_cache
        )

        # --incremental fingerprint memoization.  --refresh implies the
        # machinery is active (fingerprints are recorded) but every job runs.
        fingerprints = None
        if incremental or refresh:
            from bitrab.execution.fingerprint import FingerprintManager

            fingerprints = FingerprintManager(self.base_path, refresh=refresh)

        from bitrab.mutation import (
            WorktreeConfig,
            load_mutation_config,
            load_parallel_config,
            load_serial_config,
            load_worktree_config,
        )

        mutation_config = load_mutation_config(self.base_path)
        parallel_config = load_parallel_config(self.base_path)
        if parallel_backend is not None:
            parallel_config = dataclasses.replace(parallel_config, backend=parallel_backend)

        worktree_config = load_worktree_config(self.base_path)
        if use_worktrees is not None:
            worktree_config = WorktreeConfig(enabled=use_worktrees, root=worktree_config.root)

        serial_config = load_serial_config(self.base_path)
        serial_active = serial_config.enabled if serial is None else bool(serial)
        if dry_run and not serial_active and parallel_backend is None and parallel_config.backend == "process":
            # Dry runs never execute user scripts, so process isolation adds spawn
            # cost without providing any safety benefit.
            parallel_config = dataclasses.replace(parallel_config, backend="thread")
        if serial_active:
            # Pin degree of parallelism to 1 — one job at a time, shared cwd.
            # Formatters / autofixers that mutate the real tree must run like
            # this so their changes land in the working copy, not a throwaway
            # worktree.
            maximum_degree_of_parallelism = 1
            worktree_config = WorktreeConfig(enabled=False, root=worktree_config.root)
            safe_print("🔒 Serial mode: running one job at a time in the project root (worktrees disabled).")

        started_at = time.time()
        orchestrator: Any
        if use_tui or (ci_mode and not dry_run):
            from bitrab.tui.orchestrator import TUIOrchestrator

            orchestrator = TUIOrchestrator(
                self.job_executor,
                maximum_degree_of_parallelism=maximum_degree_of_parallelism,
                mutation_config=mutation_config,
                parallel_backend=parallel_config,
                worktree_config=worktree_config,
                fingerprints=fingerprints,
            )
        else:
            orchestrator = self.orchestrator = StageOrchestrator(
                self.job_executor,
                maximum_degree_of_parallelism=maximum_degree_of_parallelism,
                dry_run=dry_run,
                mutation_config=mutation_config,
                parallel_backend=parallel_config,
                worktree_config=worktree_config,
                fingerprints=fingerprints,
            )

        try:
            if use_tui:
                from bitrab.tui.app import PipelineApp

                orchestrator.prepare_for_tui()
                app = PipelineApp(pipeline, orchestrator, close_on_completion=exit_on_completion)
                exit_code = app.run()
                if app.internal_error is not None:
                    raise app.internal_error
                if exit_code:
                    raise RuntimeError("Pipeline failed — see TUI output for details")
            elif ci_mode and not dry_run:
                orchestrator.execute_pipeline_ci(pipeline)
            else:
                orchestrator.execute_pipeline(pipeline)
        finally:
            # A failed run is the one whose log matters most.
            if not dry_run and orchestrator.event_collector is not None:
                persist_run_log(self.base_path, orchestrator.event_collector, started_at, pipeline)
        return True


def persist_run_log(
    project_dir: Path,
    event_collector: Any,
    started_at: float,
    pipeline: Any,
) -> None:
    """Write a run log to .bitrab/logs/<run_id>/ — silently ignore errors."""
    import logging

    try:
        from bitrab.folder import maybe_warn_size, write_run_log

        summary = event_collector.summary()
        events = event_collector.events

        events_json = [
            {
                "event_type": e.event_type.value,
                "timestamp": e.timestamp,
                "wall_time": e.wall_time,
                "stage": e.stage,
                "job": e.job,
                "data": e.data,
            }
            for e in events
        ]

        # Build matrix metadata: for each expanded job record its combination.
        matrix_jobs: list[dict[str, Any]] = []
        for job in pipeline.jobs:
            if job.parallel_total > 0:
                entry: dict[str, Any] = {
                    "name": job.name,
                    "parallel_index": job.parallel_index,
                    "parallel_total": job.parallel_total,
                }
                # Include the variables that differ between instances.
                # CI_NODE_INDEX / CI_NODE_TOTAL are always present; for matrix
                # jobs the user-defined combo keys are mixed in as well.
                entry["ci_node_index"] = job.variables.get("CI_NODE_INDEX")
                entry["ci_node_total"] = job.variables.get("CI_NODE_TOTAL")
                if ": [" in job.name:
                    # matrix job — record the combination variables
                    label_part = job.name.split(": [", 1)[1].rstrip("]")
                    combo: dict[str, str] = {}
                    for pair in label_part.split(", "):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            combo[k] = v
                    if combo:
                        entry["matrix_combo"] = combo
                matrix_jobs.append(entry)

        meta = {
            "started_at": started_at,
            "success": summary.success,
            "total_duration_s": summary.total_duration_s,
            "job_count": len(pipeline.jobs),
        }
        if matrix_jobs:
            meta["matrix_jobs"] = matrix_jobs

        write_run_log(project_dir, events_json, summary.format_text(), meta)

        warn = maybe_warn_size(project_dir)
        if warn:
            safe_print(warn)
    except Exception as exc:  # pylint: disable=broad-except
        logging.getLogger(__name__).debug("Failed to persist run log: %s", exc)
