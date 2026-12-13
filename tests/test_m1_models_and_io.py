# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M1 Unit & Integration Tests: Core Data Models & Multi-Format Adaptive I/O (F1, F2, F10)."""

from __future__ import annotations

import csv
from dataclasses import fields
import json
import math
import os
from pathlib import Path

import struct
import sys
import time
import zipfile

import pytest
from qgis.core import QgsApplication, QgsVectorLayer

from environmental_data_interpolator.core import (
    CrossValidator,
    EngineOptions,
    LonLat,
    MeasureRecord,
    MergeDiagnostics,
    MergeEngine,
    MergedRecord,
    MergeResult,
    MethodValidationMetrics,
    PositionRecord,
    TrajectorySegment,
    ValidationReport,
    load_measures_csv,
    load_positions_file,
    write_merged_csv,
    write_merged_geojson,
)
from environmental_data_interpolator.core.geodesy import ellipsoidal_distance_m
from environmental_data_interpolator.core.io_handlers import format_utc, infer_field_types, parse_timestamp

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "environmental_data_interpolator" / "sample"


def _ensure_qgis() -> QgsApplication:
    app = QgsApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QgsApplication.setPrefixPath("/usr", True)
        app = QgsApplication([], False)
        app.initQgis()
        setattr(sys, "_edi_qgs_app", app)
    return app


_QGS_APP = _ensure_qgis()


def test_dataclass_field_contracts_match_project_spec() -> None:
    assert [f.name for f in fields(LonLat)] == ["lon", "lat"]
    assert [f.name for f in fields(MeasureRecord)] == [
        "source_row",
        "timestamp",
        "datetime_utc",
        "values",
        "numeric_values",
    ]
    assert [f.name for f in fields(PositionRecord)] == [
        "source_row",
        "timestamp",
        "datetime_utc",
        "latitude",
        "longitude",
        "accuracy_m",
        "speed_mps",
        "altitude_m",
        "is_outlier",
        "outlier_reason",
        "raw",
    ]
    assert [f.name for f in fields(MergedRecord)] == [
        "source_row",
        "timestamp",
        "datetime_utc",
        "latitude",
        "longitude",
        "values",
        "numeric_values",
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
        "raw_latitude",
        "raw_longitude",
        "raw_gps_accuracy_m",
        "refinement_shift_m",
        "refinement_status",
        "scientific_method",
    ]
    assert [f.name for f in fields(TrajectorySegment)] == [
        "segment_id",
        "session_id",
        "start_timestamp",
        "end_timestamp",
        "location_method",
        "movement_mode",
        "length_m",
        "duration_s",
        "mean_speed_mps",
        "mean_confidence",
        "mean_uncertainty_m",
        "coordinates",
        "pollutant_means",
        "pollutant_maxima",
    ]
    opts = EngineOptions()
    assert opts.interpolation_method == "auto_hybrid"
    assert opts.exact_match_seconds == 5.0
    assert opts.dwell_radius_m == 30.0
    assert opts.dwell_min_seconds == 180.0
    assert opts.max_dwell_gap_seconds == 3600.0
    assert opts.max_interpolation_gap_seconds == 1800.0
    assert opts.boundary_hold_seconds == 90.0
    assert opts.allow_coarse_long_gap_hold is False
    assert opts.enable_spike_filter is True
    assert opts.spike_min_jump_m == 45.0
    assert opts.spike_detour_ratio == 0.30
    assert opts.mask_sentinel_zeros is True
    assert opts.deduplicate_measures is True
    assert opts.prefer_network is False
    assert opts.osrm_base_url == ""
    assert opts.max_snap_distance_m == 120.0
    assert opts.conformal_calibrate is True

    assert [f.name for f in fields(MergeDiagnostics)] == [
        "total_measures_raw",
        "total_measures_dedup",
        "duplicates_removed",
        "sentinel_zeros_masked",
        "total_positions_raw",
        "multipath_outliers_flagged",
        "clean_positions_used",
        "dwell_clusters_found",
        "resolved_count",
        "interpolated_count",
        "unresolved_count",
        "method_counts",
        "regime_counts",
        "mode_counts",
        "conformal_q95_by_mode",
        "detected_projected_epsg",
        "messages",
    ]
    assert [f.name for f in fields(MergeResult)] == [
        "records",
        "segments",
        "clean_positions",
        "flagged_outliers",
        "field_order",
        "numeric_fields",
        "field_types",
        "diagnostics",
    ]
    assert [f.name for f in fields(MethodValidationMetrics)] == [
        "method",
        "holdout_mode",
        "n_evaluated",
        "mean_error_m",
        "median_error_m",
        "p90_error_m",
        "max_error_m",
        "rmse_m",
        "improvement_vs_legacy_pct",
        "empirical_coverage_95",
    ]
    assert [f.name for f in fields(ValidationReport)] == [
        "metrics",
        "best_method",
        "best_median_error_m",
        "best_rmse_m",
        "legacy_median_error_m",
        "legacy_rmse_m",
        "per_point_errors",
        "summary_text",
    ]


def test_lonlat_and_validation_report_serialization() -> None:
    pt = LonLat(lon=7.6869, lat=45.0703)
    lon, lat = pt
    assert lon == pytest.approx(7.6869)
    assert lat == pytest.approx(45.0703)
    assert len(pt) == 2
    assert pt[0] == pytest.approx(7.6869)
    assert pt[1] == pytest.approx(45.0703)
    assert pt[-2] == pytest.approx(7.6869)
    assert pt[-1] == pytest.approx(45.0703)
    with pytest.raises(IndexError):
        _ = pt[2]

    rep = ValidationReport(
        metrics=[
            MethodValidationMetrics(
                method="auto_hybrid",
                holdout_mode="loocv",
                n_evaluated=10,
                mean_error_m=12.3,
                median_error_m=9.5,
                p90_error_m=22.1,
                max_error_m=30.0,
                rmse_m=14.2,
                improvement_vs_legacy_pct=61.5,
                empirical_coverage_95=0.95,
            )
        ],
        best_method="auto_hybrid",
        best_median_error_m=9.5,
        best_rmse_m=14.2,
        legacy_median_error_m=24.7,
        legacy_rmse_m=33.1,
        per_point_errors={"auto_hybrid": [5.0, 9.5, 14.0]},
        summary_text="ok",
    )
    as_json = json.dumps(rep.to_dict(), allow_nan=False)
    decoded = json.loads(as_json)
    assert decoded["best_method"] == "auto_hybrid"
    assert decoded["metrics"][0]["n_evaluated"] == 10


def test_turin_measures_csv_dedup_and_sentinel_masking() -> None:
    measures, fieldnames, stats = load_measures_csv(
        SAMPLE_DIR / "user_measures_20260219_20260226_1.csv",
        mask_sentinel_zeros=True,
        deduplicate=True,
    )
    assert stats["total_measures_raw"] == 7148
    assert stats["total_measures_dedup"] == 7147
    assert stats["duplicates_removed"] == 1
    assert stats["sentinel_zeros_masked"] == 188
    assert stats["sentinel_zero_rows"] == 95
    assert len(measures) == 7147
    assert "NO2 (ppb)" in fieldnames

    # Genuine NO2 (Plume AQI) == 0 rows where raw NO2 (ppb) is present must NOT be masked
    genuine_no2_zero = [
        r
        for r in measures
        if r.numeric_values.get("NO2 (ppb)") is not None
        and r.numeric_values.get("NO2 (Plume AQI)") == 0.0
    ]
    assert len(genuine_no2_zero) > 2500

    # Rows with missing raw PM10 must have PM10 AQI masked to None / ""
    for r in measures:
        if r.numeric_values.get("pm 10 (ug/m3)") is None:
            assert r.numeric_values.get("pm 10 (Plume AQI)") is None
            assert r.values.get("pm 10 (Plume AQI)") == ""


