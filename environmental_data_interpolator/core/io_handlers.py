# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Schema-adaptive CSV, KML, GPX, and GeoJSON I/O handlers and sanitizers."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Optional, Sequence
import zipfile
import zlib

from osgeo import gdal, ogr
from qgis.core import (
    NULL,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsGeometry,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QDate, QDateTime, QTime, Qt, QVariant

from .geodesy import (
    CHI2_2D_95_SCALE,
    cumulative_arc_lengths_m,
    is_valid_lon_lat,
    normalize_longitude_deg,
    split_antimeridian_linestring,
    uncertainty_ellipse_polygons,
)
from .models import (
    MERGED_LEADING_FIELDS,
    MERGED_METADATA_FIELDS,
    MERGED_TRAILING_FIELDS,
    MeasureRecord,
    MergedRecord,
    MergeResult,
    PositionRecord,
    is_nonfinite_float_token,
)

gdal.DontUseExceptions()
ogr.DontUseExceptions()

TIMESTAMP_ALIASES: tuple[str, ...] = (
    "timestamp",
    "time",
    "epoch",
    "unix timestamp",
    "unix time",
    "timestamp utc",
    "ts",
    "time s",
    "timestamp ms",
    "epoch ms",
    "utc timestamp",
)

DATETIME_ALIASES: tuple[str, ...] = (
    "date (utc)",
    "datetime utc",
    "datetime (utc)",
    "date utc",
    "date",
    "datetime",
    "utc",
    "iso time",
    "isotime",
    "created at",
    "recorded at",
    "time utc",
    "date time",
    "when",
    "begin",
)

LAT_ALIASES: tuple[str, ...] = (
    "latitude",
    "lat",
    "lat deg",
    "latitude deg",
    "gps lat",
    "gps latitude",
    "latitude (deg)",
    "y",
)

LON_ALIASES: tuple[str, ...] = (
    "longitude",
    "lon",
    "lng",
    "long",
    "lon deg",
    "longitude deg",
    "gps lon",
    "gps longitude",
    "longitude (deg)",
    "x",
)

ACCURACY_ALIASES: tuple[str, ...] = (
    "accuracy m",
    "accuracy",
    "horizontal accuracy",
    "hacc",
    "acc",
    "acc m",
    "gps accuracy",
    "accuracy (m)",
    "eph",
    "positional accuracy",
)

HDOP_ALIASES: tuple[str, ...] = (
    "hdop",
    "h dop",
    "horizontal dop",
    "pdop",
)

SPEED_MPS_ALIASES: tuple[str, ...] = (
    "speed mps",
    "speed (m/s)",
    "speed m/s",
    "speed",
    "velocity",
    "ground speed",
    "sog",
)

SPEED_KMH_ALIASES: tuple[str, ...] = (
    "speed kmh",
    "speed (km/h)",
    "speed km/h",
    "speed kph",
)

ALTITUDE_ALIASES: tuple[str, ...] = (
    "altitude m",
    "altitude",
    "alt",
    "ele",
    "elevation",
    "elevation m",
    "altitude (m)",
    "height",
    "gps alt",
)

_NORM_SPACE_RE = re.compile(r"[\s_\-]+")
_INT_RE = re.compile(r"^[+-]?\d+$")
_GX_MULTITRACK_BLOCK_RE = re.compile(
    r"<gx:MultiTrack\b[^>]*>(.*?)</gx:MultiTrack>",
    re.IGNORECASE | re.DOTALL,
)
_GX_TRACK_BLOCK_RE = re.compile(r"<gx:Track\b[^>]*>(.*?)</gx:Track>", re.IGNORECASE | re.DOTALL)
_WHEN_TAG_RE = re.compile(r"<when(?:\s[^>]*)?>(.*?)</when>|<when(?:\s[^>]*)?/>", re.IGNORECASE | re.DOTALL)
_GX_COORD_TAG_RE = re.compile(
    r"<gx:coord(?:\s[^>]*)?>(.*?)</gx:coord>|<gx:coord(?:\s[^>]*)?/>",
    re.IGNORECASE | re.DOTALL,
)

TrackSignature = tuple[int, float, float, float, float]

MAX_VALID_EPOCH_SECONDS = 253402300799.0  # 9999-12-31T23:59:59Z
MAX_KMZ_MEMBER_COUNT = 256
MAX_KMZ_UNCOMPRESSED_BYTES = 64 * 1024 * 1024

_STRPTIME_FALLBACKS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S.%f",
    "%d/%m/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M:%S",
)


def _norm_header(name: str) -> str:
    return _NORM_SPACE_RE.sub(" ", name.strip().lower())


def _find_column(fieldnames: Sequence[str], aliases: Sequence[str]) -> Optional[str]:
    norm_to_orig: dict[str, str] = {}
    for col in fieldnames:
        key = _norm_header(col)
        if key not in norm_to_orig:
            norm_to_orig[key] = col
    for alias in aliases:
        norm_alias = _norm_header(alias)
        if norm_alias in norm_to_orig:
            return norm_to_orig[norm_alias]
    return None


def _detect_csv_delimiter(header_line: str) -> str:
    """Detect CSV delimiter (',', ';', or '\\t') by counting unquoted occurrences on header."""
    counts: dict[str, int] = {",": 0, ";": 0, "\t": 0}
    in_quotes = False
    n_chars = len(header_line)
    idx = 0
    while idx < n_chars:
        ch = header_line[idx]
        if ch == '"':
            if in_quotes and idx + 1 < n_chars and header_line[idx + 1] == '"':
                idx += 2
                continue
            in_quotes = not in_quotes
        elif (not in_quotes) and ch in counts:
            counts[ch] += 1
        idx += 1

    best_delim = ","
    best_count = 0
    for cand in (",", ";", "\t"):
        if counts[cand] > best_count:
            best_count = counts[cand]
            best_delim = cand

    if best_count > 0:
        return best_delim
    for cand in (",", ";", "\t"):
        if cand in header_line:
            return cand
    return ","


def _is_qgis_null(val: object) -> bool:
    if val is None or val == NULL:
        return True
    if isinstance(val, QVariant) and val.isNull():
        return True
    return False


def _validate_epoch_seconds(ts: float, raw: object = None) -> float:
    if not math.isfinite(ts) or ts < 0.0 or ts > MAX_VALID_EPOCH_SECONDS:
        raise ValueError(f"Timestamp out of supported UTC range [0, 9999-12-31]: {raw!r}")
    try:
        datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(f"Timestamp out of platform range: {raw!r}") from exc
    return ts


def format_utc(timestamp: float) -> str:
    """Format Unix epoch seconds as canonical ISO-8601 UTC string."""
    ts = _validate_epoch_seconds(float(timestamp), timestamp)
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(f"Timestamp out of platform range: {timestamp!r}") from exc


def parse_timestamp(
    raw: object,
    default_tz_offset_hours: float = 0.0,
    *,
    _ogr_unknown_tz_as_utc: bool = False,
) -> float:
    """Parse int/float epoch (s/ms/us/ns), QDateTime, or ISO-8601 string into Unix UTC seconds."""
    if _is_qgis_null(raw) or isinstance(raw, bool):
        raise ValueError("Empty or null timestamp value.")

    if isinstance(raw, QDateTime):
        if not raw.isValid():
            raise ValueError("Invalid QDateTime timestamp.")
        if _ogr_unknown_tz_as_utc and raw.timeSpec() == Qt.TimeSpec.LocalTime:
            d: QDate = raw.date()
            t: QTime = raw.time()
            utc_dt = QDateTime(d, t, Qt.TimeSpec.UTC)
            return _validate_epoch_seconds(float(utc_dt.toMSecsSinceEpoch()) / 1000.0, raw)
        return _validate_epoch_seconds(float(raw.toUTC().toMSecsSinceEpoch()) / 1000.0, raw)

    if isinstance(raw, (int, float)):
        fval = float(raw)
        if not math.isfinite(fval) or fval < 0.0:
            raise ValueError(f"Non-finite or negative numeric timestamp: {raw!r}")
        return _validate_epoch_seconds(_normalize_epoch_magnitude(fval), raw)

    text = str(raw).strip()
    if not text:
        raise ValueError("Blank timestamp string.")

    # Try numeric epoch string first
    numeric_ok = False
    fval = 0.0
    try:
        fval = float(text)
        numeric_ok = True
    except ValueError:
        numeric_ok = False

    if numeric_ok:
        if not math.isfinite(fval) or fval < 0.0:
            raise ValueError(f"Invalid numeric timestamp: {text!r}")
        return _validate_epoch_seconds(_normalize_epoch_magnitude(fval), raw)

    cleaned = text
    explicit_utc = False
    if cleaned.upper().endswith(" UTC"):
        cleaned = cleaned[:-4].strip()
        explicit_utc = True
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        dt = _parse_strptime_fallback(cleaned)

    if dt.tzinfo is None:
        if (not explicit_utc) and math.isfinite(default_tz_offset_hours) and abs(default_tz_offset_hours) > 1e-9:
            from datetime import timedelta

            dt = dt.replace(tzinfo=timezone(timedelta(hours=float(default_tz_offset_hours)))).astimezone(timezone.utc)
        else:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return _validate_epoch_seconds(float(dt.timestamp()), raw)


