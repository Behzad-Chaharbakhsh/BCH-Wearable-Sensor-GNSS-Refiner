# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Dual-backend publication-grade scientific chart engine (Matplotlib OO + pure-Qt fallback)."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import math
import os
from pathlib import Path
import re
import sys
import threading
from typing import Optional, Sequence
import zipfile

import numpy as np
from qgis.PyQt import sip
from qgis.PyQt.QtCore import (
    QBuffer,
    QCoreApplication,
    QIODevice,
    QMarginsF,
    QPointF,
    QRectF,
    QSize,
    QSizeF,
    Qt,
)
from qgis.PyQt.QtGui import (
    QBrush,
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPageLayout,
    QPageSize,
    QPdfWriter,
    QPen,
    QPolygonF,
)
from qgis.PyQt.QtSvg import QSvgGenerator, QSvgRenderer

from ..core.models import (
    MERGED_METADATA_FIELDS,
    MergedRecord,
    MergeResult,
    ValidationReport,
    is_nonfinite_float_token,
)
from .themes import CHART_THEMES, ChartTheme, get_chart_theme, get_who_guideline

CHART_KINDS: list[str] = [
    "timeseries",
    "uncertainty_gaps",
    "kinematics",
    "regime_distribution",
    "cv_benchmark",
    "multi_pollutant",
]

MAX_SENSOR_CONTINUITY_GAP_S: float = 180.0
_LOGICAL_W: float = 1380.0
_LOGICAL_H: float = 792.0
_FALLBACK_QT_APP: Optional[QGuiApplication] = None
_SVG_SALT_COUNTER: int = 0
_MPL_RENDER_LOCK = threading.RLock()
_QT_RENDER_LOCK = threading.RLock()
_QT_APP_LOCK = threading.Lock()
_SVG_SALT_LOCK = threading.Lock()

try:
    import matplotlib
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.backends.backend_pdf import FigureCanvasPdf
    from matplotlib.backends.backend_svg import FigureCanvasSVG
    from matplotlib.figure import Figure
    from matplotlib.patches import Circle, FancyBboxPatch, PathPatch, Rectangle
    from matplotlib.path import Path as MplPath

    MATPLOTLIB_AVAILABLE: bool = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False


def _ensure_qt_application() -> None:
    """Guarantee a live QCoreApplication/QGuiApplication without writing /tmp styles.db."""
    global _FALLBACK_QT_APP
    if QCoreApplication.instance() is not None:
        return
    with _QT_APP_LOCK:
        if QCoreApplication.instance() is not None:
            return
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if hasattr(sip, "setdestroyonexit"):
            sip.setdestroyonexit(False)
        if threading.current_thread() is threading.main_thread():
            _FALLBACK_QT_APP = QGuiApplication([])
            setattr(sys, "_edi_qt_app", _FALLBACK_QT_APP)
        else:
            ready = threading.Event()
            parked = threading.Event()

            def _qt_app_owner() -> None:
                global _FALLBACK_QT_APP
                app = QGuiApplication([])
                _FALLBACK_QT_APP = app
                setattr(sys, "_edi_qt_app", app)
                ready.set()
                parked.wait()

            owner_thread = threading.Thread(
                target=_qt_app_owner,
                name="edi_qt_app_owner",
                daemon=True,
            )
            owner_thread.start()
            ready.wait()


_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_WHITESPACE_CTRL_RE = re.compile(r"[\t\n\r]+")


def _clean_display_text(text: object) -> str:
    """Strip XML-1.0-illegal ASCII control characters while preserving Unicode text."""
    if text is None:
        return ""
    norm = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return _XML_ILLEGAL_CTRL_RE.sub("", norm)


def _clean_chart_label(text: object) -> str:
    """Sanitize a single-line chart label, title, or watermark."""
    return _WHITESPACE_CTRL_RE.sub(" ", _clean_display_text(text))


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", _clean_chart_label(text).strip()).strip("_")
    return cleaned or "export"


def _fmt_num(val: float) -> str:
    if not math.isfinite(val):
        return "0"
    abs_v = abs(val)
    if abs_v >= 100000.0:
        return f"{val:.3g}"
    if abs_v >= 1000.0:
        return f"{val:.1f}".rstrip("0").rstrip(".")
    if abs_v >= 1.0 or abs_v == 0.0:
        return f"{val:.2f}".rstrip("0").rstrip(".")
    return f"{val:.4g}"


def _finite_opt(val: object) -> Optional[float]:
    """Return finite float, or None if None/bool/non-numeric/NaN/Inf."""
    if val is None or isinstance(val, (bool, np.bool_)):
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    return fval if math.isfinite(fval) else None


def _finite_nonneg(val: object, default: float = 0.0) -> float:
    """Return finite non-negative float, or default if None/bool/NaN/Inf/negative."""
    fval = _finite_opt(val)
    if fval is None or fval < 0.0:
        return default
    return fval


def _fmt_metric_m(val: object, decimals: int = 2) -> str:
    """Format an error metric in meters, returning 'N/A' when non-finite."""
    fval = _finite_opt(val)
    if fval is None:
        return "N/A"
    return f"{fval:.{decimals}f} m"


def _format_utc_tick(ts: float, span_s: float) -> str:
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return f"{ts:.0f}s"
    if span_s > 86400.0 * 1.2:
        return dt.strftime("%m-%d %H:%M")
    if span_s > 3600.0:
        return dt.strftime("%H:%M")
    return dt.strftime("%H:%M:%S")