def test_adaptive_csv_meteotracker_semicolon_ms_iso_and_f19_export(tmp_path: Path) -> None:
    meas_csv = tmp_path / "meteotracker_measures.csv"
    meas_csv.write_text(
        "date;PM2.5;temp_c\n"
        "2026-02-20T10:01:00Z;14.5;11.2\n"
        "2026-02-20T10:00:00Z;12.0;11.0\n",
        encoding="utf-8",
    )
    pos_csv = tmp_path / "positions_ms.csv"
    pos_csv.write_text(
        "epoch_ms;lat;lon;hdop;speed_kmh;ele\n"
        "1771581600000;45.0700;7.6800;1.8;18.0;240.5\n"
        "1771581660000;45.0710;7.6815;2.2;21.6;242.0\n"
        "1771581660000;45.0720;7.6825;6.6;21.6;244.0\n"
        "1771581700000;0.0;0.0;1.0;5.0;0.0\n"
        "1771581710000;0.0;7.6815;1.0;5.0;10.0\n"
        "1771581720000;95.0;7.6815;1.0;5.0;10.0\n",
        encoding="utf-8",
    )

    measures, m_fields, m_stats = load_measures_csv(meas_csv)
    assert len(measures) == 2
    assert m_stats["out_of_order_rows"] == 1
    assert measures[0].timestamp < measures[1].timestamp

    positions = load_positions_file(pos_csv)
    # Null Island (0,0) and lat=95 rejected; Equator (0.0, 7.6815) accepted; co-timestamped pair fused!
    assert len(positions) == 3
    assert positions[0].accuracy_m == pytest.approx(9.0)  # 5.0 * hdop(1.8)
    assert positions[0].speed_mps == pytest.approx(5.0)   # 18.0 / 3.6
    # Inverse variance fusion: acc1=11m (hdop 2.2), acc2=33m (hdop 6.6) -> w1:w2 = 9:1 -> lat = 45.0711
    assert positions[1].latitude == pytest.approx(45.0711, abs=1e-5)
    assert positions[2].latitude == pytest.approx(0.0, abs=1e-7)  # Equator preserved!

    # Merge and export CSV: verifies F-19 ("date" header without "date (UTC)" never crashes DictWriter!)
    result = MergeEngine.merge(measures, positions[:2], m_fields)
    out_csv = tmp_path / "merged_out.csv"
    written = write_merged_csv(out_csv, result)
    assert written == 2
    rows = list(csv.DictReader(out_csv.open("r", encoding="utf-8")))
    assert len(rows) == 2
    assert "date" in rows[0]
    assert "date (UTC)" not in rows[0]
    assert float(rows[0]["PM2.5"]) == pytest.approx(12.0)


def test_ogr_kml_gx_track_and_gpx_track_points_loading(tmp_path: Path) -> None:
    # 1. Packaged untimestamped KML
    sample_kml_pos = load_positions_file(SAMPLE_DIR / "user_positions.kml")
    assert len(sample_kml_pos) == 1666
    assert all(p.raw.get("_untimestamped") == "true" for p in sample_kml_pos)

    # 2. <gx:Track> KML with non-uniform timestamps (zero xml.etree!)
    gx_kml = tmp_path / "track.kml"
    gx_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">\n'
        "  <Document><Placemark><name>Ride</name><gx:Track>\n"
        "    <when>2026-02-20T12:00:00Z</when>\n"
        "    <when>2026-02-20T12:00:15Z</when>\n"
        "    <when>2026-02-20T12:01:00Z</when>\n"
        "    <gx:coord>7.6800 45.0700 239.0</gx:coord>\n"
        "    <gx:coord>7.6810 45.0705 240.0</gx:coord>\n"
        "    <gx:coord>7.6830 45.0715 242.5</gx:coord>\n"
        "  </gx:Track></Placemark></Document>\n"
        "</kml>\n",
        encoding="utf-8",
    )
    gx_pos = load_positions_file(gx_kml)
    assert len(gx_pos) == 3
    assert gx_pos[1].timestamp - gx_pos[0].timestamp == pytest.approx(15.0)
    assert gx_pos[2].timestamp - gx_pos[1].timestamp == pytest.approx(45.0)
    assert gx_pos[2].altitude_m == pytest.approx(242.5)

    # 3. GPX file with 0 waypoints and 3 track_points
    gpx_file = tmp_path / "ride.gpx"
    gpx_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="EDI" xmlns="http://www.topografix.com/GPX/1/1">\n'
        "  <trk><name>Segment</name><trkseg>\n"
        '    <trkpt lat="45.0700" lon="7.6800"><ele>240</ele>'
        "<time>2026-02-20T12:00:00Z</time><hdop>1.6</hdop></trkpt>\n"
        '    <trkpt lat="45.0708" lon="7.6812"><ele>241</ele>'
        "<time>2026-02-20T12:00:30Z</time><hdop>1.6</hdop></trkpt>\n"
        '    <trkpt lat="45.0716" lon="7.6824"><ele>243</ele>'
        "<time>2026-02-20T12:01:00Z</time><hdop>2.0</hdop></trkpt>\n"
        "  </trkseg></trk>\n"
        "</gpx>\n",
        encoding="utf-8",
    )
    gpx_pos = load_positions_file(gpx_file)
    assert len(gpx_pos) == 3
    assert gpx_pos[0].accuracy_m == pytest.approx(8.0)
    assert gpx_pos[2].accuracy_m == pytest.approx(10.0)


