# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone offline HTML5 scientific diagnostic and provenance report generator."""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import datetime, timezone
import html
import math
from pathlib import Path
import re
from typing import Optional, Sequence

import numpy as np

from ..core.models import (
    MergeResult,
    ValidationReport,
    describe_scientific_method,
)
from .charts import (
    _clean_display_text,
    _extract_numeric_value,
    _finite_nonneg,
    _finite_opt,
    _fmt_metric_m,
    _fmt_num,
    _resolve_numeric_fields,
    _sorted_records,
    render_chart_svg_string,
)
from .themes import ChartTheme, get_chart_theme, get_who_guideline

_HUMAN_REPORT_LABELS: dict[str, str] = {
    "exact_match": "Exact GNSS Fix (≤5 s)",
    "dwell_hold": "Stationary Stay-Hub Hold",
    "dwell_cluster": "Stationary Stay-Hub Centroid",
    "transit_interpolated": "Reconstructed Street Transit",
    "boundary_hold": "Boundary Anchor Hold",
    "boundary_anchor_hold": "Boundary Anchor Hold",
    "unresolved_gap": "Unresolved Long GNSS Dropout",
    "stationary": "Stationary Microenvironment",
    "walking": "Pedestrian Walking (Sidewalk-Offset)",
    "cycling": "Cycling / Micro-Mobility",
    "driving": "Urban Vehicular Transit",
    "rapid_transit": "Rail / Rapid Transit",
    "unknown": "Unclassified Mobility Mode",
}


def _humanize_report_token(token: str) -> str:
    raw = str(token or "").strip()
    if not raw:
        return "Unclassified"
    low = raw.lower()
    if low in _HUMAN_REPORT_LABELS:
        return f"{_HUMAN_REPORT_LABELS[low]} [{raw}]"
    sci = describe_scientific_method("", low)
    if sci and sci.lower() != raw.replace("_", " ").lower():
        return f"{sci} [{raw}]"
    return raw.replace("_", " ").title()


def _esc(value: object) -> str:
    """Strip XML-illegal control characters and escape text safely for HTML5 content/attributes."""
    if value is None:
        return ""
    return html.escape(_clean_display_text(value), quote=True)


def _fmt_cv_cell(val: object, decimals: int = 2) -> str:
    fv = _finite_opt(val)
    return f"{fv:.{decimals}f}" if fv is not None else "N/A"


def _fmt_cv_signed_pct(val: object) -> str:
    fv = _finite_opt(val)
    return f"{fv:+.1f}%" if fv is not None else "N/A"


def _fmt_cv_cov_pct(val: object) -> str:
    fv = _finite_opt(val)
    return f"{100.0 * fv:.1f}%" if fv is not None else "N/A"


def _load_inline_masthead_logo() -> str:
    svg_path = Path(__file__).resolve().parent.parent / "assets" / "bch_icon.svg"
    if svg_path.is_file():
        raw = svg_path.read_text(encoding="utf-8")
        raw = raw.replace('id="bg"', 'id="edi_rpt_bg"').replace("url(#bg)", "url(#edi_rpt_bg)")
        raw = raw.replace('id="glass"', 'id="edi_rpt_glass"').replace("url(#glass)", "url(#edi_rpt_glass)")
        raw = raw.replace('width="256" height="256"', 'width="60" height="60"')
        return raw.strip()
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="60" height="60" viewBox="0 0 60 60">'
        '<rect x="2" y="2" width="56" height="56" rx="13" fill="#0f766e"/>'
        '<text x="30" y="36" text-anchor="middle" font-size="16" font-weight="700" fill="#ffffff">BCH</text>'
        "</svg>"
    )


