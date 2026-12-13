# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M2 Unit & Integration Tests: 6-Layer Trajectory Hierarchy, GPKG Styles, Surfaces & Symbology (F2, F10, F12)."""

from __future__ import annotations

import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import zipfile

import numpy as np
import pytest
from qgis.core import (
    Qgs25DRenderer,
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsFeatureRequest,
    QgsGraduatedSymbolRenderer,
    QgsLayoutItemLabel,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsProject,
    QgsRenderContext,
    QgsSingleSymbolRenderer,
    QgsStyle,
    QgsVectorLayer,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QSize, QVariant

from environmental_data_interpolator.cartography import (
    PrintLayoutComposer,
    SUPPORTED_CLASSIFICATIONS,
    SUPPORTED_COLOR_RAMPS,
    apply_publication_symbology,
    build_trajectory_layers,
    export_all_field_maps_zip,
    export_publication_map,
    pick_default_target_field,
    resolve_color_ramp,
    resolve_who_aqi_bands,
)
from environmental_data_interpolator.cartography.layers import (
    _pick_default_target_field,
    is_layer_alive_project,
)
from environmental_data_interpolator.cartography.symbology import (
    _build_sql_color_case_expr,
    _format_graduated_breaks,
    _prop_enum,
)
from environmental_data_interpolator.core import (
    EngineOptions,
    LonLat,
    MergeDiagnostics,
    MergeEngine,
    MergedRecord,
    MergeResult,
    PositionRecord,
    TrajectorySegment,
    load_measures_csv,
    load_positions_file,
)
from environmental_data_interpolator.core.io_handlers import (
    build_field_order,
    infer_field_types,
)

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


def _make_synthetic_merge_result(
    extra_cols: list[str] | None = None,
    include_float_after_100_ints: bool = False,
    antimeridian: bool = False,
    stationary_only: bool = False,
) -> MergeResult:
    measure_cols = ["pm 2.5 (ug/m3)", "pm 2.5 (Plume AQI)", "NO2 (ppb)", *(extra_cols or [])]
    n_rows = 130 if include_float_after_100_ints else 12
    records: list[MergedRecord] = []
    clean_positions: list[PositionRecord] = []
    segments: list[TrajectorySegment] = []

    base_ts = 1_771_500_000.0
    for idx in range(n_rows):
        ts = base_ts + idx * 10.0
        dt_utc = f"2026-02-19 12:{(idx // 6) % 60:02d}:{(idx * 10) % 60:02d}"
        if stationary_only:
            lat = 45.0625
            lon = 7.6600
            regime = "dwell_hold"
            loc_method = "dwell_cluster"
            mode = "stationary"
        elif antimeridian:
            lat = -16.80 + 0.002 * idx
            lon = 179.992 + 0.003 * idx
            if lon > 180.0:
                lon -= 360.0
            regime = "exact_match" if idx % 3 == 0 else "transit_interpolated"
            loc_method = "exact_match" if idx % 3 == 0 else "turn_damped_pchip"
            mode = "walking"
        else:
            lat = 45.0620 + 0.0005 * (idx % 20)
            lon = 7.6580 + 0.0007 * (idx % 20)
            if idx % 4 == 0:
                regime = "exact_match"
                loc_method = "exact_match"
            elif idx == n_rows - 1:
                regime = "boundary_hold"
                loc_method = "boundary_anchor_hold"
            else:
                regime = "transit_interpolated"
                loc_method = "turn_damped_pchip"
            mode = "walking" if idx % 2 == 0 else "cycling"

        pm_val = float(10 + (idx % 25))
        if include_float_after_100_ints and idx == 125:
            pm_val = 14.75
        pm_str = f"{int(pm_val)}" if (include_float_after_100_ints and idx < 125) else f"{pm_val}"

        aqi_val = float(15 + (idx * 7) % 180)
        no2_val = 0.0 if idx == 0 else float((idx * 4) % 90)

        vals: dict[str, str] = {
            "pm 2.5 (ug/m3)": pm_str,
            "pm 2.5 (Plume AQI)": f"{aqi_val:.1f}",
            "NO2 (ppb)": f"{no2_val:.2f}",
        }
        nums: dict[str, float | None] = {
            "pm 2.5 (ug/m3)": pm_val,
            "pm 2.5 (Plume AQI)": aqi_val,
            "NO2 (ppb)": no2_val,
        }
        if extra_cols and "fid" in extra_cols:
            vals["fid"] = f"sensor_fid_{idx}"
            nums["fid"] = None

        records.append(
            MergedRecord(
                source_row=idx + 1,
                timestamp=ts,
                datetime_utc=dt_utc,
                latitude=lat,
                longitude=lon,
                values=vals,
                numeric_values=nums,
                regime=regime,
                location_method=loc_method,
                movement_mode=mode,
                confidence_score=max(10, 95 - (idx % 40)),
                uncertainty_radius_95_m=18.0 + 3.0 * (idx % 5),
                sigma_along_m=10.0 + 2.0 * (idx % 4),
                sigma_cross_m=6.0 + 1.0 * (idx % 3),
                azimuth_deg=(45.0 + 15.0 * idx) % 360.0,
                speed_mps=0.0 if stationary_only else 1.6,
                gap_seconds=10.0,
                anchor_distance_m=4.0,
                session_id=1,
                dwell_cluster_id=1 if stationary_only else None,
            )
        )
        if idx % 3 == 0:
            clean_positions.append(
                PositionRecord(
                    source_row=idx + 1,
                    timestamp=ts,
                    datetime_utc=dt_utc,
                    latitude=lat,
                    longitude=lon,
                    accuracy_m=6.5,
                    speed_mps=0.0 if stationary_only else 1.6,
                )
            )

    if not stationary_only and len(records) >= 2:
        for s_idx in range(min(8, len(records) - 1)):
            r0 = records[s_idx]
            r1 = records[s_idx + 1]
            assert r0.longitude is not None and r0.latitude is not None
            assert r1.longitude is not None and r1.latitude is not None
            segments.append(
                TrajectorySegment(
                    segment_id=s_idx + 1,
                    session_id=1,
                    start_timestamp=r0.timestamp,
                    end_timestamp=r1.timestamp,
                    location_method="corridor_metro" if s_idx == 2 else "turn_damped_pchip",
                    movement_mode=r0.movement_mode,
                    length_m=68.0,
                    duration_s=10.0,
                    mean_speed_mps=6.8,
                    mean_confidence=85.0,
                    mean_uncertainty_m=22.0,
                    coordinates=[LonLat(r0.longitude, r0.latitude), LonLat(r1.longitude, r1.latitude)],
                    pollutant_means={
                        "pm 2.5 (ug/m3)": float(r0.numeric_values["pm 2.5 (ug/m3)"] or 12.0),
                        "pm 2.5 (Plume AQI)": float(r0.numeric_values["pm 2.5 (Plume AQI)"] or 30.0),
                        "NO2 (ppb)": float(r0.numeric_values["NO2 (ppb)"] or 15.0),
                    },
                    pollutant_maxima={
                        "pm 2.5 (ug/m3)": float(r1.numeric_values["pm 2.5 (ug/m3)"] or 15.0),
                        "pm 2.5 (Plume AQI)": float(r1.numeric_values["pm 2.5 (Plume AQI)"] or 40.0),
                        "NO2 (ppb)": float(r1.numeric_values["NO2 (ppb)"] or 20.0),
                    },
                )
            )

    field_order = build_field_order(measure_cols)
    field_types, numeric_fields = infer_field_types(records, field_order)
    diag = MergeDiagnostics(
        total_measures_raw=n_rows,
        total_measures_dedup=n_rows,
        clean_positions_used=len(clean_positions),
        resolved_count=n_rows,
        interpolated_count=max(0, n_rows - len(clean_positions)),
        detected_projected_epsg=32632,
    )
    return MergeResult(
        records=records,
        segments=segments,
        clean_positions=clean_positions,
        flagged_outliers=[],
        field_order=field_order,
        numeric_fields=numeric_fields,
        field_types=field_types,
        diagnostics=diag,
    )


def test_full_column_float_fidelity_fid_collision_and_gpkg_style_persistence(tmp_path: Path) -> None:
    res = _make_synthetic_merge_result(
        extra_cols=["fid"],
        include_float_after_100_ints=True,
    )
    assert res.field_types["pm 2.5 (ug/m3)"] == "double"
    assert res.field_types["fid"] == "string"

    gpkg_file = tmp_path / "turin_persisted.gpkg"
    proj = QgsProject()
    try:
        bundle = build_trajectory_layers(
            result=res,
            project=proj,
            gpkg_path=gpkg_file,
            kml_path=SAMPLE_DIR / "user_positions.kml",
            surface_mode="extruded_25d",
            target_field="pm 2.5 (ug/m3)",
            cell_size_m=35.0,
        )
        assert len(bundle.all_layers()) == 6
        assert bundle.points_layer is not None
        assert bundle.kml_layer is not None
        assert bundle.kml_layer.featureCount() == 1666

        # Verify row 126 (idx 125) preserved 14.75 float without integer truncation AND user 'fid' string
        pm_idx = bundle.points_layer.fields().indexFromName("pm 2.5 (ug/m3)")
        user_fid_idx = bundle.points_layer.fields().indexFromName("fid")
        assert bundle.points_layer.fields().at(pm_idx).type() == QVariant.Double
        req = QgsFeatureRequest().setFilterExpression('"source_row" = 126')
        row_126 = next(bundle.points_layer.getFeatures(req))
        assert float(row_126.attribute(pm_idx)) == pytest.approx(14.75)
        assert row_126.attribute(user_fid_idx) == "sensor_fid_125"

        # Update symbology to WHO bands on PM2.5 and verify GPKG style overwrites cleanly
        apply_publication_symbology(
            bundle=bundle,
            result=res,
            field_name="pm 2.5 (ug/m3)",
            ramp_name="Inferno",
            classification="Quantile",
            classes=6,
            use_who_bands=True,
        )

        # Re-run build_trajectory_layers over the SAME project and SAME gpkg_file (idempotency & lock safety)
        bundle_rerun = build_trajectory_layers(
            result=res,
            project=proj,
            gpkg_path=gpkg_file,
            kml_path=SAMPLE_DIR / "user_positions.kml",
            surface_mode="extruded_25d",
            target_field="NO2 (ppb)",
            cell_size_m=35.0,
        )
        assert len(bundle_rerun.all_layers()) == 6
        assert len(proj.layerTreeRoot().findGroups()) == 1

        # Move/rename the .gpkg to another directory and verify fresh QgsProject auto-restores styles!
        moved_dir = tmp_path / "relocated_archive"
        moved_dir.mkdir()
        moved_gpkg = moved_dir / "relocated_bundle.gpkg"
        proj.clear()
        shutil.copy2(gpkg_file, moved_gpkg)

        with sqlite3.connect(moved_gpkg) as conn:
            rows = conn.execute(
                "SELECT f_table_name, useAsDefault FROM layer_styles WHERE useAsDefault = 1"
            ).fetchall()
            styled_tables = {r[0] for r in rows}
            assert {
                "raw_gps",
                "sensor_measurements",
                "trajectory_segments",
                "uncertainty_ellipses",
                "urban_exposure_surface",
                "reference_kml_trajectory",
            }.issubset(styled_tables)

        reopened_pts = QgsVectorLayer(
            f"{moved_gpkg}|layername=sensor_measurements",
            "Reloaded Points",
            "ogr",
        )
        assert reopened_pts.isValid()
        assert isinstance(reopened_pts.renderer(), QgsGraduatedSymbolRenderer)
        assert len(reopened_pts.renderer().ranges()) >= 2

        reopened_surf = QgsVectorLayer(
            f"{moved_gpkg}|layername=urban_exposure_surface",
            "Reloaded 2.5D",
            "ogr",
        )
        assert reopened_surf.isValid()
        assert isinstance(reopened_surf.renderer(), Qgs25DRenderer)
        scope = QgsExpressionContextUtils.layerScope(reopened_surf)
        assert scope.hasVariable("qgis_25d_height")
        assert "111320" in str(scope.variable("qgis_25d_height")) or "8.983" in str(
            scope.variable("qgis_25d_height")
        )
    finally:
        proj.clear()


def test_surface_modes_zero_25d_intersections_stationary_and_antimeridian() -> None:
    # 1. Stationary + adjacent dwell clusters in extruded_25d -> 0 pairwise polygon intersections!
    res_stat = _make_synthetic_merge_result(stationary_only=True)
    # Add a second adjacent dwell cluster 45m away
    for idx in range(5):
        res_stat.records.append(
            MergedRecord(
                source_row=200 + idx,
                timestamp=1_771_505_000.0 + idx * 10.0,
                datetime_utc="2026-02-19 14:00:00",
                latitude=45.0629,
                longitude=7.6606,
                values={"pm 2.5 (ug/m3)": "38.5", "pm 2.5 (Plume AQI)": "85.0", "NO2 (ppb)": "44.0"},
                numeric_values={"pm 2.5 (ug/m3)": 38.5, "pm 2.5 (Plume AQI)": 85.0, "NO2 (ppb)": 44.0},
                regime="dwell_hold",
                location_method="dwell_cluster",
                movement_mode="stationary",
                confidence_score=92,
                uncertainty_radius_95_m=14.0,
                sigma_along_m=7.0,
                sigma_cross_m=7.0,
                azimuth_deg=0.0,
                speed_mps=0.0,
                gap_seconds=10.0,
                anchor_distance_m=2.0,
                session_id=1,
                dwell_cluster_id=2,
            )
        )

    proj = QgsProject()
    try:
        b_25d = build_trajectory_layers(res_stat, proj, surface_mode="extruded_25d", cell_size_m=30.0)
        assert b_25d.surface_layer is not None
        geoms = [f.geometry() for f in b_25d.surface_layer.getFeatures()]
        assert len(geoms) == 2
        for i in range(len(geoms)):
            assert geoms[i].isGeosValid()
            for j in range(i + 1, len(geoms)):
                assert not geoms[i].intersects(geoms[j])

        # Render 2.5D layer in EPSG:4326 offscreen and verify shaded colored column pixels exist
        ms = QgsMapSettings()
        ms.setLayers([b_25d.surface_layer])
        ms.setDestinationCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        ext = b_25d.surface_layer.extent()
        ext.scale(1.8)
        ms.setExtent(ext)
        ms.setOutputSize(QSize(160, 160))
        job = QgsMapRendererSequentialJob(ms)
        job.start()
        job.waitForFinished()
        img = job.renderedImage()
        assert not img.isNull()
        non_bg_pixels = 0
        for px in range(0, 160, 4):
            for py in range(0, 160, 4):
                if img.pixelColor(px, py).alpha() > 0:
                    non_bg_pixels += 1
        assert non_bg_pixels >= 10

        # 2. Stationary-only corridor_ribbon still emits circular dwell buffers (>0 features!)
        b_rib = build_trajectory_layers(res_stat, proj, surface_mode="corridor_ribbon", cell_size_m=30.0)
        assert b_rib.surface_layer is not None and b_rib.surface_layer.featureCount() >= 2

        # 3. surface_mode='none' produces surface_layer=None
        b_none = build_trajectory_layers(res_stat, proj, surface_mode="none")
        assert b_none.surface_layer is None

        # 4. Antimeridian (+179.99 -> -179.98) hex_grid, routes, and ellipses stay within [-180, 180]
        res_anti = _make_synthetic_merge_result(antimeridian=True)
        b_anti = build_trajectory_layers(res_anti, proj, surface_mode="hex_grid", cell_size_m=50.0)
        for lyr in b_anti.all_layers():
            assert lyr.featureCount() > 0
            for feat in lyr.getFeatures():
                g = feat.geometry()
                assert g.isGeosValid()
                bb = g.boundingBox()
                assert -180.0 - 1e-6 <= bb.xMinimum() <= bb.xMaximum() <= 180.0 + 1e-6

        # 5. All-unresolved MergeResult (0 resolved records) creates valid 0-feature layers cleanly
        empty_res = MergeResult(
            records=[],
            segments=[],
            clean_positions=[],
            flagged_outliers=[],
            field_order=build_field_order(["pm 2.5 (ug/m3)"]),
            numeric_fields=["pm 2.5 (ug/m3)"],
            field_types={"pm 2.5 (ug/m3)": "double"},
            diagnostics=MergeDiagnostics(),
        )
        b_empty = build_trajectory_layers(empty_res, proj, surface_mode="hex_grid")
        assert b_empty.points_layer is not None and b_empty.points_layer.featureCount() == 0
        assert b_empty.surface_layer is not None and b_empty.surface_layer.featureCount() == 0
    finally:
        proj.clear()


def test_ogr_multi_sublayer_gpx_kml_kmz_and_gx_track_reference_layers(tmp_path: Path) -> None:
    res = _make_synthetic_merge_result()

    # 1. GPX with 0 waypoints and 1 <trk><trkseg> track (default sublayer 0 is empty waypoints!)
    gpx_file = tmp_path / "ref_track.gpx"
    gpx_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="EDI-Test" xmlns="http://www.topografix.com/GPX/1/1">\n'
        "  <trk><name>Morning Bike</name><trkseg>\n"
        '    <trkpt lat="45.0620" lon="7.6580"><ele>240</ele><time>2026-02-19T12:00:00Z</time></trkpt>\n'
        '    <trkpt lat="45.0645" lon="7.6620"><ele>242</ele><time>2026-02-19T12:02:00Z</time></trkpt>\n'
        "  </trkseg></trk>\n"
        "</gpx>\n",
        encoding="utf-8",
    )

    # 2. Multi-folder KML (<Folder>Leg1</Folder> + <Folder>Leg2</Folder>)
    multi_kml = tmp_path / "multi_folders.kml"
    multi_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>\n'
        "  <Folder><name>Leg1</name><Placemark><name>A</name>"
        "<LineString><coordinates>7.658,45.062,0 7.660,45.063,0</coordinates></LineString>"
        "</Placemark></Folder>\n"
        "  <Folder><name>Leg2</name><Placemark><name>B</name>"
        "<LineString><coordinates>7.660,45.063,0 7.663,45.065,0</coordinates></LineString>"
        "</Placemark></Folder>\n"
        "</Document></kml>\n",
        encoding="utf-8",
    )

    # 3. Safe KMZ archive + unsafe path-traversal KMZ archive
    kmz_file = tmp_path / "track.kmz"
    with zipfile.ZipFile(kmz_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", multi_kml.read_text(encoding="utf-8"))

    evil_kmz = tmp_path / "evil.kmz"
    with zipfile.ZipFile(evil_kmz, "w") as zf:
        zf.writestr("../escape.kml", "<kml></kml>")

    proj = QgsProject()
    try:
        b_gpx = build_trajectory_layers(res, proj, kml_path=gpx_file, surface_mode="none")
        assert b_gpx.kml_layer is not None and b_gpx.kml_layer.featureCount() == 1

        b_mkml = build_trajectory_layers(res, proj, kml_path=multi_kml, surface_mode="none")
        assert b_mkml.kml_layer is not None and b_mkml.kml_layer.featureCount() == 2

        b_kmz = build_trajectory_layers(res, proj, kml_path=kmz_file, surface_mode="none")
        assert b_kmz.kml_layer is not None and b_kmz.kml_layer.featureCount() == 2

        with pytest.raises(ValueError, match="Unsafe path"):
            build_trajectory_layers(res, proj, kml_path=evil_kmz, surface_mode="none")

        with pytest.raises(FileNotFoundError):
            build_trajectory_layers(res, proj, kml_path=tmp_path / "missing.kml", surface_mode="none")
    finally:
        proj.clear()


def test_ramps_who_aqi_bands_classifiers_categorized_and_locked_route_arrows() -> None:
    # 1. Verify all ramps resolve genuinely from QgsStyle without mutating singleton
    orig_spectral = QgsStyle.defaultStyle().colorRamp("Spectral").color(0.0).name()
    for rname in SUPPORTED_COLOR_RAMPS:
        ramp = resolve_color_ramp(rname)
        assert ramp is not None
        assert ramp.color(0.0).isValid() and ramp.color(1.0).isValid()
    rev_spec = resolve_color_ramp("Spectral (Reversed)")
    assert rev_spec.color(0.0).name() == QgsStyle.defaultStyle().colorRamp("Spectral").color(1.0).name()
    assert QgsStyle.defaultStyle().colorRamp("Spectral").color(0.0).name() == orig_spectral

    # 2. Verify WHO 2021 vs Plume AQI disambiguation ("pm 2.5 (Plume AQI)" vs "pm 2.5 (ug/m3)")
    aqi_bands = resolve_who_aqi_bands("pm 2.5 (Plume AQI)", [5.0, 45.0, 120.0])
    pm25_bands = resolve_who_aqi_bands("pm 2.5 (ug/m3)", [3.0, 12.0, 40.0])
    no2_ppb_bands = resolve_who_aqi_bands("NO2 (ppb)", [0.0, 18.0, 60.0])
    co_ppm_bands = resolve_who_aqi_bands("CO (ppm)", [0.4, 4.2])
    voc_bands = resolve_who_aqi_bands("VOC (ppb)", [40.0, 300.0])
    conf_bands = resolve_who_aqi_bands("confidence_score", [25.0, 90.0])

    assert aqi_bands[0][1] == pytest.approx(20.0) and "AQI" in aqi_bands[0][3] or "Good" in aqi_bands[0][3]
    assert pm25_bands[0][1] == pytest.approx(5.0) and "WHO" in pm25_bands[0][3]
    assert no2_ppb_bands[0][1] == pytest.approx(5.3)
    assert co_ppm_bands[0][1] == pytest.approx(1.0)
    assert voc_bands[0][1] == pytest.approx(65.0)
    assert len(conf_bands) == 5

    res = _make_synthetic_merge_result()
    proj = QgsProject()
    try:
        bundle = build_trajectory_layers(res, proj, surface_mode="hex_grid")
        assert bundle.points_layer is not None and bundle.routes_layer is not None

        # 3. Test every native C++ classifier including Logarithmic on values containing 0.0!
        for clf in SUPPORTED_CLASSIFICATIONS:
            apply_publication_symbology(
                bundle=bundle,
                result=res,
                field_name="NO2 (ppb)",
                ramp_name="Viridis",
                classification=clf,
                classes=5,
                use_who_bands=False,
            )
            pts_rend = bundle.points_layer.renderer()
            assert isinstance(pts_rend, QgsGraduatedSymbolRenderer)
            ranges = pts_rend.ranges()
            assert len(ranges) >= 2
            for rng in ranges:
                assert math.isfinite(rng.lowerValue()) and math.isfinite(rng.upperValue())
                assert rng.symbol().opacity() == pytest.approx(0.92, abs=1e-2)

            # Verify 100% of finite features match a graduated range (zero dropped 0.0 features!)
            ctx = QgsRenderContext()
            pts_rend.startRender(ctx, bundle.points_layer.fields())
            matched = sum(
                1 for f in bundle.points_layer.getFeatures() if pts_rend.symbolForFeature(f, ctx) is not None
            )
            pts_rend.stopRender(ctx)
            assert matched == bundle.points_layer.featureCount()

        # 4. Verify locked casing (#0f172a) & directional arrow marker line on routes_layer
        rts_rend = bundle.routes_layer.renderer()
        assert isinstance(rts_rend, QgsGraduatedSymbolRenderer)
        rts_ranges = rts_rend.ranges()
        top_rng = rts_ranges[-1]
        top_sym = top_rng.symbol()
        assert top_sym.symbolLayerCount() == 3
        assert top_sym.symbolLayer(0).color().name().lower() == "#0f172a"
        assert top_sym.symbolLayer(1).color().name().lower() != "#0f172a"

        # 5. Verify Categorized renderer on categorical columns
        for cat_col in ("regime", "location_method", "movement_mode"):
            apply_publication_symbology(bundle, res, field_name=cat_col)
            assert isinstance(bundle.points_layer.renderer(), QgsCategorizedSymbolRenderer)
            assert len(bundle.points_layer.renderer().categories()) >= 1
    finally:
        proj.clear()


def test_real_turin_sample_6_layer_cartography_integration() -> None:
    measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
    positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
    result = MergeEngine.merge(measures, positions, fields, options=EngineOptions())

    proj = QgsProject()
    try:
        bundle = build_trajectory_layers(
            result=result,
            project=proj,
            kml_path=SAMPLE_DIR / "user_positions.kml",
            surface_mode="hex_grid",
            target_field="pm 2.5 (ug/m3)",
            cell_size_m=45.0,
        )
        assert len(bundle.all_layers()) == 6
        assert bundle.points_layer.featureCount() == result.diagnostics.resolved_count
        assert bundle.anchors_layer.featureCount() == len(result.clean_positions) + len(result.flagged_outliers)
        assert bundle.routes_layer.featureCount() >= len(result.segments)
        assert bundle.uncertainty_layer.featureCount() > 0
        assert bundle.surface_layer.featureCount() > 0
        assert bundle.kml_layer.featureCount() == 1666
    finally:
        proj.clear()


def test_gpkg_stale_handle_zero_record_and_subprocess_zero_sqlite_stderr(tmp_path: Path) -> None:
    # 1. 0-record MergeResult in GeoPackage mode MUST report featureCount() == 0 (never -1!)
    empty_res = MergeResult([], [], [], [], [], [], {}, MergeDiagnostics())
    proj0 = QgsProject()
    try:
        b_zero = build_trajectory_layers(empty_res, proj0, gpkg_path=tmp_path / "zero_rec.gpkg")
        assert b_zero.points_layer is not None
        assert b_zero.points_layer.featureCount() == 0
        assert len(list(b_zero.points_layer.getFeatures())) == 0
    finally:
        proj0.clear()

    # 2. Populated MergeResult in GeoPackage mode -> immediate getFeatures(), re-symbology with
    #    use_who_bands=False, and relocated trajectory_segments renderer preservation
    res = _make_synthetic_merge_result()
    proj1 = QgsProject()
    try:
        gpkg_main = tmp_path / "populated.gpkg"
        b_pop = build_trajectory_layers(
            res,
            proj1,
            gpkg_path=gpkg_main,
            surface_mode="columns_25d",
            target_field="pm 2.5 (ug/m3)",
        )
        assert b_pop.points_layer is not None
        assert len(list(b_pop.points_layer.getFeatures())) == len(res.records)

        apply_publication_symbology(
            b_pop,
            res,
            field_name="NO2 (ppb)",
            ramp_name="Inferno (Reversed)",
            classification="Quantile",
            classes=5,
            use_who_bands=False,
        )
        pts_ranges = [(r.lowerValue(), r.upperValue(), r.label()) for r in b_pop.points_layer.renderer().ranges()]
        assert len(pts_ranges) >= 3
        assert all(lbl != "No valid data" for _, _, lbl in pts_ranges)

        proj1.clear()
        reloc_gpkg = tmp_path / "moved_copy.gpkg"
        shutil.copy2(gpkg_main, reloc_gpkg)
        reopened_rts = QgsVectorLayer(f"{reloc_gpkg}|layername=trajectory_segments", "rts", "ogr")
        assert reopened_rts.isValid()
        assert isinstance(reopened_rts.renderer(), QgsGraduatedSymbolRenderer)
        assert len(reopened_rts.renderer().ranges()) >= 2
    finally:
        proj1.clear()

    # 3. C-level file-descriptor stderr verification via subprocess across 0-record & populated GPKG + map export
    probe_code = (
        "from pathlib import Path\n"
        "from qgis.core import QgsApplication, QgsCoordinateReferenceSystem, QgsProject\n"
        "from environmental_data_interpolator.cartography import (\n"
        "    BasemapManager, apply_publication_symbology, build_trajectory_layers,\n"
        "    export_all_field_maps_zip, export_publication_map,\n"
        ")\n"
        "from environmental_data_interpolator.core import (\n"
        "    EngineOptions, MergeDiagnostics, MergeEngine, MergeResult,\n"
        "    load_measures_csv, load_positions_file,\n"
        ")\n"
        "app = QgsApplication([], False)\n"
        "app.initQgis()\n"
        f"out = Path({str(tmp_path)!r}) / 'subproc'\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "p0 = QgsProject()\n"
        "er = MergeResult([], [], [], [], [], [], {}, MergeDiagnostics())\n"
        "b0 = build_trajectory_layers(er, p0, gpkg_path=out / 'e.gpkg')\n"
        "assert b0.points_layer.featureCount() == 0\n"
        "p0.clear()\n"
        f"smp = Path({str(SAMPLE_DIR)!r})\n"
        "m, flds, _ = load_measures_csv(smp / 'user_measures_20260219_20260226_1.csv')\n"
        "pos = load_positions_file(smp / 'user_positions_20260219_20260226_1.csv')\n"
        "res = MergeEngine.merge(m[:160], pos[:50], flds, options=EngineOptions())\n"
        "p1 = QgsProject()\n"
        "p1.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))\n"
        "BasemapManager.add_or_activate_basemap(p1, 'Offline Clean Graticule')\n"
        "b1 = build_trajectory_layers(res, p1, gpkg_path=out / 'f.gpkg', surface_mode='hex_grid')\n"
        "apply_publication_symbology(b1, res, field_name='pm 10 (ug/m3)', classes=6, use_who_bands=False)\n"
        "export_publication_map(p1, b1, res, out / 'm.png', fmt='png', dpi=120)\n"
        "export_all_field_maps_zip(p1, b1, res, out / 'z.zip', fmt='svg', use_who_bands=False, dpi=120)\n"
        "p1.clear()\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SAMPLE_DIR.parent.parent)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QGIS_PREFIX_PATH"] = "/usr"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "sqlite3_step" not in proc.stderr
    assert "unable to open database file" not in proc.stderr
    assert "ERROR 1:" not in proc.stderr


def test_case_insensitive_sqlite_column_collisions_geom_guard_and_summary_protection(tmp_path: Path) -> None:
    cols = ["PM2.5", "Value", "VALUE", "Mean_Value", "Segment_Id", "Cell_Id", "Temp", "temp", "geom", "edi_geom"]
    rec = MergedRecord(
        source_row=1,
        timestamp=1_771_500_000.0,
        datetime_utc="2026-02-19 12:00:00",
        latitude=45.0703,
        longitude=7.6869,
        values={
            "PM2.5": "28.5",
            "Value": "999.0",
            "VALUE": "888.0",
            "Mean_Value": "777.0",
            "Segment_Id": "55",
            "Cell_Id": "44",
            "Temp": "21.0",
            "temp": "22.0",
            "geom": "user_wkt_payload",
            "edi_geom": "secondary_geom_attr",
        },
        numeric_values={
            "PM2.5": 28.5,
            "Value": 999.0,
            "VALUE": 888.0,
            "Mean_Value": 777.0,
            "Segment_Id": 55.0,
            "Cell_Id": 44.0,
            "Temp": 21.0,
            "temp": 22.0,
        },
        regime="exact_match",
        location_method="exact_match",
        movement_mode="walking",
        confidence_score=91,
        uncertainty_radius_95_m=12.0,
        sigma_along_m=6.0,
        sigma_cross_m=4.0,
        azimuth_deg=35.0,
        speed_mps=1.4,
        gap_seconds=5.0,
        anchor_distance_m=1.0,
        session_id=1,
        dwell_cluster_id=None,
    )
    seg = TrajectorySegment(
        segment_id=1,
        session_id=1,
        start_timestamp=1_771_500_000.0,
        end_timestamp=1_771_500_010.0,
        location_method="turn_damped_pchip",
        movement_mode="walking",
        length_m=65.0,
        duration_s=10.0,
        mean_speed_mps=6.5,
        mean_confidence=91.0,
        mean_uncertainty_m=12.0,
        coordinates=[LonLat(7.6869, 45.0703), LonLat(7.6878, 45.0710)],
        pollutant_means={"PM2.5": 28.5, "Value": 999.0, "Segment_Id": 55.0},
        pollutant_maxima={"PM2.5": 28.5, "Value": 999.0, "Segment_Id": 55.0},
    )
    num_fields = ["PM2.5", "Value", "VALUE", "Mean_Value", "Segment_Id", "Cell_Id", "Temp", "temp"]
    ftypes = {c: ("string" if "geom" in c else "double") for c in cols}
    res = MergeResult(
        records=[rec],
        segments=[seg],
        clean_positions=[],
        flagged_outliers=[],
        field_order=build_field_order(cols),
        numeric_fields=num_fields,
        field_types=ftypes,
        diagnostics=MergeDiagnostics(resolved_count=1),
    )

    proj = QgsProject()
    try:
        # 1. target_field='PM2.5' -> sensor column 'Value'=999.0 MUST NOT clobber summary['mean_value']!
        b_pm = build_trajectory_layers(
            res,
            proj,
            gpkg_path=tmp_path / "collide_pm.gpkg",
            surface_mode="hex_grid",
            target_field="PM2.5",
        )
        surf_f = next(b_pm.surface_layer.getFeatures())
        assert float(surf_f.attribute("mean_value")) == pytest.approx(28.5)
        assert float(surf_f.attribute("value")) == pytest.approx(28.5)

        pts_f = next(b_pm.points_layer.getFeatures())
        assert pts_f.attribute("geom") == "user_wkt_payload"
        assert pts_f.attribute("edi_geom") == "secondary_geom_attr"
        assert not pts_f.geometry().isNull()

        rt_f = next(b_pm.routes_layer.getFeatures())
        assert int(rt_f.attribute("segment_id")) == 1

        # 2. target_field='Value' & corridor_ribbon in GPKG mode also succeed without duplicate column errors
        b_val = build_trajectory_layers(
            res,
            proj,
            gpkg_path=tmp_path / "collide_val.gpkg",
            surface_mode="corridor_ribbon",
            target_field="Value",
        )
        surf_v = next(b_val.surface_layer.getFeatures())
        assert float(surf_v.attribute("mean_value")) == pytest.approx(999.0)
    finally:
        proj.clear()


def test_columns_25d_aliases_and_pure_vector_25d_shadow_disabled() -> None:
    res = _make_synthetic_merge_result()
    proj = QgsProject()
    try:
        for alias in ("columns_25d", "column_25d", "hex_25d", "dwell_25d"):
            bundle = build_trajectory_layers(
                res,
                proj,
                surface_mode=alias,
                target_field="pm 2.5 (ug/m3)",
                cell_size_m=35.0,
            )
            assert bundle.surface_mode == "extruded_25d"
            assert bundle.surface_layer is not None
            rend = bundle.surface_layer.renderer()
            assert isinstance(rend, Qgs25DRenderer)
            assert rend.shadowEnabled() is False

            # Also verify _is_extruded_25d_mode recognizes the raw alias on bundle.surface_mode
            bundle.surface_mode = alias
            apply_publication_symbology(bundle, res, field_name="NO2 (ppb)", ramp_name="Plasma")
            rend2 = bundle.surface_layer.renderer()
            assert isinstance(rend2, Qgs25DRenderer)
            assert rend2.shadowEnabled() is False
    finally:
        proj.clear()


def test_empty_and_malformed_reference_kml_gpx_resilience(tmp_path: Path) -> None:
    res = _make_synthetic_merge_result()

    empty_kml = tmp_path / "empty_doc.kml"
    empty_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document></Document></kml>',
        encoding="utf-8",
    )

    malformed_kml = tmp_path / "malformed.kml"
    malformed_kml.write_text("<kml><Document><Placemark><unclosed", encoding="utf-8")

    empty_gpx = tmp_path / "empty.gpx"
    empty_gpx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"></gpx>',
        encoding="utf-8",
    )

    malformed_gpx = tmp_path / "broken.gpx"
    malformed_gpx.write_text("<gpx><trk><trkseg><unclosed", encoding="utf-8")

    empty_kmz = tmp_path / "empty_doc.kmz"
    with zipfile.ZipFile(empty_kmz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", empty_kml.read_text(encoding="utf-8"))

    evil_kmz = tmp_path / "evil_slip.kmz"
    with zipfile.ZipFile(evil_kmz, "w") as zf:
        zf.writestr("../../outside.kml", "<kml></kml>")

    proj = QgsProject()
    try:
        for ref_file in (empty_kml, malformed_kml, empty_gpx, malformed_gpx, empty_kmz):
            b = build_trajectory_layers(res, proj, kml_path=ref_file, surface_mode="none")
            assert b.kml_layer is not None
            assert b.kml_layer.isValid()
            assert b.kml_layer.featureCount() == 0

        with pytest.raises(FileNotFoundError):
            build_trajectory_layers(res, proj, kml_path=tmp_path / "does_not_exist.kml", surface_mode="none")

        with pytest.raises(ValueError, match="Unsafe path"):
            build_trajectory_layers(res, proj, kml_path=evil_kmz, surface_mode="none")
    finally:
        proj.clear()


def test_zero_inflated_graduated_break_dedup_and_surface_above_uncertainty_stacking() -> None:
    measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
    positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
    turin_res = MergeEngine.merge(measures, positions, fields, options=EngineOptions())

    proj = QgsProject()
    try:
        bundle = build_trajectory_layers(
            turin_res,
            proj,
            kml_path=SAMPLE_DIR / "user_positions.kml",
            surface_mode="hex_grid",
            target_field="NO2 (ppb)",
            cell_size_m=45.0,
        )
        apply_publication_symbology(
            bundle,
            turin_res,
            field_name="NO2 (ppb)",
            ramp_name="Inferno",
            classification="Quantile",
            classes=7,
            use_who_bands=False,
        )

        # 1. Verify zero duplicate '0 - 0' ranges and strictly positive bin widths covering [min_v, max_v]
        pts_rend = bundle.points_layer.renderer()
        assert isinstance(pts_rend, QgsGraduatedSymbolRenderer)
        ranges = list(pts_rend.ranges())
        assert len(ranges) >= 3
        labels = [r.label() for r in ranges]
        assert "0 - 0" not in labels
        assert len(labels) == len(set(labels))
        for rng in ranges:
            assert rng.upperValue() > rng.lowerValue()

        ctx = QgsRenderContext()
        pts_rend.startRender(ctx, bundle.points_layer.fields())
        matched = sum(
            1 for f in bundle.points_layer.getFeatures() if pts_rend.symbolForFeature(f, ctx) is not None
        )
        pts_rend.stopRender(ctx)
        assert matched > 0

        # 2. Verify surface_layer is stacked ABOVE uncertainty_layer in bundle.all_layers() & layerTreeRoot()
        ordered = bundle.all_layers()
        surf_idx = ordered.index(bundle.surface_layer)
        unc_idx = ordered.index(bundle.uncertainty_layer)
        assert surf_idx < unc_idx

        grp = proj.layerTreeRoot().findGroup(bundle.group_name)
        assert grp is not None
        tree_ids = grp.findLayerIds()
        assert tree_ids.index(bundle.surface_layer.id()) < tree_ids.index(bundle.uncertainty_layer.id())

        # 3. Verify uncertainty_layer fill alpha reduced to 18 with crisp dashed stroke
        unc_sym = bundle.uncertainty_layer.renderer().symbol()
        unc_fill = unc_sym.symbolLayer(0)
        assert unc_fill.color().alpha() == 18
    finally:
        proj.clear()


def test_turin_all_numeric_fields_monotonic_graduated_breaks_across_all_classifiers() -> None:
    measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
    positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
    turin_res = MergeEngine.merge(measures, positions, fields, options=EngineOptions())
    assert len(turin_res.numeric_fields) == 10

    classifiers = (
        "Quantile",
        "Natural Breaks",
        "Equal Interval",
        "Logarithmic",
        "Auto (Recommended)",
    )

    proj = QgsProject()
    try:
        bundle = build_trajectory_layers(
            turin_res,
            proj,
            surface_mode="hex_grid",
            target_field="VOC (ppb)",
            cell_size_m=45.0,
        )
        for field_name in turin_res.numeric_fields:
            for clf in classifiers:
                for n_cls in (5, 7, 10):
                    apply_publication_symbology(
                        bundle,
                        turin_res,
                        field_name=field_name,
                        ramp_name="Viridis",
                        classification=clf,
                        classes=n_cls,
                        use_who_bands=False,
                    )
                    for lyr_label, lyr in (
                        ("points", bundle.points_layer),
                        ("routes", bundle.routes_layer),
                        ("surface", bundle.surface_layer),
                    ):
                        assert lyr is not None
                        rend = lyr.renderer()
                        assert isinstance(rend, QgsGraduatedSymbolRenderer)
                        ranges = list(rend.ranges())
                        assert len(ranges) >= 1
                        labels = [r.label() for r in ranges]
                        assert len(labels) == len(set(labels)), (
                            f"Duplicate labels on {lyr_label}/{field_name}/{clf}/{n_cls}: {labels}"
                        )
                        if len(ranges) >= 2:
                            for idx, rng in enumerate(ranges):
                                lo = rng.lowerValue()
                                hi = rng.upperValue()
                                assert hi > lo, (
                                    f"Non-monotonic bin on {lyr_label}/{field_name}/{clf}/{n_cls}: "
                                    f"({lo}, {hi}, {rng.label()!r})"
                                )
                                if idx > 0:
                                    assert lo == pytest.approx(ranges[idx - 1].upperValue())

                            col_attr = rend.classAttribute()
                            fvals = [
                                float(f.attribute(col_attr))
                                for f in lyr.getFeatures()
                                if f.attribute(col_attr) is not None
                                and not isinstance(f.attribute(col_attr), QVariant)
                                and math.isfinite(float(f.attribute(col_attr)))
                            ]
                            assert fvals
                            max_fval = max(fvals)
                            assert ranges[-1].lowerValue() < max_fval <= ranges[-1].upperValue() + 1e-9

        # Also verify 2.5D extruded surface SQL CASE expression reaches top ELSE color on VOC & NO2
        bundle_25d = build_trajectory_layers(
            turin_res,
            proj,
            surface_mode="columns_25d",
            target_field="VOC (ppb)",
            cell_size_m=45.0,
        )
        ramp = resolve_color_ramp("Viridis")
        top_hex = ramp.color(1.0).name().lower()
        for fld in ("VOC (ppb)", "NO2 (ppb)"):
            for clf in ("Auto (Recommended)", "Logarithmic"):
                apply_publication_symbology(
                    bundle_25d,
                    turin_res,
                    field_name=fld,
                    ramp_name="Viridis",
                    classification=clf,
                    classes=7,
                    use_who_bands=False,
                )
                surf = bundle_25d.surface_layer
                assert surf is not None
                r25 = surf.renderer()
                assert isinstance(r25, Qgs25DRenderer)
                s0 = r25.symbols(QgsRenderContext())[0]
                expr_str = ""
                for idx in range(s0.symbolLayerCount()):
                    sl = s0.symbolLayer(idx)
                    geom_expr = sl.geometryExpression().lower() if hasattr(sl, "geometryExpression") else ""
                    sub = sl.subSymbol()
                    if sub is not None and sub.symbolLayerCount() > 0 and ("translate" in geom_expr or idx == 2):
                        leaf = sub.symbolLayer(0)
                        expr_str = (
                            leaf.dataDefinedProperties()
                            .property(_prop_enum("PropertyFillColor"))
                            .expressionString()
                        )
                        break
                assert expr_str
                expr = QgsExpression(expr_str)
                ctx = QgsExpressionContext()
                ctx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(surf))
                eval_colors = set()
                for feat in surf.getFeatures():
                    ctx.setFeature(feat)
                    eval_colors.add(str(expr.evaluate(ctx)).lower())
                assert top_hex in eval_colors, (
                    f"Top ramp color {top_hex} unreachable in 2.5D {fld}/{clf}: {expr_str}"
                )
    finally:
        proj.clear()