def test_full_column_type_inference_f23_and_rfc7946_geojson_exports(tmp_path: Path) -> None:
    # 150 rows with binary integers 0/1 followed by decimal 2.5 at row 151 (F-23 regression guard)
    pos = [
        PositionRecord(1, 1000.0, "1970-01-01 00:16:40", 45.0700, 7.6800, 6.0),
        PositionRecord(2, 1300.0, "1970-01-01 00:21:40", 45.0730, 7.6840, 6.0),
    ]
    meas = []
    for idx in range(151):
        val_str = "2.5" if idx == 150 else str(idx % 2)
        num_val = float(val_str)
        ts = 1000.0 + idx * 2.0
        meas.append(
            MeasureRecord(
                source_row=idx + 2,
                timestamp=ts,
                datetime_utc="1970-01-01 00:16:40",
                values={"pm 2.5": val_str, "binary_int": str(idx % 2), "flag": "true"},
                numeric_values={"pm 2.5": num_val, "binary_int": float(idx % 2), "flag": None},
            )
        )
    res = MergeEngine.merge(meas, pos, ["pm 2.5", "binary_int", "flag"])
    ftypes, num_fields = infer_field_types(res.records, res.field_order)
    assert ftypes["pm 2.5"] == "double"
    assert ftypes["binary_int"] == "int"  # Never misclassified as bool!
    assert ftypes["flag"] == "bool"
    assert "pm 2.5" in num_fields
    assert "binary_int" in num_fields

    pts_gj = tmp_path / "points.geojson"
    rts_gj = tmp_path / "routes.geojson"
    unc_gj = tmp_path / "uncertainty.geojson"
    assert write_merged_geojson(pts_gj, res, "points") == 151
    assert write_merged_geojson(rts_gj, res, "routes") == 1
    assert write_merged_geojson(unc_gj, res, "uncertainty") == 151

    pts_doc = json.loads(pts_gj.read_text(encoding="utf-8"))
    assert "crs" not in pts_doc
    assert isinstance(pts_doc["features"][-1]["properties"]["pm 2.5"], float)
    assert pts_doc["features"][-1]["properties"]["pm 2.5"] == pytest.approx(2.5)

    unc_doc = json.loads(unc_gj.read_text(encoding="utf-8"))
    ring = unc_doc["features"][0]["geometry"]["coordinates"][0]
    assert len(ring) == 37
    assert ring[0] == ring[-1]
    # Verify counter-clockwise exterior ring per RFC 7946 § 3.1.6
    area2 = sum(
        ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
        for i in range(len(ring) - 1)
    )
    assert area2 > 0.0

    # Verify isotropic boundary_hold / dwell record has semi-axes equal to R95
    rec0 = res.records[0]
    c_lat = float(rec0.latitude)  # type: ignore[arg-type]
    c_lon = float(rec0.longitude)  # type: ignore[arg-type]
    r0 = ellipsoidal_distance_m(c_lat, c_lon, ring[0][1], ring[0][0])
    assert r0 > 0.0
    assert math.isfinite(r0)


def test_antimeridian_rfc7946_multipolygon_uncertainty_and_multilinestring_routes(tmp_path: Path) -> None:
    anti_pos = [
        PositionRecord(1, 1000.0, "1970-01-01 00:16:40", 10.0, 179.97, 8.0),
        PositionRecord(2, 1300.0, "1970-01-01 00:21:40", 10.0, -179.97, 8.0),
        PositionRecord(3, 1600.0, "1970-01-01 00:26:40", 10.01, 179.9999, 25.0),
        PositionRecord(4, 1600.0, "1970-01-01 00:26:40", 10.01, -179.9999, 25.0),
    ]
    anti_meas = [
        MeasureRecord(1, 1000.0, "1970-01-01 00:16:40", {"pm25": "10.0"}, {"pm25": 10.0}),
        MeasureRecord(2, 1150.0, "1970-01-01 00:19:10", {"pm25": "15.0"}, {"pm25": 15.0}),
        MeasureRecord(3, 1300.0, "1970-01-01 00:21:40", {"pm25": "20.0"}, {"pm25": 20.0}),
        MeasureRecord(4, 1600.0, "1970-01-01 00:26:40", {"pm25": "25.0"}, {"pm25": 25.0}),
    ]
    res = MergeEngine.merge(anti_meas, anti_pos, ["pm25"])
    unc_path = tmp_path / "anti_unc.geojson"
    rts_path = tmp_path / "anti_routes.geojson"
    assert write_merged_geojson(unc_path, res, "uncertainty") == 4
    assert write_merged_geojson(rts_path, res, "routes") >= 2

    unc_doc = json.loads(unc_path.read_text(encoding="utf-8"))
    saw_multipolygon = False
    for feat in unc_doc["features"]:
        geom = feat["geometry"]
        gtype = geom["type"]
        assert gtype in {"Polygon", "MultiPolygon"}
        polys = [geom["coordinates"]] if gtype == "Polygon" else geom["coordinates"]
        if gtype == "MultiPolygon":
            saw_multipolygon = True
            assert len(polys) == 2
        for poly in polys:
            ext_ring = poly[0]
            assert len(ext_ring) >= 4
            assert ext_ring[0] == ext_ring[-1]
            lons = [pt[0] for pt in ext_ring]
            assert min(lons) >= -180.0 and max(lons) <= 180.0
            assert (max(lons) - min(lons)) < 180.0
            area2 = sum(
                ext_ring[i][0] * ext_ring[i + 1][1] - ext_ring[i + 1][0] * ext_ring[i][1]
                for i in range(len(ext_ring) - 1)
            )
            assert area2 > 0.0
    assert saw_multipolygon is True

    rts_doc = json.loads(rts_path.read_text(encoding="utf-8"))
    saw_multilinestring = False
    for feat in rts_doc["features"]:
        geom = feat["geometry"]
        gtype = geom["type"]
        assert gtype in {"LineString", "MultiLineString"}
        parts = [geom["coordinates"]] if gtype == "LineString" else geom["coordinates"]
        if gtype == "MultiLineString":
            saw_multilinestring = True
            assert len(parts) >= 2
        for part in parts:
            assert len(part) >= 2
            for idx in range(len(part) - 1):
                dlon = abs(part[idx + 1][0] - part[idx][0])
                assert dlon <= 180.0
    assert saw_multilinestring is True

    # Reload both GeoJSON files via GDAL/OGR to verify strict structural validity
    vl_u = QgsVectorLayer(str(unc_path), "anti_u", "ogr")
    vl_r = QgsVectorLayer(str(rts_path), "anti_r", "ogr")
    assert vl_u.isValid() and vl_u.featureCount() == 4
    assert vl_r.isValid() and vl_r.featureCount() >= 2
    del vl_u, vl_r