def _normalize_epoch_magnitude(val: float) -> float:
    if val < 1.0e11:
        return val
    if val < 1.0e14:
        return val / 1_000.0
    if val < 1.0e17:
        return val / 1_000_000.0
    return val / 1_000_000_000.0


def _parse_strptime_fallback(text: str) -> datetime:
    for fmt in _STRPTIME_FALLBACKS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError as exc:
            last_err = exc
    raise ValueError(f"Unrecognized timestamp format: {text!r}") from last_err


def _try_parse_finite_float(raw: object) -> Optional[float]:
    if _is_qgis_null(raw) or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _pollutant_stem(col_name: str) -> str:
    lower = col_name.strip().lower()
    if "(" in lower:
        prefix = lower.split("(", 1)[0]
    else:
        prefix = re.sub(r"\b(plume\s+)?aqi\b", "", lower)
    compact = re.sub(r"[\s_\-]+", "", prefix)
    return compact


def _detect_aqi_raw_pairs(fieldnames: Sequence[str]) -> list[tuple[str, str]]:
    """Pair raw pollutant concentration columns with corresponding AQI columns."""
    raw_by_stem: dict[str, str] = {}
    aqi_cols: list[tuple[str, str]] = []
    for col in fieldnames:
        norm = _norm_header(col)
        stem = _pollutant_stem(col)
        if not stem:
            continue
        if "aqi" in norm:
            aqi_cols.append((stem, col))
        elif norm not in TIMESTAMP_ALIASES and norm not in DATETIME_ALIASES:
            if stem not in raw_by_stem:
                raw_by_stem[stem] = col

    pairs: list[tuple[str, str]] = []
    for stem, aqi_col in aqi_cols:
        raw_col = raw_by_stem.get(stem)
        if raw_col is not None:
            pairs.append((raw_col, aqi_col))
    return pairs


def sanitize_measure_records(
    measures: Sequence[MeasureRecord],
    measure_fields: Sequence[str],
    mask_sentinel_zeros: bool = True,
    deduplicate: bool = True,
) -> tuple[list[MeasureRecord], dict[str, int]]:
    """Idempotently sort, deduplicate, and mask sentinel zeros on MeasureRecord sequences."""
    prior_stats: Optional[dict[str, int]] = None
    if measures:
        attached = getattr(measures[0], "_ingestion_stats", None)
        if isinstance(attached, dict) and attached.get("loaded_len") == len(measures):
            prior_stats = dict(attached)

    ts_col = _find_column(measure_fields, TIMESTAMP_ALIASES)
    dt_col = _find_column(measure_fields, DATETIME_ALIASES)
    non_time_cols = [c for c in measure_fields if c not in {ts_col, dt_col}]

    out_of_order = 0
    rejected_in_mem = 0
    prev_ts: Optional[float] = None
    cloned: list[MeasureRecord] = []
    for rec in measures:
        try:
            rec_ts = _validate_epoch_seconds(float(rec.timestamp), rec.timestamp)
        except (TypeError, ValueError):
            rejected_in_mem += 1
            continue
        if prev_ts is not None and rec_ts < prev_ts:
            out_of_order += 1
        prev_ts = rec_ts

        vals: dict[str, str] = {}
        for k, v in rec.values.items():
            sk = str(k)
            if v is None:
                vals[sk] = ""
            elif sk not in {ts_col, dt_col} and is_nonfinite_float_token(v):
                vals[sk] = ""
            else:
                vals[sk] = str(v)

        nums: dict[str, Optional[float]] = {}
        all_keys = list(dict.fromkeys(list(non_time_cols) + list(vals.keys()) + list(rec.numeric_values.keys())))
        for key in all_keys:
            if key in {ts_col, dt_col}:
                continue
            if key in rec.numeric_values and rec.numeric_values[key] is not None:
                fval = float(rec.numeric_values[key])  # type: ignore[arg-type]
                if math.isfinite(fval):
                    nums[key] = fval
                else:
                    nums[key] = None
                    if is_nonfinite_float_token(vals.get(key, "")):
                        vals[key] = ""
            else:
                nums[key] = _try_parse_finite_float(vals.get(key, ""))

        dt_utc = rec.datetime_utc if rec.datetime_utc else format_utc(rec_ts)
        cloned.append(
            MeasureRecord(
                source_row=int(rec.source_row),
                timestamp=rec_ts,
                datetime_utc=dt_utc,
                values=vals,
                numeric_values=nums,
            )
        )

    cloned.sort(key=lambda r: (r.timestamp, r.source_row))

    extra_dups = 0
    if deduplicate and cloned:
        dedup_cols = non_time_cols if non_time_cols else sorted(cloned[0].values.keys())
        by_key: dict[tuple[object, ...], MeasureRecord] = {}
        for rec in cloned:
            sig = (
                round(rec.timestamp, 6),
                tuple((col, rec.values.get(col, "").strip()) for col in dedup_cols if col not in {ts_col, dt_col}),
            )
            if sig in by_key:
                extra_dups += 1
            # Keep chronologically later source_row (pagination tail copy)
            by_key[sig] = rec
        cloned = sorted(by_key.values(), key=lambda r: (r.timestamp, r.source_row))

    extra_masked = 0
    extra_masked_rows = 0
    if mask_sentinel_zeros and cloned:
        candidate_fields = list(dict.fromkeys(list(measure_fields) + list(cloned[0].values.keys())))
        aqi_pairs = _detect_aqi_raw_pairs(candidate_fields)
        if aqi_pairs:
            for rec in cloned:
                row_masked = False
                for raw_col, aqi_col in aqi_pairs:
                    raw_num = rec.numeric_values.get(raw_col)
                    aqi_num = rec.numeric_values.get(aqi_col)
                    if raw_num is None and aqi_num is not None and abs(aqi_num) <= 1e-12:
                        rec.values[aqi_col] = ""
                        rec.numeric_values[aqi_col] = None
                        extra_masked += 1
                        row_masked = True
                if row_masked:
                    extra_masked_rows += 1

    if prior_stats is not None:
        raw_total = int(prior_stats.get("total_measures_raw", len(measures)))
        dups_total = int(prior_stats.get("duplicates_removed", 0)) + extra_dups
        masked_total = int(prior_stats.get("sentinel_zeros_masked", 0)) + extra_masked
        masked_rows_total = int(prior_stats.get("sentinel_zero_rows", 0)) + extra_masked_rows
        ooo_total = int(prior_stats.get("out_of_order_rows", out_of_order))
        rej_total = int(prior_stats.get("rejected_rows", 0)) + rejected_in_mem
    else:
        raw_total = len(measures) - rejected_in_mem
        dups_total = extra_dups
        masked_total = extra_masked
        masked_rows_total = extra_masked_rows
        ooo_total = out_of_order
        rej_total = rejected_in_mem

    stats = {
        "total_measures_raw": raw_total,
        "total_measures_dedup": len(cloned),
        "duplicates_removed": dups_total,
        "sentinel_zeros_masked": masked_total,
        "sentinel_zero_rows": masked_rows_total,
        "out_of_order_rows": ooo_total,
        "rejected_rows": rej_total,
    }
    if cloned:
        setattr(cloned[0], "_ingestion_stats", {**stats, "loaded_len": len(cloned)})
    return cloned, stats


def load_measures_csv(
    path: str | Path,
    mask_sentinel_zeros: bool = True,
    deduplicate: bool = True,
) -> tuple[list[MeasureRecord], list[str], dict[str, int]]:
    """Load and sanitize an environmental sensor CSV file with adaptive schema detection."""
    path_obj = Path(path)
    if not path_obj.exists():
        raise FileNotFoundError(f"Measures CSV file not found: {path_obj}")

    with path_obj.open("r", newline="", encoding="utf-8-sig") as handle:
        first_line = handle.readline()
        if not first_line:
            raise ValueError(f"Measures CSV file is empty: {path_obj}")
        delimiter = _detect_csv_delimiter(first_line)
        handle.seek(0)
        reader = csv.DictReader(handle, delimiter=delimiter)
        fieldnames = [f for f in (reader.fieldnames or []) if f is not None]
        if not fieldnames:
            raise ValueError(f"Measures CSV has no column headers: {path_obj}")

        ts_col = _find_column(fieldnames, TIMESTAMP_ALIASES)
        dt_col = _find_column(fieldnames, DATETIME_ALIASES)
        if ts_col is None and dt_col is None:
            raise ValueError(
                "Measures CSV must contain a timestamp or datetime column "
                f"(found headers: {', '.join(fieldnames)})."
            )

        non_time_set = {c for c in fieldnames if c not in {ts_col, dt_col}}
        non_time_cols = [c for c in fieldnames if c in non_time_set]
        raw_records: list[MeasureRecord] = []
        rejected_rows = 0
        for row_number, row in enumerate(reader, start=2):
            if row is None:
                continue
            if all((v is None or not str(v).strip()) for v in row.values()):
                continue

            ts_val: Optional[float] = None
            for col_candidate in (ts_col, dt_col):
                if col_candidate is None:
                    continue
                cell = row.get(col_candidate, "")
                if cell is None or not str(cell).strip():
                    continue
                try:
                    ts_val = parse_timestamp(cell)
                    break
                except ValueError:
                    ts_val = None

            if ts_val is None:
                rejected_rows += 1
                continue

            values: dict[str, str] = {}
            for k in fieldnames:
                raw_cell = "" if row.get(k) is None else str(row.get(k))
                if k in non_time_set and is_nonfinite_float_token(raw_cell):
                    raw_cell = ""
                values[k] = raw_cell
            numeric_values = {col: _try_parse_finite_float(values.get(col, "")) for col in non_time_cols}
            raw_records.append(
                MeasureRecord(
                    source_row=row_number,
                    timestamp=ts_val,
                    datetime_utc=format_utc(ts_val),
                    values=values,
                    numeric_values=numeric_values,
                )
            )

    if not raw_records:
        raise ValueError(f"Measures CSV contains zero valid measurement rows: {path_obj}")

    sanitized, stats = sanitize_measure_records(
        raw_records,
        fieldnames,
        mask_sentinel_zeros=mask_sentinel_zeros,
        deduplicate=deduplicate,
    )
    stats["rejected_rows"] = int(stats.get("rejected_rows", 0)) + rejected_rows
    if sanitized:
        setattr(sanitized[0], "_ingestion_stats", {**stats, "loaded_len": len(sanitized)})
    return sanitized, fieldnames, stats


