# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M4 Tests: Modular <450-Line DockWidget, 6 Tabs, QSettings, Layer Liveness & Chart Fallback."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import zipfile

import pytest
from qgis.core import QgsApplication, QgsProject
from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtGui import QImage, QPainter

from environmental_data_interpolator.analytics import charts as charts_mod
from environmental_data_interpolator.analytics.charts import CHART_KINDS, CHART_THEMES
from environmental_data_interpolator.gui.dock_widget import EnvDataInterpolatorDock
from environmental_data_interpolator.gui.widgets import chart_canvas as canvas_mod

PKG_ROOT = Path(__file__).resolve().parents[1] / "environmental_data_interpolator"
GUI_DOCK_FILE = PKG_ROOT / "gui" / "dock_widget.py"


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


def _make_isolated_settings(tmp_path: Path, name: str = "edi_settings.ini") -> QSettings:
    ini_path = tmp_path / name
    return QSettings(str(ini_path), QSettings.Format.IniFormat)


def test_modular_dock_line_budget_tab_order_and_zero_tmp_branding(tmp_path: Path) -> None:
    line_count = len(GUI_DOCK_FILE.read_text(encoding="utf-8").splitlines())
    assert line_count < 450, f"gui/dock_widget.py has {line_count} lines (must be < 450)"

    settings = _make_isolated_settings(tmp_path)
    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert Path(dock.plugin_dir).resolve() == PKG_ROOT.resolve()
        assert dock.tabs.count() == 6
        expected_titles = ["Input", "Merge", "QGIS", "Charts", "Map", "Info"]
        actual_titles = [dock.tabs.tabText(i) for i in range(6)]
        assert actual_titles == expected_titles
        for i in range(6):
            assert len(dock.tabs.tabToolTip(i).strip()) >= 10

        # Render vector BrandRibbonBanner and BrandedProgressBar onto QImage (zero /tmp files)
        banner_img = QImage(520, 88, QImage.Format.Format_ARGB32_Premultiplied)
        dock.brand_banner.resize(520, 88)
        painter = QPainter(banner_img)
        dock.brand_banner.render(painter)
        painter.end()
        assert not banner_img.isNull()

        dock.merge_progress_bar.resize(320, 28)
        dock.merge_progress_bar.setValue(64)
        bar_img = QImage(320, 28, QImage.Format.Format_ARGB32_Premultiplied)
        p2 = QPainter(bar_img)
        dock.merge_progress_bar.render(p2)
        p2.end()
        assert not bar_img.isNull()
        assert "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)" in dock.about_browser.toPlainText()
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_qsettings_roundtrip_and_startup_basemap_preservation(tmp_path: Path) -> None:
    settings = _make_isolated_settings(tmp_path, "roundtrip.ini")
    pfx = EnvDataInterpolatorDock.SETTINGS_PREFIX

    # Seed transient keys (must be purged) + user's saved basemap_name + legacy & M4 keys
    settings.setValue(f"{pfx}/measures_path", "/stale/measures.csv")
    settings.setValue(f"{pfx}/positions_path", "/stale/positions.csv")
    settings.setValue(f"{pfx}/kml_path", "/stale/track.kml")
    settings.setValue(f"{pfx}/basemap_name", "OpenTopoMap")
    settings.setValue(f"{pfx}/chart_watermark_text", "Custom Lab Attribution")
    settings.setValue(f"{pfx}/chart_watermark_enabled", False)
    settings.setValue(f"{pfx}/chart_watermark_plume", False)
    settings.setValue(f"{pfx}/chart_style", "Journal Publication")
    settings.setValue(f"{pfx}/routing_provider", "Local QGIS Road Layer")
    settings.setValue(f"{pfx}/routing_url", "https://routing.openstreetmap.de")
    settings.setValue(f"{pfx}/routing_linear_fallback", True)
    settings.setValue(f"{pfx}/auto_add_basemap", True)
    settings.setValue(f"{pfx}/auto_project_layers", False)
    settings.setValue(f"{pfx}/set_project_crs", True)
    settings.setValue(f"{pfx}/color_ramp", "Plasma")
    settings.setValue(f"{pfx}/classification_method", "Natural Breaks")
    settings.setValue(f"{pfx}/class_count", 9)
    settings.setValue(f"{pfx}/map_title", "Turin Urban Campaign")
    settings.setValue(f"{pfx}/map_subtitle", "NO2 & PM2.5 Street Reconstruction")
    settings.setValue(f"{pfx}/exact_match_seconds", 8.5)
    settings.setValue(f"{pfx}/dwell_radius_m", 42.0)
    settings.setValue(f"{pfx}/dwell_min_seconds", 240.0)
    settings.setValue(f"{pfx}/max_dwell_gap_seconds", 5400.0)
    settings.setValue(f"{pfx}/max_interpolation_gap_seconds", 1200.0)
    settings.setValue(f"{pfx}/interpolation_method", "kalman_rts")

    dock1 = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert settings.value(f"{pfx}/measures_path") is None
        assert settings.value(f"{pfx}/positions_path") is None
        assert settings.value(f"{pfx}/kml_path") is None
        assert dock1.measures_path_edit.text() == ""
        assert dock1.positions_path_edit.text() == ""
        assert dock1.kml_path_edit.text() == ""

        # Startup MUST NEVER overwrite basemap_name with 'Carto Light' or inject basemap layers
        assert dock1.basemap_combo.currentText() == "OpenTopoMap"
        assert settings.value(f"{pfx}/basemap_name") == "OpenTopoMap"
        assert len(QgsProject.instance().mapLayers()) == 0

        assert dock1.chart_watermark_text_edit.text() == "Custom Lab Attribution"
        assert dock1.chart_watermark_check.isChecked() is False
        assert dock1.chart_watermark_plume_check.isChecked() is False
        assert dock1.chart_style_combo.currentText() == "Journal Publication"
        assert dock1.routing_combo.currentText() == "Local QGIS Road Layer"
        assert dock1.osrm_url_edit.text() == "https://routing.openstreetmap.de"
        assert dock1.linear_fallback_check.isChecked() is True
        assert dock1.auto_add_basemap_check.isChecked() is True
        assert dock1.auto_project_check.isChecked() is False
        assert dock1.set_project_crs_check.isChecked() is True
        assert dock1.color_ramp_combo.currentText() == "Plasma"
        assert dock1.classification_combo.currentText() == "Natural Breaks"
        assert dock1.class_count_spin.value() == 9
        assert dock1.map_title_edit.text() == "Turin Urban Campaign"
        assert dock1.map_subtitle_edit.text() == "NO2 & PM2.5 Street Reconstruction"
        assert dock1.exact_match_seconds_spin.value() == pytest.approx(8.5)
        assert dock1.dwell_radius_spin.value() == pytest.approx(42.0)
        assert dock1.dwell_min_seconds_spin.value() == pytest.approx(240.0)
        assert dock1.max_dwell_gap_seconds_spin.value() == pytest.approx(5400.0)
        assert dock1.max_interpolation_gap_seconds_spin.value() == pytest.approx(1200.0)
        assert dock1.merge_panel.selected_interpolation_method() == "kalman_rts"

        # Mutate widgets and confirm live persistence into QSettings
        dock1.basemap_combo.setCurrentText("Esri World Light Gray Canvas")
        dock1.dwell_radius_spin.setValue(35.0)
        dock1.merge_panel.set_interpolation_method("turn_damped_pchip")
    finally:
        dock1.cleanup()
        dock1.deleteLater()

    dock2 = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert dock2.basemap_combo.currentText() == "Esri World Light Gray Canvas"
        assert dock2.dwell_radius_spin.value() == pytest.approx(35.0)
        assert dock2.merge_panel.selected_interpolation_method() == "turn_damped_pchip"
    finally:
        dock2.cleanup()
        dock2.deleteLater()


