# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M5 Tests: Smart AutoPilot, Auto OpenStreetMap Street Routing, Auto Regional CRS & Dwell Hubs."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading

import pytest
from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsGraduatedSymbolRenderer,
    QgsLayoutItemLabel,
    QgsLayoutItemMap,
    QgsProject,
)
from qgis.PyQt.QtCore import QSettings

from environmental_data_interpolator.cartography import (
    PrintLayoutComposer,
    build_trajectory_layers,
    summarize_stationary_hubs,
)
from environmental_data_interpolator.core import (
    EngineOptions,
    MeasureRecord,
    MergeEngine,
    OverpassStreetFetcher,
    PositionRecord,
    load_measures_csv,
    load_positions_file,
)
from environmental_data_interpolator.core import osm_fetcher as osm_mod
from environmental_data_interpolator.gui.dock_widget import EnvDataInterpolatorDock

PKG_ROOT = Path(__file__).resolve().parents[1] / "environmental_data_interpolator"
SAMPLE_DIR = PKG_ROOT / "sample"


def _ensure_qgis() -> QgsApplication:
    app = QgsApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QgsApplication.setPrefixPath("/usr", True)
        app = QgsApplication([], True)
        app.initQgis()
        setattr(sys, "_edi_qgs_app", app)
    return app


_QGS = _ensure_qgis()