def _resolve_accuracy_m(acc_raw: Optional[float], hdop_raw: Optional[float]) -> float:
    if acc_raw is not None and acc_raw > 0.0:
        return max(1.0, float(acc_raw))
    if hdop_raw is not None and hdop_raw > 0.0:
        return max(2.0, 5.0 * float(hdop_raw))
    return 8.0


def fuse_cotimestamped_positions(positions: Sequence[PositionRecord]) -> list[PositionRecord]:
    """Chronologically sort and fuse exact co-timestamped GNSS anchors by inverse variance."""
    valid: list[PositionRecord] = []
    for p in positions:
        ts_f = float(p.timestamp)
        if not math.isfinite(ts_f) or ts_f < 0.0 or ts_f > MAX_VALID_EPOCH_SECONDS:
            continue
        if not is_valid_lon_lat(float(p.longitude), float(p.latitude)):
            continue
        acc = float(p.accuracy_m) if (math.isfinite(float(p.accuracy_m)) and float(p.accuracy_m) > 0.0) else 8.0
        spd = _try_parse_finite_float(p.speed_mps) if p.speed_mps is not None else None
        if spd is not None and spd < 0.0:
            spd = None
        alt = _try_parse_finite_float(p.altitude_m) if p.altitude_m is not None else None
        valid.append(
            PositionRecord(
                source_row=int(p.source_row),
                timestamp=ts_f,
                datetime_utc=p.datetime_utc if p.datetime_utc else format_utc(ts_f),
                latitude=float(p.latitude),
                longitude=normalize_longitude_deg(float(p.longitude)),
                accuracy_m=max(0.5, acc),
                speed_mps=spd,
                altitude_m=alt,
                is_outlier=bool(p.is_outlier),
                outlier_reason=str(p.outlier_reason),
                raw=dict(p.raw),
            )
        )

    if not valid:
        return []

    if all(p.raw.get("_untimestamped") == "true" for p in valid):
        return valid

    valid.sort(key=lambda r: (round(r.timestamp, 6), r.source_row))
    fused: list[PositionRecord] = []
    idx = 0
    n_pos = len(valid)
    while idx < n_pos:
        end = idx + 1
        while end < n_pos and abs(valid[end].timestamp - valid[idx].timestamp) <= 1e-6:
            end += 1
        group = valid[idx:end]
        if len(group) == 1:
            fused.append(group[0])
        else:
            weights = [1.0 / (max(0.5, g.accuracy_m) ** 2) for g in group]
            w_sum = sum(weights)
            lat_hat = sum(w * g.latitude for w, g in zip(weights, group)) / w_sum
            sin_lon = sum(w * math.sin(math.radians(g.longitude)) for w, g in zip(weights, group))
            cos_lon = sum(w * math.cos(math.radians(g.longitude)) for w, g in zip(weights, group))
            lon_hat = normalize_longitude_deg(math.degrees(math.atan2(sin_lon, cos_lon)))
            acc_hat = max(0.5, 1.0 / math.sqrt(w_sum))

            spd_vals = [(w, g.speed_mps) for w, g in zip(weights, group) if g.speed_mps is not None]
            spd_hat = (
                sum(w * float(s) for w, s in spd_vals) / sum(w for w, _ in spd_vals)
                if spd_vals
                else None
            )
            alt_vals = [(w, g.altitude_m) for w, g in zip(weights, group) if g.altitude_m is not None]
            alt_hat = (
                sum(w * float(a) for w, a in alt_vals) / sum(w for w, _ in alt_vals)
                if alt_vals
                else None
            )
            ts_hat = sum(w * g.timestamp for w, g in zip(weights, group)) / w_sum
            merged_raw = dict(group[0].raw)
            merged_raw["_fused_count"] = str(len(group))
            fused.append(
                PositionRecord(
                    source_row=group[0].source_row,
                    timestamp=ts_hat,
                    datetime_utc=format_utc(ts_hat),
                    latitude=lat_hat,
                    longitude=lon_hat,
                    accuracy_m=round(acc_hat, 4),
                    speed_mps=spd_hat,
                    altitude_m=alt_hat,
                    is_outlier=False,
                    outlier_reason="",
                    raw=merged_raw,
                )
            )
        idx = end
    return fused


def _load_positions_csv(path_obj: Path) -> list[PositionRecord]:
    with path_obj.open("r", newline="", encoding="utf-8-sig") as handle:
        first_line = handle.readline()
        if not first_line:
            raise ValueError(f"Positions CSV file is empty: {path_obj}")
        delimiter = _detect_csv_delimiter(first_line)
        handle.seek(0)
        reader = csv.DictReader(handle, delimiter=delimiter)
        fieldnames = [f for f in (reader.fieldnames or []) if f is not None]
        if not fieldnames:
            raise ValueError(f"Positions CSV has no column headers: {path_obj}")

        lat_col = _find_column(fieldnames, LAT_ALIASES)
        lon_col = _find_column(fieldnames, LON_ALIASES)
        ts_col = _find_column(fieldnames, TIMESTAMP_ALIASES)
        dt_col = _find_column(fieldnames, DATETIME_ALIASES)

        missing: list[str] = []
        if ts_col is None and dt_col is None:
            missing.append("timestamp/datetime")
        if lat_col is None:
            missing.append("latitude")
        if lon_col is None:
            missing.append("longitude")
        if missing:
            raise ValueError(f"Positions CSV is missing required columns: {', '.join(missing)}")

        acc_col = _find_column(fieldnames, ACCURACY_ALIASES)
        hdop_col = _find_column(fieldnames, HDOP_ALIASES)
        spd_mps_col = _find_column(fieldnames, SPEED_MPS_ALIASES)
        spd_kmh_col = _find_column(fieldnames, SPEED_KMH_ALIASES)
        alt_col = _find_column(fieldnames, ALTITUDE_ALIASES)

        records: list[PositionRecord] = []
        for row_number, row in enumerate(reader, start=2):
            if row is None:
                continue
            lat_val = _try_parse_finite_float(row.get(lat_col, "")) if lat_col else None
            lon_val = _try_parse_finite_float(row.get(lon_col, "")) if lon_col else None
            if lat_val is None or lon_val is None or not is_valid_lon_lat(lon_val, lat_val):
                continue

            ts_val: Optional[float] = None
            for col_cand in (ts_col, dt_col):
                if col_cand is None:
                    continue
                cell = row.get(col_cand, "")
                if cell is None or not str(cell).strip():
                    continue
                try:
                    ts_val = parse_timestamp(cell)
                    break
                except ValueError:
                    ts_val = None
            if ts_val is None:
                continue

            acc_val = _try_parse_finite_float(row.get(acc_col, "")) if acc_col else None
            hdop_val = _try_parse_finite_float(row.get(hdop_col, "")) if hdop_col else None
            accuracy_m = _resolve_accuracy_m(acc_val, hdop_val)

            spd_mps: Optional[float] = None
            if spd_mps_col:
                cand_spd = _try_parse_finite_float(row.get(spd_mps_col, ""))
                if cand_spd is not None and cand_spd >= 0.0:
                    spd_mps = cand_spd
            if spd_mps is None and spd_kmh_col:
                cand_kmh = _try_parse_finite_float(row.get(spd_kmh_col, ""))
                if cand_kmh is not None and cand_kmh >= 0.0:
                    spd_mps = cand_kmh / 3.6

            alt_m = _try_parse_finite_float(row.get(alt_col, "")) if alt_col else None
            raw_dict = {k: ("" if row.get(k) is None else str(row.get(k))) for k in fieldnames}

            records.append(
                PositionRecord(
                    source_row=row_number,
                    timestamp=ts_val,
                    datetime_utc=format_utc(ts_val),
                    latitude=lat_val,
                    longitude=normalize_longitude_deg(lon_val),
                    accuracy_m=accuracy_m,
                    speed_mps=spd_mps,
                    altitude_m=alt_m,
                    raw=raw_dict,
                )
            )

    fused = fuse_cotimestamped_positions(records)
    if not fused:
        raise ValueError(f"No valid position rows were found in {path_obj}.")
    return fused


