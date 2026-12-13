# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Typed data models and interface contracts for trajectory reconstruction."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Iterator, Optional, Sequence

MERGED_LEADING_FIELDS: tuple[str, ...] = (
    "source_row",
    "timestamp",
    "datetime_utc",
    "latitude",
    "longitude",
    "raw_latitude",
    "raw_longitude",
    "raw_gps_accuracy_m",
    "refinement_shift_m",
)

MERGED_TRAILING_FIELDS: tuple[str, ...] = (
    "refinement_status",
    "scientific_method",
    "regime",
    "location_method",
    "movement_mode",
    "confidence_score",
    "uncertainty_radius_95_m",
    "sigma_along_m",
    "sigma_cross_m",
    "azimuth_deg",
    "speed_mps",
    "gap_seconds",
    "anchor_distance_m",
    "session_id",
    "dwell_cluster_id",
    "notes",
)

MERGED_METADATA_FIELDS: tuple[str, ...] = MERGED_LEADING_FIELDS + MERGED_TRAILING_FIELDS


def describe_refinement_status(
    regime: str,
    location_method: str,
    movement_mode: str,
    notes: str = "",
) -> str:
    """Return a concise, self-explanatory spatial refinement action tag for CSV/GeoPackage rows."""
    reg = str(regime or "").strip().lower()
    meth = str(location_method or "").strip().lower()
    mode = str(movement_mode or "").strip().lower()
    nt = str(notes or "").strip().lower()

    if reg == "unresolved_gap" or meth == "unresolved":
        if "subway" in nt or "underground" in nt:
            return "Suppressed_Underground_Tunnel"
        return "Unresolved_Long_Gap"
    if reg == "dwell_hold" or meth == "dwell_cluster":
        return "Stay_Hub_Centroid"
    if meth in {"hmm_local_network", "osrm_network", "hmm_osrm_network"}:
        if mode == "walking":
            return "Sidewalk_Network_Locked"
        if mode == "cycling":
            return "Cycle_Lane_Network_Locked"
        if mode == "driving":
            return "Traffic_Lane_Network_Locked"
        return "Street_Network_Locked"
    if meth == "hmm_rail_surface":
        return "Surface_Rail_Corridor_Locked"
    if meth in {"hmm_rail_underground", "corridor_metro"}:
        return "Subway_Tunnel_Corridor"
    if reg == "exact_match" or meth == "exact_match":
        if mode == "stationary":
            return "Stay_Hub_Direct_GNSS"
        return "Direct_GNSS_Street_Refined"
    if reg == "boundary_hold" or meth == "boundary_anchor_hold":
        return "Boundary_Anchor_Clamped"
    return "Kinematic_Trajectory_Interpolated"


def describe_scientific_method(regime: str, location_method: str) -> str:
    """Return a concise, human-readable scientific reconstruction method label."""
    reg = str(regime or "").strip().lower()
    meth = str(location_method or "").strip().lower()
    if reg == "unresolved_gap" or meth == "unresolved":
        return "Space-Time Gap Suppression"
    mapping = {
        "exact_match": "Inverse-Variance GNSS Co-Match + Street/Hub Snap",
        "dwell_cluster": "Huber M-Estimator Robust Stay-Hub Centroid",
        "hmm_local_network": "Viterbi HMM + Dijkstra Street/Sidewalk Map-Matching",
        "hmm_rail_surface": "Viterbi HMM Surface Rail/Tram Corridor Matching",
        "hmm_rail_underground": "Viterbi HMM Underground Metro Corridor",
        "osrm_network": "OSRM Shortest-Path Street Network Routing",
        "hmm_osrm_network": "OSRM Street Network Map-Matching",
        "kalman_rts": "Constant-Velocity Kalman Filter + RTS Smoother",
        "turn_damped_pchip": "Turn-Damped C1 Geodesic Hermite (PCHIP)",
        "corridor_metro": "Anisotropic Rapid-Transit Geodesic Corridor",
        "linear_slerp": "Spherical Linear Geodesic Interpolation (SLERP)",
        "linear_baseline": "Spherical Linear Geodesic Interpolation (SLERP)",
        "linear": "Spherical Linear Geodesic Interpolation (SLERP)",
        "nearest_neighbor": "Nearest-Timestamp GNSS Baseline",
        "boundary_anchor_hold": "Space-Time Boundary Anchor Hold",
    }
    if meth in mapping:
        return mapping[meth]
    if reg == "dwell_hold":
        return "Huber M-Estimator Robust Stay-Hub Centroid"
    if reg == "exact_match":
        return "Inverse-Variance GNSS Co-Match + Street/Hub Snap"
    return meth.replace("_", " ").title() if meth else "Kinematic Reconstruction"