def test_windows_backslash_and_drive_letter_kmz_zip_slip_rejection(tmp_path: Path) -> None:
    res = _make_synthetic_merge_result()
    unsafe_entries = [
        ("backslash_rel.kmz", "..\\..\\escape.kml"),
        ("backslash_nested.kmz", "tracks\\..\\..\\..\\escape.kml"),
        ("win_drive_bs.kmz", "C:\\escape.kml"),
        ("win_drive_slash.kmz", "D:/escape.kml"),
        ("win_unc_root.kmz", "\\Windows\\Temp\\escape.kml"),
    ]

    proj = QgsProject()
    try:
        for fname, evil_member in unsafe_entries:
            kmz_file = tmp_path / fname
            with zipfile.ZipFile(kmz_file, "w") as zf:
                zf.writestr(evil_member, "<kml></kml>")
            with pytest.raises(ValueError, match="Unsafe path inside KMZ archive"):
                build_trajectory_layers(res, proj, kml_path=kmz_file, surface_mode="none")

        evil_dir_kmz = tmp_path / "backslash_dir.kmz"
        with zipfile.ZipFile(evil_dir_kmz, "w") as zf:
            zf.writestr("..\\..\\evil_dir/", "")
            zf.writestr("doc.kml", "<kml></kml>")
        with pytest.raises(ValueError, match="Unsafe path inside KMZ archive"):
            build_trajectory_layers(res, proj, kml_path=evil_dir_kmz, surface_mode="none")

        safe_nested_kmz = tmp_path / "safe_nested.kmz"
        valid_kml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><name>Safe</name>'
            "<LineString><coordinates>7.6869,45.0703,0 7.6880,45.0712,0</coordinates></LineString>"
            "</Placemark></Document></kml>"
        )
        with zipfile.ZipFile(safe_nested_kmz, "w") as zf:
            zf.writestr("tracks/day1/route.kml", valid_kml)
        b_safe = build_trajectory_layers(res, proj, kml_path=safe_nested_kmz, surface_mode="none")
        assert b_safe.kml_layer is not None
        assert b_safe.kml_layer.featureCount() == 1
    finally:
        proj.clear()