def _is_safe_kmz_kml_member(info: zipfile.ZipInfo) -> bool:
    if info.is_dir():
        return False
    norm_name = info.filename.replace("\\", "/").lstrip("/")
    if not norm_name or norm_name.startswith("__MACOSX/"):
        return False
    parts = [seg for seg in norm_name.split("/") if seg]
    if not parts or any(seg == ".." for seg in parts):
        return False
    return norm_name.lower().endswith(".kml")


def _has_zip_magic(path_obj: Path) -> bool:
    try:
        with path_obj.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def _validate_kmz_archive(path_obj: Path) -> tuple[list[str], list[str]]:
    """Validate KMZ/ZIP archive member count, traversal safety, and <=64 MiB uncompressed size."""
    try:
        with zipfile.ZipFile(path_obj, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_KMZ_MEMBER_COUNT:
                raise ValueError(
                    f"KMZ archive exceeds maximum member count ({len(infos)} > {MAX_KMZ_MEMBER_COUNT}): {path_obj}"
                )

            declared_total = 0
            doc_infos: list[zipfile.ZipInfo] = []
            other_infos: list[zipfile.ZipInfo] = []
            for info in infos:
                if (
                    info.file_size < 0
                    or info.file_size > MAX_KMZ_UNCOMPRESSED_BYTES
                    or info.compress_size < 0
                    or info.compress_size > MAX_KMZ_UNCOMPRESSED_BYTES + 65536
                ):
                    raise ValueError(
                        f"KMZ archive member exceeds maximum uncompressed size ({MAX_KMZ_UNCOMPRESSED_BYTES} B): "
                        f"{path_obj}"
                    )
                declared_total += info.file_size
                if declared_total > MAX_KMZ_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"KMZ archive exceeds maximum uncompressed size ({MAX_KMZ_UNCOMPRESSED_BYTES} B): {path_obj}"
                    )
                if not _is_safe_kmz_kml_member(info):
                    continue
                base_low = info.filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
                if base_low == "doc.kml":
                    doc_infos.append(info)
                else:
                    other_infos.append(info)

            ordered_infos = doc_infos + other_infos
            if not ordered_infos:
                raise ValueError(f"KMZ archive contains no safe .kml members: {path_obj}")

            total_bytes = 0
            safe_members: list[str] = []
            texts: list[str] = []
            for info in ordered_infos:
                chunks: list[bytes] = []
                with zf.open(info, "r") as member_fp:
                    while True:
                        chunk = member_fp.read(8192)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_KMZ_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"KMZ archive stream exceeds maximum uncompressed size "
                                f"({MAX_KMZ_UNCOMPRESSED_BYTES} B): {path_obj}"
                            )
                        chunks.append(chunk)
                raw_bytes = b"".join(chunks)
                safe_members.append(info.filename.replace("\\", "/").lstrip("/"))
                texts.append(raw_bytes.decode("utf-8-sig", errors="replace"))
            return safe_members, texts
    except ValueError:
        raise
    except (
        OSError,
        EOFError,
        RuntimeError,
        zipfile.BadZipFile,
        zlib.error,
        KeyError,
        UnicodeDecodeError,
    ) as exc:
        raise ValueError(f"Invalid or corrupt KMZ archive: {path_obj}") from exc


def _read_kml_texts_for_gx_track(path_obj: Path) -> list[str]:
    """Read KML text from plain KML or validated in-memory .kmz entries."""
    if path_obj.suffix.lower() == ".kmz" or _has_zip_magic(path_obj):
        _, texts = _validate_kmz_archive(path_obj)
        return texts

    try:
        return [path_obj.read_text(encoding="utf-8-sig", errors="replace")]
    except OSError:
        return []


def _make_track_signature(lon_lats: Sequence[tuple[float, float]]) -> TrackSignature:
    """Build deterministic endpoint and vertex-count signature for a <gx:Track> polyline."""
    lon0, lat0 = lon_lats[0]
    lon1, lat1 = lon_lats[-1]
    return (
        len(lon_lats),
        round(float(lat0), 5),
        round(float(normalize_longitude_deg(lon0)), 5),
        round(float(lat1), 5),
        round(float(normalize_longitude_deg(lon1)), 5),
    )


def _parse_gx_track_block(
    block: str,
    start_row: int,
) -> tuple[list[PositionRecord], list[tuple[float, float]]]:
    """Parse one <gx:Track> inner XML block with geodesic pacing and span normalization."""
    whens = [(m.group(1) or "").strip() for m in _WHEN_TAG_RE.finditer(block)]
    raw_coords = [(m.group(1) or "").strip() for m in _GX_COORD_TAG_RE.finditer(block)]
    n_raw_coords = len(raw_coords)
    if n_raw_coords == 0:
        return [], []

    valid_coords: list[tuple[int, float, float, Optional[float]]] = []
    for raw_idx, coord_str in enumerate(raw_coords):
        if not coord_str:
            continue
        parts = re.split(r"[\s,]+", coord_str.strip())
        if len(parts) < 2:
            continue
        lon_val = _try_parse_finite_float(parts[0])
        lat_val = _try_parse_finite_float(parts[1])
        alt_val = _try_parse_finite_float(parts[2]) if len(parts) >= 3 else None
        if lon_val is None or lat_val is None or not is_valid_lon_lat(lon_val, lat_val):
            continue
        valid_coords.append((raw_idx, normalize_longitude_deg(lon_val), lat_val, alt_val))

    n_valid = len(valid_coords)
    if n_valid == 0:
        return [], []

    lon_lats = [(vc[1], vc[2]) for vc in valid_coords]
    cum_d = cumulative_arc_lengths_m(lon_lats)
    total_d = float(cum_d[-1]) if len(cum_d) > 0 else 0.0
    parsed_ts: list[Optional[float]] = [None] * n_valid

    if len(whens) >= n_raw_coords:
        for v_i, (raw_idx, _, _, _) in enumerate(valid_coords):
            if raw_idx < len(whens) and whens[raw_idx]:
                try:
                    parsed_ts[v_i] = parse_timestamp(whens[raw_idx])
                except ValueError:
                    parsed_ts[v_i] = None
        valid_idx = [v_i for v_i, tv in enumerate(parsed_ts) if tv is not None]
        if len(valid_idx) >= 2:
            t_first_all = float(parsed_ts[valid_idx[0]] or 0.0)
            t_last_all = float(parsed_ts[valid_idx[-1]] or 0.0)
            if t_last_all < t_first_all and n_valid >= 2:
                t_lo, t_hi = t_last_all, t_first_all
                for v_i in range(n_valid):
                    frac = (
                        float(cum_d[v_i]) / total_d
                        if total_d > 0.0
                        else v_i / float(max(1, n_valid - 1))
                    )
                    parsed_ts[v_i] = min(
                        MAX_VALID_EPOCH_SECONDS,
                        max(0.0, t_lo + frac * (t_hi - t_lo)),
                    )
            else:
                for pos_v in range(len(valid_idx) - 1):
                    i_lo = valid_idx[pos_v]
                    i_hi = valid_idx[pos_v + 1]
                    if i_hi - i_lo <= 1:
                        continue
                    t_a = float(parsed_ts[i_lo])  # type: ignore[arg-type]
                    t_b = float(parsed_ts[i_hi])  # type: ignore[arg-type]
                    t_lo, t_hi = (t_a, t_b) if t_a <= t_b else (t_b, t_a)
                    seg_d = max(0.0, float(cum_d[i_hi] - cum_d[i_lo]))
                    slot_dt = max((t_hi - t_lo) / float(i_hi - i_lo), 1e-6)
                    use_arc = t_b < t_a
                    if not use_arc and seg_d > 0.0:
                        for step_i in range(i_lo + 1, i_hi + 1):
                            if (float(cum_d[step_i] - cum_d[step_i - 1]) / slot_dt) > 80.0:
                                use_arc = True
                                break
                    for mid_i in range(i_lo + 1, i_hi):
                        if use_arc and seg_d > 0.0:
                            frac = max(0.0, float(cum_d[mid_i] - cum_d[i_lo])) / seg_d
                        else:
                            frac = (mid_i - i_lo) / float(i_hi - i_lo)
                        parsed_ts[mid_i] = min(
                            MAX_VALID_EPOCH_SECONDS,
                            max(0.0, t_lo + frac * (t_hi - t_lo)),
                        )
                first_v = valid_idx[0]
                if first_v > 0:
                    sec_v = valid_idx[1]
                    t_first = float(parsed_ts[first_v] or 0.0)
                    t_sec = float(parsed_ts[sec_v] or 0.0)
                    dt_lead = max(1.0, abs(t_sec - t_first) / float(max(1, sec_v - first_v)))
                    cur_pre = t_first
                    for pre_i in range(first_v - 1, -1, -1):
                        leg_d = max(0.0, float(cum_d[pre_i + 1] - cum_d[pre_i]))
                        cur_pre = max(0.0, cur_pre - max(1.0, leg_d / 10.0, dt_lead))
                        parsed_ts[pre_i] = cur_pre
                last_v = valid_idx[-1]
                if last_v < n_valid - 1:
                    prev_v = valid_idx[-2]
                    t_prev = float(parsed_ts[prev_v] or 0.0)
                    t_last = float(parsed_ts[last_v] or 0.0)
                    dt_tail = max(1.0, abs(t_last - t_prev) / float(max(1, last_v - prev_v)))
                    cur_post = t_last
                    for post_i in range(last_v + 1, n_valid):
                        leg_d = max(0.0, float(cum_d[post_i] - cum_d[post_i - 1]))
                        cur_post = min(
                            MAX_VALID_EPOCH_SECONDS,
                            cur_post + max(1.0, leg_d / 10.0, dt_tail),
                        )
                        parsed_ts[post_i] = cur_post
        elif len(valid_idx) == 1:
            only_i = valid_idx[0]
            only_t = min(MAX_VALID_EPOCH_SECONDS, max(0.0, float(parsed_ts[only_i] or 0.0)))
            parsed_ts[only_i] = only_t
            cur_pre = only_t
            for pre_i in range(only_i - 1, -1, -1):
                leg_d = max(0.0, float(cum_d[pre_i + 1] - cum_d[pre_i]))
                cur_pre = max(0.0, cur_pre - max(1.0, leg_d / 10.0))
                parsed_ts[pre_i] = cur_pre
            cur_post = only_t
            for post_i in range(only_i + 1, n_valid):
                leg_d = max(0.0, float(cum_d[post_i] - cum_d[post_i - 1]))
                cur_post = min(MAX_VALID_EPOCH_SECONDS, cur_post + max(1.0, leg_d / 10.0))
                parsed_ts[post_i] = cur_post
    elif len(whens) > 0:
        valid_when_vals: list[float] = []
        for w_txt in whens:
            if not w_txt:
                continue
            cand_w: Optional[float] = None
            try:
                cand_w = parse_timestamp(w_txt)
            except ValueError:
                cand_w = None
            if cand_w is not None:
                valid_when_vals.append(cand_w)
        if len(valid_when_vals) >= 2 and n_valid >= 2:
            t_a, t_b = valid_when_vals[0], valid_when_vals[-1]
            t_lo, t_hi = (t_a, t_b) if t_a <= t_b else (t_b, t_a)
            for v_i in range(n_valid):
                frac = (
                    float(cum_d[v_i]) / total_d
                    if total_d > 0.0
                    else v_i / float(max(1, n_valid - 1))
                )
                parsed_ts[v_i] = min(
                    MAX_VALID_EPOCH_SECONDS,
                    max(0.0, t_lo + frac * (t_hi - t_lo)),
                )
        elif len(valid_when_vals) == 1:
            cur_t = min(MAX_VALID_EPOCH_SECONDS, max(0.0, float(valid_when_vals[0])))
            parsed_ts[0] = cur_t
            for v_i in range(1, n_valid):
                leg_d = max(0.0, float(cum_d[v_i] - cum_d[v_i - 1]))
                cur_t = min(MAX_VALID_EPOCH_SECONDS, cur_t + max(1.0, leg_d / 10.0))
                parsed_ts[v_i] = cur_t

    track_records: list[PositionRecord] = []
    row_counter = start_row
    for v_i, (_, lon_norm, lat_val, alt_val) in enumerate(valid_coords):
        ts_val = parsed_ts[v_i]
        raw_meta: dict[str, str] = {"source_format": "kml", "gx_track": "true"}
        if ts_val is None:
            ts_val = float(row_counter - 1)
            dt_str = ""
            raw_meta["_untimestamped"] = "true"
        else:
            dt_str = format_utc(ts_val)

        track_records.append(
            PositionRecord(
                source_row=row_counter,
                timestamp=ts_val,
                datetime_utc=dt_str,
                latitude=lat_val,
                longitude=lon_norm,
                accuracy_m=8.0,
                altitude_m=alt_val,
                raw=raw_meta,
            )
        )
        row_counter += 1

    return track_records, lon_lats


