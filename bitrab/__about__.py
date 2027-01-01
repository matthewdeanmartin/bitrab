"""Metadata for bitrab."""

__all__ = [
    "__credits__",
    "__dependencies__",
    "__description__",
    "__keywords__",
    "__license__",
    "__readme__",
    "__requires_python__",
    "__status__",
    "__title__",
    "__version__",
]

__title__ = "bitrab"
__version__ = "0.6.0"
__description__ = "Run GitLab CI pipelines locally"
__readme__ = "README.md"
__credits__ = [{"name": "Matthew Martin", "email": "matthewdeanmartin@gmail.com"}]
__keywords__ = ["gitlab-ci", "gitlab", "local-ci", "pipeline-runner", "ci-cd"]
__license__ = "MIT"
__requires_python__ = ">=3.11"
__dependencies__ = [
    "ruamel.yaml>=0.19.1",
    "jsonschema>=4.26.0",
    "urllib3>=2.6.0",
    "certifi>=2026.4.22",
    "textual>=8.2.4",
    "rich>=15.0.0",
    "watchdog>=3.0.0",
]
__status__ = "4 - Beta"