def test_sample_data_safe_export_dir_deleted_layer_safety_and_exports(
    tmp_path: Path,
) -> None:
    QgsProject.instance().clear()
    QgsProject.instance().setPresetHomePath(str(tmp_path))
    settings = _make_isolated_settings(tmp_path, "workflow.ini")
    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert dock._load_sample_data() is True
        assert len(dock.measure_records) == 7147
        assert len(dock.position_records) == 1666
        assert dock.detected_crs is not None
        assert dock.detected_crs.authid() == "EPSG:32632"

        # Export dir must NEVER resolve inside plugin_dir even when sample CSVs are loaded
        safe_dir = Path(dock._default_export_dir()).resolve()
        assert not safe_dir.is_relative_to(PKG_ROOT.resolve())
        assert safe_dir == tmp_path.resolve()

        # Run async background QgsTask merge on compact subset for fast full-export verification,
        # after verifying full sample loaded 7,147 / 1,666 cleanly
        dock.measure_records = dock.measure_records[:160]
        dock.position_records = dock.position_records[:90]
        task = dock._run_merge()
        assert task is not None
        assert dock.wait_for_active_task(timeout_ms=25000) is True
        assert dock.merge_result is not None
        assert len(dock.merge_result.records) == 160

        cv_rep = dock.run_cross_validation_sync()
        assert cv_rep is not None
        assert len(cv_rep.metrics) > 0

        # Build 6-layer bundle & apply symbology
        bundle = dock._build_layers_bundle()
        assert bundle is not None
        assert len(bundle.all_layers()) == 6
        assert dock.merged_layer is not None
        assert dock._apply_symbology() is True

        # Delete points & routes layers from QgsProject -> verify zero RuntimeError on deleted C++
        pts_id = bundle.points_layer.id()  # type: ignore[union-attr]
        rts_id = bundle.routes_layer.id()  # type: ignore[union-attr]
        QgsProject.instance().removeMapLayer(pts_id)
        QgsProject.instance().removeMapLayer(rts_id)
        assert dock.merged_layer is None
        assert dock.route_layer is None
        assert dock._apply_symbology() is False

        # Export CSV, GeoJSON, GPKG, Charts (PNG/SVG/PDF/ZIP), HTML5 report, and Maps (PNG/PDF/SVG/ZIP)
        csv_out = dock._export_csv(tmp_path / "out_merged.csv")
        pts_gj = dock._export_geojson(tmp_path / "out_points.geojson", layer_kind="points")
        rts_gj = dock._export_geojson(tmp_path / "out_routes.geojson", layer_kind="routes")
        unc_gj = dock._export_geojson(tmp_path / "out_unc.geojson", layer_kind="uncertainty")
        gpkg_out = dock._export_gpkg(tmp_path / "out_traj.gpkg")

        c_png = dock._export_chart_png(tmp_path / "chart.png")
        c_svg = dock._export_chart_svg(tmp_path / "chart.svg")
        c_pdf = dock._export_chart_pdf(tmp_path / "chart.pdf")
        c_zip_path = tmp_path / "all_charts.zip"
        c_zip_n = dock._export_all_charts_zip(c_zip_path)
        html_out = dock._export_html_report(tmp_path / "report.html")

        dock.export_dpi_spin.setValue(96)
        m_png = dock._export_map_png(tmp_path / "map.png")
        m_pdf = dock._export_map_pdf(tmp_path / "map.pdf")
        m_svg = dock._export_map_svg(tmp_path / "map.svg")
        m_zip_path = tmp_path / "all_maps.zip"
        m_zip_n = dock._export_all_maps_zip(m_zip_path)

        for fpath in (
            csv_out, pts_gj, rts_gj, unc_gj, gpkg_out,
            c_png, c_svg, c_pdf, c_zip_path, html_out,
            m_png, m_pdf, m_svg, m_zip_path,
        ):
            assert fpath is not None
            assert Path(fpath).is_file() and Path(fpath).stat().st_size > 0

        assert isinstance(c_zip_n, int) and c_zip_n >= 5
        assert isinstance(m_zip_n, int) and m_zip_n >= 1
        pts_doc = json.loads(Path(pts_gj).read_text(encoding="utf-8"))  # type: ignore[arg-type]
        assert pts_doc["type"] == "FeatureCollection"
        with zipfile.ZipFile(c_zip_path, "r") as zf:
            assert len(zf.namelist()) == c_zip_n
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()
        QgsProject.instance().setPresetHomePath("")