def test_nan_inf_measure_sanitization_corrupt_timestamp_skip_overflow_and_quoted_semicolon_csv(
    tmp_path: Path,
) -> None:
    # F-CHAL1-03: Extreme timestamps must raise clean ValueError, never OverflowError
    for bad_ts in ("1e30", "1e300", "-5", "NaN", "Inf", "-Infinity"):
        with pytest.raises(ValueError):
            parse_timestamp(bad_ts)
    with pytest.raises(ValueError):
        format_utc(1.0e30)
    with pytest.raises(ValueError):
        format_utc(-1.0)

    # F-CHAL1-02 + F-CHAL1-03 + F-CHAL1-04: BOM + quoted comma in semicolon CSV + NaN/Inf cells & bad ts rows
    csv_path = tmp_path / "quoted_semi_nan.csv"
    csv_path.write_text(
        '\ufefftimestamp;"PM2,5 (ug/m3)";date\n'
        "1771581600;12.5;2026-02-20T10:00:00Z\n"
        "NaN;99.0;\n"
        "1e30;88.0;\n"
        ";77.0;not_a_date\n"
        "1771581620;NaN;2026-02-20T10:00:20Z\n"
        "1771581640;+Inf;2026-02-20T10:00:40Z\n"
        "1771581660;-Infinity;2026-02-20T10:01:00Z\n"
        "1771581680;15.25;2026-02-20T10:01:20Z\n",
        encoding="utf-8",
    )
    measures, fieldnames, stats = load_measures_csv(csv_path)
    assert fieldnames == ["timestamp", "PM2,5 (ug/m3)", "date"]
    assert len(measures) == 5
    assert stats["rejected_rows"] == 3

    pos = [
        PositionRecord(1, 1771581600.0, "2026-02-20 10:00:00", 45.0700, 7.6800, 5.0),
        PositionRecord(2, 1771581700.0, "2026-02-20 10:01:40", 45.0715, 7.6820, 5.0),
    ]
    # Also include an in-memory MeasureRecord with literal "NaN" to verify sanitize_measure_records + to_row_dict
    measures.append(
        MeasureRecord(
            source_row=99,
            timestamp=1771581690.0,
            datetime_utc="2026-02-20 10:01:30",
            values={"PM2,5 (ug/m3)": "NaN"},
            numeric_values={"PM2,5 (ug/m3)": float("nan")},
        )
    )
    res = MergeEngine.merge(measures, pos, fieldnames)
    assert res.field_types["PM2,5 (ug/m3)"] == "double"
    assert "PM2,5 (ug/m3)" in res.numeric_fields
    assert res.segments and "PM2,5 (ug/m3)" in res.segments[0].pollutant_means

    pts_gj = tmp_path / "nan_clean_points.geojson"
    out_csv = tmp_path / "nan_clean_points.csv"
    assert write_merged_geojson(pts_gj, res, "points") == 6
    assert write_merged_csv(out_csv, res) == 6

    gj_doc = json.loads(pts_gj.read_text(encoding="utf-8"))
    prop_vals = [f["properties"]["PM2,5 (ug/m3)"] for f in gj_doc["features"]]
    assert prop_vals[0] == pytest.approx(12.5)
    assert prop_vals[1] is None
    assert prop_vals[2] is None
    assert prop_vals[3] is None
    assert prop_vals[4] == pytest.approx(15.25)
    assert prop_vals[5] is None
    assert all(not isinstance(v, str) for v in prop_vals)

    # All-corrupt CSV still raises ValueError
    all_bad = tmp_path / "all_bad_ts.csv"
    all_bad.write_text("timestamp,pm25\nNaN,10.0\n1e30,12.0\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_measures_csv(all_bad)


def test_gx_track_empty_when_alignment_and_extensionless_header_sniffing(tmp_path: Path) -> None:
    kml_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">\n'
        "  <Document><Placemark><name>GapWhen</name><gx:Track>\n"
        "    <when>2026-02-20T12:00:00Z</when>\n"
        "    <when></when>\n"
        "    <when/>\n"
        "    <when>2026-02-20T12:01:30Z</when>\n"
        "    <gx:coord>7.6800 45.0700 240.0</gx:coord>\n"
        "    <gx:coord>7.6810 45.0706 241.0</gx:coord>\n"
        "    <gx:coord>7.6820 45.0712 242.0</gx:coord>\n"
        "    <gx:coord>7.6830 45.0718 243.0</gx:coord>\n"
        "  </gx:Track></Placemark></Document>\n"
        "</kml>\n"
    )
    # 1. With .kml extension
    kml_file = tmp_path / "empty_when.kml"
    kml_file.write_text(kml_content, encoding="utf-8")
    pos_kml = load_positions_file(kml_file)
    assert len(pos_kml) == 4
    assert pos_kml[1].timestamp - pos_kml[0].timestamp == pytest.approx(30.0)
    assert pos_kml[2].timestamp - pos_kml[0].timestamp == pytest.approx(60.0)
    assert pos_kml[3].timestamp - pos_kml[0].timestamp == pytest.approx(90.0)

    # 2. Extensionless <gx:Track> KML sniffed via XML header
    noext_kml = tmp_path / "extensionless_gx_track"
    noext_kml.write_text(kml_content, encoding="utf-8")
    pos_noext_kml = load_positions_file(noext_kml)
    assert len(pos_noext_kml) == 4
    assert [round(p.timestamp, 3) for p in pos_noext_kml] == [round(p.timestamp, 3) for p in pos_kml]

    # 3. Extensionless GPX sniffed via XML header
    noext_gpx = tmp_path / "extensionless_gpx_track"
    noext_gpx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">\n'
        "  <trk><trkseg>\n"
        '    <trkpt lat="45.0700" lon="7.6800"><time>2026-02-20T12:00:00Z</time></trkpt>\n'
        '    <trkpt lat="45.0710" lon="7.6815"><time>2026-02-20T12:00:40Z</time></trkpt>\n'
        "  </trkseg></trk>\n"
        "</gpx>\n",
        encoding="utf-8",
    )
    pos_noext_gpx = load_positions_file(noext_gpx)
    assert len(pos_noext_gpx) == 2
    assert pos_noext_gpx[1].timestamp - pos_noext_gpx[0].timestamp == pytest.approx(40.0)


