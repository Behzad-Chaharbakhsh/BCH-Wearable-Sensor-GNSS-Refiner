# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M2 Unit & Integration Tests: Vector QgsPrintLayout Composer, PDF/SVG/PNG & Batch ZIP Export (F14)."""

from __future__ import annotations

import math
import os
from pathlib import Path
import re
import sys
import warnings
import zipfile

import pytest
from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsGeometry,
    QgsGraduatedSymbolRenderer,
    QgsLayoutItemLabel,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsLayoutItemPicture,
    QgsLayoutItemScaleBar,
    QgsLayoutItemShape,
    QgsLegendStyle,
    QgsMarkerSymbol,
    QgsPointXY,
    QgsPrintLayout,
    QgsProject,
    QgsRectangle,
    QgsSingleSymbolRenderer,
    QgsUnitTypes,
    QgsVectorLayer,
)
from qgis.PyQt.QtGui import QColor, QFont, QFontMetricsF, QImage

from environmental_data_interpolator.cartography import (
    BasemapManager,
    PrintLayoutComposer,
    apply_publication_symbology,
    build_trajectory_layers,
    export_all_field_maps_zip,
    export_publication_map,
    pick_default_target_field,
)
from environmental_data_interpolator.cartography.compat import FONT_BOLD, FONT_NORMAL
from environmental_data_interpolator.cartography.print_layout import (
    _apply_legend_style_text_format,
    _make_text_format,
)
from environmental_data_interpolator.core import (
    CrossValidator,
    EngineOptions,
    LonLat,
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


def _make_layout_test_result(field_names: list[str] | None = None) -> MergeResult:
    cols = field_names if field_names is not None else ["pm 2.5 (ug/m3)", "NO2 (ppb)"]
    records: list[MergedRecord] = []
    positions: list[PositionRecord] = []
    segments: list[TrajectorySegment] = []

    base_ts = 1_771_600_000.0
    for idx in range(16):
        ts = base_ts + idx * 15.0
        dt_utc = f"2026-02-20 09:{(idx // 4):02d}:{(idx * 15) % 60:02d}"
        lat = 45.0610 + 0.0009 * idx
        lon = 7.6560 + 0.0006 * idx
        vals = {c: f"{12.5 + idx * 2.1:.2f}" for c in cols}
        nums = {c: 12.5 + idx * 2.1 for c in cols}
        records.append(
            MergedRecord(
                source_row=idx + 1,
                timestamp=ts,
                datetime_utc=dt_utc,
                latitude=lat,
                longitude=lon,
                values=vals,
                numeric_values=nums,
                regime="exact_match" if idx % 4 == 0 else "transit_interpolated",
                location_method="exact_match" if idx % 4 == 0 else "turn_damped_pchip",
                movement_mode="walking",
                confidence_score=88,
                uncertainty_radius_95_m=19.5,
                sigma_along_m=11.0,
                sigma_cross_m=6.5,
                azimuth_deg=32.0,
                speed_mps=1.4,
                gap_seconds=15.0,
                anchor_distance_m=3.0,
                session_id=1,
                dwell_cluster_id=None,
            )
        )
        if idx % 4 == 0:
            positions.append(
                PositionRecord(
                    source_row=idx + 1,
                    timestamp=ts,
                    datetime_utc=dt_utc,
                    latitude=lat,
                    longitude=lon,
                    accuracy_m=5.5,
                    speed_mps=1.4,
                )
            )

    for idx in range(len(records) - 1):
        r0 = records[idx]
        r1 = records[idx + 1]
        assert r0.longitude is not None and r0.latitude is not None
        assert r1.longitude is not None and r1.latitude is not None
        segments.append(
            TrajectorySegment(
                segment_id=idx + 1,
                session_id=1,
                start_timestamp=r0.timestamp,
                end_timestamp=r1.timestamp,
                location_method="turn_damped_pchip",
                movement_mode="walking",
                length_m=110.0,
                duration_s=15.0,
                mean_speed_mps=1.4,
                mean_confidence=88.0,
                mean_uncertainty_m=19.5,
                coordinates=[LonLat(r0.longitude, r0.latitude), LonLat(r1.longitude, r1.latitude)],
                pollutant_means={c: float(r0.numeric_values[c] or 15.0) for c in cols},
                pollutant_maxima={c: float(r1.numeric_values[c] or 17.0) for c in cols},
            )
        )

    field_order = build_field_order(cols)
    field_types, numeric_fields = infer_field_types(records, field_order)
    return MergeResult(
        records=records,
        segments=segments,
        clean_positions=positions,
        flagged_outliers=[],
        field_order=field_order,
        numeric_fields=numeric_fields,
        field_types=field_types,
        diagnostics=MergeDiagnostics(
            total_measures_raw=len(records),
            total_measures_dedup=len(records),
            clean_positions_used=len(positions),
            multipath_outliers_flagged=3,
            resolved_count=len(records),
            interpolated_count=len(records) - len(positions),
            detected_projected_epsg=32632,
        ),
    )


def _make_sample_cv_report() -> ValidationReport:
    return ValidationReport(
        metrics=[
            MethodValidationMetrics(
                method="turn_damped_pchip",
                holdout_mode="block_60s",
                n_evaluated=24,
                mean_error_m=11.2,
                median_error_m=8.4,
                p90_error_m=21.5,
                max_error_m=34.0,
                rmse_m=13.6,
                improvement_vs_legacy_pct=62.5,
                empirical_coverage_95=0.958,
            )
        ],
        best_method="turn_damped_pchip",
        best_median_error_m=8.4,
        best_rmse_m=13.6,
        legacy_median_error_m=22.4,
        legacy_rmse_m=36.1,
        per_point_errors={"turn_damped_pchip": [6.0, 8.4, 12.1]},
        summary_text="Turn-Damped PCHIP improved median error by 62.5%.",
    )


def test_layout_anatomy_zero_cropping_legend_pruning_and_cv_card(tmp_path: Path) -> None:
    res = _make_layout_test_result()
    cv = _make_sample_cv_report()

    spark_svg = tmp_path / "sparkline.svg"
    spark_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 60">'
        '<polyline fill="none" stroke="#0f766e" stroke-width="2" points="5,50 80,20 160,35 235,10"/>'
        "</svg>",
        encoding="utf-8",
    )

    proj = QgsProject()
    try:
        # Add an unrelated project layer AND a web basemap to verify legend pruning!
        unrelated = QgsVectorLayer("Point?crs=EPSG:4326", "Unrelated Survey Layer", "memory")
        proj.addMapLayer(unrelated)
        BasemapManager.add_or_activate_basemap(proj, "Positron Light (OSM Street-Level)")

        bundle = build_trajectory_layers(
            result=res,
            project=proj,
            surface_mode="hex_grid",
            target_field="pm 2.5 (ug/m3)",
            cell_size_m=45.0,
        )

        # Compute union extent across visible bundle layers (uncertainty_layer hidden by default)
        visible_bundle_layers = [
            lyr for lyr in bundle.all_layers() if lyr is not bundle.uncertainty_layer
        ]
        union_ext: QgsRectangle | None = None
        for lyr in visible_bundle_layers:
            if union_ext is None:
                union_ext = QgsRectangle(lyr.extent())
            else:
                union_ext.combineExtentWith(lyr.extent())
        assert union_ext is not None

        composer = PrintLayoutComposer()
        layout = composer.build_publication_layout(
            project=proj,
            bundle=bundle,
            result=res,
            field_name="pm 2.5 (ug/m3)",
            # Regression check: legacy suppressed title when equal to plugin name!
            title="Environmental Data Interpolator by BCH",
            subtitle="Turin Validation Walk",
            page_size="A4",
            orientation="landscape",
            cv_report=cv,
            sparkline_svg_path=spark_svg,
        )

        items = layout.items()
        maps = [it for it in items if isinstance(it, QgsLayoutItemMap)]
        legends = [it for it in items if isinstance(it, QgsLayoutItemLegend)]
        scalebars = [it for it in items if isinstance(it, QgsLayoutItemScaleBar)]
        pictures = [it for it in items if isinstance(it, QgsLayoutItemPicture)]
        labels = [it for it in items if isinstance(it, QgsLayoutItemLabel)]

        assert len(maps) == 1
        assert len(legends) == 1
        assert len(scalebars) == 1
        assert len(pictures) == 3  # bch_icon.svg + north_arrow.svg + sparkline.svg

        map_item = maps[0]
        # V13 regression guard: 0% cropping! Map extent MUST contain 100% of union_ext!
        m_ext = map_item.extent()
        assert m_ext.xMinimum() <= union_ext.xMinimum() + 1e-9
        assert m_ext.xMaximum() >= union_ext.xMaximum() - 1e-9
        assert m_ext.yMinimum() <= union_ext.yMinimum() + 1e-9
        assert m_ext.yMaximum() >= union_ext.yMaximum() - 1e-9

        # Exterior graticule enabled
        grid = map_item.grid()
        assert grid.enabled() is True
        assert grid.annotationEnabled() is True

        # North arrow linked to map_item
        linked_pics = [p for p in pictures if p.linkedMap() == map_item]
        assert len(linked_pics) == 1

        # Legend excludes web basemaps, unrelated layers, and default-hidden uncertainty ellipses
        legend = legends[0]
        assert legend.autoUpdateModel() is False
        legend_layer_ids = set(legend.model().rootGroup().findLayerIds())
        visible_bundle_ids = {lyr.id() for lyr in visible_bundle_layers}
        assert legend_layer_ids == visible_bundle_ids
        assert bundle.uncertainty_layer is not None
        assert bundle.uncertainty_layer.id() not in legend_layer_ids
        assert unrelated.id() not in legend_layer_ids
        assert bundle.points_layer.name().startswith("Sensor Measurements")

        # Labels include unsuppressed title, CV accuracy stats, and OSM + GPL attribution
        all_label_text = "\n".join(lbl.text() for lbl in labels)
        assert (
            "Environmental Data Interpolator by BCH" in all_label_text
            or "BCH Wearable & Mobile Sensor" in all_label_text
        )
        assert "Turin Validation Walk" in all_label_text
        assert "CV Best (turn_damped_pchip)" in all_label_text
        assert "62.5%" in all_label_text
        assert "OpenStreetMap contributors" in all_label_text
        assert "GPL-3.0-or-later" in all_label_text
    finally:
        proj.clear()