_INT_TOKEN_RE = re.compile(r"^[+-]?\d+$")

_NONFINITE_FLOAT_TOKENS: frozenset[str] = frozenset(
    {
        "nan",
        "+nan",
        "-nan",
        "inf",
        "+inf",
        "-inf",
        "infinity",
        "+infinity",
        "-infinity",
    }
)


def is_nonfinite_float_token(raw: object) -> bool:
    """Return True if raw is a non-finite float or a case-insensitive NaN/Inf token."""
    if isinstance(raw, bool) or raw is None:
        return False
    if isinstance(raw, float):
        return not math.isfinite(raw)
    if isinstance(raw, str):
        tok = raw.strip().lower()
        if not tok:
            return False
        if tok in _NONFINITE_FLOAT_TOKENS:
            return True
        try:
            fval = float(tok)
        except ValueError:
            return False
        return not math.isfinite(fval)
    return False


def _clean_optional_float(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    return fval


def _clean_float_zero(val: float) -> float:
    fval = float(val)
    return fval if math.isfinite(fval) else 0.0


@dataclass(frozen=True)
class LonLat:
    """Immutable WGS84 coordinate pair ordered as (lon, lat) per RFC 7946."""

    lon: float
    lat: float

    def __iter__(self) -> Iterator[float]:
        yield self.lon
        yield self.lat

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int) -> float:
        if index in (0, -2):
            return self.lon
        if index in (1, -1):
            return self.lat
        raise IndexError(f"LonLat index out of range: {index}")


@dataclass
class MeasureRecord:
    """Single environmental sensor measurement record."""

    source_row: int
    timestamp: float
    datetime_utc: str
    values: dict[str, str] = field(default_factory=dict)
    numeric_values: dict[str, Optional[float]] = field(default_factory=dict)


@dataclass
class PositionRecord:
    """Single GNSS or track position anchor record."""

    source_row: int
    timestamp: float
    datetime_utc: str
    latitude: float
    longitude: float
    accuracy_m: float = 8.0
    speed_mps: Optional[float] = None
    altitude_m: Optional[float] = None
    is_outlier: bool = False
    outlier_reason: str = ""
    raw: dict[str, str] = field(default_factory=dict)