def test_auto_osm_overpass_street_routing_avoids_buildings_and_uses_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "osm_cache"
    monkeypatch.setattr(osm_mod, "default_osm_cache_dir", lambda: cache_dir)
    request_counter = {"hits": 0}

    overpass_payload = {
        "version": 0.6,
        "elements": [
            {
                "type": "way",
                "id": 1001,
                "tags": {"highway": "residential", "name": "Via Roma"},
                "geometry": [
                    {"lon": 7.6800, "lat": 45.0700},
                    {"lon": 7.6800, "lat": 45.0720},
                ],
            },
            {
                "type": "way",
                "id": 1002,
                "tags": {"highway": "footway", "name": "Via Po"},
                "geometry": [
                    {"lon": 7.6800, "lat": 45.0720},
                    {"lon": 7.6830, "lat": 45.0720},
                ],
            },
        ],
    }
    encoded_body = json.dumps(overpass_payload).encode("utf-8")

    class _MockOverpassHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            request_counter["hits"] += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded_body)))
            self.end_headers()
            self.wfile.write(encoded_body)

        def log_message(self, _fmt: str, *_args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOverpassHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    base_t = 1_771_500_000.0
    positions = [
        PositionRecord(1, base_t, "2026-02-19 10:00:00", 45.0700, 7.6800, accuracy_m=4.0),
        PositionRecord(2, base_t + 240.0, "2026-02-19 10:04:00", 45.0720, 7.6830, accuracy_m=4.0),
    ]
    measures = [
        MeasureRecord(
            source_row=idx + 1,
            timestamp=base_t + idx * 30.0,
            datetime_utc=f"2026-02-19 10:{(idx * 30) // 60:02d}:{(idx * 30) % 60:02d}",
            values={"NO2 (ppb)": f"{20 + idx}"},
            numeric_values={"NO2 (ppb)": float(20 + idx)},
        )
        for idx in range(9)
    ]

    opts = EngineOptions(
        interpolation_method="auto_hybrid",
        smart_autopilot=True,
        auto_fetch_osm_streets=True,
        prefer_network=True,
        overpass_url=f"http://127.0.0.1:{port}/api/interpreter",
    )

    try:
        res1 = MergeEngine.merge(measures, positions, ["NO2 (ppb)"], options=opts)
    finally:
        server.shutdown()
        server.server_close()

    assert request_counter["hits"] == 1
    assert res1.diagnostics.resolved_count == 9
    assert res1.diagnostics.method_counts.get("hmm_local_network", 0) >= 6
    assert any("Downloaded OpenStreetMap" in m for m in res1.diagnostics.messages)

    # Every interpolated point MUST lie on Via Roma (lon=7.6800) or Via Po (lat=45.0720),
    # never cutting diagonally through the building block around (7.6815, 45.0710)!
    for rec in res1.records:
        assert rec.latitude is not None and rec.longitude is not None
        on_west_street = abs(float(rec.longitude) - 7.6800) < 1.5e-4
        on_north_street = abs(float(rec.latitude) - 45.0720) < 1.5e-4
        assert on_west_street or on_north_street, (
            f"Point ({rec.longitude}, {rec.latitude}) cut through building interior!"
        )

    # Second run with server shut down MUST hit persistent cache cleanly with 0 network calls
    assert OverpassStreetFetcher is not None
    res2 = MergeEngine.merge(measures, positions, ["NO2 (ppb)"], options=opts)
    assert res2.diagnostics.resolved_count == 9
    assert any("cached OpenStreetMap" in m for m in res2.diagnostics.messages)


def test_smart_autopilot_recovers_turin_extended_stays_and_stationary_hub_badges(
    tmp_path: Path,
) -> None:
    QgsProject.instance().clear()
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
    settings = QSettings(str(tmp_path / "smart_v2.ini"), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    dock = EnvDataInterpolatorDock(object(), settings=settings)

    try:
        # Verify new v1.1.0 defaults: Smart AutoPilot ON, Auto OSM ON, Auto Regional CRS ON
        assert dock.merge_panel.smart_autopilot_check.isChecked() is True
        assert dock.merge_panel.manual_thresholds_widget.isVisible() is False
        assert dock.merge_panel.routing_combo.currentText() == (
            "Auto OpenStreetMap Streets (Recommended)"
        )
        assert dock.map_panel.set_project_crs_check.isChecked() is True

        # Disable live internet Overpass lookup in offline test sandbox
        dock.merge_panel.routing_combo.setCurrentText("Disabled")

        assert dock._load_sample_data() is True
        # Auto Regional CRS MUST immediately configure Turin UTM Zone 32N (EPSG:32632)!
        assert QgsProject.instance().crs().authid() == "EPSG:32632"

        measures, fields, _ = load_measures_csv(
            SAMPLE_DIR / "user_measures_20260219_20260226_1.csv"
        )
        positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
        opts = dock.build_engine_options()
        assert opts.smart_autopilot is True

        res = MergeEngine.merge(measures, positions, fields, options=opts)
        # Smart AutoPilot resolves ~5,226 records (vs. 1,854 previously) while keeping
        # genuine 18h / 6 km city-wide phone-off relocations honestly unresolved!
        assert res.diagnostics.resolved_count >= 5150
        assert res.diagnostics.unresolved_count >= 1800
        assert any(r.notes == "extended_stationary_dwell" for r in res.records)

        hubs = summarize_stationary_hubs(res, "NO2 (ppb)")
        assert len(hubs) >= 2
        assert hubs[0].record_count >= 2500

        bundle = build_trajectory_layers(
            result=res,
            project=QgsProject.instance(),
            surface_mode="dwell_hubs",
            target_field="NO2 (ppb)",
            cell_size_m=40.0,
        )
        assert bundle.points_layer is not None
        assert bundle.surface_layer is not None
        assert bundle.surface_layer.featureCount() >= len(hubs)
        assert isinstance(bundle.points_layer.renderer(), QgsGraduatedSymbolRenderer)
        assert bundle.points_layer.renderer().orderByEnabled() is True
        assert bundle.points_layer.labelsEnabled() is True
        assert int(bundle.points_layer.customProperty("edi/stationary_hub_count")) == len(hubs)

        layout = PrintLayoutComposer.build_publication_layout(
            project=QgsProject.instance(),
            bundle=bundle,
            result=res,
            field_name="NO2 (ppb)",
            page_size="A4",
            orientation="landscape",
        )
        maps = [it for it in layout.items() if isinstance(it, QgsLayoutItemMap)]
        labels = [it for it in layout.items() if isinstance(it, QgsLayoutItemLabel)]
        assert maps[0].crs().authid() == "EPSG:32632"
        label_blob = "\n".join(lbl.text() for lbl in labels)
        assert "Map CRS: EPSG:32632" in label_blob
        assert "UTM zone 32N" in label_blob
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_zero_premature_meteotracker_mentions_in_user_facing_plugin_files() -> None:
    targets = [
        PKG_ROOT / "metadata.txt",
        PKG_ROOT / "README.md",
        PKG_ROOT / "gui" / "tabs" / "input_tab.py",
        PKG_ROOT / "gui" / "tabs" / "info_tab.py",
    ]
    for fpath in targets:
        txt = fpath.read_text(encoding="utf-8").lower()
        assert "meteotracker" not in txt, f"Found premature 'meteotracker' mention in {fpath}"


def test_uncertainty_layer_kept_but_hidden_by_default_and_clean_in_layout(
    tmp_path: Path,
) -> None:
    from environmental_data_interpolator.cartography import export_publication_map

    QgsProject.instance().clear()
    settings = QSettings(str(tmp_path / "unc_toggle.ini"), QSettings.Format.IniFormat)
    dock = EnvDataInterpolatorDock(object(), settings=settings)

    try:
        assert dock.layers_panel.show_uncertainty_check.isChecked() is False

        measures, fields, _ = load_measures_csv(
            SAMPLE_DIR / "user_measures_20260219_20260226_1.csv"
        )
        positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
        res = MergeEngine.merge(
            measures,
            positions,
            fields,
            options=EngineOptions(smart_autopilot=True, auto_fetch_osm_streets=False),
        )
        dock.merge_result = res

        bundle = dock.layers_panel.build_layers_bundle(surface_mode="dwell_hubs")
        assert bundle is not None
        assert bundle.uncertainty_layer is not None
        assert bundle.uncertainty_layer.featureCount() > 0

        # Layer MUST exist in QGIS Layer Tree, unchecked (hidden) by default
        unc_node = QgsProject.instance().layerTreeRoot().findLayer(bundle.uncertainty_layer.id())
        assert unc_node is not None
        assert unc_node.isVisible() is False

        svg_default = export_publication_map(
            project=QgsProject.instance(),
            bundle=bundle,
            result=res,
            output_path=tmp_path / "clean_default_no_ellipses.svg",
            fmt="svg",
            field_name="NO2 (ppb)",
            page_size="A4",
            orientation="landscape",
            dpi=150,
        )
        svg_default_txt = svg_default.read_text(encoding="utf-8")
        assert "95% Positional Uncertainty Ellipses" not in svg_default_txt

        # Toggling checkbox ON immediately checks the layer in QGIS and restores it to layout
        dock.layers_panel.show_uncertainty_check.setChecked(True)
        assert unc_node.isVisible() is True

        svg_shown = export_publication_map(
            project=QgsProject.instance(),
            bundle=bundle,
            result=res,
            output_path=tmp_path / "opt_in_with_ellipses.svg",
            fmt="svg",
            field_name="NO2 (ppb)",
            page_size="A4",
            orientation="landscape",
            dpi=150,
        )
        svg_shown_txt = svg_shown.read_text(encoding="utf-8")
        assert "95% Positional Uncertainty Ellipses" in svg_shown_txt
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_dark_theme_contrast_html_summary_and_first_click_crs(tmp_path: Path) -> None:
    from qgis.PyQt.QtGui import QColor, QPalette

    QgsProject.instance().clear()
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))

    recorded_canvas_crs: list[str] = []

    class _MockCanvas:
        def setDestinationCrs(self, crs: QgsCoordinateReferenceSystem) -> None:  # noqa: N802
            recorded_canvas_crs.append(crs.authid())

        def setExtent(self, _rect: object) -> None:  # noqa: N802
            return None

        def refresh(self) -> None:
            return None

    class _MockIface:
        def __init__(self) -> None:
            self._canvas = _MockCanvas()

        def mapCanvas(self) -> _MockCanvas:  # noqa: N802
            return self._canvas

    settings = QSettings(str(tmp_path / "dark_ui.ini"), QSettings.Format.IniFormat)
    dock = EnvDataInterpolatorDock(_MockIface(), settings=settings)

    try:
        # 1. Simulate QGIS Night Mapping Dark Theme on dock & child browsers
        dark_pal = QPalette(dock.palette())
        dark_pal.setColor(QPalette.ColorRole.Window, QColor("#2b2b2b"))
        dark_pal.setColor(QPalette.ColorRole.Base, QColor("#1e1e1e"))
        dark_pal.setColor(QPalette.ColorRole.Text, QColor("#e2e8f0"))
        dock.setPalette(dark_pal)
        dock.info_panel.setPalette(dark_pal)
        dock.info_panel.about_browser.setPalette(dark_pal)
        dock.merge_panel.setPalette(dark_pal)
        dock.merge_panel.merge_summary_text.setPalette(dark_pal)
        dock.info_panel.refresh_theme_styles()
        dock.merge_panel.refresh_theme_styles()

        info_html = dock.info_panel.about_browser.toHtml().lower()
        assert "#1e293b" not in info_html
        assert "#e2e8f0" in info_html or "#2dd4bf" in info_html
        assert "#64748b" not in dock.merge_panel.osrm_privacy_label.text().lower()

        # 2. Verify GeoJSON combo displays self-explanatory labels while keeping canonical tokens
        assert dock.merge_panel.geojson_kind_combo.itemText(0) == "GeoJSON: Sensor Points"
        assert dock.merge_panel.geojson_kind_combo.itemData(0) == "points"
        assert dock.merge_panel.geojson_kind_combo.itemData(1) == "routes"
        assert dock.merge_panel.geojson_kind_combo.itemData(2) == "uncertainty"

        # 3. Verify duplicate legacy buttons are hidden and primary button is clear
        assert dock.layers_panel.build_layers_button.text() == "Add Trajectory Layers to Map"
        assert dock.layers_panel.add_points_button.isVisible() is False
        assert dock.layers_panel.add_routes_button.isVisible() is False

        # 4. Run merge on subset, verify HTML summary table & 1st-click CRS even if project was reset to 4326
        dock.merge_panel.routing_combo.setCurrentText("Disabled")
        assert dock._load_sample_data() is True
        dock.measure_records = dock.measure_records[:80]
        dock.position_records = dock.position_records[:50]
        res = dock.run_merge_sync()
        assert res is not None

        summary_html = dock.merge_panel.merge_summary_text.toHtml()
        summary_plain = dock.merge_panel.merge_summary_text.toPlainText()
        assert "<table" in summary_html.lower()
        assert "Input Data & Automatic Quality Cleaning" in summary_plain
        assert "How Sensor Locations Were Reconstructed" in summary_plain

        # Force project back to EPSG:4326 right before clicking Add Trajectory Layers to Map FIRST time
        QgsProject.instance().setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        recorded_canvas_crs.clear()
        bundle = dock.layers_panel.build_layers_bundle()
        assert bundle is not None
        assert QgsProject.instance().crs().authid() == "EPSG:32632"
        assert "EPSG:32632" in recorded_canvas_crs
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_cv_top_card_pollutant_default_status_card_and_hidpi_charts(tmp_path: Path) -> None:
    """Verify CV top card, primary pollutant default, rich Layer status card, and narrow-dock Charts."""
    from environmental_data_interpolator.gui.dock_widget import EnvDataInterpolatorDock

    QgsProject.instance().clear()
    settings = QSettings(str(tmp_path / "polish_ui.ini"), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    dock = EnvDataInterpolatorDock(object(), settings=settings)

    try:
        dock.merge_panel.routing_combo.setCurrentText("Disabled")
        assert dock._load_sample_data() is True
        dock.measure_records = dock.measure_records[:120]
        dock.position_records = dock.position_records[:70]
        res = dock.run_merge_sync()
        assert res is not None

        # 1. Target Attribute defaults to an actual pollutant (never stuck on 'confidence_score')
        active_sym_field = dock.layers_panel.symbology_combo.currentText()
        assert active_sym_field != "confidence_score"
        assert any(tok in active_sym_field.lower() for tok in ("no2", "pm", "voc"))
        assert dock.layers_panel.selected_surface_mode() == "dwell_hubs"

        # 2. Cross-Validation card renders ABOVE the Merge summary tables with plain-English note
        cv_rep = dock.run_cross_validation_sync()
        assert cv_rep is not None
        plain_summary = dock.merge_panel.merge_summary_text.toPlainText()
        cv_pos = plain_summary.find("Accuracy Check (Cross-Validation)")
        t1_pos = plain_summary.find("1. Input Data & Automatic Quality Cleaning")
        assert cv_pos != -1 and t1_pos != -1
        assert cv_pos < t1_pos

        # 3. Build layers -> duplicate KML unchecked when CSV positions present; status card populated
        bundle = dock.layers_panel.build_layers_bundle()
        assert bundle is not None
        if bundle.kml_layer is not None:
            kml_node = QgsProject.instance().layerTreeRoot().findLayer(bundle.kml_layer.id())
            assert kml_node is not None and kml_node.isVisible() is False
        status_html = dock.layers_panel.layers_log_text.toHtml()
        assert "<table" in status_html.lower()
        assert "EPSG:32632" in dock.layers_panel.layers_log_text.toPlainText()

        # 4. ChartsTab disables Pollutant combo on non-pollutant charts & renders cleanly at 420px width
        dock.charts_panel.set_chart_kind("timeseries")
        assert dock.charts_panel.chart_field_combo.isEnabled() is True
        dock.charts_panel.set_chart_kind("kinematics")
        assert dock.charts_panel.chart_field_combo.isEnabled() is False
        dock.charts_panel.refresh_chart()
        dock.charts_panel.resize(420, 560)
        assert dock.chart_view.has_data() is True
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_v120_rotated_arrows_compact_stay_codes_and_side_legend_index(tmp_path: Path) -> None:
    QgsProject.instance().clear()
    settings = QSettings(str(tmp_path / "v120_ui.ini"), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        dock.merge_panel.routing_combo.setCurrentText("Disabled")
        assert dock._load_sample_data() is True
        res = dock.run_merge_sync()
        assert res is not None
        bundle = dock.layers_panel.build_layers_bundle()
        assert bundle is not None and bundle.points_layer is not None and bundle.routes_layer is not None

        # 1. Route symbol marker line MUST rotate arrows along street direction (rotateSymbols == True)
        rts_rend = bundle.routes_layer.renderer()
        assert isinstance(rts_rend, QgsGraduatedSymbolRenderer)
        rts_ranges = rts_rend.ranges()
        rng0 = rts_ranges[0]
        line_sym = rng0.symbol().clone()
        ml = line_sym.symbolLayer(2)
        assert ml.properties().get("rotate") == "1"

        # 2. Map labels use compact 'Stay 1' + '▶ START' / '■ END' codes (never bulky multi-line 'readings')
        pal_expr = bundle.points_layer.labeling().settings().fieldName
        assert "'Stay 1'" in pal_expr
        assert "readings)" not in pal_expr
        assert "▶ START" in pal_expr
        assert "■ END" in pal_expr

        # 3. Exported SVG legend contains explicit movement-line color meaning & STAY-HUB INDEX table
        svg_out = tmp_path / "v120_legend_verify.svg"
        PrintLayoutComposer.export_publication_map(
            project=QgsProject.instance(),
            bundle=bundle,
            result=res,
            output_path=svg_out,
            fmt="svg",
            page_size="A4",
            orientation="landscape",
        )
        svg_txt = svg_out.read_text(encoding="utf-8")
        assert "Movement Path" in svg_txt
        assert "Color =" in svg_txt
        assert "STAY-HUB INDEX (STATIONARY STOPS)" in svg_txt
        assert "Stay 1:" in svg_txt
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_v120_via_madama_cristina_zero_off_street_moving_points_and_hidden_raw_anchors(
    tmp_path: Path,
) -> None:
    """Ensure 0 moving segments/points enter buildings, pedestrians sit on sidewalks, and 0 diagonal rail cuts."""
    import numpy as np
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import polygonize, unary_union
    from qgis.core import QgsGeometry, QgsPointXY
    from environmental_data_interpolator.core.geodesy import MetricProjector
    from environmental_data_interpolator.core.osm_fetcher import build_road_layer_from_ways

    QgsProject.instance().clear()
    settings = QSettings(str(tmp_path / "v120_migrate.ini"), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    # Simulate stale v1.1.0 QSettings having 'hex_grid' saved under old key
    settings.setValue("EnvironmentalDataInterpolator/surface_mode", "hex_grid")

    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        # Must migrate cleanly to 'dwell_hubs' and hide raw unrefined GPS anchors by default
        assert dock.layers_panel.selected_surface_mode() == "dwell_hubs"
        assert dock.layers_panel.show_anchors_check.isChecked() is False

        measures, fields, _ = load_measures_csv(
            SAMPLE_DIR / "user_measures_20260219_20260226_1.csv"
        )
        positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "turin_osm_streets_fixture.json"
        seed_ways = json.loads(fixture_path.read_text(encoding="utf-8"))
        road_lyr = build_road_layer_from_ways(seed_ways)
        assert road_lyr is not None and road_lyr.featureCount() >= 500

        proj = MetricProjector.from_positions(positions)
        metric_polylines = []
        block_lines = []
        foot_lines = []
        vehicular_lines = []
        for w_obj in seed_ways:
            coords = w_obj["coords"]
            en = proj.to_metric_many([c[1] for c in coords], [c[0] for c in coords])
            metric_polylines.append([QgsPointXY(float(e), float(n)) for e, n in en])
            hw = str(w_obj.get("highway", "") or "").lower()
            ls = LineString([(float(e), float(n)) for e, n in en])
            if ls.length <= 1.0:
                continue
            if hw not in {"footway", "steps", "path", "cycleway", "service", "pedestrian"}:
                block_lines.append(ls)
                vehicular_lines.append(ls)
            else:
                foot_lines.append(ls)
        osm_union = QgsGeometry.fromMultiPolylineXY(metric_polylines)
        vehicular_union = unary_union(vehicular_lines)
        foot_corridors = unary_union(foot_lines).buffer(3.5) if foot_lines else Polygon()

        building_polys = []
        for poly in polygonize(unary_union(block_lines)):
            if isinstance(poly, Polygon) and 450.0 <= poly.area <= 180000.0:
                shrunk = poly.buffer(-8.0, join_style=2)
                if not shrunk.is_empty:
                    building_polys.append(shrunk)
        buildings_union = unary_union(building_polys).difference(foot_corridors)

        opts = EngineOptions(
            interpolation_method="auto_hybrid",
            smart_autopilot=True,
            auto_fetch_osm_streets=True,
            prefer_network=True,
        )
        res = MergeEngine.merge(measures, positions, fields, options=opts, road_layer=road_lyr)
        dock.merge_result = res

        # Zero diagonal corridor_metro segments cutting across city blocks when street network is active!
        assert all(s.location_method != "corridor_metro" for s in res.segments)

        # Exact Via Madama Cristina / Via Tommaso Valperga di Caluso / Via Giorgio Bidone window
        lat_lo, lat_hi = 45.0520, 45.0562
        lon_lo, lon_hi = 7.6790, 7.6850

        segs_checked = 0
        sidewalk_offsets_seen: list[float] = []
        for seg in res.segments:
            if any(lat_lo <= c.lat <= lat_hi and lon_lo <= c.lon <= lon_hi for c in seg.coordinates):
                segs_checked += 1
                en_s = proj.to_metric_many(
                    [c.lat for c in seg.coordinates],
                    [c.lon for c in seg.coordinates],
                )
                for e_m, n_m in en_s:
                    pt_s = Point(float(e_m), float(n_m))
                    assert not buildings_union.contains(pt_s), (
                        f"Segment {seg.segment_id} entered a building block!"
                    )
                    d_m = float(osm_union.distance(QgsGeometry.fromPointXY(QgsPointXY(float(e_m), float(n_m)))))
                    assert d_m <= 6.5, f"Segment {seg.segment_id} strayed {d_m:.2f} m from street right-of-way!"
                    if seg.movement_mode == "walking":
                        sidewalk_offsets_seen.append(float(vehicular_union.distance(pt_s)))

        assert segs_checked >= 80
        # Pedestrians must genuinely walk on sidewalks (~3.6-4.8m from road centerline), NOT 0.0m center asphalt!
        assert float(np.median(sidewalk_offsets_seen)) >= 2.8

        moving_checked = 0
        for rec in res.records:
            if rec.latitude is None or rec.longitude is None:
                continue
            if not (lat_lo <= rec.latitude <= lat_hi and lon_lo <= rec.longitude <= lon_hi):
                continue
            if rec.dwell_cluster_id is not None or rec.regime == "dwell_hold" or rec.movement_mode == "stationary":
                continue
            moving_checked += 1
            e_m, n_m = proj.to_metric(rec.latitude, rec.longitude)
            pt_r = Point(float(e_m), float(n_m))
            assert not buildings_union.contains(pt_r), (
                f"Moving record row={rec.source_row} ({rec.regime}) landed inside a building!"
            )
            d_m = float(osm_union.distance(QgsGeometry.fromPointXY(QgsPointXY(float(e_m), float(n_m)))))
            assert d_m <= 6.5, (
                f"Moving record row={rec.source_row} ({rec.regime}) strayed {d_m:.2f} m off right-of-way!"
            )

        assert moving_checked >= 30

        bundle = dock.layers_panel.build_layers_bundle()
        assert bundle is not None and bundle.anchors_layer is not None
        anc_node = QgsProject.instance().layerTreeRoot().findLayer(bundle.anchors_layer.id())
        assert anc_node is not None
        assert anc_node.isVisible() is False
        dock.layers_panel.show_anchors_check.setChecked(True)
        assert anc_node.isVisible() is True
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_v120_global_sidewalks_lht_rht_lanes_oneway_bikes_rail_and_corridor_extractor() -> None:
    """Verify global RHT vs LHT sidewalks & lanes, strict one-way cycling, underground subway, and corridor tubes."""
    import numpy as np
    from shapely.geometry import box as shp_box
    from shapely.ops import unary_union
    from qgis.core import QgsVectorLayer
    from environmental_data_interpolator.core import MeasureRecord, PositionRecord
    from environmental_data_interpolator.core.geodesy import MetricProjector, detect_traffic_hand
    from environmental_data_interpolator.core.osm_fetcher import (
        _detect_needed_network_classes,
        build_overpass_ql,
        build_road_layer_from_ways,
        compute_corridor_bboxes,
    )
    from environmental_data_interpolator.core.routing import LocalNetworkMatcher, TransitRunInput

    # 1. Global traffic handedness (country-agnostic RHT vs LHT)
    assert detect_traffic_hand(45.0703, 7.6869) == "right"    # Turin, Italy
    assert detect_traffic_hand(52.5200, 13.4050) == "right"   # Berlin, Germany
    assert detect_traffic_hand(35.6892, 51.3890) == "right"   # Tehran, Iran
    assert detect_traffic_hand(40.7128, -74.0060) == "right"  # New York, USA
    assert detect_traffic_hand(51.5074, -0.1278) == "left"    # London, UK
    assert detect_traffic_hand(35.6812, 139.7671) == "left"   # Tokyo, Japan
    assert detect_traffic_hand(-33.8688, 151.2093) == "left"  # Sydney, Australia
    assert detect_traffic_hand(28.6139, 77.2090) == "left"    # New Delhi, India

    def _make_city_network(proj: MetricProjector) -> QgsVectorLayer:
        def _wgs_coords(pts_en: list[tuple[float, float]]) -> list[list[float]]:
            out = []
            for e_m, n_m in pts_en:
                lat, lon = proj.to_wgs84(e_m, n_m)
                out.append([lon, lat])
            return out

        ways = [
            # X = 0: Two-way residential street (digitized South -> North)
            {
                "osm_id": "101",
                "highway": "residential",
                "oneway": "no",
                "name": "Main Two-Way St",
                "coords": _wgs_coords([(0.0, 0.0), (0.0, 200.0)]),
            },
            # X = 60: Single-sidewalk street (sidewalk ONLY on LEFT of S->N way, i.e., X = 56.4m)
            {
                "osm_id": "102",
                "highway": "residential",
                "oneway": "no",
                "sidewalk": "left",
                "name": "West-Sidewalk-Only St",
                "coords": _wgs_coords([(60.0, 0.0), (60.0, 200.0)]),
            },
            # X = 120: One-way Northbound street (cars & bikes prohibited Southbound!)
            {
                "osm_id": "103",
                "highway": "residential",
                "oneway": "yes",
                "name": "Northbound OneWay St",
                "coords": _wgs_coords([(120.0, 0.0), (120.0, 200.0)]),
            },
            # X = 152: Parallel One-way Southbound street (legal Southbound return!)
            {
                "osm_id": "104",
                "highway": "residential",
                "oneway": "-1",
                "name": "Southbound Legal St",
                "coords": _wgs_coords([(152.0, 0.0), (152.0, 200.0)]),
            },
            # X = 210: One-way Northbound street WITH explicit contraflow bike lane (oneway:bicycle=no)
            {
                "osm_id": "105",
                "highway": "residential",
                "oneway": "yes",
                "oneway:bicycle": "no",
                "name": "Contraflow Bike St",
                "coords": _wgs_coords([(210.0, 0.0), (210.0, 200.0)]),
            },
            # Curved underground subway tunnel from (0, 0) via (260, 420) to (800, 800)
            {
                "osm_id": "901",
                "highway": "",
                "railway": "subway",
                "tunnel": "yes",
                "name": "Metro Line A",
                "coords": _wgs_coords([(0.0, 0.0), (120.0, 260.0), (340.0, 560.0), (800.0, 800.0)]),
            },
        ]
        lyr = build_road_layer_from_ways(ways)
        assert lyr is not None
        return lyr

    # 2. Verify RHT (Berlin) vs LHT (London) sidewalks, bike lanes, car lanes, and one-way rules!
    for city_name, lat0, lon0, expected_nb_sign in (
        ("Berlin_RHT", 52.5200, 13.4050, 1.0),   # Northbound right side = East (+X)
        ("London_LHT", 51.5074, -0.1278, -1.0),  # Northbound left side = West (-X)
    ):
        proj = MetricProjector(lat0, lon0)
        lyr = _make_city_network(proj)
        matcher = LocalNetworkMatcher(lyr, proj, max_snap_distance_m=90.0)
        assert matcher.is_ready

        def _make_run(rid: int, pts_en: list[tuple[float, float]], dt_s: float, mode: str) -> TransitRunInput:
            pos_list = []
            for idx, (e_m, n_m) in enumerate(pts_en):
                la, lo = proj.to_wgs84(e_m, n_m)
                pos_list.append(PositionRecord(idx + 1, 1000.0 + idx * dt_s, "2026-03-01 10:00:00", la, lo, 8.0))
            return TransitRunInput(rid, pos_list, np.asarray(pts_en, dtype=np.float64), mode)

        # 2A. Pedestrians: outbound Northbound & return Southbound sit on OPPOSITE sidewalks (±3.60 m)
        w_nb = _make_run(1, [(0.5, 20.0), (0.5, 180.0)], 110.0, "walking")
        w_sb = _make_run(2, [(0.5, 180.0), (0.5, 20.0)], 110.0, "walking")
        # 2B. Single-sidewalk street (sidewalk=left at X=60 -> physical sidewalk at X = 60 - 3.6 = 56.4m)
        w_sw_nb = _make_run(3, [(61.0, 20.0), (61.0, 180.0)], 110.0, "walking")
        w_sw_sb = _make_run(4, [(61.0, 180.0), (61.0, 20.0)], 110.0, "walking")
        # 2C. Two-way Cyclist (±2.35 m) & Driver (±1.65 m) in legal directional lanes
        c_nb = _make_run(5, [(0.5, 20.0), (0.5, 180.0)], 32.0, "cycling")
        c_sb = _make_run(6, [(0.5, 180.0), (0.5, 20.0)], 32.0, "cycling")
        d_nb = _make_run(7, [(0.5, 20.0), (0.5, 180.0)], 14.0, "driving")
        d_sb = _make_run(8, [(0.5, 180.0), (0.5, 20.0)], 14.0, "driving")
        # 2D. Cyclist going Southbound near one-way Northbound X=120 (GPS at X=126m, much closer to 120 than 152!)
        # MUST NOT ride contraflow on X=120; must snap legally onto Southbound X=152!
        c_oneway_sb = _make_run(9, [(126.0, 180.0), (126.0, 20.0)], 32.0, "cycling")
        # 2E. Cyclist going Southbound on X=210 where oneway:bicycle=no IS permitted!
        c_contra_ok = _make_run(10, [(211.0, 180.0), (211.0, 20.0)], 32.0, "cycling")
        # 2F. Underground Subway (rapid_transit) from (15, -10) to (785, 815) in 42s (~26 m/s)
        m_sub = _make_run(11, [(15.0, -10.0), (785.0, 815.0)], 42.0, "rapid_transit")

        matched = matcher.match_runs(
            [w_nb, w_sb, w_sw_nb, w_sw_sb, c_nb, c_sb, d_nb, d_sb, c_oneway_sb, c_contra_ok, m_sub]
        )

        assert matched[1][0] is not None and matched[2][0] is not None
        assert matched[1][0].evaluate(1055.0).east_m == pytest.approx(3.60 * expected_nb_sign, abs=0.25), city_name
        assert matched[2][0].evaluate(1055.0).east_m == pytest.approx(-3.60 * expected_nb_sign, abs=0.25), city_name

        # Both directions honor sidewalk=left (West side of X=60 -> X=56.4m)
        assert matched[3][0] is not None and matched[4][0] is not None
        assert matched[3][0].evaluate(1055.0).east_m == pytest.approx(56.40, abs=0.25), city_name
        assert matched[4][0].evaluate(1055.0).east_m == pytest.approx(56.40, abs=0.25), city_name

        # Cyclist & Driver stay in their legal LHT vs RHT lanes, strictly inside the pedestrian sidewalk
        assert matched[5][0] is not None and matched[6][0] is not None
        assert matched[5][0].evaluate(1016.0).east_m == pytest.approx(2.35 * expected_nb_sign, abs=0.25), city_name
        assert matched[6][0].evaluate(1016.0).east_m == pytest.approx(-2.35 * expected_nb_sign, abs=0.25), city_name
        assert matched[7][0] is not None and matched[8][0] is not None
        assert matched[7][0].evaluate(1007.0).east_m == pytest.approx(1.65 * expected_nb_sign, abs=0.25), city_name
        assert matched[8][0].evaluate(1007.0).east_m == pytest.approx(-1.65 * expected_nb_sign, abs=0.25), city_name

        # Strict one-way bike compliance: routed on X=152 (Southbound legal), NEVER contraflow on X=120!
        assert matched[9][0] is not None
        assert abs(matched[9][0].evaluate(1016.0).east_m - 152.0) <= 3.0, city_name
        # Legal contraflow bike lane (oneway:bicycle=no) permitted on X=210
        assert matched[10][0] is not None
        assert abs(matched[10][0].evaluate(1016.0).east_m - 210.0) <= 3.0, city_name

        # Curved underground subway matched cleanly as hmm_rail_underground (not diagonal y=x!)
        sub_route = matched[11][0]
        assert sub_route is not None
        assert sub_route.location_method == "hmm_rail_underground"
        sub_mid = sub_route.evaluate(1021.0)
        # Along diagonal y=x, north_m - east_m would be 0; curved subway passes near (120,260)->(340,560) (+140..220m!)
        assert (sub_mid.north_m - sub_mid.east_m) > 100.0

    # 3. Unrouted underground metro blackout jump MUST be suppressed (no diagonal wall-cutting segment!)
    proj_b = MetricProjector(52.5200, 13.4050)
    street_only_ways = [
        {
            "osm_id": "201",
            "highway": "residential",
            "oneway": "no",
            "name": "Origin St",
            "coords": [[proj_b.to_wgs84(0.0, 0.0)[1], proj_b.to_wgs84(0.0, 0.0)[0]],
                       [proj_b.to_wgs84(0.0, 120.0)[1], proj_b.to_wgs84(0.0, 120.0)[0]]],
        }
    ]
    street_only_lyr = build_road_layer_from_ways(street_only_ways)
    pos_metro = [
        PositionRecord(1, 1000.0, "2026-03-01 10:00:00", *proj_b.to_wgs84(2.0, 10.0), 8.0),
        PositionRecord(2, 1070.0, "2026-03-01 10:01:10", *proj_b.to_wgs84(2.0, 110.0), 8.0),
        # Underground metro ride: 1,500m diagonally in 60s (25 m/s) with no railway in street_only_lyr
        PositionRecord(3, 1130.0, "2026-03-01 10:02:10", *proj_b.to_wgs84(1100.0, 1150.0), 25.0),
    ]
    meas_metro = [
        MeasureRecord(1, 1035.0, "2026-03-01 10:00:35", {"NO2": "18"}, {"NO2": 18.0}),
        MeasureRecord(2, 1100.0, "2026-03-01 10:01:40", {"NO2": "22"}, {"NO2": 22.0}),
    ]
    res_sup = MergeEngine.merge(
        meas_metro,
        pos_metro,
        ["NO2"],
        options=EngineOptions(prefer_network=True),
        road_layer=street_only_lyr,
    )
    assert len(res_sup.segments) == 1
    assert res_sup.segments[0].movement_mode == "walking"
    assert res_sup.records[0].location_method == "hmm_local_network"
    assert res_sup.records[1].regime == "unresolved_gap"
    assert res_sup.records[1].notes == "underground_or_unrouted_rapid_gap"

    # 4. Smart Trajectory-Tube Sub-Network Downloader reduces diagonal Overpass area by >74% anywhere!
    proj_m = MetricProjector(40.4168, -3.7038)  # Madrid, Spain
    diag_positions = []
    for i in range(41):
        la, lo = proj_m.to_wgs84(100.0 * i, 100.0 * i)  # 5.66 km diagonal walk
        diag_positions.append(PositionRecord(i + 1, 2000.0 + i * 75.0, "2026-03-01 12:00:00", la, lo, 7.0))

    bboxes = compute_corridor_bboxes(diag_positions, proj_m)
    assert 2 <= len(bboxes) <= 10
    lats_all = [p.latitude for p in diag_positions]
    lons_all = [p.longitude for p in diag_positions]
    outer_area = (max(lats_all) - min(lats_all) + 0.004) * (max(lons_all) - min(lons_all) + 0.004)
    tube_area = sum((b[2] - b[0]) * (b[3] - b[1]) for b in bboxes)
    union_tube_area = float(unary_union([shp_box(b[1], b[0], b[3], b[2]) for b in bboxes]).area)
    assert union_tube_area < 0.28 * outer_area
    assert tube_area < 0.34 * outer_area
    for p in diag_positions:
        assert any(b[0] <= p.latitude <= b[2] and b[1] <= p.longitude <= b[3] for b in bboxes)

    need_rail_walk, need_mw_walk = _detect_needed_network_classes(diag_positions, proj_m, None)
    assert need_rail_walk is False and need_mw_walk is False
    assert '"railway"' not in build_overpass_ql(bboxes, include_railways=need_rail_walk)

    fast_pos = [
        PositionRecord(1, 3000.0, "2026-03-01 13:00:00", *proj_m.to_wgs84(0.0, 0.0), 10.0),
        PositionRecord(2, 3045.0, "2026-03-01 13:00:45", *proj_m.to_wgs84(900.0, 600.0), 15.0),
    ]
    need_rail_fast, _ = _detect_needed_network_classes(fast_pos, proj_m, None)
    assert need_rail_fast is True
    assert '"railway"' in build_overpass_ql(bboxes[:1], include_railways=need_rail_fast)


def test_multi_campaign_position_scoping_and_full_corridor_coverage() -> None:
    """Ensure multi-month GNSS tracks scope cleanly to the active measure window and 0 corridors drop."""
    from environmental_data_interpolator.core.geodesy import MetricProjector
    from environmental_data_interpolator.core.osm_fetcher import (
        _bbox_is_covered_by_ways,
        compute_corridor_bboxes,
    )

    proj_rome = MetricProjector(41.9028, 12.4964)  # Rome, Italy (EPSG:32633)
    # Build 30 dispersed sub-corridors across a 6x6 km city grid with max_boxes=8:
    # hierarchical minimum-added-area agglomeration must cover 100% of points in <=8 boxes!
    city_pts = []
    idx_p = 1
    for gx in range(6):
        for gy in range(5):
            la, lo = proj_rome.to_wgs84(gx * 900.0, gy * 900.0)
            city_pts.append(
                PositionRecord(idx_p, 10000.0 + idx_p * 120.0, "2026-06-10 10:00:00", la, lo, 8.0)
            )
            idx_p += 1
    c_boxes = compute_corridor_bboxes(
        city_pts,
        proj_rome,
        transit_leg_indices=list(range(len(city_pts) - 1)),
        max_boxes=8,
    )
    assert 1 <= len(c_boxes) <= 8
    for pt in city_pts:
        assert any(b[0] <= pt.latitude <= b[2] and b[1] <= pt.longitude <= b[3] for b in c_boxes)

    # 4-quadrant cache coverage check rejects partial single-corner cache overlap on large boxes
    big_box = (45.0680, 7.6650, 45.0850, 7.6950)
    west_only_ways = [
        {"osm_id": str(i), "coords": [[7.6690, 45.0700 + i * 0.0002], [7.6700, 45.0705 + i * 0.0002]]}
        for i in range(12)
    ]
    assert _bbox_is_covered_by_ways(big_box, west_only_ways, min_ways=8) is False

    # Multi-month GNSS track (Turin in Jan + Rome in June): scoping picks Rome EPSG:32633 and 0 Jan segments!
    t_jan = 1736000000.0
    t_jun = 1749550000.0
    pos_multi = [
        PositionRecord(1, t_jan, "2025-01-04 14:13:20", 45.0700, 7.6800, 8.0),
        PositionRecord(2, t_jan + 60.0, "2025-01-04 14:14:20", 45.0710, 7.6815, 8.0),
        PositionRecord(3, t_jan + 120.0, "2025-01-04 14:15:20", 45.0720, 7.6830, 8.0),
        PositionRecord(4, t_jan + 180.0, "2025-01-04 14:16:20", 45.0730, 7.6845, 8.0),
        PositionRecord(5, t_jan + 240.0, "2025-01-04 14:17:20", 45.0740, 7.6860, 8.0),
        PositionRecord(6, t_jun, "2025-06-10 10:33:20", 41.9000, 12.4950, 8.0),
        PositionRecord(7, t_jun + 60.0, "2025-06-10 10:34:20", 41.9008, 12.4960, 8.0),
        PositionRecord(8, t_jun + 120.0, "2025-06-10 10:35:20", 41.9016, 12.4970, 8.0),
        PositionRecord(9, t_jun + 180.0, "2025-06-10 10:36:20", 41.9024, 12.4980, 8.0),
    ]
    meas_rome = [
        MeasureRecord(1, t_jun + 30.0, "2025-06-10 10:33:50", {"NO2 (ppb)": "24"}, {"NO2 (ppb)": 24.0}),
        MeasureRecord(2, t_jun + 90.0, "2025-06-10 10:34:50", {"NO2 (ppb)": "28"}, {"NO2 (ppb)": 28.0}),
    ]
    res_scoped = MergeEngine.merge(
        meas_rome,
        pos_multi,
        ["NO2 (ppb)"],
        options=EngineOptions(smart_autopilot=True, auto_fetch_osm_streets=False),
    )
    assert res_scoped.diagnostics.detected_projected_epsg == 32633
    assert all(seg.start_timestamp >= t_jun - 3600.0 for seg in res_scoped.segments)
    assert all(r.latitude is not None and 41.89 <= r.latitude <= 41.91 for r in res_scoped.records)


def test_v120_cellular_multipath_edge_cases_and_indoor_subway_hygiene() -> None:
    """Verify v1.2.0 fixes for 2-fix cellular plateaus, repeated cell-tower latches, and indoor ways."""
    from environmental_data_interpolator.core.filters import filter_multipath_outliers
    from environmental_data_interpolator.core.geodesy import MetricProjector
    from environmental_data_interpolator.core.osm_fetcher import (
        build_road_layer_from_ways,
        parse_overpass_ways_payload,
    )

    proj = MetricProjector(45.0650, 7.6700)

    # 1. 2-point short-plateau cellular ping-pong (Screenshot 1) + repeated cell-tower latch (Screenshots 2 & 5)
    t0 = 1771600000.0
    pts_raw = [
        PositionRecord(1, t0, "2026-02-20 12:00:00", *proj.to_wgs84(0.0, 0.0), 8.0),
        PositionRecord(2, t0 + 45.0, "2026-02-20 12:00:45", *proj.to_wgs84(240.0, 5.0), 12.0),
        PositionRecord(3, t0 + 57.0, "2026-02-20 12:00:57", *proj.to_wgs84(210.0, 15.0), 12.0),
        PositionRecord(4, t0 + 89.0, "2026-02-20 12:01:29", *proj.to_wgs84(12.0, 8.0), 8.0),
        # Real northward progression interrupted twice by identical cell-tower centroid (180, 420)
        PositionRecord(5, t0 + 200.0, "2026-02-20 12:03:20", *proj.to_wgs84(12.0, 100.0), 8.0),
        PositionRecord(6, t0 + 260.0, "2026-02-20 12:04:20", *proj.to_wgs84(180.0, 420.0), 8.0),
        PositionRecord(7, t0 + 300.0, "2026-02-20 12:05:00", *proj.to_wgs84(15.0, 320.0), 8.0),
        PositionRecord(8, t0 + 360.0, "2026-02-20 12:06:00", *proj.to_wgs84(18.0, 560.0), 8.0),
        PositionRecord(9, t0 + 415.0, "2026-02-20 12:06:55", *proj.to_wgs84(180.0, 420.0), 8.0),
        PositionRecord(10, t0 + 475.0, "2026-02-20 12:07:55", *proj.to_wgs84(20.0, 820.0), 8.0),
    ]
    en_raw = proj.to_metric_many([p.latitude for p in pts_raw], [p.longitude for p in pts_raw])
    clean_p, out_p, _ = filter_multipath_outliers(
        pts_raw, en_raw, EngineOptions(smart_autopilot=True)
    )
    flagged_rows = {p.source_row for p in out_p}
    assert {2, 3, 6, 9}.issubset(flagged_rows)
    assert {1, 4, 5, 7, 8, 10}.issubset({p.source_row for p in clean_p})

    # 2. parse_overpass_ways_payload excludes indoor mall/station corridors and platforms (Screenshot 3)
    mock_overpass = json.dumps(
        {
            "elements": [
                {
                    "type": "way",
                    "id": 901,
                    "tags": {"highway": "footway", "indoor": "yes"},
                    "geometry": [{"lon": 7.677, "lat": 45.062}, {"lon": 7.678, "lat": 45.061}],
                },
                {
                    "type": "way",
                    "id": 902,
                    "tags": {"highway": "footway", "railway": "platform"},
                    "geometry": [{"lon": 7.677, "lat": 45.062}, {"lon": 7.678, "lat": 45.061}],
                },
                {
                    "type": "way",
                    "id": 903,
                    "tags": {"highway": "primary", "name": "Corso Vittorio Emanuele II"},
                    "geometry": [
                        {"lon": proj.to_wgs84(0.0, 0.0)[1], "lat": proj.to_wgs84(0.0, 0.0)[0]},
                        {"lon": proj.to_wgs84(1200.0, 0.0)[1], "lat": proj.to_wgs84(1200.0, 0.0)[0]},
                    ],
                },
                {
                    "type": "way",
                    "id": 904,
                    "tags": {"railway": "subway", "tunnel": "yes", "name": "Metro M1"},
                    "geometry": [
                        {"lon": proj.to_wgs84(1200.0, 0.0)[1], "lat": proj.to_wgs84(1200.0, 0.0)[0]},
                        {"lon": proj.to_wgs84(1600.0, 350.0)[1], "lat": proj.to_wgs84(1600.0, 350.0)[0]},
                        {"lon": proj.to_wgs84(2200.0, 700.0)[1], "lat": proj.to_wgs84(2200.0, 700.0)[0]},
                    ],
                },
            ]
        }
    ).encode("utf-8")
    parsed_ways = parse_overpass_ways_payload(mock_overpass)
    assert [w["osm_id"] for w in parsed_ways] == ["903", "904"]

    # 3. Multimodal walk -> vehicle boarding split (Screenshot 4) + underground subway zero-surface-dot rule
    road_lyr = build_road_layer_from_ways(parsed_ways)
    tb = 1771700000.0
    pos_mm = [
        PositionRecord(1, tb, "2026-02-21 10:00:00", *proj.to_wgs84(20.0, 2.0), 7.0),
        PositionRecord(2, tb + 70.0, "2026-02-21 10:01:10", *proj.to_wgs84(110.0, 2.0), 7.0),
        PositionRecord(3, tb + 140.0, "2026-02-21 10:02:20", *proj.to_wgs84(200.0, 2.0), 7.0),
        PositionRecord(4, tb + 210.0, "2026-02-21 10:03:30", *proj.to_wgs84(290.0, 2.0), 7.0),
        # Immediate vehicle boarding at 8.0 m/s along Corso Vittorio without a 3-min stay break!
        PositionRecord(5, tb + 240.0, "2026-02-21 10:04:00", *proj.to_wgs84(530.0, 2.0), 8.0),
        PositionRecord(6, tb + 320.0, "2026-02-21 10:05:20", *proj.to_wgs84(1190.0, 2.0), 8.0),
        # Underground Metro M1 ride (1,220m curved tunnel in 85s)
        PositionRecord(7, tb + 405.0, "2026-02-21 10:06:45", *proj.to_wgs84(2195.0, 695.0), 14.0),
    ]
    meas_mm = [
        MeasureRecord(1, tb + 280.0, "2026-02-21 10:04:40", {"NO2": "30"}, {"NO2": 30.0}),
        MeasureRecord(2, tb + 360.0, "2026-02-21 10:06:00", {"NO2": "25"}, {"NO2": 25.0}),
    ]
    res_mm = MergeEngine.merge(
        meas_mm,
        pos_mm,
        ["NO2"],
        options=EngineOptions(
            interpolation_method="offline_hmm_network",
            smart_autopilot=True,
            prefer_network=True,
        ),
        road_layer=road_lyr,
    )
    assert res_mm.records[0].location_method == "hmm_local_network"
    assert res_mm.records[1].latitude is None
    assert res_mm.records[1].notes == "underground_subway_tunnel_no_surface_gnss"
    assert any(s.location_method == "hmm_rail_underground" for s in res_mm.segments)
    assert all(s.location_method != "turn_damped_pchip" for s in res_mm.segments)