def test_vector_pdf_svg_and_300dpi_png_across_a4_a3_plates(tmp_path: Path) -> None:
    res = _make_layout_test_result()
    proj = QgsProject()
    try:
        # Offline mode so vector PDF & SVG contain 100% pure vector primitives (zero raster tile tags)
        BasemapManager.add_or_activate_basemap(proj, "Offline Clean Graticule")
        bundle = build_trajectory_layers(res, proj, surface_mode="hex_grid", target_field="pm 2.5 (ug/m3)")

        # 1. Vector PDF export
        pdf_out = export_publication_map(
            project=proj,
            bundle=bundle,
            result=res,
            output_path=tmp_path / "plate_a4_land.pdf",
            fmt="pdf",
            field_name="pm 2.5 (ug/m3)",
            title="Turin PM2.5 Vector Plate",
            page_size="A4",
            orientation="landscape",
            dpi=300,
        )
        assert pdf_out.is_file() and pdf_out.stat().st_size > 2_000
        pdf_bytes = pdf_out.read_bytes()
        assert pdf_bytes.startswith(b"%PDF-")
        assert b"/Font" in pdf_bytes

        # 2. Vector SVG export
        svg_out = PrintLayoutComposer.export_publication_map(
            project=proj,
            bundle=bundle,
            result=res,
            output_path=tmp_path / "plate_a4_port.svg",
            fmt="svg",
            field_name="pm 2.5 (ug/m3)",
            title="Turin SVG Portrait Plate",
            page_size="A4",
            orientation="portrait",
            dpi=300,
        )
        assert svg_out.is_file()
        svg_text = svg_out.read_text(encoding="utf-8")
        assert "<svg" in svg_text and "<path" in svg_text and "<text" in svg_text
        assert "Turin SVG Portrait Plate" in svg_text
        assert "Sensor Measurements [pm 2.5 (ug/m3)]" in svg_text
        assert "<image" not in svg_text

        # 3. 300-DPI PNG exports across all 4 A4/A3 Landscape/Portrait plates
        expected_dims = [
            ("A4", "landscape", 3507, 2480),
            ("A4", "portrait", 2480, 3507),
            ("A3", "landscape", 4960, 3507),
            ("A3", "portrait", 3507, 4960),
        ]
        for psize, orient, exp_w, exp_h in expected_dims:
            png_path = tmp_path / f"map_{psize}_{orient}.png"
            ret = export_publication_map(
                project=proj,
                bundle=bundle,
                result=res,
                output_path=png_path,
                fmt="png",
                field_name="pm 2.5 (ug/m3)",
                page_size=psize,
                orientation=orient,
                dpi=300,
            )
            assert ret == png_path and png_path.is_file()
            assert not (tmp_path / f"map_{psize}_{orient}.png.aux.xml").exists()
            img = QImage(str(png_path))
            assert not img.isNull()
            assert abs(img.width() - exp_w) <= 2
            assert abs(img.height() - exp_h) <= 2

        with pytest.raises(ValueError, match="Unsupported map export format"):
            export_publication_map(proj, bundle, res, tmp_path / "bad.bmp", fmt="bmp")
        with pytest.raises(ValueError, match="Unsupported page_size"):
            export_publication_map(proj, bundle, res, tmp_path / "bad.pdf", page_size="B5")
        with pytest.raises(ValueError, match="Unsupported orientation"):
            export_publication_map(proj, bundle, res, tmp_path / "bad.pdf", orientation="diagonal")
    finally:
        proj.clear()


def test_export_all_field_maps_zip_slug_collision_renderer_restore_and_empty_guard(tmp_path: Path) -> None:
    # Two columns that slugify identically ("PM 2.5" vs "PM_2.5") MUST NOT overwrite each other!
    res = _make_layout_test_result(field_names=["PM 2.5", "PM_2.5", "NO2 (ppb)"])
    proj = QgsProject()
    try:
        bundle = build_trajectory_layers(res, proj, surface_mode="hex_grid", target_field="NO2 (ppb)")
        apply_publication_symbology(bundle, res, field_name="NO2 (ppb)", ramp_name="Magma")
        orig_attr = bundle.points_layer.renderer().classAttribute()

        zip_out = tmp_path / "batch_out" / "all_maps.zip"
        count = export_all_field_maps_zip(
            project=proj,
            bundle=bundle,
            result=res,
            zip_path=zip_out,
            fmt="svg",
            ramp_name="Viridis",
            classification="Quantile",
            classes=5,
            dpi=150,
        )
        assert isinstance(count, int) and count == 7
        assert zip_out.is_file()

        # Verify zero leftover staging directories in zip_out.parent
        siblings = [p.name for p in zip_out.parent.iterdir()]
        assert siblings == ["all_maps.zip"]

        with zipfile.ZipFile(zip_out, "r") as zf:
            names = sorted(zf.namelist())
            assert len(names) == 7
            assert "map_PM_2.5.svg" in names
            assert "map_PM_2.5_2.svg" in names
            assert "map_NO2_ppb.svg" in names

        # Verify original renderer on NO2 (ppb) was restored after batch export!
        assert isinstance(bundle.points_layer.renderer(), QgsGraduatedSymbolRenderer)
        assert bundle.points_layer.renderer().classAttribute() == orig_attr

        # Empty numeric_fields returns int 0 (never None!)
        empty_res = MergeResult(
            records=[],
            segments=[],
            clean_positions=[],
            flagged_outliers=[],
            field_order=build_field_order([]),
            numeric_fields=[],
            field_types={},
            diagnostics=MergeDiagnostics(),
        )
        empty_count = export_all_field_maps_zip(proj, bundle, empty_res, tmp_path / "empty.zip")
        assert empty_count is not None and empty_count == 0
    finally:
        proj.clear()


def test_projected_crs_caller_extent_degenerate_single_point_and_turin_e2e(tmp_path: Path) -> None:
    # 1. Single-point degenerate extent + EPSG:3857 project CRS with WGS84 caller extent
    single_rec = MergedRecord(
        source_row=1,
        timestamp=1_771_600_000.0,
        datetime_utc="2026-02-20 10:00:00",
        latitude=45.0703,
        longitude=7.6869,
        values={"pm 2.5 (ug/m3)": "18.2"},
        numeric_values={"pm 2.5 (ug/m3)": 18.2},
        regime="exact_match",
        location_method="exact_match",
        movement_mode="stationary",
        confidence_score=95,
        uncertainty_radius_95_m=12.0,
        sigma_along_m=6.0,
        sigma_cross_m=6.0,
        azimuth_deg=0.0,
        speed_mps=0.0,
        gap_seconds=0.0,
        anchor_distance_m=0.0,
        session_id=1,
        dwell_cluster_id=1,
    )
    single_res = MergeResult(
        records=[single_rec],
        segments=[],
        clean_positions=[
            PositionRecord(1, 1_771_600_000.0, "2026-02-20 10:00:00", 45.0703, 7.6869, 5.0)
        ],
        flagged_outliers=[],
        field_order=build_field_order(["pm 2.5 (ug/m3)"]),
        numeric_fields=["pm 2.5 (ug/m3)"],
        field_types={"pm 2.5 (ug/m3)": "double"},
        diagnostics=MergeDiagnostics(resolved_count=1, clean_positions_used=1),
    )

    proj = QgsProject()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(3857))
        b_single = build_trajectory_layers(single_res, proj, surface_mode="extruded_25d")
        wgs_caller_ext = QgsRectangle(7.680, 45.065, 7.695, 45.075)
        out_3857 = export_publication_map(
            project=proj,
            bundle=b_single,
            result=single_res,
            output_path=tmp_path / "single_3857.pdf",
            fmt="pdf",
            extent=wgs_caller_ext,
        )
        assert out_3857.is_file() and out_3857.stat().st_size > 1_500

        # 2. Real Turin sample dataset end-to-end (Merge + CrossValidator + GPKG + PDF)
        proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        measures, fields, _ = load_measures_csv(SAMPLE_DIR / "user_measures_20260219_20260226_1.csv")
        positions = load_positions_file(SAMPLE_DIR / "user_positions_20260219_20260226_1.csv")
        turin_res = MergeEngine.merge(measures, positions, fields, options=EngineOptions())
        cv_rep = CrossValidator.evaluate(
            positions[:180],
            methods=["turn_damped_pchip"],
            holdout_modes=["block_60s"],
        )

        turin_gpkg = tmp_path / "turin_full.gpkg"
        turin_bundle = build_trajectory_layers(
            result=turin_res,
            project=proj,
            gpkg_path=turin_gpkg,
            kml_path=SAMPLE_DIR / "user_positions.kml",
            surface_mode="hex_grid",
            target_field="pm 2.5 (ug/m3)",
        )
        apply_publication_symbology(
            bundle=turin_bundle,
            result=turin_res,
            field_name="pm 2.5 (ug/m3)",
            ramp_name="Viridis",
            use_who_bands=True,
        )
        turin_pdf = export_publication_map(
            project=proj,
            bundle=turin_bundle,
            result=turin_res,
            output_path=tmp_path / "turin_publication.pdf",
            fmt="pdf",
            field_name="pm 2.5 (ug/m3)",
            title="Turin Metropolitan Mobile Air Quality Campaign",
            cv_report=cv_rep,
        )
        assert turin_pdf.is_file() and turin_pdf.stat().st_size > 10_000
    finally:
        proj.clear()


def test_unclipped_multicolumn_legend_long_pollutant_and_25d_pure_vector_svg(tmp_path: Path) -> None:
    long_col = "Particulate Matter PM2.5 Urban Air (ug/m3)"
    assert len(long_col) == 42
    res = _make_layout_test_result(field_names=[long_col, "NO2 (ppb)"])
    cv = _make_sample_cv_report()

    spark_svg = tmp_path / "dense_spark.svg"
    spark_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 260 60">'
        '<polyline fill="none" stroke="#0f766e" stroke-width="2" points="6,48 85,16 170,34 252,12"/>'
        "</svg>",
        encoding="utf-8",
    )

    proj = QgsProject()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        BasemapManager.add_or_activate_basemap(proj, "Offline Clean Graticule")
        bundle = build_trajectory_layers(
            result=res,
            project=proj,
            kml_path=SAMPLE_DIR / "user_positions.kml",
            surface_mode="columns_25d",
            target_field=long_col,
            cell_size_m=35.0,
            show_uncertainty=True,
        )
        apply_publication_symbology(
            bundle=bundle,
            result=res,
            field_name=long_col,
            ramp_name="Viridis",
            classification="Quantile",
            classes=10,
            use_who_bands=False,
        )
        assert len(bundle.points_layer.renderer().ranges()) == 10

        # 1. Verify A4 Portrait & A4 Landscape+Sparkline activate 2-column legend and stack surface > uncertainty
        for orient, spk in (("portrait", None), ("landscape", spark_svg)):
            layout = PrintLayoutComposer.build_publication_layout(
                project=proj,
                bundle=bundle,
                result=res,
                field_name=long_col,
                page_size="A4",
                orientation=orient,
                cv_report=cv,
                sparkline_svg_path=spk,
            )
            map_item = next(it for it in layout.items() if isinstance(it, QgsLayoutItemMap))
            map_layers = map_item.layers()
            assert map_layers.index(bundle.surface_layer) < map_layers.index(bundle.uncertainty_layer)

            legend = next(it for it in layout.items() if isinstance(it, QgsLayoutItemLegend))
            assert legend.columnCount() == 2
            assert legend.splitLayer() is True

        # 2. Export pure Vector SVG on columns_25d -> 0 <image> raster bitmaps & untruncated 42-char + 2.5D labels
        svg_25d = export_publication_map(
            project=proj,
            bundle=bundle,
            result=res,
            output_path=tmp_path / "a4_land_spk_25d.svg",
            fmt="svg",
            field_name=long_col,
            page_size="A4",
            orientation="landscape",
            dpi=300,
            cv_report=cv,
            sparkline_svg_path=spark_svg,
        )
        svg_txt = svg_25d.read_text(encoding="utf-8")
        assert "<image" not in svg_txt
        assert f"Sensor Measurements [{long_col}]" in svg_txt
        assert "Urban Exposure Surface (2.5D Extruded)" in svg_txt
        assert "95% Positional Uncertainty Ellipses" in svg_txt

        # 3. Export 300-DPI PNGs on A4 Portrait & A4 Landscape+Sparkline and verify clean card borders
        for tag, orient, spk in (
            ("port_10cls", "portrait", None),
            ("land_spk_10cls", "landscape", spark_svg),
        ):
            png_out = export_publication_map(
                project=proj,
                bundle=bundle,
                result=res,
                output_path=tmp_path / f"{tag}.png",
                fmt="png",
                field_name=long_col,
                page_size="A4",
                orientation=orient,
                dpi=300,
                cv_report=cv,
                sparkline_svg_path=spk,
            )
            qimg = QImage(str(png_out))
            assert not qimg.isNull() and qimg.width() >= 2478 and qimg.height() >= 2478
    finally:
        proj.clear()