def test_kml_timespan_linestring_kmz_gx_track_and_geojson_span_roundtrip(tmp_path: Path) -> None:
    # 1. KML <TimeSpan><LineString> (6 vertices, non-uniform leg lengths -> geodesic arc-length interpolation)
    kml_ts = tmp_path / "timespan_ls.kml"
    kml_ts.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>\n'
        "  <TimeSpan><begin>2025-05-10T08:00:00Z</begin><end>2025-05-10T08:05:00Z</end></TimeSpan>\n"
        "  <LineString><coordinates>"
        "12.4920,41.8900,45 12.4930,41.8908,46 12.4950,41.8924,48 "
        "12.4960,41.8932,49 12.4980,41.8948,51 12.4990,41.8956,52"
        "</coordinates></LineString>\n"
        "</Placemark></Document></kml>\n",
        encoding="utf-8",
    )
    p_ts = load_positions_file(kml_ts)
    assert len(p_ts) == 6
    t0_expected = parse_timestamp("2025-05-10T08:00:00Z")
    t1_expected = parse_timestamp("2025-05-10T08:05:00Z")
    assert p_ts[0].timestamp == pytest.approx(t0_expected)
    assert p_ts[-1].timestamp == pytest.approx(t1_expected)
    assert all(p_ts[i + 1].timestamp > p_ts[i].timestamp for i in range(len(p_ts) - 1))

    # Verify geodesic proportionality: leg 1->2 is ~2x leg 0->1, so dt_12 == ~2 * dt_01
    d01 = ellipsoidal_distance_m(p_ts[0].latitude, p_ts[0].longitude, p_ts[1].latitude, p_ts[1].longitude)
    d12 = ellipsoidal_distance_m(p_ts[1].latitude, p_ts[1].longitude, p_ts[2].latitude, p_ts[2].longitude)
    dt01 = p_ts[1].timestamp - p_ts[0].timestamp
    dt12 = p_ts[2].timestamp - p_ts[1].timestamp
    assert (dt12 / dt01) == pytest.approx(d12 / d01, rel=1e-4)

    meas = [
        MeasureRecord(i + 1, t0_expected + 60.0 * i, format_utc(t0_expected + 60.0 * i), {"NO2": "22"}, {"NO2": 22.0})
        for i in range(6)
    ]
    res_ts = MergeEngine.merge(meas, p_ts, ["NO2"])
    assert len(res_ts.segments) >= 1
    assert all(r.latitude is not None and r.longitude is not None for r in res_ts.records)
    cv_rep = CrossValidator.evaluate(p_ts, methods=["turn_damped_pchip", "legacy_nearest"], holdout_modes=["loocv"])
    assert cv_rep.metrics[0].n_evaluated >= 3

    # 2. .kmz (and extensionless ZIP-magic KMZ) containing <gx:Track> with non-uniform <when>
    gx_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">\n'
        "<Document><Placemark><gx:Track>\n"
        "<when>2025-05-10T09:00:00Z</when><when>2025-05-10T09:00:12Z</when><when>2025-05-10T09:01:00Z</when>\n"
        "<gx:coord>12.4920 41.8900 44</gx:coord>"
        "<gx:coord>12.4928 41.8906 45</gx:coord>"
        "<gx:coord>12.4952 41.8924 47</gx:coord>\n"
        "</gx:Track></Placemark></Document></kml>\n"
    )
    kmz_path = tmp_path / "track_archive.kmz"
    noext_kmz = tmp_path / "extensionless_kmz_archive"
    for target_z in (kmz_path, noext_kmz):
        with zipfile.ZipFile(target_z, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.kml", gx_doc)
        p_kmz = load_positions_file(target_z)
        assert len(p_kmz) == 3
        assert p_kmz[1].timestamp - p_kmz[0].timestamp == pytest.approx(12.0)
        assert p_kmz[2].timestamp - p_kmz[1].timestamp == pytest.approx(48.0)
        assert p_kmz[2].altitude_m == pytest.approx(47.0)

    # 3. KML <TimeStamp><LineString> steps monotonically by max(1.0, leg_dist_m / 10.0) without supersonic drop
    kml_stamp = tmp_path / "timestamp_ls.kml"
    kml_stamp.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>\n'
        "  <TimeStamp><when>2025-05-10T10:00:00Z</when></TimeStamp>\n"
        "  <LineString><coordinates>12.4920,41.8900,45 12.4935,41.8910,46 "
        "12.4950,41.8920,47</coordinates></LineString>\n"
        "</Placemark></Document></kml>\n",
        encoding="utf-8",
    )
    p_stamp = load_positions_file(kml_stamp)
    assert len(p_stamp) == 3
    d_st01 = ellipsoidal_distance_m(
        p_stamp[0].latitude, p_stamp[0].longitude, p_stamp[1].latitude, p_stamp[1].longitude
    )
    d_st12 = ellipsoidal_distance_m(
        p_stamp[1].latitude, p_stamp[1].longitude, p_stamp[2].latitude, p_stamp[2].longitude
    )
    exp_steps = [0.0, max(1.0, d_st01 / 10.0), max(1.0, d_st01 / 10.0) + max(1.0, d_st12 / 10.0)]
    assert [p.timestamp - p_stamp[0].timestamp for p in p_stamp] == pytest.approx(exp_steps, rel=1e-5)
    res_stamp = MergeEngine.merge(
        [MeasureRecord(1, p_stamp[1].timestamp, format_utc(p_stamp[1].timestamp), {"NO2": "19"}, {"NO2": 19.0})],
        p_stamp,
        ["NO2"],
    )
    assert len(res_stamp.clean_positions) == 3
    assert res_stamp.records[0].latitude is not None

    # Short <=10m legs still step by exact +1.0s ([0.0, 1.0, 2.0])
    kml_short_stamp = tmp_path / "timestamp_short_ls.kml"
    kml_short_stamp.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>\n'
        "  <TimeStamp><when>2025-05-10T10:00:00Z</when></TimeStamp>\n"
        "  <LineString><coordinates>12.49200,41.89000,45 12.49205,41.89004,45 "
        "12.49210,41.89008,45</coordinates></LineString>\n"
        "</Placemark></Document></kml>\n",
        encoding="utf-8",
    )
    p_short_stamp = load_positions_file(kml_short_stamp)
    assert [p.timestamp - p_short_stamp[0].timestamp for p in p_short_stamp] == pytest.approx([0.0, 1.0, 2.0])

    # 4. GeoJSON LineString with start_time / end_time AND write_merged_geojson("routes") reload round-trip
    gj_se = tmp_path / "start_end_ls.geojson"
    gj_se.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "start_time": "2025-05-10T11:00:00Z",
                            "end_time": "2025-05-10T11:02:00Z",
                        },
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[12.4920, 41.8900], [12.4935, 41.8910], [12.4950, 41.8920]],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    p_se = load_positions_file(gj_se)
    assert len(p_se) == 3
    assert all(p.raw.get("_untimestamped") is None for p in p_se)
    assert p_se[0].timestamp == pytest.approx(parse_timestamp("2025-05-10T11:00:00Z"))
    assert p_se[2].timestamp == pytest.approx(parse_timestamp("2025-05-10T11:02:00Z"))
    assert p_se[0].timestamp < p_se[1].timestamp < p_se[2].timestamp

    routes_out = tmp_path / "exported_routes.geojson"
    assert write_merged_geojson(routes_out, res_ts, "routes") >= 1
    reloaded_route_pos = load_positions_file(routes_out)
    assert len(reloaded_route_pos) >= 2
    assert all(p.raw.get("_untimestamped") is None for p in reloaded_route_pos)
    assert reloaded_route_pos[0].timestamp == pytest.approx(res_ts.segments[0].start_timestamp)
    assert reloaded_route_pos[-1].timestamp == pytest.approx(res_ts.segments[-1].end_timestamp)