def _format_utc_range(records: Sequence[MergedRecord]) -> str:
    finite_ts = [float(r.timestamp) for r in records if math.isfinite(float(r.timestamp))]
    if not finite_ts:
        return "No timestamped records"
    t0, t1 = min(finite_ts), max(finite_ts)
    try:
        s0 = datetime.fromtimestamp(t0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        s1 = datetime.fromtimestamp(t1, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (OSError, OverflowError, ValueError):
        return f"Span: {t1 - t0:.0f} s"
    return s0 if math.isclose(t0, t1, abs_tol=1.0) else f"{s0} to {s1}"


_SVG_XML_TOKEN_RE = re.compile(
    r"""<!--.*?-->|<!\[CDATA\[.*?\]\]>|(<[A-Za-z_:][A-Za-z0-9._:-]*(?:[^<>"']|"[^"]*"|'[^']*')*>)""",
    re.DOTALL,
)
_SVG_ID_ATTR_RE = re.compile(r"""((?<=\s)(?:xml:)?id\s*=\s*)(["'])([^"']+)\2""")
_SVG_URL_REF_RE = re.compile(r"""url\(\s*(&quot;|&apos;|["']?)#([^)"'&\s]+)\1\s*\)""")
_SVG_HREF_REF_RE = re.compile(r"""((?<=\s)(?:xlink:)?href\s*=\s*)(["'])#([^"']+)\2""")


def _sanitize_svg_markup(raw_svg: str) -> str:
    """Strip XML/DOCTYPE headers, external RDF metadata, and XML-illegal control characters."""
    cleaned = _XML_ILLEGAL_CTRL_RE.sub("", raw_svg)
    cleaned = re.sub(r"<\?xml[^>]*\?>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<!DOCTYPE[^>]*>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(
        r"<metadata\b[^>]*>.*?</metadata>",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    svg_pos = cleaned.find("<svg")
    if svg_pos > 0:
        cleaned = cleaned[svg_pos:]
    cleaned = cleaned.strip()
    if "xlink:href" not in cleaned and 'xmlns:xlink="http://www.w3.org/1999/xlink"' in cleaned:
        cleaned = cleaned.replace(' xmlns:xlink="http://www.w3.org/1999/xlink"', "")
    return cleaned


def _salt_svg_ids(svg_markup: str, salt: str) -> str:
    """Namespace internal SVG element IDs and url(#...)/href='#...' references inside XML tags."""
    prefix = f"{salt}_"
    defined_ids: dict[str, str] = {}
    for tok_match in _SVG_XML_TOKEN_RE.finditer(svg_markup):
        tag_txt = tok_match.group(1)
        if tag_txt is None:
            continue
        for id_match in _SVG_ID_ATTR_RE.finditer(tag_txt):
            raw_id = id_match.group(3)
            if raw_id and raw_id not in defined_ids:
                defined_ids[raw_id] = raw_id if raw_id.startswith(prefix) else f"{prefix}{raw_id}"
    if not defined_ids:
        return svg_markup

    def _replace_id(match: re.Match[str]) -> str:
        old_id = match.group(3)
        new_id = defined_ids.get(old_id, old_id)
        return f"{match.group(1)}{match.group(2)}{new_id}{match.group(2)}"

    def _replace_url(match: re.Match[str]) -> str:
        quote = match.group(1)
        old_id = match.group(2)
        new_id = defined_ids.get(old_id, old_id)
        return f"url({quote}#{new_id}{quote})"

    def _replace_href(match: re.Match[str]) -> str:
        old_id = match.group(3)
        new_id = defined_ids.get(old_id, old_id)
        return f"{match.group(1)}{match.group(2)}#{new_id}{match.group(2)}"

    def _rewrite_tag(tok_match: re.Match[str]) -> str:
        tag_txt = tok_match.group(1)
        if tag_txt is None:
            return tok_match.group(0)
        tag_txt = _SVG_ID_ATTR_RE.sub(_replace_id, tag_txt)
        tag_txt = _SVG_URL_REF_RE.sub(_replace_url, tag_txt)
        tag_txt = _SVG_HREF_REF_RE.sub(_replace_href, tag_txt)
        return tag_txt

    return _SVG_XML_TOKEN_RE.sub(_rewrite_tag, svg_markup)


def _validate_chart_params(
    result: MergeResult,
    kind: str,
    theme: str,
    fmt: str,
    dpi: int,
) -> tuple[str, ChartTheme, str, int]:
    if result is None:
        raise ValueError("result must be a MergeResult instance, got None.")
    kind_norm = kind.strip().lower() if isinstance(kind, str) else ""
    if kind_norm not in CHART_KINDS:
        raise ValueError(f"Unsupported chart kind {kind!r}. Expected one of {CHART_KINDS}.")
    theme_obj = get_chart_theme(theme)
    fmt_norm = fmt.strip().lower().lstrip(".") if isinstance(fmt, str) else ""
    if fmt_norm not in {"png", "svg", "pdf"}:
        raise ValueError(f"Unsupported chart format {fmt!r}. Expected 'png', 'svg', or 'pdf'.")
    if isinstance(dpi, (bool, np.bool_)) or not isinstance(dpi, (int, float, np.integer, np.floating)):
        raise ValueError(f"Invalid dpi {dpi!r}; must be an integer in 1..2400.")
    fdpi = float(dpi)
    if not math.isfinite(fdpi) or fdpi < 1.0 or fdpi > 2400.0:
        raise ValueError(f"Invalid dpi {dpi!r}; must be in 1..2400.")
    dpi_int = int(fdpi)
    if dpi_int < 1 or dpi_int > 2400:
        raise ValueError(f"Invalid dpi {dpi!r}; must be in 1..2400.")
    return kind_norm, theme_obj, fmt_norm, dpi_int


def _validate_pixel_dim(val: object, name: str) -> int:
    """Validate QImage pixel width/height in 1..16384, rejecting bool, non-numeric, and non-finite."""
    if isinstance(val, (bool, np.bool_)) or not isinstance(val, (int, float, np.integer, np.floating)):
        raise ValueError(f"Invalid {name} {val!r}; must be a finite number in 1..16384.")
    fval = float(val)
    if not math.isfinite(fval) or fval < 1.0 or fval > 16384.0:
        raise ValueError(f"Invalid {name} {val!r}; must be in 1..16384.")
    ival = int(fval)
    if ival < 1 or ival > 16384:
        raise ValueError(f"Invalid {name} {val!r}; must be in 1..16384.")
    return ival


_TIMESTAMP_ALIAS_LOWER: frozenset[str] = frozenset({"date", "date (utc)", "time", "datetime"})


def _resolve_numeric_fields(result: MergeResult) -> list[str]:
    meta_exact = frozenset(MERGED_METADATA_FIELDS)
    resolved: list[str] = []
    for col in result.numeric_fields:
        if not col:
            continue
        stripped = col.strip()
        if (
            stripped
            and col not in meta_exact
            and stripped not in meta_exact
            and stripped.lower() not in _TIMESTAMP_ALIAS_LOWER
            and col not in resolved
        ):
            resolved.append(col)
    return resolved


def _resolve_target_field(result: MergeResult, field_name: str) -> str:
    num_fields = _resolve_numeric_fields(result)
    req = field_name.strip() if isinstance(field_name, str) else ""
    if not req:
        for kw in ("pm 2.5", "pm2.5", "pm2,5", "no2", "pm 10", "pm10", "voc", "pm 1"):
            for col in num_fields:
                low = col.lower()
                if "aqi" not in low and kw in low:
                    return col
        return num_fields[0] if num_fields else ""
    for col in num_fields:
        if col == req:
            return col
    for col in result.field_order:
        if col == req:
            return col
    req_low = req.lower()
    for col in num_fields:
        if col.lower() == req_low:
            return col
    for col in result.field_order:
        if col.lower() == req_low:
            return col
    return req


def _is_plume_sentinel_zero(rec: MergedRecord, field_name: str, val: float) -> bool:
    low = field_name.lower()
    if "aqi" not in low or val != 0.0:
        return False
    pm_keys = [
        k for k in list(rec.numeric_values.keys()) + list(rec.values.keys())
        if "pm" in k.lower() and "aqi" not in k.lower()
    ]
    if not pm_keys:
        return False
    for pk in pm_keys:
        nv = rec.numeric_values.get(pk)
        if nv is not None and math.isfinite(float(nv)):
            return False
        sv = rec.values.get(pk, "").strip()
        if sv and not is_nonfinite_float_token(sv):
            return False
    return True


def _extract_numeric_value(rec: MergedRecord, field_name: str) -> Optional[float]:
    if not field_name:
        return None
    if field_name in rec.numeric_values:
        raw_num = rec.numeric_values[field_name]
        if raw_num is None or isinstance(raw_num, bool):
            return None
        val = float(raw_num)
        if not math.isfinite(val) or _is_plume_sentinel_zero(rec, field_name, val):
            return None
        return val
    if field_name in rec.values:
        tok = str(rec.values[field_name]).strip()
        if not tok or is_nonfinite_float_token(tok):
            return None
        try:
            val = float(tok)
        except ValueError:
            return None
        if not math.isfinite(val) or _is_plume_sentinel_zero(rec, field_name, val):
            return None
        return val
    scalar = getattr(rec, field_name, None)
    if isinstance(scalar, (int, float)) and not isinstance(scalar, bool):
        fval = float(scalar)
        return fval if math.isfinite(fval) else None
    return None


def _sorted_records(result: MergeResult) -> list[MergedRecord]:
    return sorted(
        (r for r in result.records if math.isfinite(float(r.timestamp))),
        key=lambda r: float(r.timestamp),
    )


def _compute_time_bounds(timestamps: Sequence[float]) -> tuple[float, float]:
    if not timestamps:
        return 0.0, 60.0
    t_min = float(min(timestamps))
    t_max = float(max(timestamps))
    if math.isclose(t_min, t_max, abs_tol=1e-6):
        return t_min - 60.0, t_max + 60.0
    pad = max(1.0, (t_max - t_min) * 0.02)
    return t_min - pad, t_max + pad


def _compute_unclamped_ylim(
    values: Sequence[float],
    ref_values: Sequence[float] = (),
    anchor_zero_ratio: float = 0.28,
) -> tuple[float, float]:
    finite = [float(v) for v in values if math.isfinite(float(v))]
    if not finite:
        refs = [float(r) for r in ref_values if math.isfinite(float(r))]
        if refs:
            top = max(refs) * 1.2
            return 0.0, max(1.0, top)
        return 0.0, 10.0
    raw_min = min(finite)
    raw_max = max(finite)
    refs = [float(r) for r in ref_values if math.isfinite(float(r))]
    hi = max([raw_max, *refs]) if refs else raw_max
    lo = min([raw_min, *refs]) if refs else raw_min
    if lo >= 0.0 and hi > 0.0 and lo <= anchor_zero_ratio * hi:
        lo = 0.0
    if math.isclose(lo, hi, abs_tol=1e-9):
        pad = max(1.0, abs(hi) * 0.12)
        low_bound = max(0.0, lo - pad) if raw_min >= 0.0 else lo - pad
        return low_bound, hi + pad
    span = hi - lo
    if not math.isfinite(span):
        return lo, hi
    bottom_pad = 0.0 if (lo == 0.0 and raw_min >= 0.0) else 0.04 * span
    y_lo = lo - bottom_pad
    y_hi = hi + 0.09 * span
    return (y_lo if math.isfinite(y_lo) else lo), (y_hi if math.isfinite(y_hi) else hi)


def _build_gap_aware_runs(
    records: Sequence[MergedRecord],
    extractor,
    max_gap_s: float = MAX_SENSOR_CONTINUITY_GAP_S,
) -> tuple[list[list[tuple[float, float]]], list[tuple[float, float]]]:
    runs: list[list[tuple[float, float]]] = []
    dropout_spans: list[tuple[float, float]] = []
    current_run: list[tuple[float, float]] = []
    prev_session: Optional[int] = None
    prev_valid_ts: Optional[float] = None
    prev_any_ts: Optional[float] = None

    for rec in records:
        ts = float(rec.timestamp)
        if prev_any_ts is not None and (ts - prev_any_ts) > max_gap_s:
            dropout_spans.append((prev_any_ts, ts))
        prev_any_ts = ts

        val = extractor(rec)
        if val is None or not math.isfinite(float(val)):
            if current_run:
                runs.append(current_run)
                current_run = []
            continue

        fval = float(val)
        break_needed = (
            prev_session is not None
            and (
                rec.session_id != prev_session
                or prev_valid_ts is None
                or (ts - prev_valid_ts) > max_gap_s
                or (ts - prev_valid_ts) < 0.0
            )
        )
        if break_needed and current_run:
            runs.append(current_run)
            current_run = []
        current_run.append((ts, fval))
        prev_session = rec.session_id
        prev_valid_ts = ts

    if current_run:
        runs.append(current_run)
    return runs, dropout_spans


def _runs_to_nan_arrays(
    runs: Sequence[Sequence[tuple[float, float]]],
) -> tuple[np.ndarray, np.ndarray, list[tuple[float, float]]]:
    xs: list[float] = []
    ys: list[float] = []
    singletons: list[tuple[float, float]] = []
    for idx, run in enumerate(runs):
        if not run:
            continue
        if len(run) == 1:
            singletons.append(run[0])
        if idx > 0:
            xs.append(math.nan)
            ys.append(math.nan)
        for pt_t, pt_v in run:
            xs.append(pt_t)
            ys.append(pt_v)
    return np.asarray(xs, dtype=np.float64), np.asarray(ys, dtype=np.float64), singletons


def _compute_rolling_runs(
    runs: Sequence[Sequence[tuple[float, float]]],
) -> list[list[tuple[float, float]]]:
    smoothed: list[list[tuple[float, float]]] = []
    for run in runs:
        n_pts = len(run)
        if n_pts < 3:
            continue
        win = min(15, max(3, (n_pts // 8) | 1))
        half = win // 2
        vals = np.fromiter((p[1] for p in run), dtype=np.float64, count=n_pts)
        max_abs = float(np.max(np.abs(vals)))
        scale_r = max_abs if max_abs > 1e100 else 1.0
        s_vals = vals / scale_r
        csum = np.concatenate(([0.0], np.cumsum(s_vals)))
        out_run: list[tuple[float, float]] = []
        for idx in range(n_pts):
            lo = max(0, idx - half)
            hi = min(n_pts, idx + half + 1)
            mean_v = float((csum[hi] - csum[lo]) / max(1, hi - lo)) * scale_r
            out_run.append((run[idx][0], mean_v))
        smoothed.append(out_run)
    return smoothed


def _compute_kde_envelope(values: np.ndarray, grid_n: int = 32) -> tuple[np.ndarray, np.ndarray]:
    if values.size == 0:
        return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64)
    vmin = float(np.min(values))
    vmax = float(np.max(values))
    max_abs = float(np.max(np.abs(values)))
    if values.size < 2 or math.isclose(vmin, vmax, rel_tol=1e-9, abs_tol=1e-9):
        bw = max(0.25, abs(vmax) * 0.04)
        if max_abs > 0.0:
            s_min = vmin / max_abs
            s_max = vmax / max_abs
            s_bw = max(bw / max_abs, 1e-12)
            s_grid = np.linspace(s_min - 2.0 * s_bw, s_max + 2.0 * s_bw, grid_n)
            diffs_1d = np.clip((s_grid - s_min) / s_bw, -60.0, 60.0)
            dens = np.exp(-0.5 * (diffs_1d ** 2))
            return s_grid * max_abs, dens
        grid = np.linspace(vmin - 2.0 * bw, vmax + 2.0 * bw, grid_n)
        dens = np.exp(-0.5 * ((grid - vmin) / bw) ** 2)
        return grid, dens
    scaled = values / max_abs if max_abs > 0.0 else values
    std_s = float(np.std(scaled))
    iqr_s = float(np.percentile(scaled, 75) - np.percentile(scaled, 25))
    scale_s = min(std_s, iqr_s / 1.34) if iqr_s > 1e-12 else std_s
    s_min = vmin / max_abs if max_abs > 0.0 else vmin
    s_max = vmax / max_abs if max_abs > 0.0 else vmax
    bw_s = max((s_max - s_min) * 0.04, 0.9 * scale_s * (values.size ** (-0.2)), 1e-12)
    s_grid = np.linspace(s_min - 0.5 * bw_s, s_max + 0.5 * bw_s, grid_n)
    diffs = np.clip((s_grid[:, None] - scaled[None, :]) / bw_s, -60.0, 60.0)
    dens = np.mean(np.exp(-0.5 * (diffs ** 2)), axis=1)
    peak = float(np.max(dens))
    if peak > 1e-12:
        dens = dens / peak
    grid = s_grid * max_abs if max_abs > 0.0 else s_grid
    return grid, dens


@dataclass
class _ViolinGroup:
    label: str
    color: str
    values: np.ndarray
    grid_y: np.ndarray
    density: np.ndarray
    p05: float
    p25: float
    p50: float
    p75: float
    p95: float


def _build_violin_groups(
    records: Sequence[MergedRecord],
    field_name: str,
    theme_obj: ChartTheme,
) -> list[_ViolinGroup]:
    regime_order = [
        ("exact_match", "Exact Match"),
        ("dwell_hold", "Dwell Hold"),
        ("transit_interpolated", "Transit Interp"),
        ("boundary_hold", "Boundary Hold"),
        ("unresolved_gap", "Unresolved Gap"),
    ]
    buckets: list[tuple[str, str, list[float]]] = []
    for key, label in regime_order:
        vals = [
            v for r in records
            if r.regime == key
            for v in [_extract_numeric_value(r, field_name)]
            if v is not None
        ]
        if vals:
            buckets.append((label, theme_obj.regime_colors.get(key, theme_obj.primary_color), vals))

    if len(buckets) < 2:
        mode_order = [
            ("stationary", "Mode: Stationary"),
            ("walking", "Mode: Walking"),
            ("cycling", "Mode: Cycling"),
            ("driving", "Mode: Driving"),
            ("rapid_transit", "Mode: Rapid"),
        ]
        for key, label in mode_order:
            vals = [
                v for r in records
                if r.movement_mode == key
                for v in [_extract_numeric_value(r, field_name)]
                if v is not None
            ]
            if vals:
                buckets.append((label, theme_obj.mode_colors.get(key, theme_obj.secondary_color), vals))

    groups: list[_ViolinGroup] = []
    for label, color, raw_vals in buckets[:6]:
        arr = np.asarray(raw_vals, dtype=np.float64)
        grid_y, dens = _compute_kde_envelope(arr)
        p05, p25, p50, p75, p95 = np.percentile(arr, [5, 25, 50, 75, 95])
        groups.append(
            _ViolinGroup(
                label=f"{label} (n={arr.size})",
                color=color,
                values=arr,
                grid_y=grid_y,
                density=dens,
                p05=float(p05),
                p25=float(p25),
                p50=float(p50),
                p75=float(p75),
                p95=float(p95),
            )
        )
    return groups


def _extract_outlier_spikes(result: MergeResult) -> list[tuple[float, float]]:
    spikes: list[tuple[float, float]] = []
    clean_ts = np.asarray([float(p.timestamp) for p in result.clean_positions], dtype=np.float64)
    for out_p in result.flagged_outliers:
        ts = float(out_p.timestamp)
        if not math.isfinite(ts):
            continue
        spd: Optional[float] = None
        if out_p.speed_mps is not None and math.isfinite(float(out_p.speed_mps)) and float(out_p.speed_mps) > 0:
            spd = float(out_p.speed_mps)
        if spd is None and out_p.outlier_reason:
            v_match = re.search(r"v=([0-9]+(?:\.[0-9]+)?)", out_p.outlier_reason)
            if v_match:
                spd = float(v_match.group(1))
            else:
                d_match = re.search(r"d_in=([0-9]+(?:\.[0-9]+)?)", out_p.outlier_reason)
                if d_match and clean_ts.size > 0:
                    idx = int(np.argmin(np.abs(clean_ts - ts)))
                    dt = max(1.0, abs(float(clean_ts[idx]) - ts))
                    spd = float(d_match.group(1)) / dt
        if spd is None:
            spd = 25.0
        spikes.append((ts, min(95.0, max(2.0, spd))))
    return spikes


def _compute_correlation_matrix(
    records: Sequence[MergedRecord],
    fields: Sequence[str],
) -> np.ndarray:
    n_f = len(fields)
    corr = np.eye(n_f, dtype=np.float64)
    if n_f < 2 or not records:
        return corr
    cols: list[np.ndarray] = []
    for col in fields:
        arr = np.asarray(
            [
                float(v) if v is not None else math.nan
                for v in (_extract_numeric_value(r, col) for r in records)
            ],
            dtype=np.float64,
        )
        cols.append(arr)
    for idx_a in range(n_f):
        for idx_b in range(idx_a + 1, n_f):
            va = cols[idx_a]
            vb = cols[idx_b]
            mask = np.isfinite(va) & np.isfinite(vb)
            if int(np.sum(mask)) >= 3:
                va_m = va[mask]
                vb_m = vb[mask]
                raw_max_a = float(np.max(np.abs(va_m)))
                raw_max_b = float(np.max(np.abs(vb_m)))
                if raw_max_a <= 0.0 or raw_max_b <= 0.0:
                    val_r = 0.0
                else:
                    sa = (
                        (va_m / raw_max_a) - float(np.mean(va_m / raw_max_a))
                        if raw_max_a > 1e100
                        else va_m - float(np.mean(va_m))
                    )
                    sb = (
                        (vb_m / raw_max_b) - float(np.mean(vb_m / raw_max_b))
                        if raw_max_b > 1e100
                        else vb_m - float(np.mean(vb_m))
                    )
                    max_a = float(np.max(np.abs(sa)))
                    max_b = float(np.max(np.abs(sb)))
                    if max_a <= 0.0 or max_b <= 0.0 or not (math.isfinite(max_a) and math.isfinite(max_b)):
                        val_r = 0.0
                    else:
                        ua = sa / max_a
                        ub = sb / max_b
                        denom = math.sqrt(float(np.sum(ua * ua)) * float(np.sum(ub * ub)))
                        val_r = float(np.sum(ua * ub)) / denom if denom > 1e-12 else 0.0
                        val_r = max(-1.0, min(1.0, val_r)) if math.isfinite(val_r) else 0.0
            else:
                val_r = 0.0
            corr[idx_a, idx_b] = val_r
            corr[idx_b, idx_a] = val_r
    return corr


def _select_multipollutant_fields(result: MergeResult, max_fields: int = 8) -> list[str]:
    all_num = _resolve_numeric_fields(result)
    phys = [c for c in all_num if "aqi" not in c.lower() and "index" not in c.lower()]
    idx_cols = [c for c in all_num if c not in phys]
    ordered = phys + idx_cols
    return ordered[:max_fields]


def _normalize_channel_scale(vals: Sequence[float] | np.ndarray) -> float:
    """Return positive channel normalization scale (or 0.0 when all values are ~0)."""
    arr = np.asarray(vals, dtype=np.float64)
    if arr.size == 0:
        return 0.0
    abs_arr = np.abs(arr)
    max_abs = float(np.max(abs_arr))
    if max_abs <= 1e-9:
        return 0.0
    base_scale = 0.0
    if float(np.min(arr)) >= 0.0:
        p95_pos = float(np.percentile(arr, 95))
        if p95_pos > 1e-9:
            base_scale = p95_pos
    if base_scale <= 1e-9:
        abs_p95 = float(np.percentile(abs_arr, 95))
        base_scale = abs_p95 if abs_p95 > 1e-9 else max_abs
    return float(max(base_scale, max_abs / 5.0))


def _scale_channel_runs(
    runs: Sequence[Sequence[tuple[float, float]]],
    scale: float,
) -> list[list[tuple[float, float]]]:
    """Normalize gap-aware runs safely without blowing up near-zero or negative channels."""
    if scale <= 1e-9:
        return [[(pt_t, 0.0) for pt_t, _ in run] for run in runs]
    return [[(pt_t, pt_v / scale) for pt_t, pt_v in run] for run in runs]


def _compute_normalized_timeline_ylim(scaled_values: Sequence[float]) -> tuple[float, float]:
    """Compute dynamic Y-limits enclosing both negative and positive normalized excursions."""
    if not scaled_values:
        return 0.0, 1.296
    norm_min = float(min(scaled_values))
    norm_max = float(max(scaled_values))
    if norm_min < 0.0:
        y_lo = norm_min * 1.12
        y_hi = max(0.25, norm_max * 1.12)
        if (y_hi - y_lo) < 0.5:
            pad = 0.5 * (0.5 - (y_hi - y_lo))
            y_lo -= pad
            y_hi += pad
        return y_lo, y_hi
    return 0.0, max(1.296, max(1.08, norm_max * 1.08))


def _chart_titles(
    result: MergeResult,
    kind_norm: str,
    target_field: str,
    cv_report: Optional[ValidationReport],
) -> tuple[str, str]:
    recs = _sorted_records(result)
    span_str = _format_utc_range(recs)
    n_rec = len(result.records)
    if kind_norm == "timeseries":
        label = _clean_chart_label(target_field) or "Environmental Sensor Series"
        return (
            f"Gap-Aware Temporal Exposure Profile — {label}",
            f"N={n_rec} records | Continuity break > {MAX_SENSOR_CONTINUITY_GAP_S:.0f}s | {span_str}",
        )
    if kind_norm == "uncertainty_gaps":
        res_n = result.diagnostics.resolved_count
        return (
            "Positional Uncertainty (Calibrated R95), GNSS Gap Interval & Confidence",
            f"Resolved: {res_n}/{n_rec} | Clean GNSS Anchors: {result.diagnostics.clean_positions_used} | {span_str}",
        )
    if kind_norm == "kinematics":
        out_n = len(result.flagged_outliers) or result.diagnostics.multipath_outliers_flagged
        return (
            "Reconstructed Trajectory Kinematics, Movement Regimes & Multipath Audit",
            f"Segments: {len(result.segments)} | Multipath Spikes Filtered: {out_n} | {span_str}",
        )
    if kind_norm == "regime_distribution":
        label = _clean_chart_label(target_field) or "Sensor Distribution"
        return (
            f"Stratified Regime Distribution & Confidence Breakdown — {label}",
            f"Dwell Clusters: {result.diagnostics.dwell_clusters_found} | {span_str}",
        )
    if kind_norm == "cv_benchmark":
        if cv_report is not None and cv_report.best_method:
            best_m = _clean_chart_label(cv_report.best_method)
            med_txt = _fmt_metric_m(cv_report.best_median_error_m)
            rmse_txt = _fmt_metric_m(cv_report.best_rmse_m)
            return (
                "Spatial Holdout Cross-Validation Benchmark (Error CDF & Multi-Horizon Metrics)",
                f"Best: {best_m} | Median: {med_txt} | RMSE: {rmse_txt}",
            )
        return (
            "Spatial Holdout Cross-Validation & Empirical Calibration Summary",
            f"GNSS Anchors: {result.diagnostics.clean_positions_used} | {span_str}",
        )
    return (
        "Multi-Pollutant Normalized Dynamics, Correlation Matrix & WHO 24-h Ref. Comparison",
        f"Numeric Channels: {len(_resolve_numeric_fields(result))} | {span_str}",
    )


# ---------------------------------------------------------------------------
# Matplotlib OO Renderer (Primary Backend)
# ---------------------------------------------------------------------------


def _style_mpl_axes(ax, theme_obj: ChartTheme) -> None:
    ax.set_facecolor(theme_obj.plot_bg)
    for spine in ax.spines.values():
        spine.set_color(theme_obj.spine_color)
        spine.set_linewidth(0.9)
    ax.tick_params(colors=theme_obj.muted_text_color, labelsize=8.5)
    ax.grid(True, color=theme_obj.grid_color, alpha=theme_obj.grid_alpha, linewidth=0.7, linestyle="-")
    ax.set_axisbelow(True)


def _safe_mpl_legend(ax, theme_obj: ChartTheme, **kwargs) -> None:
    """Render legend only when labeled artists exist, preventing Matplotlib stderr warnings."""
    handles, labels = ax.get_legend_handles_labels()
    valid = [
        (h, clean_lbl)
        for h, lbl in zip(handles, labels)
        for clean_lbl in [_clean_chart_label(lbl)]
        if clean_lbl and not clean_lbl.startswith("_")
    ]
    if not valid:
        return
    leg = ax.legend(
        [item[0] for item in valid],
        [item[1] for item in valid],
        facecolor=theme_obj.card_bg,
        edgecolor=theme_obj.border_color,
        **kwargs,
    )
    for txt in leg.get_texts():
        txt.set_color(theme_obj.text_color)


def _apply_mpl_time_ticks(ax, t0: float, t1: float, theme_obj: ChartTheme, show_labels: bool = True) -> None:
    ax.set_xlim(t0, t1)
    ticks = np.linspace(t0, t1, 6)
    ax.set_xticks(ticks)
    if show_labels:
        span = max(1.0, t1 - t0)
        ax.set_xticklabels([_format_utc_tick(float(t), span) for t in ticks], color=theme_obj.muted_text_color)
    else:
        ax.set_xticklabels([])


def _draw_mpl_bch_logo_on_header(hdr_ax, fig: "Figure") -> float:
    """Render an authentic 1:1 physical-square vector replica of assets/bch_icon.svg directly on hdr_ax."""
    from matplotlib.transforms import Affine2D

    fig_w = max(1.0, float(fig.get_figwidth()) if hasattr(fig, "get_figwidth") else 10.5)
    fig_h = max(1.0, float(fig.get_figheight()) if hasattr(fig, "get_figheight") else 6.2)
    logo_h_rel = 0.78
    logo_w_rel = logo_h_rel * (0.095 * fig_h) / (0.95 * fig_w)
    x0_rel = 0.011
    y0_rel = 0.5 * (1.0 - logo_h_rel)
    t_logo = (
        Affine2D()
        .scale(logo_w_rel / 256.0, -logo_h_rel / 256.0)
        .translate(x0_rel, y0_rel + logo_h_rel)
        + hdr_ax.transAxes
    )

    for patch in (
        FancyBboxPatch(
            (14.0, 14.0),
            228.0,
            228.0,
            boxstyle="round,pad=0.0,rounding_size=48.0",
            facecolor="#155e75",
            edgecolor="#5eead4",
            linewidth=1.1,
        ),
        FancyBboxPatch(
            (18.0, 18.0),
            126.0,
            126.0,
            boxstyle="round,pad=0.0,rounding_size=40.0",
            facecolor="#0f766e",
            edgecolor="none",
            alpha=0.58,
        ),
        FancyBboxPatch(
            (112.0, 112.0),
            126.0,
            126.0,
            boxstyle="round,pad=0.0,rounding_size=40.0",
            facecolor="#1d4ed8",
            edgecolor="none",
            alpha=0.45,
        ),
        FancyBboxPatch(
            (26.0, 26.0),
            204.0,
            88.0,
            boxstyle="round,pad=0.0,rounding_size=32.0",
            facecolor="#ffffff",
            edgecolor="none",
            alpha=0.14,
        ),
        Circle(
            (128.0, 128.0),
            88.0,
            facecolor="none",
            edgecolor="#ffffff",
            alpha=0.25,
            linewidth=1.05,
        ),
        PathPatch(
            MplPath(
                [(64.0, 78.0), (128.0, 46.0), (192.0, 78.0)],
                [MplPath.MOVETO, MplPath.CURVE3, MplPath.CURVE3],
            ),
            facecolor="none",
            edgecolor="#5eead4",
            alpha=0.82,
            linewidth=1.35,
            capstyle="round",
        ),
        Circle((64.0, 78.0), 5.8, facecolor="#ffffff", edgecolor="none"),
        Circle((128.0, 62.0), 6.2, facecolor="#5eead4", edgecolor="none"),
        Circle((192.0, 78.0), 5.8, facecolor="#ffffff", edgecolor="none"),
    ):
        patch.set_transform(t_logo)
        patch.set_clip_on(False)
        hdr_ax.add_patch(patch)

    hdr_ax.text(
        128.0,
        135.0,
        "BCH",
        transform=t_logo,
        ha="center",
        va="center",
        fontsize=8.0,
        fontweight="bold",
        color="#ffffff",
        clip_on=False,
    )
    hdr_ax.text(
        128.0,
        186.0,
        "ENV DATA",
        transform=t_logo,
        ha="center",
        va="center",
        fontsize=3.3,
        fontweight="bold",
        color="#dbeafe",
        clip_on=False,
    )
    return x0_rel + logo_w_rel


def _draw_mpl_header_and_footer(
    fig: "Figure",
    theme_obj: ChartTheme,
    title: str,
    subtitle: str,
    watermark_text: str,
    include_logo: bool,
) -> tuple[float, float]:
    hdr_ax = fig.add_axes([0.025, 0.885, 0.95, 0.095])
    hdr_ax.set_xlim(0.0, 1.0)
    hdr_ax.set_ylim(0.0, 1.0)
    hdr_ax.axis("off")

    c0, c1, c2 = theme_obj.header_gradient
    hdr_ax.add_patch(
        FancyBboxPatch(
            (0.0, 0.02),
            1.0,
            0.96,
            boxstyle="round,pad=0.0,rounding_size=0.018",
            facecolor=c1,
            edgecolor=theme_obj.border_color,
            linewidth=1.0,
        )
    )
    hdr_ax.add_patch(
        Rectangle((0.0, 0.02), 0.36, 0.96, facecolor=c0, edgecolor="none", alpha=0.55)
    )
    hdr_ax.add_patch(
        Rectangle((0.64, 0.02), 0.36, 0.96, facecolor=c2, edgecolor="none", alpha=0.45)
    )

    text_x = 0.022
    if include_logo:
        logo_right_rel = _draw_mpl_bch_logo_on_header(hdr_ax, fig)
        text_x = max(0.064, logo_right_rel + 0.012)

    fig_w = float(fig.get_figwidth()) if hasattr(fig, "get_figwidth") else 10.5
    max_title_chars = max(56, int(fig_w * 8.2))
    max_sub_chars = max(132, int(fig_w * 15.2))
    clean_title = _clean_chart_label(title)
    if len(clean_title) > max_title_chars:
        clean_title = clean_title[: max_title_chars - 1].rstrip() + "…"
    full_sub = f"BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)  |  {_clean_chart_label(subtitle)}"
    if len(full_sub) > max_sub_chars:
        full_sub = full_sub[: max_sub_chars - 1].rstrip() + "…"
    sub_fs = 7.6 if len(full_sub) <= 95 else 6.8
    hdr_ax.text(
        text_x,
        0.67,
        clean_title,
        ha="left",
        va="center",
        fontsize=10.4,
        fontweight="bold",
        color=theme_obj.header_text_color,
    )
    hdr_ax.text(
        text_x,
        0.28,
        full_sub,
        ha="left",
        va="center",
        fontsize=sub_fs,
        color="#e2e8f0",
    )

    wm_clean = _clean_chart_label(watermark_text).strip() if isinstance(watermark_text, str) else ""
    if not wm_clean:
        return 0.108, 0.845
    ftr_ax = fig.add_axes([0.025, 0.014, 0.95, 0.048])
    ftr_ax.set_xlim(0.0, 1.0)
    ftr_ax.set_ylim(0.0, 1.0)
    ftr_ax.axis("off")
    ftr_ax.add_patch(
        FancyBboxPatch(
            (0.0, 0.05),
            1.0,
            0.90,
            boxstyle="round,pad=0.0,rounding_size=0.012",
            facecolor=theme_obj.footer_bg,
            edgecolor=theme_obj.border_color,
            linewidth=0.8,
        )
    )
    ftr_ax.text(
        0.018,
        0.52,
        wm_clean,
        ha="left",
        va="center",
        fontsize=8.1,
        fontweight="bold",
        color=theme_obj.footer_text_color,
    )
    right_note = (
        "BCH GPS/GNSS Scientific Refiner (EDI) • DOI: 10.5281/zenodo.25201600"
        if include_logo
        else ""
    )
    if right_note:
        ftr_ax.text(
            0.982,
            0.52,
            right_note,
            ha="right",
            va="center",
            fontsize=7.3,
            color=theme_obj.muted_text_color,
        )
    return 0.142, 0.845


def _mpl_empty_notice(fig: "Figure", y_bot: float, y_top: float, theme_obj: ChartTheme, msg: str) -> None:
    ax = fig.add_axes([0.07, y_bot, 0.88, y_top - y_bot])
    _style_mpl_axes(ax, theme_obj)
    ax.set_xlim(0.0, 1.0)
    ax.set_ylim(0.0, 1.0)
    ax.text(0.5, 0.5, msg, ha="center", va="center", fontsize=11, color=theme_obj.muted_text_color)


def _mpl_timeseries(
    fig: "Figure",
    result: MergeResult,
    target_field: str,
    theme_obj: ChartTheme,
    y_bot: float,
    y_top: float,
) -> None:
    recs = _sorted_records(result)
    if not recs or not target_field:
        _mpl_empty_notice(fig, y_bot, y_top, theme_obj, "No numeric sensor time-series records available")
        return

    disp_field = _clean_chart_label(target_field)
    runs, dropouts = _build_gap_aware_runs(recs, lambda r: _extract_numeric_value(r, target_field))
    all_vals = [pt[1] for run in runs for pt in run]
    if not all_vals:
        _mpl_empty_notice(fig, y_bot, y_top, theme_obj, f"No finite observations for '{disp_field}'")
        return

    total_h = y_top - y_bot
    ax_main = fig.add_axes([0.075, y_bot + 0.25 * total_h, 0.885, 0.72 * total_h])
    ax_reg = fig.add_axes([0.075, y_bot + 0.04 * total_h, 0.885, 0.15 * total_h])
    _style_mpl_axes(ax_main, theme_obj)
    _style_mpl_axes(ax_reg, theme_obj)

    t0, t1 = _compute_time_bounds([float(r.timestamp) for r in recs])
    who = get_who_guideline(target_field)
    refs = [who.threshold] if who is not None else []
    ylo, yhi = _compute_unclamped_ylim(all_vals, refs)

    for d_start, d_end in dropouts:
        ax_main.axvspan(d_start, d_end, color=theme_obj.border_color, alpha=0.22, label="_nolegend_")

    xs_nan, ys_nan, singletons = _runs_to_nan_arrays(runs)
    if theme_obj.use_particle_glow:
        px: list[float] = []
        py: list[float] = []
        idx_counter = 0
        for run in runs:
            step = max(1, len(run) // 180)
            for pt_t, pt_v in run[::step]:
                for layer_k in range(1, 5):
                    frac = 0.18 * layer_k + 0.07 * math.sin(idx_counter * 1.618 + layer_k)
                    px.append(pt_t)
                    py.append(ylo + (pt_v - ylo) * max(0.02, min(0.98, frac)))
                idx_counter += 1
        if px:
            ax_main.scatter(px, py, s=5.0, color=theme_obj.primary_color, alpha=0.26, linewidths=0)

    line_color = "#f8fafc" if theme_obj.use_particle_glow else theme_obj.primary_color
    ax_main.plot(xs_nan, ys_nan, color=line_color, linewidth=1.55, label=disp_field)
    if singletons:
        sx = [p[0] for p in singletons]
        sy = [p[1] for p in singletons]
        ax_main.scatter(sx, sy, s=26.0, color=line_color, zorder=5, label="_nolegend_")

    roll_runs = _compute_rolling_runs(runs)
    if roll_runs:
        rxs, rys, _ = _runs_to_nan_arrays(roll_runs)
        ax_main.plot(
            rxs,
            rys,
            color=theme_obj.rolling_mean_color,
            linewidth=1.35,
            linestyle="--",
            label="Gap-Aware Rolling Mean",
        )

    if who is not None:
        ax_main.axhline(
            who.threshold,
            color=theme_obj.who_guideline_color,
            linewidth=1.3,
            linestyle="-.",
            label=who.display_label,
        )
        ax_main.text(
            t0 + 0.015 * (t1 - t0),
            who.threshold + 0.018 * (yhi - ylo),
            who.display_label,
            fontsize=8.0,
            fontweight="bold",
            color=theme_obj.who_guideline_color,
        )

    peak_t, peak_v = max((pt for run in runs for pt in run), key=lambda p: p[1])
    ax_main.scatter([peak_t], [peak_v], s=34.0, color=theme_obj.secondary_color, zorder=6)
    ha_align = "right" if peak_t > 0.72 * t1 + 0.28 * t0 else "left"
    dx_off = -0.012 * (t1 - t0) if ha_align == "right" else 0.012 * (t1 - t0)
    ax_main.text(
        peak_t + dx_off,
        peak_v + 0.015 * (yhi - ylo),
        f"Peak: {_fmt_num(peak_v)}",
        ha=ha_align,
        va="bottom",
        fontsize=8.2,
        fontweight="bold",
        color=theme_obj.text_color,
    )

    ax_main.set_ylim(ylo, yhi)
    ax_main.set_ylabel(disp_field, color=theme_obj.text_color, fontsize=9.0)
    _apply_mpl_time_ticks(ax_main, t0, t1, theme_obj, show_labels=False)
    _safe_mpl_legend(ax_main, theme_obj, loc="upper right", fontsize=7.8)

    seen_regimes: set[str] = set()
    for reg_key, reg_col in theme_obj.regime_colors.items():
        reg_ts = [float(r.timestamp) for r in recs if r.regime == reg_key]
        if reg_ts:
            seen_regimes.add(reg_key)
            ax_reg.scatter(
                reg_ts,
                [0.5] * len(reg_ts),
                s=16.0,
                marker="|",
                color=reg_col,
                label=reg_key.replace("_", " "),
            )
    ax_reg.set_ylim(0.0, 1.0)
    ax_reg.set_yticks([0.5])
    ax_reg.set_yticklabels(["Regime"], color=theme_obj.muted_text_color, fontsize=8.0)
    _apply_mpl_time_ticks(ax_reg, t0, t1, theme_obj, show_labels=True)
    ax_reg.set_xlabel("UTC Time", color=theme_obj.text_color, fontsize=8.8)
    if seen_regimes:
        _safe_mpl_legend(
            ax_reg,
            theme_obj,
            loc="upper center",
            ncol=min(5, len(seen_regimes)),
            fontsize=7.2,
        )


def _mpl_uncertainty_gaps(
    fig: "Figure",
    result: MergeResult,
    theme_obj: ChartTheme,
    y_bot: float,
    y_top: float,
) -> None:
    recs = _sorted_records(result)
    if not recs:
        _mpl_empty_notice(fig, y_bot, y_top, theme_obj, "No trajectory records available for uncertainty profile")
        return

    total_h = y_top - y_bot
    ax_top = fig.add_axes([0.075, y_bot + 0.46 * total_h, 0.84, 0.50 * total_h])
    ax_bot = fig.add_axes([0.075, y_bot + 0.05 * total_h, 0.84, 0.34 * total_h])
    _style_mpl_axes(ax_top, theme_obj)
    _style_mpl_axes(ax_bot, theme_obj)

    t0, t1 = _compute_time_bounds([float(r.timestamp) for r in recs])
    r95_runs, _ = _build_gap_aware_runs(recs, lambda r: r.uncertainty_radius_95_m)
    gap_runs, _ = _build_gap_aware_runs(recs, lambda r: r.gap_seconds)

    r95_vals = [pt[1] for run in r95_runs for pt in run]
    ylo, yhi = _compute_unclamped_ylim(r95_vals or [10.0])
    if r95_runs:
        xs_r, ys_r, sing_r = _runs_to_nan_arrays(r95_runs)
        ax_top.plot(xs_r, ys_r, color=theme_obj.primary_color, linewidth=1.6, label="95% Error Radius R95 (m)")
        for run in r95_runs:
            if len(run) >= 2:
                rx = [p[0] for p in run]
                ry = [p[1] for p in run]
                ax_top.fill_between(rx, 0.0, ry, color=theme_obj.primary_color, alpha=0.18)
        if sing_r:
            ax_top.scatter([p[0] for p in sing_r], [p[1] for p in sing_r], s=22.0, color=theme_obj.primary_color)

    ax_top.set_ylim(ylo, yhi)
    ax_top.set_ylabel("R95 Uncertainty (m)", color=theme_obj.text_color, fontsize=8.8)
    _apply_mpl_time_ticks(ax_top, t0, t1, theme_obj, show_labels=False)

    if gap_runs:
        ax_twin = ax_top.twinx()
        ax_twin.spines["right"].set_color(theme_obj.secondary_color)
        ax_twin.tick_params(axis="y", colors=theme_obj.secondary_color, labelsize=8.0)
        gxs, gys, gsing = _runs_to_nan_arrays(gap_runs)
        ax_twin.plot(gxs, gys, color=theme_obj.secondary_color, linewidth=1.2, linestyle="--", label="GNSS Gap dt (s)")
        if gsing:
            ax_twin.scatter([p[0] for p in gsing], [p[1] for p in gsing], s=18.0, color=theme_obj.secondary_color)
        g_vals = [pt[1] for run in gap_runs for pt in run]
        glo, ghi = _compute_unclamped_ylim(g_vals)
        ax_twin.set_ylim(glo, ghi)
        ax_twin.set_ylabel("GNSS Gap dt (s)", color=theme_obj.secondary_color, fontsize=8.5)

    unres_ts = [float(r.timestamp) for r in recs if r.regime == "unresolved_gap"]
    if unres_ts:
        ax_top.scatter(
            unres_ts,
            [ylo + 0.04 * (yhi - ylo)] * len(unres_ts),
            s=10.0,
            marker="s",
            color=theme_obj.regime_colors["unresolved_gap"],
            label=f"Unresolved Gap (n={len(unres_ts)})",
        )
    _safe_mpl_legend(ax_top, theme_obj, loc="upper right", fontsize=7.6)

    conf_runs, _ = _build_gap_aware_runs(
        recs,
        lambda r: float(r.confidence_score),
        max_gap_s=MAX_SENSOR_CONTINUITY_GAP_S,
    )
    cxs, cys, csing = _runs_to_nan_arrays(conf_runs)
    ax_bot.plot(cxs, cys, color=theme_obj.rolling_mean_color, linewidth=1.4, label="Confidence Score (0-100)")
    if csing:
        ax_bot.scatter([p[0] for p in csing], [p[1] for p in csing], s=22.0, color=theme_obj.rolling_mean_color)
    ax_bot.axhline(80.0, color=theme_obj.muted_text_color, linewidth=0.9, linestyle=":")
    ax_bot.axhline(50.0, color=theme_obj.muted_text_color, linewidth=0.9, linestyle=":")
    ax_bot.set_ylim(-2.0, 105.0)
    ax_bot.set_ylabel("Confidence (%)", color=theme_obj.text_color, fontsize=8.8)
    _apply_mpl_time_ticks(ax_bot, t0, t1, theme_obj, show_labels=True)
    ax_bot.set_xlabel("UTC Time", color=theme_obj.text_color, fontsize=8.8)


def _mpl_kinematics(
    fig: "Figure",
    result: MergeResult,
    theme_obj: ChartTheme,
    y_bot: float,
    y_top: float,
) -> None:
    recs = _sorted_records(result)
    spikes = _extract_outlier_spikes(result)
    if not recs and not spikes:
        _mpl_empty_notice(fig, y_bot, y_top, theme_obj, "No kinematic trajectory records available")
        return

    ax = fig.add_axes([0.080, y_bot + 0.10 * (y_top - y_bot), 0.825, 0.85 * (y_top - y_bot)])
    _style_mpl_axes(ax, theme_obj)

    all_ts = [float(r.timestamp) for r in recs] + [s[0] for s in spikes]
    t0, t1 = _compute_time_bounds(all_ts)
    span_t = max(1.0, t1 - t0)
    spd_runs, _ = _build_gap_aware_runs(recs, lambda r: r.speed_mps)
    clean_spd_vals = [pt[1] for run in spd_runs for pt in run if math.isfinite(pt[1]) and pt[1] >= 0.0]
    max_clean = max(clean_spd_vals) if clean_spd_vals else 6.0
    if max_clean <= 30.0:
        yhi = max(23.5, min(38.0, max_clean * 1.24))
    else:
        yhi = min(65.0, max_clean * 1.15)
    ylo = 0.0

    is_dark = QColor(theme_obj.plot_bg).lightness() < 128
    band_alpha = 0.22 if is_dark else 0.16
    pill_bg = "#0f172a" if is_dark else "#ffffff"
    bands = [
        (0.0, 2.2, "#10b981", "1 · Walk / Stay (<=2.2 m/s)"),
        (2.2, 8.0, "#f59e0b", "2 · Cycling (2.2–8.0 m/s)"),
        (8.0, 18.0, "#3b82f6", "3 · Urban Driving (8–18 m/s)"),
        (18.0, yhi, "#a855f7", "4 · Rail / Rapid Transit (>18 m/s)"),
    ]
    pill_specs: list[tuple[float, str, str]] = []
    min_pill_sep = max(1.0, 0.068 * yhi)
    last_pill_y = -1e9
    for b_lo, b_hi, b_col, b_lbl in bands:
        if b_lo >= yhi:
            continue
        top_b = min(b_hi, yhi)
        ax.axhspan(b_lo, top_b, color=b_col, alpha=band_alpha, zorder=1, label=b_lbl)
        if b_lo > 0.0:
            ax.axhline(
                b_lo,
                color=b_col,
                linestyle=(0, (4.0, 2.5)),
                linewidth=0.95,
                alpha=0.78,
                zorder=2,
            )
        raw_mid = 0.5 * (b_lo + min(top_b, yhi * 0.76)) if b_lo >= 18.0 else 0.5 * (b_lo + top_b)
        pill_y = max(yhi * 0.035, raw_mid, last_pill_y + min_pill_sep)
        pill_y = min(pill_y, yhi * 0.76)
        last_pill_y = pill_y
        pill_specs.append((pill_y, b_col, b_lbl))

    for pill_y, b_col, b_lbl in pill_specs:
        ax.text(
            t0 + 0.988 * span_t,
            pill_y,
            b_lbl,
            ha="right",
            va="center",
            fontsize=7.1,
            fontweight="bold",
            color=b_col if not is_dark else "#f8fafc",
            bbox={
                "boxstyle": "round,pad=0.20",
                "facecolor": pill_bg,
                "edgecolor": b_col,
                "linewidth": 0.85,
                "alpha": 0.94,
            },
            zorder=9,
        )

    if spd_runs:
        sxs, sys_v, ssing = _runs_to_nan_arrays(spd_runs)
        line_col = "#38bdf8" if is_dark else theme_obj.primary_color
        ax.plot(
            sxs,
            np.clip(sys_v, ylo, yhi * 0.985),
            color=line_col,
            linewidth=1.8,
            zorder=5,
            label="Reconstructed Speed (m/s)",
        )
        if ssing:
            ax.scatter(
                [p[0] for p in ssing],
                [min(yhi * 0.985, p[1]) for p in ssing],
                s=26.0,
                color=line_col,
                zorder=5,
            )

    if spikes:
        in_spikes = [(st, sv) for st, sv in spikes if sv <= yhi * 0.94]
        hi_spikes = [(st, sv) for st, sv in spikes if sv > yhi * 0.94]
        if in_spikes:
            ax.scatter(
                [s[0] for s in in_spikes],
                [s[1] for s in in_spikes],
                s=40.0,
                marker="x",
                color=theme_obj.outlier_spike_color,
                linewidths=1.6,
                zorder=6,
                label=f"Multipath Outliers (n={len(spikes)})",
            )
        if hi_spikes:
            ceil_y = yhi * 0.95
            ax.scatter(
                [s[0] for s in hi_spikes],
                [ceil_y for _ in hi_spikes],
                s=46.0,
                marker="^",
                color=theme_obj.outlier_spike_color,
                edgecolors="#ffffff",
                linewidths=0.7,
                zorder=7,
                label=None if in_spikes else f"Clamped Spikes >{yhi:.0f} m/s (n={len(spikes)})",
            )
            max_st, max_sv = max(hi_spikes, key=lambda item: item[1])
            in_legend_zone = (max_st - t0) > 0.45 * span_t
            ha_sp = "right" if in_legend_zone else "left"
            dx_sp = -0.014 * span_t if in_legend_zone else 0.012 * span_t
            y_sp = yhi * 0.78 if in_legend_zone else yhi * 0.90
            ax.text(
                max_st + dx_sp,
                y_sp,
                f"Spike {max_sv:.1f} m/s (peeled)",
                ha=ha_sp,
                va="top",
                fontsize=7.2,
                fontweight="bold",
                color=theme_obj.outlier_spike_color,
                bbox={
                    "boxstyle": "round,pad=0.16",
                    "facecolor": pill_bg,
                    "edgecolor": theme_obj.outlier_spike_color,
                    "linewidth": 0.7,
                    "alpha": 0.90,
                },
                zorder=7,
            )

    ax.set_ylim(ylo, yhi)
    ax.set_ylabel("Speed (m/s)", color=theme_obj.text_color, fontsize=9.0)
    _apply_mpl_time_ticks(ax, t0, t1, theme_obj, show_labels=True)
    ax.set_xlabel("UTC Time", color=theme_obj.text_color, fontsize=8.8)

    ax_kmh = ax.twinx()
    ax_kmh.spines["right"].set_color(theme_obj.spine_color)
    ax_kmh.tick_params(axis="y", colors=theme_obj.muted_text_color, labelsize=8.2)
    ax_kmh.set_ylim(ylo * 3.6, yhi * 3.6)
    ax_kmh.set_ylabel("Speed (km/h)", color=theme_obj.muted_text_color, fontsize=8.8)

    _safe_mpl_legend(ax, theme_obj, loc="upper right", ncol=2, fontsize=7.2)


def _mpl_regime_distribution(
    fig: "Figure",
    result: MergeResult,
    target_field: str,
    theme_obj: ChartTheme,
    y_bot: float,
    y_top: float,
) -> None:
    recs = _sorted_records(result)
    if not recs:
        _mpl_empty_notice(fig, y_bot, y_top, theme_obj, "No trajectory records available for regime breakdown")
        return

    total_h = y_top - y_bot
    ax_left = fig.add_axes([0.075, y_bot + 0.14 * total_h, 0.50, 0.82 * total_h])
    ax_right = fig.add_axes([0.655, y_bot + 0.14 * total_h, 0.305, 0.82 * total_h])
    _style_mpl_axes(ax_left, theme_obj)
    _style_mpl_axes(ax_right, theme_obj)

    groups = _build_violin_groups(recs, target_field, theme_obj) if target_field else []
    if groups:
        all_v = np.concatenate([g.values for g in groups])
        who = get_who_guideline(target_field)
        ylo, yhi = _compute_unclamped_ylim(all_v.tolist(), [who.threshold] if who else ())
        for idx, grp in enumerate(groups):
            x_c = float(idx)
            half_w = 0.36 * grp.density
            ax_left.fill_betweenx(
                grp.grid_y,
                x_c - half_w,
                x_c + half_w,
                color=grp.color,
                alpha=0.35,
                edgecolor=grp.color,
                linewidth=1.1,
            )
            ax_left.plot([x_c, x_c], [grp.p05, grp.p95], color=theme_obj.text_color, linewidth=1.1)
            box_h = max((yhi - ylo) * 0.008, grp.p75 - grp.p25)
            ax_left.add_patch(
                Rectangle(
                    (x_c - 0.10, grp.p25),
                    0.20,
                    box_h,
                    facecolor=grp.color,
                    edgecolor=theme_obj.text_color,
                    alpha=0.82,
                    linewidth=1.0,
                    zorder=4,
                )
            )
            ax_left.plot([x_c - 0.14, x_c + 0.14], [grp.p50, grp.p50], color="#ffffff", linewidth=1.8, zorder=5)
        if who is not None:
            ax_left.axhline(who.threshold, color=theme_obj.who_guideline_color, linestyle="-.", linewidth=1.2)
        ax_left.set_xlim(-0.6, len(groups) - 0.4)
        ax_left.set_ylim(ylo, yhi)
        ax_left.set_xticks(range(len(groups)))
        ax_left.set_xticklabels([_clean_chart_label(g.label) for g in groups], rotation=15, ha="right", fontsize=7.8)
        ax_left.set_ylabel(_clean_chart_label(target_field), color=theme_obj.text_color, fontsize=8.8)
        ax_left.set_title("Violin / IQR Exposure by Regime", color=theme_obj.text_color, fontsize=9.5)
    else:
        ax_left.text(
            0.5,
            0.5,
            "No numeric pollutant values for violin distribution",
            ha="center",
            va="center",
            color=theme_obj.muted_text_color,
        )

    reg_keys = ["exact_match", "dwell_hold", "transit_interpolated", "boundary_hold", "unresolved_gap"]
    labels_r: list[str] = []
    counts_r: list[int] = []
    confs_r: list[float] = []
    colors_r: list[str] = []
    for rk in reg_keys:
        sub = [r for r in recs if r.regime == rk]
        if sub:
            labels_r.append(rk.replace("_", " "))
            counts_r.append(len(sub))
            confs_r.append(float(np.mean([r.confidence_score for r in sub])))
            colors_r.append(theme_obj.regime_colors.get(rk, theme_obj.primary_color))

    if labels_r:
        y_pos = np.arange(len(labels_r))
        max_c = max(1, max(counts_r))
        ax_right.barh(y_pos, counts_r, height=0.55, color=colors_r, alpha=0.85)
        for idx, (cnt, c_mean) in enumerate(zip(counts_r, confs_r)):
            ax_right.text(
                cnt + 0.02 * max_c,
                float(idx),
                f"{cnt} ({c_mean:.0f}%)",
                va="center",
                fontsize=7.6,
                color=theme_obj.text_color,
            )
        ax_right.set_yticks(y_pos)
        ax_right.set_yticklabels(labels_r, fontsize=7.8, color=theme_obj.muted_text_color)
        ax_right.set_xlim(0.0, max_c * 1.38)
        ax_right.set_xlabel("Record Count (Mean Confidence %)", color=theme_obj.text_color, fontsize=8.2)
        ax_right.set_title("Regime Count & Confidence", color=theme_obj.text_color, fontsize=9.5)


def _mpl_cv_benchmark(
    fig: "Figure",
    result: MergeResult,
    cv_report: Optional[ValidationReport],
    theme_obj: ChartTheme,
    y_bot: float,
    y_top: float,
) -> None:
    has_cv = cv_report is not None and bool(cv_report.metrics or cv_report.per_point_errors)
    if not has_cv:
        q95_map = result.diagnostics.conformal_q95_by_mode or {}
        finite_q95 = [
            (_clean_chart_label(m), fv)
            for m, v in q95_map.items()
            for fv in [_finite_opt(v)]
            if fv is not None and fv >= 0.0
        ]
        if finite_q95:
            ax = fig.add_axes([0.10, y_bot + 0.12 * (y_top - y_bot), 0.82, 0.80 * (y_top - y_bot)])
            _style_mpl_axes(ax, theme_obj)
            modes = [item[0] for item in finite_q95]
            vals = [item[1] for item in finite_q95]
            ax.bar(range(len(modes)), vals, color=theme_obj.primary_color, width=0.45)
            ax.set_ylim(0.0, max(1.0, max(vals) * 1.15))
            ax.set_xticks(range(len(modes)))
            ax.set_xticklabels(modes, color=theme_obj.muted_text_color)
            ax.set_ylabel("Conformal q95 Multiplier", color=theme_obj.text_color)
            ax.set_title(
                "Conformal Calibration Factors (Pass cv_report for Holdout Error CDF)",
                color=theme_obj.text_color,
                fontsize=9.5,
            )
            return
        _mpl_empty_notice(
            fig,
            y_bot,
            y_top,
            theme_obj,
            "Cross-validation benchmark not provided (run CrossValidator.evaluate)",
        )
        return

    assert_cv = cv_report  # non-None verified above
    if assert_cv is None:
        return
    modes_seen: list[str] = []
    for m in assert_cv.metrics:
        if m.holdout_mode not in modes_seen:
            modes_seen.append(m.holdout_mode)

    total_h = y_top - y_bot
    if len(modes_seen) >= 2:
        ax_cdf = fig.add_axes([0.065, y_bot + 0.15 * total_h, 0.27, 0.78 * total_h])
        ax_bar = fig.add_axes([0.39, y_bot + 0.15 * total_h, 0.27, 0.78 * total_h])
        ax_hor = fig.add_axes([0.715, y_bot + 0.15 * total_h, 0.255, 0.78 * total_h])
        axes_all = [ax_cdf, ax_bar, ax_hor]
    else:
        ax_cdf = fig.add_axes([0.075, y_bot + 0.15 * total_h, 0.41, 0.78 * total_h])
        ax_bar = fig.add_axes([0.555, y_bot + 0.15 * total_h, 0.405, 0.78 * total_h])
        ax_hor = None
        axes_all = [ax_cdf, ax_bar]

    for ax_item in axes_all:
        _style_mpl_axes(ax_item, theme_obj)

    palette = theme_obj.series_palette
    dash_cycle = ["-", "--", "-.", ":"]
    cdf_plotted = False
    max_cdf_x = 10.0
    for idx, (method, errs) in enumerate(assert_cv.per_point_errors.items()):
        clean_e = np.sort(
            np.asarray([fe for e in errs for fe in [_finite_opt(e)] if fe is not None and fe >= 0.0], dtype=np.float64)
        )
        if clean_e.size == 0:
            continue
        max_cdf_x = max(max_cdf_x, float(clean_e[-1]))
        cdf_y = np.arange(1, clean_e.size + 1, dtype=np.float64) * (100.0 / clean_e.size)
        ls = dash_cycle[idx % len(dash_cycle)] if theme_obj.monochrome_dashes else "-"
        ax_cdf.plot(
            clean_e,
            cdf_y,
            color=palette[idx % len(palette)],
            linestyle=ls,
            linewidth=1.6,
            label=_clean_chart_label(method),
        )
        cdf_plotted = True

    if not cdf_plotted and assert_cv.metrics:
        for idx, met in enumerate(assert_cv.metrics[:6]):
            med_v = _finite_nonneg(met.median_error_m)
            p90_v = max(med_v, _finite_nonneg(met.p90_error_m))
            max_v = max(p90_v, _finite_nonneg(met.max_error_m))
            max_cdf_x = max(max_cdf_x, max_v)
            xs_m = [0.0, med_v, p90_v, max_v]
            ys_m = [0.0, 50.0, 90.0, 100.0]
            ax_cdf.plot(
                xs_m,
                ys_m,
                color=palette[idx % len(palette)],
                linewidth=1.5,
                label=_clean_chart_label(met.method),
            )

    ax_cdf.axhline(50.0, color=theme_obj.muted_text_color, linestyle=":", linewidth=0.9)
    ax_cdf.axhline(90.0, color=theme_obj.muted_text_color, linestyle=":", linewidth=0.9)
    ax_cdf.set_xlim(0.0, max(1.0, max_cdf_x * 1.05))
    ax_cdf.set_ylim(0.0, 102.0)
    ax_cdf.set_xlabel("Spatial Error (m)", color=theme_obj.text_color, fontsize=8.4)
    ax_cdf.set_ylabel("Empirical CDF (%)", color=theme_obj.text_color, fontsize=8.4)
    ax_cdf.set_title("Empirical Holdout Error CDF", color=theme_obj.text_color, fontsize=9.2)
    _safe_mpl_legend(ax_cdf, theme_obj, loc="lower right", fontsize=7.0)

    primary_mode = "loocv" if "loocv" in modes_seen else (modes_seen[0] if modes_seen else "")
    prim_metrics = [m for m in assert_cv.metrics if m.holdout_mode == primary_mode] or list(assert_cv.metrics)
    if prim_metrics:
        x_idx = np.arange(len(prim_metrics), dtype=np.float64)
        bw = 0.19
        stat_defs = [
            ("Median", [_finite_nonneg(m.median_error_m) for m in prim_metrics], palette[0]),
            ("Mean", [_finite_nonneg(m.mean_error_m) for m in prim_metrics], palette[1 % len(palette)]),
            ("P90", [_finite_nonneg(m.p90_error_m) for m in prim_metrics], palette[2 % len(palette)]),
            ("RMSE", [_finite_nonneg(m.rmse_m) for m in prim_metrics], palette[3 % len(palette)]),
        ]
        for s_i, (s_label, s_vals, s_col) in enumerate(stat_defs):
            ax_bar.bar(x_idx + (s_i - 1.5) * bw, s_vals, width=bw, color=s_col, label=s_label)
        max_bar_v = max([10.0] + [v for _, s_vals, _ in stat_defs for v in s_vals])
        ax_bar.set_ylim(0.0, max_bar_v * 1.15)
        ax_bar.set_xticks(x_idx)
        ax_bar.set_xticklabels(
            [_clean_chart_label(m.method) for m in prim_metrics], rotation=18, ha="right", fontsize=7.2
        )
        ax_bar.set_ylabel("Error (m)", color=theme_obj.text_color, fontsize=8.4)
        clean_pm = _clean_chart_label(primary_mode) or "holdout"
        ax_bar.set_title(f"Error Metrics ({clean_pm})", color=theme_obj.text_color, fontsize=9.2)
        _safe_mpl_legend(ax_bar, theme_obj, loc="upper left", fontsize=7.0)

    if ax_hor is not None and modes_seen:
        methods_distinct: list[str] = []
        for m in assert_cv.metrics:
            if m.method not in methods_distinct:
                methods_distinct.append(m.method)
        hx = np.arange(len(modes_seen), dtype=np.float64)
        finite_hor_vals: list[float] = []
        for m_idx, m_name in enumerate(methods_distinct[:6]):
            ys_h: list[float] = []
            for h_mode in modes_seen:
                raw_found = next(
                    (m.median_error_m for m in assert_cv.metrics if m.method == m_name and m.holdout_mode == h_mode),
                    None,
                )
                fv = _finite_opt(raw_found)
                if fv is not None and fv >= 0.0:
                    ys_h.append(fv)
                    finite_hor_vals.append(fv)
                else:
                    ys_h.append(math.nan)
            ls = dash_cycle[m_idx % len(dash_cycle)] if theme_obj.monochrome_dashes else "-"
            ax_hor.plot(
                hx,
                ys_h,
                marker="o",
                markersize=4.5,
                color=palette[m_idx % len(palette)],
                linestyle=ls,
                linewidth=1.5,
                label=_clean_chart_label(m_name),
            )
        ax_hor.set_ylim(0.0, max(10.0, (max(finite_hor_vals) if finite_hor_vals else 10.0) * 1.15))
        ax_hor.set_xticks(hx)
        ax_hor.set_xticklabels(
            [_clean_chart_label(hm) for hm in modes_seen], rotation=15, ha="right", fontsize=7.5
        )
        ax_hor.set_ylabel("Median Error (m)", color=theme_obj.text_color, fontsize=8.4)
        ax_hor.set_title("Holdout Horizon Scaling", color=theme_obj.text_color, fontsize=9.2)


def _mpl_multi_pollutant(
    fig: "Figure",
    result: MergeResult,
    theme_obj: ChartTheme,
    y_bot: float,
    y_top: float,
) -> None:
    recs = _sorted_records(result)
    fields = _select_multipollutant_fields(result)
    if not recs or not fields:
        _mpl_empty_notice(fig, y_bot, y_top, theme_obj, "No numeric pollutant channels available")
        return

    total_h = y_top - y_bot
    b_bot = y_bot + 0.10 * total_h
    b_h = 0.36 * total_h
    ax_top = fig.add_axes([0.075, y_bot + 0.55 * total_h, 0.885, 0.41 * total_h])
    ax_corr = fig.add_axes([0.075, b_bot, 0.340, b_h])
    ax_who = fig.add_axes([0.585, b_bot, 0.375, b_h])
    _style_mpl_axes(ax_top, theme_obj)
    _style_mpl_axes(ax_who, theme_obj)

    t0, t1 = _compute_time_bounds([float(r.timestamp) for r in recs])
    palette = theme_obj.series_palette
    dash_cycle = ["-", "--", "-.", ":"]
    plotted_scaled_vals: list[float] = []
    for idx, col in enumerate(fields):
        runs, _ = _build_gap_aware_runs(recs, lambda r, c=col: _extract_numeric_value(r, c))
        vals = [pt[1] for run in runs for pt in run]
        if not vals:
            continue
        scale = _normalize_channel_scale(vals)
        scaled_runs = _scale_channel_runs(runs, scale)
        plotted_scaled_vals.extend(pt_v for run in scaled_runs for _, pt_v in run)
        xs_n, ys_n, sing_n = _runs_to_nan_arrays(scaled_runs)
        ls = dash_cycle[idx % len(dash_cycle)] if theme_obj.monochrome_dashes else "-"
        col_hex = palette[idx % len(palette)]
        ax_top.plot(xs_n, ys_n, color=col_hex, linestyle=ls, linewidth=1.35, label=_clean_chart_label(col))
        if sing_n:
            ax_top.scatter([p[0] for p in sing_n], [p[1] for p in sing_n], s=18.0, color=col_hex)

    y_lo, y_hi = _compute_normalized_timeline_ylim(plotted_scaled_vals)
    if y_lo < 0.0:
        ax_top.axhline(0.0, color=theme_obj.spine_color, linestyle="-", linewidth=0.95, alpha=0.8)
    if y_hi >= 1.0:
        ax_top.axhline(1.0, color=theme_obj.muted_text_color, linestyle=":", linewidth=0.9)
    if y_lo <= -1.0:
        ax_top.axhline(-1.0, color=theme_obj.muted_text_color, linestyle=":", linewidth=0.9)
    ax_top.set_ylim(y_lo, y_hi)
    y_lbl = "Normalized (x / |P95|)" if y_lo < 0.0 else "Normalized (x / P95)"
    ax_top.set_ylabel(y_lbl, color=theme_obj.text_color, fontsize=8.4)
    _apply_mpl_time_ticks(ax_top, t0, t1, theme_obj, show_labels=True)
    _safe_mpl_legend(
        ax_top,
        theme_obj,
        loc="upper right",
        ncol=min(4, len(fields)),
        fontsize=7.0,
    )

    corr = _compute_correlation_matrix(recs, fields)
    n_f = len(fields)
    ax_corr.set_facecolor(theme_obj.plot_bg)
    ax_corr.set_xlim(0.0, float(n_f))
    ax_corr.set_ylim(0.0, float(n_f))
    short_names = [_clean_chart_label(c)[:12] for c in fields]
    for r_i in range(n_f):
        for c_j in range(n_f):
            val_r = float(corr[r_i, c_j])
            y_cell = float(n_f - 1 - r_i)
            pos_col = theme_obj.primary_color
            neg_col = theme_obj.who_guideline_color
            cell_col = pos_col if val_r >= 0.0 else neg_col
            cell_alpha = 0.15 + 0.65 * abs(val_r)
            ax_corr.add_patch(
                Rectangle(
                    (float(c_j), y_cell),
                    1.0,
                    1.0,
                    facecolor=cell_col,
                    alpha=cell_alpha,
                    edgecolor=theme_obj.border_color,
                    linewidth=0.6,
                )
            )
            ax_corr.text(
                float(c_j) + 0.5,
                y_cell + 0.5,
                f"{val_r:.2f}",
                ha="center",
                va="center",
                fontsize=7.2 if n_f <= 6 else 6.2,
                color=theme_obj.text_color,
            )
    ax_corr.set_xticks(np.arange(n_f) + 0.5)
    ax_corr.set_xticklabels(short_names, rotation=25, ha="right", fontsize=7.0, color=theme_obj.muted_text_color)
    ax_corr.set_yticks(np.arange(n_f) + 0.5)
    ax_corr.set_yticklabels(list(reversed(short_names)), fontsize=7.0, color=theme_obj.muted_text_color)
    ax_corr.set_title("Pairwise Pearson r", color=theme_obj.text_color, fontsize=8.8)

    bar_labels: list[str] = []
    bar_vals: list[float] = []
    bar_cols: list[str] = []
    for col in fields:
        vals = [v for r in recs for v in [_extract_numeric_value(r, col)] if v is not None]
        if not vals:
            continue
        clean_col_10 = _clean_chart_label(col)[:10]
        who = get_who_guideline(col)
        if who is not None:
            exc_pct = 100.0 * sum(1 for v in vals if v > who.threshold) / len(vals)
            bar_labels.append(f"{clean_col_10} >24hRef")
            bar_vals.append(max(0.0, exc_pct))
            bar_cols.append(theme_obj.who_guideline_color)
        else:
            abs_vals = np.abs(np.asarray(vals, dtype=np.float64))
            peak_abs = float(np.max(abs_vals))
            if peak_abs > 0.0:
                mean_norm = max(1e-12, float(np.mean(abs_vals / peak_abs)))
                amp_mult = 1.0 / mean_norm
            else:
                amp_mult = 0.0
            ratio = max(0.0, min(100.0, amp_mult * 10.0))
            bar_labels.append(f"{clean_col_10} Pk/Mn")
            bar_vals.append(ratio)
            bar_cols.append(theme_obj.secondary_color)

    if bar_labels:
        yp = np.arange(len(bar_labels))
        ax_who.barh(yp, bar_vals, height=0.58, color=bar_cols, alpha=0.85)
        max_bv = max(10.0, max(bar_vals))
        for idx, bv in enumerate(bar_vals):
            ax_who.text(
                bv + 0.02 * max_bv, float(idx), f"{bv:.1f}%", va="center", fontsize=6.8, color=theme_obj.text_color
            )
        ax_who.set_yticks(yp)
        ax_who.set_yticklabels(bar_labels, fontsize=6.6, color=theme_obj.muted_text_color)
        ax_who.set_xlim(0.0, max_bv * 1.28)
    ax_who.set_xlabel("% Obs. > WHO 24-h Ref. / Scaled Ratio", color=theme_obj.text_color, fontsize=8.0)
    ax_who.set_title("WHO 24-h Ref. & Peak Summary", color=theme_obj.text_color, fontsize=8.8)


if MATPLOTLIB_AVAILABLE:
    _MPL_AGG_STRIP_KWS: frozenset[str] = frozenset(
        {"dpi", "facecolor", "edgecolor", "orientation", "bbox_inches_restore"}
    )
    _MPL_VEC_STRIP_KWS: frozenset[str] = frozenset(
        {"dpi", "facecolor", "edgecolor", "orientation"}
    )

    class _ThreadSafeFigure(Figure):
        """Figure subclass serializing deferred draw/savefig calls under _mpl_rc_context."""

        def __init__(self, *args, edi_svg_salt: str = "edi_figure", **kwargs) -> None:
            self._edi_svg_salt: str = edi_svg_salt
            super().__init__(*args, **kwargs)

        def draw(self, renderer):
            with _mpl_rc_context(self._edi_svg_salt):
                return super().draw(renderer)

        def draw_without_rendering(self):
            with _mpl_rc_context(self._edi_svg_salt):
                return super().draw_without_rendering()

        def savefig(self, fname, *args, **kwargs):
            with _mpl_rc_context(self._edi_svg_salt):
                return super().savefig(fname, *args, **kwargs)

    class _ThreadSafeFigureCanvasAgg(FigureCanvasAgg):
        """Agg canvas serializing deferred draw/print_* calls under _mpl_rc_context."""

        def _salt(self) -> str:
            return str(getattr(self.figure, "_edi_svg_salt", "edi_canvas"))

        def draw(self):
            with _mpl_rc_context(self._salt()):
                return super().draw()

        @contextlib.contextmanager
        def _switch_canvas_and_return_print_method(self, fmt, backend=None):
            fmt_low = fmt.lower() if isinstance(fmt, str) else fmt
            eff_backend = backend
            if eff_backend is None:
                if fmt_low in {"svg", "svgz"}:
                    eff_backend = "svg"
                elif fmt_low == "pdf":
                    eff_backend = "pdf"
            with super()._switch_canvas_and_return_print_method(fmt_low, eff_backend) as meth:
                yield meth

        def print_figure(self, filename, *args, **kwargs):
            with _mpl_rc_context(self._salt()):
                return super().print_figure(filename, *args, **kwargs)

        def print_to_buffer(self):
            with _mpl_rc_context(self._salt()):
                return super().print_to_buffer()

        def print_raw(self, filename_or_obj, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_AGG_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                return super().print_raw(filename_or_obj, *args, **clean_kw)

        print_rgba = print_raw

        def print_png(self, filename_or_obj, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_AGG_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                return super().print_png(filename_or_obj, *args, **clean_kw)

        def print_jpg(self, filename_or_obj, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_AGG_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                return super().print_jpg(filename_or_obj, *args, **clean_kw)

        print_jpeg = print_jpg

        def print_tif(self, filename_or_obj, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_AGG_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                return super().print_tif(filename_or_obj, *args, **clean_kw)

        print_tiff = print_tif

        def print_webp(self, filename_or_obj, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_AGG_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                return super().print_webp(filename_or_obj, *args, **clean_kw)

        def print_svg(self, filename, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_VEC_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                orig_canvas = self.figure.canvas
                orig_dpi = self.figure.dpi
                orig_orig_dpi = getattr(self.figure, "_original_dpi", orig_dpi)
                try:
                    return FigureCanvasSVG(self.figure).print_svg(filename, *args, **clean_kw)
                finally:
                    self.figure.dpi = orig_dpi
                    self.figure._original_dpi = orig_orig_dpi
                    self.figure.canvas = orig_canvas

        def print_svgz(self, filename, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_VEC_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                orig_canvas = self.figure.canvas
                orig_dpi = self.figure.dpi
                orig_orig_dpi = getattr(self.figure, "_original_dpi", orig_dpi)
                try:
                    return FigureCanvasSVG(self.figure).print_svgz(filename, *args, **clean_kw)
                finally:
                    self.figure.dpi = orig_dpi
                    self.figure._original_dpi = orig_orig_dpi
                    self.figure.canvas = orig_canvas

        def print_pdf(self, filename, *args, **kwargs):
            clean_kw = {k: v for k, v in kwargs.items() if k not in _MPL_VEC_STRIP_KWS}
            with _mpl_rc_context(self._salt()):
                orig_canvas = self.figure.canvas
                orig_dpi = self.figure.dpi
                orig_orig_dpi = getattr(self.figure, "_original_dpi", orig_dpi)
                try:
                    return FigureCanvasPdf(self.figure).print_pdf(filename, *args, **clean_kw)
                finally:
                    self.figure.dpi = orig_dpi
                    self.figure._original_dpi = orig_orig_dpi
                    self.figure.canvas = orig_canvas


def _build_mpl_figure_impl(
    result: MergeResult,
    kind_norm: str,
    target_field: str,
    theme_obj: ChartTheme,
    cv_report: Optional[ValidationReport],
    figsize: tuple[float, float],
    dpi_int: int,
    watermark_text: str,
    include_logo: bool,
    salt: str = "edi_figure",
) -> "Figure":
    fig = _ThreadSafeFigure(
        figsize=figsize,
        dpi=dpi_int,
        facecolor=theme_obj.figure_bg,
        edi_svg_salt=salt,
    )
    _ThreadSafeFigureCanvasAgg(fig)
    title, subtitle = _chart_titles(result, kind_norm, target_field, cv_report)
    y_bot, y_top = _draw_mpl_header_and_footer(
        fig=fig,
        theme_obj=theme_obj,
        title=title,
        subtitle=subtitle,
        watermark_text=watermark_text,
        include_logo=include_logo,
    )
    if kind_norm == "cv_benchmark":
        _mpl_cv_benchmark(fig, result, cv_report, theme_obj, y_bot, y_top)
    elif kind_norm == "timeseries":
        _mpl_timeseries(fig, result, target_field, theme_obj, y_bot, y_top)
    elif kind_norm == "uncertainty_gaps":
        _mpl_uncertainty_gaps(fig, result, theme_obj, y_bot, y_top)
    elif kind_norm == "kinematics":
        _mpl_kinematics(fig, result, theme_obj, y_bot, y_top)
    elif kind_norm == "regime_distribution":
        _mpl_regime_distribution(fig, result, target_field, theme_obj, y_bot, y_top)
    else:
        _mpl_multi_pollutant(fig, result, theme_obj, y_bot, y_top)
    return fig


# ---------------------------------------------------------------------------
# Pure-QPainter Stock-QGIS Vector/Raster Renderer (Fallback Backend)
# ---------------------------------------------------------------------------


def _qcolor(hex_str: str, alpha: Optional[float] = None) -> QColor:
    col = QColor(hex_str)
    if alpha is not None:
        col.setAlphaF(max(0.0, min(1.0, float(alpha))))
    return col


def _qt_font(size_pt: float, bold: bool = False) -> QFont:
    fnt = QFont("DejaVu Sans")
    fnt.setPointSizeF(float(size_pt))
    fnt.setBold(bool(bold))
    return fnt


class _PlotBox:
    """Coordinate mapper and axis/grid primitive drawer for a logical QRectF panel."""

    def __init__(
        self,
        rect: QRectF,
        x0: float,
        x1: float,
        y0: float,
        y1: float,
    ) -> None:
        self.rect = rect
        self.x0 = x0
        self.x1 = x1 if not math.isclose(x0, x1, abs_tol=1e-9) else x0 + 1.0
        self.y0 = y0
        self.y1 = y1 if not math.isclose(y0, y1, abs_tol=1e-9) else y0 + 1.0

    def sx(self, val_x: float) -> float:
        frac = (float(val_x) - self.x0) / (self.x1 - self.x0)
        px = self.rect.left() + frac * self.rect.width()
        return max(-16384.0, min(16384.0, px)) if math.isfinite(px) else self.rect.left()

    def sy(self, val_y: float) -> float:
        frac = (float(val_y) - self.y0) / (self.y1 - self.y0)
        py = self.rect.bottom() - frac * self.rect.height()
        return max(-16384.0, min(16384.0, py)) if math.isfinite(py) else self.rect.bottom()

    def draw_frame_and_grid(
        self,
        painter: QPainter,
        theme_obj: ChartTheme,
        nx: int = 6,
        ny: int = 5,
        y_labels: bool = True,
    ) -> None:
        painter.fillRect(self.rect, _qcolor(theme_obj.plot_bg))
        grid_pen = QPen(_qcolor(theme_obj.grid_color, theme_obj.grid_alpha), 1.0, Qt.PenStyle.SolidLine)
        painter.setPen(grid_pen)
        if nx >= 2:
            for idx in range(nx):
                gx = self.rect.left() + (idx / (nx - 1)) * self.rect.width()
                painter.drawLine(QPointF(gx, self.rect.top()), QPointF(gx, self.rect.bottom()))
        if ny >= 2:
            for idx in range(ny):
                gy = self.rect.bottom() - (idx / (ny - 1)) * self.rect.height()
                painter.drawLine(QPointF(self.rect.left(), gy), QPointF(self.rect.right(), gy))

        painter.setPen(QPen(_qcolor(theme_obj.spine_color), 1.2))
        painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        painter.drawRect(self.rect)

        if y_labels and ny >= 2:
            painter.setFont(_qt_font(8.2))
            painter.setPen(_qcolor(theme_obj.muted_text_color))
            for idx in range(ny):
                frac = idx / (ny - 1)
                yv = self.y0 + frac * (self.y1 - self.y0)
                gy = self.rect.bottom() - frac * self.rect.height()
                lbl_rect = QRectF(self.rect.left() - 78.0, gy - 10.0, 72.0, 20.0)
                painter.drawText(
                    lbl_rect,
                    int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                    _fmt_num(yv),
                )

    def draw_time_xticks(self, painter: QPainter, theme_obj: ChartTheme, nx: int = 6) -> None:
        span = max(1.0, self.x1 - self.x0)
        painter.setFont(_qt_font(8.2))
        painter.setPen(_qcolor(theme_obj.muted_text_color))
        for idx in range(nx):
            frac = idx / max(1, nx - 1)
            tv = self.x0 + frac * (self.x1 - self.x0)
            gx = self.rect.left() + frac * self.rect.width()
            lbl_r = QRectF(gx - 58.0, self.rect.bottom() + 5.0, 116.0, 20.0)
            painter.drawText(
                lbl_r, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop), _format_utc_tick(tv, span)
            )

    def draw_ylabel(self, painter: QPainter, text: str, color_hex: str, offset_x: float = -84.0) -> None:
        painter.save()
        painter.setFont(_qt_font(8.8, bold=True))
        painter.setPen(_qcolor(color_hex))
        painter.translate(self.rect.left() + offset_x, self.rect.center().y())
        painter.rotate(-90.0)
        painter.drawText(
            QRectF(-self.rect.height() * 0.5, -14.0, self.rect.height(), 24.0),
            int(Qt.AlignmentFlag.AlignCenter),
            _clean_chart_label(text)[:42],
        )
        painter.restore()

    def draw_runs(
        self,
        painter: QPainter,
        runs: Sequence[Sequence[tuple[float, float]]],
        color_hex: str,
        width: float = 2.0,
        pen_style: Qt.PenStyle = Qt.PenStyle.SolidLine,
        draw_singletons: bool = True,
    ) -> None:
        painter.save()
        painter.setClipRect(self.rect)
        pen = QPen(_qcolor(color_hex), width, pen_style, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        for run in runs:
            if len(run) >= 2:
                path = QPainterPath()
                path.moveTo(self.sx(run[0][0]), self.sy(run[0][1]))
                for pt_t, pt_v in run[1:]:
                    path.lineTo(self.sx(pt_t), self.sy(pt_v))
                painter.drawPath(path)
            elif len(run) == 1 and draw_singletons:
                painter.setBrush(QBrush(_qcolor(color_hex)))
                painter.drawEllipse(QPointF(self.sx(run[0][0]), self.sy(run[0][1])), 3.6, 3.6)
                painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        painter.restore()


def _qt_draw_bch_logo(painter: QPainter, logo_rect: QRectF) -> None:
    svg_path = Path(__file__).resolve().parent.parent / "assets" / "bch_icon.svg"
    if svg_path.is_file():
        renderer = QSvgRenderer(str(svg_path))
        if renderer.isValid():
            renderer.render(painter, logo_rect)
            return
    painter.save()
    painter.setPen(QPen(_qcolor("#5eead4"), 1.5))
    painter.setBrush(QBrush(_qcolor("#0f766e")))
    painter.drawRoundedRect(logo_rect, 10.0, 10.0)
    painter.setFont(_qt_font(10.0, bold=True))
    painter.setPen(_qcolor("#ffffff"))
    painter.drawText(logo_rect, int(Qt.AlignmentFlag.AlignCenter), "BCH")
    painter.restore()


def _qt_header_and_footer(
    painter: QPainter,
    theme_obj: ChartTheme,
    title: str,
    subtitle: str,
    watermark_text: str,
    include_logo: bool,
) -> tuple[float, float]:
    hdr_rect = QRectF(32.0, 16.0, _LOGICAL_W - 64.0, 74.0)
    grad = QLinearGradient(hdr_rect.topLeft(), hdr_rect.topRight())
    c0, c1, c2 = theme_obj.header_gradient
    grad.setColorAt(0.0, _qcolor(c0))
    grad.setColorAt(0.55, _qcolor(c1))
    grad.setColorAt(1.0, _qcolor(c2))
    painter.setPen(QPen(_qcolor(theme_obj.border_color), 1.2))
    painter.setBrush(QBrush(grad))
    painter.drawRoundedRect(hdr_rect, 12.0, 12.0)

    text_left = hdr_rect.left() + 22.0
    if include_logo:
        logo_r = QRectF(hdr_rect.left() + 14.0, hdr_rect.top() + 10.0, 54.0, 54.0)
        _qt_draw_bch_logo(painter, logo_r)
        text_left = logo_r.right() + 16.0

    clean_title = _clean_chart_label(title)
    clean_sub = _clean_chart_label(subtitle)
    painter.setFont(_qt_font(13.0, bold=True))
    painter.setPen(_qcolor(theme_obj.header_text_color))
    painter.drawText(
        QRectF(text_left, hdr_rect.top() + 10.0, hdr_rect.right() - text_left - 16.0, 28.0),
        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
        clean_title,
    )
    painter.setFont(_qt_font(9.2))
    painter.setPen(_qcolor("#e2e8f0"))
    painter.drawText(
        QRectF(text_left, hdr_rect.top() + 40.0, hdr_rect.right() - text_left - 16.0, 24.0),
        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
        f"BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)  |  {clean_sub}",
    )

    wm_clean = _clean_chart_label(watermark_text).strip() if isinstance(watermark_text, str) else ""
    if not wm_clean:
        return 108.0, _LOGICAL_H - 54.0
    ftr_rect = QRectF(32.0, _LOGICAL_H - 48.0, _LOGICAL_W - 64.0, 34.0)
    painter.setPen(QPen(_qcolor(theme_obj.border_color), 1.0))
    painter.setBrush(QBrush(_qcolor(theme_obj.footer_bg)))
    painter.drawRoundedRect(ftr_rect, 8.0, 8.0)
    painter.setFont(_qt_font(9.2, bold=True))
    painter.setPen(_qcolor(theme_obj.footer_text_color))
    painter.drawText(
        QRectF(ftr_rect.left() + 14.0, ftr_rect.top(), ftr_rect.width() * 0.65, ftr_rect.height()),
        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
        wm_clean,
    )
    if include_logo:
        painter.setFont(_qt_font(8.0))
        painter.setPen(_qcolor(theme_obj.muted_text_color))
        painter.drawText(
            QRectF(
                ftr_rect.left() + ftr_rect.width() * 0.45,
                ftr_rect.top(),
                ftr_rect.width() * 0.53,
                ftr_rect.height(),
            ),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            "BCH GPS/GNSS Scientific Refiner (EDI) • DOI: 10.5281/zenodo.25201600",
        )
    return 108.0, _LOGICAL_H - 96.0


def _qt_empty_panel(painter: QPainter, top_y: float, bot_y: float, theme_obj: ChartTheme, msg: str) -> None:
    box = _PlotBox(QRectF(108.0, top_y, _LOGICAL_W - 152.0, bot_y - top_y), 0.0, 1.0, 0.0, 1.0)
    box.draw_frame_and_grid(painter, theme_obj, nx=5, ny=4, y_labels=False)
    painter.setFont(_qt_font(11.0, bold=True))
    painter.setPen(_qcolor(theme_obj.muted_text_color))
    painter.drawText(box.rect, int(Qt.AlignmentFlag.AlignCenter), msg)


def _qt_timeseries(
    painter: QPainter,
    result: MergeResult,
    target_field: str,
    theme_obj: ChartTheme,
    top_y: float,
    bot_y: float,
) -> None:
    recs = _sorted_records(result)
    if not recs or not target_field:
        _qt_empty_panel(painter, top_y, bot_y, theme_obj, "No numeric sensor time-series records available")
        return
    runs, dropouts = _build_gap_aware_runs(recs, lambda r: _extract_numeric_value(r, target_field))
    all_vals = [pt[1] for run in runs for pt in run]
    if not all_vals:
        _qt_empty_panel(
            painter, top_y, bot_y, theme_obj, f"No finite observations for '{_clean_chart_label(target_field)}'"
        )
        return

    avail_h = bot_y - top_y
    main_rect = QRectF(108.0, top_y, _LOGICAL_W - 152.0, avail_h * 0.74)
    reg_rect = QRectF(108.0, top_y + avail_h * 0.80, _LOGICAL_W - 152.0, avail_h * 0.17)

    t0, t1 = _compute_time_bounds([float(r.timestamp) for r in recs])
    who = get_who_guideline(target_field)
    ylo, yhi = _compute_unclamped_ylim(all_vals, [who.threshold] if who else ())

    box = _PlotBox(main_rect, t0, t1, ylo, yhi)
    box.draw_frame_and_grid(painter, theme_obj)
    box.draw_ylabel(painter, target_field, theme_obj.text_color)

    painter.save()
    painter.setClipRect(main_rect)
    for d0, d1 in dropouts:
        sx0, sx1 = box.sx(d0), box.sx(d1)
        painter.fillRect(
            QRectF(sx0, main_rect.top(), max(2.0, sx1 - sx0), main_rect.height()),
            _qcolor(theme_obj.border_color, 0.25),
        )

    if theme_obj.use_particle_glow:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(_qcolor(theme_obj.primary_color, 0.28)))
        idx_c = 0
        for run in runs:
            step = max(1, len(run) // 160)
            for pt_t, pt_v in run[::step]:
                for layer_k in range(1, 4):
                    frac = 0.22 * layer_k + 0.08 * math.sin(idx_c * 1.618 + layer_k)
                    gy = ylo + (pt_v - ylo) * max(0.03, min(0.97, frac))
                    painter.drawEllipse(QPointF(box.sx(pt_t), box.sy(gy)), 2.2, 2.2)
                idx_c += 1
    painter.restore()

    line_col = "#f8fafc" if theme_obj.use_particle_glow else theme_obj.primary_color
    box.draw_runs(painter, runs, line_col, width=2.1)
    roll_runs = _compute_rolling_runs(runs)
    if roll_runs:
        box.draw_runs(
            painter,
            roll_runs,
            theme_obj.rolling_mean_color,
            width=1.8,
            pen_style=Qt.PenStyle.DashLine,
            draw_singletons=False,
        )

    if who is not None:
        wy = box.sy(who.threshold)
        painter.setPen(QPen(_qcolor(theme_obj.who_guideline_color), 1.7, Qt.PenStyle.DashDotLine))
        painter.drawLine(QPointF(main_rect.left(), wy), QPointF(main_rect.right(), wy))
        painter.setFont(_qt_font(8.5, bold=True))
        painter.setPen(_qcolor(theme_obj.who_guideline_color))
        painter.drawText(
            QRectF(main_rect.left() + 12.0, wy - 22.0, 360.0, 20.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            who.display_label,
        )

    peak_t, peak_v = max((pt for run in runs for pt in run), key=lambda p: p[1])
    px, py = box.sx(peak_t), box.sy(peak_v)
    painter.setPen(QPen(_qcolor(theme_obj.text_color), 1.2))
    painter.setBrush(QBrush(_qcolor(theme_obj.secondary_color)))
    painter.drawEllipse(QPointF(px, py), 4.5, 4.5)
    painter.setFont(_qt_font(8.8, bold=True))
    painter.setPen(_qcolor(theme_obj.text_color))
    lbl_x = px - 155.0 if px > main_rect.right() - 170.0 else px + 8.0
    painter.drawText(
        QRectF(lbl_x, max(main_rect.top() + 4.0, py - 20.0), 150.0, 20.0),
        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
        f"Peak: {_fmt_num(peak_v)}",
    )

    reg_box = _PlotBox(reg_rect, t0, t1, 0.0, 1.0)
    reg_box.draw_frame_and_grid(painter, theme_obj, nx=6, ny=2, y_labels=False)
    reg_box.draw_time_xticks(painter, theme_obj)
    painter.save()
    painter.setClipRect(reg_rect)
    for reg_key, reg_col in theme_obj.regime_colors.items():
        painter.setPen(QPen(_qcolor(reg_col), 2.2))
        for r in recs:
            if r.regime == reg_key:
                rx = reg_box.sx(float(r.timestamp))
                painter.drawLine(QPointF(rx, reg_rect.top() + 8.0), QPointF(rx, reg_rect.bottom() - 8.0))
    painter.restore()
    painter.setFont(_qt_font(8.4, bold=True))
    painter.setPen(_qcolor(theme_obj.muted_text_color))
    painter.drawText(
        QRectF(24.0, reg_rect.top(), 78.0, reg_rect.height()),
        int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
        "Regime",
    )


def _qt_uncertainty_gaps(
    painter: QPainter,
    result: MergeResult,
    theme_obj: ChartTheme,
    top_y: float,
    bot_y: float,
) -> None:
    recs = _sorted_records(result)
    if not recs:
        _qt_empty_panel(painter, top_y, bot_y, theme_obj, "No trajectory records available for uncertainty profile")
        return
    avail_h = bot_y - top_y
    top_rect = QRectF(108.0, top_y, _LOGICAL_W - 196.0, avail_h * 0.52)
    bot_rect = QRectF(108.0, top_y + avail_h * 0.60, _LOGICAL_W - 196.0, avail_h * 0.36)
    t0, t1 = _compute_time_bounds([float(r.timestamp) for r in recs])

    r95_runs, _ = _build_gap_aware_runs(recs, lambda r: r.uncertainty_radius_95_m)
    gap_runs, _ = _build_gap_aware_runs(recs, lambda r: r.gap_seconds)
    r95_vals = [pt[1] for run in r95_runs for pt in run]
    ylo, yhi = _compute_unclamped_ylim(r95_vals or [10.0])

    box_top = _PlotBox(top_rect, t0, t1, ylo, yhi)
    box_top.draw_frame_and_grid(painter, theme_obj)
    box_top.draw_ylabel(painter, "R95 Uncertainty (m)", theme_obj.text_color)
    box_top.draw_runs(painter, r95_runs, theme_obj.primary_color, width=2.2)

    if gap_runs:
        g_vals = [pt[1] for run in gap_runs for pt in run]
        max_gap = max(g_vals)
        glo, ghi = _compute_unclamped_ylim(g_vals)
        box_gap = _PlotBox(top_rect, t0, t1, glo, ghi)
        box_gap.draw_runs(painter, gap_runs, theme_obj.secondary_color, width=1.6, pen_style=Qt.PenStyle.DashLine)
        painter.setFont(_qt_font(8.2))
        painter.setPen(_qcolor(theme_obj.secondary_color))
        painter.drawText(
            QRectF(top_rect.right() - 180.0, top_rect.top() + 4.0, 172.0, 20.0),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            f"dt<={_fmt_num(max_gap)}s",
        )

    box_bot = _PlotBox(bot_rect, t0, t1, 0.0, 105.0)
    box_bot.draw_frame_and_grid(painter, theme_obj, ny=5)
    box_bot.draw_ylabel(painter, "Confidence (%)", theme_obj.text_color)
    conf_runs, _ = _build_gap_aware_runs(
        recs,
        lambda r: float(r.confidence_score),
        max_gap_s=MAX_SENSOR_CONTINUITY_GAP_S,
    )
    box_bot.draw_runs(painter, conf_runs, theme_obj.rolling_mean_color, width=1.9)
    box_bot.draw_time_xticks(painter, theme_obj)


def _qt_kinematics(
    painter: QPainter,
    result: MergeResult,
    theme_obj: ChartTheme,
    top_y: float,
    bot_y: float,
) -> None:
    recs = _sorted_records(result)
    spikes = _extract_outlier_spikes(result)
    if not recs and not spikes:
        _qt_empty_panel(painter, top_y, bot_y, theme_obj, "No kinematic trajectory records available")
        return

    rect = QRectF(108.0, top_y, _LOGICAL_W - 196.0, (bot_y - top_y) * 0.92)
    all_ts = [float(r.timestamp) for r in recs] + [s[0] for s in spikes]
    t0, t1 = _compute_time_bounds(all_ts)
    spd_runs, _ = _build_gap_aware_runs(recs, lambda r: r.speed_mps)
    clean_spd_vals = [pt[1] for run in spd_runs for pt in run if math.isfinite(pt[1]) and pt[1] >= 0.0]
    max_clean = max(clean_spd_vals) if clean_spd_vals else 6.0
    yhi = max(23.5, min(38.0, max_clean * 1.24)) if max_clean <= 30.0 else min(65.0, max_clean * 1.15)
    box = _PlotBox(rect, t0, t1, 0.0, yhi)
    box.draw_frame_and_grid(painter, theme_obj)

    is_dark = QColor(theme_obj.plot_bg).lightness() < 128
    band_alpha = 0.22 if is_dark else 0.16
    pill_bg = "#0f172a" if is_dark else "#ffffff"
    bands = [
        (0.0, 2.2, "#10b981", "1 · Walk / Stay (<=2.2 m/s)"),
        (2.2, 8.0, "#f59e0b", "2 · Cycling (2.2–8.0 m/s)"),
        (8.0, 18.0, "#3b82f6", "3 · Urban Driving (8–18 m/s)"),
        (18.0, yhi, "#a855f7", "4 · Rail / Rapid Transit (>18 m/s)"),
    ]
    painter.save()
    painter.setClipRect(rect)
    for b_lo, b_hi, b_col, b_lbl in bands:
        if b_lo >= yhi:
            continue
        top_b = min(b_hi, yhi)
        y_top_px = box.sy(top_b)
        y_bot_px = box.sy(b_lo)
        painter.fillRect(
            QRectF(rect.left(), y_top_px, rect.width(), max(1.0, y_bot_px - y_top_px)),
            _qcolor(b_col, band_alpha),
        )
        if b_lo > 0.0:
            painter.setPen(QPen(_qcolor(b_col, 0.78), 1.2, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(rect.left(), y_bot_px), QPointF(rect.right(), y_bot_px))
        mid_py = 0.5 * (y_top_px + y_bot_px)
        pill_r = QRectF(rect.left() + 12.0, mid_py - 10.0, 218.0, 20.0)
        painter.setPen(QPen(_qcolor(b_col), 1.0))
        painter.setBrush(QBrush(_qcolor(pill_bg, 0.88)))
        painter.drawRoundedRect(pill_r, 5.0, 5.0)
        painter.setFont(_qt_font(7.6, bold=True))
        painter.setPen(_qcolor("#f8fafc" if is_dark else b_col))
        painter.drawText(pill_r, int(Qt.AlignmentFlag.AlignCenter), b_lbl)
    painter.restore()

    box.draw_ylabel(painter, "Speed (m/s)", theme_obj.text_color)
    box.draw_time_xticks(painter, theme_obj)
    line_col = "#38bdf8" if is_dark else theme_obj.primary_color
    clamped_runs = [[(pt_t, min(yhi * 0.985, pt_v)) for pt_t, pt_v in run] for run in spd_runs]
    box.draw_runs(painter, clamped_runs, line_col, width=2.2)

    if spikes:
        painter.save()
        painter.setClipRect(rect)
        painter.setPen(QPen(_qcolor(theme_obj.outlier_spike_color), 2.0))
        for st, sv in spikes:
            sx, sy = box.sx(st), box.sy(min(yhi * 0.95, sv))
            painter.drawLine(QPointF(sx - 4.0, sy - 4.0), QPointF(sx + 4.0, sy + 4.0))
            painter.drawLine(QPointF(sx - 4.0, sy + 4.0), QPointF(sx + 4.0, sy - 4.0))
        painter.restore()
        painter.setFont(_qt_font(8.5, bold=True))
        painter.setPen(_qcolor(theme_obj.outlier_spike_color))
        painter.drawText(
            QRectF(rect.right() - 260.0, rect.top() + 8.0, 248.0, 22.0),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            f"Multipath Outliers (n={len(spikes)})",
        )

    painter.setFont(_qt_font(8.2))
    painter.setPen(_qcolor(theme_obj.muted_text_color))
    for idx in range(5):
        frac = idx / 4.0
        kmh_v = (frac * yhi) * 3.6
        gy = rect.bottom() - frac * rect.height()
        painter.drawText(
            QRectF(rect.right() + 8.0, gy - 10.0, 74.0, 20.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            f"{_fmt_num(kmh_v)} km/h",
        )


def _qt_regime_distribution(
    painter: QPainter,
    result: MergeResult,
    target_field: str,
    theme_obj: ChartTheme,
    top_y: float,
    bot_y: float,
) -> None:
    recs = _sorted_records(result)
    if not recs:
        _qt_empty_panel(painter, top_y, bot_y, theme_obj, "No trajectory records available for regime breakdown")
        return
    avail_h = (bot_y - top_y) * 0.88
    left_rect = QRectF(108.0, top_y, 680.0, avail_h)
    right_rect = QRectF(885.0, top_y, _LOGICAL_W - 925.0, avail_h)

    groups = _build_violin_groups(recs, target_field, theme_obj) if target_field else []
    if groups:
        all_v = np.concatenate([g.values for g in groups])
        who = get_who_guideline(target_field)
        ylo, yhi = _compute_unclamped_ylim(all_v.tolist(), [who.threshold] if who else ())
        box_l = _PlotBox(left_rect, -0.6, len(groups) - 0.4, ylo, yhi)
        box_l.draw_frame_and_grid(painter, theme_obj, nx=max(2, len(groups)), ny=5)
        box_l.draw_ylabel(painter, target_field, theme_obj.text_color)

        def _clamp_yv(yv: float) -> float:
            return max(ylo, min(yhi, float(yv)))

        painter.save()
        painter.setClipRect(left_rect)
        for idx, grp in enumerate(groups):
            poly = QPolygonF()
            for gy, gd in zip(grp.grid_y, grp.density):
                poly.append(QPointF(box_l.sx(float(idx) - 0.34 * float(gd)), box_l.sy(_clamp_yv(gy))))
            for gy, gd in zip(reversed(grp.grid_y), reversed(grp.density)):
                poly.append(QPointF(box_l.sx(float(idx) + 0.34 * float(gd)), box_l.sy(_clamp_yv(gy))))
            painter.setPen(QPen(_qcolor(grp.color), 1.3))
            painter.setBrush(QBrush(_qcolor(grp.color, 0.35)))
            painter.drawPolygon(poly)

            xc = box_l.sx(float(idx))
            painter.setPen(QPen(_qcolor(theme_obj.text_color), 1.3))
            painter.drawLine(
                QPointF(xc, box_l.sy(_clamp_yv(grp.p05))),
                QPointF(xc, box_l.sy(_clamp_yv(grp.p95))),
            )
            raw_top = box_l.sy(_clamp_yv(grp.p75))
            raw_bot = box_l.sy(_clamp_yv(grp.p25))
            if raw_bot - raw_top < 3.0:
                if raw_top + 3.0 <= left_rect.bottom():
                    by_top, by_bot = raw_top, raw_top + 3.0
                else:
                    by_top = max(left_rect.top(), left_rect.bottom() - 3.0)
                    by_bot = left_rect.bottom()
            else:
                by_top, by_bot = raw_top, raw_bot
            painter.setBrush(QBrush(_qcolor(grp.color, 0.85)))
            painter.drawRect(QRectF(xc - 10.0, by_top, 20.0, by_bot - by_top))
            med_y = box_l.sy(_clamp_yv(grp.p50))
            painter.setPen(QPen(_qcolor("#ffffff"), 2.0))
            painter.drawLine(QPointF(xc - 12.0, med_y), QPointF(xc + 12.0, med_y))

        if who is not None and ylo <= who.threshold <= yhi:
            wy = box_l.sy(_clamp_yv(who.threshold))
            painter.setPen(QPen(_qcolor(theme_obj.who_guideline_color), 1.6, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(left_rect.left(), wy), QPointF(left_rect.right(), wy))
            painter.setFont(_qt_font(8.0, bold=True))
            painter.setPen(_qcolor(theme_obj.who_guideline_color))
            lbl_y = wy - 20.0 if wy - 20.0 >= left_rect.top() + 2.0 else wy + 2.0
            painter.drawText(
                QRectF(left_rect.right() - 320.0, lbl_y, 312.0, 18.0),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                who.display_label,
            )
        painter.restore()

        slot_w = max(84.0, (left_rect.width() / max(1, len(groups))) - 4.0)
        lbl_font_pt = 7.0 if len(groups) >= 5 else 7.5
        painter.setFont(_qt_font(lbl_font_pt))
        painter.setPen(_qcolor(theme_obj.muted_text_color))
        for idx, grp in enumerate(groups):
            xc = box_l.sx(float(idx))
            painter.drawText(
                QRectF(xc - slot_w * 0.5, left_rect.bottom() + 6.0, slot_w, 34.0),
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
                _clean_chart_label(grp.label),
            )
    else:
        box_l = _PlotBox(left_rect, 0.0, 1.0, 0.0, 1.0)
        box_l.draw_frame_and_grid(painter, theme_obj, y_labels=False)
        painter.setPen(_qcolor(theme_obj.muted_text_color))
        painter.drawText(left_rect, int(Qt.AlignmentFlag.AlignCenter), "No numeric values for violin plot")

    box_r = _PlotBox(right_rect, 0.0, 1.0, 0.0, 1.0)
    box_r.draw_frame_and_grid(painter, theme_obj, nx=4, ny=5, y_labels=False)
    reg_keys = ["exact_match", "dwell_hold", "transit_interpolated", "boundary_hold", "unresolved_gap"]
    rows_r = [(rk, [r for r in recs if r.regime == rk]) for rk in reg_keys]
    rows_r = [(rk, sub) for rk, sub in rows_r if sub]
    if rows_r:
        max_cnt = max(1, max(len(sub) for _, sub in rows_r))
        row_h = right_rect.height() / max(1, len(rows_r))
        for idx, (rk, sub) in enumerate(rows_r):
            yc = right_rect.top() + (idx + 0.2) * row_h
            bh = row_h * 0.6
            bw = (len(sub) / (max_cnt * 1.32)) * right_rect.width()
            col_r = theme_obj.regime_colors.get(rk, theme_obj.primary_color)
            painter.fillRect(QRectF(right_rect.left() + 2.0, yc, max(3.0, bw), bh), _qcolor(col_r, 0.85))
            c_mean = float(np.mean([r.confidence_score for r in sub]))
            painter.setFont(_qt_font(8.0))
            painter.setPen(_qcolor(theme_obj.text_color))
            painter.drawText(
                QRectF(right_rect.left() + 8.0, yc, right_rect.width() - 14.0, bh),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                f"{rk.replace('_', ' ')}: {len(sub)} ({c_mean:.0f}%)",
            )


def _qt_cv_benchmark(
    painter: QPainter,
    result: MergeResult,
    cv_report: Optional[ValidationReport],
    theme_obj: ChartTheme,
    top_y: float,
    bot_y: float,
) -> None:
    has_cv = cv_report is not None and bool(cv_report.metrics or cv_report.per_point_errors)
    if not has_cv or cv_report is None:
        _qt_empty_panel(
            painter,
            top_y,
            bot_y,
            theme_obj,
            "Cross-validation benchmark not provided (run CrossValidator.evaluate)",
        )
        return

    avail_h = (bot_y - top_y) * 0.86
    cdf_rect = QRectF(104.0, top_y, 540.0, avail_h)
    bar_rect = QRectF(738.0, top_y, 594.0, avail_h)
    palette = theme_obj.series_palette

    max_err = 10.0
    cdf_curves: list[tuple[str, str, list[tuple[float, float]]]] = []
    for idx, (m_name, errs) in enumerate(cv_report.per_point_errors.items()):
        arr = np.sort(
            np.asarray([fe for e in errs for fe in [_finite_opt(e)] if fe is not None and fe >= 0.0], dtype=np.float64)
        )
        if arr.size == 0:
            continue
        max_err = max(max_err, float(arr[-1]))
        pts = [(float(arr[k]), 100.0 * (k + 1) / arr.size) for k in range(arr.size)]
        cdf_curves.append((_clean_chart_label(m_name), palette[idx % len(palette)], pts))

    if not cdf_curves and cv_report.metrics:
        for idx, met in enumerate(cv_report.metrics[:6]):
            med_v = _finite_nonneg(met.median_error_m)
            p90_v = max(med_v, _finite_nonneg(met.p90_error_m))
            max_err = max(max_err, p90_v * 1.2)
            pts = [(0.0, 0.0), (med_v, 50.0), (p90_v, 90.0)]
            cdf_curves.append((_clean_chart_label(met.method), palette[idx % len(palette)], pts))

    box_cdf = _PlotBox(cdf_rect, 0.0, max_err * 1.05, 0.0, 102.0)
    box_cdf.draw_frame_and_grid(painter, theme_obj, nx=5, ny=5)
    box_cdf.draw_ylabel(painter, "Empirical CDF (%)", theme_obj.text_color)
    painter.setFont(_qt_font(8.0))
    painter.setPen(_qcolor(theme_obj.muted_text_color))
    for idx in range(5):
        frac = idx / 4.0
        xv = box_cdf.x0 + frac * (box_cdf.x1 - box_cdf.x0)
        gx = cdf_rect.left() + frac * cdf_rect.width()
        painter.drawText(
            QRectF(gx - 44.0, cdf_rect.bottom() + 5.0, 88.0, 18.0),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop),
            _fmt_num(xv),
        )
    painter.setFont(_qt_font(8.6, bold=True))
    painter.setPen(_qcolor(theme_obj.text_color))
    painter.drawText(
        QRectF(cdf_rect.left(), cdf_rect.bottom() + 24.0, cdf_rect.width(), 20.0),
        int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop),
        "Spatial Error (m)",
    )
    for idx, (m_name, col_hex, pts) in enumerate(cdf_curves):
        box_cdf.draw_runs(painter, [pts], col_hex, width=2.1)
        painter.setFont(_qt_font(7.8, bold=True))
        painter.setPen(_qcolor(col_hex))
        painter.drawText(
            QRectF(cdf_rect.right() - 210.0, cdf_rect.bottom() - 24.0 * (idx + 1) - 6.0, 198.0, 20.0),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            m_name,
        )

    modes_seen: list[str] = []
    for m in cv_report.metrics:
        if m.holdout_mode not in modes_seen:
            modes_seen.append(m.holdout_mode)
    primary_mode = "loocv" if "loocv" in modes_seen else (modes_seen[0] if modes_seen else "")
    prim_metrics = [m for m in cv_report.metrics if m.holdout_mode == primary_mode] or list(cv_report.metrics)

    sanitized_bars: list[tuple[str, list[float]]] = []
    for met in prim_metrics:
        sanitized_bars.append(
            (
                _clean_chart_label(met.method),
                [
                    _finite_nonneg(met.median_error_m),
                    _finite_nonneg(met.mean_error_m),
                    _finite_nonneg(met.p90_error_m),
                    _finite_nonneg(met.rmse_m),
                ],
            )
        )
    max_bar = max([10.0] + [sv for _, v4 in sanitized_bars for sv in v4])
    box_bar = _PlotBox(bar_rect, 0.0, max(1.0, float(len(sanitized_bars))), 0.0, max_bar * 1.12)
    box_bar.draw_frame_and_grid(painter, theme_obj)
    clean_pm = _clean_chart_label(primary_mode) or "holdout"
    box_bar.draw_ylabel(painter, f"Error (m) [{clean_pm}]", theme_obj.text_color)

    for idx, (m_label, vals_4) in enumerate(sanitized_bars):
        for s_i, sv in enumerate(vals_4):
            x_l = box_bar.sx(float(idx) + 0.12 + s_i * 0.19)
            x_r = box_bar.sx(float(idx) + 0.12 + (s_i + 0.85) * 0.19)
            y_t = box_bar.sy(sv)
            painter.fillRect(
                QRectF(x_l, y_t, max(3.0, x_r - x_l), bar_rect.bottom() - y_t),
                _qcolor(palette[s_i % len(palette)], 0.88),
            )
        xc = box_bar.sx(float(idx) + 0.5)
        painter.setFont(_qt_font(7.6))
        painter.setPen(_qcolor(theme_obj.muted_text_color))
        painter.drawText(
            QRectF(xc - 64.0, bar_rect.bottom() + 6.0, 128.0, 32.0),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop),
            m_label,
        )

    if modes_seen:
        painter.setFont(_qt_font(8.0))
        painter.setPen(_qcolor(theme_obj.text_color))
        clean_modes = ", ".join(_clean_chart_label(hm) for hm in modes_seen)
        painter.drawText(
            QRectF(bar_rect.left() + 10.0, bar_rect.top() + 6.0, bar_rect.width() - 20.0, 22.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            f"Median / Mean / P90 / RMSE  |  Modes: {clean_modes}",
        )


def _qt_multi_pollutant(
    painter: QPainter,
    result: MergeResult,
    theme_obj: ChartTheme,
    top_y: float,
    bot_y: float,
) -> None:
    recs = _sorted_records(result)
    fields = _select_multipollutant_fields(result)
    if not recs or not fields:
        _qt_empty_panel(painter, top_y, bot_y, theme_obj, "No numeric pollutant channels available")
        return

    avail_h = bot_y - top_y
    top_rect = QRectF(108.0, top_y, _LOGICAL_W - 152.0, avail_h * 0.42)
    corr_rect = QRectF(108.0, top_y + avail_h * 0.52, 520.0, avail_h * 0.44)
    who_rect = QRectF(720.0, top_y + avail_h * 0.52, _LOGICAL_W - 764.0, avail_h * 0.44)

    t0, t1 = _compute_time_bounds([float(r.timestamp) for r in recs])
    palette = theme_obj.series_palette
    pen_styles = [Qt.PenStyle.SolidLine, Qt.PenStyle.DashLine, Qt.PenStyle.DashDotLine, Qt.PenStyle.DotLine]
    scaled_all: list[tuple[str, str, Qt.PenStyle, list[list[tuple[float, float]]]]] = []
    plotted_scaled_vals: list[float] = []
    for idx, col in enumerate(fields):
        runs, _ = _build_gap_aware_runs(recs, lambda r, c=col: _extract_numeric_value(r, c))
        vals = [pt[1] for run in runs for pt in run]
        if not vals:
            continue
        scale = _normalize_channel_scale(vals)
        s_runs = _scale_channel_runs(runs, scale)
        plotted_scaled_vals.extend(pt_v for run in s_runs for _, pt_v in run)
        ps = pen_styles[idx % len(pen_styles)] if theme_obj.monochrome_dashes else Qt.PenStyle.SolidLine
        scaled_all.append((col, palette[idx % len(palette)], ps, s_runs))

    y_lo, y_hi = _compute_normalized_timeline_ylim(plotted_scaled_vals)
    box_top = _PlotBox(top_rect, t0, t1, y_lo, y_hi)
    box_top.draw_frame_and_grid(painter, theme_obj)
    if y_lo < 0.0 < y_hi:
        zero_y = box_top.sy(0.0)
        painter.setPen(QPen(_qcolor(theme_obj.spine_color, 0.85), 1.1, Qt.PenStyle.SolidLine))
        painter.drawLine(QPointF(top_rect.left(), zero_y), QPointF(top_rect.right(), zero_y))
    if y_lo <= 1.0 <= y_hi:
        one_y = box_top.sy(1.0)
        painter.setPen(QPen(_qcolor(theme_obj.muted_text_color, 0.75), 1.0, Qt.PenStyle.DotLine))
        painter.drawLine(QPointF(top_rect.left(), one_y), QPointF(top_rect.right(), one_y))
    if y_lo <= -1.0 <= y_hi:
        neg_one_y = box_top.sy(-1.0)
        painter.setPen(QPen(_qcolor(theme_obj.muted_text_color, 0.75), 1.0, Qt.PenStyle.DotLine))
        painter.drawLine(QPointF(top_rect.left(), neg_one_y), QPointF(top_rect.right(), neg_one_y))
    qt_ylbl = "Norm (x / |P95|)" if y_lo < 0.0 else "Norm (x / P95)"
    box_top.draw_ylabel(painter, qt_ylbl, theme_obj.text_color)
    box_top.draw_time_xticks(painter, theme_obj)
    for col, col_hex, ps, s_runs in scaled_all:
        box_top.draw_runs(painter, s_runs, col_hex, width=1.8, pen_style=ps)

    corr = _compute_correlation_matrix(recs, fields)
    n_f = len(fields)
    cw = corr_rect.width() / max(1, n_f)
    ch = corr_rect.height() / max(1, n_f)
    painter.fillRect(corr_rect, _qcolor(theme_obj.plot_bg))
    painter.setFont(_qt_font(7.5 if n_f <= 6 else 6.5))
    for r_i in range(n_f):
        for c_j in range(n_f):
            val_r = float(corr[r_i, c_j])
            cell_r = QRectF(corr_rect.left() + c_j * cw, corr_rect.top() + r_i * ch, cw, ch)
            c_hex = theme_obj.primary_color if val_r >= 0.0 else theme_obj.who_guideline_color
            painter.fillRect(cell_r, _qcolor(c_hex, 0.15 + 0.65 * abs(val_r)))
            painter.setPen(QPen(_qcolor(theme_obj.border_color), 0.7))
            painter.drawRect(cell_r)
            painter.setPen(_qcolor(theme_obj.text_color))
            painter.drawText(cell_r, int(Qt.AlignmentFlag.AlignCenter), f"{val_r:.2f}")

    box_who = _PlotBox(who_rect, 0.0, 100.0, 0.0, 1.0)
    box_who.draw_frame_and_grid(painter, theme_obj, nx=5, ny=4, y_labels=False)
    row_h = who_rect.height() / max(1, len(fields))
    for idx, col in enumerate(fields):
        vals = [v for r in recs for v in [_extract_numeric_value(r, col)] if v is not None]
        if not vals:
            continue
        who = get_who_guideline(col)
        if who is not None:
            pct = max(0.0, 100.0 * sum(1 for v in vals if v > who.threshold) / len(vals))
            lbl = f"{who.pollutant_label} >24hRef: {pct:.1f}%"
            bcol = theme_obj.who_guideline_color
        else:
            abs_vals = np.abs(np.asarray(vals, dtype=np.float64))
            peak_abs = float(np.max(abs_vals))
            if peak_abs > 0.0:
                mean_norm = max(1e-12, float(np.mean(abs_vals / peak_abs)))
                amp_mult = 1.0 / mean_norm
            else:
                amp_mult = 0.0
            pct = max(0.0, min(100.0, amp_mult * 10.0))
            lbl = f"{_clean_chart_label(col)[:12]} Pk/Mn: {_fmt_num(amp_mult)}x"
            bcol = theme_obj.secondary_color
        yc = who_rect.top() + (idx + 0.18) * row_h
        bh = row_h * 0.64
        bw = (min(100.0, pct) / 100.0) * (who_rect.width() * 0.72)
        painter.fillRect(QRectF(who_rect.left() + 2.0, yc, max(3.0, bw), bh), _qcolor(bcol, 0.85))
        painter.setFont(_qt_font(7.8))
        painter.setPen(_qcolor(theme_obj.text_color))
        painter.drawText(
            QRectF(who_rect.left() + 8.0, yc, who_rect.width() - 14.0, bh),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            lbl,
        )


def _paint_qpainter_scene(
    painter: QPainter,
    result: MergeResult,
    kind_norm: str,
    target_field: str,
    theme_obj: ChartTheme,
    cv_report: Optional[ValidationReport],
    watermark_text: str,
    include_logo: bool,
) -> None:
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.fillRect(QRectF(0.0, 0.0, _LOGICAL_W, _LOGICAL_H), _qcolor(theme_obj.figure_bg))

    title, subtitle = _chart_titles(result, kind_norm, target_field, cv_report)
    top_y, bot_y = _qt_header_and_footer(
        painter=painter,
        theme_obj=theme_obj,
        title=title,
        subtitle=subtitle,
        watermark_text=watermark_text,
        include_logo=include_logo,
    )
    if kind_norm == "cv_benchmark":
        _qt_cv_benchmark(painter, result, cv_report, theme_obj, top_y, bot_y)
    elif kind_norm == "timeseries":
        _qt_timeseries(painter, result, target_field, theme_obj, top_y, bot_y)
    elif kind_norm == "uncertainty_gaps":
        _qt_uncertainty_gaps(painter, result, theme_obj, top_y, bot_y)
    elif kind_norm == "kinematics":
        _qt_kinematics(painter, result, theme_obj, top_y, bot_y)
    elif kind_norm == "regime_distribution":
        _qt_regime_distribution(painter, result, target_field, theme_obj, top_y, bot_y)
    else:
        _qt_multi_pollutant(painter, result, theme_obj, top_y, bot_y)


def _render_qpainter_qimage(
    result: MergeResult,
    kind_norm: str,
    target_field: str,
    theme_obj: ChartTheme,
    cv_report: Optional[ValidationReport],
    px_w: int,
    px_h: int,
    watermark_text: str,
    include_logo: bool,
) -> QImage:
    w_int = _validate_pixel_dim(px_w, "width")
    h_int = _validate_pixel_dim(px_h, "height")
    with _QT_RENDER_LOCK:
        _ensure_qt_application()
        img = QImage(max(64, w_int), max(64, h_int), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(_qcolor(theme_obj.figure_bg))
        painter = QPainter(img)
        try:
            painter.scale(img.width() / _LOGICAL_W, img.height() / _LOGICAL_H)
            _paint_qpainter_scene(
                painter, result, kind_norm, target_field, theme_obj, cv_report, watermark_text, include_logo
            )
        finally:
            if painter.isActive():
                painter.end()
        return img


def _render_qpainter_svg_string(
    result: MergeResult,
    kind_norm: str,
    target_field: str,
    theme_obj: ChartTheme,
    cv_report: Optional[ValidationReport],
    watermark_text: str,
    include_logo: bool,
) -> str:
    salt = _next_svg_salt(kind_norm, target_field)
    with _QT_RENDER_LOCK:
        _ensure_qt_application()
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        try:
            gen = QSvgGenerator()
            gen.setOutputDevice(buf)
            gen.setSize(QSize(int(_LOGICAL_W), int(_LOGICAL_H)))
            gen.setViewBox(QRectF(0.0, 0.0, _LOGICAL_W, _LOGICAL_H))
            gen.setTitle("Environmental Data Interpolator by BCH")
            painter = QPainter(gen)
            try:
                _paint_qpainter_scene(
                    painter, result, kind_norm, target_field, theme_obj, cv_report, watermark_text, include_logo
                )
            finally:
                if painter.isActive():
                    painter.end()
            raw_svg = bytes(buf.data()).decode("utf-8")
        finally:
            buf.close()
    return _salt_svg_ids(_sanitize_svg_markup(raw_svg), salt)


def _render_qpainter_pdf(
    out_path: Path,
    result: MergeResult,
    kind_norm: str,
    target_field: str,
    theme_obj: ChartTheme,
    dpi_int: int,
    cv_report: Optional[ValidationReport],
    watermark_text: str,
    include_logo: bool,
) -> None:
    with _QT_RENDER_LOCK:
        _ensure_qt_application()
        writer = QPdfWriter(str(out_path))
        writer.setResolution(dpi_int)
        writer.setPageSize(QPageSize(QSizeF(11.5 * 72.0, 6.6 * 72.0), QPageSize.Unit.Point))
        writer.setPageMargins(QMarginsF(0.0, 0.0, 0.0, 0.0), QPageLayout.Unit.Millimeter)
        painter = QPainter(writer)
        try:
            painter.scale(
                max(1.0, float(writer.width())) / _LOGICAL_W,
                max(1.0, float(writer.height())) / _LOGICAL_H,
            )
            _paint_qpainter_scene(
                painter, result, kind_norm, target_field, theme_obj, cv_report, watermark_text, include_logo
            )
        finally:
            if painter.isActive():
                painter.end()


def _next_svg_salt(kind_norm: str, target_field: str) -> str:
    global _SVG_SALT_COUNTER
    with _SVG_SALT_LOCK:
        _SVG_SALT_COUNTER += 1
        seq = _SVG_SALT_COUNTER
    slug = _slugify(target_field)[:32].strip("_") or "export"
    return f"edi_{kind_norm}_{slug}_{seq}"


@contextlib.contextmanager
def _mpl_rc_context(salt: str):
    """Return a thread-safe Matplotlib rc_context with mathtext parsing disabled."""
    with _MPL_RENDER_LOCK:
        with matplotlib.rc_context(
            {
                "svg.fonttype": "none",
                "pdf.fonttype": 42,
                "ps.fonttype": 42,
                "svg.hashsalt": salt,
                "axes.unicode_minus": False,
                "text.parse_math": False,
            }
        ):
            yield


class ChartEngine:
    """Headless and GUI-embeddable dual-backend scientific diagnostic chart engine."""

    CHART_KINDS: list[str] = CHART_KINDS
    CHART_THEMES: list[str] = CHART_THEMES

    @classmethod
    def is_matplotlib_available(cls) -> bool:
        """Return True iff Matplotlib OO backends are importable and not blocked in sys.modules."""
        return bool(MATPLOTLIB_AVAILABLE) and sys.modules.get("matplotlib", None) is not None

    @classmethod
    def build_matplotlib_figure(
        cls,
        result: MergeResult,
        kind: str = "timeseries",
        field_name: str = "",
        theme: str = "Scientific",
        cv_report: Optional[ValidationReport] = None,
        figsize: tuple[float, float] = (11.5, 6.6),
        dpi: int = 120,
        watermark_text: str = "",
        include_logo: bool = True,
    ) -> object:
        """Build and return a thread-safe OO matplotlib.figure.Figure (or None if unavailable)."""
        kind_norm, theme_obj, _, dpi_int = _validate_chart_params(result, kind, theme, "png", dpi)
        if not cls.is_matplotlib_available():
            return None
        target_field = _resolve_target_field(result, field_name)
        salt = _next_svg_salt(kind_norm, target_field)
        with _mpl_rc_context(salt):
            return _build_mpl_figure_impl(
                result=result,
                kind_norm=kind_norm,
                target_field=target_field,
                theme_obj=theme_obj,
                cv_report=cv_report,
                figsize=figsize,
                dpi_int=dpi_int,
                watermark_text=watermark_text,
                include_logo=include_logo,
                salt=salt,
            )

    @classmethod
    def render_qimage(
        cls,
        result: MergeResult,
        kind: str = "timeseries",
        field_name: str = "",
        theme: str = "Scientific",
        cv_report: Optional[ValidationReport] = None,
        width: int = 1380,
        height: int = 792,
        dpi: int = 144,
        watermark_text: str = "",
        include_logo: bool = True,
    ) -> QImage:
        """Render chart into a worker-thread-safe QImage across Matplotlib OR pure-QPainter."""
        kind_norm, theme_obj, _, dpi_int = _validate_chart_params(result, kind, theme, "png", dpi)
        w_int = _validate_pixel_dim(width, "width")
        h_int = _validate_pixel_dim(height, "height")
        target_field = _resolve_target_field(result, field_name)
        if cls.is_matplotlib_available():
            figsize = (max(2.0, w_int / float(dpi_int)), max(2.0, h_int / float(dpi_int)))
            salt = _next_svg_salt(kind_norm, target_field)
            with _mpl_rc_context(salt):
                fig = _build_mpl_figure_impl(
                    result=result,
                    kind_norm=kind_norm,
                    target_field=target_field,
                    theme_obj=theme_obj,
                    cv_report=cv_report,
                    figsize=figsize,
                    dpi_int=dpi_int,
                    watermark_text=watermark_text,
                    include_logo=include_logo,
                    salt=salt,
                )
                fig.set_dpi(dpi_int)
                canvas = _ThreadSafeFigureCanvasAgg(fig)
                canvas.draw()
                cw, ch = canvas.get_width_height()
                raw_rgba = bytes(canvas.buffer_rgba())
            with _QT_RENDER_LOCK:
                _ensure_qt_application()
                return QImage(raw_rgba, cw, ch, cw * 4, QImage.Format.Format_RGBA8888).copy()
        return _render_qpainter_qimage(
            result=result,
            kind_norm=kind_norm,
            target_field=target_field,
            theme_obj=theme_obj,
            cv_report=cv_report,
            px_w=w_int,
            px_h=h_int,
            watermark_text=watermark_text,
            include_logo=include_logo,
        )

    @classmethod
    def render_chart_svg_string(
        cls,
        result: MergeResult,
        kind: str = "timeseries",
        field_name: str = "",
        theme: str = "Scientific",
        cv_report: Optional[ValidationReport] = None,
        watermark_text: str = "",
        include_logo: bool = True,
    ) -> str:
        """Render a crisp vector '<svg ...>...</svg>' string with real <text> & <path> elements."""
        kind_norm, theme_obj, _, _ = _validate_chart_params(result, kind, theme, "svg", 120)
        target_field = _resolve_target_field(result, field_name)
        if cls.is_matplotlib_available():
            salt = _next_svg_salt(kind_norm, target_field)
            with _mpl_rc_context(salt):
                fig = _build_mpl_figure_impl(
                    result=result,
                    kind_norm=kind_norm,
                    target_field=target_field,
                    theme_obj=theme_obj,
                    cv_report=cv_report,
                    figsize=(11.5, 6.6),
                    dpi_int=120,
                    watermark_text=watermark_text,
                    include_logo=include_logo,
                    salt=salt,
                )
                sio = io.StringIO()
                FigureCanvasSVG(fig).print_svg(sio)
                raw_mpl_svg = sio.getvalue()
            return _salt_svg_ids(_sanitize_svg_markup(raw_mpl_svg), salt)
        return _render_qpainter_svg_string(
            result=result,
            kind_norm=kind_norm,
            target_field=target_field,
            theme_obj=theme_obj,
            cv_report=cv_report,
            watermark_text=watermark_text,
            include_logo=include_logo,
        )

    @classmethod
    def render_print_sparkline_svg_string(
        cls,
        result: MergeResult,
        field_name: str = "",
    ) -> str:
        """Render a wide-aspect (3.3:1), high-legibility Tufte print-card vector sparkline SVG."""
        if result is None:
            raise ValueError("result must be a MergeResult instance, got None.")
        target_field = _resolve_target_field(result, field_name)
        tf_low = str(target_field or "").strip().lower()
        pts: list[tuple[float, float]] = []
        for rec in result.records:
            ts = _finite_opt(rec.timestamp)
            if ts is None:
                continue
            val = _finite_opt(rec.numeric_values.get(target_field))
            if val is None:
                if tf_low in {"confidence_score", "regime", "location_method"}:
                    val = _finite_opt(rec.confidence_score)
                elif tf_low in {"movement_mode", "dominant_mode", "speed_mps"}:
                    val = _finite_opt(rec.speed_mps)
                elif tf_low == "uncertainty_radius_95_m":
                    val = _finite_opt(rec.uncertainty_radius_95_m)
                elif tf_low == "refinement_shift_m":
                    val = _finite_opt(rec.refinement_shift_m)
            if val is not None:
                pts.append((ts, val))
        if len(pts) < 2 and tf_low:
            fallback_f = _resolve_target_field(result, "")
            if fallback_f and fallback_f != target_field:
                for rec in result.records:
                    ts = _finite_opt(rec.timestamp)
                    val = _finite_opt(rec.numeric_values.get(fallback_f))
                    if ts is not None and val is not None:
                        pts.append((ts, val))
        pts.sort(key=lambda p: p[0])

        if not cls.is_matplotlib_available() or len(pts) < 2:
            return cls.render_chart_svg_string(
                result=result,
                kind="timeseries",
                field_name=target_field,
                theme="Scientific",
                watermark_text="",
                include_logo=False,
            )

        xs = np.fromiter((p[0] for p in pts), dtype=np.float64, count=len(pts))
        ys = np.fromiter((p[1] for p in pts), dtype=np.float64, count=len(pts))
        t0, t1 = float(xs[0]), float(xs[-1])
        span_s = max(1.0, t1 - t0)
        y_min = min(0.0, float(np.min(ys)))
        y_max = float(np.max(ys))
        who_info = get_who_guideline(target_field)
        who_val = (
            float(who_info.threshold)
            if (who_info is not None and math.isfinite(float(who_info.threshold)))
            else None
        )
        top_ref = max(y_max, who_val * 1.08 if (who_val is not None and y_max >= 0.45 * who_val) else y_max)
        y_hi = max(y_min + 1.0, top_ref * 1.16)

        salt = _next_svg_salt("print_sparkline", target_field)
        with _mpl_rc_context(salt):
            fig = Figure(figsize=(7.8, 2.35), dpi=150, facecolor="#ffffff")
            ax = fig.add_axes([0.085, 0.23, 0.895, 0.69], facecolor="#ffffff")

            # Split continuous sensor trace across large recording gaps (> 15 min)
            gap_break_s = max(MAX_SENSOR_CONTINUITY_GAP_S * 3.0, 900.0)
            seg_start = 0
            for idx in range(1, len(xs) + 1):
                if idx == len(xs) or (xs[idx] - xs[idx - 1]) > gap_break_s:
                    seg_x = xs[seg_start:idx]
                    seg_y = ys[seg_start:idx]
                    if len(seg_x) >= 2:
                        ax.fill_between(
                            seg_x,
                            y_min,
                            seg_y,
                            color="#99f6e4",
                            alpha=0.38,
                            linewidth=0.0,
                            zorder=2,
                        )
                        ax.plot(
                            seg_x,
                            seg_y,
                            color="#0f766e",
                            linewidth=1.65,
                            solid_capstyle="round",
                            zorder=3,
                        )
                    elif len(seg_x) == 1:
                        ax.scatter(seg_x, seg_y, s=14, color="#0f766e", zorder=3)
                    seg_start = idx

            peak_idx = int(np.argmax(ys))
            px_t, py_v = float(xs[peak_idx]), float(ys[peak_idx])
            peak_frac = (px_t - t0) / span_s

            if who_val is not None and y_min <= who_val <= y_hi:
                ax.axhline(
                    who_val,
                    color="#dc2626",
                    linestyle=(0, (4, 2.5)),
                    linewidth=1.15,
                    zorder=4,
                )
                who_unit = (
                    str(getattr(who_info, "units", "") or "")
                    .replace("ug/m3", "µg/m³")
                    .strip()
                )
                who_badge_txt = (
                    f"WHO AQG: {_fmt_num(who_val)} {who_unit}".strip()
                    if who_unit
                    else f"WHO AQG: {_fmt_num(who_val)}"
                )
                left_mask = xs <= (t0 + 0.34 * span_s)
                right_mask = xs >= (t0 + 0.66 * span_s)
                left_close = (
                    float(np.mean(np.abs(ys[left_mask] - who_val)))
                    if np.any(left_mask)
                    else float("inf")
                )
                right_close = (
                    float(np.mean(np.abs(ys[right_mask] - who_val)))
                    if np.any(right_mask)
                    else float("inf")
                )
                if peak_frac < 0.36:
                    place_right = True
                elif peak_frac > 0.64:
                    place_right = False
                else:
                    place_right = right_close > left_close
                who_x = (t1 - 0.012 * span_s) if place_right else (t0 + 0.012 * span_s)
                who_ha = "right" if place_right else "left"
                ax.text(
                    who_x,
                    who_val + 0.032 * (y_hi - y_min),
                    who_badge_txt,
                    fontsize=7.6,
                    fontweight="bold",
                    color="#b91c1c",
                    va="bottom",
                    ha=who_ha,
                    bbox={
                        "boxstyle": "round,pad=0.16",
                        "facecolor": "#ffffff",
                        "edgecolor": "#fecaca",
                        "linewidth": 0.5,
                        "alpha": 0.95,
                    },
                    zorder=5,
                )

            ax.scatter(
                [px_t],
                [py_v],
                s=24,
                facecolor="#dc2626",
                edgecolor="#ffffff",
                linewidth=0.9,
                zorder=6,
            )
            ha_peak = (
                "right"
                if peak_frac > 0.72
                else ("left" if peak_frac < 0.28 else "center")
            )
            dx_peak = (
                -0.012 * span_s
                if ha_peak == "right"
                else (0.012 * span_s if ha_peak == "left" else 0.0)
            )
            peak_y = min(y_hi * 0.95, py_v + 0.048 * (y_hi - y_min))
            if who_val is not None and abs(peak_y - who_val) < 0.11 * (y_hi - y_min):
                peak_y = min(y_hi * 0.96, max(peak_y, who_val + 0.13 * (y_hi - y_min)))
            ax.text(
                px_t + dx_peak,
                peak_y,
                f"Peak {_fmt_num(py_v)}",
                fontsize=7.8,
                fontweight="bold",
                color="#991b1b",
                ha=ha_peak,
                va="bottom",
                bbox={
                    "boxstyle": "round,pad=0.12",
                    "facecolor": "#ffffff",
                    "edgecolor": "none",
                    "alpha": 0.88,
                },
                zorder=6,
            )

            ax.set_xlim(t0 - 0.01 * span_s, t1 + 0.01 * span_s)
            ax.set_ylim(y_min, y_hi)

            tick_ts = [t0, t0 + 0.5 * span_s, t1] if span_s >= 120.0 else [t0, t1]
            ax.set_xticks(tick_ts)
            ax.set_xticklabels(
                [_format_utc_tick(tv, span_s) for tv in tick_ts],
                fontsize=8.2,
                color="#334155",
            )

            y_mid = 0.5 * (y_min + y_max) if y_max > 0 else 0.5 * y_hi
            y_ticks = sorted({round(y_min, 2), round(y_mid, 1), round(y_max, 1)})
            ax.set_yticks(y_ticks)
            ax.set_yticklabels([_fmt_num(v) for v in y_ticks], fontsize=8.0, color="#475569")
            ax.grid(axis="y", color="#e2e8f0", linestyle="-", linewidth=0.65, zorder=1)

            for spine_name in ("top", "right"):
                ax.spines[spine_name].set_visible(False)
            for spine_name in ("left", "bottom"):
                ax.spines[spine_name].set_color("#cbd5e1")
                ax.spines[spine_name].set_linewidth(0.8)
            ax.tick_params(axis="both", which="both", length=2.5, pad=2.2, color="#94a3b8")

            sio = io.StringIO()
            FigureCanvasSVG(fig).print_svg(sio)
            raw_svg = sio.getvalue()
        return _salt_svg_ids(_sanitize_svg_markup(raw_svg), salt)

    @classmethod
    def _render_png_bytes(
        cls,
        result: MergeResult,
        kind_norm: str,
        target_field: str,
        theme_obj: ChartTheme,
        dpi_int: int,
        cv_report: Optional[ValidationReport],
        watermark_text: str,
        include_logo: bool,
    ) -> bytes:
        if cls.is_matplotlib_available():
            salt = _next_svg_salt(kind_norm, target_field)
            with _mpl_rc_context(salt):
                fig = _build_mpl_figure_impl(
                    result=result,
                    kind_norm=kind_norm,
                    target_field=target_field,
                    theme_obj=theme_obj,
                    cv_report=cv_report,
                    figsize=(11.5, 6.6),
                    dpi_int=dpi_int,
                    watermark_text=watermark_text,
                    include_logo=include_logo,
                    salt=salt,
                )
                fig.set_dpi(dpi_int)
                bio = io.BytesIO()
                _ThreadSafeFigureCanvasAgg(fig).print_png(bio)
                return bio.getvalue()
        px_w = max(320, min(16384, int(round(11.5 * dpi_int))))
        px_h = max(200, min(16384, int(round(6.6 * dpi_int))))
        with _QT_RENDER_LOCK:
            img = _render_qpainter_qimage(
                result=result,
                kind_norm=kind_norm,
                target_field=target_field,
                theme_obj=theme_obj,
                cv_report=cv_report,
                px_w=px_w,
                px_h=px_h,
                watermark_text=watermark_text,
                include_logo=include_logo,
            )
            qbuf = QBuffer()
            qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
            try:
                img.save(qbuf, "PNG")
                return bytes(qbuf.data())
            finally:
                qbuf.close()

    @classmethod
    def export_chart(
        cls,
        result: MergeResult,
        output_path: str | Path,
        kind: str = "timeseries",
        field_name: str = "",
        theme: str = "Scientific",
        fmt: str = "png",
        dpi: int = 300,
        cv_report: Optional[ValidationReport] = None,
        watermark_text: str = "",
        include_logo: bool = True,
    ) -> Path:
        """Export a single chart in 'png', 'svg', or 'pdf' format and return Path(output_path)."""
        kind_norm, theme_obj, fmt_norm, dpi_int = _validate_chart_params(result, kind, theme, fmt, dpi)
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        target_field = _resolve_target_field(result, field_name)

        if fmt_norm == "png":
            png_bytes = cls._render_png_bytes(
                result=result,
                kind_norm=kind_norm,
                target_field=target_field,
                theme_obj=theme_obj,
                dpi_int=dpi_int,
                cv_report=cv_report,
                watermark_text=watermark_text,
                include_logo=include_logo,
            )
            out_path.write_bytes(png_bytes)
            return out_path

        if fmt_norm == "svg":
            svg_str = cls.render_chart_svg_string(
                result=result,
                kind=kind_norm,
                field_name=target_field,
                theme=theme_obj.name,
                cv_report=cv_report,
                watermark_text=watermark_text,
                include_logo=include_logo,
            )
            out_path.write_text(svg_str, encoding="utf-8")
            return out_path

        if cls.is_matplotlib_available():
            salt = _next_svg_salt(kind_norm, target_field)
            with _mpl_rc_context(salt):
                fig = _build_mpl_figure_impl(
                    result=result,
                    kind_norm=kind_norm,
                    target_field=target_field,
                    theme_obj=theme_obj,
                    cv_report=cv_report,
                    figsize=(11.5, 6.6),
                    dpi_int=dpi_int,
                    watermark_text=watermark_text,
                    include_logo=include_logo,
                    salt=salt,
                )
                FigureCanvasPdf(fig).print_pdf(str(out_path))
            return out_path

        _render_qpainter_pdf(
            out_path=out_path,
            result=result,
            kind_norm=kind_norm,
            target_field=target_field,
            theme_obj=theme_obj,
            dpi_int=dpi_int,
            cv_report=cv_report,
            watermark_text=watermark_text,
            include_logo=include_logo,
        )
        return out_path

    @classmethod
    def export_all_charts_zip(
        cls,
        result: MergeResult,
        zip_path: str | Path,
        theme: str = "Scientific",
        cv_report: Optional[ValidationReport] = None,
        watermark_text: str = "",
        include_logo: bool = True,
        target_field: str = "",
    ) -> int:
        """Export full chart suite as a ZIP archive in memory; ALWAYS returns int >= 0 (never None)."""
        if result is None:
            raise ValueError("result must be a MergeResult instance, got None.")
        theme_obj = get_chart_theme(theme)
        out_zip = Path(zip_path)
        out_zip.parent.mkdir(parents=True, exist_ok=True)

        numeric_fields = _resolve_numeric_fields(result)
        if not result.records or not numeric_fields:
            with zipfile.ZipFile(out_zip, mode="w", compression=zipfile.ZIP_DEFLATED):
                return 0

        req_fld = str(target_field or "").strip()
        if req_fld:
            resolved_reg = _resolve_target_field(result, req_fld)
            reg_field = resolved_reg if resolved_reg in numeric_fields else numeric_fields[0]
        else:
            reg_field = numeric_fields[0]

        jobs: list[tuple[str, str, str]] = []
        for idx, col in enumerate(numeric_fields, start=1):
            jobs.append((f"{idx:02d}_timeseries_{_slugify(col)}.png", "timeseries", col))
        base = len(numeric_fields)
        jobs.append((f"{base + 1:02d}_uncertainty_gaps.png", "uncertainty_gaps", ""))
        jobs.append((f"{base + 2:02d}_kinematics.png", "kinematics", ""))
        jobs.append(
            (
                f"{base + 3:02d}_regime_distribution_{_slugify(reg_field)}.png",
                "regime_distribution",
                reg_field,
            )
        )
        jobs.append((f"{base + 4:02d}_multi_pollutant.png", "multi_pollutant", ""))
        if cv_report is not None:
            jobs.append((f"{base + 5:02d}_cv_benchmark.png", "cv_benchmark", ""))

        written = 0
        with zipfile.ZipFile(out_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, j_kind, j_field in jobs:
                png_bytes = cls._render_png_bytes(
                    result=result,
                    kind_norm=j_kind,
                    target_field=j_field,
                    theme_obj=theme_obj,
                    dpi_int=200,
                    cv_report=cv_report,
                    watermark_text=watermark_text,
                    include_logo=include_logo,
                )
                zf.writestr(arcname, png_bytes)
                written += 1
        return int(written)


def export_chart(
    result: MergeResult,
    output_path: str | Path,
    kind: str = "timeseries",
    field_name: str = "",
    theme: str = "Scientific",
    fmt: str = "png",
    dpi: int = 300,
    cv_report: Optional[ValidationReport] = None,
    watermark_text: str = "",
    include_logo: bool = True,
) -> Path:
    """Export a publication-grade diagnostic chart in 'png', 'svg', or 'pdf' format."""
    return ChartEngine.export_chart(
        result=result,
        output_path=output_path,
        kind=kind,
        field_name=field_name,
        theme=theme,
        fmt=fmt,
        dpi=dpi,
        cv_report=cv_report,
        watermark_text=watermark_text,
        include_logo=include_logo,
    )


def render_chart_svg_string(
    result: MergeResult,
    kind: str = "timeseries",
    field_name: str = "",
    theme: str = "Scientific",
    cv_report: Optional[ValidationReport] = None,
    watermark_text: str = "",
    include_logo: bool = True,
) -> str:
    """Render a publication-grade diagnostic chart as a standalone/inline SVG string."""
    return ChartEngine.render_chart_svg_string(
        result=result,
        kind=kind,
        field_name=field_name,
        theme=theme,
        cv_report=cv_report,
        watermark_text=watermark_text,
        include_logo=include_logo,
    )


def export_all_charts_zip(
    result: MergeResult,
    zip_path: str | Path,
    theme: str = "Scientific",
    cv_report: Optional[ValidationReport] = None,
    watermark_text: str = "",
    include_logo: bool = True,
    target_field: str = "",
) -> int:
    """Export all numeric timeseries and diagnostic charts into a ZIP archive; returns int >= 0."""
    return ChartEngine.export_all_charts_zip(
        result=result,
        zip_path=zip_path,
        theme=theme,
        cv_report=cv_report,
        watermark_text=watermark_text,
        include_logo=include_logo,
        target_field=target_field,
    )