def _extract_gx_tracks_and_signatures(
    kml_texts: Sequence[str],
) -> tuple[list[PositionRecord], dict[TrackSignature, int]]:
    """Extract <gx:Track> records and OGR deduplication signatures without xml.etree."""
    if not kml_texts:
        return [], {}

    records: list[PositionRecord] = []
    sig_counts: dict[TrackSignature, int] = {}
    row_counter = 1
    for text in kml_texts:
        if "<gx:track" not in text.lower():
            continue
        for match in _GX_TRACK_BLOCK_RE.finditer(text):
            track_recs, lon_lats = _parse_gx_track_block(match.group(1), row_counter)
            if not track_recs:
                continue
            records.extend(track_recs)
            row_counter += len(track_recs)
            sig = _make_track_signature(lon_lats)
            sig_counts[sig] = sig_counts.get(sig, 0) + 1

        if "<gx:multitrack" in text.lower():
            for mt_match in _GX_MULTITRACK_BLOCK_RE.finditer(text):
                mt_body = mt_match.group(1)
                mt_lon_lats: list[tuple[float, float]] = []
                mt_parts = 0
                for child_match in _GX_TRACK_BLOCK_RE.finditer(mt_body):
                    _, child_pts = _parse_gx_track_block(child_match.group(1), 1)
                    if child_pts:
                        mt_parts += 1
                        mt_lon_lats.extend(child_pts)
                if mt_parts >= 2 and mt_lon_lats:
                    mt_sig = _make_track_signature(mt_lon_lats)
                    sig_counts[mt_sig] = sig_counts.get(mt_sig, 0) + 1

    return records, sig_counts


def _extract_gx_track_records_from_texts(kml_texts: Sequence[str]) -> list[PositionRecord]:
    """Extract per-vertex <when> + <gx:coord> records from KML text strings without xml.etree."""
    records, _ = _extract_gx_tracks_and_signatures(kml_texts)
    return records


def _extract_gx_track_records(path_obj: Path) -> list[PositionRecord]:
    """Extract per-vertex <when> + <gx:coord> records from KML/KMZ <gx:Track> blocks without xml.etree."""
    return _extract_gx_track_records_from_texts(_read_kml_texts_for_gx_track(path_obj))


def _open_ogr_collection_layer(layer: QgsVectorLayer) -> tuple[object, object]:
    """Open underlying GDAL OGR layer to recover 3D LIBKML GeometryCollection WKT when needed."""
    raw_src = layer.source()
    if not raw_src:
        return None, None
    src_parts = raw_src.split("|")
    src_path = src_parts[0]
    src_layer_name: Optional[str] = None
    for opt_part in src_parts[1:]:
        if opt_part.lower().startswith("layername="):
            src_layer_name = opt_part.split("=", 1)[1]
            break
    ds = ogr.Open(src_path)
    if ds is None:
        return None, None
    lyr = ds.GetLayerByName(src_layer_name) if src_layer_name else ds.GetLayer(0)
    if lyr is None:
        return None, None
    return ds, lyr


def _expand_ogr_sub_geometries(
    geom: QgsGeometry,
    skip_linestrings: bool = False,
) -> tuple[list[QgsGeometry], bool]:
    """Decompose Point, Line, or GeometryCollection into valid Point/Line sub-geometries."""
    flat = QgsWkbTypes.flatType(geom.wkbType())
    gtype = QgsWkbTypes.geometryType(geom.wkbType())
    if flat == QgsWkbTypes.Type.GeometryCollection or gtype == QgsWkbTypes.GeometryType.UnknownGeometry:
        initial = geom.asGeometryCollection()
        if not initial:
            return [], True
        expanded: list[QgsGeometry] = []
        queue: list[tuple[QgsGeometry, int]] = [(g_part, 0) for g_part in initial]
        while queue:
            cur, depth = queue.pop(0)
            if cur is None or cur.isNull() or cur.isEmpty():
                continue
            cur_flat = QgsWkbTypes.flatType(cur.wkbType())
            cur_gtype = QgsWkbTypes.geometryType(cur.wkbType())
            if (
                cur_flat == QgsWkbTypes.Type.GeometryCollection
                or cur_gtype == QgsWkbTypes.GeometryType.UnknownGeometry
            ):
                if depth < 8:
                    nested = cur.asGeometryCollection()
                    if len(nested) > 1 or (
                        len(nested) == 1 and nested[0].wkbType() != cur.wkbType()
                    ):
                        queue.extend((n_part, depth + 1) for n_part in nested)
                continue
            if skip_linestrings and cur_gtype == QgsWkbTypes.GeometryType.LineGeometry:
                continue
            if cur_gtype in (
                QgsWkbTypes.GeometryType.PointGeometry,
                QgsWkbTypes.GeometryType.LineGeometry,
            ):
                expanded.append(cur)
        return expanded, True

    if skip_linestrings and gtype == QgsWkbTypes.GeometryType.LineGeometry:
        return [], False
    if gtype not in (
        QgsWkbTypes.GeometryType.PointGeometry,
        QgsWkbTypes.GeometryType.LineGeometry,
    ):
        return [], False
    return [geom], False