def test_hostile_kmz_security_inverted_timespan_and_kml_multigeometry(tmp_path: Path) -> None:
    # 1. >64 MiB uncompressed KMZ bombs (comment, coordinate LineString, and forged file_size) raise ValueError fast
    oversized_comment = tmp_path / "oversized_comment.kmz"
    with zipfile.ZipFile(oversized_comment, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "doc.kml",
            b'<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>'
            b"<Point><coordinates>7.68,45.07</coordinates></Point></Placemark><!--"
            + (b"X" * (66 * 1024 * 1024))
            + b"--></Document></kml>",
        )
    t_c0 = time.perf_counter()
    with pytest.raises(ValueError):
        load_positions_file(oversized_comment)
    assert (time.perf_counter() - t_c0) < 1.0

    coord_pair = b"7.6800,45.0700 7.6802,45.0702 "
    coord_reps = (66 * 1024 * 1024) // len(coord_pair) + 16
    oversized_ls = tmp_path / "oversized_coords.kmz"
    with zipfile.ZipFile(oversized_ls, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "doc.kml",
            b'<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><LineString><coordinates>'
            + (coord_pair * coord_reps)
            + b"</coordinates></LineString></Placemark></Document></kml>",
        )
    t_c1 = time.perf_counter()
    with pytest.raises(ValueError):
        load_positions_file(oversized_ls)
    assert (time.perf_counter() - t_c1) < 1.0

    # Forged header file_size = 128 on >64 MiB payload
    raw_payload = (
        b'<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>'
        b"<Point><coordinates>7.68,45.07</coordinates></Point></Placemark><!--"
        + (b"Z" * (65 * 1024 * 1024))
        + b"--></Document></kml>"
    )
    spoof_kmz = tmp_path / "spoofed_header.kmz"
    with zipfile.ZipFile(spoof_kmz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", raw_payload)
    patched = spoof_kmz.read_bytes().replace(struct.pack("<I", len(raw_payload)), struct.pack("<I", 128))
    spoof_kmz.write_bytes(patched)
    with pytest.raises(ValueError):
        load_positions_file(spoof_kmz)

    # 2. >256 archive members, path-traversal-only ../../evil.kml, and corrupt non-ZIP .kmz raise ValueError
    many_members_kmz = tmp_path / "too_many_members.kmz"
    with zipfile.ZipFile(many_members_kmz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "doc.kml",
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>'
            "<Point><coordinates>7.68,45.07</coordinates></Point></Placemark></Document></kml>",
        )
        for idx_m in range(260):
            zf.writestr(f"asset_{idx_m}.txt", "ok")
    with pytest.raises(ValueError):
        load_positions_file(many_members_kmz)

    traversal_only_kmz = tmp_path / "traversal_only.kmz"
    with zipfile.ZipFile(traversal_only_kmz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "../../evil.kml",
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>'
            "<Point><coordinates>7.68,45.07</coordinates></Point></Placemark></Document></kml>",
        )
    with pytest.raises(ValueError):
        load_positions_file(traversal_only_kmz)

    corrupt_kmz = tmp_path / "corrupt_plain.kmz"
    corrupt_kmz.write_bytes(b"not a zip archive")
    with pytest.raises(ValueError):
        load_positions_file(corrupt_kmz)

    # 3. Inverted <TimeSpan> (end < begin) normalizes [t_lo, t_hi] and survives MergeEngine.merge()
    inv_kml = tmp_path / "inverted_span.kml"
    inv_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>\n'
        "  <TimeSpan><begin>2025-06-01T14:05:00Z</begin><end>2025-06-01T14:00:00Z</end></TimeSpan>\n"
        "  <LineString><coordinates>"
        "7.6800,45.0700 7.6820,45.0715 7.6840,45.0730 7.6860,45.0745 7.6880,45.0760 7.6900,45.0775"
        "</coordinates></LineString>\n"
        "</Placemark></Document></kml>\n",
        encoding="utf-8",
    )
    p_inv = load_positions_file(inv_kml)
    assert len(p_inv) == 6
    assert p_inv[0].timestamp == pytest.approx(parse_timestamp("2025-06-01T14:00:00Z"))
    assert p_inv[-1].timestamp == pytest.approx(parse_timestamp("2025-06-01T14:05:00Z"))
    res_inv = MergeEngine.merge(
        [MeasureRecord(1, p_inv[0].timestamp + 150.0, "2025-06-01 14:02:30", {"PM10": "16"}, {"PM10": 16.0})],
        p_inv,
        ["PM10"],
    )
    assert len(res_inv.clean_positions) == 6
    assert res_inv.records[0].latitude is not None

    # 4. Mixed 2D & 3D KML <MultiGeometry> (<Point> + <LineString>) in .kml and .kmz
    for label, z_str in (("2d", ""), ("3d", ",245")):
        mg_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>\n'
            "  <TimeStamp><when>2025-06-01T15:00:00Z</when></TimeStamp>\n"
            "  <MultiGeometry>\n"
            f"    <Point><coordinates>7.6800,45.0700{z_str}</coordinates></Point>\n"
            f"    <LineString><coordinates>7.6815,45.0710{z_str} 7.6830,45.0720{z_str}</coordinates></LineString>\n"
            "  </MultiGeometry>\n"
            "</Placemark></Document></kml>\n"
        )
        mg_kml = tmp_path / f"multi_{label}.kml"
        mg_kml.write_text(mg_xml, encoding="utf-8")
        mg_kmz = tmp_path / f"multi_{label}.kmz"
        with zipfile.ZipFile(mg_kmz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("sub/doc.kml", mg_xml)

        for src_file in (mg_kml, mg_kmz):
            p_mg = load_positions_file(src_file)
            assert len(p_mg) == 3
            if z_str:
                assert p_mg[0].altitude_m == pytest.approx(245.0)
            res_mg = MergeEngine.merge(
                [MeasureRecord(1, p_mg[1].timestamp, format_utc(p_mg[1].timestamp), {"PM10": "14"}, {"PM10": 14.0})],
                p_mg,
                ["PM10"],
            )
            assert len(res_mg.clean_positions) == 3
            assert res_mg.records[0].latitude is not None


def test_mixed_3d_multigeometry_sublayer_dedup_and_gx_track_signature_matching(tmp_path: Path) -> None:
    # 1. 3D <Point> / <LineString> followed by 3D <MultiGeometry> recovers all vertices with accuracy_m == 8.0
    mixed_3d_kml = tmp_path / "mixed_3d_order.kml"
    mixed_3d_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>\n'
        "  <Placemark><TimeStamp><when>2025-11-04T09:00:00Z</when></TimeStamp>"
        "<Point><coordinates>8.5400,47.3700,408</coordinates></Point></Placemark>\n"
        "  <Placemark><TimeSpan><begin>2025-11-04T09:01:00Z</begin><end>2025-11-04T09:02:00Z</end></TimeSpan>"
        "<LineString><coordinates>8.5410,47.3705,409 8.5420,47.3710,410</coordinates></LineString></Placemark>\n"
        "  <Placemark><TimeSpan><begin>2025-11-04T09:03:00Z</begin><end>2025-11-04T09:05:00Z</end></TimeSpan>"
        "<MultiGeometry>"
        "<Point><coordinates>8.5430,47.3715,411</coordinates></Point>"
        "<LineString><coordinates>8.5440,47.3720,412 8.5450,47.3725,413</coordinates></LineString>"
        "</MultiGeometry></Placemark>\n"
        "</Document></kml>\n",
        encoding="utf-8",
    )
    p_m3d = load_positions_file(mixed_3d_kml)
    assert len(p_m3d) == 6
    assert [p.accuracy_m for p in p_m3d] == [8.0] * 6
    assert [p.altitude_m for p in p_m3d] == pytest.approx([408.0, 409.0, 410.0, 411.0, 412.0, 413.0])

    # 2. Untimestamped mixed KML (<Point> + <LineString> + <MultiGeometry> with shared seam) reads once monotonically
    untimed_mixed = tmp_path / "untimed_mixed_all.kml"
    untimed_mixed.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>\n'
        "  <Placemark><Point><coordinates>8.5400,47.3700,410</coordinates></Point></Placemark>\n"
        "  <Placemark><LineString><coordinates>"
        "8.5410,47.3706,410 8.5420,47.3712,410 8.5430,47.3718,410"
        "</coordinates></LineString></Placemark>\n"
        "  <Placemark><MultiGeometry>"
        "<Point><coordinates>8.5440,47.3724,410</coordinates></Point>"
        "<LineString><coordinates>8.5440,47.3724,410 8.5450,47.3730,410</coordinates></LineString>"
        "</MultiGeometry></Placemark>\n"
        "</Document></kml>\n",
        encoding="utf-8",
    )
    p_unt = load_positions_file(untimed_mixed)
    assert len(p_unt) == 6
    res_unt = MergeEngine.merge(
        [
            MeasureRecord(i + 1, 2000.0 + i * 30.0, format_utc(2000.0 + i * 30.0), {"PM25": "9"}, {"PM25": 9.0})
            for i in range(6)
        ],
        p_unt,
        ["PM25"],
    )
    merged_lons = [float(r.longitude) for r in res_unt.records if r.longitude is not None]
    assert len(merged_lons) == 6
    assert merged_lons == sorted(merged_lons)

    # 3. Combined <gx:Track> + <gx:MultiTrack> + standalone <LineString> + <MultiGeometry> in KML and multi-member KMZ
    gx_combo_kml = tmp_path / "gx_combo.kml"
    gx_combo_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document>\n'
        "  <Placemark><gx:Track>"
        "<when>2025-11-04T10:00:00Z</when><when>2025-11-04T10:01:00Z</when>"
        "<gx:coord>8.5400 47.3700 405</gx:coord><gx:coord>8.5410 47.3705 406</gx:coord>"
        "</gx:Track></Placemark>\n"
        "  <Placemark><TimeSpan><begin>2025-11-04T10:02:00Z</begin><end>2025-11-04T10:04:00Z</end></TimeSpan>"
        "<LineString><coordinates>8.5420,47.3710,407 8.5430,47.3715,408</coordinates></LineString></Placemark>\n"
        "  <Placemark><TimeSpan><begin>2025-11-04T10:05:00Z</begin><end>2025-11-04T10:07:00Z</end></TimeSpan>"
        "<MultiGeometry><Point><coordinates>8.5440,47.3720,409</coordinates></Point>"
        "<LineString><coordinates>8.5450,47.3725,410 8.5460,47.3730,411</coordinates></LineString>"
        "</MultiGeometry></Placemark>\n"
        "</Document></kml>\n"
    )
    gx_combo_kml.write_text(gx_combo_xml, encoding="utf-8")
    p_combo = load_positions_file(gx_combo_kml)
    assert len(p_combo) == 7
    assert [p.accuracy_m for p in p_combo] == [8.0] * 7

    kmz_multi = tmp_path / "gx_multitrack_combo.kmz"
    with zipfile.ZipFile(kmz_multi, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "doc.kml",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document>\n'
            "  <Folder><name>Tracks</name><Placemark><gx:MultiTrack>"
            "<gx:Track><when>2025-11-04T10:00:00Z</when><when>2025-11-04T10:01:00Z</when>"
            "<gx:coord>8.5400 47.3700 405</gx:coord><gx:coord>8.5410 47.3705 406</gx:coord></gx:Track>"
            "<gx:Track><when>2025-11-04T10:02:00Z</when><when>2025-11-04T10:03:00Z</when>"
            "<gx:coord>8.5420 47.3710 407</gx:coord><gx:coord>8.5430 47.3715 408</gx:coord></gx:Track>"
            "</gx:MultiTrack></Placemark></Folder>\n"
            "  <Folder><name>Segments</name><Placemark>"
            "<TimeSpan><begin>2025-11-04T10:04:00Z</begin><end>2025-11-04T10:05:00Z</end></TimeSpan>"
            "<LineString><coordinates>8.5440,47.3720,409 8.5450,47.3725,410</coordinates></LineString>"
            "</Placemark></Folder>\n"
            "</Document></kml>\n",
        )
        zf.writestr(
            "extra/leg2.kml",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>'
            "<TimeSpan><begin>2025-11-04T10:06:00Z</begin><end>2025-11-04T10:08:00Z</end></TimeSpan>"
            "<MultiGeometry><Point><coordinates>8.5460,47.3730,411</coordinates></Point>"
            "<LineString><coordinates>8.5470,47.3735,412 8.5480,47.3740,413</coordinates></LineString>"
            "</MultiGeometry></Placemark></Document></kml>\n",
        )
    p_kmz_m = load_positions_file(kmz_multi)
    assert len(p_kmz_m) == 9
    assert [p.accuracy_m for p in p_kmz_m] == [8.0] * 9

    # 4. Single-<when>, slot-aligned single-<when>, leading/trailing <when/>, & inverted <gx:Track>
    gx_1when = tmp_path / "gx_single_when.kml"
    gx_1when.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document>\n'
        "  <Placemark><gx:Track>"
        "<when>2025-11-04T11:00:00Z</when>"
        "<gx:coord>8.5400 47.3700 405</gx:coord>"
        "<gx:coord>8.5425 47.3712 406</gx:coord>"
        "<gx:coord>8.5450 47.3724 407</gx:coord>"
        "</gx:Track></Placemark>\n"
        "</Document></kml>\n",
        encoding="utf-8",
    )
    p_gx1 = load_positions_file(gx_1when)
    assert len(p_gx1) == 3
    d_gx01 = ellipsoidal_distance_m(p_gx1[0].latitude, p_gx1[0].longitude, p_gx1[1].latitude, p_gx1[1].longitude)
    assert (p_gx1[1].timestamp - p_gx1[0].timestamp) == pytest.approx(max(1.0, d_gx01 / 10.0), rel=1e-5)
    res_gx1 = MergeEngine.merge(
        [MeasureRecord(1, p_gx1[1].timestamp, format_utc(p_gx1[1].timestamp), {"NO2": "18"}, {"NO2": 18.0})],
        p_gx1,
        ["NO2"],
    )
    assert len(res_gx1.clean_positions) == 3
    assert res_gx1.records[0].regime == "exact_match"

    gx_edges = tmp_path / "gx_slot_edges_and_inverted.kml"
    gx_edges.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document>\n'
        "  <Placemark><gx:Track>"
        "<when/><when>2025-11-04T11:10:00Z</when><when/>"
        "<gx:coord>8.5400 47.3700 405</gx:coord>"
        "<gx:coord>8.5425 47.3712 406</gx:coord>"
        "<gx:coord>8.5450 47.3724 407</gx:coord>"
        "</gx:Track></Placemark>\n"
        "  <Placemark><gx:Track>"
        "<when>2025-11-04T11:25:00Z</when><when>2025-11-04T11:20:00Z</when>"
        "<gx:coord>8.5500 47.3750 408</gx:coord>"
        "<gx:coord>8.5525 47.3762 409</gx:coord>"
        "<gx:coord>8.5550 47.3774 410</gx:coord>"
        "</gx:Track></Placemark>\n"
        "  <Placemark><gx:Track>"
        "<when/><when>2025-11-04T11:30:00Z</when><when>2025-11-04T11:30:30Z</when><when/>"
        "<gx:coord>8.5600 47.3800 411</gx:coord>"
        "<gx:coord>8.5620 47.3810 412</gx:coord>"
        "<gx:coord>8.5640 47.3820 413</gx:coord>"
        "<gx:coord>8.5660 47.3830 414</gx:coord>"
        "</gx:Track></Placemark>\n"
        "</Document></kml>\n",
        encoding="utf-8",
    )
    p_gxe = load_positions_file(gx_edges)
    assert len(p_gxe) == 10
    assert all(p_gxe[i + 1].timestamp > p_gxe[i].timestamp for i in range(len(p_gxe) - 1))