def test_is_layer_alive_project_non_sip_and_deleted_project_guards() -> None:
    assert is_layer_alive_project(None) is False
    assert is_layer_alive_project(False) is False
    assert is_layer_alive_project(True) is False
    assert is_layer_alive_project(0) is False
    assert is_layer_alive_project("not_a_project") is False
    assert is_layer_alive_project(object()) is False

    mem_lyr = QgsVectorLayer("Point?crs=EPSG:4326", "not_a_project", "memory")
    assert is_layer_alive_project(mem_lyr) is False

    live_proj = QgsProject()
    assert is_layer_alive_project(live_proj) is True
    live_proj.clear()

    dead_proj = QgsProject()
    sip.delete(dead_proj)
    assert is_layer_alive_project(dead_proj) is False

    res = _make_synthetic_merge_result()
    try:
        b_fallback = build_trajectory_layers(res, False, surface_mode="none")  # type: ignore[arg-type]
        assert b_fallback.points_layer is not None
        assert b_fallback.points_layer.featureCount() > 0
    finally:
        QgsProject.instance().clear()


def test_micro_values_two_value_zero_inflated_who_fallback_and_25d_float64_precision() -> None:
    def _mk_series(col_name: str, vals: list[float]) -> MergeResult:
        recs = [
            MergedRecord(
                source_row=i + 1,
                timestamp=1_771_500_000.0 + i * 10.0,
                datetime_utc="2026-02-19 12:00:00",
                latitude=45.07 + i * 0.0005,
                longitude=7.68 + i * 0.0005,
                values={col_name: repr(float(v))},
                numeric_values={col_name: float(v)},
                regime="exact_match",
                location_method="exact_match",
                movement_mode="walking",
                confidence_score=90,
                uncertainty_radius_95_m=10.0,
                sigma_along_m=5.0,
                sigma_cross_m=4.0,
                azimuth_deg=0.0,
                speed_mps=1.2,
                gap_seconds=10.0,
                anchor_distance_m=0.0,
                session_id=1,
                dwell_cluster_id=None,
            )
            for i, v in enumerate(vals)
        ]
        pos = [
            PositionRecord(
                i + 1,
                1_771_500_000.0 + i * 10.0,
                "2026-02-19 12:00:00",
                45.07 + i * 0.0005,
                7.68 + i * 0.0005,
            )
            for i in range(len(vals))
        ]
        return MergeResult(
            records=recs,
            segments=[],
            clean_positions=pos,
            flagged_outliers=[],
            field_order=["timestamp", col_name, "regime", "confidence_score"],
            numeric_fields=[col_name],
            field_types={col_name: "double"},
            diagnostics=MergeDiagnostics(resolved_count=len(recs), clean_positions_used=len(pos)),
        )

    ramp_viridis = resolve_color_ramp("Viridis")
    low_hex = ramp_viridis.color(0.0).name().lower()
    top_hex = ramp_viridis.color(1.0).name().lower()

    proj = QgsProject()
    try:
        # 1. Sub-1e-9 & sub-1e-12 micro-values across all 5 classifiers + WHO fallback
        for micro_vals in ([1e-11, 2e-11, 5e-11] * 7, [1e-13, 2e-13, 5e-13] * 7):
            r_mic = _mk_series("micro_sensor", micro_vals)
            b_mic = build_trajectory_layers(r_mic, proj, surface_mode="hex_grid")
            assert b_mic.points_layer is not None
            for clf in SUPPORTED_CLASSIFICATIONS:
                apply_publication_symbology(
                    b_mic,
                    r_mic,
                    field_name="micro_sensor",
                    ramp_name="Viridis",
                    classification=clf,
                    classes=5,
                    use_who_bands=False,
                )
                rngs = list(b_mic.points_layer.renderer().ranges())
                assert len(rngs) >= 2
                assert rngs[-1].symbol().color().name().lower() == top_hex
                for idx, rng in enumerate(rngs):
                    assert rng.upperValue() > rng.lowerValue()
                    lo_s, hi_s = rng.label().split(" - ")
                    assert float(lo_s) < float(hi_s)
                    if idx > 0:
                        assert lo_s == rngs[idx - 1].label().split(" - ")[1]

            apply_publication_symbology(
                b_mic,
                r_mic,
                field_name="micro_sensor",
                classification="Quantile",
                classes=5,
                use_who_bands=True,
            )
            who_rngs = list(b_mic.points_layer.renderer().ranges())
            assert len(who_rngs) >= 2
            for rng in who_rngs:
                assert rng.upperValue() > rng.lowerValue()
                assert "0.00 - 0.00" not in rng.label()
                assert "0 - 0" not in rng.label()

        # 2. 95% zero-inflated + 1 extreme outlier ([0.0]*19 + [500.0]) -> 2 distinct classes + top ramp color
        r_z1 = _mk_series("custom_spike", [0.0] * 19 + [500.0])
        b_z1 = build_trajectory_layers(r_z1, proj, surface_mode="hex_grid")
        assert b_z1.points_layer is not None
        for clf in SUPPORTED_CLASSIFICATIONS:
            apply_publication_symbology(
                b_z1,
                r_z1,
                field_name="custom_spike",
                ramp_name="Viridis",
                classification=clf,
                classes=5,
                use_who_bands=False,
            )
            z_rngs = list(b_z1.points_layer.renderer().ranges())
            assert len(z_rngs) == 2
            assert z_rngs[0].lowerValue() == pytest.approx(0.0)
            assert 0.0 < z_rngs[0].upperValue() < 500.0
            assert z_rngs[1].upperValue() == pytest.approx(500.0)
            assert z_rngs[0].symbol().color().name().lower() == low_hex
            assert z_rngs[1].symbol().color().name().lower() == top_hex

        # 3. Near-max_v 1-ULP tie in resolve_who_aqi_bands fallback
        ulp_vals = [10.0] * 40 + [20.0] * 40 + [28.7] * 15 + [28.7 + 3.552713678800501e-15] * 5
        ulp_bands = resolve_who_aqi_bands("Temperature (C)", ulp_vals)
        assert len(ulp_bands) >= 2
        for lo_b, hi_b, _, lbl_b in ulp_bands:
            assert hi_b > lo_b
            assert "28.70 - 28.70" not in lbl_b
            assert "28.7 - 28.7" not in lbl_b

        # 4. 10-significant-digit high-offset sensor values in 2.5D SQL CASE expression
        specs_hi = [
            (101325000.1, 101325000.33333333, "#440154", "a"),
            (101325000.33333333, 101325000.56666666, "#21908d", "b"),
            (101325000.56666666, 101325000.8, "#fde725", "c"),
        ]
        sql_hi = _build_sql_color_case_expr("pressure_pa", specs_hi)
        assert "101325000.5666666" in sql_hi
        assert "<= 101325001" not in sql_hi

        r_p = _mk_series("pressure_pa", [101325000.1, 101325000.4, 101325000.8])
        b_p = build_trajectory_layers(
            r_p,
            proj,
            surface_mode="columns_25d",
            target_field="pressure_pa",
            cell_size_m=20.0,
        )
        assert b_p.surface_layer is not None
        for clf in SUPPORTED_CLASSIFICATIONS:
            apply_publication_symbology(
                b_p,
                r_p,
                field_name="pressure_pa",
                ramp_name="Viridis",
                classification=clf,
                classes=3,
                use_who_bands=False,
            )
            r25 = b_p.surface_layer.renderer()
            assert isinstance(r25, Qgs25DRenderer)
            s0 = r25.symbols(QgsRenderContext())[0]
            roof_expr = ""
            for s_idx in range(s0.symbolLayerCount()):
                sl = s0.symbolLayer(s_idx)
                g_expr = sl.geometryExpression().lower() if hasattr(sl, "geometryExpression") else ""
                sub = sl.subSymbol()
                if sub is not None and sub.symbolLayerCount() > 0 and ("translate" in g_expr or s_idx == 2):
                    roof_expr = (
                        sub.symbolLayer(0)
                        .dataDefinedProperties()
                        .property(_prop_enum("PropertyFillColor"))
                        .expressionString()
                    )
                    break
            assert roof_expr
            qexpr = QgsExpression(roof_expr)
            ectx = QgsExpressionContext()
            ectx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(b_p.surface_layer))
            evaluated = set()
            for feat in b_p.surface_layer.getFeatures():
                ectx.setFeature(feat)
                evaluated.add(str(qexpr.evaluate(ectx)).lower())
            assert top_hex in evaluated

        # 5. DEFECT-M2-C6-02: Shared-boundary contiguous & strictly monotonic sub-0.1 logarithmic labels
        direct_brks = [0.02364, 0.03162, 0.1, 0.3162, 1.0, 14850.0]
        s_brks = _format_graduated_breaks(direct_brks, 14850.0 - 0.02364)
        direct_lbls = [f"{s_brks[k]} - {s_brks[k + 1]}" for k in range(len(s_brks) - 1)]
        assert direct_lbls[:3] == ["0.02 - 0.03", "0.03 - 0.1", "0.1 - 0.3"]

        rng = np.random.default_rng(7)
        skew_vals = [0.02364, 0.029, *[float(np.exp(rng.normal(1.2, 1.85))) for _ in range(177)], 14850.0]
        r_skew = _mk_series("Ultrafine Black Carbon Mass Conc (ug/m3) [BC]", skew_vals)
        b_skew = build_trajectory_layers(r_skew, proj, surface_mode="none")
        assert b_skew.points_layer is not None
        for clf in ("Auto (Recommended)", "Logarithmic"):
            apply_publication_symbology(
                b_skew,
                r_skew,
                field_name="Ultrafine Black Carbon Mass Conc (ug/m3) [BC]",
                classification=clf,
                classes=12,
            )
            lbls = [r.label() for r in b_skew.points_layer.renderer().ranges()]
            assert lbls[:3] == ["0.02 - 0.03", "0.03 - 0.1", "0.1 - 0.3"]
            assert "0 - 0.1" not in lbls
            for k, lbl in enumerate(lbls):
                lo_s, hi_s = lbl.split(" - ")
                assert float(lo_s) < float(hi_s)
                if k > 0:
                    assert lo_s == lbls[k - 1].split(" - ")[1]
    finally:
        proj.clear()