def test_stock_qgis_pure_qt_chart_canvas_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(charts_mod, "MATPLOTLIB_AVAILABLE", False)
    monkeypatch.setattr(canvas_mod, "MATPLOTLIB_AVAILABLE", False)

    settings = _make_isolated_settings(tmp_path, "fallback_charts.ini")
    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert dock._load_sample_data() is True
        dock.measure_records = dock.measure_records[:120]
        dock.position_records = dock.position_records[:70]
        res = dock.run_merge_sync()
        assert res is not None
        dock.run_cross_validation_sync()

        for idx, kind in enumerate(CHART_KINDS):
            theme = CHART_THEMES[idx % len(CHART_THEMES)]
            dock.charts_panel.set_chart_kind(kind)
            dock.chart_style_combo.setCurrentText(theme)
            dock._refresh_chart()

            assert dock.chart_view.backend_mode() == "svg_qpainter"
            svg_txt = dock.chart_view.svg_markup()
            assert "<svg" in svg_txt
            assert "QtCharts is not available" not in svg_txt
            assert "fallback chart" not in svg_txt.lower()

            qimg = dock.chart_view.render_qimage(width=800, height=460, dpi=120)
            assert not qimg.isNull()
            assert qimg.width() == 800 and qimg.height() == 460
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_corrupted_qsettings_coercion_and_legacy_osrm_sanitization(tmp_path: Path) -> None:
    from qgis.PyQt.QtWidgets import QFileDialog

    _ = QFileDialog
    settings = _make_isolated_settings(tmp_path, "corrupted_settings.ini")
    pfx = EnvDataInterpolatorDock.SETTINGS_PREFIX

    settings.setValue(f"{pfx}/exact_match_seconds", "not_a_float")
    settings.setValue(f"{pfx}/dwell_radius_m", "")
    settings.setValue(f"{pfx}/dwell_min_seconds", "nan")
    settings.setValue(f"{pfx}/max_dwell_gap_seconds", "inf")
    settings.setValue(f"{pfx}/max_interpolation_gap_seconds", "-inf")
    settings.setValue(f"{pfx}/class_count", "not_an_int")
    settings.setValue(f"{pfx}/routing_url", None)
    settings.setValue(f"{pfx}/chart_watermark_text", None)
    settings.setValue(f"{pfx}/map_title", None)
    settings.setValue(f"{pfx}/map_subtitle", None)

    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert dock.exact_match_seconds_spin.value() == pytest.approx(5.0)
        assert dock.dwell_radius_spin.value() == pytest.approx(30.0)
        assert dock.dwell_min_seconds_spin.value() == pytest.approx(180.0)
        assert dock.max_dwell_gap_seconds_spin.value() == pytest.approx(3600.0)
        assert dock.max_interpolation_gap_seconds_spin.value() == pytest.approx(1800.0)
        assert dock.class_count_spin.value() == 7
        assert dock.osrm_url_edit.text() == ""
        assert dock.chart_watermark_text_edit.text() == "Behzad Chaharbakhsh"
        assert dock.map_title_edit.text() == "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"
        assert dock.map_subtitle_edit.text() != "None"
    finally:
        dock.cleanup()
        dock.deleteLater()

    legacy_osrm_settings = _make_isolated_settings(tmp_path, "legacy_osrm.ini")
    legacy_demo_url = "https://router." + "project-osrm.org/route/v1/driving"
    legacy_osrm_settings.setValue(f"{pfx}/routing_url", legacy_demo_url)
    legacy_osrm_settings.setValue(f"{pfx}/routing_provider", "Online OSRM Service")

    dock_osrm = EnvDataInterpolatorDock(object(), settings=legacy_osrm_settings)
    try:
        assert dock_osrm.osrm_url_edit.text() == ""
        assert legacy_osrm_settings.value(f"{pfx}/routing_url") == ""
        opts = dock_osrm.build_engine_options()
        assert "project-osrm.org" not in opts.osrm_base_url
    finally:
        dock_osrm.cleanup()
        dock_osrm.deleteLater()


