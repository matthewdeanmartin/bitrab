"""Evaluation of the deprecated ``only:`` / ``except:`` ref filters.

Ref names, ``/regex/``, ``branches``, ``tags`` and pipeline-source keywords are
supported.  Other sub-keys (``variables:``, ``changes:``, ``kubernetes:``) are
reported as unsupported so that the job is refused instead of run unfiltered.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bitrab.config.expressions import compile_regex_literal

IRREGULAR_PLURALS = {"push": "pushes"}


def parse_ref_filter(raw: Any, keyword: str) -> tuple[list[str] | None, list[str]]:
    """Return ``(refs, unsupported reasons)`` for an ``only:`` or ``except:`` value."""
    if raw is None:
        return None, []
    if isinstance(raw, str):
        return [raw], []
    if isinstance(raw, list):
        return [str(ref) for ref in raw], []
    if isinstance(raw, dict):
        refs, problems = parse_ref_filter(raw.get("refs"), keyword)
        return refs, [*problems, *(f"{keyword}: {key}" for key in raw if key != "refs")]
    return None, [keyword]


def current_ref(env: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(kind, name)`` of the ref this pipeline runs for.

    A checked-out branch wins over a tag on the same commit, so working on a branch
    whose HEAD happens to be tagged does not start tag-only (release) jobs.
    """
    if env.get("CI_PIPELINE_SOURCE") == "merge_request_event":
        return "merge_request", ""
    branch = env.get("CI_COMMIT_BRANCH", "")
    if branch:
        return "branch", branch
    tag = env.get("CI_COMMIT_TAG", "")
    return ("tag", tag) if tag else ("", "")


def ref_matches(pattern: str, env: Mapping[str, str]) -> bool:
    """Return True if one ``only:`` / ``except:`` entry matches the current pipeline."""
    regex = compile_regex_literal(pattern)
    if regex is None and "@" in pattern:
        pattern, project_path = pattern.split("@", 1)
        if project_path != env.get("CI_PROJECT_PATH", ""):
            return False
        regex = compile_regex_literal(pattern)

    kind, name = current_ref(env)
    if (kind, pattern) in {("tag", "tags"), ("branch", "branches")}:
        return True
    source = env.get("CI_PIPELINE_SOURCE", "").removesuffix("_event")
    if source and pattern in {source, IRREGULAR_PLURALS.get(source, f"{source}s")}:
        return True
    if kind not in {"branch", "tag"}:
        return False
    return regex.search(name) is not None if regex else pattern == name


def refs_allow(only: list[str] | None, except_refs: list[str] | None, env: Mapping[str, str]) -> bool:
    """Return True if the ``only:`` / ``except:`` ref filters let a job into the pipeline."""
    if only is not None and not any(ref_matches(ref, env) for ref in only):
        return False
    return not any(ref_matches(ref, env) for ref in except_refs or [])