def test_unified_default_target_field_and_gpkg_active_field_property(tmp_path: Path) -> None:
    recs = [
        MergedRecord(
            source_row=i + 1,
            timestamp=1_771_500_000.0 + i * 10.0,
            datetime_utc="2026-02-19 12:00:00",
            latitude=45.070 + i * 0.0005,
            longitude=7.680 + i * 0.0005,
            values={"VOC (ppb)": f"{400.0 + i * 20.0}", "pm 2.5 (ug/m3)": f"{8.0 + i * 2.0}"},
            numeric_values={"VOC (ppb)": 400.0 + i * 20.0, "pm 2.5 (ug/m3)": 8.0 + i * 2.0},
            regime="exact_match",
            location_method="exact_match",
            movement_mode="walking",
            confidence_score=90,
            uncertainty_radius_95_m=10.0,
            sigma_along_m=5.0,
            sigma_cross_m=4.0,
            azimuth_deg=25.0,
            speed_mps=1.2,
            gap_seconds=10.0,
            anchor_distance_m=1.0,
            session_id=1,
            dwell_cluster_id=None,
        )
        for i in range(6)
    ]
    fo = build_field_order(["VOC (ppb)", "pm 2.5 (ug/m3)"])
    ft, nf = infer_field_types(recs, fo)
    res = MergeResult(
        records=recs,
        segments=[],
        clean_positions=[],
        flagged_outliers=[],
        field_order=fo,
        numeric_fields=nf,
        field_types=ft,
        diagnostics=MergeDiagnostics(resolved_count=6),
    )

    assert pick_default_target_field(res) == "pm 2.5 (ug/m3)"
    assert pick_default_target_field(res, "") == "pm 2.5 (ug/m3)"
    assert pick_default_target_field(res, "VOC (ppb)") == "VOC (ppb)"
    assert _pick_default_target_field(res) == "pm 2.5 (ug/m3)"

    empty_num_res = MergeResult([], [], [], [], [], [], {}, MergeDiagnostics())
    assert pick_default_target_field(empty_num_res) == "confidence_score"

    proj = QgsProject()
    try:
        gpkg_out = tmp_path / "active_prop.gpkg"
        bundle = build_trajectory_layers(res, proj, gpkg_path=gpkg_out, surface_mode="hex_grid")
        assert bundle.points_layer is not None
        assert bundle.points_layer.renderer().classAttribute() == "pm 2.5 (ug/m3)"
        assert bundle.points_layer.customProperty("edi/active_field") == "pm 2.5 (ug/m3)"

        apply_publication_symbology(bundle, res, field_name="")
        assert bundle.points_layer.renderer().classAttribute() == "pm 2.5 (ug/m3)"
        assert bundle.points_layer.customProperty("edi/active_field") == "pm 2.5 (ug/m3)"

        apply_publication_symbology(bundle, res, field_name="VOC (ppb)", classes=4)
        assert bundle.points_layer.renderer().classAttribute() == "VOC (ppb)"
        assert bundle.points_layer.customProperty("edi/active_field") == "VOC (ppb)"

        reopened = QgsVectorLayer(f"{gpkg_out}|layername=sensor_measurements", "pts_reopen", "ogr")
        assert reopened.isValid()
        reopened.loadDefaultStyle()
        assert reopened.renderer().classAttribute() == "VOC (ppb)"
        assert reopened.customProperty("edi/active_field") == "VOC (ppb)"
    finally:
        proj.clear()


