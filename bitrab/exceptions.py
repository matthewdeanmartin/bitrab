from __future__ import annotations


class BitrabError(Exception):
    """Any error raised from bitrab"""


class GitlabRunnerError(BitrabError):
    """Base exception for GitLab CI runner errors."""


class JobExecutionError(GitlabRunnerError):
    """Raised when a job fails to execute successfully."""


class JobTimeoutError(JobExecutionError):
    """Raised when a job exceeds its configured timeout."""


class JobCancelledError(JobExecutionError):
    """Raised when a job is stopped on request, by Ctrl-C or from the TUI."""
