"""T10/T15 Static HTML & Markdown report renderer.

Strictly follows VEB_Implementation_Guide §3 & §10:
- Never recalculates metrics inside the report renderer; renders values verbatim from comparison.json.
- Exposes failures, unsupported/invalid counts, replay run IDs, and unmeasured questions.
- Includes automated verification confirming rendered HTML matches source JSON values.
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from veb.evidence import write_text_atomic


def _fmt_num(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, float):
        return f"{val:.4f}"
    return str(val)


def _fmt_ms(ns_val: Any) -> str:
    if ns_val is None:
        return "null"
    return f"{ns_val} ns ({float(ns_val) / 1_000_000.0:.3f} ms)"


def render_markdown_report(
    comparison: dict[str, Any], *, output_path: Path | None = None
) -> str:
    """Render a 7-section VEB official pilot/comparison report in Markdown from comparison.json."""
    st = comparison["statistical_comparison"]
    bc = comparison["baseline_completion"]
    cc = comparison["candidate_completion"]
    env = comparison.get("environment", {})
    sm = comparison["stage_medians_ns"]
    b_arm = comparison["baseline"]
    c_arm = comparison["candidate"]

    lines = [
        f"# VEB Comparison Report — {comparison['paired_plan_id']}",
        "",
        f"- **Session ID**: `{comparison['session_id']}`",
        f"- **Plan SHA-256**: `{comparison['paired_plan_sha256']}`",
        f"- **Scenario**: `{comparison['scenario_plan_id']}` (`{comparison['scenario_plan_sha256']}`)",
        f"- **Statistical Verdict**: **{st['verdict']}** (reason: `{st.get('verdict_reason_code', 'OK')}`, scope: `{st['scope']}`, generalizable: `{st['generalizable']}`, generalization_scope: `{st.get('generalization_scope', 'none')}`)",
        f"- **Analysis Purpose / Official Eligible**: `{st.get('analysis_purpose', 'exploratory')}` / `{st.get('official_eligible', False)}`",
        "",
        "## 1. Comparison Scope & Hardware",
        f"- **Question**: {comparison['comparison_question']}",
        f"- **Baseline**: `{b_arm['label']}` (engine=`{b_arm['engine']}`, mode=`{b_arm['instrumentation_mode']}`, cache=`{b_arm['cache_mode']}`)",
        f"- **Candidate**: `{c_arm['label']}` (engine=`{c_arm['engine']}`, mode=`{c_arm['instrumentation_mode']}`, cache=`{c_arm['cache_mode']}`)",
        f"- **Machine**: `{env.get('cpu_brand', 'unknown')}` / `{env.get('platform', 'unknown')}` (machine_id=`{env.get('machine_id', 'unknown')}`)",
        "",
        "## 2. Qualification & Completion Counts",
        "| Arm | Planned | Valid | PASS | FAIL | ERROR | TIMEOUT | UNSUPPORTED | INVALID | Completion Rate | 1-sided 95% LB |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        (
            f"| {b_arm['label']} | {bc['planned_requests']} | {bc['valid_requests']} | "
            f"{bc['passed_requests']} | {bc['failed_requests']} | {bc['error_requests']} | "
            f"{bc['timeout_requests']} | {bc['unsupported_requests']} | {bc['invalid_requests']} | "
            f"{_fmt_num(bc['final_completion_rate'])} | {_fmt_num(bc['one_sided_95_lower_bound'])} |"
        ),
        (
            f"| {c_arm['label']} | {cc['planned_requests']} | {cc['valid_requests']} | "
            f"{cc['passed_requests']} | {cc['failed_requests']} | {cc['error_requests']} | "
            f"{cc['timeout_requests']} | {cc['unsupported_requests']} | {cc['invalid_requests']} | "
            f"{_fmt_num(cc['final_completion_rate'])} | {_fmt_num(cc['one_sided_95_lower_bound'])} |"
        ),
        "",
        "## 3. Output Equivalence & Failure Evidence",
        f"- **Evidence Integrity Valid**: `{comparison['evidence_integrity_valid']}`",
        f"- **Official Aggregation Blocked**: `{comparison.get('official_aggregation_blocked', False)}`",
        f"- **Invalid Reason**: `{st.get('invalid_reason')}`",
        f"- **Integrity Failure Codes**: `{sorted({str(f.get('code', 'E_INTEGRITY')) for f in comparison.get('evidence_integrity_failures', [])})}`",
        f"- **Failure Evidence Entries**: `{len(comparison['failure_evidence'])}`",
        "",
    ]

    if comparison.get("evidence_integrity_failures"):
        lines.append("| Code | Pair | Role | Message |")
        lines.append("|---|---:|---|---|")
        for f in comparison["evidence_integrity_failures"]:
            lines.append(
                f"| `{f.get('code')}` | {f.get('pair_index', '-')} | {f.get('role', '-')} | {f.get('message', '')} |"
            )
        lines.append("")

    if comparison["failure_evidence"]:
        lines.append("| Pair | Role | Run ID | Status | Reason Code | Reason |")
        lines.append("|---:|---|---|---|---|---|")
        for f in comparison["failure_evidence"]:
            lines.append(
                f"| {f['pair_index']} | {f['role']} | `{f['run_id']}` | {f['status']} | "
                f"`{f.get('reason_code')}` | {f.get('reason')} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 4. Separated Stage Medians (Prepare / Export / Validation)",
            "| Arm | prepare_ns (median) | export_ns (median) | validation_ns (median) |",
            "|---|---:|---:|---:|",
            (
                f"| {b_arm['label']} | {_fmt_ms(sm['baseline']['prepare_ns'])} | "
                f"{_fmt_ms(sm['baseline']['export_ns'])} | {_fmt_ms(sm['baseline']['validation_ns'])} |"
            ),
            (
                f"| {c_arm['label']} | {_fmt_ms(sm['candidate']['prepare_ns'])} | "
                f"{_fmt_ms(sm['candidate']['export_ns'])} | {_fmt_ms(sm['candidate']['validation_ns'])} |"
            ),
            "",
            "## 5. Paired Statistical Verdict & Confidence Interval",
            f"- **Primary Metric**: `{comparison['primary_metric']}` (positive diff = candidate faster)",
            f"- **Planned / Valid / Missing Pairs**: `{st.get('planned_pairs', st['paired_count'] + st['missing_pairs'])}` / `{st['paired_count']}` / `{st['missing_pairs']}`",
            f"- **Independent Sources (Raw Project IDs)**: `{st.get('independent_source_count', st['project_count'])}` (`{st.get('raw_project_id_count', st['project_count'])}`)",
            f"- **Exclusion Reasons**: `{st.get('exclusion_reasons', {})}`",
            f"- **Qualification Passed / Official Eligible**: `{st.get('qualification_passed', False)}` / `{st.get('official_eligible', False)}`",
            f"- **Median Diff (baseline - candidate)**: `{_fmt_num(st['median_diff'])}` {st['unit']}",
            f"- **95% Bootstrap CI**: `[{_fmt_num(st['ci_low'])}, {_fmt_num(st['ci_high'])}]` (iterations=`{st['bootstrap_iterations']}`, seed=`{st['bootstrap_seed']}`)",
            f"- **Pre-registered Delta**: `{_fmt_num(st['delta'])}` {st['unit']}",
            f"- **Verdict**: **{st['verdict']}** (`{st.get('verdict_reason_code', 'OK')}`)",
            f"- **Generalization Scope**: `{st.get('generalization_scope', 'none')}` (generalizable=`{st['generalizable']}`)",
            f"- **Instrumentation Overhead (%)**: `{_fmt_num(comparison['instrumentation_overhead_pct'])}`",
            "",
            "## 6. Unmeasured Questions & Limitations",
        ]
    )
    for q in comparison.get("unmeasured_questions", []):
        lines.append(f"- {q}")

    lines.extend(
        [
            "",
            "## 7. Pairwise Evidence & Replay Run IDs",
            "| Pair | Order | Baseline Run ID | Status | Export (ns) | Candidate Run ID | Status | Export (ns) |",
            "|---:|---|---|---|---:|---|---|---:|",
        ]
    )
    for row in comparison["pair_run_links"]:
        lines.append(
            f"| {row['pair_index']} | {row['order']} | `{row['baseline_run_id']}` | "
            f"{row['baseline_status']} | {row['baseline_export_ns']} | "
            f"`{row['candidate_run_id']}` | {row['candidate_status']} | {row['candidate_export_ns']} |"
        )

    text = "\n".join(lines) + "\n"
    if output_path is not None:
        write_text_atomic(Path(output_path), text)
    return text


def render_html_report(
    comparison: dict[str, Any], *, output_path: Path | None = None
) -> str:
    """Render a standalone static HTML report strictly from comparison.json values."""
    e = html.escape
    st = comparison["statistical_comparison"]
    bc = comparison["baseline_completion"]
    cc = comparison["candidate_completion"]
    env = comparison.get("environment", {})
    sm = comparison["stage_medians_ns"]
    b_arm = comparison["baseline"]
    c_arm = comparison["candidate"]

    pair_rows_html = []
    for row in comparison["pair_run_links"]:
        pair_rows_html.append(
            "<tr>"
            f"<td>{e(str(row['pair_index']))}</td>"
            f"<td>{e(str(row['order']))}</td>"
            f"<td><code>{e(str(row['baseline_run_id']))}</code></td>"
            f"<td>{e(str(row['baseline_status']))}</td>"
            f"<td class='num'>{e(str(row['baseline_export_ns']))}</td>"
            f"<td><code>{e(str(row['candidate_run_id']))}</code></td>"
            f"<td>{e(str(row['candidate_status']))}</td>"
            f"<td class='num'>{e(str(row['candidate_export_ns']))}</td>"
            "</tr>"
        )

    unmeasured_html = "".join(
        f"<li>{e(str(q))}</li>" for q in comparison.get("unmeasured_questions", [])
    )

    integrity_section = ""
    if comparison.get("evidence_integrity_failures"):
        irows = "".join(
            "<tr>"
            f"<td><code>{e(str(f.get('code')))}</code></td>"
            f"<td>{e(str(f.get('pair_index', '-')))}</td>"
            f"<td>{e(str(f.get('role', '-')))}</td>"
            f"<td>{e(str(f.get('message', '')))}</td>"
            "</tr>"
            for f in comparison["evidence_integrity_failures"]
        )
        integrity_section = (
            "<table><thead><tr><th>Code</th><th>Pair</th><th>Role</th><th>Message</th></tr></thead>"
            f"<tbody>{irows}</tbody></table>"
        )

    fail_section = "<p>No failures recorded in paired runs.</p>"
    if comparison["failure_evidence"]:
        frows = "".join(
            "<tr>"
            f"<td>{e(str(f['pair_index']))}</td>"
            f"<td>{e(str(f['role']))}</td>"
            f"<td><code>{e(str(f['run_id']))}</code></td>"
            f"<td>{e(str(f['status']))}</td>"
            f"<td><code>{e(str(f.get('reason_code')))}</code></td>"
            f"<td>{e(str(f.get('reason')))}</td>"
            "</tr>"
            for f in comparison["failure_evidence"]
        )
        fail_section = (
            "<table><thead><tr><th>Pair</th><th>Role</th><th>Run ID</th>"
            "<th>Status</th><th>Code</th><th>Reason</th></tr></thead>"
            f"<tbody>{frows}</tbody></table>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>VEB Report — {e(str(comparison['paired_plan_id']))}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 2rem auto; max-width: 1080px; color: #1a1d21; line-height: 1.5; padding: 0 1rem; }}
    h1, h2 {{ border-bottom: 1px solid #dde2e7; padding-bottom: 0.3rem; }}
    .badge {{ display: inline-block; padding: 0.25rem 0.65rem; border-radius: 4px; font-weight: 700; background: #eef2f6; }}
    table {{ width: 100%; border-collapse: collapse; margin: 1rem 0; font-size: 0.92rem; }}
    th, td {{ border: 1px solid #d4dae0; padding: 0.45rem 0.6rem; text-align: left; }}
    th {{ background: #f6f8fa; }}
    td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    code {{ background: #f2f4f7; padding: 0.1rem 0.3rem; border-radius: 3px; font-size: 0.88em; }}
    .meta {{ background: #f9fafb; border: 1px solid #e1e6eb; padding: 0.8rem 1rem; border-radius: 6px; }}
  </style>
</head>
<body>
  <h1>VEB Comparison Report — {e(str(comparison['paired_plan_id']))}</h1>
  <div class="meta">
    <p><strong>Verdict:</strong> <span class="badge" data-field="verdict">{e(str(st['verdict']))}</span>
       &nbsp;|&nbsp; <strong>Reason Code:</strong> <code data-field="verdict_reason_code">{e(str(st.get('verdict_reason_code', 'OK')))}</code>
       &nbsp;|&nbsp; <strong>Scope:</strong> <code data-field="scope">{e(str(st['scope']))}</code>
       &nbsp;|&nbsp; <strong>Generalizable:</strong> <code>{e(str(st['generalizable']))}</code>
       &nbsp;|&nbsp; <strong>Generalization Scope:</strong> <code data-field="generalization_scope">{e(str(st.get('generalization_scope', 'none')))}</code></p>
    <p><strong>Analysis Purpose:</strong> <code>{e(str(st.get('analysis_purpose', 'exploratory')))}</code>
       &nbsp;|&nbsp; <strong>Official Eligible:</strong> <code>{e(str(st.get('official_eligible', False)))}</code>
       &nbsp;|&nbsp; <strong>Qualification Passed:</strong> <code>{e(str(st.get('qualification_passed', False)))}</code></p>
    <p><strong>Session ID:</strong> <code>{e(str(comparison['session_id']))}</code>
       &nbsp;|&nbsp; <strong>Plan SHA-256:</strong> <code data-field="plan_sha256">{e(str(comparison['paired_plan_sha256']))}</code></p>
    <p><strong>Comparison Question:</strong> {e(str(comparison['comparison_question']))}</p>
    <p><strong>Hardware:</strong> {e(str(env.get('cpu_brand', 'unknown')))} — {e(str(env.get('platform', 'unknown')))} (<code>{e(str(env.get('machine_id', 'unknown')))}</code>)</p>
  </div>

  <h2>1. Qualification &amp; Completion</h2>
  <table>
    <thead>
      <tr><th>Arm</th><th>Planned</th><th>Valid</th><th>PASS</th><th>FAIL</th><th>ERROR</th><th>TIMEOUT</th><th>UNSUPPORTED</th><th>INVALID</th><th>Completion Rate</th><th>95% 1-sided LB</th></tr>
    </thead>
    <tbody>
      <tr>
        <td>{e(str(b_arm['label']))}</td>
        <td class="num">{e(str(bc['planned_requests']))}</td>
        <td class="num">{e(str(bc['valid_requests']))}</td>
        <td class="num">{e(str(bc['passed_requests']))}</td>
        <td class="num">{e(str(bc['failed_requests']))}</td>
        <td class="num">{e(str(bc['error_requests']))}</td>
        <td class="num">{e(str(bc['timeout_requests']))}</td>
        <td class="num">{e(str(bc['unsupported_requests']))}</td>
        <td class="num">{e(str(bc['invalid_requests']))}</td>
        <td class="num">{e(_fmt_num(bc['final_completion_rate']))}</td>
        <td class="num">{e(_fmt_num(bc['one_sided_95_lower_bound']))}</td>
      </tr>
      <tr>
        <td>{e(str(c_arm['label']))}</td>
        <td class="num">{e(str(cc['planned_requests']))}</td>
        <td class="num">{e(str(cc['valid_requests']))}</td>
        <td class="num">{e(str(cc['passed_requests']))}</td>
        <td class="num">{e(str(cc['failed_requests']))}</td>
        <td class="num">{e(str(cc['error_requests']))}</td>
        <td class="num">{e(str(cc['timeout_requests']))}</td>
        <td class="num">{e(str(cc['unsupported_requests']))}</td>
        <td class="num">{e(str(cc['invalid_requests']))}</td>
        <td class="num">{e(_fmt_num(cc['final_completion_rate']))}</td>
        <td class="num">{e(_fmt_num(cc['one_sided_95_lower_bound']))}</td>
      </tr>
    </tbody>
  </table>

  <h2>2. Separated Stage Medians</h2>
  <table>
    <thead>
      <tr><th>Arm</th><th>prepare_ns</th><th>export_ns</th><th>validation_ns (excluded from export)</th></tr>
    </thead>
    <tbody>
      <tr>
        <td>{e(str(b_arm['label']))}</td>
        <td class="num">{e(_fmt_ms(sm['baseline']['prepare_ns']))}</td>
        <td class="num">{e(_fmt_ms(sm['baseline']['export_ns']))}</td>
        <td class="num">{e(_fmt_ms(sm['baseline']['validation_ns']))}</td>
      </tr>
      <tr>
        <td>{e(str(c_arm['label']))}</td>
        <td class="num">{e(_fmt_ms(sm['candidate']['prepare_ns']))}</td>
        <td class="num">{e(_fmt_ms(sm['candidate']['export_ns']))}</td>
        <td class="num">{e(_fmt_ms(sm['candidate']['validation_ns']))}</td>
      </tr>
    </tbody>
  </table>

  <h2>3. Paired Statistical Analysis</h2>
  <table>
    <tbody>
      <tr><th>Primary Metric</th><td><code>{e(str(comparison['primary_metric']))}</code></td></tr>
      <tr><th>Planned / Valid / Missing Pairs</th><td><span data-field="planned_pairs">{e(str(st.get('planned_pairs', st['paired_count'] + st['missing_pairs'])))}</span> / <span data-field="paired_count">{e(str(st['paired_count']))}</span> / {e(str(st['missing_pairs']))}</td></tr>
      <tr><th>Independent Sources / Raw Project IDs</th><td><span data-field="independent_source_count">{e(str(st.get('independent_source_count', st['project_count'])))}</span> / {e(str(st.get('raw_project_id_count', st['project_count'])))}</td></tr>
      <tr><th>Exclusion Reasons</th><td><code>{e(str(st.get('exclusion_reasons', {})))}</code></td></tr>
      <tr><th>Baseline Median</th><td class="num">{e(_fmt_num(st['baseline_median']))} {e(str(st['unit']))}</td></tr>
      <tr><th>Candidate Median</th><td class="num">{e(_fmt_num(st['candidate_median']))} {e(str(st['unit']))}</td></tr>
      <tr><th>Median Diff (baseline - candidate)</th><td class="num">{e(_fmt_num(st['median_diff']))} {e(str(st['unit']))}</td></tr>
      <tr><th>95% Bootstrap CI</th><td class="num">[{e(_fmt_num(st['ci_low']))}, {e(_fmt_num(st['ci_high']))}] {e(str(st['unit']))} (n={e(str(st['bootstrap_iterations']))}, seed={e(str(st['bootstrap_seed']))})</td></tr>
      <tr><th>Pre-registered Delta</th><td class="num">{e(_fmt_num(st['delta']))} {e(str(st['unit']))}</td></tr>
      <tr><th>Instrumentation Overhead (%)</th><td class="num">{e(_fmt_num(comparison['instrumentation_overhead_pct']))}</td></tr>
    </tbody>
  </table>

  <h2>4. Failure &amp; Integrity Evidence</h2>
  <p><strong>All Sealed Evidence Valid:</strong> <code>{e(str(comparison['evidence_integrity_valid']))}</code>
     &nbsp;|&nbsp; <strong>Official Aggregation Blocked:</strong> <code>{e(str(comparison.get('official_aggregation_blocked', False)))}</code>
     &nbsp;|&nbsp; <strong>Invalid Reason:</strong> <code>{e(str(st.get('invalid_reason')))}</code></p>
  {integrity_section}
  {fail_section}

  <h2>5. Unmeasured Questions &amp; Limitations</h2>
  <ul>{unmeasured_html}</ul>

  <h2>6. Pairwise Replay Evidence</h2>
  <table>
    <thead>
      <tr><th>Pair</th><th>Order</th><th>Baseline Run ID</th><th>Status</th><th>Export (ns)</th><th>Candidate Run ID</th><th>Status</th><th>Export (ns)</th></tr>
    </thead>
    <tbody>
      {"".join(pair_rows_html)}
    </tbody>
  </table>
</body>
</html>
"""
    if output_path is not None:
        write_text_atomic(Path(output_path), doc)
    return doc