def test_antimeridian_and_polar_map_extent_zero_cropping_and_gpkg_batch_zip(tmp_path: Path) -> None:
    def _build_track(coords_lon_lat: list[tuple[float, float]]) -> MergeResult:
        col = "pm 2.5 (ug/m3)"
        recs: list[MergedRecord] = []
        pos_list: list[PositionRecord] = []
        for idx, (lon, lat) in enumerate(coords_lon_lat):
            ts = 1_771_600_000.0 + idx * 10.0
            v = 10.0 + idx * 6.5
            recs.append(
                MergedRecord(
                    source_row=idx + 1,
                    timestamp=ts,
                    datetime_utc="2026-02-20 10:00:00",
                    latitude=lat,
                    longitude=lon,
                    values={col: f"{v:.1f}"},
                    numeric_values={col: v},
                    regime="exact_match",
                    location_method="exact_match",
                    movement_mode="walking",
                    confidence_score=90,
                    uncertainty_radius_95_m=10.0,
                    sigma_along_m=5.0,
                    sigma_cross_m=4.0,
                    azimuth_deg=45.0,
                    speed_mps=1.4,
                    gap_seconds=10.0,
                    anchor_distance_m=1.0,
                    session_id=1,
                    dwell_cluster_id=None,
                )
            )
            pos_list.append(PositionRecord(idx + 1, ts, "2026-02-20 10:00:00", lat, lon, 5.0))

        segs = []
        if len(coords_lon_lat) >= 2:
            segs.append(
                TrajectorySegment(
                    segment_id=1,
                    session_id=1,
                    start_timestamp=1_771_600_000.0,
                    end_timestamp=1_771_600_000.0 + (len(coords_lon_lat) - 1) * 10.0,
                    location_method="turn_damped_pchip",
                    movement_mode="walking",
                    length_m=120.0,
                    duration_s=20.0,
                    mean_speed_mps=1.4,
                    mean_confidence=90.0,
                    mean_uncertainty_m=10.0,
                    coordinates=[LonLat(lon, lat) for lon, lat in coords_lon_lat],
                    pollutant_means={col: 16.5},
                    pollutant_maxima={col: 23.0},
                )
            )
        return MergeResult(
            records=recs,
            segments=segs,
            clean_positions=pos_list,
            flagged_outliers=[],
            field_order=build_field_order([col]),
            numeric_fields=[col],
            field_types={col: "double"},
            diagnostics=MergeDiagnostics(resolved_count=len(recs), clean_positions_used=len(pos_list)),
        )

    cases = [
        ("fiji_east", [(179.992, -16.800), (179.995, -16.795), (179.998, -16.790)]),
        ("fiji_west", [(-179.998, -16.800), (-179.995, -16.795), (-179.992, -16.790)]),
        ("antimeridian_cross", [(179.995, -16.800), (-179.995, -16.795)]),
        ("polar_high_lat", [(15.000, 89.920), (15.020, 89.955)]),
    ]

    proj = QgsProject()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        BasemapManager.add_or_activate_basemap(proj, "Offline Clean Graticule")

        for label, coords in cases:
            tr_res = _build_track(coords)
            b_tr = build_trajectory_layers(tr_res, proj, surface_mode="hex_grid", cell_size_m=40.0)
            union_ext: QgsRectangle | None = None
            for lyr in b_tr.all_layers():
                if lyr.featureCount() <= 0:
                    continue
                union_ext = QgsRectangle(lyr.extent()) if union_ext is None else union_ext
                if union_ext is not None:
                    union_ext.combineExtentWith(lyr.extent())
            assert union_ext is not None

            for orient in ("landscape", "portrait"):
                lyt = PrintLayoutComposer.build_publication_layout(
                    project=proj,
                    bundle=b_tr,
                    result=tr_res,
                    page_size="A4",
                    orientation=orient,
                )
                m_item = next(it for it in lyt.items() if isinstance(it, QgsLayoutItemMap))
                m_ext = m_item.extent()
                assert m_ext.xMinimum() <= union_ext.xMinimum() + 1e-9, f"{label} {orient} xmin cropped"
                assert m_ext.xMaximum() >= union_ext.xMaximum() - 1e-9, f"{label} {orient} xmax cropped"
                assert m_ext.yMinimum() <= union_ext.yMinimum() + 1e-9, f"{label} {orient} ymin cropped"
                assert m_ext.yMaximum() >= union_ext.yMaximum() - 1e-9, f"{label} {orient} ymax cropped"

        # Verify fresh GPKG bundle -> export_all_field_maps_zip with use_who_bands=False has 0 'No valid data'
        multi_res = _make_layout_test_result(field_names=["NO2 (ppb)", "pm 10 (ug/m3)", "pm 2.5 (ug/m3)"])
        b_gpkg = build_trajectory_layers(
            multi_res,
            proj,
            gpkg_path=tmp_path / "fresh_zip.gpkg",
            surface_mode="hex_grid",
        )
        zip_path = tmp_path / "gpkg_batch_svg.zip"
        exported = export_all_field_maps_zip(
            project=proj,
            bundle=b_gpkg,
            result=multi_res,
            zip_path=zip_path,
            fmt="svg",
            use_who_bands=False,
            dpi=150,
        )
        assert exported == 7
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                svg_content = zf.read(member).decode("utf-8")
                assert "No valid data" not in svg_content, f"Stale GPKG handle corrupted {member}"
    finally:
        proj.clear()


def test_qgis_328_legend_style_setfont_fallback_and_zero_deprecation_warnings(tmp_path: Path) -> None:
    class _Legacy328StyleStub:
        def __init__(self) -> None:
            self.applied_font: QFont | None = None

        def setFont(self, font: QFont) -> None:
            self.applied_font = QFont(font)

    class _Legacy328LegendStub:
        def __init__(self) -> None:
            self.styles: dict[QgsLegendStyle.Style, object] = {}
            self.font_color: QColor | None = None

        def setStyle(self, style_enum: QgsLegendStyle.Style, lst: object) -> None:
            self.styles[style_enum] = lst

        def setFontColor(self, color: QColor) -> None:
            self.font_color = QColor(color)

    class _Legacy328QgsLegendStyle(QgsLegendStyle):
        def __getattribute__(self, name: str) -> object:
            if name == "setTextFormat":
                raise AttributeError("'QgsLegendStyle' object has no attribute 'setTextFormat'")
            return super().__getattribute__(name)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)

        # 1. Pure 3.28-like stub lacking setTextFormat -> falls back to setFont + setFontColor
        stub_legend = _Legacy328LegendStub()
        stub_style = _Legacy328StyleStub()
        assert not hasattr(stub_style, "setTextFormat")
        tf_lbl = _make_text_format(5.2, "#334155", FONT_NORMAL)
        _apply_legend_style_text_format(
            stub_legend,
            QgsLegendStyle.Style.SymbolLabel,
            stub_style,
            tf_lbl,
        )
        assert stub_style.applied_font is not None
        assert stub_style.applied_font.pointSizeF() == pytest.approx(5.2)
        assert stub_legend.styles[QgsLegendStyle.Style.SymbolLabel] is stub_style
        assert stub_legend.font_color == QColor("#334155")

        # 2. Real C++ QgsLegendStyle subclass without setTextFormat + real QgsLayoutItemLegend
        proj = QgsProject()
        try:
            lyt = QgsPrintLayout(proj)
            real_legend = QgsLayoutItemLegend(lyt)
            legacy_cpp_style = _Legacy328QgsLegendStyle()
            assert not hasattr(legacy_cpp_style, "setTextFormat")
            tf_title = _make_text_format(6.5, "#0f172a", FONT_BOLD)
            _apply_legend_style_text_format(
                real_legend,
                QgsLegendStyle.Style.Title,
                legacy_cpp_style,
                tf_title,
            )

            # 3. Live 3.30+ layout build + non-SIP project=False guard -> 0 DeprecationWarnings
            res = _make_layout_test_result()
            bundle = build_trajectory_layers(res, proj, surface_mode="hex_grid")
            svg_out = export_publication_map(
                project=False,  # type: ignore[arg-type]
                bundle=bundle,
                result=res,
                output_path=tmp_path / "clean_328_guard.svg",
                fmt="svg",
            )
            assert svg_out.is_file() and svg_out.stat().st_size > 1_000
        finally:
            proj.clear()
            QgsProject.instance().clear()

    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep_warnings) == 0, f"Unexpected DeprecationWarnings: {dep_warnings}"

    # Verify the C++ fallback actually set the font size and color on real_legend
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        proj_chk = QgsProject()
        try:
            lyt_chk = QgsPrintLayout(proj_chk)
            leg_chk = QgsLayoutItemLegend(lyt_chk)
            ls_chk = _Legacy328QgsLegendStyle()
            _apply_legend_style_text_format(
                leg_chk,
                QgsLegendStyle.Style.Title,
                ls_chk,
                _make_text_format(6.5, "#0f172a", FONT_BOLD),
            )
            assert leg_chk.style(QgsLegendStyle.Style.Title).font().pointSizeF() == pytest.approx(6.5)
            assert leg_chk.fontColor().name().lower() == "#334155"
        finally:
            proj_chk.clear()


