# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Publication-grade perceptual ramps, WHO/EU AQI bands, directional arrows, and 2.5D styling."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING, Optional, Sequence

import numpy as np
from qgis.core import (
    Qgis,
    Qgs25DRenderer,
    QgsCategorizedSymbolRenderer,
    QgsClassificationEqualInterval,
    QgsClassificationJenks,
    QgsClassificationLogarithmic,
    QgsClassificationMethod,
    QgsClassificationQuantile,
    QgsColorRamp,
    QgsExpressionContextUtils,
    QgsFeatureRequest,
    QgsFillSymbol,
    QgsGradientColorRamp,
    QgsGradientStop,
    QgsGraduatedSymbolRenderer,
    QgsLineSymbol,
    QgsMarkerLineSymbolLayer,
    QgsMarkerSymbol,
    QgsMessageLog,
    QgsPalLayerSettings,
    QgsProperty,
    QgsRenderContext,
    QgsRendererCategory,
    QgsRendererRange,
    QgsSimpleFillSymbolLayer,
    QgsSimpleLineSymbolLayer,
    QgsSimpleMarkerSymbolLayer,
    QgsSimpleMarkerSymbolLayerBase,
    QgsSingleSymbolRenderer,
    QgsStyle,
    QgsSymbolLayer,
    QgsTextBackgroundSettings,
    QgsTextFormat,
    QgsUnitTypes,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QSizeF
from qgis.PyQt.QtGui import QColor, QFont

from ..core.geodesy import MetricProjector, is_valid_lon_lat
from ..core.models import MergedRecord, MergeResult
from .compat import (
    BRUSH_SOLID,
    CAP_ROUND,
    JOIN_ROUND,
    LOG_TAG,
    PEN_DASH,
    PEN_SOLID,
    ensure_gpkg_delete_journal_mode,
    extract_gpkg_path,
    is_layer_alive,
    save_layer_default_style,
)

if TYPE_CHECKING:
    from .layers import LayerBundle

SUPPORTED_COLOR_RAMPS: list[str] = [
    "Viridis",
    "Cividis",
    "Inferno",
    "Magma",
    "Plasma",
    "Turbo",
    "YlOrRd",
    "Spectral",
    "RdYlBu",
    "Spectral (Reversed)",
    "RdYlBu (Reversed)",
]

SUPPORTED_CLASSIFICATIONS: list[str] = [
    "Quantile",
    "Auto (Recommended)",
    "Natural Breaks",
    "Equal Interval",
    "Logarithmic",
]

try:
    from qgis.core import QgsSimpleLineCallout
except ImportError:  # pragma: no cover
    QgsSimpleLineCallout = None  # type: ignore[assignment,misc]

OKABE_ITO_PALETTE: tuple[str, ...] = (
    "#0072B2",
    "#D55E00",
    "#009E73",
    "#CC79A7",
    "#E69F00",
    "#56B4E9",
    "#F0E442",
    "#334155",
)

HUMAN_CATEGORY_TAXONOMY: dict[str, tuple[str, str]] = {
    "exact_match": ("Exact GNSS Fix (≤5 s)", "#0072B2"),
    "dwell_cluster": ("Stationary Stay-Hub Centroid", "#009E73"),
    "dwell_hold": ("Stationary Stay-Hub Hold", "#009E73"),
    "offline_hmm_network": ("Street-Network Map-Matched (HMM)", "#D55E00"),
    "hmm_local_network": ("Street-Network Map-Matched (HMM)", "#D55E00"),
    "hmm_osrm_network": ("Street-Network Routed (OSM)", "#D55E00"),
    "online_osrm_network": ("Street-Network Routed (OSM)", "#D55E00"),
    "auto_osm_network": ("Street-Network Routed (Auto OSM)", "#D55E00"),
    "hmm_rail_surface": ("Surface Rail / Tram Corridor (HMM)", "#0284C7"),
    "hmm_rail_underground": ("Underground Metro / Rail Tunnel", "#7C3AED"),
    "turn_damped_pchip": ("Turn-Damped PCHIP Trajectory", "#CC79A7"),
    "transit_interpolated": ("Reconstructed Street Transit", "#CC79A7"),
    "kalman_rts": ("Adaptive Kalman–RTS Smoother", "#56B4E9"),
    "corridor_metro": ("Rapid-Transit Bridged Corridor", "#E69F00"),
    "linear_baseline": ("Metric Linear Interpolation", "#334155"),
    "linear_fallback": ("Metric Linear Fallback", "#334155"),
    "boundary_anchor_hold": ("Boundary Anchor Hold", "#64748B"),
    "boundary_hold": ("Boundary Anchor Hold", "#64748B"),
    "stationary": ("Stationary Microenvironment", "#009E73"),
    "walking": ("Pedestrian Walking", "#0072B2"),
    "cycling": ("Cycling / Micro-Mobility", "#D55E00"),
    "driving": ("Urban Vehicular Transit", "#CC79A7"),
    "rapid_transit": ("Rail / Rapid Transit", "#E69F00"),
    "unknown": ("Unclassified Regime", "#64748B"),
}


def humanize_category_token(token: str) -> str:
    """Convert raw pipeline snake_case tokens into publication-grade human labels."""
    raw = str(token or "").strip()
    if not raw:
        return "Unclassified"
    entry = HUMAN_CATEGORY_TAXONOMY.get(raw.lower())
    if entry is not None:
        return entry[0]
    return raw.replace("_", " ").strip().title()


def format_publication_field_title(field_name: str) -> str:
    """Format raw CSV/schema field identifiers into publication-grade display titles."""
    raw = str(field_name or "").strip()
    if not raw:
        return "Trajectory Exposure"
    low = raw.lower()
    categorical_titles = {
        "location_method": "Trajectory Reconstruction Method",
        "movement_mode": "Travel & Mobility Mode",
        "dominant_mode": "Dominant Travel Mode",
        "regime": "Spatiotemporal Sampling Regime",
        "confidence_score": "Positional Confidence Score (%)",
        "uncertainty_radius_95_m": "95% Positional Uncertainty (m)",
        "speed_mps": "Movement Speed (m/s)",
    }
    if low in categorical_titles:
        return categorical_titles[low]
    if "aqi" in low:
        return raw.replace("pm 2.5", "PM₂.₅").replace("pm 10", "PM₁₀").replace("pm 1", "PM₁")
    m_lbl, u_lbl = _short_metric_label_and_unit(raw)
    if m_lbl and u_lbl:
        return f"{m_lbl} ({u_lbl})"
    return raw.replace("ug/m3", "µg/m³")


def format_points_layer_display_name(field_name: str) -> str:
    """Return a clear QGIS layer tree title reflecting the active visualized field."""
    raw = str(field_name or "").strip()
    if not raw:
        return "Sensor Measurements"
    low = raw.lower()
    direct_layer_titles = {
        "regime": "Sampling Regime Classification",
        "confidence_score": "Positional Confidence Score (%)",
        "location_method": "Trajectory Reconstruction Method",
        "movement_mode": "Travel & Mobility Mode",
        "dominant_mode": "Dominant Travel Mode",
        "uncertainty_radius_95_m": "95% Positional Uncertainty (m)",
        "speed_mps": "Movement Speed (m/s)",
    }
    if low in direct_layer_titles:
        return direct_layer_titles[low]
    return f"Sensor Measurements — {format_publication_field_title(raw)}"


def resolve_category_color_and_label(token: str, fallback_idx: int = 0) -> tuple[QColor, str]:
    """Return deterministic Okabe-Ito color and human display label across all layers."""
    raw = str(token or "").strip()
    entry = HUMAN_CATEGORY_TAXONOMY.get(raw.lower())
    if entry is not None:
        return QColor(entry[1]), entry[0]
    col_hex = OKABE_ITO_PALETTE[fallback_idx % len(OKABE_ITO_PALETTE)]
    lbl = raw.replace("_", " ").strip().title() if "_" in raw else (raw or "Category")
    return QColor(col_hex), lbl


def is_recognized_health_pollutant(field_name: str) -> bool:
    """Return True when field_name matches a recognized WHO 2021 / EU AQI environmental pollutant."""
    low = str(field_name or "").strip().lower()
    if not low or low in _CATEGORICAL_FIELDS or low == "confidence_score":
        return False
    if any(
        tok in low
        for tok in (
            "pm 2.5",
            "pm2.5",
            "pm2,5",
            "pm 10",
            "pm10",
            "pm 1",
            "pm1",
            "no2",
            "o3",
            "ozone",
            "so2",
            "voc",
            "aqi",
        )
    ):
        return True
    return bool(_CO_WORD_RE.search(low))


_WHO_SIX_BAND_COLORS: tuple[str, ...] = (
    "#10b981",  # Good / AQG Compliant
    "#84cc16",  # Low / IT-4
    "#eab308",  # Moderate / IT-3
    "#f97316",  # Elevated / IT-2
    "#ef4444",  # High / IT-1
    "#7e22ce",  # Exceedance / Hazardous
)

_FALLBACK_RAMP_STOPS: dict[str, tuple[str, str, tuple[tuple[float, str], ...]]] = {
    "Viridis": (
        "#440154",
        "#fde725",
        ((0.25, "#3b528b"), (0.50, "#21918c"), (0.75, "#5ec962")),
    ),
    "Cividis": (
        "#00204d",
        "#ffea46",
        ((0.25, "#414d6b"), (0.50, "#7c7b78"), (0.75, "#bbaa68")),
    ),
    "Inferno": (
        "#000004",
        "#fcffa4",
        ((0.25, "#57106e"), (0.50, "#bc3754"), (0.75, "#f98e09")),
    ),
    "Magma": (
        "#000004",
        "#fcfdbf",
        ((0.25, "#51127c"), (0.50, "#b73779"), (0.75, "#fb8761")),
    ),
    "Plasma": (
        "#0d0887",
        "#f0f921",
        ((0.25, "#7e03a8"), (0.50, "#cc4778"), (0.75, "#f89540")),
    ),
    "Turbo": (
        "#30123b",
        "#7a0403",
        ((0.25, "#28bbec"), (0.50, "#a2fc3c"), (0.75, "#fb8022")),
    ),
    "YlOrRd": (
        "#fed976",
        "#bd0026",
        ((0.33, "#feb24c"), (0.66, "#fd8d3c"), (0.85, "#f03b20")),
    ),
    "Spectral": (
        "#d7191c",
        "#2b83ba",
        ((0.25, "#fdae61"), (0.50, "#ffffbf"), (0.75, "#abdda4")),
    ),
    "RdYlBu": (
        "#d7191c",
        "#2c7bb6",
        ((0.25, "#fdae61"), (0.50, "#ffffbf"), (0.75, "#abd9e9")),
    ),
}

_CATEGORICAL_FIELDS: frozenset[str] = frozenset(
    {"location_method", "regime", "movement_mode", "dominant_mode"}
)
_CO_WORD_RE = re.compile(r"(?:^|[^a-z])co(?:$|[^a-z0-9])")


def _prop_enum(name: str) -> object:
    prop_ns = getattr(QgsSymbolLayer, "Property", None)
    if prop_ns is not None and hasattr(prop_ns, name):
        return getattr(prop_ns, name)
    return getattr(QgsSymbolLayer, name)


def _quote_ident(col_name: str) -> str:
    escaped = str(col_name).replace('"', '""')
    return f'"{escaped}"'


def _build_fallback_gradient(name: str) -> QgsGradientColorRamp:
    spec = _FALLBACK_RAMP_STOPS.get(name, _FALLBACK_RAMP_STOPS["Viridis"])
    c_start, c_end, mid_stops = spec
    stops = [QgsGradientStop(pos, QColor(hex_col)) for pos, hex_col in mid_stops]
    return QgsGradientColorRamp(QColor(c_start), QColor(c_end), False, stops)


def resolve_color_ramp(ramp_name: str = "Viridis") -> QgsColorRamp:
    """Resolve a cloned QgsColorRamp from QgsStyle.defaultStyle(), handling '(Reversed)' / '_r'."""
    raw = str(ramp_name or "Viridis").strip()
    if not raw:
        raw = "Viridis"

    reverse = False
    low = raw.lower()
    if "(reversed)" in low:
        reverse = True
        idx = low.find("(reversed)")
        base = raw[:idx].strip()
    elif low.endswith("_r") and len(raw) > 2:
        reverse = True
        base = raw[:-2].strip()
    else:
        base = raw

    if base.lower() == "ylorrd":
        # Use calibrated #fed976 -> #bd0026 ramp so lowest class never washes out on white paper (#ffffb2)
        cloned: QgsColorRamp = _build_fallback_gradient("YlOrRd")
        if reverse:
            cloned.invert()
        return cloned

    style = QgsStyle.defaultStyle()
    found_ramp: Optional[QgsColorRamp] = None
    if style is not None:
        found_ramp = style.colorRamp(base)
        if found_ramp is None:
            base_low = base.lower()
            for candidate in style.colorRampNames():
                if candidate.lower() == base_low:
                    found_ramp = style.colorRamp(candidate)
                    break

    if found_ramp is not None:
        cloned = found_ramp.clone()
    else:
        matched_key = "Viridis"
        found_fallback = False
        for key in _FALLBACK_RAMP_STOPS:
            if key.lower() == base.lower():
                matched_key = key
                found_fallback = True
                break
        if not found_fallback:
            QgsMessageLog.logMessage(
                f"Unrecognized color ramp {ramp_name!r}; falling back to 'Viridis'.",
                LOG_TAG,
                Qgis.MessageLevel.Warning,
            )
        cloned = _build_fallback_gradient(matched_key)

    if reverse:
        cloned.invert()
    return cloned


def _finalize_semantic_bands(
    thresholds: Sequence[float],
    labels: Sequence[str],
    colors: Sequence[str],
    values: Sequence[float],
) -> list[tuple[float, float, str, str]]:
    finite = [float(v) for v in values if math.isfinite(float(v))]
    min_v = min(finite) if finite else 0.0
    max_v = max(finite) if finite else float(thresholds[-1])

    low_0 = min(float(thresholds[0]), min_v)
    high_last = max(float(thresholds[-1]) * 1.25, max_v, float(thresholds[-1]) + 1.0)

    bounds = [low_0, *[float(t) for t in thresholds[1:]], high_last]
    out: list[tuple[float, float, str, str]] = []
    n_tiers = min(len(labels), len(colors), len(bounds) - 1)
    for idx in range(n_tiers):
        lo = bounds[idx]
        hi = max(lo, bounds[idx + 1])
        out.append((lo, hi, colors[idx], labels[idx]))
    return out


def resolve_who_aqi_bands(
    field_name: str,
    values: Sequence[float],
) -> list[tuple[float, float, str, str]]:
    """Return WHO 2021 AQG / EU & Plume AQI semantic bands (low, high, hex_color, label)."""
    key = str(field_name or "").strip().lower()
    compact = re.sub(r"[^a-z0-9.]+", "", key)
    finite = sorted(float(v) for v in values if math.isfinite(float(v)))

    if "aqi" in key:
        return _finalize_semantic_bands(
            thresholds=(0.0, 20.0, 50.0, 100.0, 150.0, 250.0),
            labels=(
                "0 - 20 (Good / WHO AQG)",
                "20 - 50 (Moderate)",
                "50 - 100 (Elevated / High)",
                "100 - 150 (Very High)",
                "150 - 250 (Extreme)",
                "250+ (Hazardous)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "pm2.5" in compact or "pm25" in compact:
        return _finalize_semantic_bands(
            thresholds=(0.0, 5.0, 10.0, 15.0, 25.0, 35.0),
            labels=(
                "0 - 5 ug/m3 (WHO Annual AQG)",
                "5 - 10 ug/m3 (WHO IT-4)",
                "10 - 15 ug/m3 (WHO 24h AQG / IT-3)",
                "15 - 25 ug/m3 (WHO IT-2)",
                "25 - 35 ug/m3 (WHO IT-1)",
                "35+ ug/m3 (> WHO IT-1 Ref.)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "pm10" in compact:
        return _finalize_semantic_bands(
            thresholds=(0.0, 15.0, 20.0, 30.0, 45.0, 70.0),
            labels=(
                "0 - 15 ug/m3 (WHO Annual AQG)",
                "15 - 20 ug/m3 (WHO IT-4)",
                "20 - 30 ug/m3 (WHO IT-3)",
                "30 - 45 ug/m3 (WHO 24h AQG)",
                "45 - 70 ug/m3 (WHO IT-1)",
                "70+ ug/m3 (> WHO IT-1 Ref.)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "pm1" in compact:
        return _finalize_semantic_bands(
            thresholds=(0.0, 3.0, 7.0, 12.0, 20.0, 30.0),
            labels=(
                "0 - 3 ug/m3 (Clean Sub-Micron)",
                "3 - 7 ug/m3 (Low)",
                "7 - 12 ug/m3 (Moderate)",
                "12 - 20 ug/m3 (Elevated)",
                "20 - 30 ug/m3 (High)",
                "30+ ug/m3 (Very High)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "no2" in compact:
        if "ppb" in key:
            return _finalize_semantic_bands(
                thresholds=(0.0, 5.3, 13.3, 26.6, 53.2, 106.4),
                labels=(
                    "0 - 5.3 ppb (WHO Annual AQG)",
                    "5.3 - 13.3 ppb (WHO 24h AQG)",
                    "13.3 - 26.6 ppb (WHO IT-2)",
                    "26.6 - 53.2 ppb (Elevated)",
                    "53.2 - 106.4 ppb (WHO 1h AQG)",
                    "106.4+ ppb (> WHO 1h AQG Ref.)",
                ),
                colors=_WHO_SIX_BAND_COLORS,
                values=finite,
            )
        return _finalize_semantic_bands(
            thresholds=(0.0, 10.0, 25.0, 50.0, 100.0, 200.0),
            labels=(
                "0 - 10 ug/m3 (WHO Annual AQG)",
                "10 - 25 ug/m3 (WHO 24h AQG)",
                "25 - 50 ug/m3 (WHO IT-2)",
                "50 - 100 ug/m3 (Elevated)",
                "100 - 200 ug/m3 (WHO 1h AQG)",
                "200+ ug/m3 (> WHO 1h AQG Ref.)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "o3" in compact or "ozone" in compact:
        if "ppb" in key:
            return _finalize_semantic_bands(
                thresholds=(0.0, 30.0, 50.0, 60.0, 80.0, 100.0),
                labels=(
                    "0 - 30 ppb (Background)",
                    "30 - 50 ppb (WHO 8h AQG)",
                    "50 - 60 ppb (WHO IT-2)",
                    "60 - 80 ppb (WHO IT-1)",
                    "80 - 100 ppb (High)",
                    "100+ ppb (Exceedance)",
                ),
                colors=_WHO_SIX_BAND_COLORS,
                values=finite,
            )
        return _finalize_semantic_bands(
            thresholds=(0.0, 60.0, 100.0, 120.0, 160.0, 200.0),
            labels=(
                "0 - 60 ug/m3 (Background)",
                "60 - 100 ug/m3 (WHO 8h AQG)",
                "100 - 120 ug/m3 (WHO IT-2)",
                "120 - 160 ug/m3 (WHO IT-1)",
                "160 - 200 ug/m3 (High)",
                "200+ ug/m3 (Exceedance)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "so2" in compact:
        if "ppb" in key:
            return _finalize_semantic_bands(
                thresholds=(0.0, 8.0, 15.0, 20.0, 48.0, 75.0),
                labels=(
                    "0 - 8 ppb (Clean)",
                    "8 - 15 ppb (WHO 24h AQG)",
                    "15 - 20 ppb (WHO IT-2)",
                    "20 - 48 ppb (WHO IT-1)",
                    "48 - 75 ppb (High)",
                    "75+ ppb (Exceedance)",
                ),
                colors=_WHO_SIX_BAND_COLORS,
                values=finite,
            )
        return _finalize_semantic_bands(
            thresholds=(0.0, 20.0, 40.0, 50.0, 125.0, 200.0),
            labels=(
                "0 - 20 ug/m3 (Clean)",
                "20 - 40 ug/m3 (WHO 24h AQG)",
                "40 - 50 ug/m3 (WHO IT-2)",
                "50 - 125 ug/m3 (WHO IT-1)",
                "125 - 200 ug/m3 (High)",
                "200+ ug/m3 (Exceedance)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if _CO_WORD_RE.search(key) and "voc" not in compact and "score" not in compact:
        if "ppm" in key:
            return _finalize_semantic_bands(
                thresholds=(0.0, 1.0, 3.5, 6.0, 9.0, 15.0),
                labels=(
                    "0 - 1.0 ppm (Clean)",
                    "1.0 - 3.5 ppm (WHO 24h AQG)",
                    "3.5 - 6.0 ppm (Moderate)",
                    "6.0 - 9.0 ppm (WHO 8h AQG)",
                    "9.0 - 15.0 ppm (High)",
                    "15.0+ ppm (Exceedance)",
                ),
                colors=_WHO_SIX_BAND_COLORS,
                values=finite,
            )
        return _finalize_semantic_bands(
            thresholds=(0.0, 1.0, 4.0, 7.0, 10.0, 20.0),
            labels=(
                "0 - 1 mg/m3 (Clean)",
                "1 - 4 mg/m3 (WHO 24h AQG)",
                "4 - 7 mg/m3 (WHO IT-1)",
                "7 - 10 mg/m3 (WHO 8h AQG)",
                "10 - 20 mg/m3 (High)",
                "20+ mg/m3 (Exceedance)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if "voc" in compact or "tvoc" in compact:
        return _finalize_semantic_bands(
            thresholds=(0.0, 65.0, 220.0, 660.0, 1430.0, 2200.0),
            labels=(
                "0 - 65 ppb (Clean IAQ)",
                "65 - 220 ppb (Good)",
                "220 - 660 ppb (Moderate)",
                "660 - 1430 ppb (Poor)",
                "1430 - 2200 ppb (Very Poor)",
                "2200+ ppb (Severe)",
            ),
            colors=_WHO_SIX_BAND_COLORS,
            values=finite,
        )

    if key == "confidence_score":
        min_c = min([0.0, *finite])
        max_c = max([100.0, *finite])
        return [
            (min_c, 20.0, "#ef4444", "0 - 20 (Very Low Confidence)"),
            (20.0, 40.0, "#f97316", "20 - 40 (Low Confidence)"),
            (40.0, 60.0, "#eab308", "40 - 60 (Moderate Confidence)"),
            (60.0, 80.0, "#84cc16", "60 - 80 (High Confidence)"),
            (80.0, max_c, "#10b981", "80 - 100 (Very High Confidence)"),
        ]

    if not finite:
        return [(0.0, 1.0, "#10b981", "No valid data")]

    min_v = finite[0]
    max_v = finite[-1]
    if min_v == max_v or math.isclose(min_v, max_v, rel_tol=1e-12, abs_tol=0.0):
        return [(min_v, max_v, "#10b981", _format_scalar_value(min_v))]

    span = max(1e-300, max_v - min_v)
    tol = _compute_break_tol(min_v, max_v)
    n_unique = _count_scale_distinct(finite, tol)

    arr = np.asarray(finite, dtype=np.float64)
    raw_qs = [
        float(np.percentile(arr, 25.0)),
        float(np.percentile(arr, 50.0)),
        float(np.percentile(arr, 75.0)),
        float(np.percentile(arr, 90.0)),
    ]
    dedup_breaks: list[float] = [float(min_v)]
    for qv in raw_qs:
        if dedup_breaks[-1] + tol < qv < max_v - tol:
            dedup_breaks.append(qv)
    dedup_breaks.append(float(max_v))

    if len(dedup_breaks) == 2 and n_unique >= 2:
        tail_vals = [v for v in finite if v > min_v + tol]
        if _count_scale_distinct(tail_vals, tol) >= 2:
            arr_tail = np.asarray(tail_vals, dtype=np.float64)
            rebuilt = [float(min_v)]
            for qv in np.percentile(arr_tail, (0.0, 33.3, 66.7, 100.0)):
                fq = float(qv)
                if rebuilt[-1] + tol < fq < max_v - tol:
                    rebuilt.append(fq)
            rebuilt.append(float(max_v))
            if len(rebuilt) > len(dedup_breaks):
                dedup_breaks = rebuilt
        if len(dedup_breaks) == 2:
            mid = 0.5 * (min_v + max_v)
            if min_v + tol < mid < max_v - tol:
                dedup_breaks = [float(min_v), float(mid), float(max_v)]

    s_breaks = _format_graduated_breaks(dedup_breaks, span)
    tier_names = ("Very Low", "Low", "Moderate", "High", "Extreme")
    tier_colors = ("#10b981", "#84cc16", "#eab308", "#f97316", "#ef4444")
    bands: list[tuple[float, float, str, str]] = []
    for idx in range(len(dedup_breaks) - 1):
        lo = dedup_breaks[idx]
        hi = dedup_breaks[idx + 1]
        c_idx = min(idx, len(tier_colors) - 1)
        bands.append(
            (lo, hi, tier_colors[c_idx], f"{s_breaks[idx]} - {s_breaks[idx + 1]} ({tier_names[c_idx]})")
        )
    return bands


def _select_classification_method(
    classification: str,
    values: Sequence[float],
) -> QgsClassificationMethod:
    norm = str(classification or "Quantile").strip().lower()
    finite = [float(v) for v in values if math.isfinite(float(v))]
    max_v = max(finite) if finite else 0.0

    def _make_log_or_quantile() -> QgsClassificationMethod:
        if max_v <= 0.0:
            return QgsClassificationQuantile()
        log_method = QgsClassificationLogarithmic()
        log_method.setParameterValues(
            {"ZERO_NEG_VALUES_HANDLE": QgsClassificationLogarithmic.PrependBreak}
        )
        return log_method

    if norm in {"quantile", "quantiles"}:
        return QgsClassificationQuantile()
    if norm in {"natural breaks", "natural_breaks", "jenks", "natural breaks (jenks)"}:
        return QgsClassificationJenks()
    if norm in {"equal interval", "equal_interval", "equal"}:
        return QgsClassificationEqualInterval()
    if norm in {"logarithmic", "log", "geometric"}:
        return _make_log_or_quantile()
    if norm in {"auto", "auto (recommended)", "recommended"}:
        pos = [v for v in finite if v > 0.0]
        if len(pos) >= 12:
            arr_pos = np.asarray(pos, dtype=np.float64)
            med = float(np.median(arr_pos))
            p95 = float(np.percentile(arr_pos, 95.0))
            min_pos = float(np.min(arr_pos))
            max_pos = float(np.max(arr_pos))
            if med > 0.0 and (p95 / med) > 4.0 and (max_pos / max(min_pos, 1e-6)) > 25.0:
                return _make_log_or_quantile()
        if len(finite) >= 12:
            return QgsClassificationJenks()
        return QgsClassificationQuantile()

    return QgsClassificationQuantile()


def _extract_finite_column_values(layer: QgsVectorLayer, col_name: str) -> list[float]:
    idx = layer.fields().indexFromName(col_name)
    if idx < 0:
        return []
    vals: list[float] = []
    for feat in layer.getFeatures():
        raw = feat.attribute(idx)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            fval = float(raw)
            if math.isfinite(fval):
                vals.append(fval)
        elif isinstance(raw, str):
            txt = raw.strip()
            if txt:
                try:
                    fval = float(txt)
                except ValueError:
                    fval = math.nan
                if math.isfinite(fval):
                    vals.append(fval)
    return vals


def _extract_distinct_categories(layer: QgsVectorLayer, col_name: str) -> list[str]:
    idx = layer.fields().indexFromName(col_name)
    if idx < 0:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for feat in layer.getFeatures():
        raw = feat.attribute(idx)
        if raw is None:
            continue
        sval = str(raw).strip()
        if sval and sval.lower() != "null" and sval not in seen:
            seen.add(sval)
            ordered.append(sval)
    return ordered


_SURFACE_RESERVED_METRIC_COLS_LOWER: frozenset[str] = frozenset(
    {"value", "mean_value", "median_value", "p95_value", "max_value"}
)


def _unicode_field_slug(text: str) -> str:
    return re.sub(r"\W+", "_", str(text or "").strip().lower()).strip("_")


def _build_unambiguous_map(pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    ambiguous: set[str] = set()
    for key, target in pairs:
        if not key or key in ambiguous:
            continue
        if key in out and out[key] != target:
            ambiguous.add(key)
            del out[key]
        else:
            out[key] = target
    return out


def parse_layer_field_col_map(layer: Optional[QgsVectorLayer]) -> dict[str, str]:
    """Parse persisted logical-field -> layer-column JSON map from customProperty('edi/field_col_map')."""
    if not is_layer_alive(layer) or not isinstance(layer, QgsVectorLayer):
        return {}
    raw = layer.customProperty("edi/field_col_map", "")
    if not raw or not isinstance(raw, str):
        return {}
    parsed: object = None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = None
    if not isinstance(parsed, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in parsed.items()
        if isinstance(k, str) and isinstance(v, str) and k and v
    }


def _resolve_layer_metric_field(
    layer: QgsVectorLayer,
    requested_field: str,
    fallback_candidates: Sequence[str] = (),
) -> Optional[str]:
    names = list(layer.fields().names())
    if not names:
        return None
    names_set = set(names)

    raw_map_prop = layer.customProperty("edi/field_col_map", None)
    has_field_col_map = raw_map_prop is not None and str(raw_map_prop).strip() != ""
    field_col_map = parse_layer_field_col_map(layer)
    is_edi_surface = bool(layer.customProperty("surface_mode", ""))
    col_to_logical: dict[str, str] = {
        v: k for k, v in field_col_map.items() if v in names_set
    }

    cand_pairs: list[tuple[str, str]] = [
        (k, v) for k, v in field_col_map.items() if v in names_set
    ]
    for n in names:
        if n in col_to_logical:
            continue
        if is_edi_surface and has_field_col_map and n.lower() in _SURFACE_RESERVED_METRIC_COLS_LOWER:
            continue
        cand_pairs.append((n, n))

    lower_map = _build_unambiguous_map([(k.lower(), v) for k, v in cand_pairs])
    slug_map = _build_unambiguous_map([(_unicode_field_slug(k), v) for k, v in cand_pairs])

    def _is_direct_unowned_col(col_cand: str, allow_reserved_surface: bool = False) -> bool:
        if col_cand not in names_set:
            return False
        owner = col_to_logical.get(col_cand)
        if owner is not None and owner != col_cand:
            return False
        if (
            not allow_reserved_surface
            and is_edi_surface
            and has_field_col_map
            and col_cand.lower() in _SURFACE_RESERVED_METRIC_COLS_LOWER
            and col_cand not in field_col_map
        ):
            return False
        return True

    req = str(requested_field or "").strip()
    if req:
        if req in field_col_map and field_col_map[req] in names_set:
            return field_col_map[req]
        if _is_direct_unowned_col(req) and (req not in col_to_logical or col_to_logical[req] == req):
            return req
        mean_req = f"mean_{req}"
        if _is_direct_unowned_col(mean_req):
            return mean_req

        if req not in field_col_map:
            if req == "confidence_score" and _is_direct_unowned_col("mean_confidence"):
                return "mean_confidence"
            if req == "uncertainty_radius_95_m" and _is_direct_unowned_col("mean_uncertainty_m"):
                return "mean_uncertainty_m"
            if req == "speed_mps" and _is_direct_unowned_col("mean_speed_mps"):
                return "mean_speed_mps"
            if req == "movement_mode" and is_edi_surface and _is_direct_unowned_col("dominant_mode"):
                return "dominant_mode"

        req_low = req.lower()
        if req_low in lower_map:
            return lower_map[req_low]
        mean_low = f"mean_{req_low}"
        if mean_low in lower_map:
            return lower_map[mean_low]

        req_slug = _unicode_field_slug(req)
        if req_slug:
            if req_slug in slug_map:
                return slug_map[req_slug]
            mean_slug = f"mean_{req_slug}"
            if mean_slug in slug_map:
                return slug_map[mean_slug]

    for cand in fallback_candidates:
        if cand in field_col_map and field_col_map[cand] in names_set:
            return field_col_map[cand]
        if _is_direct_unowned_col(cand, allow_reserved_surface=True):
            return cand
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def _is_field_categorical(
    layer: QgsVectorLayer,
    col_name: str,
    result: MergeResult,
) -> bool:
    if col_name in _CATEGORICAL_FIELDS:
        return True
    if result.field_types.get(col_name) in {"string", "bool"}:
        return True
    idx = layer.fields().indexFromName(col_name)
    if idx >= 0:
        qfield = layer.fields().at(idx)
        if not qfield.isNumeric():
            return True
    return False


@dataclass(frozen=True)
class StationaryHubSummary:
    """Consolidated summary of a multi-record stationary stay hub for 2D map visualization."""

    hub_rank: int
    rep_source_row: int
    record_count: int
    duration_seconds: float
    latitude: float
    longitude: float
    east_m: float
    north_m: float
    mean_value: Optional[float]
    max_value: Optional[float]
    member_source_rows: tuple[int, ...]


def _extract_rec_metric_float(rec: MergedRecord, field_name: str) -> Optional[float]:
    if field_name in rec.numeric_values:
        val = rec.numeric_values.get(field_name)
        if val is not None and math.isfinite(float(val)):
            return float(val)
    if field_name == "confidence_score":
        return float(rec.confidence_score)
    if field_name == "uncertainty_radius_95_m" and rec.uncertainty_radius_95_m is not None:
        fv = float(rec.uncertainty_radius_95_m)
        return fv if math.isfinite(fv) else None
    if field_name == "speed_mps" and rec.speed_mps is not None:
        fv = float(rec.speed_mps)
        return fv if math.isfinite(fv) else None
    raw = rec.values.get(field_name)
    if raw is not None and str(raw).strip():
        try:
            fv = float(str(raw).strip())
        except ValueError:
            return None
        return fv if math.isfinite(fv) else None
    return None


def summarize_stationary_hubs(
    result: MergeResult,
    active_field: str = "",
    merge_radius_m: float = 45.0,
    min_records: int = 10,
) -> list[StationaryHubSummary]:
    """Consolidate co-located stationary records into proportional dwell hubs with duration & avg/peak."""
    stat_recs = [
        rec
        for rec in result.records
        if rec.latitude is not None
        and rec.longitude is not None
        and is_valid_lon_lat(float(rec.longitude), float(rec.latitude))
        and (
            rec.regime == "dwell_hold"
            or (rec.movement_mode == "stationary" and rec.dwell_cluster_id is not None)
        )
    ]
    if len(stat_recs) < min_records:
        return []

    coords = [
        (float(r.latitude), float(r.longitude))
        for r in stat_recs
        if r.latitude is not None and r.longitude is not None
    ]
    projector = MetricProjector.from_coordinates(coords)
    lats = [c[0] for c in coords]
    lons = [c[1] for c in coords]
    east_arr, north_arr = projector.forward_many(lats, lons)

    # Pass 1: greedy metric hub seeding within merge_radius_m
    centers: list[list[float]] = []  # [sum_e, sum_n, count]
    for idx in range(len(stat_recs)):
        ev = float(east_arr[idx])
        nv = float(north_arr[idx])
        best_j = -1
        best_d = merge_radius_m + 1.0
        for j, c_info in enumerate(centers):
            ce = c_info[0] / c_info[2]
            cn = c_info[1] / c_info[2]
            dist = math.hypot(ev - ce, nv - cn)
            if dist <= merge_radius_m and dist < best_d:
                best_d = dist
                best_j = j
        if best_j >= 0:
            centers[best_j][0] += ev
            centers[best_j][1] += nv
            centers[best_j][2] += 1.0
        else:
            centers.append([ev, nv, 1.0])

    # Pass 2: assign every stationary record to nearest consolidated hub center
    final_centroids = [(c[0] / c[2], c[1] / c[2]) for c in centers]
    grouped: dict[int, list[tuple[float, float, MergedRecord]]] = {}
    for idx, rec in enumerate(stat_recs):
        ev = float(east_arr[idx])
        nv = float(north_arr[idx])
        best_j = min(
            range(len(final_centroids)),
            key=lambda j: math.hypot(ev - final_centroids[j][0], nv - final_centroids[j][1]),
        )
        grouped.setdefault(best_j, []).append((ev, nv, rec))

    qualifying = [
        items
        for items in grouped.values()
        if len(items) >= min_records
    ]
    if not qualifying:
        return []

    def _estimate_cluster_duration_s(
        cluster_items: Sequence[tuple[float, float, MergedRecord]],
    ) -> float:
        ordered_recs = sorted(
            (it[2] for it in cluster_items),
            key=lambda r: (r.timestamp, r.source_row),
        )
        total_s = 60.0
        for idx_k in range(1, len(ordered_recs)):
            dt_k = float(ordered_recs[idx_k].timestamp) - float(ordered_recs[idx_k - 1].timestamp)
            if 0.0 < dt_k <= 7200.0:
                total_s += dt_k
            elif dt_k > 7200.0:
                total_s += 60.0
        return total_s

    qualifying.sort(
        key=lambda items: (
            -round(_estimate_cluster_duration_s(items), 1),
            -len(items),
            min(it[2].timestamp for it in items),
        )
    )
    summaries: list[StationaryHubSummary] = []

    for rank, items in enumerate(qualifying, start=1):
        ordered_items = sorted(items, key=lambda it: (it[2].timestamp, it[2].source_row))
        recs = [it[2] for it in ordered_items]
        mean_e = float(np.mean([it[0] for it in ordered_items]))
        mean_n = float(np.mean([it[1] for it in ordered_items]))
        hub_lat, hub_lon = projector.to_wgs84(mean_e, mean_n)
        dur_s = _estimate_cluster_duration_s(ordered_items)

        scored_pairs = [
            (r, v)
            for r in recs
            for v in (_extract_rec_metric_float(r, active_field),)
            if v is not None
        ]
        if scored_pairs:
            vals_arr = np.asarray([p[1] for p in scored_pairs], dtype=np.float64)
            mean_v: Optional[float] = float(np.mean(vals_arr))
            max_v: Optional[float] = float(np.max(vals_arr))
            rep_rec = min(
                scored_pairs,
                key=lambda p: (abs(p[1] - float(mean_v)), p[0].source_row),
            )[0]
        else:
            mean_v = None
            max_v = None
            rep_rec = recs[len(recs) // 2]

        summaries.append(
            StationaryHubSummary(
                hub_rank=rank,
                rep_source_row=int(rep_rec.source_row),
                record_count=len(recs),
                duration_seconds=dur_s,
                latitude=float(hub_lat),
                longitude=float(hub_lon),
                east_m=mean_e,
                north_m=mean_n,
                mean_value=mean_v,
                max_value=max_v,
                member_source_rows=tuple(int(r.source_row) for r in recs),
            )
        )
    return summaries


def _format_clean_metric_number(val: float) -> str:
    """Format scalar values without fabricated .00 precision on integer sensor channels."""
    fval = float(val)
    if not math.isfinite(fval) or abs(fval) < 1e-9:
        return "0"
    if abs(fval - round(fval)) < 1e-6 and abs(fval) < 1e7:
        return f"{int(round(fval))}"
    if abs(fval) >= 100.0:
        return f"{fval:.1f}".rstrip("0").rstrip(".")
    if abs(fval) >= 1.0:
        return f"{fval:.1f}".rstrip("0").rstrip(".")
    return f"{fval:.2f}".rstrip("0").rstrip(".")


def _resolve_terminal_source_rows(
    result: MergeResult,
    reserved_rows: set[int],
) -> tuple[Optional[int], Optional[int], Optional[tuple[float, float]], Optional[tuple[float, float]]]:
    """Identify earliest (START) and latest (END) resolved trajectory source_rows without colliding with hub reps."""
    resolved = [
        rec
        for rec in result.records
        if rec.latitude is not None
        and rec.longitude is not None
        and is_valid_lon_lat(float(rec.longitude), float(rec.latitude))
    ]
    if len(resolved) < 12:
        return None, None, None, None
    ordered = sorted(resolved, key=lambda r: (float(r.timestamp), int(r.source_row)))

    start_row: Optional[int] = None
    start_ll: Optional[tuple[float, float]] = None
    for cand in ordered[:6]:
        sr = int(cand.source_row)
        if sr not in reserved_rows:
            start_row = sr
            start_ll = (float(cand.longitude), float(cand.latitude))  # type: ignore[arg-type]
            break

    end_row: Optional[int] = None
    end_ll: Optional[tuple[float, float]] = None
    used = set(reserved_rows)
    if start_row is not None:
        used.add(start_row)
    for cand in reversed(ordered[-6:]):
        sr = int(cand.source_row)
        if sr not in used:
            end_row = sr
            end_ll = (float(cand.longitude), float(cand.latitude))  # type: ignore[arg-type]
            break

    return start_row, end_row, start_ll, end_ll


def _select_badge_hubs(hubs: Sequence[StationaryHubSummary]) -> list[StationaryHubSummary]:
    top_hubs = list(hubs[:12])
    major_hubs = [
        h for h in top_hubs if h.record_count >= 25 and h.duration_seconds >= 1800.0
    ][:5]
    return major_hubs if major_hubs else [h for h in top_hubs if h.record_count >= 20][:4]


def format_stay_hub_schedule_entries(
    hubs: Sequence[StationaryHubSummary],
    active_field: str = "",
) -> list[dict[str, str]]:
    """Build decoded Stay-Hub schedule entries matching compact 'Stay 1..N' map badges."""
    badge_hubs = _select_badge_hubs(hubs)
    if not badge_hubs:
        return []
    metric_lbl, unit_lbl = _short_metric_label_and_unit(active_field)
    unit_suffix = f" {unit_lbl}" if unit_lbl and unit_lbl != "%" else unit_lbl
    entries: list[dict[str, str]] = []
    for h in badge_hubs:
        if h.duration_seconds >= 3600.0:
            dur_txt = f"{h.duration_seconds / 3600.0:.1f} hr"
        else:
            dur_txt = f"{max(1.0, h.duration_seconds / 60.0):.0f} min"
        code = f"Stay {h.hub_rank}"
        if h.mean_value is not None and h.max_value is not None:
            if unit_lbl == "%":
                stats_txt = f"Mean {h.mean_value:.0f}% | Max {h.max_value:.0f}%"
            else:
                mean_s = _format_clean_metric_number(h.mean_value)
                max_s = _format_clean_metric_number(h.max_value)
                stats_txt = f"Mean {mean_s} | Max {max_s}{unit_suffix}"
            detail = f"{dur_txt} ({h.record_count:,} pts) · {stats_txt}"
        else:
            detail = f"{dur_txt} ({h.record_count:,} pts)"
        entries.append(
            {
                "code": code,
                "duration": dur_txt,
                "readings": f"{h.record_count:,}",
                "metric": metric_lbl,
                "detail": detail,
                "rep_source_row": str(h.rep_source_row),
            }
        )
    return entries


def _build_hub_symbol_expressions(
    hubs: Sequence[StationaryHubSummary],
    has_regime: bool,
    has_source_row: bool,
    jitter_point_rows: Sequence[int] = (),
    terminal_rows: Sequence[int] = (),
) -> tuple[Optional[str], Optional[str]]:
    transit_sz = (
        "CASE WHEN coalesce(@map_scale, 5000) > 150000 THEN 2.25 "
        "ELSE clamp(1.45, scale_linear(coalesce(@map_scale, 5000), 1500, 35000, 2.35, 1.45), 2.35) END"
    )
    exact_sz = (
        "CASE WHEN coalesce(@map_scale, 5000) > 150000 THEN 2.55 "
        "ELSE clamp(1.70, scale_linear(coalesce(@map_scale, 5000), 1500, 35000, 2.65, 1.70), 2.65) END"
    )
    transit_sw = "clamp(0.14, scale_linear(coalesce(@map_scale, 5000), 1500, 35000, 0.28, 0.14), 0.28)"
    exact_sw = "clamp(0.18, scale_linear(coalesce(@map_scale, 5000), 1500, 35000, 0.38, 0.18), 0.38)"

    clean_term = [int(tr) for tr in terminal_rows if tr is not None]
    term_csv = ", ".join(str(tr) for tr in clean_term)

    if not has_source_row or not hubs:
        if not has_regime:
            if has_source_row and term_csv:
                return (
                    f'CASE WHEN "source_row" IS NULL THEN 2.20 '
                    f'WHEN "source_row" IN ({term_csv}) THEN 2.75 ELSE {transit_sz} END',
                    None,
                )
            return (
                f'CASE WHEN "source_row" IS NULL THEN 2.20 ELSE {transit_sz} END'
                if has_source_row
                else None,
                None,
            )
        term_sz_clause = f'WHEN "source_row" IN ({term_csv}) THEN 2.75 ' if (has_source_row and term_csv) else ""
        term_sw_clause = f'WHEN "source_row" IN ({term_csv}) THEN 0.45 ' if (has_source_row and term_csv) else ""
        return (
            f"CASE WHEN \"regime\" IS NULL THEN 2.20 "
            f"{term_sz_clause}"
            f"WHEN \"regime\" = 'exact_match' THEN {exact_sz} "
            f"WHEN \"regime\" = 'dwell_hold' THEN 2.15 ELSE {transit_sz} END",
            f"CASE WHEN \"regime\" IS NULL THEN 0.28 "
            f"{term_sw_clause}"
            f"WHEN \"regime\" = 'exact_match' THEN {exact_sw} ELSE {transit_sw} END",
        )

    top_hubs = list(hubs[:12])
    size_clauses: list[str] = ['WHEN "source_row" IS NULL THEN 2.20']
    rep_ids: list[str] = []
    rep_set: set[int] = set()
    for h in top_hubs:
        sz_mm = min(8.8, 4.5 + 1.02 * math.log10(max(10, h.record_count)))
        size_clauses.append(f'WHEN "source_row" = {h.rep_source_row} THEN {sz_mm:.2f}')
        rep_ids.append(str(h.rep_source_row))
        rep_set.add(int(h.rep_source_row))

    non_rep_terms = [tr for tr in clean_term if tr not in rep_set]
    non_rep_term_csv = ", ".join(str(tr) for tr in non_rep_terms)
    if non_rep_term_csv:
        size_clauses.append(f'WHEN "source_row" IN ({non_rep_term_csv}) THEN 2.75')

    # Suppress indoor/near-hub stacked points AND orphaned beads along suppressed indoor-jitter segments
    near_hub_predicates: list[str] = []
    for h in top_hubs[:8]:
        if h.record_count >= 25 and h.duration_seconds >= 1200.0:
            dlat = 88.0 / 110574.0
            dlon = 88.0 / max(20000.0, 111320.0 * math.cos(math.radians(h.latitude)))
            near_hub_predicates.append(
                f"(abs($y - {h.latitude:.6f}) <= {dlat:.6f} AND abs($x - {h.longitude:.6f}) <= {dlon:.6f})"
            )
    near_hub_sql = f" OR ({' OR '.join(near_hub_predicates)})" if near_hub_predicates else ""

    protected_set = rep_set | set(non_rep_terms)
    clean_jitter_rows = [int(sr) for sr in jitter_point_rows if int(sr) not in protected_set][:650]
    jitter_sql = (
        f" OR (\"source_row\" IN ({', '.join(str(sr) for sr in clean_jitter_rows)}))"
        if clean_jitter_rows
        else ""
    )

    term_sw_sql = f'WHEN "source_row" IN ({non_rep_term_csv}) THEN 0.46 ' if non_rep_term_csv else ""
    if has_regime:
        dwell_cond = f"(\"regime\" = 'dwell_hold'{near_hub_sql}{jitter_sql})"
        size_tail = (
            f"WHEN {dwell_cond} THEN CASE WHEN coalesce(@map_scale, 5000) > 750 THEN 0.0 ELSE 1.15 END "
            f"WHEN \"regime\" = 'exact_match' THEN {exact_sz} ELSE {transit_sz} END"
        )
        stroke_expr = (
            f"CASE WHEN \"source_row\" IS NULL THEN 0.28 "
            f"WHEN \"source_row\" IN ({', '.join(rep_ids)}) THEN 0.72 "
            f"{term_sw_sql}"
            f"WHEN {dwell_cond} THEN CASE WHEN coalesce(@map_scale, 5000) > 750 THEN 0.0 ELSE 0.16 END "
            f"WHEN \"regime\" = 'exact_match' THEN {exact_sw} ELSE {transit_sw} END"
        )
    else:
        size_tail = f"ELSE {transit_sz} END"
        stroke_expr = (
            f"CASE WHEN \"source_row\" IS NULL THEN 0.28 "
            f"WHEN \"source_row\" IN ({', '.join(rep_ids)}) THEN 0.72 "
            f"{term_sw_sql}ELSE {transit_sw} END"
        )

    size_expr = f"CASE {' '.join(size_clauses)} {size_tail}"
    return size_expr, stroke_expr


def _short_metric_label_and_unit(field_name: str) -> tuple[str, str]:
    raw = str(field_name or "").strip()
    low = raw.lower()
    if "pm 2.5" in low or "pm2.5" in low or "pm2,5" in low:
        return "PM₂.₅", "µg/m³"
    if "pm 10" in low or "pm10" in low:
        return "PM₁₀", "µg/m³"
    if "pm 1" in low or "pm1" in low:
        return "PM₁", "µg/m³"
    if "no2" in low:
        return "NO₂", "ppb" if "ppb" in low else ("µg/m³" if "ug" in low else "")
    if "voc" in low:
        return "VOC", "ppb" if "ppb" in low else ""
    if "aqi" in low:
        return raw.split("(")[0].strip() or "AQI", ""
    if low == "confidence_score":
        return "GPS Confidence", "%"
    if "(" in raw and raw.endswith(")"):
        name_part, unit_part = raw.rsplit("(", 1)
        clean_unit = unit_part[:-1].strip().replace("ug/m3", "µg/m³")
        return name_part.strip() or raw, clean_unit
    return raw or "Value", ""


def _apply_stationary_hub_order_and_labels(
    pts_layer: QgsVectorLayer,
    hubs: Sequence[StationaryHubSummary],
    active_field: str = "",
    start_row: Optional[int] = None,
    end_row: Optional[int] = None,
    start_ll: Optional[tuple[float, float]] = None,
    end_ll: Optional[tuple[float, float]] = None,
) -> None:
    """Order proportional hub markers above stacked stationary rows and attach compact 'Stay 1' + START/END badges."""
    names = set(pts_layer.fields().names())
    pts_layer.setCustomProperty("edi/stationary_hub_count", len(hubs))
    schedule_entries = format_stay_hub_schedule_entries(hubs, active_field)
    pts_layer.setCustomProperty("edi/stationary_hub_schedule", json.dumps(schedule_entries))

    if "source_row" not in names or (not hubs and start_row is None and end_row is None):
        pts_layer.setLabelsEnabled(False)
        return

    top_hubs = list(hubs[:12])
    priority_ids = [str(h.rep_source_row) for h in top_hubs]
    for tr in (start_row, end_row):
        if tr is not None and str(tr) not in priority_ids:
            priority_ids.append(str(tr))
    if priority_ids:
        rep_ids_csv = ", ".join(priority_ids)
        rend = pts_layer.renderer()
        if rend is not None and hasattr(rend, "setOrderBy") and hasattr(rend, "setOrderByEnabled"):
            if "regime" in names:
                order_expr = (
                    f"CASE WHEN \"source_row\" IN ({rep_ids_csv}) THEN 2 "
                    "WHEN \"regime\" = 'dwell_hold' THEN 0 ELSE 1 END"
                )
            else:
                order_expr = f"CASE WHEN \"source_row\" IN ({rep_ids_csv}) THEN 1 ELSE 0 END"
            order_by = QgsFeatureRequest.OrderBy(
                [QgsFeatureRequest.OrderByClause(order_expr, ascending=True)]
            )
            rend.setOrderBy(order_by)
            rend.setOrderByEnabled(True)

    badge_hubs = _select_badge_hubs(hubs)
    when_parts: list[str] = []
    prio_parts: list[str] = []
    fill_parts: list[str] = []
    stroke_parts: list[str] = []
    ord_parts: list[str] = []

    ext = pts_layer.extent()
    if ext is not None and not ext.isNull() and ext.width() > 0.0:
        mid_lon = 0.5 * (ext.xMinimum() + ext.xMaximum())
    elif badge_hubs:
        mid_lon = float(np.mean([h.longitude for h in badge_hubs]))
    else:
        mid_lon = 0.0

    for idx_h, h in enumerate(badge_hubs):
        code_txt = f"Stay {h.hub_rank}"
        when_parts.append(f"WHEN \"source_row\" = {h.rep_source_row} THEN '{code_txt}'")
        prio_val = max(6, 12 - int(h.hub_rank))
        prio_parts.append(f"WHEN \"source_row\" = {h.rep_source_row} THEN {prio_val}")
        fill_parts.append(f"WHEN \"source_row\" = {h.rep_source_row} THEN '15,23,42,240'")
        stroke_parts.append(f"WHEN \"source_row\" = {h.rep_source_row} THEN '#2dd4bf'")
        if h.longitude <= mid_lon:
            order_str = "TR,BR,R,T,B,TL,BL,L" if (idx_h % 2 == 0) else "BR,TR,B,R,T,BL,TL,L"
        else:
            order_str = "TL,BL,L,T,B,TR,BR,R" if (idx_h % 2 == 0) else "BL,TL,B,L,T,BR,TR,R"
        ord_parts.append(f"WHEN \"source_row\" = {h.rep_source_row} THEN '{order_str}'")

    if start_row is not None:
        when_parts.append(f"WHEN \"source_row\" = {start_row} THEN '▶ START'")
        prio_parts.append(f'WHEN "source_row" = {start_row} THEN 9')
        fill_parts.append(f"WHEN \"source_row\" = {start_row} THEN '6,95,70,242'")
        stroke_parts.append(f"WHEN \"source_row\" = {start_row} THEN '#34d399'")
        s_ord = (
            "TL,T,L,BL,TR,R,B,BR"
            if (start_ll is not None and start_ll[0] <= mid_lon)
            else "TR,T,R,BR,TL,L,B,BL"
        )
        ord_parts.append(f"WHEN \"source_row\" = {start_row} THEN '{s_ord}'")

    if end_row is not None:
        when_parts.append(f"WHEN \"source_row\" = {end_row} THEN '■ END'")
        prio_parts.append(f'WHEN "source_row" = {end_row} THEN 9')
        fill_parts.append(f"WHEN \"source_row\" = {end_row} THEN '136,19,55,242'")
        stroke_parts.append(f"WHEN \"source_row\" = {end_row} THEN '#fb7185'")
        e_ord = (
            "TR,T,R,BR,BL,B,TL,L"
            if (end_ll is not None and end_ll[0] <= mid_lon)
            else "BR,B,R,TR,BL,L,T,TL"
        )
        ord_parts.append(f"WHEN \"source_row\" = {end_row} THEN '{e_ord}'")

    if not when_parts:
        pts_layer.setLabelsEnabled(False)
        return

    pal = QgsPalLayerSettings()
    pal.fieldName = f"CASE {' '.join(when_parts)} ELSE '' END"
    pal.isExpression = True
    pal.priority = 10

    placement_ns = getattr(Qgis, "LabelPlacement", None)
    if placement_ns is not None and hasattr(placement_ns, "Cartographic"):
        pal.placement = placement_ns.Cartographic
    elif placement_ns is not None and hasattr(placement_ns, "AroundPoint"):
        pal.placement = placement_ns.AroundPoint
    elif hasattr(QgsPalLayerSettings, "Cartographic"):
        pal.placement = QgsPalLayerSettings.Cartographic  # type: ignore[attr-defined]
    else:
        pal.placement = QgsPalLayerSettings.AroundPoint  # type: ignore[attr-defined]

    pal.dist = 3.5
    pal.distUnits = QgsUnitTypes.RenderUnit.RenderMillimeters

    pal_prop_ns = getattr(QgsPalLayerSettings, "Property", QgsPalLayerSettings)
    ddp = pal.dataDefinedProperties()
    prio_prop = getattr(pal_prop_ns, "Priority", getattr(QgsPalLayerSettings, "Priority", None))
    if prio_prop is not None:
        ddp.setProperty(prio_prop, QgsProperty.fromExpression(f"CASE {' '.join(prio_parts)} ELSE 0 END"))
    pos_ord_prop = getattr(
        pal_prop_ns,
        "PredefinedPositionOrder",
        getattr(QgsPalLayerSettings, "PredefinedPositionOrder", None),
    )
    if pos_ord_prop is not None and ord_parts:
        ddp.setProperty(
            pos_ord_prop,
            QgsProperty.fromExpression(f"CASE {' '.join(ord_parts)} ELSE 'TR,TL,BR,BL,R,L,T,B' END"),
        )
    fill_prop = getattr(
        pal_prop_ns,
        "ShapeFillColor",
        getattr(QgsPalLayerSettings, "ShapeFillColor", None),
    )
    if fill_prop is not None and fill_parts:
        ddp.setProperty(
            fill_prop,
            QgsProperty.fromExpression(f"CASE {' '.join(fill_parts)} ELSE '15,23,42,240' END"),
        )
    stroke_prop = getattr(
        pal_prop_ns,
        "ShapeStrokeColor",
        getattr(QgsPalLayerSettings, "ShapeStrokeColor", None),
    )
    if stroke_prop is not None and stroke_parts:
        ddp.setProperty(
            stroke_prop,
            QgsProperty.fromExpression(f"CASE {' '.join(stroke_parts)} ELSE '#2dd4bf' END"),
        )
    pal.setDataDefinedProperties(ddp)

    if hasattr(pal, "obstacleSettings"):
        obs = pal.obstacleSettings()
        if hasattr(obs, "setIsObstacle"):
            obs.setIsObstacle(True)
            pal.setObstacleSettings(obs)

    if QgsSimpleLineCallout is not None and hasattr(pal, "setCallout"):
        callout = QgsSimpleLineCallout()
        callout.setEnabled(True)
        if hasattr(callout, "setMinimumLength"):
            callout.setMinimumLength(0.30)
        if hasattr(callout, "setMinimumLengthUnit"):
            callout.setMinimumLengthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        leader_halo = QgsSimpleLineSymbolLayer(QColor(248, 250, 252, 210), 0.78, PEN_SOLID)
        leader_halo.setWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        leader_halo.setPenCapStyle(CAP_ROUND)
        leader_core = QgsSimpleLineSymbolLayer(QColor("#0f766e"), 0.42, PEN_SOLID)
        leader_core.setWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        leader_core.setPenCapStyle(CAP_ROUND)
        callout.setLineSymbol(QgsLineSymbol([leader_halo, leader_core]))
        pal.setCallout(callout)

    fmt = QgsTextFormat()
    font = QFont("DejaVu Sans", 6)
    font.setBold(True)
    fmt.setFont(font)
    fmt.setSize(6.4)
    if hasattr(fmt, "setLineHeight"):
        fmt.setLineHeight(1.10)
    fmt.setColor(QColor("#f8fafc"))

    bg = QgsTextBackgroundSettings()
    bg.setEnabled(True)
    bg.setType(QgsTextBackgroundSettings.ShapeType.ShapeRectangle)
    bg.setSizeType(QgsTextBackgroundSettings.SizeType.SizeBuffer)
    bg.setSize(QSizeF(1.25, 0.65))
    bg.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    bg.setRadii(QSizeF(0.95, 0.95))
    bg.setRadiiUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    bg.setFillColor(QColor(15, 23, 42, 240))
    bg.setStrokeColor(QColor("#2dd4bf"))
    bg.setStrokeWidth(0.45)
    bg.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    fmt.setBackground(bg)
    pal.setFormat(fmt)

    pts_layer.setLabeling(QgsVectorLayerSimpleLabeling(pal))
    pts_layer.setLabelsEnabled(True)


def _build_point_symbol(
    fill_color: QColor,
    has_regime: bool,
    opacity: float = 0.92,
    size_expr: Optional[str] = None,
    stroke_expr: Optional[str] = None,
) -> QgsMarkerSymbol:
    eff_size_expr = size_expr or (
        "CASE WHEN \"regime\" = 'exact_match' THEN 2.65 "
        "WHEN \"regime\" = 'dwell_hold' THEN 2.15 ELSE 2.05 END"
        if has_regime
        else None
    )
    eff_stroke_expr = stroke_expr or (
        "CASE WHEN \"regime\" = 'exact_match' THEN 0.38 ELSE 0.24 END"
        if has_regime
        else None
    )

    # Outer silver-white figure-ground halo ensures >10:1 WCAG contrast on Dark Matter & satellite canvases
    halo_sl = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Circle,
        2.2,
    )
    halo_sl.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    halo_sl.setColor(fill_color)
    halo_sl.setStrokeColor(QColor(248, 250, 252, 195))
    halo_sl.setStrokeWidth(0.56)
    halo_sl.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    if eff_size_expr:
        halo_sl.setDataDefinedProperty(
            _prop_enum("PropertySize"),
            QgsProperty.fromExpression(eff_size_expr),
        )
        halo_sw_expr = (
            f"CASE WHEN ({eff_size_expr}) <= 0.01 THEN 0.0 "
            f"ELSE ({eff_stroke_expr or '0.28'}) + 0.30 END"
        )
        halo_sl.setDataDefinedProperty(
            _prop_enum("PropertyStrokeWidth"),
            QgsProperty.fromExpression(halo_sw_expr),
        )

    sl = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Circle,
        2.2,
    )
    sl.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    sl.setColor(fill_color)
    sl.setStrokeColor(QColor("#0f172a"))
    sl.setStrokeWidth(0.28)
    sl.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)

    if eff_size_expr:
        sl.setDataDefinedProperty(
            _prop_enum("PropertySize"),
            QgsProperty.fromExpression(eff_size_expr),
        )
    if eff_stroke_expr:
        sl.setDataDefinedProperty(
            _prop_enum("PropertyStrokeWidth"),
            QgsProperty.fromExpression(eff_stroke_expr),
        )
    if has_regime:
        sl.setDataDefinedProperty(
            _prop_enum("PropertyStrokeStyle"),
            QgsProperty.fromExpression(
                "CASE WHEN \"regime\" = 'boundary_hold' THEN 'dash' ELSE 'solid' END"
            ),
        )

    sym = QgsMarkerSymbol([halo_sl, sl])
    sym.setOpacity(opacity)
    return sym


def _find_indoor_jitter_segment_ids(
    result: MergeResult,
    hubs: Sequence[StationaryHubSummary],
) -> list[int]:
    """Identify indoor/balcony Wi-Fi & urban-canyon GNSS bounce excursions around stationary hubs."""
    major = [h for h in hubs if h.record_count >= 20 and h.duration_seconds >= 1200.0]
    if not major or not result.segments:
        return []
    jitter_set: set[int] = set()
    segs = list(result.segments)

    def _dist_to_hub_m(pt_lon: float, pt_lat: float, h: StationaryHubSummary) -> float:
        cos_lat = math.cos(math.radians(h.latitude))
        dx = (pt_lon - h.longitude) * 111320.0 * cos_lat
        dy = (pt_lat - h.latitude) * 110574.0
        return math.hypot(dx, dy)

    # Pass 1: Single segments entirely within 195 m of a major hub (and length < 360 m)
    for seg in segs:
        if not seg.coordinates or seg.length_m >= 360.0:
            continue
        for h in major:
            d_pts = [_dist_to_hub_m(float(pt.lon), float(pt.lat), h) for pt in seg.coordinates]
            max_d = max(d_pts)
            end_max = max(d_pts[0], d_pts[-1])
            if max_d <= 145.0 or (end_max <= 165.0 and max_d <= 220.0):
                jitter_set.add(int(seg.segment_id))
                break

    # Pass 2: Out-and-back 2-segment cellular bounce loops starting & returning within 150 m of same hub
    for i in range(len(segs) - 1):
        s1, s2 = segs[i], segs[i + 1]
        if s1.session_id != s2.session_id or not s1.coordinates or not s2.coordinates:
            continue
        if (s1.length_m + s2.length_m) > 1200.0 or (s2.end_timestamp - s1.start_timestamp) > 2700.0:
            continue
        for h in major:
            d_start = _dist_to_hub_m(float(s1.coordinates[0].lon), float(s1.coordinates[0].lat), h)
            d_end = _dist_to_hub_m(float(s2.coordinates[-1].lon), float(s2.coordinates[-1].lat), h)
            if d_start <= 140.0 and d_end <= 140.0:
                max_exc = max(
                    _dist_to_hub_m(float(pt.lon), float(pt.lat), h)
                    for pt in (*s1.coordinates, *s2.coordinates)
                )
                if max_exc <= 520.0:
                    jitter_set.add(int(s1.segment_id))
                    jitter_set.add(int(s2.segment_id))
                    break

    return sorted(jitter_set)


def _find_indoor_jitter_point_source_rows(
    result: MergeResult,
    jitter_segment_ids: Sequence[int],
    hubs: Sequence[StationaryHubSummary],
) -> list[int]:
    """Find orphaned transit_interpolated point source_rows generated along suppressed indoor-jitter segments."""
    if not jitter_segment_ids or not result.segments or not result.records:
        return []
    major = [h for h in hubs if h.record_count >= 20 and h.duration_seconds >= 1200.0]
    if not major:
        return []
    jset = {int(sid) for sid in jitter_segment_ids}
    windows_by_sess: dict[int, list[tuple[float, float]]] = {}
    for seg in result.segments:
        if int(seg.segment_id) in jset:
            windows_by_sess.setdefault(int(seg.session_id), []).append(
                (float(seg.start_timestamp) - 1.0, float(seg.end_timestamp) + 1.0)
            )
    if not windows_by_sess:
        return []

    rep_rows = {int(h.rep_source_row) for h in hubs}
    matched_rows: list[int] = []
    for rec in result.records:
        sr = int(rec.source_row)
        if sr in rep_rows or rec.latitude is None or rec.longitude is None:
            continue
        if rec.regime not in {"transit_interpolated", "boundary_hold"}:
            continue
        wins = windows_by_sess.get(int(rec.session_id))
        if not wins:
            continue
        ts = float(rec.timestamp)
        if not any(t0 <= ts <= t1 for t0, t1 in wins):
            continue
        rlon, rlat = float(rec.longitude), float(rec.latitude)
        near_major = any(
            math.hypot(
                (rlon - h.longitude) * 111320.0 * math.cos(math.radians(h.latitude)),
                (rlat - h.latitude) * 110574.0,
            )
            <= 260.0
            for h in major
        )
        if near_major:
            matched_rows.append(sr)
    return matched_rows


def _build_route_symbol(
    core_color: QColor,
    has_location_method: bool,
    opacity: float = 0.92,
    has_length_m: bool = False,
    hidden_segment_ids: Sequence[int] = (),
    has_segment_id: bool = True,
) -> QgsLineSymbol:
    dash_expr = (
        "CASE WHEN \"location_method\" IN "
        "('boundary_anchor_hold', 'corridor_metro', 'hmm_rail_underground', 'linear_fallback') "
        "THEN 'dash' ELSE 'solid' END"
    )
    hide_csv = ", ".join(str(int(sid)) for sid in hidden_segment_ids[:500]) if has_segment_id else ""
    ug_pred = "\"location_method\" = 'hmm_rail_underground'" if has_location_method else "FALSE"

    casing = QgsSimpleLineSymbolLayer(QColor("#0f172a"), 1.14, PEN_SOLID)
    casing.setWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    casing.setPenCapStyle(CAP_ROUND)
    casing.setPenJoinStyle(JOIN_ROUND)
    if has_location_method:
        casing.setDataDefinedProperty(
            _prop_enum("PropertyStrokeStyle"),
            QgsProperty.fromExpression(dash_expr),
        )
    if hide_csv:
        casing.setDataDefinedProperty(
            _prop_enum("PropertyWidth"),
            QgsProperty.fromExpression(
                f"CASE WHEN \"segment_id\" IN ({hide_csv}) OR ({ug_pred}) THEN 0.0 ELSE 1.14 END"
            ),
        )
        casing.setDataDefinedProperty(
            _prop_enum("PropertyStrokeColor"),
            QgsProperty.fromExpression(
                f"CASE WHEN \"segment_id\" IN ({hide_csv}) OR ({ug_pred}) THEN '0,0,0,0' "
                "WHEN coalesce(@edi_dark_basemap, '0') = '1' THEN '#cbd5e1' ELSE '#0f172a' END"
            ),
        )
    else:
        if has_location_method:
            casing.setDataDefinedProperty(
                _prop_enum("PropertyWidth"),
                QgsProperty.fromExpression(f"CASE WHEN {ug_pred} THEN 0.0 ELSE 1.14 END"),
            )
        casing.setDataDefinedProperty(
            _prop_enum("PropertyStrokeColor"),
            QgsProperty.fromExpression(
                f"CASE WHEN {ug_pred} THEN '0,0,0,0' "
                "WHEN coalesce(@edi_dark_basemap, '0') = '1' THEN '#cbd5e1' ELSE '#0f172a' END"
            ),
        )
    casing.setLocked(True)

    core = QgsSimpleLineSymbolLayer(core_color, 0.80, PEN_SOLID)
    core.setWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    core.setPenCapStyle(CAP_ROUND)
    core.setPenJoinStyle(JOIN_ROUND)
    core_hex = core_color.name()
    if has_location_method:
        core.setDataDefinedProperty(
            _prop_enum("PropertyStrokeStyle"),
            QgsProperty.fromExpression(dash_expr),
        )
    if hide_csv:
        core.setDataDefinedProperty(
            _prop_enum("PropertyWidth"),
            QgsProperty.fromExpression(
                f"CASE WHEN \"segment_id\" IN ({hide_csv}) THEN 0.0 "
                f"WHEN {ug_pred} THEN 0.48 ELSE 0.80 END"
            ),
        )
        core.setDataDefinedProperty(
            _prop_enum("PropertyStrokeColor"),
            QgsProperty.fromExpression(
                f"CASE WHEN \"segment_id\" IN ({hide_csv}) THEN '0,0,0,0' "
                f"WHEN {ug_pred} THEN '124,58,237,145' ELSE '{core_hex}' END"
            ),
        )
    elif has_location_method:
        core.setDataDefinedProperty(
            _prop_enum("PropertyWidth"),
            QgsProperty.fromExpression(f"CASE WHEN {ug_pred} THEN 0.48 ELSE 0.80 END"),
        )
        core.setDataDefinedProperty(
            _prop_enum("PropertyStrokeColor"),
            QgsProperty.fromExpression(
                f"CASE WHEN {ug_pred} THEN '124,58,237,145' ELSE '{core_hex}' END"
            ),
        )

    null_id_sql = '"segment_id" IS NULL' if has_segment_id else "$id IS NULL"
    seg_idx_sql = '"segment_id"' if has_segment_id else "coalesce($id, 0)"
    hide_pred = f"\"segment_id\" IN ({hide_csv})" if hide_csv else "FALSE"

    if has_length_m:
        scale_stride_sql = (
            f"WHEN {null_id_sql} THEN 2.05 "
            f"WHEN {hide_pred} OR ({ug_pred}) OR \"length_m\" < 20 THEN 0.0 "
            "WHEN \"length_m\" >= 210 THEN 3.35 "
            f"WHEN coalesce(@map_scale, 5000) > 18000 THEN CASE WHEN ({seg_idx_sql} % 9) = 0 THEN 3.10 ELSE 0.0 END "
            f"WHEN coalesce(@map_scale, 5000) > 7500 THEN CASE WHEN ({seg_idx_sql} % 4) = 0 THEN 3.25 ELSE 0.0 END "
            f"WHEN coalesce(@map_scale, 5000) > 2800 THEN CASE WHEN ({seg_idx_sql} % 2) = 0 THEN 3.35 ELSE 0.0 END "
            "ELSE 3.45"
        )
        arrow_size_expr = f"CASE {scale_stride_sql} END"
    else:
        arrow_size_expr = (
            f"CASE WHEN {null_id_sql} THEN 2.05 "
            f"WHEN {hide_pred} OR ({ug_pred}) THEN 0.0 ELSE 3.20 END"
        )

    # Two-layer stemmed directional arrow (Shape.Arrow rotated 90°: white outer contrast shield
    # underneath + solid dark shaft-and-head arrow on top) for zero directional ambiguity!
    arrow_halo = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Arrow,
        3.25,
    )
    arrow_halo.setAngle(90.0)
    arrow_halo.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    arrow_halo.setColor(QColor("#0f172a"))
    arrow_halo.setStrokeColor(QColor("#ffffff"))
    arrow_halo.setStrokeWidth(0.62)
    arrow_halo.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    arrow_halo.setDataDefinedProperty(
        _prop_enum("PropertySize"),
        QgsProperty.fromExpression(arrow_size_expr),
    )
    arrow_halo.setDataDefinedProperty(
        _prop_enum("PropertyStrokeWidth"),
        QgsProperty.fromExpression(
            f"CASE WHEN ({arrow_size_expr}) <= 0.01 THEN 0.0 "
            f"WHEN {null_id_sql} THEN 0.38 ELSE 0.62 END"
        ),
    )
    arrow_halo.setDataDefinedProperty(
        _prop_enum("PropertyStrokeColor"),
        QgsProperty.fromExpression(
            "CASE WHEN coalesce(@edi_dark_basemap, '0') = '1' THEN '#0f172a' ELSE '#ffffff' END"
        ),
    )

    arrow_core = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Arrow,
        3.25,
    )
    arrow_core.setAngle(90.0)
    arrow_core.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    arrow_core.setColor(QColor("#0f172a"))
    arrow_core.setStrokeColor(QColor(0, 0, 0, 0))
    arrow_core.setStrokeWidth(0.0)
    arrow_core.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    arrow_core.setDataDefinedProperty(
        _prop_enum("PropertySize"),
        QgsProperty.fromExpression(arrow_size_expr),
    )
    arrow_core.setDataDefinedProperty(
        _prop_enum("PropertyFillColor"),
        QgsProperty.fromExpression(
            "CASE WHEN coalesce(@edi_dark_basemap, '0') = '1' THEN '#f8fafc' ELSE '#0f172a' END"
        ),
    )

    arrow_marker = QgsMarkerSymbol([arrow_halo, arrow_core])

    # rotateSymbols=True rotates full shaft+head arrows along exact travel direction!
    # At street scales (<= 1:7,500), physical sidewalk/lane offsets already separate outbound & return
    # paths in metric space, so arrows sit dead-center (0.0 mm) on each sidewalk/lane trajectory!
    marker_line = QgsMarkerLineSymbolLayer(True, 15.0)
    marker_line.setIntervalUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    marker_line.setOffsetUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    marker_line.setDataDefinedProperty(
        _prop_enum("PropertyOffset"),
        QgsProperty.fromExpression(
            f"CASE WHEN {null_id_sql} THEN 0.0 "
            "WHEN coalesce(@map_scale, 5000) <= 7500 THEN 0.0 ELSE 1.35 END"
        ),
    )
    if hasattr(marker_line, "setOffsetAlongLine"):
        marker_line.setOffsetAlongLine(1.90)
        if hasattr(marker_line, "setOffsetAlongLineUnit"):
            marker_line.setOffsetAlongLineUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    marker_line.setDataDefinedProperty(
        _prop_enum("PropertyOffsetAlongLine"),
        QgsProperty.fromExpression(f"CASE WHEN {null_id_sql} THEN 1.90 ELSE 0.35 END"),
    )
    if hasattr(marker_line, "setAverageAngleLength"):
        marker_line.setAverageAngleLength(3.5)
    marker_line.setSubSymbol(arrow_marker)
    marker_line.setLocked(True)

    line_sym = QgsLineSymbol([casing, core, marker_line])
    line_sym.setOpacity(opacity)
    return line_sym


def _build_surface_fill_symbol(fill_color: QColor, opacity: float = 0.38) -> QgsFillSymbol:
    sl = QgsSimpleFillSymbolLayer(
        fill_color,
        BRUSH_SOLID,
        QColor(255, 255, 255, 70),
        PEN_SOLID,
        0.08,
    )
    sl.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    sym = QgsFillSymbol([sl])
    sym.setOpacity(opacity)
    return sym


def _compute_break_tol(min_v: float, max_v: float) -> float:
    span = max(1e-300, float(max_v) - float(min_v))
    max_abs = max(abs(float(min_v)), abs(float(max_v)))
    return min(0.05 * span, max(1e-9 * span, 1e-12 * max_abs))


def _count_scale_distinct(sorted_vals: Sequence[float], tol: float) -> int:
    if not sorted_vals:
        return 0
    count = 1
    last = float(sorted_vals[0])
    for val in sorted_vals[1:]:
        fv = float(val)
        if fv > last + tol:
            count += 1
            last = fv
    return count


def _format_scalar_value(val: float) -> str:
    fval = float(val)
    if fval == 0.0:
        return "0.00"
    if 1e-2 <= abs(fval) < 1e7:
        return f"{fval:.2f}"
    txt = f"{fval:.4g}"
    return "0" if txt in {"-0", "-0.0"} else txt


def _format_bound_num(val: float, decimals: int) -> str:
    if abs(val) < 0.5 * (10.0 ** (-decimals)):
        val = 0.0
    txt = f"{val:.{decimals}f}"
    if decimals > 0 and "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return "0" if txt in {"-0", ""} else txt


def _format_sigfig_num(val: float, sigfigs: int) -> str:
    if val == 0.0:
        return "0"
    txt = f"{float(val):.{sigfigs}g}"
    return "0" if txt in {"-0", "-0.0"} else txt


def _format_breaks_sigfigs(breaks: Sequence[float], zero_snap_tol: float) -> list[str]:
    snapped = [0.0 if abs(float(b)) <= zero_snap_tol else float(b) for b in breaks]
    for sig in range(3, 18):
        cand = [_format_sigfig_num(b, sig) for b in snapped]
        ok = True
        for k, b_val in enumerate(snapped):
            if b_val != 0.0 and float(cand[k]) == 0.0:
                ok = False
                break
        if ok:
            for k in range(len(snapped) - 1):
                if snapped[k] < snapped[k + 1] and (
                    cand[k] == cand[k + 1] or float(cand[k]) >= float(cand[k + 1])
                ):
                    ok = False
                    break
        if ok:
            return cand
    return [f"{b:.17g}" for b in snapped]


def _format_graduated_breaks(breaks: Sequence[float], span: float) -> list[str]:
    """Format contiguous break boundaries with shared-boundary contiguity and strict monotonicity."""
    if not breaks:
        return []
    if len(breaks) == 1:
        return [_format_scalar_value(breaks[0])]

    max_abs = max(abs(float(b)) for b in breaks)
    eff_span = abs(float(span))
    zero_snap_tol = 1e-12 * max(eff_span, max_abs)

    if max_abs < 1e-3 or max_abs >= 1e7 or eff_span < 1e-4:
        return _format_breaks_sigfigs(breaks, zero_snap_tol)

    snapped = [0.0 if abs(float(b)) <= zero_snap_tol else float(b) for b in breaks]
    if eff_span >= 25.0:
        all_int = all(abs(b - round(b)) < 1e-6 for b in snapped)
        base_dec = 0 if all_int else 1
    elif eff_span >= 2.0:
        base_dec = 1
    elif eff_span >= 0.2:
        base_dec = 2
    else:
        base_dec = 3

    b_dec = [base_dec for _ in snapped]
    use_sigfig_at = [False for _ in snapped]
    sigfig_at = [3 for _ in snapped]

    for k, fb in enumerate(snapped):
        if fb != 0.0:
            while b_dec[k] < 8 and float(_format_bound_num(fb, b_dec[k])) == 0.0:
                b_dec[k] += 1
            if float(_format_bound_num(fb, b_dec[k])) == 0.0:
                use_sigfig_at[k] = True

    def _fmt_at(idx: int) -> str:
        if use_sigfig_at[idx]:
            return _format_sigfig_num(snapped[idx], sigfig_at[idx])
        return _format_bound_num(snapped[idx], b_dec[idx])

    for _ in range(28):
        s_breaks = [_fmt_at(k) for k in range(len(snapped))]
        changed = False
        exceeded = False
        for k in range(len(snapped) - 1):
            if snapped[k] < snapped[k + 1] and (
                s_breaks[k] == s_breaks[k + 1] or float(s_breaks[k]) >= float(s_breaks[k + 1])
            ):
                if use_sigfig_at[k] or use_sigfig_at[k + 1]:
                    sigfig_at[k] = min(17, sigfig_at[k] + 1)
                    sigfig_at[k + 1] = min(17, sigfig_at[k + 1] + 1)
                    use_sigfig_at[k] = True
                    use_sigfig_at[k + 1] = True
                elif b_dec[k] < b_dec[k + 1]:
                    b_dec[k] += 1
                elif b_dec[k + 1] < b_dec[k]:
                    b_dec[k + 1] += 1
                else:
                    b_dec[k] += 1
                    b_dec[k + 1] += 1
                if b_dec[k] > 8 or b_dec[k + 1] > 8:
                    exceeded = True
                    break
                changed = True
        if exceeded:
            return _format_breaks_sigfigs(snapped, zero_snap_tol)
        if not changed:
            return s_breaks

    return _format_breaks_sigfigs(snapped, zero_snap_tol)


def _format_graduated_range_label(lo: float, hi: float, span: float) -> str:
    if lo == hi or math.isclose(lo, hi, rel_tol=1e-12, abs_tol=0.0):
        return _format_scalar_value(lo)
    s_breaks = _format_graduated_breaks([lo, hi], span)
    return f"{s_breaks[0]} - {s_breaks[1]}"


def _build_graduated_renderer(
    layer: QgsVectorLayer,
    col_name: str,
    symbol_factory: object,
    ramp_name: str,
    classification: str,
    classes: int,
    use_who_bands: bool,
    opacity: float,
    semantic_field_name: Optional[str] = None,
) -> tuple[QgsGraduatedSymbolRenderer, list[tuple[float, float, str, str]]]:
    """Construct a verified QgsGraduatedSymbolRenderer and return (renderer, [(lo, hi, hex, label)])."""
    make_sym = symbol_factory  # callable(QColor) -> QgsSymbol
    finite_vals = _extract_finite_column_values(layer, col_name)
    ramp = resolve_color_ramp(ramp_name)

    if use_who_bands:
        bands = resolve_who_aqi_bands(semantic_field_name or col_name, finite_vals)
        ranges: list[QgsRendererRange] = []
        for lo, hi, hex_col, label in bands:
            sym = make_sym(QColor(hex_col))  # type: ignore[operator]
            sym.setOpacity(opacity)
            ranges.append(QgsRendererRange(lo, hi, sym, label))
        rend = QgsGraduatedSymbolRenderer(col_name, ranges)
        rend.setSourceColorRamp(ramp)
        return rend, bands

    if not finite_vals:
        c_mid = ramp.color(0.5)
        sym = make_sym(c_mid)  # type: ignore[operator]
        sym.setOpacity(opacity)
        single = QgsRendererRange(0.0, 1.0, sym, "No valid data")
        rend = QgsGraduatedSymbolRenderer(col_name, [single])
        rend.setSourceColorRamp(ramp)
        return rend, [(0.0, 1.0, c_mid.name(), "No valid data")]

    sorted_vals = sorted(finite_vals)
    min_v = sorted_vals[0]
    max_v = sorted_vals[-1]
    if min_v == max_v or math.isclose(min_v, max_v, rel_tol=1e-12, abs_tol=0.0):
        c_mid = ramp.color(0.5)
        sym = make_sym(c_mid)  # type: ignore[operator]
        sym.setOpacity(opacity)
        lbl = _format_scalar_value(min_v)
        single = QgsRendererRange(min_v, max_v, sym, lbl)
        rend = QgsGraduatedSymbolRenderer(col_name, [single])
        rend.setSourceColorRamp(ramp)
        return rend, [(min_v, max_v, c_mid.name(), lbl)]

    span = max(1e-300, max_v - min_v)
    tol = _compute_break_tol(min_v, max_v)
    n_unique = _count_scale_distinct(sorted_vals, tol)
    eff_classes = max(2, min(int(max(2, classes)), n_unique))

    base_sym = make_sym(ramp.color(0.5))  # type: ignore[operator]
    base_sym.setOpacity(opacity)

    rend = QgsGraduatedSymbolRenderer(col_name)
    rend.setSourceSymbol(base_sym.clone())
    rend.setSourceColorRamp(ramp.clone())
    method = _select_classification_method(classification, finite_vals)
    rend.setClassificationMethod(method)
    rend.updateClasses(layer, eff_classes)

    valid_ranges = [
        r
        for r in rend.ranges()
        if math.isfinite(r.lowerValue()) and math.isfinite(r.upperValue())
    ]
    if not valid_ranges:
        rend.setClassificationMethod(QgsClassificationQuantile())
        rend.updateClasses(layer, eff_classes)
        valid_ranges = [
            r
            for r in rend.ranges()
            if math.isfinite(r.lowerValue()) and math.isfinite(r.upperValue())
        ]

    # Deduplicate collapsed/tied break points (and sub-2.5% sensor-floor ties on large Quantile campaigns)
    is_quant = str(classification or "").strip().lower() in {"quantile", "quantiles"}
    min_bin_gap = (
        max(tol, 0.025 * span)
        if (is_quant and span >= 5.0 and len(sorted_vals) >= 30 and n_unique >= 8)
        else tol
    )
    dedup_breaks: list[float] = [float(min_v)]
    for rng in valid_ranges:
        up = float(rng.upperValue())
        if dedup_breaks[-1] + min_bin_gap < up < max_v - tol:
            dedup_breaks.append(up)
    if max_v > dedup_breaks[-1] + tol:
        dedup_breaks.append(float(max_v))
    elif len(dedup_breaks) == 1:
        dedup_breaks.append(float(max_v))

    if len(dedup_breaks) < 2:
        dedup_breaks = [float(min_v), float(max_v)]

    # If lower-bound ties or C++ sub-1e-9 epsilons collapsed bins despite >= 2 distinct values,
    # subdivide the positive tail or insert a clean interior midpoint split for 2-value spikes.
    if len(dedup_breaks) - 1 < min(3, eff_classes) and n_unique >= 2:
        tail_vals = [v for v in sorted_vals if v > min_v + tol]
        if _count_scale_distinct(tail_vals, tol) >= 2:
            arr_tail = np.asarray(tail_vals, dtype=np.float64)
            pcts = np.linspace(0.0, 100.0, eff_classes)
            rebuilt = [float(min_v)]
            for qv in np.percentile(arr_tail, pcts):
                fq = float(qv)
                if rebuilt[-1] + tol < fq < max_v - tol:
                    rebuilt.append(fq)
            if max_v > rebuilt[-1] + tol:
                rebuilt.append(float(max_v))
            elif len(rebuilt) == 1:
                rebuilt.append(float(max_v))
            if len(rebuilt) > len(dedup_breaks):
                dedup_breaks = rebuilt
        elif len(tail_vals) == 1 and n_unique == 2 and eff_classes >= 2 and len(dedup_breaks) == 2:
            mid = 0.5 * (min_v + max_v)
            if min_v + tol < mid < max_v - tol:
                dedup_breaks = [float(min_v), float(mid), float(max_v)]

        if len(dedup_breaks) == 2 and eff_classes >= 2 and n_unique >= 2:
            mid = 0.5 * (min_v + max_v)
            if min_v + tol < mid < max_v - tol:
                dedup_breaks = [float(min_v), float(mid), float(max_v)]

    n_rng = len(dedup_breaks) - 1
    s_breaks = _format_graduated_breaks(dedup_breaks, span)
    dedup_ranges: list[QgsRendererRange] = []
    extracted_specs: list[tuple[float, float, str, str]] = []
    for idx in range(n_rng):
        lo = dedup_breaks[idx]
        hi = dedup_breaks[idx + 1]
        frac = 0.5 if n_rng <= 1 else float(idx) / float(n_rng - 1)
        col = ramp.color(frac)
        sym = make_sym(col)  # type: ignore[operator]
        sym.setOpacity(opacity)
        lbl = f"{s_breaks[idx]} - {s_breaks[idx + 1]}"
        dedup_ranges.append(QgsRendererRange(lo, hi, sym, lbl))
        extracted_specs.append((lo, hi, col.name(), lbl))

    final_rend = QgsGraduatedSymbolRenderer(col_name, dedup_ranges)
    final_rend.setSourceSymbol(base_sym)
    final_rend.setSourceColorRamp(ramp.clone())
    final_rend.setClassificationMethod(_select_classification_method(classification, finite_vals))
    return final_rend, extracted_specs


def _build_renderer_from_master_specs(
    col_name: str,
    master_specs: Sequence[tuple[float, float, str, str]],
    finite_vals: Sequence[float],
    symbol_factory: object,
    ramp_name: str,
    classification: str,
    opacity: float,
) -> tuple[QgsGraduatedSymbolRenderer, list[tuple[float, float, str, str]]]:
    """Build a synchronized QgsGraduatedSymbolRenderer sharing exact physical breaks & colors across layers."""
    make_sym = symbol_factory
    ramp = resolve_color_ramp(ramp_name)
    min_v = float(min(finite_vals)) if finite_vals else float(master_specs[0][0])
    max_v = float(max(finite_vals)) if finite_vals else float(master_specs[-1][1])

    # Keep only master bins that overlap [min_v, max_v], preserving each bin's exact master color hex_col!
    kept: list[tuple[float, float, str, str]] = []
    for idx, (lo, hi, hex_col, lbl) in enumerate(master_specs):
        flo, fhi = float(lo), float(hi)
        if idx > 0 and flo >= max_v and kept:
            break
        if fhi < min_v and idx < len(master_specs) - 1:
            continue
        kept.append((flo, fhi, hex_col, lbl))
    if not kept:
        kept = [master_specs[0]]

    if len(kept) == 1 and max_v > min_v:
        lo0, _, hex0, _ = kept[0]
        eff_lo0 = min(lo0, min_v)
        mid_v = 0.5 * (eff_lo0 + max_v)
        if eff_lo0 < mid_v < max_v:
            s_breaks = _format_graduated_breaks([eff_lo0, mid_v, max_v], max_v - eff_lo0)
            kept = [
                (eff_lo0, mid_v, hex0, f"{s_breaks[0]} - {s_breaks[1]}"),
                (mid_v, max_v, hex0, f"{s_breaks[1]} - {s_breaks[2]}"),
            ]

    ranges: list[QgsRendererRange] = []
    synced_specs: list[tuple[float, float, str, str]] = []
    n_sp = len(kept)
    for idx, (flo, fhi, hex_col, lbl) in enumerate(kept):
        eff_lo = min(flo, min_v) if idx == 0 else flo
        if idx == (n_sp - 1):
            eff_hi = max(eff_lo, max_v) if max_v > eff_lo else max(fhi, max_v)
        else:
            eff_hi = max(eff_lo, fhi)
        eff_lbl = lbl
        if idx == (n_sp - 1) and abs(eff_hi - fhi) > 1e-9 and "WHO" not in lbl and "AQI" not in lbl:
            sb = _format_graduated_breaks([eff_lo, eff_hi], max(1e-9, eff_hi - min_v))
            if len(sb) == 2:
                eff_lbl = f"{sb[0]} - {sb[1]}"
        sym = make_sym(QColor(hex_col))  # type: ignore[operator]
        sym.setOpacity(opacity)
        ranges.append(QgsRendererRange(eff_lo, eff_hi, sym, eff_lbl))
        synced_specs.append((eff_lo, eff_hi, hex_col, eff_lbl))

    base_sym = make_sym(ramp.color(0.5))  # type: ignore[operator]
    base_sym.setOpacity(opacity)
    final_rend = QgsGraduatedSymbolRenderer(col_name, ranges)
    final_rend.setSourceSymbol(base_sym)
    final_rend.setSourceColorRamp(ramp.clone())
    final_rend.setClassificationMethod(_select_classification_method(classification, list(finite_vals)))
    return final_rend, synced_specs


def _style_anchors_layer(
    anchors_layer: QgsVectorLayer,
    hubs: Sequence[StationaryHubSummary] = (),
) -> None:
    has_anchor_idx = "anchor_idx" in set(anchors_layer.fields().names())
    id_null_cond = '"anchor_idx" IS NULL' if has_anchor_idx else "FALSE"

    near_hub_preds: list[str] = []
    for h in list(hubs)[:6]:
        if h.record_count >= 25 and h.duration_seconds >= 1800.0:
            dlat = 92.0 / 110574.0
            dlon = 92.0 / max(20000.0, 111320.0 * math.cos(math.radians(h.latitude)))
            near_hub_preds.append(
                f"(abs($y - {h.latitude:.6f}) <= {dlat:.6f} AND abs($x - {h.longitude:.6f}) <= {dlon:.6f})"
            )
    suppress_clause = (
        f"WHEN coalesce(@map_scale, 5000) > 850 AND ({' OR '.join(near_hub_preds)}) THEN 0.0 "
        if near_hub_preds
        else ""
    )
    suppress_sw_cond = (
        f"(NOT ({id_null_cond})) AND coalesce(@map_scale, 5000) > 850 AND ({' OR '.join(near_hub_preds)})"
        if near_hub_preds
        else ""
    )

    halo_ring = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Circle,
        2.35,
    )
    halo_ring.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    halo_ring.setColor(QColor(255, 255, 255, 0))
    halo_ring.setStrokeColor(QColor("#ffffff"))
    halo_ring.setStrokeWidth(0.46)
    halo_ring.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    halo_ring.setDataDefinedProperty(
        _prop_enum("PropertySize"),
        QgsProperty.fromExpression(
            f"CASE WHEN {id_null_cond} THEN 2.25 "
            f"{suppress_clause}"
            "WHEN coalesce(@map_scale, 5000) > 18000 THEN 1.35 "
            "WHEN coalesce(@map_scale, 5000) > 8500 THEN 1.65 ELSE 2.35 END"
        ),
    )
    if suppress_sw_cond:
        halo_ring.setDataDefinedProperty(
            _prop_enum("PropertyStrokeWidth"),
            QgsProperty.fromExpression(
                f"CASE WHEN {suppress_sw_cond} THEN 0.0 ELSE 0.46 END"
            ),
        )

    outer_ring = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Circle,
        2.00,
    )
    outer_ring.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    outer_ring.setColor(QColor(14, 165, 233, 42))
    outer_ring.setStrokeColor(QColor("#0284c7"))
    outer_ring.setStrokeWidth(0.32)
    outer_ring.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    outer_ring.setDataDefinedProperty(
        _prop_enum("PropertySize"),
        QgsProperty.fromExpression(
            f"CASE WHEN {id_null_cond} THEN 1.95 "
            f"{suppress_clause}"
            "WHEN coalesce(@map_scale, 5000) > 18000 THEN 1.15 "
            "WHEN coalesce(@map_scale, 5000) > 8500 THEN 1.40 ELSE 2.00 END"
        ),
    )
    if suppress_sw_cond:
        outer_ring.setDataDefinedProperty(
            _prop_enum("PropertyStrokeWidth"),
            QgsProperty.fromExpression(
                f"CASE WHEN {suppress_sw_cond} THEN 0.0 ELSE 0.32 END"
            ),
        )

    cross = QgsSimpleMarkerSymbolLayer(
        QgsSimpleMarkerSymbolLayerBase.Shape.Cross,
        1.15,
    )
    cross.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    cross.setStrokeColor(QColor("#0284c7"))
    cross.setStrokeWidth(0.28)
    cross.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    cross.setDataDefinedProperty(
        _prop_enum("PropertySize"),
        QgsProperty.fromExpression(
            f"CASE WHEN {id_null_cond} THEN 1.10 "
            f"{suppress_clause}"
            "WHEN coalesce(@map_scale, 5000) > 18000 THEN 0.65 "
            "WHEN coalesce(@map_scale, 5000) > 8500 THEN 0.85 ELSE 1.15 END"
        ),
    )
    if suppress_sw_cond:
        cross.setDataDefinedProperty(
            _prop_enum("PropertyStrokeWidth"),
            QgsProperty.fromExpression(
                f"CASE WHEN {suppress_sw_cond} THEN 0.0 ELSE 0.28 END"
            ),
        )

    sym = QgsMarkerSymbol([halo_ring, outer_ring, cross])
    sym.setOpacity(0.84)
    anchors_layer.setRenderer(QgsSingleSymbolRenderer(sym))
    if hasattr(anchors_layer, "setMapTipTemplate"):
        anchors_layer.setMapTipTemplate(
            "<div style='font-family:Segoe UI,sans-serif;font-size:8pt;padding:4px 6px;'>"
            "<b>Raw GPS (Unrefined Fix)</b><br/>"
            "UTC: [% coalesce(\"datetime_utc\", \"timestamp\") %]</div>"
        )


def _style_uncertainty_layer(uncertainty_layer: QgsVectorLayer) -> None:
    fill = QgsSimpleFillSymbolLayer(
        QColor(14, 165, 233, 18),
        BRUSH_SOLID,
        QColor(2, 132, 199, 195),
        PEN_DASH,
        0.28,
    )
    fill.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    sym = QgsFillSymbol([fill])
    uncertainty_layer.setRenderer(QgsSingleSymbolRenderer(sym))


def _style_kml_layer(kml_layer: QgsVectorLayer) -> None:
    gtype = kml_layer.geometryType()
    if gtype == QgsWkbTypes.GeometryType.LineGeometry:
        casing = QgsSimpleLineSymbolLayer(QColor("#ffffff"), 1.35, PEN_SOLID)
        casing.setWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        casing.setPenCapStyle(CAP_ROUND)
        casing.setPenJoinStyle(JOIN_ROUND)
        dash = QgsSimpleLineSymbolLayer(QColor("#d97706"), 0.85, PEN_DASH)
        dash.setWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        dash.setPenCapStyle(CAP_ROUND)
        dash.setPenJoinStyle(JOIN_ROUND)
        sym = QgsLineSymbol([casing, dash])
        sym.setOpacity(0.90)
        kml_layer.setRenderer(QgsSingleSymbolRenderer(sym))
    elif gtype == QgsWkbTypes.GeometryType.PointGeometry:
        marker = QgsSimpleMarkerSymbolLayer(
            QgsSimpleMarkerSymbolLayerBase.Shape.Diamond,
            2.4,
        )
        marker.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        marker.setColor(QColor(245, 158, 11, 165))
        marker.setStrokeColor(QColor("#78350f"))
        marker.setStrokeWidth(0.32)
        marker.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        sym_pt = QgsMarkerSymbol([marker])
        sym_pt.setOpacity(0.90)
        kml_layer.setRenderer(QgsSingleSymbolRenderer(sym_pt))
    elif gtype == QgsWkbTypes.GeometryType.PolygonGeometry:
        poly = QgsSimpleFillSymbolLayer(
            QColor(245, 158, 11, 38),
            BRUSH_SOLID,
            QColor("#b45309"),
            PEN_DASH,
            0.35,
        )
        poly.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
        kml_layer.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol([poly])))


def _build_sql_color_case_expr(
    col_name: str,
    specs: Sequence[tuple[float, float, str, str]],
) -> str:
    if not specs:
        return "'#21918c'"
    if len(specs) == 1:
        return f"'{specs[0][2]}'"
    qcol = _quote_ident(col_name)
    clauses: list[str] = []
    for _, hi, hex_col, _ in specs[:-1]:
        clauses.append(f"WHEN {qcol} <= {hi:.17g} THEN '{hex_col}'")
    default_hex = specs[-1][2]
    return f"CASE {' '.join(clauses)} ELSE '{default_hex}' END"


def _apply_25d_surface_renderer(
    surface_layer: QgsVectorLayer,
    col_name: str,
    specs: Sequence[tuple[float, float, str, str]],
) -> None:
    unit_per_meter = (1.0 / 111320.0) if surface_layer.crs().isGeographic() else 1.0
    finite_vals = _extract_finite_column_values(surface_layer, col_name)
    qcol = _quote_ident(col_name)

    min_h = 10.0 * unit_per_meter
    max_h = 62.0 * unit_per_meter
    mid_h = 24.0 * unit_per_meter

    if len(finite_vals) >= 2:
        arr = np.asarray(finite_vals, dtype=np.float64)
        vmin = float(np.min(arr))
        vmax = float(np.max(arr))
        vp95 = float(np.percentile(arr, 95.0))
        tol_25d = max(1e-300, 1e-12 * max(vmax - vmin, abs(vmin), abs(vmax)))
        if vp95 <= vmin + tol_25d:
            vp95 = vmax
        if vp95 > vmin + tol_25d:
            height_expr = (
                f"clamp({min_h:.17g}, "
                f"scale_linear(coalesce({qcol}, {vmin:.17g}), "
                f"{vmin:.17g}, {vp95:.17g}, {min_h:.17g}, {max_h:.17g}), "
                f"{max_h:.17g})"
            )
        else:
            height_expr = f"{mid_h:.17g}"
    elif surface_layer.fields().indexFromName("extrude_height_m") >= 0:
        height_expr = f'coalesce("extrude_height_m", 24.0) * {unit_per_meter:.17g}'
    else:
        height_expr = f"{mid_h:.17g}"

    QgsExpressionContextUtils.setLayerVariable(surface_layer, "qgis_25d_height", height_expr)
    QgsExpressionContextUtils.setLayerVariable(surface_layer, "qgis_25d_angle", 70)

    r25 = Qgs25DRenderer()
    # Disable built-in grey @symbol_color wall shading & raster blur drop-shadow so SVG/PDF stay 100% vector
    r25.setWallShadingEnabled(False)
    r25.setShadowEnabled(False)

    color_expr = _build_sql_color_case_expr(col_name, specs)
    wall_fill_expr = f"darker({color_expr}, 138)"
    wall_stroke_expr = f"darker({color_expr}, 162)"

    syms = r25.symbols(QgsRenderContext())
    if syms:
        s0 = syms[0]
        for idx in range(s0.symbolLayerCount()):
            sl = s0.symbolLayer(idx)
            geom_expr = sl.geometryExpression().lower() if hasattr(sl, "geometryExpression") else ""
            sub = sl.subSymbol()
            if sub is None or sub.symbolLayerCount() == 0:
                continue
            leaf = sub.symbolLayer(0)
            if "translate" in geom_expr or (not geom_expr and idx == 2):
                leaf.setDataDefinedProperty(
                    _prop_enum("PropertyFillColor"),
                    QgsProperty.fromExpression(color_expr),
                )
                leaf.setDataDefinedProperty(
                    _prop_enum("PropertyStrokeColor"),
                    QgsProperty.fromExpression("'#0f172a'"),
                )
            elif "extrude" in geom_expr or (not geom_expr and idx == 1):
                leaf.setDataDefinedProperty(
                    _prop_enum("PropertyFillColor"),
                    QgsProperty.fromExpression(wall_fill_expr),
                )
                leaf.setDataDefinedProperty(
                    _prop_enum("PropertyStrokeColor"),
                    QgsProperty.fromExpression(wall_stroke_expr),
                )

    surface_layer.setRenderer(r25)


_EXTRUDED_25D_TOKENS: frozenset[str] = frozenset(
    {
        "extruded_25d",
        "columns_25d",
        "column_25d",
        "hex_25d",
        "dwell_25d",
        "2.5d",
        "25d",
        "columns",
        "extruded_columns",
        "2.5d_columns",
    }
)


def _is_extruded_25d_mode(bundle: "LayerBundle", surface_layer: QgsVectorLayer) -> bool:
    bundle_mode = str(getattr(bundle, "surface_mode", "") or "").strip().lower()
    if bundle_mode in _EXTRUDED_25D_TOKENS:
        return True
    prop_mode = str(surface_layer.customProperty("surface_mode", "") or "").strip().lower()
    if prop_mode in _EXTRUDED_25D_TOKENS:
        return True
    low_name = surface_layer.name().lower()
    if "2.5d" in low_name or "25d" in low_name:
        return True
    return isinstance(surface_layer.renderer(), Qgs25DRenderer)


def pick_default_target_field(
    result: MergeResult,
    target_field: Optional[str] = None,
) -> str:
    """Return explicit target_field if non-empty, else highest-priority primary pollutant or first numeric field."""
    req = str(target_field or "").strip()
    if req:
        return req
    for kw in ("pm 2.5", "pm2.5", "pm2,5", "no2", "pm 10", "pm10", "voc", "pm 1"):
        for col in result.numeric_fields:
            low = col.lower()
            if "aqi" not in low and kw in low:
                return col
    if result.numeric_fields:
        return result.numeric_fields[0]
    return "confidence_score"


def _apply_publication_symbology_impl(
    bundle: "LayerBundle",
    result: MergeResult,
    field_name: str,
    ramp_name: str = "Viridis",
    classification: str = "Quantile",
    classes: int = 7,
    use_who_bands: bool = False,
    persist_gpkg: bool = True,
) -> None:
    active_field = pick_default_target_field(result, field_name)
    effective_field = active_field
    master_grad_specs: list[tuple[float, float, str, str]] = []
    is_categorical_active = str(active_field).strip().lower() in _CATEGORICAL_FIELDS
    shared_hubs = summarize_stationary_hubs(result, active_field)
    shared_jitter_ids = _find_indoor_jitter_segment_ids(result, shared_hubs)

    # 1. Observed GPS Anchors (suppress indoor co-located anchor pileup under Stay-Hub centroids)
    if is_layer_alive(bundle.anchors_layer) and isinstance(bundle.anchors_layer, QgsVectorLayer):
        _style_anchors_layer(bundle.anchors_layer, hubs=shared_hubs)

    # 2. Sensor Measurements
    if is_layer_alive(bundle.points_layer) and isinstance(bundle.points_layer, QgsVectorLayer):
        pts_layer = bundle.points_layer
        pts_col_map = parse_layer_field_col_map(pts_layer)
        rev_pts_col_map = {v: k for k, v in pts_col_map.items()}
        direct_pts_col = _resolve_layer_metric_field(
            pts_layer,
            active_field,
            fallback_candidates=(),
        )
        pts_col = direct_pts_col or _resolve_layer_metric_field(
            pts_layer,
            "",
            fallback_candidates=(*result.numeric_fields, "confidence_score", "regime"),
        )
        if direct_pts_col is not None:
            logical_pts_field = rev_pts_col_map.get(direct_pts_col, active_field)
        elif pts_col is not None:
            logical_pts_field = rev_pts_col_map.get(pts_col, pts_col)
            has_direct_elsewhere = (
                (
                    is_layer_alive(bundle.routes_layer)
                    and isinstance(bundle.routes_layer, QgsVectorLayer)
                    and _resolve_layer_metric_field(bundle.routes_layer, active_field) is not None
                )
                or (
                    is_layer_alive(bundle.surface_layer)
                    and isinstance(bundle.surface_layer, QgsVectorLayer)
                    and _resolve_layer_metric_field(bundle.surface_layer, active_field) is not None
                )
            )
            if not has_direct_elsewhere:
                effective_field = logical_pts_field
        else:
            logical_pts_field = active_field

        pts_layer.setCustomProperty("edi/active_field", logical_pts_field)
        pts_layer.setCustomProperty(
            "edi/active_layer_col",
            pts_col if pts_col is not None else "__single__",
        )
        if str(pts_layer.customProperty("edi/keep_custom_layer_name", "") or "") != "1":
            pts_layer.setName(format_points_layer_display_name(logical_pts_field))
        pts_names = set(pts_layer.fields().names())
        has_regime = "regime" in pts_names
        has_source_row = "source_row" in pts_names
        hubs = (
            (
                shared_hubs
                if logical_pts_field == active_field
                else summarize_stationary_hubs(result, logical_pts_field)
            )
            if has_source_row
            else []
        )
        jitter_pt_rows = (
            _find_indoor_jitter_point_source_rows(result, shared_jitter_ids, hubs)
            if has_source_row
            else []
        )
        reserved_hub_rows = {int(h.rep_source_row) for h in hubs[:12]}
        start_sr, end_sr, start_ll, end_ll = (
            _resolve_terminal_source_rows(result, reserved_hub_rows)
            if has_source_row
            else (None, None, None, None)
        )
        term_list = [sr for sr in (start_sr, end_sr) if sr is not None]
        hub_size_expr, hub_stroke_expr = _build_hub_symbol_expressions(
            hubs,
            has_regime=has_regime,
            has_source_row=has_source_row,
            jitter_point_rows=jitter_pt_rows,
            terminal_rows=term_list,
        )

        def _make_pt_sym(col_val: QColor) -> QgsMarkerSymbol:
            return _build_point_symbol(
                col_val,
                has_regime=has_regime,
                opacity=0.92,
                size_expr=hub_size_expr,
                stroke_expr=hub_stroke_expr,
            )

        if pts_col is not None and _is_field_categorical(pts_layer, pts_col, result):
            is_categorical_active = True
            cats = _extract_distinct_categories(pts_layer, pts_col)
            if not cats and pts_col == "regime":
                cats = ["exact_match", "dwell_hold", "transit_interpolated", "boundary_hold"]
            elif not cats:
                cats = ["observed"]
            cat_items: list[QgsRendererCategory] = []
            for idx, cval in enumerate(cats):
                col, disp_lbl = resolve_category_color_and_label(cval, idx)
                cat_items.append(QgsRendererCategory(cval, _make_pt_sym(col), disp_lbl))
            pts_layer.setRenderer(QgsCategorizedSymbolRenderer(pts_col, cat_items))
        elif pts_col is not None:
            grad_rend, pts_specs = _build_graduated_renderer(
                layer=pts_layer,
                col_name=pts_col,
                symbol_factory=_make_pt_sym,
                ramp_name=ramp_name,
                classification=classification,
                classes=classes,
                use_who_bands=use_who_bands,
                opacity=0.92,
                semantic_field_name=logical_pts_field,
            )
            pts_layer.setRenderer(grad_rend)
            if (
                logical_pts_field.lower() == effective_field.lower()
                and pts_specs
                and pts_specs[0][3] != "No valid data"
            ):
                master_grad_specs = list(pts_specs)
        else:
            pts_layer.setRenderer(QgsSingleSymbolRenderer(_make_pt_sym(QColor("#0d9488"))))
        _apply_stationary_hub_order_and_labels(
            pts_layer,
            hubs,
            logical_pts_field,
            start_row=start_sr,
            end_row=end_sr,
            start_ll=start_ll,
            end_ll=end_ll,
        )
        if hasattr(pts_layer, "setMapTipTemplate") and pts_col is not None:
            m_lbl, u_lbl = _short_metric_label_and_unit(logical_pts_field)
            q_pts_col = _quote_ident(pts_col)
            u_suf = f" {u_lbl}" if u_lbl and u_lbl != "%" else u_lbl
            pts_layer.setMapTipTemplate(
                "<div style='font-family:Segoe UI,sans-serif;font-size:8pt;padding:4px 6px;'>"
                f"<b>{m_lbl}:</b> [% round({q_pts_col}, 2) %]{u_suf}<br/>"
                "<b>Mode:</b> [% \"regime\" %] ([% \"movement_mode\" %])<br/>"
                "<b>GPS Confidence:</b> [% round(\"confidence_score\", 0) %]%</div>"
            )

    # 3. Directional Trajectory Segments (synchronized to master_grad_specs & HUMAN_CATEGORY_TAXONOMY)
    if is_layer_alive(bundle.routes_layer) and isinstance(bundle.routes_layer, QgsVectorLayer):
        rts_layer = bundle.routes_layer
        rts_field_names = set(rts_layer.fields().names())
        has_loc_method = "location_method" in rts_field_names
        has_len_m = "length_m" in rts_field_names
        has_seg_id = "segment_id" in rts_field_names
        jitter_ids = shared_jitter_ids if has_seg_id else []
        rts_col = _resolve_layer_metric_field(rts_layer, effective_field)
        if rts_col is not None and _is_field_categorical(rts_layer, rts_col, result):
            cats = _extract_distinct_categories(rts_layer, rts_col)
            if cats:
                cat_items = []
                for idx, cval in enumerate(cats):
                    col, disp_lbl = resolve_category_color_and_label(cval, idx)
                    sym_line = _build_route_symbol(
                        col,
                        has_location_method=has_loc_method,
                        opacity=0.92,
                        has_length_m=has_len_m,
                        hidden_segment_ids=jitter_ids,
                        has_segment_id=has_seg_id,
                    )
                    cat_items.append(QgsRendererCategory(cval, sym_line, disp_lbl))
                rts_layer.setRenderer(QgsCategorizedSymbolRenderer(rts_col, cat_items))
            else:
                rts_layer.setRenderer(
                    QgsSingleSymbolRenderer(
                        _build_route_symbol(
                            QColor("#475569"),
                            has_location_method=has_loc_method,
                            opacity=0.88,
                            has_length_m=has_len_m,
                            hidden_segment_ids=jitter_ids,
                            has_segment_id=has_seg_id,
                        )
                    )
                )
        elif rts_col is not None and _extract_finite_column_values(rts_layer, rts_col):
            rts_vals = _extract_finite_column_values(rts_layer, rts_col)
            rts_sym_fn = lambda c: _build_route_symbol(  # noqa: E731
                c,
                has_location_method=has_loc_method,
                opacity=0.92,
                has_length_m=has_len_m,
                hidden_segment_ids=jitter_ids,
                has_segment_id=has_seg_id,
            )
            if master_grad_specs:
                grad_rts, _ = _build_renderer_from_master_specs(
                    col_name=rts_col,
                    master_specs=master_grad_specs,
                    finite_vals=rts_vals,
                    symbol_factory=rts_sym_fn,
                    ramp_name=ramp_name,
                    classification=classification,
                    opacity=0.92,
                )
            else:
                grad_rts, rts_specs = _build_graduated_renderer(
                    layer=rts_layer,
                    col_name=rts_col,
                    symbol_factory=rts_sym_fn,
                    ramp_name=ramp_name,
                    classification=classification,
                    classes=classes,
                    use_who_bands=use_who_bands,
                    opacity=0.92,
                    semantic_field_name=effective_field,
                )
                if rts_specs and rts_specs[0][3] != "No valid data":
                    master_grad_specs = list(rts_specs)
            rts_layer.setRenderer(grad_rts)
        else:
            rts_layer.setRenderer(
                QgsSingleSymbolRenderer(
                    _build_route_symbol(
                        QColor("#475569" if is_categorical_active else "#0d9488"),
                        has_location_method=has_loc_method,
                        opacity=0.88,
                        has_length_m=has_len_m,
                        hidden_segment_ids=jitter_ids,
                        has_segment_id=has_seg_id,
                    )
                )
            )
        if hasattr(rts_layer, "setMapTipTemplate"):
            rts_layer.setMapTipTemplate(
                "<div style='font-family:Segoe UI,sans-serif;font-size:8pt;padding:4px 6px;'>"
                "<b>Street Segment #[% \"segment_id\" %]</b> ([% \"movement_mode\" %])<br/>"
                "Length: [% round(\"length_m\", 1) %] m &middot; "
                "Speed: [% round(\"speed_kmh\", 1) %] km/h</div>"
            )

    # 4. 95% Positional Uncertainty Ellipses
    if is_layer_alive(bundle.uncertainty_layer) and isinstance(bundle.uncertainty_layer, QgsVectorLayer):
        _style_uncertainty_layer(bundle.uncertainty_layer)

    # 5. Urban Exposure Surface (Synchronized to master_grad_specs or Neutral Footprint in Categorical Mode)
    if is_layer_alive(bundle.surface_layer) and isinstance(bundle.surface_layer, QgsVectorLayer):
        surf_layer = bundle.surface_layer
        raw_surf_map = surf_layer.customProperty("edi/field_col_map", None)
        has_surf_map = raw_surf_map is not None and str(raw_surf_map).strip() != ""
        surf_fallbacks = () if has_surf_map else ("mean_value", "value", "mean_confidence")
        surf_col = _resolve_layer_metric_field(
            surf_layer,
            effective_field,
            fallback_candidates=surf_fallbacks,
        )
        is_25d = _is_extruded_25d_mode(bundle, surf_layer)
        if surf_col is not None and not _is_field_categorical(surf_layer, surf_col, result):
            surf_vals = _extract_finite_column_values(surf_layer, surf_col)
            surf_sym_fn = lambda c: _build_surface_fill_symbol(c, opacity=0.38)  # noqa: E731
            if master_grad_specs and surf_vals and (use_who_bands or not is_25d):
                grad_surf, surf_specs = _build_renderer_from_master_specs(
                    col_name=surf_col,
                    master_specs=master_grad_specs,
                    finite_vals=surf_vals,
                    symbol_factory=surf_sym_fn,
                    ramp_name=ramp_name,
                    classification=classification,
                    opacity=0.38,
                )
            else:
                grad_surf, surf_specs = _build_graduated_renderer(
                    layer=surf_layer,
                    col_name=surf_col,
                    symbol_factory=surf_sym_fn,
                    ramp_name=ramp_name,
                    classification=classification,
                    classes=classes,
                    use_who_bands=use_who_bands,
                    opacity=0.38,
                    semantic_field_name=effective_field,
                )
            if is_25d:
                _apply_25d_surface_renderer(surf_layer, surf_col, surf_specs)
            else:
                surf_layer.setRenderer(grad_surf)
        elif surf_col is not None:
            cats = _extract_distinct_categories(surf_layer, surf_col) or ["surface"]
            cat_items = []
            for idx, cval in enumerate(cats):
                col, disp_lbl = resolve_category_color_and_label(cval, idx)
                cat_items.append(
                    QgsRendererCategory(
                        cval,
                        _build_surface_fill_symbol(col, opacity=0.38),
                        disp_lbl,
                    )
                )
            surf_layer.setRenderer(QgsCategorizedSymbolRenderer(surf_col, cat_items))
        elif is_25d:
            _apply_25d_surface_renderer(
                surf_layer,
                "extrude_height_m",
                [(0.0, 100.0, "#0d9488", "surface")],
            )
        elif is_categorical_active:
            neutral_sl = QgsSimpleFillSymbolLayer(
                QColor(148, 163, 184, 38),
                BRUSH_SOLID,
                QColor(148, 163, 184, 110),
                PEN_SOLID,
                0.12,
            )
            neutral_sl.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
            surf_layer.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol([neutral_sl])))
        else:
            surf_layer.setRenderer(
                QgsSingleSymbolRenderer(
                    _build_surface_fill_symbol(QColor("#0d9488"), opacity=0.36)
                )
            )

    # 6. Reference KML/GPX Trajectory
    if is_layer_alive(bundle.kml_layer) and isinstance(bundle.kml_layer, QgsVectorLayer):
        _style_kml_layer(bundle.kml_layer)

    if persist_gpkg:
        # Pass 1: Persist updated default styles to GeoPackage layer_styles across all bundle layers
        gpkg_paths: set[Path] = set()
        for lyr in bundle.all_layers():
            if save_layer_default_style(lyr):
                gp = extract_gpkg_path(lyr)
                if gp is not None:
                    gpkg_paths.add(gp)

        for gp in gpkg_paths:
            ensure_gpkg_delete_journal_mode(gp)

        # Pass 2: Reload every alive OGR data provider BEFORE triggering repaints
        for lyr in bundle.all_layers():
            if lyr.providerType() == "ogr":
                prov = lyr.dataProvider()
                if prov is not None:
                    prov.reloadData()
            lyr.triggerRepaint()
    else:
        for lyr in bundle.all_layers():
            lyr.triggerRepaint()


def apply_publication_symbology(
    bundle: "LayerBundle",
    result: MergeResult,
    field_name: str,
    ramp_name: str = "Viridis",
    classification: str = "Quantile",
    classes: int = 7,
    use_who_bands: bool = False,
) -> None:
    """Apply coordinated publication cartography across all 6 trajectory layers and persist GPKG styles."""
    _apply_publication_symbology_impl(
        bundle=bundle,
        result=result,
        field_name=field_name,
        ramp_name=ramp_name,
        classification=classification,
        classes=classes,
        use_who_bands=use_who_bands,
        persist_gpkg=True,
    )


__all__ = [
    "HUMAN_CATEGORY_TAXONOMY",
    "OKABE_ITO_PALETTE",
    "SUPPORTED_CLASSIFICATIONS",
    "SUPPORTED_COLOR_RAMPS",
    "StationaryHubSummary",
    "_format_clean_metric_number",
    "_short_metric_label_and_unit",
    "apply_publication_symbology",
    "format_points_layer_display_name",
    "format_publication_field_title",
    "format_stay_hub_schedule_entries",
    "humanize_category_token",
    "is_recognized_health_pollutant",
    "pick_default_target_field",
    "resolve_category_color_and_label",
    "resolve_color_ramp",
    "resolve_who_aqi_bands",
    "summarize_stationary_hubs",
]
