"""Error reporting for deepctl: unexpected errors only, allowlisted fields."""

from .client import disable_for_run, init_telemetry, is_enabled, report_exception
from .first_run import claim_first_run_notice
from .notice import install_help_notice, render_notice

__all__ = [
    "claim_first_run_notice",
    "disable_for_run",
    "init_telemetry",
    "install_help_notice",
    "is_enabled",
    "render_notice",
    "report_exception",
]

__version__ = "0.5.0"  # x-release-please-version
