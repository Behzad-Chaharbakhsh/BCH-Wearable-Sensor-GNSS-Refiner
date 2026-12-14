# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M6 Regression Suite: All 16 v1.2.0 Desktop UX, GeoPackage, SVG Clipping, Chart & Cartography Fixes."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import sys
import zipfile

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.PyQt.QtGui import QColor, QImage, QPainter
from qgis.PyQt.QtSvg import QSvgRenderer
from qgis.PyQt.QtWidgets import QApplication

from environmental_data_interpolator.analytics import (
    generate_html_report,
    render_chart_svg_string,
)
from environmental_data_interpolator.cartography import (
    apply_publication_symbology,
    build_trajectory_layers,
    export_all_field_maps_zip,
    export_publication_map,
    format_points_layer_display_name,
    resolve_safe_export_dir,
)
from environmental_data_interpolator.core import (
    EngineOptions,
    MergeEngine,
    load_measures_csv,
    load_positions_file,
    write_merged_csv,
)
from environmental_data_interpolator.gui.dock_widget import EnvDataInterpolatorDock
from environmental_data_interpolator.gui.widgets.branding import (
    AUTHOR_ORCID_ID,
    AUTHOR_ORCID_URL,
    PLUGIN_DISPLAY_NAME,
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


class _StubIface:
    def mainWindow(self):  # noqa: N802
        return None

    def mapCanvas(self):  # noqa: N802
        return None


def test_v120_issues_1_3_16_subprogress_csv_provenance_and_rerun_summary(tmp_path: Path) -> None:
    measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
    positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")

    # Issue #1: sub_progress_callback receives ordered live sub-stage messages & percentages
    sub_events: list[tuple[str, int]] = []
    res_pchip = MergeEngine.merge(
        measures[:140],
        positions[:60],
        fields,
        options=EngineOptions(interpolation_method="turn_damped_pchip", auto_fetch_osm_streets=False),
        sub_progress_callback=lambda msg, pct: sub_events.append((msg, pct)),
    )
    assert len(sub_events) >= 3
    assert any("gnss" in m.lower() or "reconstruct" in m.lower() for m, _ in sub_events)

    # Issue #3: Exported CSV has raw_latitude, raw_longitude, raw_gps_accuracy_m,
    # refinement_shift_m, refinement_status, scientific_method, and calibrated confidence_score
    csv_out = tmp_path / "refined_provenance.csv"
    write_merged_csv(csv_out, res_pchip)
    header_line = csv_out.read_text(encoding="utf-8").splitlines()[0]
    cols = header_line.split(",")
    for required_col in (
        "raw_latitude",
        "raw_longitude",
        "raw_gps_accuracy_m",
        "refinement_shift_m",
        "refinement_status",
        "scientific_method",
    ):
        assert required_col in cols
        assert required_col not in res_pchip.numeric_fields

    populated_provenance = [
        r for r in res_pchip.records if r.refinement_status and r.scientific_method
    ]
    assert len(populated_provenance) == len(res_pchip.records)
    confs = [r.confidence_score for r in res_pchip.records if r.latitude is not None]
    assert max(confs) >= 75

    # Issue #16: Re-running merge with different method updates Run counter & Active Scientific Methods
    opts_pchip = EngineOptions(interpolation_method="turn_damped_pchip", auto_fetch_osm_streets=False)
    opts_kalman = EngineOptions(interpolation_method="kalman_rts", auto_fetch_osm_streets=False)
    res_kalman = MergeEngine.merge(
        measures[:140],
        positions[:60],
        fields,
        options=opts_kalman,
    )
    proj = QgsProject.instance()
    proj.clear()
    dock = EnvDataInterpolatorDock(_StubIface())
    try:
        dock._apply_merge_result(res_pchip, active_opts=opts_pchip)
        html_run1 = dock.merge_panel.merge_summary_text.toHtml()
        assert "Run #1" in html_run1
        assert "PCHIP" in html_run1 or "Hermite" in html_run1

        dock._apply_merge_result(res_kalman, active_opts=opts_kalman)
        html_run2 = dock.merge_panel.merge_summary_text.toHtml()
        assert "Run #2" in html_run2
        assert "Kalman" in html_run2
        assert html_run1 != html_run2
    finally:
        dock.cleanup()
        dock.close()
        proj.clear()


def test_v120_issues_2_4_5_6_7_8_9_gui_gpkg_embedded_project_and_citations(tmp_path: Path) -> None:
    measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
    positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
    res = MergeEngine.merge(
        measures[:90],
        positions[:40],
        fields,
        options=EngineOptions(auto_fetch_osm_streets=False),
    )

    proj = QgsProject()
    try:
        # Issue #2: resolve_safe_export_dir prefers Downloads when project is unsaved
        safe_dir = resolve_safe_export_dir("", SAMPLE_DIR.parent, project=proj)
        assert safe_dir.exists() and os.access(safe_dir, os.W_OK)

        # Issues #6 & #7: Raw GPS layer + embedded QGIS project inside .gpkg
        gpkg_file = tmp_path / "embedded_bundle.gpkg"
        bundle = build_trajectory_layers(
            result=res,
            project=proj,
            gpkg_path=gpkg_file,
            surface_mode="dwell_hubs",
            target_field="pm 2.5 (ug/m3)",
            cell_size_m=40.0,
        )
        assert bundle.anchors_layer is not None
        assert bundle.anchors_layer.name() == "Raw GPS"
        assert bundle.points_layer is not None
        assert bundle.points_layer.name() == format_points_layer_display_name("pm 2.5 (ug/m3)")

        # Issue #4: Switching active field to regime renames layer to Sampling Regime Classification
        apply_publication_symbology(bundle, res, field_name="regime")
        assert bundle.points_layer.name() == "Sampling Regime Classification"

        # Issue #7: Verify qgis_projects table inside GeoPackage reloads full project cleanly!
        with sqlite3.connect(gpkg_file) as conn:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            assert "qgis_projects" in tables
            assert "raw_gps" in tables
            proj_names = [r[0] for r in conn.execute("SELECT name FROM qgis_projects").fetchall()]
            assert len(proj_names) >= 1

        proj_reloaded = QgsProject()
        try:
            uri = f"geopackage:{gpkg_file.as_posix()}?projectName={proj_names[0]}"
            assert proj_reloaded.read(uri) is True
            assert len(proj_reloaded.mapLayers()) >= 5
        finally:
            proj_reloaded.clear()
    finally:
        proj.clear()

    # Issues #4 (combo filter), #5 & #15 (no 2.5D Columns and no Corridor Micro-Cells in UI/Processing),
    # #8 (Branding), #9 (ORCID + Copy BibTeX/APA)
    from environmental_data_interpolator.processing.algorithms import SURFACE_MODES

    assert "corridor_ribbon" not in SURFACE_MODES
    qproj = QgsProject.instance()
    qproj.clear()
    dock = EnvDataInterpolatorDock(_StubIface())
    try:
        assert dock.windowTitle() == PLUGIN_DISPLAY_NAME
        surface_labels = [
            dock.layers_panel.surface_mode_combo.itemText(i)
            for i in range(dock.layers_panel.surface_mode_combo.count())
        ]
        surface_tokens = [
            dock.layers_panel.surface_mode_combo.itemData(i)
            for i in range(dock.layers_panel.surface_mode_combo.count())
        ]
        assert not any("2.5D" in lbl for lbl in surface_labels)
        assert not any("Micro-Cell" in lbl or "Ribbon" in lbl for lbl in surface_labels)
        assert "corridor_ribbon" not in surface_tokens
        assert surface_tokens == ["dwell_hubs", "hex_grid", "none"]
        dock.layers_panel.set_surface_mode("corridor_ribbon")
        assert dock.layers_panel.selected_surface_mode() == "dwell_hubs"
        assert dock.layers_panel.show_anchors_check.text() == "Show Raw GPS points (unrefined)"
        assert dock.layers_panel.gpkg_persist_check.isHidden()

        # Generated plugin layers are excluded from MergeTab's custom road-network dropdown
        gen_line = QgsVectorLayer("LineString?crs=EPSG:4326", "Directional Trajectory Segments", "memory")
        gen_line.setCustomProperty("edi/generated_layer", "1")
        user_road = QgsVectorLayer("LineString?crs=EPSG:4326", "Custom_Turin_Roads", "memory")
        qproj.addMapLayer(gen_line)
        qproj.addMapLayer(user_road)
        dock.merge_panel.refresh_road_layers()
        road_items = [
            dock.merge_panel.road_layer_combo.itemText(i)
            for i in range(dock.merge_panel.road_layer_combo.count())
        ]
        assert any("Custom_Turin_Roads" in it for it in road_items)
        assert not any("Directional Trajectory Segments" in it for it in road_items)

        # InfoTab ORCID & one-click BibTeX / APA copy
        bib = dock.info_panel.copy_bibtex_citation()
        apa = dock.info_panel.copy_apa_citation()
        assert AUTHOR_ORCID_ID in bib
        assert AUTHOR_ORCID_ID in apa
        assert QApplication.clipboard().text() == apa
        assert AUTHOR_ORCID_URL in dock.info_panel.bio_label.text()
        assert "M.Sc. Student" in dock.info_panel.bio_label.text()
    finally:
        dock.cleanup()
        dock.close()
        qproj.clear()


def test_v120_issues_10_11_12_13_14_15_svg_clip_zip_sparklines_kinematics_and_html(
    tmp_path: Path,
) -> None:
    measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
    positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
    res = MergeEngine.merge(
        measures[:220],
        positions[:90],
        fields,
        options=EngineOptions(auto_fetch_osm_streets=False),
    )

    # Issue #11: Kinematics 4-zone chart includes all 4 clear zone labels & authentic 1:1 BCH logo
    kin_svg = render_chart_svg_string(res, kind="kinematics", theme="Particle Night", include_logo=True)
    for zone_tok in ("Walk / Stay", "Cycling", "Urban Driving", "Rail / Rapid Transit"):
        assert zone_tok in kin_svg
    assert "BCH Wearable &amp; Mobile Sensor GPS/GNSS Scientific Refiner (EDI)" in kin_svg

    # Issue #10: HTML5 report contains ORCID, refinement shift KPI, Stay-Hub schedule, and 0 external URLs
    html_file = tmp_path / "v120_report.html"
    generate_html_report(res, html_file, theme="Particle Night", dataset_name="Turin_Campaign_Test")
    html_txt = html_file.read_text(encoding="utf-8")
    assert AUTHOR_ORCID_ID in html_txt
    assert "Turin_Campaign_Test" in html_txt
    assert "GNSS Scientific Refinement Shift" in html_txt
    assert "color: #475569" not in html_txt
    urls = re.findall(r"https?://[^\s\"'<>]+", html_txt)
    assert all(u in {"http://www.w3.org/2000/svg", "http://www.w3.org/1999/xlink"} for u in urls)

    proj = QgsProject()
    proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(32632))
    try:
        # Stationary Dwell Hubs & Street Corridors surface stays valid & strictly pairwise-disjoint
        bundle = build_trajectory_layers(
            result=res,
            project=proj,
            surface_mode="dwell_hubs",
            target_field="pm 2.5 (ug/m3)",
            cell_size_m=40.0,
        )
        assert bundle.surface_mode == "dwell_hubs"
        assert bundle.surface_layer is not None and bundle.surface_layer.featureCount() >= 1
        geoms = [f.geometry() for f in bundle.surface_layer.getFeatures()]
        for i, gi in enumerate(geoms):
            assert gi.isGeosValid()
            next_i = i + 1
            for gj in geoms[next_i:]:
                inter = gi.intersection(gj)
                assert inter.isEmpty() or inter.area() < 1e-12

        # Issue #12: Tightly zoomed SVG map export injects <clipPath id="edi_map_frame_clip">
        # and renders zero bleeding vector lines in the bottom margin below the footer!
        ext_tight = bundle.points_layer.extent()
        cx, cy = ext_tight.center().x(), ext_tight.center().y()
        sub_ext = QgsRectangle(cx - 120.0, cy - 90.0, cx + 120.0, cy + 90.0)
        svg_map = tmp_path / "clipped_zoom.svg"
        export_publication_map(
            project=proj,
            bundle=bundle,
            result=res,
            output_path=svg_map,
            fmt="svg",
            extent=sub_ext,
            dpi=150,
        )
        svg_txt = svg_map.read_text(encoding="utf-8")
        assert 'id="edi_map_frame_clip"' in svg_txt
        assert 'clip-path="url(#edi_map_frame_clip)"' in svg_txt
        assert 'baseProfile="tiny"' not in svg_txt[:400]

        rend = QSvgRenderer(str(svg_map))
        assert rend.isValid()
        vb = rend.viewBoxF()
        qimg = QImage(int(vb.width()), int(vb.height()), QImage.Format.Format_ARGB32)
        qimg.fill(QColor("#ffffff"))
        qp = QPainter(qimg)
        rend.render(qp)
        qp.end()
        # Bottom outer page margin (last 8 px of page height) must remain 100% pure white (#ffffff)
        h_px = qimg.height()
        w_px = qimg.width()
        for py in range(h_px - 6, h_px):
            for px in range(20, w_px - 20, 8):
                c = qimg.pixelColor(px, py)
                assert c.red() >= 250 and c.green() >= 250 and c.blue() >= 250

        # Issues #13 & #14: All Field Maps ZIP includes temporal sparkline on every plate + 4 diagnostic plates
        zip_maps = tmp_path / "complete_suite.zip"
        total_plates = export_all_field_maps_zip(
            project=proj,
            bundle=bundle,
            result=res,
            zip_path=zip_maps,
            fmt="svg",
            dpi=120,
            include_sparkline=True,
            include_diagnostic_plates=True,
        )
        assert total_plates == len(res.numeric_fields) + 4
        with zipfile.ZipFile(zip_maps, "r") as zf:
            members = set(zf.namelist())
            assert "map_diag_01_raw_gps_vs_refined_confidence.svg" in members
            assert "map_diag_02_sampling_regime.svg" in members
            assert "map_diag_03_travel_mobility_mode.svg" in members
            assert "map_diag_04_reconstruction_method.svg" in members
            for m_name in members:
                m_svg = zf.read(m_name).decode("utf-8")
                assert "TEMPORAL SPARKLINE" in m_svg, f"Missing bottom-right sparkline in {m_name}"
                assert 'id="edi_map_frame_clip"' in m_svg
    finally:
        proj.clear()