def _extract_records_from_ogr_layer(
    layer: QgsVectorLayer,
    source_format: str,
    start_row: int = 1,
    skip_linestrings: bool = False,
    gx_track_sigs: Optional[dict[TrackSignature, int]] = None,
) -> tuple[list[PositionRecord], bool]:
    """Extract PositionRecords from a single GDAL/OGR QgsVectorLayer."""
    field_names = [f.name() for f in layer.fields()]
    ts_col = _find_column(field_names, TIMESTAMP_ALIASES)
    dt_col = _find_column(field_names, DATETIME_ALIASES)
    begin_col = _find_column(field_names, ("begin", "start", "start_time", "start_timestamp"))
    end_col = _find_column(field_names, ("end", "stop", "end_time", "end_timestamp"))
    acc_col = _find_column(field_names, ACCURACY_ALIASES)
    hdop_col = _find_column(field_names, HDOP_ALIASES)
    spd_mps_col = _find_column(field_names, SPEED_MPS_ALIASES)
    spd_kmh_col = _find_column(field_names, SPEED_KMH_ALIASES)
    alt_col = _find_column(field_names, ALTITUDE_ALIASES)

    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)
    src_crs = layer.crs()
    to_wgs84: Optional[QgsCoordinateTransform] = None
    if src_crs.isValid() and src_crs.authid() != "EPSG:4326":
        to_wgs84 = QgsCoordinateTransform(src_crs, wgs84, QgsCoordinateTransformContext())

    ogr_fallback_opened = False
    ogr_fallback_ds: object = None
    ogr_fallback_lyr: object = None

    extracted: list[PositionRecord] = []
    any_timestamped = False
    row_idx = start_row

    for feat in layer.getFeatures():
        geom: QgsGeometry = feat.geometry()
        if geom is None or geom.isNull() or geom.isEmpty():
            if not ogr_fallback_opened:
                ogr_fallback_opened = True
                ogr_fallback_ds, ogr_fallback_lyr = _open_ogr_collection_layer(layer)
            if ogr_fallback_lyr is not None:
                ogr_feat = ogr_fallback_lyr.GetFeature(int(feat.id()))  # type: ignore[attr-defined]
                ogr_geom = ogr_feat.GetGeometryRef() if ogr_feat is not None else None
                if ogr_geom is not None:
                    geom = QgsGeometry.fromWkt(ogr_geom.ExportToWkt())
                del ogr_feat

        if geom is None or geom.isNull() or geom.isEmpty():
            continue
        geom_copy = QgsGeometry(geom)
        if to_wgs84 is not None:
            geom_copy.transform(to_wgs84)

        sub_geoms, is_collection = _expand_ogr_sub_geometries(
            geom_copy,
            skip_linestrings=skip_linestrings,
        )
        if not sub_geoms:
            continue

        feat_ts: Optional[float] = None
        for col_name in (ts_col, dt_col):
            if col_name is None:
                continue
            val = feat[col_name]
            if _is_qgis_null(val):
                continue
            try:
                feat_ts = parse_timestamp(val, _ogr_unknown_tz_as_utc=True)
                break
            except ValueError:
                feat_ts = None

        t_begin: Optional[float] = None
        t_end: Optional[float] = None
        if begin_col is not None and not _is_qgis_null(feat[begin_col]):
            try:
                t_begin = parse_timestamp(feat[begin_col], _ogr_unknown_tz_as_utc=True)
            except ValueError:
                t_begin = None
        if end_col is not None and not _is_qgis_null(feat[end_col]):
            try:
                t_end = parse_timestamp(feat[end_col], _ogr_unknown_tz_as_utc=True)
            except ValueError:
                t_end = None

        acc_attr = _try_parse_finite_float(feat[acc_col]) if acc_col else None
        hdop_attr = _try_parse_finite_float(feat[hdop_col]) if hdop_col else None
        acc_m = _resolve_accuracy_m(acc_attr, hdop_attr)

        spd_mps: Optional[float] = None
        if spd_mps_col:
            cand_s = _try_parse_finite_float(feat[spd_mps_col])
            if cand_s is not None and cand_s >= 0.0:
                spd_mps = cand_s
        if spd_mps is None and spd_kmh_col:
            cand_k = _try_parse_finite_float(feat[spd_kmh_col])
            if cand_k is not None and cand_k >= 0.0:
                spd_mps = cand_k / 3.6

        alt_attr = _try_parse_finite_float(feat[alt_col]) if alt_col else None

        valid_verts: list[tuple[float, float, Optional[float], Optional[float]]] = []
        any_line_part = False
        kept_sub_idx = 0
        for sub_g in sub_geoms:
            sub_wkb = sub_g.wkbType()
            sub_gtype = QgsWkbTypes.geometryType(sub_wkb)
            has_z = QgsWkbTypes.hasZ(sub_wkb)
            has_m = QgsWkbTypes.hasM(sub_wkb)

            part_verts_list: list[list[tuple[float, float, Optional[float], Optional[float]]]] = []
            for geom_part in sub_g.parts():
                p_verts: list[tuple[float, float, Optional[float], Optional[float]]] = []
                for v_pt in geom_part.vertices():
                    lon_raw = float(v_pt.x())
                    lat_val = float(v_pt.y())
                    if not is_valid_lon_lat(lon_raw, lat_val):
                        continue
                    lon_val = normalize_longitude_deg(lon_raw)

                    alt_val = alt_attr
                    if alt_val is None and has_z:
                        z_coord = float(v_pt.z())
                        if math.isfinite(z_coord):
                            alt_val = z_coord

                    m_ts: Optional[float] = None
                    if has_m:
                        m_coord = float(v_pt.m())
                        if math.isfinite(m_coord) and m_coord > 0.0:
                            try:
                                m_ts = _validate_epoch_seconds(
                                    _normalize_epoch_magnitude(m_coord),
                                    m_coord,
                                )
                            except ValueError:
                                m_ts = None

                    p_verts.append((lon_val, lat_val, alt_val, m_ts))
                if p_verts:
                    part_verts_list.append(p_verts)

            if not part_verts_list:
                continue

            if gx_track_sigs and sub_gtype == QgsWkbTypes.GeometryType.LineGeometry:
                flat_lon_lats = [(vx[0], vx[1]) for pv in part_verts_list for vx in pv]
                sub_sig = _make_track_signature(flat_lon_lats)
                rem_sig = gx_track_sigs.get(sub_sig, 0)
                if rem_sig > 0:
                    gx_track_sigs[sub_sig] = rem_sig - 1
                    if len(part_verts_list) >= 2:
                        for pv in part_verts_list:
                            p_sig = _make_track_signature([(vx[0], vx[1]) for vx in pv])
                            rem_p = gx_track_sigs.get(p_sig, 0)
                            if rem_p > 0:
                                gx_track_sigs[p_sig] = rem_p - 1
                    continue

            if sub_gtype == QgsWkbTypes.GeometryType.LineGeometry:
                any_line_part = True

            for part_idx, pv in enumerate(part_verts_list):
                for v_part_idx, (lon_val, lat_val, alt_val, m_ts) in enumerate(pv):
                    if (
                        (kept_sub_idx > 0 or part_idx > 0)
                        and v_part_idx == 0
                        and valid_verts
                        and abs(((lon_val - valid_verts[-1][0] + 180.0) % 360.0) - 180.0) <= 1e-9
                        and abs(lat_val - valid_verts[-1][1]) <= 1e-9
                        and m_ts == valid_verts[-1][3]
                    ):
                        continue
                    valid_verts.append((lon_val, lat_val, alt_val, m_ts))
            kept_sub_idx += 1

        if (any_line_part or is_collection) and len(valid_verts) >= 2:
            lon0_v, lat0_v = valid_verts[0][0], valid_verts[0][1]
            has_distinct_xy = any(
                abs(((vx[0] - lon0_v + 180.0) % 360.0) - 180.0) > 1e-9
                or abs(vx[1] - lat0_v) > 1e-9
                for vx in valid_verts[1:]
            )
            if has_distinct_xy:
                deduped_verts = [valid_verts[0]]
                for vx in valid_verts[1:]:
                    prev_vx = deduped_verts[-1]
                    if (
                        abs(((vx[0] - prev_vx[0] + 180.0) % 360.0) - 180.0) <= 1e-9
                        and abs(vx[1] - prev_vx[1]) <= 1e-9
                        and vx[3] == prev_vx[3]
                    ):
                        continue
                    deduped_verts.append(vx)
                valid_verts = deduped_verts

        n_valid_verts = len(valid_verts)
        if n_valid_verts == 0:
            continue

        vertex_ts: list[Optional[float]] = [None] * n_valid_verts
        if (any_line_part or is_collection) and n_valid_verts >= 2:
            all_have_m = all(v[3] is not None for v in valid_verts)
            distinct_m = (
                len({round(float(v[3]), 6) for v in valid_verts if v[3] is not None}) >= 2
                if all_have_m
                else False
            )
            if distinct_m:
                vertex_ts = [v[3] for v in valid_verts]
            elif t_begin is not None and t_end is not None and abs(t_end - t_begin) > 1e-9:
                t_lo, t_hi = (t_begin, t_end) if t_begin < t_end else (t_end, t_begin)
                cum_d = cumulative_arc_lengths_m([(v[0], v[1]) for v in valid_verts])
                total_d = float(cum_d[-1]) if len(cum_d) > 0 else 0.0
                for valid_idx in range(n_valid_verts):
                    if total_d > 0.0:
                        frac = float(cum_d[valid_idx]) / total_d
                    else:
                        frac = valid_idx / float(n_valid_verts - 1)
                    vertex_ts[valid_idx] = _validate_epoch_seconds(t_lo + frac * (t_hi - t_lo))
            else:
                single_t0: Optional[float] = feat_ts
                if single_t0 is None and t_begin is not None:
                    single_t0 = t_begin
                elif single_t0 is None and t_end is not None:
                    single_t0 = t_end
                elif single_t0 is None and all_have_m:
                    single_t0 = valid_verts[0][3]
                if single_t0 is not None:
                    cum_d = cumulative_arc_lengths_m([(v[0], v[1]) for v in valid_verts])
                    cur_t = min(MAX_VALID_EPOCH_SECONDS, max(0.0, float(single_t0)))
                    vertex_ts[0] = cur_t
                    for valid_idx in range(1, n_valid_verts):
                        leg_dist_m = (
                            max(0.0, float(cum_d[valid_idx] - cum_d[valid_idx - 1]))
                            if len(cum_d) > valid_idx
                            else 0.0
                        )
                        step_s = max(1.0, leg_dist_m / 10.0)
                        cur_t = min(MAX_VALID_EPOCH_SECONDS, cur_t + step_s)
                        vertex_ts[valid_idx] = cur_t
        else:
            for valid_idx, (_, _, _, m_ts) in enumerate(valid_verts):
                v_ts: Optional[float] = feat_ts
                if v_ts is None and t_begin is not None:
                    v_ts = t_begin
                elif v_ts is None and t_end is not None:
                    v_ts = t_end
                elif v_ts is None and m_ts is not None:
                    v_ts = m_ts
                vertex_ts[valid_idx] = v_ts

        for valid_idx, (lon_val, lat_val, alt_val, _) in enumerate(valid_verts):
            v_ts = vertex_ts[valid_idx]
            raw_meta: dict[str, str] = {"source_format": source_format}
            if v_ts is not None:
                any_timestamped = True
                dt_str = format_utc(v_ts)
                final_ts = v_ts
            else:
                final_ts = float(row_idx - 1)
                dt_str = ""
                raw_meta["_untimestamped"] = "true"

            extracted.append(
                PositionRecord(
                    source_row=row_idx,
                    timestamp=final_ts,
                    datetime_utc=dt_str,
                    latitude=lat_val,
                    longitude=lon_val,
                    accuracy_m=acc_m,
                    speed_mps=spd_mps,
                    altitude_m=alt_val,
                    raw=raw_meta,
                )
            )
            row_idx += 1

    del ogr_fallback_lyr, ogr_fallback_ds
    return extracted, any_timestamped


