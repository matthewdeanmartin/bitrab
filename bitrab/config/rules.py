from __future__ import annotations

import glob
from pathlib import Path

from bitrab.changes import ChangeResolver, changes_match
from bitrab.config.expressions import evaluate_expression
from bitrab.config.refs import refs_allow
from bitrab.models.pipeline import JobConfig, RuleConfig


def evaluate_rules(
    job: JobConfig,
    env: dict[str, str],
    project_dir: Path | None = None,
    change_resolver: ChangeResolver | None = None,
) -> None:
    """
    Evaluate rules for a job and update its configuration accordingly.

    If rules are present, they are evaluated in order. The first matching rule
    determines the job's 'when', 'allow_failure', 'variables', and 'needs'.
    If no rule matches, the job's 'when' is set to 'never'.

    If no rules are present, the job's existing 'when' is preserved unless its
    ``only:`` / ``except:`` ref filters exclude it.
    """
    if not job.rules:
        if not refs_allow(job.only_refs, job.except_refs, env):
            job.when = "never"
        return

    matched_rule = None
    for rule in job.rules:
        if rule_matches(rule, env, project_dir, change_resolver):
            matched_rule = rule
            break

    if matched_rule:
        # A rule without its own 'when' keeps the job-level one, so a manual job stays manual.
        if matched_rule.when is not None:
            job.when = matched_rule.when

        if matched_rule.allow_failure is not None:
            job.allow_failure = matched_rule.allow_failure

        if matched_rule.variables:
            job.variables.update(matched_rule.variables)

        if matched_rule.needs is not None:
            job.needs = matched_rule.needs
            job.needs_without_artifacts = matched_rule.needs_without_artifacts
    else:
        # If no rule matches, the job is excluded
        job.when = "never"


def rule_matches(
    rule: RuleConfig,
    env: dict[str, str],
    project_dir: Path | None = None,
    change_resolver: ChangeResolver | None = None,
) -> bool:
    """Check if a single rule matches the current environment.

    Every declared condition must pass (AND semantics).
    """
    if rule.if_expr is not None:
        if not evaluate_expression(rule.if_expr, env):
            return False

    if rule.exists is not None:
        if not evaluate_exists(rule.exists, project_dir):
            return False

    if rule.changes is not None:
        resolver = change_resolver or ChangeResolver(project_dir or Path("."))
        if not changes_match(rule.changes, resolver.resolve(rule.compare_to)):
            return False

    return True


def evaluate_exists(patterns: list[str], project_dir: Path | None) -> bool:
    """Return True if at least one pattern matches an existing file under project_dir."""
    base = project_dir or Path(".")
    for pattern in patterns:
        # glob.glob handles wildcards; also do a plain exists check for literal paths
        matches = glob.glob(str(base / pattern), recursive=True)
        if matches:
            return True
    return False