def test_portrait_long_field_header_disjointness_and_single_line_fit(tmp_path: Path) -> None:
    f_allcaps = "WHO_AMBIENT_ULTRAFINE_PM25_MASS_CONC_UG_M3_WW"
    f_lower = "ambient_pyrene_pm25_equiv_ug_per_m3_urban_aqj"
    assert len(f_allcaps) == 45
    assert len(f_lower) == 45

    res = _make_layout_test_result(field_names=[f_allcaps, f_lower])
    proj = QgsProject()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        BasemapManager.add_or_activate_basemap(proj, "Offline Clean Graticule")
        bundle = build_trajectory_layers(
            result=res,
            project=proj,
            surface_mode="columns_25d",
            target_field=f_allcaps,
            cell_size_m=35.0,
        )

        for fld in (f_allcaps, f_lower):
            apply_publication_symbology(
                bundle=bundle,
                result=res,
                field_name=fld,
                ramp_name="Viridis",
                classification="Quantile",
                classes=10,
                use_who_bands=False,
            )
            for psize in ("A4", "A3"):
                for orient in ("landscape", "portrait"):
                    lyt = PrintLayoutComposer.build_publication_layout(
                        project=proj,
                        bundle=bundle,
                        result=res,
                        field_name=fld,
                        page_size=psize,
                        orientation=orient,
                    )
                    shapes = [it for it in lyt.items() if isinstance(it, QgsLayoutItemShape)]
                    labels = [it for it in lyt.items() if isinstance(it, QgsLayoutItemLabel)]
                    pics = [it for it in lyt.items() if isinstance(it, QgsLayoutItemPicture)]

                    banner_rect = min(shapes, key=lambda s: s.sceneBoundingRect().top()).sceneBoundingRect()
                    logo_pic = min(pics, key=lambda p: p.sceneBoundingRect().top())
                    title_lbl = next(
                        lbl for lbl in labels if lbl.text().startswith("Urban Environmental Trajectory")
                    )
                    sub_lbl = next(lbl for lbl in labels if lbl.text().startswith("Metric:"))
                    badge_lbl = next(
                        lbl
                        for lbl in labels
                        if lbl.text()
                        in {
                            "Environmental Data\nInterpolator by BCH",
                            "BCH Sensor GPS/GNSS\nScientific Refiner (EDI)",
                        }
                    )

                    header_children = [logo_pic, title_lbl, sub_lbl, badge_lbl]
                    for child in header_children:
                        crect = child.sceneBoundingRect()
                        assert crect.left() >= banner_rect.left() - 1e-6
                        assert crect.right() <= banner_rect.right() + 1e-6
                        assert crect.top() >= banner_rect.top() - 1e-6
                        assert crect.bottom() <= banner_rect.bottom() + 1e-6

                    # Pairwise 0.00 mm sceneBoundingRect overlap across logo, title, subtitle, badge
                    for i in range(len(header_children)):
                        ri = header_children[i].sceneBoundingRect()
                        for j in range(i + 1, len(header_children)):
                            rj = header_children[j].sceneBoundingRect()
                            inter = ri.intersected(rj)
                            overlap_area = max(0.0, inter.width()) * max(0.0, inter.height())
                            assert overlap_area == 0.0, (
                                f"Header overlap on {psize} {orient} ({fld}): "
                                f"{ri} vs {rj} -> {inter}"
                            )
                    assert title_lbl.sceneBoundingRect().bottom() <= sub_lbl.sceneBoundingRect().top()

                    # Exact QFontMetricsF single-line fit check on title, subtitle, and legend subheader
                    single_line_lbls = [title_lbl, sub_lbl]
                    pts_hdr_matches = [
                        lbl for lbl in labels if lbl.text().startswith("Sensor Measurements [")
                    ]
                    single_line_lbls.extend(pts_hdr_matches)
                    for slbl in single_line_lbls:
                        fm = QFontMetricsF(slbl.textFormat().font())
                        one_line_mm = fm.horizontalAdvance(slbl.text()) * (25.4 / 72.0)
                        assert one_line_mm <= slbl.sceneBoundingRect().width(), (
                            f"Single-line overflow on {psize} {orient} ({slbl.text()!r}): "
                            f"{one_line_mm:.2f} mm > {slbl.sceneBoundingRect().width():.2f} mm"
                        )

                # Export 300-DPI PNG on portrait to verify end-to-end rendering
                png_out = export_publication_map(
                    project=proj,
                    bundle=bundle,
                    result=res,
                    output_path=tmp_path / f"hdr_{psize}_portrait_{fld[:10]}.png",
                    fmt="png",
                    field_name=fld,
                    page_size=psize,
                    orientation="portrait",
                    dpi=300,
                )
                img = QImage(str(png_out))
                assert not img.isNull() and img.width() >= 2478
    finally:
        proj.clear()


def test_antimeridian_projected_utm60s_and_pdc_mercator_extent_no_blowup() -> None:
    fiji_coords = [
        (179.994, -18.120),
        (179.997, -18.118),
        (179.9995, -18.115),
        (180.0, -18.112),
        (-179.997, -18.110),
    ]
    fiji_recs = [
        MergedRecord(
            source_row=i + 1,
            timestamp=1_771_500_000.0 + i * 15.0,
            datetime_utc="2026-02-19 10:00:00",
            latitude=lat,
            longitude=lon,
            values={"PM2.5": "15.0"},
            numeric_values={"PM2.5": 15.0},
            regime="transit_interpolated",
            location_method="turn_damped_pchip",
            movement_mode="walking",
            confidence_score=85,
            uncertainty_radius_95_m=650.0,
            sigma_along_m=350.0,
            sigma_cross_m=200.0,
            azimuth_deg=75.0,
            speed_mps=1.5,
            gap_seconds=15.0,
            anchor_distance_m=0.0,
            session_id=1,
            dwell_cluster_id=None,
        )
        for i, (lon, lat) in enumerate(fiji_coords)
    ]
    fo = build_field_order(["PM2.5"])
    ft, nf = infer_field_types(fiji_recs, fo)
    res_fiji = MergeResult(
        records=fiji_recs,
        segments=[
            TrajectorySegment(
                segment_id=1,
                session_id=1,
                start_timestamp=1_771_500_000.0,
                end_timestamp=1_771_500_060.0,
                location_method="turn_damped_pchip",
                movement_mode="walking",
                length_m=1200.0,
                duration_s=60.0,
                mean_speed_mps=1.5,
                mean_confidence=85.0,
                mean_uncertainty_m=650.0,
                coordinates=[LonLat(lon, lat) for lon, lat in fiji_coords],
                pollutant_means={"PM2.5": 15.0},
                pollutant_maxima={"PM2.5": 15.0},
            )
        ],
        clean_positions=[],
        flagged_outliers=[],
        field_order=fo,
        numeric_fields=nf,
        field_types=ft,
        diagnostics=MergeDiagnostics(resolved_count=len(fiji_recs), detected_projected_epsg=32760),
    )

    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)
    for epsg_code in ("EPSG:32760", "EPSG:3832"):
        proj = QgsProject()
        try:
            dst_crs = QgsCoordinateReferenceSystem(epsg_code)
            assert dst_crs.isValid()
            proj.setCrs(dst_crs)
            bundle = build_trajectory_layers(
                res_fiji, proj, surface_mode="hex_grid", show_uncertainty=True
            )

            # Also append a genuine MultiPolygon straddling +180 and -180 inside uncertainty_layer
            assert bundle.uncertainty_layer is not None
            mp_geom = QgsGeometry.fromMultiPolygonXY(
                [
                    [
                        [
                            QgsPointXY(179.996, -18.119),
                            QgsPointXY(180.0, -18.119),
                            QgsPointXY(180.0, -18.116),
                            QgsPointXY(179.996, -18.119),
                        ]
                    ],
                    [
                        [
                            QgsPointXY(-180.0, -18.119),
                            QgsPointXY(-179.996, -18.119),
                            QgsPointXY(-179.996, -18.116),
                            QgsPointXY(-180.0, -18.119),
                        ]
                    ],
                ]
            )
            mp_feat = QgsFeature(bundle.uncertainty_layer.fields())
            mp_feat.setGeometry(mp_geom)
            bundle.uncertainty_layer.dataProvider().addFeatures([mp_feat])
            bundle.uncertainty_layer.updateExtents()
            assert bundle.uncertainty_layer.extent().width() > 350.0

            lyt = PrintLayoutComposer.build_publication_layout(proj, bundle, res_fiji)
            map_item = next(it for it in lyt.items() if isinstance(it, QgsLayoutItemMap))
            m_ext = map_item.extent()

            # Must frame the local ~2.5-3.5 km walk without planetary 27,907 km / 48,041 km blowup!
            assert 2000.0 <= m_ext.width() <= 6000.0, f"{epsg_code} width={m_ext.width()}"
            assert 1500.0 <= m_ext.height() <= 6000.0, f"{epsg_code} height={m_ext.height()}"

            # Verify 100% of projected vertices across ALL layers lie strictly inside map_item.extent()
            ct = QgsCoordinateTransform(wgs84, dst_crs, proj.transformContext())
            checked_vertices = 0
            for lyr in bundle.all_layers():
                for feat in lyr.getFeatures():
                    geom = feat.geometry()
                    if geom is None or geom.isNull() or geom.isEmpty():
                        continue
                    for vtx in geom.vertices():
                        pt_m = ct.transform(QgsPointXY(float(vtx.x()), float(vtx.y())))
                        assert m_ext.xMinimum() <= pt_m.x() <= m_ext.xMaximum()
                        assert m_ext.yMinimum() <= pt_m.y() <= m_ext.yMaximum()
                        checked_vertices += 1
            assert checked_vertices >= 50

            # Also verify empty-layer result.records fallback across +-180 in projected CRS
            empty_bundle = build_trajectory_layers(
                MergeResult([], [], [], [], fo, nf, ft, MergeDiagnostics()),
                proj,
                surface_mode="none",
            )
            lyt_fb = PrintLayoutComposer.build_publication_layout(proj, empty_bundle, res_fiji)
            m_fb = next(it for it in lyt_fb.items() if isinstance(it, QgsLayoutItemMap))
            assert 400.0 <= m_fb.extent().width() <= 5000.0
        finally:
            proj.clear()