def _format_utc_span(result: MergeResult) -> str:
    recs = _sorted_records(result)
    if not recs:
        return "No timestamped measurements"
    t0 = float(recs[0].timestamp)
    t1 = float(recs[-1].timestamp)
    try:
        s0 = datetime.fromtimestamp(t0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        s1 = datetime.fromtimestamp(t1, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OSError, OverflowError, ValueError):
        return f"{t0:.0f} to {t1:.0f} s"
    return s0 if math.isclose(t0, t1, abs_tol=0.5) else f"{s0} — {s1}"


def _build_embedded_css(theme_obj: ChartTheme) -> str:
    g0, g1, g2 = theme_obj.header_gradient
    return f"""
    :root {{
      --bg: {theme_obj.figure_bg};
      --card: {theme_obj.card_bg};
      --plot: {theme_obj.plot_bg};
      --border: {theme_obj.border_color};
      --text: {theme_obj.text_color};
      --muted: {theme_obj.muted_text_color};
      --primary: {theme_obj.primary_color};
      --secondary: {theme_obj.secondary_color};
      --warn: {theme_obj.who_guideline_color};
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "DejaVu Sans", Arial, sans-serif;
      line-height: 1.5;
    }}
    .container {{ max-width: 1360px; margin: 0 auto; }}
    .masthead {{
      display: flex;
      align-items: center;
      gap: 18px;
      padding: 20px 24px;
      border-radius: 14px;
      background: linear-gradient(125deg, {g0} 0%, {g1} 55%, {g2} 100%);
      color: #ffffff;
      border: 1px solid var(--border);
      margin-bottom: 22px;
    }}
    .masthead h1 {{ margin: 0 0 4px 0; font-size: 1.38rem; }}
    .masthead .sub-brand {{ font-size: 0.92rem; font-weight: 600; opacity: 0.96; margin-bottom: 6px; }}
    .masthead .meta {{ font-size: 0.88rem; opacity: 0.92; }}
    .badge {{
      display: inline-block;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      background: rgba(255, 255, 255, 0.16);
      margin-right: 6px;
    }}
    .section {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px 22px;
      margin-bottom: 20px;
    }}
    .section h2 {{
      margin: 0 0 14px 0;
      font-size: 1.12rem;
      border-bottom: 1px solid var(--border);
      padding-bottom: 8px;
      color: var(--primary);
    }}
    .note-text {{
      font-size: 0.88rem;
      color: var(--muted);
      margin: -4px 0 12px 0;
    }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(215px, 1fr));
      gap: 14px;
    }}
    .kpi-card {{
      background: var(--plot);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 13px 15px;
    }}
    .kpi-label {{ font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
    .kpi-val {{ font-size: 1.35rem; font-weight: 700; margin: 4px 0; color: var(--text); }}
    .kpi-sub {{ font-size: 0.81rem; color: var(--muted); }}
    .chart-grid {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 18px;
    }}
    figure.chart-card {{
      margin: 0;
      padding: 12px;
      background: var(--plot);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow-x: auto;
    }}
    figure.chart-card svg {{
      width: 100%;
      height: auto;
      display: block;
    }}
    figure.chart-card figcaption {{
      margin-top: 8px;
      font-size: 0.84rem;
      color: var(--muted);
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.87rem;
    }}
    th, td {{
      padding: 8px 10px;
      border-bottom: 1px solid var(--border);
      text-align: left;
    }}
    th {{ color: var(--muted); font-weight: 600; background: var(--plot); }}
    td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .two-col {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
      gap: 18px;
    }}
    .exceed {{ color: var(--warn); font-weight: 700; }}
    tr.active-channel-row td {{
      background: var(--plot);
    }}
    tr.active-channel-row td:first-child {{
      border-left: 3px solid var(--primary);
    }}
    pre.cite-box {{
      margin: 6px 0 0 0;
      padding: 10px 12px;
      background: var(--plot);
      border: 1px solid var(--border);
      border-radius: 8px;
      font-size: 0.80rem;
      color: var(--text);
      overflow-x: auto;
      white-space: pre-wrap;
      user-select: all;
    }}
    ul.audit-list {{ margin: 6px 0; padding-left: 20px; font-size: 0.88rem; color: var(--muted); }}
    footer.report-footer {{
      text-align: center;
      font-size: 0.82rem;
      color: var(--muted);
      padding: 10px 0 4px 0;
    }}
    @media print {{
      body {{ padding: 0; background: #ffffff; color: #0f172a; }}
      .section, figure.chart-card {{ break-inside: avoid; }}
    }}
    """


def _resolve_primary_report_field(result: MergeResult, target_field: str = "") -> str:
    """Resolve user-selected numeric pollutant channel for HTML5 primary charts and tables."""
    num_fields = _resolve_numeric_fields(result)
    if not num_fields:
        return ""
    req = str(target_field or "").strip()
    if not req:
        return num_fields[0]
    for col in num_fields:
        if col == req:
            return col
    req_low = req.lower()
    for col in num_fields:
        if col.lower() == req_low:
            return col
    req_norm = re.sub(r"[^a-z0-9]+", "", req_low)
    if req_norm:
        for col in num_fields:
            col_norm = re.sub(r"[^a-z0-9]+", "", col.lower())
            if col_norm == req_norm or col_norm.startswith(req_norm) or req_norm in col_norm:
                return col
    return num_fields[0]


def _prioritize_report_result(result: MergeResult, primary_field: str) -> MergeResult:
    """Return shallow MergeResult copy placing primary_field first in numeric_fields."""
    if not primary_field or not result.numeric_fields or result.numeric_fields[0] == primary_field:
        return result
    if primary_field not in result.numeric_fields:
        return result
    reordered = [primary_field, *[c for c in result.numeric_fields if c != primary_field]]
    return dc_replace(result, numeric_fields=reordered)


def _build_kpi_section(result: MergeResult) -> str:
    diag = result.diagnostics
    n_total = len(result.records)
    r95_vals = [
        float(r.uncertainty_radius_95_m)
        for r in result.records
        if r.uncertainty_radius_95_m is not None and math.isfinite(float(r.uncertainty_radius_95_m))
    ]
    med_r95 = f"{float(np.median(r95_vals)):.1f} m" if r95_vals else "N/A"
    p95_r95 = f"{float(np.percentile(r95_vals, 95)):.1f} m" if r95_vals else "N/A"
    resolved_confs = [
        _finite_nonneg(r.confidence_score)
        for r in result.records
        if r.latitude is not None and r.longitude is not None
    ]
    mean_conf = f"{float(np.mean(resolved_confs)):.1f}%" if resolved_confs else "0.0%"
    total_len_km = sum(_finite_nonneg(s.length_m) for s in result.segments) / 1000.0

    shift_vals = [
        float(r.refinement_shift_m)
        for r in result.records
        if r.refinement_shift_m is not None and math.isfinite(float(r.refinement_shift_m))
    ]
    med_shift = f"{float(np.median(shift_vals)):.1f} m" if shift_vals else "N/A"
    p95_shift = f"{float(np.percentile(shift_vals, 95)):.1f} m" if shift_vals else "N/A"
    street_locked_n = sum(
        1
        for r in result.records
        if any(tok in str(r.location_method or "").lower() for tok in ("network", "osm", "hmm", "rail"))
    )
    street_pct = (100.0 * street_locked_n / max(1, n_total)) if n_total else 0.0

    cards = [
        (
            "Sanitized Measurements",
            f"{diag.total_measures_dedup or n_total}",
            f"Raw: {diag.total_measures_raw or n_total} | Deduped: {diag.duplicates_removed} | "
            f"Masked Sentinels: {diag.sentinel_zeros_masked}",
        ),
        (
            "Raw GPS Sanitization",
            f"{diag.clean_positions_used}",
            f"Raw GNSS: {diag.total_positions_raw} | Multipath Spikes Peeled: {diag.multipath_outliers_flagged} | "
            f"Stay Hubs: {diag.dwell_clusters_found}",
        ),
        (
            "Trajectory Resolution",
            f"{diag.resolved_count} / {n_total}",
            f"Transit Reconstructed: {diag.interpolated_count} | Street-Locked: {street_locked_n} ({street_pct:.1f}%)",
        ),
        (
            "Positional Accuracy & Confidence",
            med_r95,
            f"Median R95 (P95: {p95_r95}) | Mean Confidence: {mean_conf} | Route: {total_len_km:.2f} km",
        ),
        (
            "GNSS Scientific Refinement Shift",
            med_shift,
            f"Median Shift vs Raw GPS (P95: {p95_shift}) | Unresolved Gaps: {diag.unresolved_count}",
        ),
    ]
    items = []
    for label, val, sub in cards:
        items.append(
            f'<div class="kpi-card">'
            f'<div class="kpi-label">{_esc(label)}</div>'
            f'<div class="kpi-val">{_esc(val)}</div>'
            f'<div class="kpi-sub">{_esc(sub)}</div>'
            f"</div>"
        )
    return (
        '<section class="section">'
        "<h2>1. Data Sanitization &amp; GNSS Scientific Refinement Summary</h2>"
        f'<div class="kpi-grid">{"".join(items)}</div>'
        "</section>"
    )


def _build_inline_charts_section(
    result: MergeResult,
    cv_report: Optional[ValidationReport],
    theme_name: str,
    primary_field: str = "",
) -> str:
    num_fields = _resolve_numeric_fields(result)
    primary = _resolve_primary_report_field(result, primary_field)
    chart_specs: list[tuple[str, str, str]] = []
    if primary:
        chart_specs.append(
            ("timeseries", primary, f"Gap-aware time series for {primary} (unclamped peaks & WHO 2021 reference)")
        )
    if len(num_fields) >= 2:
        chart_specs.append(
            (
                "multi_pollutant",
                primary,
                "Multi-pollutant normalized dynamics, pairwise Pearson r & WHO 24-h ref. comparison",
            )
        )
    chart_specs.append(
        ("uncertainty_gaps", "", "Empirically calibrated 95% error radius R95(t), GNSS gap dt(t) & confidence")
    )
    chart_specs.append(
        ("kinematics", "", "Reconstructed speed profile, 4 kinematic speed zones & multipath spike audit")
    )
    if primary:
        chart_specs.append(
            ("regime_distribution", primary, f"Stratified KDE violin/IQR distribution for {primary}")
        )
    if cv_report is not None:
        chart_specs.append(
            ("cv_benchmark", "", "Spatial holdout cross-validation empirical error CDF & multi-horizon metrics")
        )

    figures: list[str] = []
    for kind, fld, caption in chart_specs:
        svg_markup = render_chart_svg_string(
            result=result,
            kind=kind,
            field_name=fld,
            theme=theme_name,
            cv_report=cv_report,
            watermark_text="",
            include_logo=False,
        )
        figures.append(
            f'<figure class="chart-card">'
            f"{svg_markup}"
            f"<figcaption>{_esc(caption)}</figcaption>"
            f"</figure>"
        )
    ch_sub = f" — Primary Channel: {_esc(primary)}" if primary else ""
    return (
        '<section class="section">'
        f"<h2>2. Diagnostic Scientific Visualizations (Inline Vector SVG){ch_sub}</h2>"
        f'<div class="chart-grid">{"".join(figures)}</div>'
        "</section>"
    )


def _build_pollutant_table_section(
    result: MergeResult,
    primary_field: str = "",
    highlight_primary: bool = False,
) -> str:
    num_fields = _resolve_numeric_fields(result)
    if not num_fields:
        return (
            '<section class="section">'
            "<h2>3. Per-Pollutant Unclamped Statistics &amp; WHO 2021 24-h Reference Comparison</h2>"
            "<p>No numeric environmental sensor columns detected in this dataset.</p>"
            "</section>"
        )

    primary = _resolve_primary_report_field(result, primary_field)
    if primary and primary in num_fields:
        ordered_fields = [primary, *[c for c in num_fields if c != primary]]
    else:
        ordered_fields = list(num_fields)

    total_rows = len(result.records)
    rows_html: list[str] = []
    for col in ordered_fields:
        vals = [v for r in result.records for v in [_extract_numeric_value(r, col)] if v is not None]
        valid_n = len(vals)
        miss_n = max(0, total_rows - valid_n)
        who = get_who_guideline(col)
        who_str = f"{who.threshold:g} {who.units}" if who else "—"
        if valid_n > 0:
            arr = np.asarray(vals, dtype=np.float64)
            max_abs = float(np.max(np.abs(arr)))
            if max_abs > 0.0:
                scaled_arr = arr / max_abs
                mean_v = float(np.mean(scaled_arr)) * max_abs
                std_v = float(np.std(scaled_arr)) * max_abs
            else:
                mean_v = 0.0
                std_v = 0.0
            vmin = _fmt_num(float(np.min(arr)))
            p25 = _fmt_num(float(np.percentile(arr, 25)))
            med = _fmt_num(float(np.median(arr)))
            mean = _fmt_num(mean_v)
            std = _fmt_num(std_v)
            p95 = _fmt_num(float(np.percentile(arr, 95)))
            vmax = _fmt_num(float(np.max(arr)))
            if who is not None:
                exc_n = sum(1 for v in vals if v > who.threshold)
                exc_pct = 100.0 * exc_n / valid_n
                cls_attr = ' class="num exceed"' if exc_n > 0 else ' class="num"'
                exc_cell = f"<td{cls_attr}>{exc_n} ({exc_pct:.1f}%)</td>"
            else:
                exc_cell = '<td class="num">—</td>'
        else:
            vmin = p25 = med = mean = std = p95 = vmax = "—"
            exc_cell = '<td class="num">—</td>'

        is_active = bool(highlight_primary and col == primary and len(ordered_fields) > 1)
        tr_open = '<tr class="active-channel-row">' if is_active else "<tr>"
        rows_html.append(
            f"{tr_open}"
            f"<td><strong>{_esc(col)}</strong></td>"
            f'<td class="num">{valid_n}</td>'
            f'<td class="num">{miss_n}</td>'
            f'<td class="num">{_esc(vmin)}</td>'
            f'<td class="num">{_esc(p25)}</td>'
            f'<td class="num">{_esc(med)}</td>'
            f'<td class="num">{_esc(mean)}</td>'
            f'<td class="num">{_esc(std)}</td>'
            f'<td class="num">{_esc(p95)}</td>'
            f'<td class="num"><strong>{_esc(vmax)}</strong></td>'
            f'<td class="num">{_esc(who_str)}</td>'
            f"{exc_cell}"
            "</tr>"
        )

    return (
        '<section class="section">'
        "<h2>3. Per-Pollutant Unclamped Statistics &amp; WHO 2021 24-h Reference Comparison</h2>"
        '<p class="note-text">'
        "<i>Note:</i> WHO 2021 PM<sub>2.5</sub>, PM<sub>10</sub>, and NO<sub>2</sub> benchmarks represent "
        "24-hour mean guidelines. For high-cadence mobile observations, <b>Obs. &gt; 24-h Ref.</b> indicates "
        "short-term microenvironment exposure peaks above the 24-hour reference level rather than regulatory "
        "24-hour mean non-compliance."
        "</p>"
        "<table><thead><tr>"
        "<th>Channel</th><th class=\"num\">Valid N</th><th class=\"num\">Masked/Missing</th>"
        "<th class=\"num\">Min</th><th class=\"num\">P25</th><th class=\"num\">Median</th>"
        "<th class=\"num\">Mean</th><th class=\"num\">Std</th><th class=\"num\">P95</th>"
        "<th class=\"num\">Peak (Max)</th><th class=\"num\">WHO 2021 24-h Ref.</th>"
        "<th class=\"num\">Obs. &gt; 24-h Ref.</th>"
        f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
        "</section>"
    )


def _dict_table(title: str, col_label: str, counts: dict[str, int], total: int) -> str:
    if not counts:
        return f"<div><h3>{_esc(title)}</h3><p>No entries recorded.</p></div>"
    rows = []
    denom = max(1, total)
    for k, v in sorted(counts.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))):
        pct = 100.0 * int(v) / denom
        rows.append(
            f"<tr><td>{_esc(_humanize_report_token(k))}</td>"
            f'<td class="num">{int(v)}</td>'
            f'<td class="num">{pct:.1f}%</td></tr>'
        )
    return (
        f"<div><h3>{_esc(title)}</h3>"
        f"<table><thead><tr><th>{_esc(col_label)}</th>"
        "<th class=\"num\">Count</th><th class=\"num\">Share</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def _build_stay_hub_schedule_html(result: MergeResult, primary_field: str = "") -> str:
    """Build pure-Python stationary Stay-Hub (STAY 1..N) microenvironment schedule table."""
    recs = _sorted_records(result)
    dwell_groups: dict[int, list[object]] = {}
    for rec in recs:
        if rec.dwell_cluster_id is not None and rec.latitude is not None and rec.longitude is not None:
            cid = int(rec.dwell_cluster_id)
            dwell_groups.setdefault(cid, []).append(rec)
    if not dwell_groups:
        return ""

    primary_col = _resolve_primary_report_field(result, primary_field)
    ordered_hubs = sorted(
        dwell_groups.values(),
        key=lambda grp: float(grp[0].timestamp),  # type: ignore[attr-defined]
    )
    rows_html: list[str] = []
    for idx, grp in enumerate(ordered_hubs[:16], start=1):
        if len(grp) < 3:
            continue
        t0 = float(grp[0].timestamp)  # type: ignore[attr-defined]
        t1 = float(grp[-1].timestamp)  # type: ignore[attr-defined]
        dur_min = max(0.1, (t1 - t0) / 60.0)
        lat_m = float(np.mean([float(r.latitude) for r in grp]))  # type: ignore[attr-defined]
        lon_m = float(np.mean([float(r.longitude) for r in grp]))  # type: ignore[attr-defined]
        conf_m = float(np.mean([float(r.confidence_score) for r in grp]))  # type: ignore[attr-defined]
        try:
            s0 = datetime.fromtimestamp(t0, tz=timezone.utc).strftime("%H:%M UTC")
            s1 = datetime.fromtimestamp(t1, tz=timezone.utc).strftime("%H:%M UTC")
            win_txt = f"{s0}–{s1}"
        except (OSError, OverflowError, ValueError):
            win_txt = f"{dur_min:.1f} min"
        p_vals = (
            [
                v
                for r in grp
                for v in [_extract_numeric_value(r, primary_col)]  # type: ignore[arg-type]
                if v is not None
            ]
            if primary_col
            else []
        )
        exp_txt = _fmt_num(float(np.mean(p_vals))) if p_vals else "—"
        rows_html.append(
            "<tr>"
            f"<td><strong>STAY {idx}</strong></td>"
            f"<td>{_esc(win_txt)}</td>"
            f'<td class="num">{dur_min:.1f} min</td>'
            f'<td class="num">{len(grp)}</td>'
            f'<td class="num">{lat_m:.5f}, {lon_m:.5f}</td>'
            f'<td class="num">{conf_m:.0f}%</td>'
            f'<td class="num">{_esc(exp_txt)}</td>'
            "</tr>"
        )
    if not rows_html:
        return ""
    exp_hdr = f"Mean {_esc(primary_col)}" if primary_col else "Mean Exposure"
    return (
        '<section class="section">'
        "<h2>4B. Stationary Stay-Hub Microenvironment Schedule</h2>"
        "<table><thead><tr>"
        "<th>Hub Code</th><th>UTC Window</th><th class=\"num\">Duration</th>"
        "<th class=\"num\">Samples</th><th class=\"num\">Centroid (Lat, Lon)</th>"
        f"<th class=\"num\">Mean Confidence</th><th class=\"num\">{exp_hdr}</th>"
        f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
        "</section>"
    )


def _build_regimes_and_conformal_section(result: MergeResult) -> str:
    diag = result.diagnostics
    total = len(result.records)
    reg_map = dict(diag.regime_counts)
    if not reg_map and result.records:
        for r in result.records:
            reg_map[r.regime] = reg_map.get(r.regime, 0) + 1
    meth_map = dict(diag.method_counts)
    if not meth_map and result.records:
        for r in result.records:
            meth_map[r.location_method] = meth_map.get(r.location_method, 0) + 1
    mode_map = dict(diag.mode_counts)
    if not mode_map and result.records:
        for r in result.records:
            mode_map[r.movement_mode] = mode_map.get(r.movement_mode, 0) + 1

    q95_rows = []
    for m_key, q_val in sorted(diag.conformal_q95_by_mode.items()):
        fv = _finite_opt(q_val)
        q_txt = f"{fv:.3f}" if fv is not None else "N/A"
        q95_rows.append(
            f"<tr><td>{_esc(_humanize_report_token(m_key))}</td><td class=\"num\">{q_txt}</td></tr>"
        )
    q95_html = (
        "<div><h3>Conformal 95% Quantile Multipliers</h3>"
        "<table><thead><tr><th>Movement Mode</th><th class=\"num\">q95 Factor</th></tr></thead>"
        f"<tbody>{''.join(q95_rows)}</tbody></table></div>"
        if q95_rows
        else "<div><h3>Conformal 95% Quantile Multipliers</h3><p>Default analytical Rayleigh scaling active.</p></div>"
    )

    return (
        '<section class="section">'
        "<h2>4. Space-Time Prism Regimes, Scientific Refinement Methods &amp; Conformal Calibration</h2>"
        '<div class="two-col">'
        f"{_dict_table('Space-Time Regimes', 'Regime', reg_map, total)}"
        f"{_dict_table('Active Scientific Refinement Methods', 'Method', meth_map, total)}"
        f"{_dict_table('Kinematic Movement Modes', 'Mode', mode_map, total)}"
        f"{q95_html}"
        "</div></section>"
    )


def _build_cv_section(cv_report: Optional[ValidationReport]) -> str:
    if cv_report is None:
        return (
            '<section class="section">'
            "<h2>5. Spatial Holdout Cross-Validation Benchmark</h2>"
            "<p>No spatial cross-validation benchmark attached to this report run.</p>"
            "</section>"
        )
    rows: list[str] = []
    for met in cv_report.metrics:
        rows.append(
            "<tr>"
            f"<td><strong>{_esc(_humanize_report_token(met.method))}</strong></td>"
            f"<td>{_esc(met.holdout_mode)}</td>"
            f'<td class="num">{int(met.n_evaluated)}</td>'
            f'<td class="num">{_fmt_cv_cell(met.median_error_m)}</td>'
            f'<td class="num">{_fmt_cv_cell(met.mean_error_m)}</td>'
            f'<td class="num">{_fmt_cv_cell(met.p90_error_m)}</td>'
            f'<td class="num">{_fmt_cv_cell(met.rmse_m)}</td>'
            f'<td class="num">{_fmt_cv_cell(met.max_error_m)}</td>'
            f'<td class="num">{_fmt_cv_signed_pct(met.improvement_vs_legacy_pct)}</td>'
            f'<td class="num">{_fmt_cv_cov_pct(met.empirical_coverage_95)}</td>'
            "</tr>"
        )
    summary_line = (
        f"<p><strong>Best Method:</strong> {_esc(_humanize_report_token(cv_report.best_method))} "
        f"| <strong>Best Median Error:</strong> {_fmt_metric_m(cv_report.best_median_error_m)} "
        f"(Legacy: {_fmt_metric_m(cv_report.legacy_median_error_m)}) "
        f"| <strong>Best RMSE:</strong> {_fmt_metric_m(cv_report.best_rmse_m)} "
        f"(Legacy: {_fmt_metric_m(cv_report.legacy_rmse_m)})</p>"
    )
    extra_summary = f"<p>{_esc(cv_report.summary_text)}</p>" if cv_report.summary_text else ""
    table_html = (
        "<table><thead><tr>"
        "<th>Method</th><th>Holdout Mode</th><th class=\"num\">N</th>"
        "<th class=\"num\">Median (m)</th><th class=\"num\">Mean (m)</th>"
        "<th class=\"num\">P90 (m)</th><th class=\"num\">RMSE (m)</th>"
        "<th class=\"num\">Max (m)</th><th class=\"num\">vs Nearest</th>"
        "<th class=\"num\">95% Coverage</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        if rows
        else "<p>No evaluation metrics available.</p>"
    )
    return (
        '<section class="section">'
        "<h2>5. Spatial Holdout Cross-Validation Benchmark</h2>"
        f"{summary_line}{extra_summary}{table_html}"
        "</section>"
    )


def _build_provenance_section(result: MergeResult, theme_obj: ChartTheme) -> str:
    diag = result.diagnostics
    epsg_str = (
        f"EPSG:{diag.detected_projected_epsg}"
        if diag.detected_projected_epsg is not None
        else "Local Transverse Mercator (ENU) / WGS84 Ellipsoidal"
    )
    msg_items: list[str] = [f"<li>{_esc(m)}</li>" for m in diag.messages[:30]]
    sample_notes: Sequence[str] = [r.notes for r in result.records if r.notes][:10]
    for note in sample_notes:
        msg_items.append(f"<li>Record note: {_esc(note)}</li>")
    for out_p in result.flagged_outliers[:8]:
        if out_p.outlier_reason:
            msg_items.append(f"<li>Flagged GNSS spike (row {out_p.source_row}): {_esc(out_p.outlier_reason)}</li>")
    if not msg_items:
        msg_items.append("<li>Deterministic reconstruction completed with zero warnings.</li>")

    bibtex_txt = (
        "@software{chaharbakhsh_2026_bch_gnss_refiner,\n"
        "  author    = {Chaharbakhsh, Behzad},\n"
        "  title     = {BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)},\n"
        "  version   = {1.2.0},\n"
        "  year      = {2026},\n"
        "  publisher = {Zenodo},\n"
        "  doi       = {10.5281/zenodo.25201600},\n"
        "  note      = {Official QGIS Plugin #7223; DOI: doi.org/10.5281/zenodo.25201600; "
        "ORCID: 0009-0001-7334-3069; github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner}\n"
        "}"
    )
    apa_txt = (
        "Chaharbakhsh, B. (2026). BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI) "
        "(Version 1.2.0) [QGIS Plugin #7223]. Zenodo. DOI: 10.5281/zenodo.25201600 "
        "(doi.org/10.5281/zenodo.25201600). ORCID: 0009-0001-7334-3069. "
        "Repository: github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner"
    )

    return (
        '<section class="section">'
        "<h2>6. Provenance Manifest &amp; Sanitization Audit Log</h2>"
        f"<p><strong>Metric Geodesic CRS:</strong> {_esc(epsg_str)} | "
        f"<strong>Reconstructed Trajectory Segments:</strong> {len(result.segments)} | "
        f"<strong>Report Theme:</strong> {_esc(theme_obj.name)}</p>"
        f'<ul class="audit-list">{"".join(msg_items)}</ul>'
        "</section>"
        '<section class="section">'
        "<h2>7. Academic Attribution, Official DOI, Author ORCID &amp; Software Citation</h2>"
        "<p><strong>Author:</strong> Behzad Chaharbakhsh &bull; "
        "<strong>Official DOI (Zenodo):</strong> <code>10.5281/zenodo.25201600</code> "
        "(doi.org/10.5281/zenodo.25201600) &bull; "
        "<strong>ORCID iD:</strong> <code>0009-0001-7334-3069</code> (orcid.org/0009-0001-7334-3069) &bull; "
        "<strong>Official QGIS Repository:</strong> Plugin #7223</p>"
        '<p class="note-text">'
        "Author status: M.Sc. Student in Territorial, Urban, Environmental and Landscape Planning, "
        "Politecnico di Torino (Turin, Italy). Independent open-source research software developed in a "
        "personal capacity; not affiliated with, endorsed by, or sponsored by Politecnico di Torino or Plume Labs."
        "</p>"
        '<div class="two-col">'
        f'<div><strong>BibTeX Citation (click to select):</strong><pre class="cite-box">{_esc(bibtex_txt)}</pre></div>'
        f'<div><strong>APA 7th Citation (click to select):</strong><pre class="cite-box">{_esc(apa_txt)}</pre></div>'
        "</div>"
        "</section>"
    )


def generate_html_report(
    result: MergeResult,
    output_path: str | Path,
    cv_report: Optional[ValidationReport] = None,
    theme: str = "Scientific",
    dataset_name: str = "",
    target_field: str = "",
) -> Path:
    """Write a self-contained UTF-8 HTML5 diagnostic & provenance report and return Path."""
    if result is None:
        raise ValueError("result must be a MergeResult instance, got None.")
    theme_obj = get_chart_theme(theme)
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    primary = _resolve_primary_report_field(result, target_field)
    eff_result = _prioritize_report_result(result, primary)
    explicit_field = bool(str(target_field or "").strip())

    logo_svg = _load_inline_masthead_logo()
    utc_span = _format_utc_span(eff_result)
    epsg_badge = (
        f"EPSG:{eff_result.diagnostics.detected_projected_epsg}"
        if eff_result.diagnostics.detected_projected_epsg is not None
        else "WGS84 + Metric ENU"
    )
    ds_clean = str(dataset_name or "").strip()
    ds_badge = f'          <span class="badge">Dataset: {_esc(ds_clean)}</span>\n' if ds_clean else ""
    ch_badge = f'          <span class="badge">Channel: {_esc(primary)}</span>\n' if primary else ""

    doc = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "  <title>BCH Wearable &amp; Mobile Sensor GPS/GNSS Scientific Refiner (EDI) — Scientific Report</title>\n"
        f"  <style>{_build_embedded_css(theme_obj)}</style>\n"
        "</head>\n"
        "<body>\n"
        '  <div class="container">\n'
        '    <header class="masthead">\n'
        f"      <div>{logo_svg}</div>\n"
        "      <div>\n"
        "        <h1>BCH Wearable &amp; Mobile Sensor GPS/GNSS Scientific Refiner (EDI)</h1>\n"
        '        <div class="sub-brand">Scientific Trajectory Reconstruction, Street-Locking '
        "&amp; Environmental Exposure Report (v1.2.0)</div>\n"
        '        <div class="meta">\n'
        f"{ds_badge}"
        f"{ch_badge}"
        f'          <span class="badge">Theme: {_esc(theme_obj.name)}</span>\n'
        f'          <span class="badge">{_esc(epsg_badge)}</span>\n'
        '          <span class="badge">DOI: 10.5281/zenodo.25201600</span>\n'
        '          <span class="badge">ORCID: 0009-0001-7334-3069</span>\n'
        f"          <span>{_esc(utc_span)}</span>\n"
        "        </div>\n"
        "      </div>\n"
        "    </header>\n"
        f"    {_build_kpi_section(eff_result)}\n"
        f"    {_build_inline_charts_section(eff_result, cv_report, theme_obj.name, primary_field=primary)}\n"
        f"    {_build_pollutant_table_section(eff_result, primary_field=primary, highlight_primary=explicit_field)}\n"
        f"    {_build_regimes_and_conformal_section(eff_result)}\n"
        f"    {_build_stay_hub_schedule_html(eff_result, primary_field=primary)}\n"
        f"    {_build_cv_section(cv_report)}\n"
        f"    {_build_provenance_section(eff_result, theme_obj)}\n"
        '    <footer class="report-footer">\n'
        "      Generated offline by BCH Wearable &amp; Mobile Sensor GPS/GNSS Scientific Refiner (EDI) "
        "(Behzad Chaharbakhsh &bull; DOI: 10.5281/zenodo.25201600 &bull; ORCID: 0009-0001-7334-3069) "
        "&bull; Licensed under GPL-3.0-or-later\n"
        "    </footer>\n"
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    )
    out_path.write_text(doc, encoding="utf-8")
    return out_path