def test_direct_gui_exports_block_plugin_dir_writes_across_all_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qgis.PyQt.QtWidgets import QFileDialog

    QgsProject.instance().clear()
    fake_plugin = tmp_path / "fake_plugin_root"
    fake_plugin.mkdir(parents=True, exist_ok=True)
    sibling_dir = tmp_path / "outside_dir"
    sibling_dir.mkdir(parents=True, exist_ok=True)
    symlink_into_plugin = tmp_path / "symlink_to_plugin"
    symlink_into_plugin.symlink_to(fake_plugin, target_is_directory=True)

    settings = _make_isolated_settings(tmp_path, "guard_exports.ini")
    dock = EnvDataInterpolatorDock(object(), settings=settings)
    try:
        assert dock._load_sample_data() is True
        dock.measure_records = dock.measure_records[:60]
        dock.position_records = dock.position_records[:40]
        assert dock.run_merge_sync() is not None

        # Point dock.plugin_dir to isolated fake_plugin directory and snapshot contents
        dock.plugin_dir = str(fake_plugin)

        explicit_calls = [
            lambda p: dock._export_csv(p / "evil.csv"),
            lambda p: dock._export_geojson(p / "evil.geojson", layer_kind="points"),
            lambda p: dock._build_layers_bundle(gpkg_path=p / "evil_bundle.gpkg"),
            lambda p: dock._export_gpkg(p / "evil.gpkg"),
            lambda p: dock._export_chart_png(p / "evil.png"),
            lambda p: dock._export_chart_svg(p / "evil.svg"),
            lambda p: dock._export_chart_pdf(p / "evil.pdf"),
            lambda p: dock._export_all_charts_zip(p / "evil_charts.zip"),
            lambda p: dock._export_all_charts_zip_to_path(p / "evil_charts2.zip"),
            lambda p: dock._export_html_report(p / "evil.html"),
            lambda p: dock._export_map_png(p / "nested" / "evil_map.png"),
            lambda p: dock._export_map_pdf(p / "evil_map.pdf"),
            lambda p: dock._export_map_svg(p / "evil_map.svg"),
            lambda p: dock._export_all_maps_zip(p / "evil_maps.zip"),
            lambda p: dock._export_all_maps_zip_to_path(p / "evil_maps2.zip"),
        ]

        path_bases = [
            fake_plugin,
            sibling_dir / ".." / "fake_plugin_root",
            symlink_into_plugin,
        ]
        for base in path_bases:
            for call_fn in explicit_calls:
                dock.last_error = ""
                with pytest.raises(ValueError, match="Refusing to write"):
                    call_fn(base)
                assert "Refusing to write" in dock.last_error

        # Interactive UI field & QFileDialog paths must notify error & return None/0 cleanly
        dock.gpkg_path_edit.setText(str(fake_plugin / "typed_ui.gpkg"))
        dock.gpkg_persist_check.setChecked(True)
        dock.last_error = ""
        assert dock._build_layers_bundle() is None
        assert "Refusing to write" in dock.last_error
        dock.last_error = ""
        assert dock._export_gpkg() is None
        assert "Refusing to write" in dock.last_error
        dock.gpkg_persist_check.setChecked(False)
        dock.gpkg_path_edit.clear()

        monkeypatch.setattr(
            QFileDialog,
            "getSaveFileName",
            lambda *_a, **_kw: (str(fake_plugin / "dialog_target.out"), "All (*)"),
        )
        assert dock._export_csv() is None
        assert dock._export_geojson() is None
        assert dock._export_gpkg() is None
        assert dock._export_chart_png() is None
        assert dock._export_all_charts_zip() == 0
        assert dock._export_html_report() is None
        assert dock._export_map_png() is None
        assert dock._export_all_maps_zip() == 0

        # Confirm ZERO files or subdirectories were created inside fake_plugin
        assert list(fake_plugin.iterdir()) == []
    finally:
        dock.cleanup()
        dock.deleteLater()
        QgsProject.instance().clear()