def test_cardinal_zero_span_and_polar_web_mercator_extent_zero_cropping(tmp_path: Path) -> None:
    fo = build_field_order(["PM2.5"])
    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)

    def _make_cardinal_result(coords: list[tuple[float, float]], azimuth_deg: float) -> MergeResult:
        recs = [
            MergedRecord(
                source_row=i + 1,
                timestamp=1_771_500_000.0 + i * 20.0,
                datetime_utc="2026-02-19 12:00:00",
                latitude=lat,
                longitude=lon,
                values={"PM2.5": f"{14.0 + i:.1f}"},
                numeric_values={"PM2.5": float(14.0 + i)},
                regime="exact_match",
                location_method="exact_match",
                movement_mode="walking",
                confidence_score=95,
                uncertainty_radius_95_m=None,
                sigma_along_m=None,
                sigma_cross_m=None,
                azimuth_deg=azimuth_deg,
                speed_mps=1.5,
                gap_seconds=20.0,
                anchor_distance_m=0.0,
                session_id=1,
                dwell_cluster_id=None,
            )
            for i, (lon, lat) in enumerate(coords)
        ]
        ft, nf = infer_field_types(recs, fo)
        seg = TrajectorySegment(
            segment_id=1,
            session_id=1,
            start_timestamp=1_771_500_000.0,
            end_timestamp=1_771_500_000.0 + (len(coords) - 1) * 20.0,
            location_method="exact_match",
            movement_mode="walking",
            length_m=3200.0,
            duration_s=200.0,
            mean_speed_mps=1.5,
            mean_confidence=95.0,
            mean_uncertainty_m=0.0,
            coordinates=[LonLat(lon, lat) for lon, lat in coords],
            pollutant_means={"PM2.5": 19.0},
            pollutant_maxima={"PM2.5": 24.0},
        )
        return MergeResult(
            records=recs,
            segments=[seg],
            clean_positions=[],
            flagged_outliers=[],
            field_order=fo,
            numeric_fields=nf,
            field_types=ft,
            diagnostics=MergeDiagnostics(resolved_count=len(recs), detected_projected_epsg=32632),
        )

    # 1. Cardinal East-West (dy == 0, ~3.15 km) & North-South (dx == 0, ~4.45 km) in EPSG:32632 & EPSG:3857
    ew_coords = [(7.6600 + 0.0040 * i, 45.0700) for i in range(11)]
    ns_coords = [(7.6850, 45.0500 + 0.0040 * i) for i in range(11)]
    res_ew = _make_cardinal_result(ew_coords, azimuth_deg=90.0)
    res_ns = _make_cardinal_result(ns_coords, azimuth_deg=0.0)

    for label, coords, res_card, min_w, min_h in (
        ("east_west_dy0", ew_coords, res_ew, 3000.0, 400.0),
        ("north_south_dx0", ns_coords, res_ns, 400.0, 4300.0),
    ):
        for epsg_code in ("EPSG:32632", "EPSG:3857"):
            proj = QgsProject()
            try:
                dst_crs = QgsCoordinateReferenceSystem(epsg_code)
                proj.setCrs(dst_crs)
                bundle = build_trajectory_layers(res_card, proj, surface_mode="none")
                for lyr in bundle.all_layers():
                    if lyr.featureCount() > 0:
                        assert lyr.extent().width() == 0.0 or lyr.extent().height() == 0.0

                lyt = PrintLayoutComposer.build_publication_layout(proj, bundle, res_card)
                map_item = next(it for it in lyt.items() if isinstance(it, QgsLayoutItemMap))
                m_ext = map_item.extent()
                assert m_ext.width() >= min_w, f"{label} {epsg_code} width={m_ext.width()}"
                assert m_ext.height() >= min_h, f"{label} {epsg_code} height={m_ext.height()}"

                xf = QgsCoordinateTransform(wgs84, dst_crs, proj.transformContext())
                for lon, lat in coords:
                    pt_m = xf.transform(QgsPointXY(lon, lat))
                    assert m_ext.contains(pt_m), f"{label} {epsg_code} cropped point {(lon, lat)} -> {pt_m}"

                checked_vtx = 0
                for lyr in bundle.all_layers():
                    for feat in lyr.getFeatures():
                        for vtx in feat.geometry().vertices():
                            v_m = xf.transform(QgsPointXY(float(vtx.x()), float(vtx.y())))
                            assert m_ext.contains(v_m), f"{label} {epsg_code} cropped vertex {v_m}"
                            checked_vtx += 1
                assert checked_vtx >= 22

                # Empty-layer result.records fallback & zero-area caller_extent must also preserve full span
                empty_res = MergeResult([], [], [], [], fo, ["PM2.5"], {"PM2.5": "double"}, MergeDiagnostics())
                empty_bundle = build_trajectory_layers(empty_res, proj, surface_mode="none")
                lyt_fb = PrintLayoutComposer.build_publication_layout(proj, empty_bundle, res_card)
                ext_fb = next(it for it in lyt_fb.items() if isinstance(it, QgsLayoutItemMap)).extent()
                for lon, lat in coords:
                    assert ext_fb.contains(xf.transform(QgsPointXY(lon, lat)))

                caller_zero = QgsRectangle(
                    min(c[0] for c in coords),
                    min(c[1] for c in coords),
                    max(c[0] for c in coords),
                    max(c[1] for c in coords),
                )
                lyt_ce = PrintLayoutComposer.build_publication_layout(
                    proj, bundle, res_card, extent=caller_zero
                )
                ext_ce = next(it for it in lyt_ce.items() if isinstance(it, QgsLayoutItemMap)).extent()
                for lon, lat in coords:
                    assert ext_ce.contains(xf.transform(QgsPointXY(lon, lat)))
            finally:
                proj.clear()

    # 2. North Polar 89.9N & South Polar -89.9S walks in EPSG:3857 Web Mercator + Polar Stereographic
    polar_cases = (
        ("north_polar", [(15.0, 89.898), (45.0, 89.901), (95.0, 89.900)], 3413, ("EPSG:3857", "EPSG:3413")),
        ("south_polar", [(-120.0, -89.898), (-80.0, -89.901), (-40.0, -89.900)], 3031, ("EPSG:3857", "EPSG:3031")),
    )
    for pol_tag, pol_coords, det_epsg, target_epsgs in polar_cases:
        pol_recs = [
            MergedRecord(
                source_row=i + 1,
                timestamp=1_771_500_000.0 + i * 20.0,
                datetime_utc="2026-02-19 12:00:00",
                latitude=lat,
                longitude=lon,
                values={"PM2.5": "18.0"},
                numeric_values={"PM2.5": 18.0},
                regime="transit_interpolated",
                location_method="turn_damped_pchip",
                movement_mode="walking",
                confidence_score=85,
                uncertainty_radius_95_m=400.0,
                sigma_along_m=220.0,
                sigma_cross_m=130.0,
                azimuth_deg=45.0,
                speed_mps=1.5,
                gap_seconds=20.0,
                anchor_distance_m=0.0,
                session_id=1,
                dwell_cluster_id=None,
            )
            for i, (lon, lat) in enumerate(pol_coords)
        ]
        ft_p, nf_p = infer_field_types(pol_recs, fo)
        res_pol = MergeResult(
            records=pol_recs,
            segments=[],
            clean_positions=[],
            flagged_outliers=[],
            field_order=fo,
            numeric_fields=nf_p,
            field_types=ft_p,
            diagnostics=MergeDiagnostics(
                resolved_count=len(pol_coords),
                interpolated_count=len(pol_coords),
                detected_projected_epsg=det_epsg,
            ),
        )
        for pol_epsg in target_epsgs:
            proj_pol = QgsProject()
            try:
                dst_pol = QgsCoordinateReferenceSystem(pol_epsg)
                proj_pol.setCrs(dst_pol)
                b_pol = build_trajectory_layers(res_pol, proj_pol, surface_mode="hex_grid")
                lyt_pol = PrintLayoutComposer.build_publication_layout(proj_pol, b_pol, res_pol)
                m_pol = next(it for it in lyt_pol.items() if isinstance(it, QgsLayoutItemMap))
                sb_pol = next(it for it in lyt_pol.items() if isinstance(it, QgsLayoutItemScaleBar))
                ext_pol = m_pol.extent()
                assert sb_pol.minimumSize().width() >= 25.0
                assert sb_pol.rectWithFrame().width() >= 25.0

                xf_pol = QgsCoordinateTransform(wgs84, dst_pol, proj_pol.transformContext())
                for lon, lat in pol_coords:
                    pt_chk = xf_pol.transform(QgsPointXY(lon, lat))
                    assert ext_pol.contains(pt_chk), f"{pol_tag} {pol_epsg} cropped {(lon, lat)} -> {pt_chk}"

                pol_vtx = 0
                for lyr in b_pol.all_layers():
                    for feat in lyr.getFeatures():
                        for vtx in feat.geometry().vertices():
                            pt_v = xf_pol.transform(QgsPointXY(float(vtx.x()), float(vtx.y())))
                            assert ext_pol.contains(pt_v), f"{pol_tag} {pol_epsg} cropped vtx {pt_v}"
                            pol_vtx += 1
                assert pol_vtx >= 30

                if pol_epsg == "EPSG:3857":
                    pol_png = export_publication_map(
                        proj_pol,
                        b_pol,
                        res_pol,
                        tmp_path / f"{pol_tag}_3857.png",
                        fmt="png",
                        dpi=300,
                    )
                    qimg_pol = QImage(str(pol_png))
                    assert not qimg_pol.isNull()
                    px_per_mm = qimg_pol.width() / 297.0
                    x0_px = int(round(22.0 * px_per_mm))
                    x1_px = int(round(180.0 * px_per_mm))
                    y0_px = int(round(48.0 * px_per_mm))
                    y1_px = int(round(166.0 * px_per_mm))
                    feature_px = 0
                    for py in range(y0_px, y1_px, 2):
                        for px in range(x0_px, x1_px, 2):
                            c = qimg_pol.pixelColor(px, py)
                            rgb_hi = max(c.red(), c.green(), c.blue())
                            rgb_lo = min(c.red(), c.green(), c.blue())
                            if (rgb_hi - rgb_lo >= 35) or (rgb_hi < 90):
                                feature_px += 1
                    assert feature_px >= 250, f"{pol_tag} EPSG:3857 blank canvas ({feature_px} feature px)"
            finally:
                proj_pol.clear()