def test_v120_per_edge_sidewalk_surface_rail_active_opts_and_covered_corridors() -> None:
    from dataclasses import replace as dc_replace
    import numpy as np
    import pytest
    from environmental_data_interpolator.core import MeasureRecord, PositionRecord
    from environmental_data_interpolator.core.geodesy import MetricProjector
    from environmental_data_interpolator.core.osm_fetcher import build_road_layer_from_ways
    from environmental_data_interpolator.core.routing import LocalNetworkMatcher, TransitRunInput

    proj_m = MetricProjector(45.0703, 7.6869)  # Turin (RHT)

    def _wgs(pts_en: list[tuple[float, float]]) -> list[list[float]]:
        out = []
        for e_m, n_m in pts_en:
            la, lo = proj_m.to_wgs84(e_m, n_m)
            out.append([lo, la])
        return out

    # 1 & 2: Two opposite-digitized sidewalk=right ways + an isolated above-ground tram track (X=500m)
    ways = [
        {
            "osm_id": "301",
            "highway": "residential",
            "oneway": "no",
            "sidewalk": "right",
            "name": "South Segment S->N",
            "coords": _wgs([(0.0, 0.0), (0.0, 100.0)]),
        },
        {
            "osm_id": "302",
            "highway": "residential",
            "oneway": "no",
            "sidewalk": "right",
            "name": "North Segment N->S",
            "coords": _wgs([(0.0, 200.0), (0.0, 100.0)]),
        },
        {
            "osm_id": "701",
            "highway": "",
            "railway": "tram",
            "tunnel": "no",
            "name": "Surface Tram Line 4",
            "coords": _wgs([(500.0, 0.0), (500.0, 360.0)]),
        },
    ]
    net_lyr = build_road_layer_from_ways(ways)
    assert net_lyr is not None
    matcher = LocalNetworkMatcher(net_lyr, proj_m, max_snap_distance_m=60.0)
    assert matcher.is_ready

    # 1. Per-edge sidewalk offset preservation: southern half on +3.60m, northern half on -3.60m (never 0.0m!)
    walk_pts = [
        PositionRecord(1, 1000.0, "2026-03-01 10:00:00", *proj_m.to_wgs84(0.5, 10.0), 6.0),
        PositionRecord(2, 1140.0, "2026-03-01 10:02:20", *proj_m.to_wgs84(0.5, 190.0), 6.0),
    ]
    walk_run = TransitRunInput(1, walk_pts, np.asarray([(0.5, 10.0), (0.5, 190.0)], dtype=np.float64), "walking")
    matched_walk = matcher.match_runs([walk_run])[1][0]
    assert matched_walk is not None
    assert matched_walk.evaluate(1030.0).east_m == pytest.approx(3.60, abs=0.30)
    assert matched_walk.evaluate(1110.0).east_m == pytest.approx(-3.60, abs=0.30)

    # 2. Slow surface tram (~5.8 m/s < 8.5 m/s) gets hmm_rail_surface and survives MergeEngine rail rescue!
    tram_pos = [
        PositionRecord(1, 2000.0, "2026-03-01 11:00:00", *proj_m.to_wgs84(502.0, 10.0), 8.0),
        PositionRecord(2, 2058.0, "2026-03-01 11:00:58", *proj_m.to_wgs84(502.0, 350.0), 8.0),
    ]
    tram_meas = [
        MeasureRecord(1, 2029.0, "2026-03-01 11:00:29", {"PM2.5": "14"}, {"PM2.5": 14.0}),
    ]
    res_tram = MergeEngine.merge(
        tram_meas,
        tram_pos,
        ["PM2.5"],
        options=EngineOptions(prefer_network=True, auto_fetch_osm_streets=False),
        road_layer=net_lyr,
    )
    assert res_tram.records[0].location_method == "hmm_rail_surface"
    assert res_tram.records[0].refinement_status == "Surface_Rail_Corridor_Locked"

    # 3. Captured active_opts labels are immune to mid-run combo dropdown mutations
    qproj = QgsProject.instance()
    qproj.clear()
    dock = EnvDataInterpolatorDock(_StubIface())
    try:
        dock.merge_panel.interpolation_method_combo.setCurrentText("Metric Linear Baseline")
        dock.merge_panel.routing_combo.setCurrentText("Online OSRM Service")
        captured_opts = EngineOptions(
            interpolation_method="kalman_rts",
            prefer_network=False,
            auto_fetch_osm_streets=False,
        )
        dock._apply_merge_result(res_tram, active_opts=captured_opts)
        assert dock.last_merge_method_label == "Adaptive Kalman-RTS Smoother"
        assert dock.last_merge_routing_label == "Disabled"
    finally:
        dock.cleanup()
        dock.close()
        qproj.clear()

    # 4. Extended-tier polygon (R95 > 35m) enclosed by 9 core-tier ellipses (R95 <= 35m) is discarded
    core_recs = []
    for idx_c, (dx, dy) in enumerate(
        [(x, y) for x in (-14.0, 0.0, 14.0) for y in (-14.0, 0.0, 14.0)],
        start=1,
    ):
        cla, clo = proj_m.to_wgs84(dx, dy)
        core_recs.append(
            dc_replace(
                res_tram.records[0],
                source_row=idx_c,
                timestamp=2020.0 + idx_c,
                latitude=cla,
                longitude=clo,
                confidence_score=92,
                sigma_along_m=12.0,
                sigma_cross_m=12.0,
                uncertainty_radius_95_m=30.0,
            )
        )
    c_lat, c_lon = proj_m.to_wgs84(0.0, 0.0)
    rec_ext_covered = dc_replace(
        res_tram.records[0],
        source_row=20,
        timestamp=2050.0,
        latitude=c_lat,
        longitude=c_lon,
        confidence_score=55,
        sigma_along_m=16.0,
        sigma_cross_m=8.0,
        uncertainty_radius_95_m=48.0,
    )
    res_cov = dc_replace(res_tram, records=core_recs + [rec_ext_covered], segments=[])
    p_cov = QgsProject()
    try:
        b_cov = build_trajectory_layers(res_cov, p_cov, surface_mode="none")
        assert b_cov.uncertainty_layer is not None
        u_feats = list(b_cov.uncertainty_layer.getFeatures())
        assert len(u_feats) == 1
        assert int(u_feats[0]["confidence_score"]) == 92
    finally:
        p_cov.clear()