def test_hostile_basemap_and_extreme_numeric_qsettings_never_crash_or_overflow(
    tmp_path: Path,
) -> None:
    from environmental_data_interpolator.cartography.basemaps import BASEMAP_PRESETS

    QgsProject.instance().clear()
    pfx = EnvDataInterpolatorDock.SETTINGS_PREFIX

    basemap_cases = [
        ("", "Positron Light (OSM Street-Level)"),
        ("   ", "Positron Light (OSM Street-Level)"),
        ("carto light", "Positron Light (OSM Street-Level)"),
        ("CartoDB Positron", "Positron Light (OSM Street-Level)"),
        ("carto dark", "Dark Matter (OSM Street-Level Dark)"),
        ("Google Maps", "OpenStreetMap Standard"),
        ("google satellite", "Esri World Imagery"),
        ("not_a_basemap", "Positron Light (OSM Street-Level)"),
    ]
    for idx, (raw_bm, expected_bm) in enumerate(basemap_cases):
        s_bm = _make_isolated_settings(tmp_path, f"bm_case_{idx}.ini")
        s_bm.setValue(f"{pfx}/basemap_name", raw_bm)
        dock_bm = EnvDataInterpolatorDock(object(), settings=s_bm)
        try:
            assert dock_bm.basemap_combo.currentText() == expected_bm
            assert dock_bm.basemap_combo.currentText() in BASEMAP_PRESETS
            assert len(dock_bm.basemap_attribution_label.text().strip()) > 0
        finally:
            dock_bm.cleanup()
            dock_bm.deleteLater()

    # Extreme 32-bit overflow & astronomical float QSettings values
    for idx, bad_cc in enumerate(("1e100", "-1e100", "9999999999999", -9999999999999)):
        s_num = _make_isolated_settings(tmp_path, f"num_overflow_{idx}.ini")
        s_num.setValue(f"{pfx}/class_count", bad_cc)
        s_num.setValue(f"{pfx}/exact_match_seconds", "1e100")
        s_num.setValue(f"{pfx}/dwell_radius_m", "-1e100")
        s_num.setValue(f"{pfx}/dwell_min_seconds", "9999999999999")
        s_num.setValue(f"{pfx}/max_dwell_gap_seconds", "-9999999999999")
        s_num.setValue(f"{pfx}/max_interpolation_gap_seconds", "1e300")
        dock_num = EnvDataInterpolatorDock(object(), settings=s_num)
        try:
            assert dock_num.class_count_spin.value() == 7
            assert 0.5 <= dock_num.exact_match_seconds_spin.value() <= 3600.0
            assert 5.0 <= dock_num.dwell_radius_spin.value() <= 500.0
            assert 10.0 <= dock_num.dwell_min_seconds_spin.value() <= 14400.0
            assert 60.0 <= dock_num.max_dwell_gap_seconds_spin.value() <= 86400.0
            assert 30.0 <= dock_num.max_interpolation_gap_seconds_spin.value() <= 14400.0
        finally:
            dock_num.cleanup()
            dock_num.deleteLater()

    # Also verify cleared/corrupt combo text never crashes add_or_activate_basemap or map export
    s_exp = _make_isolated_settings(tmp_path, "bm_export_safe.ini")
    dock_exp = EnvDataInterpolatorDock(object(), settings=s_exp)
    try:
        assert dock_exp._load_sample_data() is True
        dock_exp.measure_records = dock_exp.measure_records[:40]
        dock_exp.position_records = dock_exp.position_records[:30]
        assert dock_exp.run_merge_sync() is not None
        dock_exp.basemap_combo.setEditable(True)
        dock_exp.basemap_combo.setEditText("unrecognized_custom_basemap_string")
        assert len(dock_exp.basemap_attribution_label.text().strip()) > 0
        dock_exp.basemap_combo.setEditText("")
        dock_exp.export_dpi_spin.setValue(96)
        map_out = dock_exp._export_map_png(tmp_path / "safe_empty_bm_map.png")
        assert map_out is not None and map_out.is_file() and map_out.stat().st_size > 0
        zip_cnt = dock_exp._export_all_maps_zip(tmp_path / "safe_empty_bm_maps.zip")
        assert zip_cnt >= 1
    finally:
        dock_exp.cleanup()
        dock_exp.deleteLater()
        QgsProject.instance().clear()
