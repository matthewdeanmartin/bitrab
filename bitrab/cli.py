"""
Bitrab - Local GitLab CI Runner
A tool for running GitLab CI pipelines locally.
"""

from __future__ import annotations

import argparse
import logging
import math
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from bitrab.__about__ import __version__
from bitrab.config.paths import project_root_for
from bitrab.console import configure_stdio, safe_print
from bitrab.exceptions import BitrabError, GitlabRunnerError

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from bitrab.config.loader import ConfigurationLoader as ConfigurationLoaderType
    from bitrab.config.validate_pipeline import GitLabCIValidator as GitLabCIValidatorType
    from bitrab.plan import LocalGitLabRunner as LocalGitLabRunnerType
    from bitrab.plan import PipelineProcessor as PipelineProcessorType
else:
    ConfigurationLoaderType = Any
    GitLabCIValidatorType = Any
    LocalGitLabRunnerType = Any
    PipelineProcessorType = Any

configure_stdio()

__license__ = """MIT License

Copyright (c) 2025 Matthew Dean Martin

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

DEBUG = False

ConfigurationLoader: type[ConfigurationLoaderType] | None = None
PipelineProcessor: type[PipelineProcessorType] | None = None
LocalGitLabRunner: type[LocalGitLabRunnerType] | None = None
GitLabCIValidator: type[GitLabCIValidatorType] | None = None
check_capabilities: Callable[[dict[str, Any]], list[Any]] | None = None


def _ensure_config_dependencies() -> None:
    """Populate config loading/parsing imports lazily so --help stays cheap."""
    global ConfigurationLoader, PipelineProcessor

    if ConfigurationLoader is None:
        from bitrab.config.loader import ConfigurationLoader as ConfigurationLoaderImpl

        ConfigurationLoader = ConfigurationLoaderImpl
    if PipelineProcessor is None:
        from bitrab.plan import PipelineProcessor as PipelineProcessorImpl

        PipelineProcessor = PipelineProcessorImpl


def _ensure_runner_dependency() -> None:
    """Populate pipeline runner imports lazily."""
    global LocalGitLabRunner

    if LocalGitLabRunner is None:
        from bitrab.plan import LocalGitLabRunner as LocalGitLabRunnerImpl

        LocalGitLabRunner = LocalGitLabRunnerImpl


def _ensure_validation_dependencies() -> None:
    """Populate validation/capabilities imports lazily."""
    global GitLabCIValidator, check_capabilities

    if GitLabCIValidator is None:
        from bitrab.config.validate_pipeline import GitLabCIValidator as GitLabCIValidatorImpl

        GitLabCIValidator = GitLabCIValidatorImpl
    if check_capabilities is None:
        from bitrab.config.capabilities import check_capabilities as check_capabilities_impl

        check_capabilities = check_capabilities_impl


def _get_configuration_loader() -> type[ConfigurationLoaderType]:
    _ensure_config_dependencies()
    return cast(type[ConfigurationLoaderType], ConfigurationLoader)


def _get_pipeline_processor() -> type[PipelineProcessorType]:
    _ensure_config_dependencies()
    return cast(type[PipelineProcessorType], PipelineProcessor)


def _get_local_gitlab_runner() -> type[LocalGitLabRunnerType]:
    _ensure_runner_dependency()
    return cast(type[LocalGitLabRunnerType], LocalGitLabRunner)


def _get_gitlab_ci_validator() -> type[GitLabCIValidatorType]:
    _ensure_validation_dependencies()
    return cast(type[GitLabCIValidatorType], GitLabCIValidator)


def _get_check_capabilities() -> Callable[[dict[str, Any]], list[Any]]:
    _ensure_validation_dependencies()
    return cast(Callable[[dict[str, Any]], list[Any]], check_capabilities)


def setup_logging(verbose: bool, quiet: bool) -> None:
    """Configure logging based on verbosity flags."""
    if quiet:
        level = logging.ERROR
    elif verbose:
        level = logging.DEBUG
    else:
        level = logging.INFO

    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")


def resolve_config_path(explicit_config: str | None) -> Path:
    """Resolve the config file path from up to three candidate locations.

    When the user supplies an explicit path, use it as-is.  When no path is
    given, search in priority order:

      1. ``.bitrab/.bitrab-ci.yml``  — project-local bitrab config folder
      2. ``.bitrab-ci.yml``          — root-level bitrab override
      3. ``.gitlab-ci.yml``          — standard GitLab CI file (fallback)

    A warning is logged whenever more than one candidate exists so the user
    knows which file was chosen.

    This is intentionally centralised here so that every command (run, validate,
    list, graph, debug, watch) follows the exact same resolution rule and the
    user can never accidentally validate one file and run another.
    """
    if explicit_config:
        return Path(explicit_config)

    dot_bitrab_dir = Path(".bitrab") / ".bitrab-ci.yml"
    root_bitrab = Path(".bitrab-ci.yml")
    gitlab_ci = Path(".gitlab-ci.yml")

    candidates = [p for p in (dot_bitrab_dir, root_bitrab, gitlab_ci) if p.exists()]

    if len(candidates) > 1:
        names = ", ".join(str(p) for p in candidates)
        chosen = candidates[0]
        logger.warning(
            "Multiple CI config files found (%s). Using %s — pass -c <path> explicitly to use a different one.",
            names,
            chosen,
        )
        return chosen

    if candidates:
        return candidates[0]

    return gitlab_ci


def parse_input_args(values: list[str] | None) -> dict[str, str]:
    """Parse repeated ``--input KEY=VALUE`` CLI arguments."""
    parsed: dict[str, str] = {}
    for raw in values or []:
        if "=" not in raw:
            raise GitlabRunnerError(f"Invalid --input value {raw!r}; expected KEY=VALUE")
        key, _, value = raw.partition("=")
        key = key.strip()
        if not key:
            raise GitlabRunnerError(f"Invalid --input value {raw!r}; key cannot be empty")
        parsed[key] = value
    return parsed


def input_prompt_enabled(args: argparse.Namespace) -> bool:
    """Return True when the command may prompt for missing root inputs."""
    return bool(getattr(args, "prompt_inputs", False) and sys.stdin.isatty())


def serial_choice(args: argparse.Namespace) -> bool | None:
    """Return the command line's serial setting, or None to use pyproject.toml.

    An explicit ``--parallel`` overrides ``serial = true``, so that a project can run
    serially on a developer's machine and in parallel in CI.
    """
    if getattr(args, "serial", False):
        return True
    return None if getattr(args, "parallel", None) is None else False


@contextmanager
def stop_on_terminate() -> Iterator[None]:
    """Treat SIGTERM like Ctrl-C while a pipeline runs.

    CI systems and ``timeout`` stop bitrab with SIGTERM.  Jobs run in sessions of their
    own, so dying at once would leave them behind.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def worktree_choice(args: argparse.Namespace) -> bool | None:
    """Return the command line's worktree setting, or None to use pyproject.toml."""
    if getattr(args, "worktrees", False):
        return True
    return False if getattr(args, "no_worktrees", False) else None