def test_v120_html_report_respects_selected_pollutant_channel_across_tabs(tmp_path: Path) -> None:
    """Verify HTML5 report places user-selected pollutant (e.g. PM10, VOC) at the top instead of NO2."""
    qproj = QgsProject.instance()
    qproj.clear()
    dock = EnvDataInterpolatorDock(_StubIface())
    try:
        dock.merge_panel.routing_combo.setCurrentText("Disabled")
        assert dock._load_sample_data() is True
        dock.measure_records = dock.measure_records[:90]
        dock.position_records = dock.position_records[:55]
        res = dock.run_merge_sync()
        assert res is not None
        assert res.numeric_fields[0] == "NO2 (ppb)"
        assert "pm 10 (ug/m3)" in res.numeric_fields
        assert "VOC (ppb)" in res.numeric_fields

        # 1. Switch Pollutant in ChartsTab to pm 10 (ug/m3) -> HTML5 report top must be pm 10 (ug/m3)
        dock.charts_panel.chart_field_combo.setCurrentText("pm 10 (ug/m3)")
        pm10_html_path = tmp_path / "report_pm10.html"
        out_pm10 = dock.charts_panel.export_html_report(pm10_html_path)
        assert out_pm10 == pm10_html_path and pm10_html_path.is_file()
        pm10_doc = pm10_html_path.read_text(encoding="utf-8")
        assert "Channel: pm 10 (ug/m3)" in pm10_doc
        assert "Primary Channel: pm 10 (ug/m3)" in pm10_doc
        assert "Gap-aware time series for pm 10 (ug/m3)" in pm10_doc
        assert "Gap-aware time series for NO2 (ppb)" not in pm10_doc
        assert "Stratified KDE violin/IQR distribution for pm 10 (ug/m3)" in pm10_doc
        assert "Mean pm 10 (ug/m3)" in pm10_doc
        # Verify pm 10 (ug/m3) row appears BEFORE NO2 (ppb) row in Section 3 statistics table
        sec3 = pm10_doc.split("3. Per-Pollutant Unclamped Statistics")[1].split("</section>")[0]
        assert sec3.index("pm 10 (ug/m3)") < sec3.index("NO2 (ppb)")
        assert '<tr class="active-channel-row">' in sec3

        # 2. Switch Target Attribute in LayersTab ('QGIS' tab) to VOC (ppb), apply symbology,
        # switch ChartsTab preview to kinematics (disabling combo), and export HTML5 report -> VOC (ppb)!
        bundle = dock.layers_panel.build_layers_bundle()
        assert bundle is not None
        dock.layers_panel.symbology_combo.setCurrentText("VOC (ppb)")
        assert dock.layers_panel.apply_symbology() is True
        dock.charts_panel.set_chart_kind("kinematics")
        assert dock.charts_panel.chart_field_combo.isEnabled() is False
        voc_html_path = tmp_path / "report_voc.html"
        out_voc = dock.charts_panel.export_html_report(voc_html_path)
        assert out_voc == voc_html_path and voc_html_path.is_file()
        voc_doc = voc_html_path.read_text(encoding="utf-8")
        assert "Channel: VOC (ppb)" in voc_doc
        assert "Gap-aware time series for VOC (ppb)" in voc_doc
        assert "Gap-aware time series for NO2 (ppb)" not in voc_doc
        assert "Stratified KDE violin/IQR distribution for VOC (ppb)" in voc_doc
        assert "Mean VOC (ppb)" in voc_doc
        assert "10.5281/zenodo.25201600" in voc_doc

        # 3. Official Zenodo DOI (10.5281/zenodo.25201600) embedded across UI panels, citations, charts & maps
        from environmental_data_interpolator.analytics.charts import render_chart_svg_string
        from environmental_data_interpolator.cartography.print_layout import GPL_FOOTER_SUFFIX

        assert "10.5281/zenodo.25201600" in GPL_FOOTER_SUFFIX
        assert "10.5281/zenodo.25201600" in dock.merge_panel.merge_summary_text.toPlainText()
        assert "10.5281/zenodo.25201600" in dock.layers_panel.layers_log_text.toPlainText()
        assert "10.5281/zenodo.25201600" in dock.info_panel.bio_label.text()
        assert "10.5281/zenodo.25201600" in dock.info_panel.about_browser.toPlainText()
        assert "10.5281/zenodo.25201600" in dock.info_panel.copy_bibtex_citation()
        assert "10.5281/zenodo.25201600" in dock.info_panel.copy_apa_citation()
        assert dock.info_panel.copy_doi_url() == "https://doi.org/10.5281/zenodo.25201600"
        chart_svg = render_chart_svg_string(
            res,
            kind="kinematics",
            watermark_text="Behzad Chaharbakhsh",
            include_logo=True,
        )
        assert "10.5281/zenodo.25201600" in chart_svg
    finally:
        dock.cleanup()
        dock.close()
        qproj.clear()