@dataclass
class MergedRecord:
    """Spatio-temporally reconstructed environmental measurement record."""

    source_row: int
    timestamp: float
    datetime_utc: str
    latitude: Optional[float]
    longitude: Optional[float]
    values: dict[str, str]
    numeric_values: dict[str, Optional[float]]
    regime: str
    location_method: str
    movement_mode: str
    confidence_score: int
    uncertainty_radius_95_m: Optional[float]
    sigma_along_m: Optional[float]
    sigma_cross_m: Optional[float]
    azimuth_deg: float
    speed_mps: Optional[float]
    gap_seconds: Optional[float]
    anchor_distance_m: Optional[float]
    session_id: int
    dwell_cluster_id: Optional[int]
    notes: str = ""
    raw_latitude: Optional[float] = None
    raw_longitude: Optional[float] = None
    raw_gps_accuracy_m: Optional[float] = None
    refinement_shift_m: Optional[float] = None
    refinement_status: str = ""
    scientific_method: str = ""

    def to_row_dict(self, measure_fields: Optional[Sequence[str]] = None) -> dict[str, object]:
        """Serialize record into a schema-consistent typed dictionary."""
        active_fields = list(self.values.keys()) if measure_fields is None else list(measure_fields)
        ts_clean = _clean_optional_float(self.timestamp)
        ts_out: object
        if ts_clean is None:
            ts_out = None
        elif ts_clean.is_integer():
            ts_out = int(ts_clean)
        else:
            ts_out = ts_clean

        row: dict[str, object] = {
            "source_row": int(self.source_row),
            "timestamp": ts_out,
            "datetime_utc": str(self.datetime_utc),
            "latitude": _clean_optional_float(self.latitude),
            "longitude": _clean_optional_float(self.longitude),
            "raw_latitude": _clean_optional_float(self.raw_latitude),
            "raw_longitude": _clean_optional_float(self.raw_longitude),
            "raw_gps_accuracy_m": _clean_optional_float(self.raw_gps_accuracy_m),
            "refinement_shift_m": _clean_optional_float(self.refinement_shift_m),
        }

        for col in active_fields:
            if col in MERGED_METADATA_FIELDS:
                continue
            num_val = self.numeric_values.get(col)
            raw_obj = self.values.get(col, "")
            raw_str = "" if (raw_obj is None or is_nonfinite_float_token(raw_obj)) else str(raw_obj)
            if num_val is not None and math.isfinite(float(num_val)):
                fnum = float(num_val)
                stripped = raw_str.strip()
                if stripped and _INT_TOKEN_RE.match(stripped) and float(int(stripped)) == fnum:
                    row[col] = int(stripped)
                else:
                    row[col] = fnum
            elif raw_str != "":
                row[col] = raw_str
            elif col.strip().lower() in ("date", "date (utc)", "datetime", "datetime (utc)") and self.datetime_utc:
                row[col] = str(self.datetime_utc)
            else:
                row[col] = None

        az = float(self.azimuth_deg) % 360.0 if math.isfinite(float(self.azimuth_deg)) else 0.0
        if az >= 360.0 or az < 0.0:
            az = 0.0

        ref_status = (
            str(self.refinement_status)
            if str(self.refinement_status).strip()
            else describe_refinement_status(
                self.regime, self.location_method, self.movement_mode, self.notes
            )
        )
        sci_method = (
            str(self.scientific_method)
            if str(self.scientific_method).strip()
            else describe_scientific_method(self.regime, self.location_method)
        )

        row["refinement_status"] = ref_status
        row["scientific_method"] = sci_method
        row["regime"] = str(self.regime)
        row["location_method"] = str(self.location_method)
        row["movement_mode"] = str(self.movement_mode)
        row["confidence_score"] = int(self.confidence_score)
        row["uncertainty_radius_95_m"] = _clean_optional_float(self.uncertainty_radius_95_m)
        row["sigma_along_m"] = _clean_optional_float(self.sigma_along_m)
        row["sigma_cross_m"] = _clean_optional_float(self.sigma_cross_m)
        row["azimuth_deg"] = az
        row["speed_mps"] = _clean_optional_float(self.speed_mps)
        row["gap_seconds"] = _clean_optional_float(self.gap_seconds)
        row["anchor_distance_m"] = _clean_optional_float(self.anchor_distance_m)
        row["session_id"] = int(self.session_id)
        row["dwell_cluster_id"] = int(self.dwell_cluster_id) if self.dwell_cluster_id is not None else None
        row["notes"] = str(self.notes)
        return row


@dataclass
class TrajectorySegment:
    """Reconstructed trajectory polyline segment between consecutive clean GNSS anchors."""

    segment_id: int
    session_id: int
    start_timestamp: float
    end_timestamp: float
    location_method: str
    movement_mode: str
    length_m: float
    duration_s: float
    mean_speed_mps: float
    mean_confidence: float
    mean_uncertainty_m: float
    coordinates: list[LonLat]
    pollutant_means: dict[str, float] = field(default_factory=dict)
    pollutant_maxima: dict[str, float] = field(default_factory=dict)