def test_reserved_case_colliding_and_persian_unicode_columns_sync(tmp_path: Path) -> None:
    """Regression test for DEFECT-M2-C11-01, C11-02, and C11-03 across memory, GPKG, 2.5D & layouts."""
    cols = [
        "pm 2.5 (ug/m3)",
        "Value",
        "value",
        "دما",
        "وضعیت",
        "ذرات معلق (ug/m3)",
        "گرد و غبار (ug/m3)",
    ]
    recs = [
        MergedRecord(
            source_row=i + 1,
            timestamp=1_771_600_000.0 + i * 15.0,
            datetime_utc="2026-02-20 10:00:00",
            latitude=45.060 + i * 0.0012,
            longitude=7.680 + i * 0.0010,
            values={
                "pm 2.5 (ug/m3)": f"{10.0 + i * 2.0}",
                "Value": f"{1400.0 - i * 100.0}",
                "value": f"{5000.0 + i * 100.0}",
                "دما": f"{20.0 + i * 2.0}",
                "وضعیت": "سالم",
                "ذرات معلق (ug/m3)": f"{30.0 + i * 3.0}",
                "گرد و غبار (ug/m3)": f"{110.0 + i * 10.0}",
            },
            numeric_values={
                "pm 2.5 (ug/m3)": 10.0 + i * 2.0,
                "Value": 1400.0 - i * 100.0,
                "value": 5000.0 + i * 100.0,
                "دما": 20.0 + i * 2.0,
                "وضعیت": None,
                "ذرات معلق (ug/m3)": 30.0 + i * 3.0,
                "گرد و غبار (ug/m3)": 110.0 + i * 10.0,
            },
            regime="exact_match",
            location_method="exact_match",
            movement_mode="walking",
            confidence_score=90,
            uncertainty_radius_95_m=12.0,
            sigma_along_m=6.0,
            sigma_cross_m=4.0,
            azimuth_deg=35.0,
            speed_mps=1.4,
            gap_seconds=15.0,
            anchor_distance_m=1.0,
            session_id=1,
            dwell_cluster_id=None,
        )
        for i in range(10)
    ]
    segs = [
        TrajectorySegment(
            segment_id=i + 1,
            session_id=1,
            start_timestamp=recs[i].timestamp,
            end_timestamp=recs[i + 1].timestamp,
            location_method="turn_damped_pchip",
            movement_mode="walking",
            length_m=150.0,
            duration_s=15.0,
            mean_speed_mps=1.4,
            mean_confidence=90.0,
            mean_uncertainty_m=12.0,
            coordinates=[
                LonLat(recs[i].longitude, recs[i].latitude),
                LonLat(recs[i + 1].longitude, recs[i + 1].latitude),
            ],
            pollutant_means={
                "pm 2.5 (ug/m3)": 10.0 + i * 2.0,
                "Value": 1400.0 - i * 100.0,
                "value": 5000.0 + i * 100.0,
                "دما": 20.0 + i * 2.0,
                "ذرات معلق (ug/m3)": 30.0 + i * 3.0,
                "گرد و غبار (ug/m3)": 110.0 + i * 10.0,
            },
            pollutant_maxima={
                "pm 2.5 (ug/m3)": 12.0 + i * 2.0,
                "Value": 1400.0 - i * 100.0,
                "value": 5100.0 + i * 100.0,
                "دما": 22.0 + i * 2.0,
                "ذرات معلق (ug/m3)": 33.0 + i * 3.0,
                "گرد و غبار (ug/m3)": 120.0 + i * 10.0,
            },
        )
        for i in range(9)
    ]
    # Include an offset segment (no matching record timestamps) to exercise corridor_ribbon segment fallback!
    segs_with_offset = [
        *segs,
        TrajectorySegment(
            segment_id=10,
            session_id=99,
            start_timestamp=1_771_700_000.0,
            end_timestamp=1_771_700_015.0,
            location_method="turn_damped_pchip",
            movement_mode="walking",
            length_m=120.0,
            duration_s=15.0,
            mean_speed_mps=1.4,
            mean_confidence=90.0,
            mean_uncertainty_m=12.0,
            coordinates=[LonLat(7.692, 45.072), LonLat(7.693, 45.073)],
            pollutant_means={
                "pm 2.5 (ug/m3)": 28.0,
                "Value": 500.0,
                "value": 5900.0,
                "دما": 38.0,
                "ذرات معلق (ug/m3)": 57.0,
                "گرد و غبار (ug/m3)": 200.0,
            },
            pollutant_maxima={
                "pm 2.5 (ug/m3)": 28.0,
                "Value": 500.0,
                "value": 5900.0,
                "دما": 38.0,
                "ذرات معلق (ug/m3)": 57.0,
                "گرد و غبار (ug/m3)": 200.0,
            },
        ),
    ]
    fo = build_field_order(cols)
    ft, nf = infer_field_types(recs, fo)
    res = MergeResult(
        records=recs,
        segments=segs_with_offset,
        clean_positions=[PositionRecord(1, 1_771_600_000.0, "2026-02-20 10:00:00", 45.060, 7.680)],
        flagged_outliers=[],
        field_order=fo,
        numeric_fields=nf,
        field_types=ft,
        diagnostics=MergeDiagnostics(resolved_count=10, clean_positions_used=1),
    )

    proj = QgsProject()
    try:
        # 1. Verify hex_grid + corridor_ribbon across both memory and GPKG modes
        for idx_mode, (gpkg_arg, surf_mode) in enumerate(
            (
                (None, "hex_grid"),
                (tmp_path / "c11_hex.gpkg", "hex_grid"),
                (tmp_path / "c11_rib.gpkg", "corridor_ribbon"),
            )
        ):
            bundle = build_trajectory_layers(
                res,
                proj,
                gpkg_path=gpkg_arg,
                surface_mode=surf_mode,
                cell_size_m=40.0,
                group_name=f"C11_Group_{idx_mode}",
            )
            assert bundle.points_layer is not None
            assert bundle.routes_layer is not None
            assert bundle.surface_layer is not None

            # C11-01: Styling sensor "Value" (500..1400) updates points, routes, AND surface
            apply_publication_symbology(bundle, res, field_name="Value", classes=5)
            exp_surf_val_hi = 1400.0
            assert bundle.points_layer.renderer().ranges()[-1].upperValue() == pytest.approx(1400.0)
            assert bundle.routes_layer.renderer().ranges()[-1].upperValue() == pytest.approx(1400.0)
            assert bundle.surface_layer.renderer().ranges()[-1].upperValue() == pytest.approx(exp_surf_val_hi)

            # C11-02: Styling lowercase "value" (5000..5900) updates points, routes, surface & layout labels
            lyt_val = PrintLayoutComposer.build_publication_layout(proj, bundle, res, field_name="value")
            lbls_val = [it.text() for it in lyt_val.items() if isinstance(it, QgsLayoutItemLabel)]
            assert bundle.points_layer.renderer().ranges()[0].lowerValue() == pytest.approx(5000.0)
            assert bundle.points_layer.renderer().ranges()[-1].upperValue() == pytest.approx(5900.0)
            assert bundle.routes_layer.renderer().ranges()[-1].upperValue() == pytest.approx(5900.0)
            assert bundle.surface_layer.renderer().ranges()[-1].upperValue() == pytest.approx(5900.0)
            assert "Sensor Measurements [value]" in lbls_val
            assert any("5900.00" in t for t in lbls_val)

            # Verify Persian columns sharing "(ug/m3)" never cross-wire
            apply_publication_symbology(bundle, res, field_name="ذرات معلق (ug/m3)", classes=4)
            assert bundle.points_layer.renderer().ranges()[-1].upperValue() == pytest.approx(57.0)
            assert bundle.surface_layer.renderer().ranges()[-1].upperValue() == pytest.approx(57.0)

            apply_publication_symbology(bundle, res, field_name="گرد و غبار (ug/m3)", classes=4)
            assert bundle.points_layer.renderer().ranges()[-1].upperValue() == pytest.approx(200.0)
            assert bundle.surface_layer.renderer().ranges()[-1].upperValue() == pytest.approx(200.0)

            # C11-03: Pure-Persian categorical "وضعیت" leaves routes & surface as neutral SingleSymbol
            apply_publication_symbology(bundle, res, field_name="وضعیت")
            assert isinstance(bundle.points_layer.renderer(), QgsCategorizedSymbolRenderer)
            assert isinstance(bundle.routes_layer.renderer(), QgsSingleSymbolRenderer)
            assert isinstance(bundle.surface_layer.renderer(), QgsSingleSymbolRenderer)

            # C11-03: Nonexistent "رطوبت" or pure-punctuation "???" must NOT hijack points_layer
            apply_publication_symbology(bundle, res, field_name="pm 2.5 (ug/m3)", classes=5)
            for missing_fld in ("رطوبت", "???"):
                lyt_m = PrintLayoutComposer.build_publication_layout(
                    proj,
                    bundle,
                    res,
                    field_name=missing_fld,
                )
                lbls_m = [it.text() for it in lyt_m.items() if isinstance(it, QgsLayoutItemLabel)]
                assert isinstance(bundle.points_layer.renderer(), QgsGraduatedSymbolRenderer)
                assert bundle.points_layer.renderer().classAttribute() == "pm 2.5 (ug/m3)"
                assert "Sensor Measurements [pm 2.5 (ug/m3)]" in lbls_m

            if gpkg_arg is not None:
                reopened_surf = QgsVectorLayer(
                    f"{gpkg_arg}|layername=urban_exposure_surface",
                    "surf_reopen",
                    "ogr",
                )
                assert reopened_surf.isValid()
                assert "Value" in str(reopened_surf.customProperty("edi/field_col_map", ""))
                assert "value" in str(reopened_surf.customProperty("edi/field_col_map", ""))

        # 2. Verify columns_25d extrudes "Value" (tallest in South = 1400, shortest in North = 500)
        gpkg_25d = tmp_path / "c11_25d.gpkg"
        b_25d = build_trajectory_layers(
            res,
            proj,
            gpkg_path=gpkg_25d,
            surface_mode="columns_25d",
            cell_size_m=45.0,
            group_name="C11_25D",
        )
        assert b_25d.surface_layer is not None
        apply_publication_symbology(b_25d, res, field_name="Value", classes=5)
        scope_25d = QgsExpressionContextUtils.layerScope(b_25d.surface_layer)
        h_expr_val = str(scope_25d.variable("qgis_25d_height") or "")
        qexpr_h = QgsExpression(h_expr_val)
        ectx = QgsExpressionContext()
        ectx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(b_25d.surface_layer))
        lat_heights: list[tuple[float, float]] = []
        for feat in b_25d.surface_layer.getFeatures():
            ectx.setFeature(feat)
            cy = feat.geometry().centroid().asPoint().y()
            lat_heights.append((cy, float(qexpr_h.evaluate(ectx))))
        lat_heights.sort(key=lambda pair: pair[0])
        # South cell (Value=1400) MUST extrude strictly taller than North cell (Value=500)!
        assert lat_heights[0][1] > lat_heights[-1][1] * 3.0

        # Export override on lowercase "value" restores prior "Value" renderer & edi/field_col_map
        svg_override = export_publication_map(
            proj,
            b_25d,
            res,
            tmp_path / "c11_override_val.svg",
            fmt="svg",
            field_name="value",
        )
        svg_txt = svg_override.read_text(encoding="utf-8")
        assert "Sensor Measurements [value]" in svg_txt
        assert "5900.00" in svg_txt
        assert b_25d.points_layer.customProperty("edi/active_field") == "Value"
        assert str(QgsExpressionContextUtils.layerScope(b_25d.surface_layer).variable("qgis_25d_height")) == h_expr_val

        # Batch ZIP across all 6 numeric columns (incl. "Value", "value", "دما", and Persian ug/m3 pair)
        zip_out = tmp_path / "c11_all_fields.zip"
        exported_n = export_all_field_maps_zip(
            proj,
            b_25d,
            res,
            zip_out,
            fmt="svg",
            classes=5,
            use_who_bands=False,
            dpi=150,
        )
        assert exported_n == len(res.numeric_fields) + 4 == 10
        with zipfile.ZipFile(zip_out, "r") as zf:
            all_svgs = [zf.read(m).decode("utf-8") for m in zf.namelist()]
        assert any("Sensor Measurements [Value]" in s and "1400.00" in s for s in all_svgs)
        assert any("Sensor Measurements [value]" in s and "5900.00" in s for s in all_svgs)
        assert any("Sensor Measurements [" in s and "دما" in s and "38.00" in s for s in all_svgs)
        assert any("ذرات معلق" in s and "57.00" in s for s in all_svgs)
        assert any("گرد و غبار" in s and "200.00" in s for s in all_svgs)
    finally:
        proj.clear()