def add_worktree_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the worktree isolation switches to a subcommand parser."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--worktrees",
        action="store_true",
        help="Run each parallel job in its own git worktree of HEAD. Uncommitted changes are not visible there.",
    )
    group.add_argument(
        "--no-worktrees",
        action="store_true",
        help="Share the project directory between parallel jobs (default; overrides pyproject.toml).",
    )


def add_input_arguments(parser: argparse.ArgumentParser) -> None:
    """Add root pipeline input options to a subcommand parser."""
    parser.add_argument(
        "--input",
        dest="inputs",
        action="append",
        metavar="KEY=VALUE",
        help="Set a root pipeline input declared with spec:inputs. May be repeated.",
    )
    parser.add_argument(
        "--prompt-inputs",
        action="store_true",
        help="Prompt interactively for missing required root pipeline inputs.",
    )


def load_and_process_config(
    config_path: Path,
    input_values: dict[str, str] | None = None,
    prompt_missing_inputs: bool = False,
    offline: bool = False,
    no_include_cache: bool = False,
) -> tuple[dict[str, Any], Any]:
    """Load and process configuration, returning raw config and pipeline config."""
    try:
        loader = _get_configuration_loader()(
            base_path=project_root_for(config_path),
            offline=offline,
            no_include_cache=no_include_cache,
        )
        processor = _get_pipeline_processor()()

        raw_config = loader.load_config_with_inputs(
            config_path,
            input_values=input_values,
            prompt_missing_inputs=prompt_missing_inputs,
        )
        from bitrab.plan import apply_workflow_rules

        raw_config, workflow_skipped = apply_workflow_rules(raw_config, project_root_for(config_path))
        pipeline_config = processor.process_config(raw_config)
        pipeline_config.workflow_skipped = workflow_skipped

        return raw_config, pipeline_config
    except (BitrabError, GitlabRunnerError) as e:
        safe_print(f"❌ Configuration error: {e}", file=sys.stderr)
        raise
    except Exception as e:
        safe_print(f"❌ Unexpected error loading config: {e}", file=sys.stderr)
        raise