def _sniff_position_format(head: str) -> str:
    """Sniff KML, GPX, GeoJSON, or CSV format from header text prefix."""
    low = head.lstrip().lower()
    if low.startswith("<"):
        if "<kml" in low or "opengis.net/kml" in low or "<gx:track" in low:
            return "kml"
        if "<gpx" in low or "topografix.com/gpx" in low or "<trkpt" in low:
            return "gpx"
        return "ogr"
    if low.startswith("{"):
        return "geojson"
    return "csv"


def _extract_ogr_target_records(
    ogr_target: str,
    base_layer: QgsVectorLayer,
    fmt: str,
    start_row: int,
    skip_linestrings: bool = False,
    gx_track_sigs: Optional[dict[TrackSignature, int]] = None,
) -> list[PositionRecord]:
    provider = base_layer.dataProvider()
    sublayer_entries = list(provider.subLayers()) if provider is not None else []
    sublayer_names: list[str] = []
    for entry in sublayer_entries:
        parts = entry.split("!!::!!")
        if len(parts) >= 2 and parts[1] and parts[1] not in sublayer_names:
            sublayer_names.append(parts[1])

    sig_budget = dict(gx_track_sigs) if gx_track_sigs else None
    out_records: list[PositionRecord] = []
    if fmt == "gpx" and sublayer_names:
        del base_layer
        priority_groups = ("track_points", "route_points", "waypoints", "tracks", "routes")
        for pref in priority_groups:
            matching = [name for name in sublayer_names if name.lower() == pref]
            if not matching:
                continue
            tier_records: list[PositionRecord] = []
            for sub_name in matching:
                sub_layer = QgsVectorLayer(f"{ogr_target}|layername={sub_name}", sub_name, "ogr")
                if sub_layer.isValid():
                    recs, _ = _extract_records_from_ogr_layer(
                        sub_layer,
                        source_format=fmt,
                        start_row=start_row + len(tier_records),
                    )
                    tier_records.extend(recs)
                del sub_layer
            if tier_records:
                out_records.extend(tier_records)
                break
    elif len(sublayer_names) > 1:
        del base_layer
        for sub_name in sublayer_names:
            sub_layer = QgsVectorLayer(f"{ogr_target}|layername={sub_name}", sub_name, "ogr")
            if sub_layer.isValid():
                recs, _ = _extract_records_from_ogr_layer(
                    sub_layer,
                    source_format=fmt,
                    start_row=start_row + len(out_records),
                    skip_linestrings=skip_linestrings,
                    gx_track_sigs=sig_budget,
                )
                out_records.extend(recs)
            del sub_layer
    else:
        recs, _ = _extract_records_from_ogr_layer(
            base_layer,
            source_format=fmt,
            start_row=start_row + len(out_records),
            skip_linestrings=skip_linestrings,
            gx_track_sigs=sig_budget,
        )
        out_records.extend(recs)
        del base_layer
    return out_records


def _load_positions_ogr(path_obj: Path, format_hint: Optional[str] = None) -> list[PositionRecord]:
    raw_ext = path_obj.suffix.lower().lstrip(".")
    is_kmz = (raw_ext == "kmz") or _has_zip_magic(path_obj)

    if is_kmz:
        safe_members, kmz_texts = _validate_kmz_archive(path_obj)
        all_records: list[PositionRecord] = []
        opened_any_layer = False
        for member_idx, (member_rel, member_txt) in enumerate(zip(safe_members, kmz_texts)):
            member_gx_recs, member_gx_sigs = _extract_gx_tracks_and_signatures([member_txt])
            for gx_rec in member_gx_recs:
                gx_rec.source_row = len(all_records) + 1
                all_records.append(gx_rec)
            member_target = f"/vsizip/{{{path_obj}}}/{member_rel}"
            member_layer = QgsVectorLayer(member_target, "edi_positions", "ogr")
            if not member_layer.isValid() and raw_ext in {"kmz", "zip"}:
                del member_layer
                member_target = f"/vsizip/{path_obj}/{member_rel}"
                member_layer = QgsVectorLayer(member_target, "edi_positions", "ogr")
            vsimem_target: Optional[str] = None
            if not member_layer.isValid():
                del member_layer
                vsimem_target = (
                    f"/vsimem/edi_kmz_{os.getpid()}_{threading.get_ident()}_{member_idx}.kml"
                )
                gdal.FileFromMemBuffer(vsimem_target, member_txt.encode("utf-8"))
                member_target = vsimem_target
                member_layer = QgsVectorLayer(member_target, "edi_positions", "ogr")
            try:
                if member_layer.isValid():
                    opened_any_layer = True
                    all_records.extend(
                        _extract_ogr_target_records(
                            ogr_target=member_target,
                            base_layer=member_layer,
                            fmt="kml",
                            start_row=len(all_records) + 1,
                            gx_track_sigs=member_gx_sigs,
                        )
                    )
                else:
                    del member_layer
            finally:
                if vsimem_target is not None:
                    gdal.Unlink(vsimem_target)
        if not opened_any_layer and not all_records:
            raise ValueError(f"GDAL/OGR could not open KMZ archive: {path_obj}")
    else:
        fmt = (format_hint or raw_ext or "ogr").lower()
        if fmt == "json":
            fmt = "geojson"

        ogr_target = str(path_obj)
        base_layer = QgsVectorLayer(ogr_target, "edi_positions", "ogr")
        if not base_layer.isValid():
            del base_layer
            raise ValueError(f"GDAL/OGR could not open position file: {path_obj}")

        provider = base_layer.dataProvider()
        if fmt == "ogr" and provider is not None:
            st_low = provider.storageType().lower()
            if "kml" in st_low:
                fmt = "kml"
            elif "gpx" in st_low:
                fmt = "gpx"
            elif "geojson" in st_low:
                fmt = "geojson"

        gx_records, gx_sigs = (
            _extract_gx_tracks_and_signatures(_read_kml_texts_for_gx_track(path_obj))
            if fmt == "kml"
            else ([], {})
        )
        all_records = list(gx_records)

        all_records.extend(
            _extract_ogr_target_records(
                ogr_target=ogr_target,
                base_layer=base_layer,
                fmt=fmt,
                start_row=len(all_records) + 1,
                gx_track_sigs=gx_sigs,
            )
        )

    if not all_records:
        raise ValueError(f"No valid position features found in {path_obj}.")

    # If a mix of timestamped and untimestamped features occurred, keep timestamped ones
    ts_only = [r for r in all_records if r.raw.get("_untimestamped") != "true"]
    chosen = ts_only if ts_only else all_records
    if not ts_only:
        for idx, rec in enumerate(chosen):
            rec.timestamp = float(idx)
            rec.source_row = idx + 1

    fused = fuse_cotimestamped_positions(chosen)
    if not fused:
        raise ValueError(f"No valid position coordinates found in {path_obj}.")
    return fused