def verify_rendered_report_matches_json(
    comparison: dict[str, Any], rendered_html: str
) -> list[str]:
    """Cross-check that key values in comparison.json appear verbatim in the rendered HTML."""
    mismatches: list[str] = []
    st = comparison["statistical_comparison"]

    required_tokens = [
        ("paired_plan_id", str(comparison["paired_plan_id"])),
        ("paired_plan_sha256", str(comparison["paired_plan_sha256"])),
        ("session_id", str(comparison["session_id"])),
        ("verdict", str(st["verdict"])),
        ("verdict_reason_code", str(st.get("verdict_reason_code", "OK"))),
        ("scope", str(st["scope"])),
        ("generalization_scope", str(st.get("generalization_scope", "none"))),
        ("planned_pairs", str(st.get("planned_pairs", st["paired_count"] + st["missing_pairs"]))),
        ("paired_count", str(st["paired_count"])),
        ("independent_source_count", str(st.get("independent_source_count", st["project_count"]))),
        ("median_diff", _fmt_num(st["median_diff"])),
        ("ci_low", _fmt_num(st["ci_low"])),
        ("ci_high", _fmt_num(st["ci_high"])),
    ]
    for label, token in required_tokens:
        if token not in rendered_html:
            mismatches.append(f"Missing {label}={token!r} in rendered HTML")

    for row in comparison.get("pair_run_links", []):
        for key in ("baseline_run_id", "candidate_run_id"):
            rid = str(row[key])
            if rid not in rendered_html:
                mismatches.append(f"Missing {key}={rid!r} in rendered HTML")

    return mismatches
