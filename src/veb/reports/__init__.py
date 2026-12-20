"""Public static report rendering and verification API (T10 / T15)."""

from veb.reports.render import (
    render_html_report,
    render_markdown_report,
    verify_rendered_report_matches_json,
)

__all__ = [
    "render_html_report",
    "render_markdown_report",
    "verify_rendered_report_matches_json",
]