def test_single_column_legend_and_60char_unbroken_token_fit_no_overflow(tmp_path: Path) -> None:
    f_45 = "WHO_AMBIENT_ULTRAFINE_PM25_MASS_CONC_UG_M3_WW"
    f_60w = "W" * 60
    f_mix = "W" * 40 + " " + "i" * 50
    assert len(f_45) == 45
    assert len(f_60w) == 60
    assert len(f_mix) == 91

    recs = [
        MergedRecord(
            source_row=i + 1,
            timestamp=1_771_500_000.0 + i * 10.0,
            datetime_utc="2026-02-19 12:00:00",
            latitude=45.066 + 0.0002 * i,
            longitude=7.681 + 0.0002 * i,
            values={f_45: f"{1.0 + i:.1f}", f_60w: f"{1.0 + i:.1f}", f_mix: f"{1.0 + i:.1f}"},
            numeric_values={f_45: float(1.0 + i), f_60w: float(1.0 + i), f_mix: float(1.0 + i)},
            regime="transit_interpolated",
            location_method="turn_damped_pchip",
            movement_mode="walking",
            confidence_score=85,
            uncertainty_radius_95_m=25.0,
            sigma_along_m=14.0,
            sigma_cross_m=8.0,
            azimuth_deg=45.0,
            speed_mps=1.5,
            gap_seconds=10.0,
            anchor_distance_m=2.0,
            session_id=1,
            dwell_cluster_id=None,
        )
        for i in range(20)
    ]
    fo = build_field_order([f_45, f_60w, f_mix])
    ft, nf = infer_field_types(recs, fo)
    res = MergeResult(
        records=recs,
        segments=[],
        clean_positions=[],
        flagged_outliers=[],
        field_order=fo,
        numeric_fields=nf,
        field_types=ft,
        diagnostics=MergeDiagnostics(
            resolved_count=20,
            interpolated_count=20,
            detected_projected_epsg=32632,
        ),
    )

    def _assert_zero_pairwise_overlap(items: list[object], ctx: str) -> None:
        for i in range(len(items)):
            ri = items[i].sceneBoundingRect()  # type: ignore[attr-defined]
            for j in range(i + 1, len(items)):
                rj = items[j].sceneBoundingRect()  # type: ignore[attr-defined]
                inter = ri.intersected(rj)
                area = max(0.0, inter.width()) * max(0.0, inter.height())
                assert area == 0.0, f"Item overlap ({ctx}): {ri} vs {rj} -> {inter}"

    proj = QgsProject()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
        BasemapManager.add_or_activate_basemap(proj, "Offline Clean Graticule")
        bundle = build_trajectory_layers(res, proj, surface_mode="columns_25d", target_field=f_45)

        for fld, cls_count, exp_cols in (
            (f_45, 2, 1),
            (f_60w, 2, 1),
            (f_60w, 12, 2),
            (f_mix, 2, 1),
        ):
            apply_publication_symbology(
                bundle=bundle,
                result=res,
                field_name=fld,
                classification="Quantile",
                classes=cls_count,
                use_who_bands=False,
            )
            for psize in ("A4", "A3"):
                for orient in ("landscape", "portrait"):
                    lyt = PrintLayoutComposer.build_publication_layout(
                        project=proj,
                        bundle=bundle,
                        result=res,
                        field_name=fld,
                        page_size=psize,
                        orientation=orient,
                    )
                    labels = [it for it in lyt.items() if isinstance(it, QgsLayoutItemLabel)]
                    pics = [it for it in lyt.items() if isinstance(it, QgsLayoutItemPicture)]
                    legend = next(it for it in lyt.items() if isinstance(it, QgsLayoutItemLegend))
                    assert legend.columnCount() == exp_cols

                    logo_pic = min(pics, key=lambda p: p.sceneBoundingRect().top())
                    title_lbl = next(
                        lbl for lbl in labels if lbl.text().startswith("Urban Environmental Trajectory")
                    )
                    sub_lbl = next(lbl for lbl in labels if lbl.text().startswith("Metric:"))
                    badge_lbl = next(
                        lbl
                        for lbl in labels
                        if lbl.text()
                        in {
                            "Environmental Data\nInterpolator by BCH",
                            "BCH Sensor GPS/GNSS\nScientific Refiner (EDI)",
                        }
                    )
                    leg_hdr = next(lbl for lbl in labels if lbl.text() == "MAP SYMBOLOGY & LAYERS")
                    pts_hdr = next(
                        lbl for lbl in labels if lbl.text() == f"Sensor Measurements [{fld}]"
                    )
                    stats_hdr = next(
                        lbl for lbl in labels if lbl.text() == "SUMMARY STATISTICS & ACCURACY"
                    )
                    stats_body = next(lbl for lbl in labels if lbl.text().startswith("Active Metric:"))
                    footer_lbl = next(lbl for lbl in labels if "GPL-3.0-or-later" in lbl.text())

                    tag = f"{fld[:12]}_c{cls_count}_{psize}_{orient}"
                    _assert_zero_pairwise_overlap([logo_pic, title_lbl, sub_lbl, badge_lbl], f"hdr_{tag}")
                    _assert_zero_pairwise_overlap([leg_hdr, pts_hdr, legend], f"leg_{tag}")
                    _assert_zero_pairwise_overlap([stats_hdr, stats_body], f"stats_{tag}")

                    # Single-line QFontMetricsF horizontal advance strictly <= inner box width
                    for slbl, pad_mm in (
                        (title_lbl, 0.8),
                        (sub_lbl, 0.8),
                        (pts_hdr, 0.6),
                        (footer_lbl, 0.6),
                    ):
                        slbl_fm = QFontMetricsF(slbl.textFormat().font())
                        adv_mm = slbl_fm.horizontalAdvance(slbl.text()) * (25.4 / 72.0)
                        avail_w = slbl.sceneBoundingRect().width() - pad_mm
                        assert adv_mm <= avail_w, (
                            f"{tag} overflow on {slbl.text()[:28]!r}: {adv_mm:.2f} > {avail_w:.2f}"
                        )

                    # Every unbroken token in stats_body (including 'W'*60 & 'W'*40 vs 'i'*50) must fit!
                    assert fld in stats_body.text()
                    body_fm = QFontMetricsF(stats_body.textFormat().font())
                    stats_avail_w = stats_body.sceneBoundingRect().width() - 0.8
                    for tok in stats_body.text().split():
                        tok_mm = body_fm.horizontalAdvance(tok) * (25.4 / 72.0)
                        assert tok_mm <= stats_avail_w, (
                            f"{tag} stats token overflow ({tok[:16]!r}): {tok_mm:.2f} > {stats_avail_w:.2f}"
                        )

        apply_publication_symbology(
            bundle=bundle,
            result=res,
            field_name=f_60w,
            classification="Quantile",
            classes=2,
            use_who_bands=False,
        )
        png_60w = export_publication_map(
            project=proj,
            bundle=bundle,
            result=res,
            output_path=tmp_path / "a4_land_60w_1col.png",
            fmt="png",
            field_name=f_60w,
            page_size="A4",
            orientation="landscape",
            dpi=300,
        )
        qimg = QImage(str(png_60w))
        assert not qimg.isNull() and qimg.width() >= 3500 and qimg.height() >= 2478
    finally:
        proj.clear()


def test_active_field_sync_across_layers_symbology_and_print_layout(tmp_path: Path) -> None:
    """Regression test for DEFECT-M2-C9-01: active-field synchronization across layers, symbology & layout."""
    cols = ["VOC (ppb)", "pm 2.5 (Plume AQI)", "pm 2.5 (ug/m3)"]
    recs = [
        MergedRecord(
            source_row=i + 1,
            timestamp=1_771_500_000.0 + i * 10.0,
            datetime_utc="2026-02-19 12:00:00",
            latitude=45.070 + i * 0.0005,
            longitude=7.680 + i * 0.0005,
            values={
                "VOC (ppb)": f"{500.0 + i * 100.0:.1f}",
                "pm 2.5 (Plume AQI)": f"{25.0 + i * 8.0:.1f}",
                "pm 2.5 (ug/m3)": f"{5.0 + i * 4.0:.1f}",
            },
            numeric_values={
                "VOC (ppb)": 500.0 + i * 100.0,
                "pm 2.5 (Plume AQI)": 25.0 + i * 8.0,
                "pm 2.5 (ug/m3)": 5.0 + i * 4.0,
            },
            regime="exact_match",
            location_method="exact_match",
            movement_mode="walking",
            confidence_score=92,
            uncertainty_radius_95_m=12.0,
            sigma_along_m=6.0,
            sigma_cross_m=4.0,
            azimuth_deg=35.0,
            speed_mps=1.3,
            gap_seconds=10.0,
            anchor_distance_m=1.0,
            session_id=1,
            dwell_cluster_id=None,
        )
        for i in range(10)
    ]
    segs = [
        TrajectorySegment(
            segment_id=1,
            session_id=1,
            start_timestamp=1_771_500_000.0,
            end_timestamp=1_771_500_090.0,
            location_method="exact_match",
            movement_mode="walking",
            length_m=680.0,
            duration_s=90.0,
            mean_speed_mps=1.3,
            mean_confidence=92.0,
            mean_uncertainty_m=12.0,
            coordinates=[LonLat(7.680 + i * 0.0005, 45.070 + i * 0.0005) for i in range(10)],
            pollutant_means={
                "VOC (ppb)": 950.0,
                "pm 2.5 (Plume AQI)": 61.0,
                "pm 2.5 (ug/m3)": 23.0,
            },
            pollutant_maxima={
                "VOC (ppb)": 1400.0,
                "pm 2.5 (Plume AQI)": 97.0,
                "pm 2.5 (ug/m3)": 41.0,
            },
        )
    ]
    fo = build_field_order(cols)
    ft, nf = infer_field_types(recs, fo)
    assert nf[0] == "VOC (ppb)"
    res = MergeResult(
        records=recs,
        segments=segs,
        clean_positions=[PositionRecord(1, 1_771_500_000.0, "2026-02-19 12:00:00", 45.070, 7.680)],
        flagged_outliers=[],
        field_order=fo,
        numeric_fields=nf,
        field_types=ft,
        diagnostics=MergeDiagnostics(resolved_count=10, clean_positions_used=1),
    )

    assert pick_default_target_field(res) == "pm 2.5 (ug/m3)"
    assert pick_default_target_field(res, "") == "pm 2.5 (ug/m3)"

    proj = QgsProject()
    try:
        gpkg_path = tmp_path / "active_sync.gpkg"
        # 1. Default build_trajectory_layers + default build_publication_layout (field_name="")
        bundle = build_trajectory_layers(res, proj, gpkg_path=gpkg_path, surface_mode="hex_grid")
        assert bundle.points_layer is not None
        assert isinstance(bundle.points_layer.renderer(), QgsGraduatedSymbolRenderer)
        assert bundle.points_layer.renderer().classAttribute() == "pm 2.5 (ug/m3)"
        assert bundle.points_layer.customProperty("edi/active_field") == "pm 2.5 (ug/m3)"

        lyt_def = PrintLayoutComposer.build_publication_layout(proj, bundle, res)
        labels_def = [it.text() for it in lyt_def.items() if isinstance(it, QgsLayoutItemLabel)]
        assert "Sensor Measurements [pm 2.5 (ug/m3)]" in labels_def
        assert any("Urban Environmental Trajectory — pm 2.5 (ug/m3)" in t for t in labels_def)
        assert any("Active Metric: pm 2.5 (ug/m3)" in t for t in labels_def)
        assert not any("VOC (ppb)" in t for t in labels_def)

        # 2. Custom Inferno + WHO bands preserved when export_publication_map(..., field_name="")
        apply_publication_symbology(
            bundle=bundle,
            result=res,
            field_name="pm 2.5 (ug/m3)",
            ramp_name="Inferno",
            classes=6,
            use_who_bands=True,
        )
        orig_rend = bundle.points_layer.renderer()
        assert isinstance(orig_rend, QgsGraduatedSymbolRenderer)
        orig_labels = [r.label() for r in orig_rend.ranges()]
        assert any("WHO Annual AQG" in lbl for lbl in orig_labels)
        orig_ramp_top = orig_rend.sourceColorRamp().color(1.0).name().lower()

        svg_def = export_publication_map(
            proj,
            bundle,
            res,
            tmp_path / "default_preserved_who.svg",
            fmt="svg",
            field_name="",
        )
        svg_def_txt = svg_def.read_text(encoding="utf-8")
        assert "Sensor Measurements [pm 2.5 (ug/m3)]" in svg_def_txt
        assert "WHO Annual AQG" in svg_def_txt
        assert "Active Metric: pm 2.5 (ug/m3)" in svg_def_txt
        assert [r.label() for r in bundle.points_layer.renderer().ranges()] == orig_labels
        assert bundle.points_layer.renderer().sourceColorRamp().color(1.0).name().lower() == orig_ramp_top

        # 3. Explicit field_name="VOC (ppb)" override syncs legend & features, then restores bundle & GPKG
        svg_voc = export_publication_map(
            proj,
            bundle,
            res,
            tmp_path / "override_voc.svg",
            fmt="svg",
            field_name="VOC (ppb)",
        )
        png_voc = export_publication_map(
            proj,
            bundle,
            res,
            tmp_path / "override_voc.png",
            fmt="png",
            field_name="VOC (ppb)",
            dpi=300,
        )
        assert QImage(str(png_voc)).width() >= 3500
        svg_voc_txt = svg_voc.read_text(encoding="utf-8")
        assert "Sensor Measurements [VOC (ppb)]" in svg_voc_txt
        assert "Active Metric: VOC (ppb)" in svg_voc_txt
        assert "1400.00 ppb" in svg_voc_txt
        assert "WHO Annual AQG" not in svg_voc_txt

        # Original PM2.5 WHO + Inferno renderer & GPKG default style must remain 100% intact
        restored_rend = bundle.points_layer.renderer()
        assert isinstance(restored_rend, QgsGraduatedSymbolRenderer)
        assert restored_rend.classAttribute() == "pm 2.5 (ug/m3)"
        assert [r.label() for r in restored_rend.ranges()] == orig_labels
        assert restored_rend.sourceColorRamp().color(1.0).name().lower() == orig_ramp_top
        assert bundle.points_layer.customProperty("edi/active_field") == "pm 2.5 (ug/m3)"

        reopened_pts = QgsVectorLayer(f"{gpkg_path}|layername=sensor_measurements", "pts_chk", "ogr")
        assert reopened_pts.isValid()
        reopened_pts.loadDefaultStyle()
        assert isinstance(reopened_pts.renderer(), QgsGraduatedSymbolRenderer)
        assert reopened_pts.renderer().classAttribute() == "pm 2.5 (ug/m3)"
        assert [r.label() for r in reopened_pts.renderer().ranges()] == orig_labels

        # 4. Direct build_publication_layout(..., field_name="VOC (ppb)") also syncs legend bins
        lyt_voc = PrintLayoutComposer.build_publication_layout(
            proj,
            bundle,
            res,
            field_name="VOC (ppb)",
        )
        labels_voc = [it.text() for it in lyt_voc.items() if isinstance(it, QgsLayoutItemLabel)]
        assert "Sensor Measurements [VOC (ppb)]" in labels_voc
        assert bundle.points_layer.renderer().classAttribute() == "VOC (ppb)"

        # 5. External manual renderer swap & QgsSingleSymbolRenderer + edi/active_field fallback
        apply_publication_symbology(bundle, res, field_name="", classes=5)
        assert bundle.points_layer.renderer().classAttribute() == "pm 2.5 (ug/m3)"

        bundle.points_layer.setCustomProperty("edi/active_field", "pm 2.5 (Plume AQI)")
        bundle.points_layer.setRenderer(QgsSingleSymbolRenderer(QgsMarkerSymbol.createSimple({"size": "2"})))
        lyt_single = PrintLayoutComposer.build_publication_layout(proj, bundle, res, field_name="")
        labels_single = [it.text() for it in lyt_single.items() if isinstance(it, QgsLayoutItemLabel)]
        assert "Sensor Measurements [pm 2.5 (Plume AQI)]" in labels_single
        assert isinstance(bundle.points_layer.renderer(), QgsSingleSymbolRenderer)
    finally:
        proj.clear()