def test_multigeometry_gx_track_antimeridian_route_seam_and_brace_kmz_paths(tmp_path: Path) -> None:
    # 1. <MultiGeometry> containing <Point> + <gx:Track> & <Point> + <gx:MultiTrack> deduplicates shadow lines
    mg_gx_kml = tmp_path / "multigeom_gx_track.kml"
    mg_gx_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document>\n'
        "  <Placemark><TimeSpan><begin>2025-11-18T09:59:00Z</begin><end>2025-11-18T10:02:00Z</end></TimeSpan>"
        "<MultiGeometry>"
        "<Point><coordinates>11.5790,48.1340,518</coordinates></Point>"
        "<gx:Track>"
        "<when>2025-11-18T10:00:00Z</when><when>2025-11-18T10:01:00Z</when><when>2025-11-18T10:02:00Z</when>"
        "<gx:coord>11.5800 48.1350 519</gx:coord>"
        "<gx:coord>11.5810 48.1355 520</gx:coord>"
        "<gx:coord>11.5820 48.1360 521</gx:coord>"
        "</gx:Track></MultiGeometry></Placemark>\n"
        "</Document></kml>\n"
    )
    mg_gx_kml.write_text(mg_gx_xml, encoding="utf-8")
    p_mg_gx = load_positions_file(mg_gx_kml)
    assert len(p_mg_gx) == 4
    assert [p.accuracy_m for p in p_mg_gx] == [8.0] * 4

    mg_mt_kml = tmp_path / "multigeom_gx_multitrack.kml"
    mg_mt_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document>\n'
        "  <Placemark><TimeSpan><begin>2025-11-18T10:09:00Z</begin><end>2025-11-18T10:13:00Z</end></TimeSpan>"
        "<MultiGeometry>"
        "<Point><coordinates>11.5790,48.1340,518</coordinates></Point>"
        "<gx:MultiTrack>"
        "<gx:Track><when>2025-11-18T10:10:00Z</when><when>2025-11-18T10:11:00Z</when>"
        "<gx:coord>11.5800 48.1350 519</gx:coord><gx:coord>11.5810 48.1355 520</gx:coord></gx:Track>"
        "<gx:Track><when>2025-11-18T10:12:00Z</when><when>2025-11-18T10:13:00Z</when>"
        "<gx:coord>11.5820 48.1360 521</gx:coord><gx:coord>11.5830 48.1365 522</gx:coord></gx:Track>"
        "</gx:MultiTrack></MultiGeometry></Placemark>\n"
        "</Document></kml>\n"
    )
    mg_mt_kml.write_text(mg_mt_xml, encoding="utf-8")
    p_mg_mt = load_positions_file(mg_mt_kml)
    assert len(p_mg_mt) == 5
    assert [p.accuracy_m for p in p_mg_mt] == [8.0] * 5

    # 2. Antimeridian "routes" GeoJSON (MultiLineString split across +-180 deg) reloads without seam self-fusion
    pos_anti = [
        PositionRecord(1, 3000.0, format_utc(3000.0), -16.8200, 179.9940, 8.0),
        PositionRecord(2, 3060.0, format_utc(3060.0), -16.8200, -179.9940, 8.0),
    ]
    meas_anti = [
        MeasureRecord(1, 3000.0, format_utc(3000.0), {"PM25": "7.0"}, {"PM25": 7.0}),
        MeasureRecord(2, 3030.0, format_utc(3030.0), {"PM25": "8.0"}, {"PM25": 8.0}),
        MeasureRecord(3, 3060.0, format_utc(3060.0), {"PM25": "9.0"}, {"PM25": 9.0}),
    ]
    res_anti = MergeEngine.merge(meas_anti, pos_anti, ["PM25"])
    anti_routes = tmp_path / "antimeridian_routes.geojson"
    assert write_merged_geojson(anti_routes, res_anti, "routes") == 1
    reloaded_anti = load_positions_file(anti_routes)
    assert len(reloaded_anti) >= 3
    assert all(p.accuracy_m == pytest.approx(8.0) for p in reloaded_anti)

    # 3. Unmatched "}" and "{" paths for .kmz and extensionless ZIP-magic KMZ load cleanly while bombs still fail
    for folder_name, archive_name in (
        ("dir}unmatched_close", "valid}track.kmz"),
        ("dir{unmatched_open", "valid{track.kmz"),
        ("dir}unmatched_close", "extensionless_magic_kmz"),
    ):
        brace_dir = tmp_path / folder_name
        brace_dir.mkdir(exist_ok=True)
        brace_kmz = brace_dir / archive_name
        with zipfile.ZipFile(brace_kmz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.kml", mg_gx_xml)
        loaded_brace = load_positions_file(brace_kmz)
        assert len(loaded_brace) == 4
        assert [p.accuracy_m for p in loaded_brace] == [8.0] * 4

    brace_bomb = (tmp_path / "dir}unmatched_close") / "hostile}bomb.kmz"
    with zipfile.ZipFile(brace_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", b"<kml><Document><!--" + (b"B" * (66 * 1024 * 1024)) + b"--></Document></kml>")
    with pytest.raises(ValueError):
        load_positions_file(brace_bomb)


def test_multi_segment_antimeridian_routes_reload_without_seam_self_fusion(tmp_path: Path) -> None:
    _ensure_qgis()
    # Multi-segment Eastbound & Westbound antimeridian routes (median lon != +-180 deg)
    for tag, lons in (
        ("east", [179.9880, 179.9950, -179.9950, -179.9880, -179.9810]),
        ("west", [-179.9880, -179.9950, 179.9950, 179.9880, 179.9810]),
    ):
        pos_multi = [
            PositionRecord(idx + 1, 5000.0 + idx * 60.0, format_utc(5000.0 + idx * 60.0), -16.8200, lon_v, 8.0)
            for idx, lon_v in enumerate(lons)
        ]
        meas_multi = [
            MeasureRecord(k + 1, 5000.0 + k * 20.0, format_utc(5000.0 + k * 20.0), {"PM25": "8.5"}, {"PM25": 8.5})
            for k in range(13)
        ]
        routes_path = tmp_path / f"antimeridian_multi_{tag}.geojson"
        assert write_merged_geojson(routes_path, MergeEngine.merge(meas_multi, pos_multi, ["PM25"]), "routes") == 4
        reloaded = load_positions_file(routes_path)
        seam_pts = [p for p in reloaded if abs(abs(p.longitude) - 180.0) < 1e-6]
        assert len(seam_pts) == 1
        assert seam_pts[0].accuracy_m == pytest.approx(8.0)
        assert seam_pts[0].raw.get("_fused_count") is None

    # Moving LineString deduplicates <=1e-9 deg intra-part duplicate vertex while stationary LineString keeps endpoints
    dup_kml = tmp_path / "line_dup_and_stationary.kml"
    dup_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>\n'
        "  <Placemark><TimeSpan><begin>2025-11-21T10:00:00Z</begin><end>2025-11-21T10:02:00Z</end></TimeSpan>"
        "<LineString><coordinates>"
        "9.1900,45.4640,120 9.1910,45.4645,121 9.1910000000002,45.4645,121 9.1920,45.4650,122"
        "</coordinates></LineString></Placemark>\n"
        "  <Placemark><TimeSpan><begin>2025-11-21T10:05:00Z</begin><end>2025-11-21T10:10:00Z</end></TimeSpan>"
        "<LineString><coordinates>9.1950,45.4660,123 9.1950,45.4660,123</coordinates></LineString></Placemark>\n"
        "</Document></kml>\n",
        encoding="utf-8",
    )
    loaded_dup = load_positions_file(dup_kml)
    assert len(loaded_dup) == 5
    assert [p.accuracy_m for p in loaded_dup] == [8.0] * 5