def load_positions_file(path: str | Path) -> list[PositionRecord]:
    """Load GNSS positions from CSV, KML, KMZ, GPX, or GeoJSON with sanitization and fusion."""
    path_obj = Path(path)
    if not path_obj.exists():
        raise FileNotFoundError(f"Positions file not found: {path_obj}")

    suffix = path_obj.suffix.lower()
    if suffix in {".kml", ".kmz"} or _has_zip_magic(path_obj):
        return _load_positions_ogr(path_obj, format_hint="kml")
    if suffix == ".gpx":
        return _load_positions_ogr(path_obj, format_hint="gpx")
    if suffix in {".geojson", ".json"}:
        return _load_positions_ogr(path_obj, format_hint="geojson")
    if suffix in {".gpkg", ".shp"}:
        return _load_positions_ogr(path_obj, format_hint=suffix.lstrip("."))
    if suffix in {".csv", ".tsv"}:
        return _load_positions_csv(path_obj)

    # Sniff content prefix for extensionless or .txt/.xml files
    with path_obj.open("r", encoding="utf-8-sig", errors="replace") as handle:
        head = handle.read(2048)
    sniffed = _sniff_position_format(head)
    if sniffed != "csv":
        return _load_positions_ogr(path_obj, format_hint=sniffed)
    return _load_positions_csv(path_obj)


def infer_field_types(
    records: Sequence[MergedRecord],
    field_order: Sequence[str],
) -> tuple[dict[str, str], list[str]]:
    """Infer exact QGIS/export field types across 100% of rows (fixing prefix truncation F-23)."""
    fixed_int = {"source_row", "confidence_score", "session_id", "dwell_cluster_id"}
    fixed_double = {
        "timestamp",
        "latitude",
        "longitude",
        "uncertainty_radius_95_m",
        "sigma_along_m",
        "sigma_cross_m",
        "azimuth_deg",
        "speed_mps",
        "gap_seconds",
        "anchor_distance_m",
        "raw_latitude",
        "raw_longitude",
        "raw_gps_accuracy_m",
        "refinement_shift_m",
    }
    fixed_string = {
        "datetime_utc",
        "refinement_status",
        "scientific_method",
        "regime",
        "location_method",
        "movement_mode",
        "notes",
    }

    field_types: dict[str, str] = {}
    numeric_fields: list[str] = []

    for col in field_order:
        if col in fixed_int:
            field_types[col] = "int"
            continue
        if col in fixed_double:
            field_types[col] = "double"
            continue
        if col in fixed_string:
            field_types[col] = "string"
            continue

        norm = _norm_header(col)
        if norm in DATETIME_ALIASES:
            field_types[col] = "string"
            continue

        non_empty_count = 0
        all_bool = True
        all_int = True
        max_abs_int = 0
        all_float = True

        for rec in records:
            raw_val = rec.values.get(col, "")
            num_val = rec.numeric_values.get(col)
            stripped = raw_val.strip() if isinstance(raw_val, str) else ""
            if is_nonfinite_float_token(stripped):
                stripped = ""
            if num_val is not None and not math.isfinite(float(num_val)):
                num_val = None

            if stripped == "" and num_val is None:
                continue
            non_empty_count += 1

            lower_tok = stripped.lower()
            if lower_tok not in {"true", "false"}:
                all_bool = False

            if stripped and _INT_RE.match(stripped):
                ival = abs(int(stripped))
                if ival > max_abs_int:
                    max_abs_int = ival
            elif (
                stripped == ""
                and num_val is not None
                and math.isfinite(float(num_val))
                and float(num_val).is_integer()
            ):
                ival = abs(int(float(num_val)))
                if ival > max_abs_int:
                    max_abs_int = ival
            else:
                all_int = False

            if num_val is not None and math.isfinite(float(num_val)):
                pass
            else:
                parsed_f = _try_parse_finite_float(stripped)
                if parsed_f is None:
                    all_float = False

        if non_empty_count == 0:
            field_types[col] = "string"
        elif all_bool:
            field_types[col] = "bool"
        elif all_int:
            field_types[col] = "int" if max_abs_int <= 2_147_483_647 else "longlong"
            if norm not in TIMESTAMP_ALIASES:
                numeric_fields.append(col)
        elif all_float:
            field_types[col] = "double"
            if norm not in TIMESTAMP_ALIASES:
                numeric_fields.append(col)
        else:
            field_types[col] = "string"

    return field_types, numeric_fields


def build_field_order(measure_fields: Sequence[str]) -> list[str]:
    """Construct canonical merged column order without duplicate or unrequested headers."""
    middle = [col for col in measure_fields if col not in MERGED_METADATA_FIELDS]
    seen: set[str] = set()
    ordered: list[str] = []
    for col in (*MERGED_LEADING_FIELDS, *middle, *MERGED_TRAILING_FIELDS):
        if col not in seen:
            seen.add(col)
            ordered.append(col)
    return ordered


def write_merged_csv(path: str | Path, result: MergeResult) -> int:
    """Export merged trajectory records to UTF-8 CSV without DictWriter schema mismatches."""
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(result.field_order) if result.field_order else build_field_order([])

    with path_obj.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for record in result.records:
            typed_row = record.to_row_dict(fieldnames)
            csv_row = {col: ("" if typed_row.get(col) is None else typed_row.get(col)) for col in fieldnames}
            writer.writerow(csv_row)
    return len(result.records)


def _clean_json_number(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


def write_merged_geojson(
    path: str | Path,
    result: MergeResult,
    layer_kind: str = "points",
) -> int:
    """Export RFC 7946 GeoJSON for 'points', 'routes', or 'uncertainty' layers."""
    kind = layer_kind.strip().lower()
    if kind not in {"points", "routes", "uncertainty"}:
        raise ValueError(f"layer_kind must be 'points', 'routes', or 'uncertainty'; got {layer_kind!r}")

    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(result.field_order) if result.field_order else build_field_order([])
    features: list[dict[str, object]] = []

    if kind == "points":
        for record in result.records:
            if record.latitude is None or record.longitude is None:
                continue
            if not is_valid_lon_lat(record.longitude, record.latitude):
                continue
            props = record.to_row_dict(fieldnames)
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [float(record.longitude), float(record.latitude)],
                    },
                    "properties": props,
                }
            )
    elif kind == "routes":
        for seg in result.segments:
            if len(seg.coordinates) < 2:
                continue
            parts = split_antimeridian_linestring(seg.coordinates)
            if not parts:
                continue
            props: dict[str, object] = {
                "segment_id": int(seg.segment_id),
                "session_id": int(seg.session_id),
                "start_timestamp": _clean_json_number(seg.start_timestamp),
                "end_timestamp": _clean_json_number(seg.end_timestamp),
                "location_method": str(seg.location_method),
                "movement_mode": str(seg.movement_mode),
                "length_m": _clean_json_number(seg.length_m),
                "duration_s": _clean_json_number(seg.duration_s),
                "mean_speed_mps": _clean_json_number(seg.mean_speed_mps),
                "mean_confidence": _clean_json_number(seg.mean_confidence),
                "mean_uncertainty_m": _clean_json_number(seg.mean_uncertainty_m),
            }
            for col, mval in seg.pollutant_means.items():
                props[f"mean_{col}"] = _clean_json_number(mval)
            for col, xval in seg.pollutant_maxima.items():
                props[f"max_{col}"] = _clean_json_number(xval)
            if len(parts) == 1:
                geom_routes: dict[str, object] = {
                    "type": "LineString",
                    "coordinates": [[float(c.lon), float(c.lat)] for c in parts[0]],
                }
            else:
                geom_routes = {
                    "type": "MultiLineString",
                    "coordinates": [[[float(c.lon), float(c.lat)] for c in part] for part in parts],
                }
            features.append(
                {
                    "type": "Feature",
                    "geometry": geom_routes,
                    "properties": props,
                }
            )
    else:  # kind == "uncertainty"
        for record in result.records:
            if record.latitude is None or record.longitude is None:
                continue
            r95 = record.uncertainty_radius_95_m
            if r95 is None or not math.isfinite(float(r95)) or float(r95) <= 0.0:
                continue
            if not is_valid_lon_lat(record.longitude, record.latitude):
                continue

            sig_a = (
                float(record.sigma_along_m)
                if (record.sigma_along_m is not None and float(record.sigma_along_m) > 0.0)
                else float(r95) / CHI2_2D_95_SCALE
            )
            sig_c = (
                float(record.sigma_cross_m)
                if (record.sigma_cross_m is not None and float(record.sigma_cross_m) > 0.0)
                else sig_a
            )
            scale_to_95 = (float(r95) * math.sqrt(2.0)) / max(1e-6, math.hypot(sig_a, sig_c))
            rings = uncertainty_ellipse_polygons(
                lat=float(record.latitude),
                lon=float(record.longitude),
                sigma_along_m=sig_a,
                sigma_cross_m=sig_c,
                azimuth_deg=float(record.azimuth_deg),
                scale_to_95=scale_to_95,
            )
            if not rings:
                continue
            props = record.to_row_dict(fieldnames)
            if len(rings) == 1:
                geom_unc: dict[str, object] = {
                    "type": "Polygon",
                    "coordinates": [[[float(c.lon), float(c.lat)] for c in rings[0]]],
                }
            else:
                geom_unc = {
                    "type": "MultiPolygon",
                    "coordinates": [[[[float(c.lon), float(c.lat)] for c in r]] for r in rings],
                }
            features.append(
                {
                    "type": "Feature",
                    "geometry": geom_unc,
                    "properties": props,
                }
            )

    collection = {"type": "FeatureCollection", "features": features}
    path_obj.write_text(
        json.dumps(collection, ensure_ascii=False, allow_nan=False, indent=2),
        encoding="utf-8",
    )
    return len(features)