def cmd_run(args: argparse.Namespace) -> None:
    """Execute the pipeline or specific jobs."""
    from bitrab.tui.ci_mode import is_ci_mode, should_use_tui

    config_path = resolve_config_path(args.config)

    if not config_path.exists():
        safe_print(f"❌ Configuration file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    try:
        runner = _get_local_gitlab_runner()(base_path=project_root_for(config_path))

        job_filter: list[str] | None = args.jobs or None
        stage_filter: list[str] | None = args.stage or None

        use_tui = should_use_tui(args)
        ci_mode = is_ci_mode() and not use_tui

        if args.dry_run:
            safe_print("🔎 Dry-run mode enabled — jobs will only report what would run and will succeed.")

        # --serial forces one-job-at-a-time + no worktrees (for autofixers).
        # --worktrees / --no-worktrees override pyproject.toml without forcing serial execution.
        serial = serial_choice(args)
        use_worktrees = worktree_choice(args)

        yes = getattr(args, "yes", False)
        if not ci_mode and not serial and not yes:
            from bitrab.git_worktree import is_repo_dirty
            from bitrab.mutation import load_worktree_config

            worktrees_active = use_worktrees
            if worktrees_active is None:
                worktrees_active = load_worktree_config(project_root_for(config_path)).enabled
            if worktrees_active and is_repo_dirty(project_root_for(config_path)):
                safe_print(
                    "⚠️  Your working tree has uncommitted changes.  Worktrees check out HEAD,\n   so those changes will NOT be visible to jobs running in parallel.\n",
                    file=sys.stderr,
                )
                if not sys.stdin.isatty():
                    safe_print(
                        "   Non-interactive mode: running in parallel (pass --yes to suppress this warning, --serial to run serially).",
                        file=sys.stderr,
                    )
                else:
                    answer = (
                        input("   Run anyway in parallel (p), switch to serial (s), or quit (q)? [p/s/q]: ")
                        .strip()
                        .lower()
                    )
                    if answer == "q":
                        sys.exit(0)
                    elif answer == "s":
                        serial = True

        with stop_on_terminate():
            completed = runner.run_pipeline(
                config_path=config_path,
                maximum_degree_of_parallelism=args.parallel,
                dry_run=args.dry_run,
                use_tui=use_tui,
                ci_mode=ci_mode,
                job_filter=job_filter,
                stage_filter=stage_filter,
                parallel_backend=getattr(args, "parallel_backend", None),
                serial=serial,
                use_worktrees=use_worktrees,
                exit_on_completion=getattr(args, "exit_on_completion", False),
                input_values=parse_input_args(getattr(args, "inputs", None)),
                prompt_missing_inputs=input_prompt_enabled(args),
                no_cache=getattr(args, "no_cache", False),
                incremental=getattr(args, "incremental", False),
                refresh=getattr(args, "refresh", False),
                offline=getattr(args, "offline", False),
                changed=getattr(args, "changed", False),
                changes_base=getattr(args, "changes_base", None),
                no_include_cache=getattr(args, "no_include_cache", False),
            )
        if completed is False:
            sys.exit(3)

    except (BitrabError, GitlabRunnerError) as e:
        safe_print(f"❌ Execution error: {e}", file=sys.stderr)
        raise
    except KeyboardInterrupt:
        safe_print("\n🛑 Pipeline execution interrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        safe_print(f"❌ Unexpected error: {e}", file=sys.stderr)
        raise


def cmd_list(args: argparse.Namespace) -> None:
    """List all jobs in the pipeline."""
    config_path = resolve_config_path(args.config)

    if not config_path.exists():
        safe_print(f"❌ Configuration file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    raw_config, pipeline_config = load_and_process_config(
        config_path,
        input_values=parse_input_args(getattr(args, "inputs", None)),
        prompt_missing_inputs=input_prompt_enabled(args),
    )

    safe_print("📋 Pipeline Jobs:")
    safe_print(f"   Stages: {', '.join(pipeline_config.stages)}")
    safe_print()

    # Build a map from original job name -> parallel info from raw config.
    # Expanded jobs (e.g. "build 1/3" or "test: [X=1]") share the same
    # parallel_total; we use that plus the raw config to describe the group.
    parallel_info: dict[str, str] = {}
    for job_name, job_data in raw_config.items():
        if not isinstance(job_data, dict):
            continue
        parallel_raw = job_data.get("parallel")
        if parallel_raw is None:
            continue
        if isinstance(parallel_raw, int):
            parallel_info[job_name] = f"parallel: {parallel_raw} instances"
        elif isinstance(parallel_raw, dict) and "matrix" in parallel_raw:
            # Count total combinations
            matrix_entries = parallel_raw["matrix"]
            total = 0
            if isinstance(matrix_entries, list):
                for entry in matrix_entries:
                    if not isinstance(entry, dict):
                        continue
                    if entry:
                        total += math.prod(len(val) if isinstance(val, list) else 1 for val in entry.values())
            parallel_info[job_name] = f"matrix: {total} combinations"

    # Group expanded jobs back to their logical originals for display
    # so we show one line per logical job with an instance count annotation.
    seen_originals: set[str] = set()
    jobs_by_stage: dict[str, list[Any]] = {}
    for job in pipeline_config.jobs:
        # Determine the logical (pre-expansion) name
        if job.parallel_total > 0:
            if ": [" in job.name:
                orig = job.name.split(": [")[0]
            elif "/" in job.name:
                parts = job.name.rsplit(" ", 1)
                orig = parts[0] if len(parts) == 2 and "/" in parts[1] else job.name
            else:
                orig = job.name

            if orig in seen_originals:
                continue  # already added a representative for this group
            seen_originals.add(orig)

            # Create a display-only proxy with the original name
            import copy as copy_mod

            display_job = copy_mod.copy(job)
            display_job.name = orig
        else:
            display_job = job

        jobs_by_stage.setdefault(display_job.stage, []).append(display_job)

    for stage in pipeline_config.stages:
        stage_jobs = jobs_by_stage.get(stage, [])
        if stage_jobs:
            safe_print(f"🎯 Stage: {stage}")
            for job in stage_jobs:
                annotations = []
                if job.retry_max > 0:
                    annotations.append(f"retry: {job.retry_max}")
                if job.name in parallel_info:
                    annotations.append(parallel_info[job.name])
                elif job.parallel_total > 0:
                    # fallback: the original name wasn't in raw_config (shouldn't happen)
                    annotations.append(f"parallel: {job.parallel_total} instances")
                suffix = f" ({', '.join(annotations)})" if annotations else ""
                safe_print(f"   • {job.name}{suffix}")
            safe_print()
        else:
            safe_print(f"⏭️  Stage: {stage} (no jobs)")
            safe_print()


def cmd_validate(args: argparse.Namespace) -> None:
    """Validate the pipeline configuration."""
    import io
    import json

    from ruamel.yaml import YAML

    config_path = resolve_config_path(args.config)

    # When --json is requested, all human-readable progress text goes to stderr
    # so that stdout contains *only* the JSON payload and callers can safely
    # pipe `bitrab validate --json | jq ...` without filtering noise.
    human_out = sys.stderr if args.output_json else sys.stdout

    if not config_path.exists():
        safe_print(f"❌ Configuration file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    try:
        # 1. Bitrab config compilation. This handles local includes, spec:inputs
        # headers, and input interpolation before GitLab schema validation sees
        # the executable pipeline document.
        raw_config, pipeline_config = load_and_process_config(
            config_path,
            input_values=parse_input_args(getattr(args, "inputs", None)),
            prompt_missing_inputs=input_prompt_enabled(args),
            offline=getattr(args, "offline", False),
            no_include_cache=getattr(args, "no_include_cache", False),
        )

        # 2. Official Schema Validation
        safe_print(f"🔍 Validating {config_path} against GitLab CI schema...", file=human_out)
        validator = _get_gitlab_ci_validator()(offline=getattr(args, "offline", False))
        yaml_buffer = io.StringIO()
        YAML().dump(raw_config, yaml_buffer)
        yaml_content = yaml_buffer.getvalue()
        is_valid, schema_errors = validator.validate_ci_config(yaml_content)

        if not is_valid:
            safe_print("❌ Schema validation failed:", file=sys.stderr)
            for error in schema_errors:
                safe_print(f"   • {error}", file=sys.stderr)
            sys.exit(1)

        # 3. Capability validation — informational notes only.
        #
        # ERROR-level diagnostics (include:component, inputs:, trigger:) are
        # enforced by the loader via GitlabRunnerError *before* this point, so
        # load_and_process_config() will have already raised for those cases.
        # What remains here are WARNING-level diagnostics: features that bitrab
        # skips silently (image:, services:, workflow:, etc.) because their
        # absence is cosmetic or GitLab-side only.  We surface them as notes so
        # the user knows what will differ locally — but we do NOT fail validation
        # for them.  The whole point is to run one .gitlab-ci.yml both locally
        # and in GitLab without needing a second file.
        cap_diags = _get_check_capabilities()(raw_config)
        if cap_diags:
            safe_print(
                "ℹ️  Local execution notes (these features behave differently or are skipped locally):",
                file=human_out,
            )
            for d in cap_diags:
                safe_print(f"   • {d}", file=human_out)

        # 4. Structural/Semantic Validation
        errors = []
        warnings: list[str] = []

        # Check for empty pipeline
        if not pipeline_config.jobs:
            errors.append("No jobs defined in pipeline")

        # Check for jobs without scripts.  Undefined stages were already rejected by the processor.
        warnings.extend(
            f"Job '{job.name}' has no scripts to execute"
            for job in pipeline_config.jobs
            if not job.script and not job.before_script and not job.after_script
        )

        # Report results
        if errors:
            safe_print("❌ Semantic validation failed:", file=sys.stderr)
            for error in errors:
                safe_print(f"   • {error}", file=sys.stderr)
            sys.exit(1)

        if warnings:
            safe_print("⚠️  Validation passed with warnings:", file=human_out)
            for warning in warnings:
                safe_print(f"   • {warning}", file=human_out)

        safe_print("✅ Configuration is valid", file=human_out)
        if pipeline_config.workflow_skipped:
            safe_print("   ⏭️  workflow:rules would skip this pipeline", file=human_out)
        safe_print(
            f"   📊 Found {len(pipeline_config.jobs)} jobs across {len(pipeline_config.stages)} stages",
            file=human_out,
        )

        if args.output_json:
            pipeline_dict = {
                "stages": pipeline_config.stages,
                "variables": pipeline_config.variables,
                "jobs": [
                    {
                        "name": job.name,
                        "stage": job.stage,
                        "script": job.script,
                        "variables": job.variables,
                        "before_script": job.before_script,
                        "after_script": job.after_script,
                        "retry_max": job.retry_max,
                        "retry_when": job.retry_when,
                        "retry_exit_codes": job.retry_exit_codes,
                    }
                    for job in pipeline_config.jobs
                ],
            }
            sys.stdout.write(json.dumps(pipeline_dict, indent=2) + "\n")

    except Exception as e:
        safe_print(f"❌ Validation error: {e}", file=sys.stderr)
        if DEBUG:
            raise
        sys.exit(1)


def cmd_vendor(args: argparse.Namespace) -> None:
    """Snapshot or verify every remote include in the pipeline."""
    from bitrab.vendor import check_vendor, load_lock, vendor

    config_path = resolve_config_path(args.config)
    if not config_path.exists():
        safe_print(f"❌ Configuration file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    if args.check:
        errors = check_vendor(config_path)
        if errors:
            safe_print("❌ Vendor snapshot check failed:", file=sys.stderr)
            for error in errors:
                safe_print(f"   • {error}", file=sys.stderr)
            sys.exit(1)
        safe_print("✅ Vendor snapshot matches vendor.lock and covers every remote include")
        return

    previous = load_lock(project_root_for(config_path))
    result = vendor(config_path)
    current = {entry.url: entry for entry in result.entries}
    for url in result.added:
        safe_print(f"➕ Vendored {url} ({current[url].sha256})")
    for url in result.changed:
        safe_print(
            f"⚠️  UPSTREAM INCLUDE CHANGED: {url}\n   {previous[url].sha256} -> {current[url].sha256}",
            file=sys.stderr,
        )
    safe_print(
        f"✅ Vendor snapshot refreshed: {len(result.entries)} include(s), {len(result.changed)} changed, {len(result.unchanged)} unchanged"
    )


def cmd_install_hook(args: argparse.Namespace) -> None:
    """Install or remove bitrab's managed pre-push hook block."""
    from bitrab.hooks import install_pre_push_hook, uninstall_pre_push_hook

    result = uninstall_pre_push_hook(Path.cwd()) if args.uninstall else install_pre_push_hook(Path.cwd())
    messages = {
        "installed": "✅ Installed bitrab pre-push hook",
        "chained": "✅ Added bitrab to the existing pre-push shell hook",
        "unchanged": "✅ Bitrab pre-push hook is already installed",
        "removed": "✅ Removed bitrab pre-push hook",
        "unchained": "✅ Removed bitrab block and preserved the existing hook",
        "absent": "ℹ️  No bitrab pre-push hook is installed",
    }
    safe_print(f"{messages[result.action]}: {result.path}")


def cmd_watch(args: argparse.Namespace) -> None:
    """Watch for CI config file changes and re-run the pipeline."""
    from bitrab.watch import run_watch

    config_path = resolve_config_path(args.config)
    if not config_path.exists():
        safe_print(f"❌ Configuration file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    runner_kwargs = {
        "maximum_degree_of_parallelism": args.parallel,
        "dry_run": args.dry_run,
        "use_tui": False,  # TUI and watch mode are incompatible
        "ci_mode": False,
        "job_filter": args.jobs or None,
        "stage_filter": args.stage or None,
        "parallel_backend": getattr(args, "parallel_backend", None),
        "serial": serial_choice(args),
        "use_worktrees": worktree_choice(args),
        "input_values": parse_input_args(getattr(args, "inputs", None)),
        "prompt_missing_inputs": input_prompt_enabled(args),
        "no_include_cache": getattr(args, "no_include_cache", False),
    }

    with stop_on_terminate():
        run_watch(config_path.resolve(), runner_kwargs)


def cmd_graph(args: argparse.Namespace) -> None:
    """Generate a visual dependency graph of the pipeline."""
    from bitrab.graph import render_pipeline_graph

    config_path = resolve_config_path(args.config)

    if not config_path.exists():
        safe_print(f"❌ Configuration file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    _, pipeline_config = load_and_process_config(
        config_path,
        input_values=parse_input_args(getattr(args, "inputs", None)),
        prompt_missing_inputs=input_prompt_enabled(args),
    )

    fmt = getattr(args, "format", "text") or "text"
    output = render_pipeline_graph(pipeline_config, fmt=fmt)
    safe_print(output)


def cmd_debug(args: argparse.Namespace) -> None:
    """Debug pipeline configuration and execution environment."""
    config_path = resolve_config_path(args.config)

    safe_print("🔧 Debug Information")
    safe_print(f"   Config file: {config_path.absolute()}")
    safe_print(f"   Config exists: {config_path.exists()}")
    safe_print(f"   Working directory: {Path.cwd()}")

    if config_path.exists():
        loader = _get_configuration_loader()()
        processor = _get_pipeline_processor()()
        raw_config = loader.load_config_with_inputs(
            config_path,
            input_values=parse_input_args(getattr(args, "inputs", None)),
            prompt_missing_inputs=input_prompt_enabled(args),
        )
        pipeline_config = processor.process_config(raw_config)
        resolved_inputs = getattr(loader, "last_resolved_root_inputs", {})
        safe_print(f"   Jobs found: {len(pipeline_config.jobs)}")
        safe_print(f"   Stages: {pipeline_config.stages}")
        safe_print(f"   Global variables: {len(pipeline_config.variables)}")
        if resolved_inputs:
            input_names = ", ".join(sorted(resolved_inputs))
            safe_print(f"   Root inputs: {len(resolved_inputs)} ({input_names})")


def cmd_clean(args: argparse.Namespace) -> None:
    """Clean up artifacts and temporary files in .bitrab/."""
    from bitrab.folder import (
        clean_artifacts,
        clean_cache,
        clean_fingerprints,
        clean_job_dirs,
        clean_worktrees,
        scan_folder,
    )

    project_dir = project_root_for(resolve_config_path(getattr(args, "config", None)))
    dry_run = getattr(args, "dry_run", False)
    what = getattr(args, "what", "all")

    summary = scan_folder(project_dir)
    if not summary.exists:
        safe_print("  .bitrab/ does not exist — nothing to clean.")
        return

    if dry_run:
        safe_print("🔎 Dry-run: would remove:")
        if what in ("all", "artifacts"):
            safe_print(f"   artifacts  {summary.artifacts_human}")
        if what in ("all", "jobs"):
            safe_print(f"   job dirs   {summary.job_dirs_human}")
        if what in ("all", "worktrees"):
            safe_print("   worktrees  (git worktree prune + .bitrab/worktrees/)")
        if what in ("all", "cache"):
            safe_print(f"   cache      {summary.cache_human}")
        if what in ("all", "fingerprints"):
            safe_print(f"   fingerprints {summary.fingerprints_human}")
        if what == "all":
            safe_print(f"   logs       {summary.logs_human}  ({summary.run_count} run(s))")
        safe_print(f"   total      {summary.total_human}")
        return

    freed = 0
    if what in ("all", "artifacts"):
        freed += clean_artifacts(project_dir)
    if what in ("all", "jobs"):
        freed += clean_job_dirs(project_dir)
    if what in ("all", "worktrees"):
        freed += clean_worktrees(project_dir)
    if what in ("all", "cache"):
        freed += clean_cache(project_dir)
    if what in ("all", "fingerprints"):
        freed += clean_fingerprints(project_dir)
    if what == "all":
        from bitrab.folder import clean_logs

        freed += clean_logs(project_dir)

    from bitrab.folder import human_size  # pylint: disable=import-outside-toplevel

    safe_print(f"🧹 Cleaned {human_size(freed)} from .bitrab/")


def cmd_logs(args: argparse.Namespace) -> None:
    """List, show, or prune persisted pipeline run logs."""
    from bitrab.folder import list_runs, prune_runs

    project_dir = project_root_for(resolve_config_path(getattr(args, "config", None)))
    subcommand = getattr(args, "logs_cmd", "list")

    if subcommand == "list":
        runs = list_runs(project_dir)
        if not runs:
            safe_print("  No runs recorded yet.")
            return
        safe_print(f"{'Run ID':<26}  {'Started':<19}  {'Status':<7}  {'Duration':>8}  {'Size':>8}")
        safe_print("-" * 78)
        for r in runs:
            status = "ok" if r.success else "FAIL"
            safe_print(
                f"{r.run_id:<26}  {r.started_at_iso:<19}  {status:<7}  {r.total_duration_s:>7.1f}s  {r.human_size:>8}"
            )
        safe_print(f"\n  {len(runs)} run(s) total")

    elif subcommand == "show":
        run_id = getattr(args, "run_id", None)
        runs = list_runs(project_dir)
        if not runs:
            safe_print("  No runs recorded yet.")
            return
        if run_id:
            matches = [r for r in runs if r.run_id == run_id or r.run_id.startswith(run_id)]
            if not matches:
                safe_print(f"❌ Run not found: {run_id}", file=sys.stderr)
                sys.exit(1)
            rec = matches[0]
        else:
            rec = runs[0]  # most recent

        summary_file = rec.run_dir / "summary.txt"
        if summary_file.exists():
            safe_print(summary_file.read_text(encoding="utf-8"))
        else:
            safe_print(f"  Run ID  : {rec.run_id}")
            safe_print(f"  Started : {rec.started_at_iso}")
            safe_print(f"  Status  : {'success' if rec.success else 'FAILED'}")
            safe_print(f"  Duration: {rec.total_duration_s:.1f}s")
            safe_print(f"  Jobs    : {rec.job_count}")
            safe_print("  (no summary.txt)")

    elif subcommand == "rm":
        keep = getattr(args, "keep", 0)
        if keep is not None and keep > 0:
            deleted = prune_runs(project_dir, keep=keep)
            if deleted:
                safe_print(f"🗑️  Removed {len(deleted)} old run(s): {', '.join(deleted)}")
            else:
                safe_print("  Nothing to remove.")
        else:
            # Delete all logs
            from bitrab.folder import clean_logs, human_size  # pylint: disable=import-outside-toplevel

            freed = clean_logs(project_dir)
            safe_print(f"🗑️  Removed all run logs ({human_size(freed)} freed).")


def cmd_folder(args: argparse.Namespace) -> None:
    """Show .bitrab/ folder status or clean it."""
    from bitrab.folder import scan_folder

    project_dir = project_root_for(resolve_config_path(getattr(args, "config", None)))
    subcommand = getattr(args, "folder_cmd", "status")

    if subcommand == "status":
        summary = scan_folder(project_dir)
        safe_print("📁 .bitrab/ folder status:")
        safe_print(summary.format_text())

    elif subcommand == "clean":
        dry_run = getattr(args, "dry_run", False)
        what = getattr(args, "what", "all")
        # Delegate to cmd_clean with a compatible Namespace
        ns = argparse.Namespace(config=args.config, dry_run=dry_run, what=what)
        cmd_clean(ns)


def create_parser() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog="bitrab",
        description="Local GitLab CI Runner - Execute GitLab CI pipelines locally",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  bitrab run                          # Run .gitlab-ci.yml
  bitrab run -c my-ci.yml             # Run specific config file
  bitrab run --dry-run                # Show what would be executed
  bitrab run --jobs build test        # Run specific jobs
  bitrab run --parallel 4             # Use 4 parallel workers
  bitrab watch                        # Watch and re-run on any config change
  bitrab watch --dry-run              # Dry-run on each file change
  bitrab list                         # List all jobs
  bitrab validate                     # Validate configuration
  bitrab validate --json              # Output pipeline as JSON
  bitrab logs                         # List all recorded pipeline runs
  bitrab logs show                    # Show summary of most recent run
  bitrab logs show abc123             # Show summary of a specific run
  bitrab logs rm --keep 5             # Keep 5 most recent runs, delete the rest
  bitrab logs rm                      # Delete all run logs
  bitrab folder                       # Show .bitrab/ folder status and size
  bitrab folder clean                 # Clean everything in .bitrab/
  bitrab folder clean --what jobs     # Clean only job working directories
  bitrab clean                        # Clean .bitrab/ (same as folder clean)
  bitrab clean --dry-run              # Preview what would be cleaned

Version: {__version__}
""",
    )

    # Global options
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--license", action="store_true", help="Show license information")
    parser.add_argument(
        "-c", "--config", metavar="PATH", help="Path to GitLab CI configuration file (default: .gitlab-ci.yml)"
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress non-error output")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose output")

    # Subcommands
    subparsers = parser.add_subparsers(dest="command", help="Available commands", metavar="COMMAND")

    # Run command
    run_parser = subparsers.add_parser(
        "run", help="Execute the pipeline", description="Execute GitLab CI pipeline locally"
    )
    add_input_arguments(run_parser)
    run_parser.add_argument("--dry-run", action="store_true", help="Show what would be executed without running")
    run_parser.add_argument(
        "--parallel",
        "-j",
        type=int,
        metavar="N",
        help="Run up to N jobs at the same time (default: number of CPU cores). Overrides serial = true in pyproject.toml.",
    )
    run_parser.add_argument(
        "--jobs", nargs="*", metavar="JOB", help="Run only specified jobs (if not specified, run all jobs)"
    )
    run_parser.add_argument(
        "--stage",
        nargs="*",
        metavar="STAGE",
        help="Run only jobs in specified stages (if not specified, run all stages)",
    )
    run_parser.add_argument(
        "--no-tui",
        action="store_true",
        help="Disable Textual TUI, use plain streaming output",
    )
    run_parser.add_argument(
        "--parallel-backend",
        choices=["thread", "process"],
        metavar="BACKEND",
        help="Parallel execution backend: 'thread' or 'process' (overrides pyproject.toml)",
    )
    run_parser.add_argument(
        "--serial",
        action="store_true",
        help="Run jobs one at a time in the project root (disables worktrees). Use for formatters/autofixers that need to mutate the real tree.",
    )
    add_worktree_arguments(run_parser)
    run_parser.add_argument(
        "--exit-on-completion",
        action="store_true",
        help="Close the TUI automatically when the pipeline finishes (useful for scripting).",
    )
    run_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip interactive prompts (e.g. dirty-worktree warning) and continue with parallel execution.",
    )
    run_parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass cache: restore and save for this run (the stored cache is left untouched).",
    )
    run_parser.add_argument(
        "--incremental",
        action="store_true",
        help="Skip jobs whose fingerprint (scripts, variables, input files, dependencies) matches the last successful run. Opt-in memoization; cannot see outside-world changes.",
    )
    run_parser.add_argument(
        "--refresh",
        action="store_true",
        help="With --incremental: run every job anyway but record fresh fingerprints (implies --incremental).",
    )
    run_parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable network access and resolve remote includes only from .bitrab/vendor.lock.",
    )
    run_parser.add_argument(
        "--changed",
        action="store_true",
        help="Run jobs affected by committed, staged, unstaged, or untracked changes, plus needs dependents.",
    )
    run_parser.add_argument(
        "--changes-base",
        metavar="REF",
        help="Compare changes against REF instead of the detected default-branch merge-base.",
    )
    run_parser.add_argument(
        "--no-include-cache",
        action="store_true",
        help="Bypass transparent remote-include cache reads and writes.",
    )
    run_parser.set_defaults(func=cmd_run)

    # Watch command
    watch_parser = subparsers.add_parser(
        "watch",
        help="Re-run pipeline on file changes",
        description=(
            "Watch .gitlab-ci.yml and local include files for changes, re-running the pipeline automatically on each save."
        ),
    )
    add_input_arguments(watch_parser)
    watch_parser.add_argument("--dry-run", action="store_true", help="Use dry-run mode on each triggered run")
    watch_parser.add_argument("--parallel", "-j", type=int, metavar="N", help="Number of parallel jobs per stage")
    watch_parser.add_argument("--jobs", nargs="*", metavar="JOB", help="Run only specified jobs")
    watch_parser.add_argument("--stage", nargs="*", metavar="STAGE", help="Run only jobs in specified stages")
    watch_parser.add_argument(
        "--parallel-backend",
        choices=["thread", "process"],
        metavar="BACKEND",
        help="Parallel execution backend: 'thread' or 'process' (overrides pyproject.toml)",
    )
    watch_parser.add_argument(
        "--serial",
        action="store_true",
        help="Run jobs one at a time in the project root (disables worktrees).",
    )
    add_worktree_arguments(watch_parser)
    watch_parser.add_argument(
        "--no-include-cache",
        action="store_true",
        help="Refetch remote includes on every watch reload.",
    )
    watch_parser.set_defaults(func=cmd_watch)

    # List command
    list_parser = subparsers.add_parser(
        "list", help="List all jobs in the pipeline", description="Display all jobs organized by stages"
    )
    add_input_arguments(list_parser)
    list_parser.set_defaults(func=cmd_list)

    # Validate command
    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate pipeline configuration",
        description="Check pipeline configuration for errors and warnings",
    )
    add_input_arguments(validate_parser)
    validate_parser.add_argument(
        "--json", dest="output_json", action="store_true", help="Output validated pipeline configuration as JSON"
    )
    validate_parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable network access and resolve remote includes only from .bitrab/vendor.lock.",
    )
    validate_parser.add_argument(
        "--no-include-cache",
        action="store_true",
        help="Bypass transparent remote-include cache reads and writes.",
    )
    validate_parser.set_defaults(func=cmd_validate)

    vendor_parser = subparsers.add_parser(
        "vendor",
        help="Snapshot remote includes for reproducible offline use",
        description="Download the complete remote include graph into .bitrab/vendor/ and write vendor.lock.",
    )
    vendor_parser.add_argument(
        "--check",
        action="store_true",
        help="Check lock hashes and ensure every remote include is vendored without using the network.",
    )
    vendor_parser.set_defaults(func=cmd_vendor)

    hook_parser = subparsers.add_parser(
        "install-hook",
        help="Install the changed-jobs quality gate as a git pre-push hook",
        description="Install or remove bitrab's managed block in .git/hooks/pre-push.",
    )
    hook_parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove only the bitrab-managed hook block.",
    )
    hook_parser.set_defaults(func=cmd_install_hook)

    # Graph command
    graph_parser = subparsers.add_parser(
        "graph",
        help="Generate pipeline dependency graph",
        description="Render a visual representation of pipeline stages and job dependencies.",
    )
    add_input_arguments(graph_parser)
    graph_parser.add_argument(
        "--format",
        choices=["text", "dot"],
        default="text",
        help="Output format: 'text' (default, ASCII terminal) or 'dot' (Graphviz DOT)",
    )
    graph_parser.set_defaults(func=cmd_graph)

    # Debug command
    debug_parser = subparsers.add_parser(
        "debug",
        help="Debug pipeline configuration",
        description="Show debug information about pipeline and environment",
    )
    add_input_arguments(debug_parser)
    debug_parser.set_defaults(func=cmd_debug)

    # Clean command
    clean_parser = subparsers.add_parser(
        "clean",
        help="Clean up .bitrab/ artifacts and job dirs",
        description="Remove build artifacts, job directories, and optionally logs from .bitrab/",
    )
    clean_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be removed without deleting files"
    )
    clean_parser.add_argument(
        "--what",
        choices=["all", "artifacts", "jobs", "worktrees", "cache", "fingerprints"],
        default="all",
        help="What to clean: all (default), artifacts only, job dirs only, worktrees only, cache only, or fingerprints only",
    )
    clean_parser.set_defaults(func=cmd_clean)

    # Logs command
    logs_parser = subparsers.add_parser(
        "logs",
        help="Manage persisted pipeline run logs",
        description="List, inspect, or prune .bitrab/logs/ run records",
    )
    logs_sub = logs_parser.add_subparsers(dest="logs_cmd", metavar="ACTION")
    logs_sub.required = False

    logs_list = logs_sub.add_parser("list", help="List all recorded runs (default)")
    logs_list.set_defaults(func=cmd_logs, logs_cmd="list")

    logs_show = logs_sub.add_parser("show", help="Show summary of a run")
    logs_show.add_argument("run_id", nargs="?", help="Run ID prefix (default: most recent)")
    logs_show.set_defaults(func=cmd_logs, logs_cmd="show")

    logs_rm = logs_sub.add_parser("rm", help="Remove old run logs")
    logs_rm.add_argument(
        "--keep",
        type=int,
        metavar="N",
        default=0,
        help="Keep the N most recent runs; delete the rest (0 = delete all)",
    )
    logs_rm.set_defaults(func=cmd_logs, logs_cmd="rm")

    logs_parser.set_defaults(func=cmd_logs, logs_cmd="list")

    # Folder command
    folder_parser = subparsers.add_parser(
        "folder",
        help="Manage the .bitrab/ workspace folder",
        description="Inspect and clean the .bitrab/ workspace folder",
    )
    folder_sub = folder_parser.add_subparsers(dest="folder_cmd", metavar="ACTION")
    folder_sub.required = False

    folder_status = folder_sub.add_parser("status", help="Show folder size breakdown (default)")
    folder_status.set_defaults(func=cmd_folder, folder_cmd="status")

    folder_clean = folder_sub.add_parser("clean", help="Clean the folder")
    folder_clean.add_argument("--dry-run", action="store_true", help="Preview what would be removed")
    folder_clean.add_argument(
        "--what",
        choices=["all", "artifacts", "jobs", "worktrees", "cache", "fingerprints"],
        default="all",
        help="What to clean: all (default), artifacts only, job dirs only, worktrees only, cache only, or fingerprints only",
    )
    folder_clean.set_defaults(func=cmd_folder, folder_cmd="clean")

    folder_parser.set_defaults(func=cmd_folder, folder_cmd="status")

    return parser


def main() -> None:
    """Main entry point."""
    parser = create_parser()
    args = parser.parse_args()

    # Handle license display
    if args.license:
        safe_print(__license__)
        sys.exit(0)

    # Configure logging
    setup_logging(args.verbose, args.quiet)

    # Handle no command (default to run)
    if not args.command:
        args.command = "run"
        args.func = cmd_run
        # Set defaults for run command
        args.dry_run = False
        args.parallel = None
        args.jobs = None
        args.stage = None
        args.no_tui = False
        args.parallel_backend = None
        args.serial = False
        args.no_worktrees = False
        args.exit_on_completion = False
        args.yes = False
        args.inputs = None
        args.prompt_inputs = False
        args.offline = False
        args.changed = False
        args.changes_base = None
        args.no_include_cache = False

    # Execute the command
    try:
        args.func(args)
    except AttributeError:
        parser.print_help()
        sys.exit(1)
    except (BitrabError, GitlabRunnerError):
        sys.exit(1)
    except Exception:
        if DEBUG:
            raise
        sys.exit(1)


if __name__ == "__main__":
    main()