@dataclass
class EngineOptions:
    """Configuration options controlling filtering, map-matching, and interpolation."""

    interpolation_method: str = "auto_hybrid"
    exact_match_seconds: float = 5.0
    dwell_radius_m: float = 30.0
    dwell_min_seconds: float = 180.0
    max_dwell_gap_seconds: float = 3600.0
    max_interpolation_gap_seconds: float = 1800.0
    boundary_hold_seconds: float = 90.0
    allow_coarse_long_gap_hold: bool = False
    enable_spike_filter: bool = True
    spike_min_jump_m: float = 45.0
    spike_detour_ratio: float = 0.30
    mask_sentinel_zeros: bool = True
    deduplicate_measures: bool = True
    prefer_network: bool = False
    osrm_base_url: str = ""
    max_snap_distance_m: float = 120.0
    conformal_calibrate: bool = True
    smart_autopilot: bool = False
    auto_fetch_osm_streets: bool = False
    overpass_url: str = "https://overpass-api.de/api/interpreter"
    extended_dwell_max_gap_seconds: float = 0.0
    extended_dwell_radius_m: float = 85.0


@dataclass
class MergeDiagnostics:
    """Audit counts and calibration diagnostics emitted by MergeEngine."""

    total_measures_raw: int = 0
    total_measures_dedup: int = 0
    duplicates_removed: int = 0
    sentinel_zeros_masked: int = 0
    total_positions_raw: int = 0
    multipath_outliers_flagged: int = 0
    clean_positions_used: int = 0
    dwell_clusters_found: int = 0
    resolved_count: int = 0
    interpolated_count: int = 0
    unresolved_count: int = 0
    method_counts: dict[str, int] = field(default_factory=dict)
    regime_counts: dict[str, int] = field(default_factory=dict)
    mode_counts: dict[str, int] = field(default_factory=dict)
    conformal_q95_by_mode: dict[str, float] = field(default_factory=dict)
    detected_projected_epsg: Optional[int] = None
    messages: list[str] = field(default_factory=list)


@dataclass
class MergeResult:
    """Complete output bundle returned by MergeEngine.merge."""

    records: list[MergedRecord]
    segments: list[TrajectorySegment]
    clean_positions: list[PositionRecord]
    flagged_outliers: list[PositionRecord]
    field_order: list[str]
    numeric_fields: list[str]
    field_types: dict[str, str]
    diagnostics: MergeDiagnostics


@dataclass
class MethodValidationMetrics:
    """Quantitative error and uncertainty coverage statistics for one method and holdout mode."""

    method: str
    holdout_mode: str
    n_evaluated: int
    mean_error_m: float
    median_error_m: float
    p90_error_m: float
    max_error_m: float
    rmse_m: float
    improvement_vs_legacy_pct: float
    empirical_coverage_95: float


@dataclass
class ValidationReport:
    """Cross-validation report comparing trajectory reconstruction methods against baselines."""

    metrics: list[MethodValidationMetrics]
    best_method: str
    best_median_error_m: float
    best_rmse_m: float
    legacy_median_error_m: float
    legacy_rmse_m: float
    per_point_errors: dict[str, list[float]]
    summary_text: str

    def to_dict(self) -> dict[str, object]:
        """Serialize report into a strict JSON-compatible native Python dictionary."""
        return {
            "metrics": [
                {
                    "method": str(m.method),
                    "holdout_mode": str(m.holdout_mode),
                    "n_evaluated": int(m.n_evaluated),
                    "mean_error_m": _clean_float_zero(m.mean_error_m),
                    "median_error_m": _clean_float_zero(m.median_error_m),
                    "p90_error_m": _clean_float_zero(m.p90_error_m),
                    "max_error_m": _clean_float_zero(m.max_error_m),
                    "rmse_m": _clean_float_zero(m.rmse_m),
                    "improvement_vs_legacy_pct": _clean_float_zero(m.improvement_vs_legacy_pct),
                    "empirical_coverage_95": _clean_float_zero(m.empirical_coverage_95),
                }
                for m in self.metrics
            ],
            "best_method": str(self.best_method),
            "best_median_error_m": _clean_float_zero(self.best_median_error_m),
            "best_rmse_m": _clean_float_zero(self.best_rmse_m),
            "legacy_median_error_m": _clean_float_zero(self.legacy_median_error_m),
            "legacy_rmse_m": _clean_float_zero(self.legacy_rmse_m),
            "per_point_errors": {
                str(k): [_clean_float_zero(v) for v in vals]
                for k, vals in self.per_point_errors.items()
            },
            "summary_text": str(self.summary_text),
        }
