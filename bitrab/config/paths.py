"""Path rules shared by every command: where the project root is and what ``include: local`` means."""

from __future__ import annotations

from pathlib import Path


def project_root_for(config_path: Path) -> Path:
    """Return the absolute project root that owns *config_path*.

    Jobs run in the project root.  That is the directory holding the config file,
    except for ``.bitrab/.bitrab-ci.yml``, whose project is one level further up.
    """
    parent = config_path.resolve().parent
    return parent.parent if parent.name == ".bitrab" else parent


def resolve_local_include(project_root: Path, including_dir: Path, include: str) -> Path:
    """Resolve an ``include: local`` path the way GitLab does.

    GitLab paths are always relative to the repository root, with or without a
    leading slash.  For configs written against older bitrab versions, a path
    without a leading slash may also be relative to the including file, but only
    when nothing exists at the root-relative location.
    """
    relative = include.lstrip("/\\")
    from_root = (project_root / relative).resolve()
    if relative != include or from_root.exists():
        return from_root
    sibling = (including_dir / relative).resolve()
    return sibling if sibling.exists() else from_root


def is_remote_url(include: str) -> bool:
    """Return True for the ``include: 'https://...'`` shorthand."""
    return include.startswith(("http://", "https://"))