def test_polar_web_mercator_scalebar_and_curved_stereographic_arcs_no_crop(tmp_path: Path) -> None:
    """Regression test for DEFECT-M2-C10-01 (A/B/C): polar EPSG:3857 framing/scalebar & curved arcs."""
    fo = build_field_order(["PM2.5"])
    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)

    # 1. Sub-issues A & B: Polar 89.9N & 89.995N in EPSG:3857 under planimetric AND WGS84 ellipsoidal modes
    for lat_tag, pol_coords in (
        ("p899", [(15.0, 89.898), (45.0, 89.901), (95.0, 89.900)]),
        ("p89995", [(15.0, 89.994), (45.0, 89.996), (95.0, 89.995)]),
    ):
        pol_recs = [
            MergedRecord(
                source_row=i + 1,
                timestamp=1_771_500_000.0 + i * 20.0,
                datetime_utc="2026-02-19 12:00:00",
                latitude=lat,
                longitude=lon,
                values={"PM2.5": f"{12.0 + i:.1f}"},
                numeric_values={"PM2.5": float(12.0 + i)},
                regime="transit_interpolated",
                location_method="turn_damped_pchip",
                movement_mode="walking",
                confidence_score=88,
                uncertainty_radius_95_m=400.0,
                sigma_along_m=220.0,
                sigma_cross_m=140.0,
                azimuth_deg=45.0,
                speed_mps=1.5,
                gap_seconds=20.0,
                anchor_distance_m=0.0,
                session_id=1,
                dwell_cluster_id=None,
            )
            for i, (lon, lat) in enumerate(pol_coords)
        ]
        pol_seg = TrajectorySegment(
            segment_id=1,
            session_id=1,
            start_timestamp=1_771_500_000.0,
            end_timestamp=1_771_500_040.0,
            location_method="turn_damped_pchip",
            movement_mode="walking",
            length_m=1000.0,
            duration_s=40.0,
            mean_speed_mps=1.5,
            mean_confidence=88.0,
            mean_uncertainty_m=400.0,
            coordinates=[LonLat(lon=lon, lat=lat) for lon, lat in pol_coords],
            pollutant_means={"PM2.5": 13.0},
            pollutant_maxima={"PM2.5": 14.0},
        )
        ft, _ = infer_field_types(pol_recs, fo)
        res_pol = MergeResult(
            pol_recs,
            [pol_seg],
            [],
            [],
            fo,
            ["PM2.5"],
            ft,
            MergeDiagnostics(resolved_count=3, interpolated_count=3, detected_projected_epsg=3413),
        )

        for mode_tag, ellip_id in (("planimetric", ""), ("ellipsoidal", "WGS84")):
            p_pol = QgsProject()
            try:
                p_pol.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
                if ellip_id:
                    p_pol.setEllipsoid(ellip_id)
                b_pol = build_trajectory_layers(res_pol, p_pol, surface_mode="hex_grid")
                lay_pol = PrintLayoutComposer.build_publication_layout(p_pol, b_pol, res_pol)
                m_pol = next(it for it in lay_pol.items() if isinstance(it, QgsLayoutItemMap))
                sb_pol = next(it for it in lay_pol.items() if isinstance(it, QgsLayoutItemScaleBar))

                xf_3857 = QgsCoordinateTransform(wgs84, p_pol.crs(), p_pol.transformContext())
                actual_pts = [xf_3857.transform(QgsPointXY(lon, lat)) for lon, lat in pol_coords]
                assert all(m_pol.extent().contains(pt) for pt in actual_pts), (
                    f"{lat_tag} {mode_tag} cropped actual points: {actual_pts} vs {m_pol.extent()}"
                )
                assert sb_pol.minimumSize().width() >= 25.0
                assert sb_pol.rectWithFrame().width() >= 25.0

                if lat_tag == "p899":
                    out_png = export_publication_map(
                        p_pol,
                        b_pol,
                        res_pol,
                        tmp_path / f"c10_{lat_tag}_{mode_tag}.png",
                        fmt="png",
                        dpi=300,
                    )
                    qimg = QImage(str(out_png))
                    assert not qimg.isNull() and qimg.width() >= 3500
                    px_per_mm = qimg.width() / 297.0
                    x0_px = int(round(22.0 * px_per_mm))
                    x1_px = int(round(180.0 * px_per_mm))
                    y0_px = int(round(48.0 * px_per_mm))
                    y1_px = int(round(166.0 * px_per_mm))
                    feat_px = 0
                    for py in range(y0_px, y1_px, 2):
                        for px in range(x0_px, x1_px, 2):
                            c = qimg.pixelColor(px, py)
                            hi = max(c.red(), c.green(), c.blue())
                            lo = min(c.red(), c.green(), c.blue())
                            if (hi - lo >= 35) or (hi < 90):
                                feat_px += 1
                    assert feat_px >= 250, f"{mode_tag} rendered blank map canvas ({feat_px} px)"
            finally:
                p_pol.clear()

    # 2. Sub-issue C: 21-point perimeter & centerline densification on curved polar stereographic CRSs
    curved_cases = (
        (
            "EPSG:3413",
            [(-175.0, 89.900), (-135.0, 89.900), (-90.0, 89.900), (-45.0, 89.900), (0.0, 89.900), (1.0, 89.900)],
        ),
        (
            "EPSG:3995",
            [(-130.0, 89.900), (-90.0, 89.900), (-45.0, 89.900), (0.0, 89.900), (45.0, 89.900), (46.0, 89.900)],
        ),
        (
            "EPSG:3031",
            [(-130.0, -89.900), (-90.0, -89.900), (-45.0, -89.900), (0.0, -89.900), (45.0, -89.900), (46.0, -89.900)],
        ),
        (
            "EPSG:3413",
            [(-45.0, 72.0), (-45.0, 76.0), (-45.0, 80.0), (-45.0, 84.0), (-45.0, 87.0), (-45.0, 89.5)],
        ),
    )
    for crs_str, arc_coords in curved_cases:
        arc_recs = [
            MergedRecord(
                source_row=i + 1,
                timestamp=1_771_500_000.0 + i * 20.0,
                datetime_utc="2026-02-19 12:00:00",
                latitude=lat,
                longitude=lon,
                values={"PM2.5": "15.0"},
                numeric_values={"PM2.5": 15.0},
                regime="exact_match",
                location_method="exact_match",
                movement_mode="walking",
                confidence_score=95,
                uncertainty_radius_95_m=None,
                sigma_along_m=None,
                sigma_cross_m=None,
                azimuth_deg=90.0,
                speed_mps=1.5,
                gap_seconds=20.0,
                anchor_distance_m=0.0,
                session_id=1,
                dwell_cluster_id=None,
            )
            for i, (lon, lat) in enumerate(arc_coords)
        ]
        ft_a, _ = infer_field_types(arc_recs, fo)
        res_arc = MergeResult(
            arc_recs,
            [],
            [],
            [],
            fo,
            ["PM2.5"],
            ft_a,
            MergeDiagnostics(resolved_count=len(arc_coords), detected_projected_epsg=3413),
        )
        p_arc = QgsProject()
        try:
            p_arc.setCrs(QgsCoordinateReferenceSystem(crs_str))
            b_arc = build_trajectory_layers(res_arc, p_arc, surface_mode="none")
            xf_arc = QgsCoordinateTransform(wgs84, p_arc.crs(), p_arc.transformContext())
            pts_arc = [xf_arc.transform(QgsPointXY(lon, lat)) for lon, lat in arc_coords]
            for psize, orient in (("A3", "portrait"), ("A4", "landscape")):
                lay_arc = PrintLayoutComposer.build_publication_layout(
                    p_arc,
                    b_arc,
                    res_arc,
                    page_size=psize,
                    orientation=orient,
                )
                m_arc = next(it for it in lay_arc.items() if isinstance(it, QgsLayoutItemMap))
                contained = sum(1 for pt in pts_arc if m_arc.extent().contains(pt))
                assert contained == len(pts_arc), (
                    f"{crs_str} {psize} {orient} cropped {len(pts_arc) - contained}/{len(pts_arc)} curved points"
                )
        finally:
            p_arc.clear()


def test_full_globe_cross_origin_bipolar_and_wide_ellipsoidal_scalebar(tmp_path: Path) -> None:
    """Regression test for DEFECT-M2-C12-01 (A/B/C): global/cross-origin extents, bipolar & scalebar."""
    fo = build_field_order(["PM2.5"])
    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)

    def _mk_res(coords: list[tuple[float, float]]) -> MergeResult:
        recs = [
            MergedRecord(
                source_row=i + 1,
                timestamp=1_771_500_000.0 + i * 20.0,
                datetime_utc="2026-02-19 12:00:00",
                latitude=lat,
                longitude=lon,
                values={"PM2.5": f"{12.0 + i:.1f}"},
                numeric_values={"PM2.5": float(12.0 + i)},
                regime="exact_match",
                location_method="exact_match",
                movement_mode="walking",
                confidence_score=90,
                uncertainty_radius_95_m=None,
                sigma_along_m=None,
                sigma_cross_m=None,
                azimuth_deg=45.0,
                speed_mps=1.5,
                gap_seconds=20.0,
                anchor_distance_m=0.0,
                session_id=1,
                dwell_cluster_id=None,
            )
            for i, (lon, lat) in enumerate(coords)
        ]
        segs = [
            TrajectorySegment(
                segment_id=1,
                session_id=1,
                start_timestamp=1_771_500_000.0,
                end_timestamp=1_771_500_040.0,
                location_method="exact_match",
                movement_mode="walking",
                length_m=1000.0,
                duration_s=40.0,
                mean_speed_mps=1.5,
                mean_confidence=90.0,
                mean_uncertainty_m=0.0,
                coordinates=[LonLat(lon, lat) for lon, lat in coords],
                pollutant_means={"PM2.5": 13.0},
                pollutant_maxima={"PM2.5": 14.0},
            )
        ]
        ft, _ = infer_field_types(recs, fo)
        return MergeResult(
            recs,
            segs,
            [],
            [],
            fo,
            ["PM2.5"],
            ft,
            MergeDiagnostics(resolved_count=len(coords)),
        )

    p3857 = QgsProject()
    p4326 = QgsProject()
    p3413 = QgsProject()
    try:
        p3857.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        xf_3857 = QgsCoordinateTransform(wgs84, p3857.crs(), p3857.transformContext())

        # 1. Sub-issue A1: Full-globe WGS84 caller extent (-180, -90, 180, 90) on Turin AND 89.9N polar data
        turin_coords = [(7.680, 45.068), (7.685, 45.071), (7.690, 45.074)]
        res_turin = _mk_res(turin_coords)
        b_turin = build_trajectory_layers(res_turin, p3857, surface_mode="none", group_name="C12_A1_Turin")
        lay_a1 = PrintLayoutComposer.build_publication_layout(
            p3857,
            b_turin,
            res_turin,
            extent=QgsRectangle(-180.0, -90.0, 180.0, 90.0),
        )
        m_a1 = next(it for it in lay_a1.items() if isinstance(it, QgsLayoutItemMap))
        pts_turin = [xf_3857.transform(QgsPointXY(lon, lat)) for lon, lat in turin_coords]
        assert m_a1.extent().width() >= 38_000_000.0
        assert all(m_a1.extent().contains(pt) for pt in pts_turin)

        pol_coords = [(15.0, 89.898), (45.0, 89.901), (95.0, 89.900)]
        res_pol = _mk_res(pol_coords)
        b_pol = build_trajectory_layers(res_pol, p3857, surface_mode="none", group_name="C12_A1_Pol")
        lay_a1_pol = PrintLayoutComposer.build_publication_layout(
            p3857,
            b_pol,
            res_pol,
            extent=QgsRectangle(-180.0, -90.0, 180.0, 90.0),
        )
        m_a1_pol = next(it for it in lay_a1_pol.items() if isinstance(it, QgsLayoutItemMap))
        pts_pol = [xf_3857.transform(QgsPointXY(lon, lat)) for lon, lat in pol_coords]
        assert all(m_a1_pol.extent().contains(pt) for pt in pts_pol)

        # 2. Sub-issue A2: Cross-origin union_bbox + local Turin WGS84 caller extent & wide 176-deg polar extent
        res_mc = _mk_res([(-46.63, -23.55), (7.680, 45.068), (7.690, 45.074)])
        b_mc = build_trajectory_layers(res_mc, p3857, surface_mode="none", group_name="C12_A2_MC")
        lay_mc = PrintLayoutComposer.build_publication_layout(
            p3857,
            b_mc,
            res_mc,
            extent=QgsRectangle(7.675, 45.065, 7.695, 45.078),
        )
        m_mc = next(it for it in lay_mc.items() if isinstance(it, QgsLayoutItemMap))
        assert 1500.0 <= m_mc.extent().width() <= 5000.0
        assert all(m_mc.extent().contains(pt) for pt in pts_turin)

        p3413.setCrs(QgsCoordinateReferenceSystem("EPSG:3413"))
        xf_3413 = QgsCoordinateTransform(wgs84, p3413.crs(), p3413.transformContext())
        ring_coords = [(-170.0, 89.90), (-90.0, 89.90), (0.0, 89.90), (90.0, 89.90)]
        res_ring = _mk_res(ring_coords)
        b_ring = build_trajectory_layers(res_ring, p3413, surface_mode="none")
        lay_ring = PrintLayoutComposer.build_publication_layout(
            p3413,
            b_ring,
            res_ring,
            extent=QgsRectangle(-175.0, 89.89, 1.0, 89.91),
        )
        m_ring = next(it for it in lay_ring.items() if isinstance(it, QgsLayoutItemMap))
        for lon, lat in ((-170.0, 89.90), (-90.0, 89.90), (0.0, 89.90)):
            assert m_ring.extent().contains(xf_3413.transform(QgsPointXY(lon, lat)))

        # 3. Sub-issue B: Bipolar [-89.9S, 45.071N, +89.9N] in EPSG:3857 contains 3/3 + exact +-90 guard
        bip_coords = [(-70.0, -89.9), (7.685, 45.071), (45.0, 89.9)]
        res_bip = _mk_res(bip_coords)
        b_bip = build_trajectory_layers(res_bip, p3857, surface_mode="none", group_name="C12_B_Bip")
        lay_bip = PrintLayoutComposer.build_publication_layout(p3857, b_bip, res_bip)
        m_bip = next(it for it in lay_bip.items() if isinstance(it, QgsLayoutItemMap))
        pts_bip = [xf_3857.transform(QgsPointXY(lon, lat)) for lon, lat in bip_coords]
        assert all(m_bip.extent().contains(pt) for pt in pts_bip)

        pole_coords = [(-70.0, -90.0), (0.0, 0.0), (45.0, 90.0)]
        res_pole = _mk_res(pole_coords)
        b_pole = build_trajectory_layers(res_pole, p3857, surface_mode="none", group_name="C12_B_Pole")
        lay_pole = PrintLayoutComposer.build_publication_layout(p3857, b_pole, res_pole)
        m_pole = next(it for it in lay_pole.items() if isinstance(it, QgsLayoutItemMap))
        assert math.isfinite(m_pole.extent().width()) and math.isfinite(m_pole.extent().height())

        # 4. Sub-issue C: Wide-longitude [-175, 0, +175] in EPSG:4326 & EPSG:3857 under WGS84 ellipsoid
        wide_coords = [(-175.0, 45.0), (0.0, 45.0), (175.0, 45.0)]
        res_wide = _mk_res(wide_coords)

        p4326.setCrs(wgs84)
        p4326.setEllipsoid("WGS84")
        p3857.setEllipsoid("WGS84")

        for tag, proj_cur in (("4326", p4326), ("3857", p3857)):
            b_w = build_trajectory_layers(
                res_wide,
                proj_cur,
                surface_mode="none",
                group_name=f"C12_C_{tag}",
            )
            lay_w = PrintLayoutComposer.build_publication_layout(proj_cur, b_w, res_wide)
            m_w = next(it for it in lay_w.items() if isinstance(it, QgsLayoutItemMap))
            sb_w = next(it for it in lay_w.items() if isinstance(it, QgsLayoutItemScaleBar))

            xf_w = QgsCoordinateTransform(wgs84, proj_cur.crs(), proj_cur.transformContext())
            for lon, lat in wide_coords:
                assert m_w.extent().contains(xf_w.transform(QgsPointXY(lon, lat)))

            sb_min_w = float(sb_w.minimumSize().width())
            assert math.isfinite(sb_min_w)
            assert 25.0 <= sb_min_w <= 75.0
            assert sb_w.unitLabel() == "km"
            disp_seg = (
                sb_w.unitsPerSegment() / sb_w.mapUnitsPerScaleBarUnit()
                if sb_w.units() == QgsUnitTypes.DistanceUnit.DistanceUnknownUnit
                else sb_w.unitsPerSegment()
            )
            assert 1000.0 <= disp_seg <= 5000.0

            svg_w = export_publication_map(
                proj_cur,
                b_w,
                res_wide,
                tmp_path / f"c12_wide_{tag}.svg",
                fmt="svg",
            )
            svg_txt = svg_w.read_text(encoding="utf-8")
            assert "100°N" not in svg_txt and "100°S" not in svg_txt
            assert re.search(r"[1-9],\d{3}\s*km", svg_txt) is not None

            png_w = export_publication_map(
                proj_cur,
                b_w,
                res_wide,
                tmp_path / f"c12_wide_{tag}.png",
                fmt="png",
                dpi=300,
            )
            qimg_w = QImage(str(png_w))
            assert not qimg_w.isNull() and qimg_w.width() >= 3500

            # Verify zero backwards black scale-bar bleed in left page margin (x < 6 mm) at scalebar y!
            px_per_mm = qimg_w.width() / 297.0
            sb_y_px = int(round(178.0 * px_per_mm))
            for lx_px in range(int(round(1.0 * px_per_mm)), int(round(6.0 * px_per_mm)), 2):
                c_margin = qimg_w.pixelColor(lx_px, sb_y_px)
                assert c_margin.red() > 200 and c_margin.green() > 200 and c_margin.blue() > 200

            # Verify rendered feature pixels inside map canvas (confirming non-blank global render!)
            feat_px = 0
            for py in range(int(round(55.0 * px_per_mm)), int(round(150.0 * px_per_mm)), 2):
                for px in range(int(round(14.0 * px_per_mm)), int(round(198.0 * px_per_mm)), 2):
                    c = qimg_w.pixelColor(px, py)
                    if max(c.red(), c.green(), c.blue()) - min(c.red(), c.green(), c.blue()) >= 35:
                        feat_px += 1
            assert feat_px >= 400
    finally:
        p3413.clear()
        p4326.clear()
        p3857.clear()
