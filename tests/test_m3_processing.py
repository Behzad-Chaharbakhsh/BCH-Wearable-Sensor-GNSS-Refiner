# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Milestone 3 Unit & Integration Tests for QGIS Processing Provider & Algorithms (F16)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest
from qgis.core import (
    QgsApplication,
    QgsProcessing,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingFeedback,
    QgsProject,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt import sip

from environmental_data_interpolator.processing import (
    CrossValidateTrajectoryAlgorithm,
    EnvDataInterpolatorProvider,
    ExportPublicationOutputsAlgorithm,
    ReconstructTrajectoryAlgorithm,
)


def _ensure_qgis_and_processing() -> QgsApplication:
    app = QgsApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QgsApplication.setPrefixPath("/usr", True)
        app = QgsApplication([], False)
        app.initQgis()
        setattr(sys, "_edi_qgs_app", app)
    from processing.core.Processing import Processing

    Processing.initialize()
    return app


_QGS_APP = _ensure_qgis_and_processing()
SAMPLE_DIR = Path(__file__).resolve().parents[1] / "environmental_data_interpolator" / "sample"


@pytest.fixture()
def registered_provider():
    registry = QgsApplication.processingRegistry()
    existing = registry.providerById("env_data_interpolator")
    if existing is not None:
        registry.removeProvider(existing)
    provider = EnvDataInterpolatorProvider()
    assert registry.addProvider(provider) is True
    yield provider
    live = registry.providerById("env_data_interpolator")
    if live is not None and not sip.isdeleted(live):
        registry.removeProvider(live)


@pytest.fixture()
def sample_slice_files(tmp_path: Path) -> tuple[Path, Path]:
    src_m = (SAMPLE_DIR / "user_measures_20260219_20260226_1.csv").read_text(encoding="utf-8").splitlines()
    src_p = (SAMPLE_DIR / "user_positions_20260219_20260226_1.csv").read_text(encoding="utf-8").splitlines()
    m_path = tmp_path / "slice_measures.csv"
    p_path = tmp_path / "slice_positions.csv"
    m_path.write_text("\n".join(src_m[:180]) + "\n", encoding="utf-8")
    p_path.write_text("\n".join(src_p[:70]) + "\n", encoding="utf-8")
    return m_path, p_path


class _RecordingFeedback(QgsProcessingFeedback):
    def __init__(self, cancel_at_pct: float | None = None) -> None:
        super().__init__()
        self.cancel_at_pct = cancel_at_pct
        self.progress_events: list[float] = []
        self.warnings: list[str] = []

    def setProgress(self, progress: float) -> None:
        self.progress_events.append(float(progress))
        super().setProgress(progress)
        if self.cancel_at_pct is not None and progress >= self.cancel_at_pct:
            self.cancel()

    def pushWarning(self, warning: str) -> None:
        self.warnings.append(str(warning))
        super().pushWarning(warning)


def test_provider_registration_metadata_icons_and_clean_unload(monkeypatch: pytest.MonkeyPatch) -> None:
    from qgis.core import Qgis
    from environmental_data_interpolator.processing.algorithms import make_qgs_field

    for cls_alg in (
        ReconstructTrajectoryAlgorithm,
        CrossValidateTrajectoryAlgorithm,
        ExportPublicationOutputsAlgorithm,
    ):
        inst = cls_alg()
        assert isinstance(inst.createInstance(), cls_alg)
        assert len(inst.shortHelpString()) > 20

    f_legacy = make_qgs_field("pm25", "double")
    assert f_legacy.name() == "pm25"

    import environmental_data_interpolator.processing.algorithms as alg_mod
    from qgis.PyQt.QtCore import QMetaType

    captured_args: list[tuple[object, ...]] = []
    monkeypatch.setattr(Qgis, "QGIS_VERSION_INT", 33800)
    monkeypatch.setattr(alg_mod, "QgsField", lambda *a: (captured_args.append(a), f_legacy)[1])
    f_modern = make_qgs_field("pm25", "double")
    assert f_modern.name() == "pm25"
    assert captured_args == [("pm25", QMetaType.Type.Double)]

    registry = QgsApplication.processingRegistry()
    old = registry.providerById("env_data_interpolator")
    if old is not None:
        registry.removeProvider(old)

    provider = EnvDataInterpolatorProvider()
    assert provider.id() == "env_data_interpolator"
    assert provider.name() == "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"
    assert "BCH" in provider.longName()
    assert not provider.icon().isNull()
    assert Path(provider.svgIconPath()).is_file()

    assert registry.addProvider(provider) is True
    expected_ids = (
        "env_data_interpolator:reconstruct_trajectory",
        "env_data_interpolator:cross_validate_trajectory",
        "env_data_interpolator:export_publication_outputs",
    )
    for alg_id in expected_ids:
        alg = registry.algorithmById(alg_id)
        assert alg is not None
        clone_inst = alg.createInstance()
        assert clone_inst is not None and clone_inst is not alg

    registry.removeProvider(provider)
    assert registry.providerById("env_data_interpolator") is None
    for alg_id in expected_ids:
        assert registry.algorithmById(alg_id) is None


def test_reconstruct_trajectory_temporary_outputs_and_modeler_chaining(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = _RecordingFeedback()

    res = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": m_path,
            "POSITIONS_FILE": p_path,
            "INTERPOLATION_METHOD": "turn_damped_pchip",
            "OUTPUT_POINTS": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_ROUTES": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_UNCERTAINTY": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_CSV": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_HTML_REPORT": QgsProcessing.TEMPORARY_OUTPUT,
        },
        context=ctx,
        feedback=fb,
    )

    assert res["TOTAL_MEASURES"] == 179
    assert res["RESOLVED_COUNT"] > 0
    assert res["INTERPOLATED_COUNT"] >= 0
    assert res["OUTLIERS_FILTERED"] >= 0
    assert len(fb.progress_events) >= 2 and fb.progress_events[-1] == 100.0

    pts_lyr = ctx.getMapLayer(res["OUTPUT_POINTS"]) if isinstance(res["OUTPUT_POINTS"], str) else res["OUTPUT_POINTS"]
    rts_lyr = ctx.getMapLayer(res["OUTPUT_ROUTES"]) if isinstance(res["OUTPUT_ROUTES"], str) else res["OUTPUT_ROUTES"]
    unc_lyr = (
        ctx.getMapLayer(res["OUTPUT_UNCERTAINTY"])
        if isinstance(res["OUTPUT_UNCERTAINTY"], str)
        else res["OUTPUT_UNCERTAINTY"]
    )
    assert isinstance(pts_lyr, QgsVectorLayer) and pts_lyr.isValid() and pts_lyr.featureCount() == res["RESOLVED_COUNT"]
    assert QgsWkbTypes.geometryType(pts_lyr.wkbType()) == QgsWkbTypes.GeometryType.PointGeometry
    assert isinstance(rts_lyr, QgsVectorLayer) and rts_lyr.isValid() and rts_lyr.featureCount() > 0
    assert QgsWkbTypes.geometryType(rts_lyr.wkbType()) == QgsWkbTypes.GeometryType.LineGeometry
    assert isinstance(unc_lyr, QgsVectorLayer) and unc_lyr.isValid() and unc_lyr.featureCount() > 0
    assert QgsWkbTypes.geometryType(unc_lyr.wkbType()) == QgsWkbTypes.GeometryType.PolygonGeometry

    assert Path(res["OUTPUT_CSV"]).is_file()
    assert Path(res["OUTPUT_HTML_REPORT"]).is_file()

    # Modeler chaining: feed OUTPUT_POINTS into native:buffer & OUTPUT_ROUTES into cross_validate_trajectory
    buf_res = processing.run(
        "native:buffer",
        {
            "INPUT": pts_lyr,
            "DISTANCE": 0.0002,
            "OUTPUT": QgsProcessing.TEMPORARY_OUTPUT,
        },
        context=ctx,
    )
    buf_lyr = ctx.getMapLayer(buf_res["OUTPUT"]) if isinstance(buf_res["OUTPUT"], str) else buf_res["OUTPUT"]
    assert isinstance(buf_lyr, QgsVectorLayer) and buf_lyr.featureCount() == pts_lyr.featureCount()

    cv_chained = processing.run(
        "env_data_interpolator:cross_validate_trajectory",
        {
            "POSITIONS_FILE": p_path,
            "ROAD_NETWORK": rts_lyr,
            "METHODS": ["offline_hmm_network", "legacy_nearest"],
            "HOLDOUT_MODES": "loocv",
            "OUTPUT_JSON": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_CHART": QgsProcessing.TEMPORARY_OUTPUT,
        },
        context=ctx,
    )
    assert cv_chained["BEST_METHOD"] in {"offline_hmm_network", "legacy_nearest"}

    del pts_lyr, rts_lyr, unc_lyr, buf_lyr


def test_reconstruct_gpkg_fid_collision_aux_kml_empty_road_and_cancellation(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    _, p_path = sample_slice_files
    fid_csv = tmp_path / "measures_with_fid.csv"
    fid_csv.write_text(
        "timestamp,fid,pm 2.5 (ug/m3)\n"
        "1771500269,101.5,24.2\n"
        "1771500329,102.5,26.8\n"
        "1771500389,103.5,25.1\n",
        encoding="utf-8",
    )
    gpkg_pts = tmp_path / "pts_fid.gpkg"
    empty_road = QgsVectorLayer("LineString?crs=EPSG:4326", "empty_roads", "memory")
    fb_warn = _RecordingFeedback()

    res_fid = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": fid_csv,
            "POSITIONS_FILE": p_path,
            "AUX_KML_FILE": SAMPLE_DIR / "user_positions.kml",
            "ROAD_NETWORK": empty_road,
            "INTERPOLATION_METHOD": 3,
            "OUTPUT_POINTS": str(gpkg_pts),
            "OUTPUT_ROUTES": "SKIP_OUTPUT",
            "OUTPUT_UNCERTAINTY": "",
            "OUTPUT_CSV": None,
            "OUTPUT_HTML_REPORT": "",
        },
        feedback=fb_warn,
    )
    assert gpkg_pts.is_file()
    assert res_fid["OUTPUT_ROUTES"] == ""
    assert res_fid["OUTPUT_CSV"] == ""
    assert any("0 features" in w for w in fb_warn.warnings)

    reloaded_pts = QgsVectorLayer(str(gpkg_pts), "chk", "ogr")
    assert reloaded_pts.isValid()
    field_names = [f.name() for f in reloaded_pts.fields()]
    assert "source_fid" in field_names
    for feat in reloaded_pts.getFeatures():
        pt = feat.geometry().asPoint()
        assert not (abs(pt.x()) < 1e-6 and abs(pt.y()) < 1e-6)
    del reloaded_pts, empty_road

    # Cancellation: pre-canceled and mid-run canceled
    alg = ReconstructTrajectoryAlgorithm()
    alg.initAlgorithm()
    fb_pre = _RecordingFeedback()
    fb_pre.cancel()
    out_pre = alg.processAlgorithm(
        {"MEASURES_CSV": str(fid_csv), "POSITIONS_FILE": str(p_path)},
        QgsProcessingContext(),
        fb_pre,
    )
    assert out_pre == {}

    fb_mid = _RecordingFeedback(cancel_at_pct=15.0)
    out_mid = alg.processAlgorithm(
        {"MEASURES_CSV": str(fid_csv), "POSITIONS_FILE": str(p_path)},
        QgsProcessingContext(),
        fb_mid,
    )
    assert out_mid == {}


def test_cross_validate_trajectory_dual_enum_formats_and_outputs(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    _, p_path = sample_slice_files
    out_json = tmp_path / "cv_metrics.json"
    out_svg = tmp_path / "cv_plot.svg"

    res = processing.run(
        "env_data_interpolator:cross_validate_trajectory",
        {
            "POSITIONS_FILE": p_path,
            "METHODS": ["turn_damped_pchip", "kalman_rts", "legacy_nearest"],
            "HOLDOUT_MODES": "loocv,block_60s",
            "ENABLE_SPIKE_FILTER": True,
            "OUTPUT_JSON": out_json,
            "OUTPUT_CHART": out_svg,
        },
    )
    assert out_json.is_file()
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert "metrics" in payload and len(payload["metrics"]) >= 4
    assert out_svg.is_file() and out_svg.read_text(encoding="utf-8").startswith("<svg")
    assert res["BEST_METHOD"] in {"turn_damped_pchip", "kalman_rts", "legacy_nearest"}
    assert res["BEST_MEDIAN_ERROR_M"] >= 0.0
    assert res["BEST_RMSE_M"] >= 0.0
    assert 0.0 <= res["EMPIRICAL_COV_95"] <= 1.0

    # Also test integer index lists
    res_idx = processing.run(
        "env_data_interpolator:cross_validate_trajectory",
        {
            "POSITIONS_FILE": str(p_path),
            "METHODS": [3, 7],
            "HOLDOUT_MODES": [0],
            "OUTPUT_JSON": "",
            "OUTPUT_CHART": tmp_path / "cv_idx.png",
        },
    )
    assert res_idx["OUTPUT_JSON"] == ""
    assert Path(res_idx["OUTPUT_CHART"]).read_bytes().startswith(b"\x89PNG")


def test_export_publication_outputs_isolation_and_invalid_parameter_errors(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    m_path, p_path = sample_slice_files
    global_layers_before = set(QgsProject.instance().mapLayers().keys())

    out_gpkg = tmp_path / "pub" / "turin_bundle.gpkg"
    out_pdf = tmp_path / "pub" / "map.pdf"
    out_png = tmp_path / "pub" / "map.png"
    out_svg = tmp_path / "pub" / "map.svg"
    out_c_png = tmp_path / "pub" / "chart.png"
    out_c_svg = tmp_path / "pub" / "chart.svg"
    out_html = tmp_path / "pub" / "report.html"

    res = processing.run(
        "env_data_interpolator:export_publication_outputs",
        {
            "MEASURES_CSV": m_path,
            "POSITIONS_FILE": p_path,
            "TARGET_FIELD": "pm 10 (ug/m3)",
            "SURFACE_MODE": "corridor",
            "COLOR_RAMP": "Viridis",
            "CHART_THEME": "Journal Publication",
            "BASEMAP_PRESET": "Offline Clean Graticule",
            "OUTPUT_GPKG": out_gpkg,
            "OUTPUT_MAP_PDF": out_pdf,
            "OUTPUT_MAP_PNG": out_png,
            "OUTPUT_MAP_SVG": out_svg,
            "OUTPUT_CHART_PNG": out_c_png,
            "OUTPUT_CHART_SVG": out_c_svg,
            "OUTPUT_HTML_REPORT": out_html,
        },
    )

    assert set(QgsProject.instance().mapLayers().keys()) == global_layers_before
    assert Path(res["OUTPUT_GPKG"]).is_file() and out_gpkg.stat().st_size > 4096
    assert out_pdf.read_bytes().startswith(b"%PDF-")
    assert out_png.read_bytes().startswith(b"\x89PNG")
    assert "<svg" in out_svg.read_text(encoding="utf-8")
    assert out_c_png.read_bytes().startswith(b"\x89PNG")
    assert out_c_svg.read_text(encoding="utf-8").startswith("<svg")
    assert out_html.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    assert list((tmp_path / "pub").glob("._edi_spark_*.svg")) == []

    # Invalid inputs & ToS-banned basemap rejections
    bad_pt_layer = QgsVectorLayer("Point?crs=EPSG:4326", "bad_pts", "memory")
    with pytest.raises(QgsProcessingException):
        processing.run(
            "env_data_interpolator:reconstruct_trajectory",
            {"MEASURES_CSV": m_path, "POSITIONS_FILE": p_path, "ROAD_NETWORK": bad_pt_layer},
        )
    del bad_pt_layer

    with pytest.raises(QgsProcessingException):
        processing.run(
            "env_data_interpolator:reconstruct_trajectory",
            {"MEASURES_CSV": tmp_path / "missing.csv", "POSITIONS_FILE": p_path},
        )

    with pytest.raises(QgsProcessingException):
        alg = ReconstructTrajectoryAlgorithm()
        alg.initAlgorithm()
        alg.processAlgorithm(
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "DWELL_RADIUS_M": -5.0},
            QgsProcessingContext(),
            QgsProcessingFeedback(),
        )

    with pytest.raises(QgsProcessingException):
        processing.run(
            "env_data_interpolator:export_publication_outputs",
            {
                "MEASURES_CSV": m_path,
                "POSITIONS_FILE": p_path,
                "BASEMAP_PRESET": "Google Satellite",
            },
        )

    with pytest.raises(QgsProcessingException):
        processing.run(
            "env_data_interpolator:export_publication_outputs",
            {
                "MEASURES_CSV": m_path,
                "POSITIONS_FILE": p_path,
                "TARGET_FIELD": "NON_EXISTENT_POLLUTANT_XYZ",
            },
        )


def test_inline_provider_registration_retains_python_wrapper_and_unloads(
    sample_slice_files: tuple[Path, Path],
) -> None:
    import gc
    import weakref
    import processing
    from environmental_data_interpolator.processing import provider as prov_mod

    reg_init = QgsApplication.processingRegistry()
    old = reg_init.providerById("env_data_interpolator")
    if old is not None:
        reg_init.removeProvider(old)
    del old
    gc.collect()

    # 1. Standalone unregistered instantiation must not pin or leak
    def _inspect_standalone() -> weakref.ReferenceType[EnvDataInterpolatorProvider]:
        standalone = EnvDataInterpolatorProvider()
        assert standalone.id() == "env_data_interpolator"
        assert not standalone.icon().isNull()
        assert len(prov_mod._LIVE_PROVIDERS) == 0
        return weakref.ref(standalone)

    wr_standalone = _inspect_standalone()
    gc.collect()
    assert wr_standalone() is None
    assert len(prov_mod._LIVE_PROVIDERS) == 0

    # 2. Inline addProvider(EnvDataInterpolatorProvider()) retains all 3 algorithms across GC
    def _register_inline_without_holding_ref() -> weakref.ReferenceType[EnvDataInterpolatorProvider]:
        reg_local = QgsApplication.processingRegistry()
        prov_inline = EnvDataInterpolatorProvider()
        wref = weakref.ref(prov_inline)
        assert reg_local.addProvider(prov_inline) is True
        return wref

    wr_inline = _register_inline_without_holding_ref()
    gc.collect()
    assert wr_inline() is not None
    assert len(prov_mod._LIVE_PROVIDERS) == 1

    # Duplicate addProvider rejection must not leak the rejected wrapper
    def _attempt_duplicate() -> weakref.ReferenceType[EnvDataInterpolatorProvider]:
        dup = EnvDataInterpolatorProvider()
        w_dup = weakref.ref(dup)
        assert QgsApplication.processingRegistry().addProvider(dup) is False
        return w_dup

    wr_dup = _attempt_duplicate()
    gc.collect()
    assert wr_dup() is None
    assert len(prov_mod._LIVE_PROVIDERS) == 1

    live = QgsApplication.processingRegistry().providerById("env_data_interpolator")
    assert isinstance(live, EnvDataInterpolatorProvider)
    for alg_suffix in ("reconstruct_trajectory", "cross_validate_trajectory", "export_publication_outputs"):
        assert QgsApplication.processingRegistry().algorithmById(f"env_data_interpolator:{alg_suffix}") is not None
    del live

    m_path, p_path = sample_slice_files
    res = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": m_path,
            "POSITIONS_FILE": p_path,
            "OUTPUT_POINTS": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_ROUTES": "SKIP_OUTPUT",
            "OUTPUT_UNCERTAINTY": "SKIP_OUTPUT",
            "OUTPUT_CSV": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )
    assert res["RESOLVED_COUNT"] > 0

    QgsApplication.processingRegistry().removeProvider("env_data_interpolator")
    gc.collect()
    assert QgsApplication.processingRegistry().providerById("env_data_interpolator") is None
    assert wr_inline() is None
    assert len(prov_mod._LIVE_PROVIDERS) == 0

    # 3. 10 repeated addProvider + removeProvider reload cycles must leave 0 alive weakrefs
    cycle_refs: list[weakref.ReferenceType[EnvDataInterpolatorProvider]] = []
    for _ in range(10):
        def _cycle() -> None:
            p_cyc = EnvDataInterpolatorProvider()
            cycle_refs.append(weakref.ref(p_cyc))
            assert QgsApplication.processingRegistry().addProvider(p_cyc) is True

        _cycle()
        QgsApplication.processingRegistry().removeProvider("env_data_interpolator")
        gc.collect()

    assert sum(1 for r in cycle_refs if r() is not None) == 0
    assert len(prov_mod._LIVE_PROVIDERS) == 0


def test_deleted_sip_vector_layer_guarded_in_processing_run_and_direct_calls(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing
    from environmental_data_interpolator.processing.algorithms import FlexibleFeatureSourceParameter

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    dead_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadRoad", "memory")
    sip.delete(dead_lyr)

    src_param = FlexibleFeatureSourceParameter("ROAD_NETWORK", "Road network")
    assert src_param.checkValueIsAcceptable(dead_lyr, ctx) is False

    alg_specs = [
        (
            "env_data_interpolator:reconstruct_trajectory",
            ReconstructTrajectoryAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "ROAD_NETWORK": dead_lyr},
        ),
        (
            "env_data_interpolator:cross_validate_trajectory",
            CrossValidateTrajectoryAlgorithm,
            {"POSITIONS_FILE": str(p_path), "ROAD_NETWORK": dead_lyr},
        ),
        (
            "env_data_interpolator:export_publication_outputs",
            ExportPublicationOutputsAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "ROAD_NETWORK": dead_lyr},
        ),
    ]
    for alg_id, alg_cls, params in alg_specs:
        alg = alg_cls()
        alg.initAlgorithm()
        ok, err_msg = alg.checkParameterValues(params, ctx)
        assert ok is False and "deleted" in err_msg.lower()
        assert alg.validateInputCrs(params, ctx) is False

        with pytest.raises(QgsProcessingException, match="deleted"):
            alg.processAlgorithm(params, ctx, fb)

        with pytest.raises(QgsProcessingException):
            processing.run(alg_id, params, context=ctx, feedback=fb)


def test_case_colliding_columns_fid_and_pm10_across_all_gpkg_sinks(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    _, p_path = sample_slice_files
    collide_csv = tmp_path / "case_collide.csv"
    collide_csv.write_text(
        "timestamp,fid,FID,pm10,PM10,confidence\n"
        "1771518305,10.1,20.2,31.5,32.5,91.0\n"
        "1771518365,11.1,21.2,33.5,34.5,92.0\n"
        "1771518425,12.1,22.2,35.5,36.5,93.0\n"
        "1771518485,13.1,23.2,37.5,38.5,94.0\n",
        encoding="utf-8",
    )
    pts_gpkg = tmp_path / "collide_pts.gpkg"
    rts_gpkg = tmp_path / "collide_rts.gpkg"
    unc_gpkg = tmp_path / "collide_unc.gpkg"

    processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": collide_csv,
            "POSITIONS_FILE": p_path,
            "INTERPOLATION_METHOD": "turn_damped_pchip",
            "OUTPUT_POINTS": pts_gpkg,
            "OUTPUT_ROUTES": rts_gpkg,
            "OUTPUT_UNCERTAINTY": unc_gpkg,
            "OUTPUT_CSV": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )

    for gpkg_file in (pts_gpkg, rts_gpkg, unc_gpkg):
        assert gpkg_file.is_file()

    pts_lyr = QgsVectorLayer(str(pts_gpkg), "pts", "ogr")
    rts_lyr = QgsVectorLayer(str(rts_gpkg), "rts", "ogr")
    unc_lyr = QgsVectorLayer(str(unc_gpkg), "unc", "ogr")
    assert pts_lyr.isValid() and pts_lyr.featureCount() == 4
    assert rts_lyr.isValid() and rts_lyr.featureCount() >= 1
    assert unc_lyr.isValid() and unc_lyr.featureCount() >= 1

    pts_fields = [f.name() for f in pts_lyr.fields()]
    assert "source_fid" in pts_fields and "source_fid_1" in pts_fields
    assert "pm10" in pts_fields and "PM10_1" in pts_fields

    unc_fields = [f.name() for f in unc_lyr.fields()]
    assert "source_fid" in unc_fields and "source_fid_1" in unc_fields
    assert "pm10" in unc_fields and "PM10_1" in unc_fields

    rts_fields = [f.name() for f in rts_lyr.fields()]
    assert "mean_fid" in rts_fields and "mean_FID_1" in rts_fields
    assert "mean_pm10" in rts_fields and "mean_PM10_1" in rts_fields
    assert "mean_confidence" in rts_fields and "mean_confidence_1" in rts_fields
    del pts_lyr, rts_lyr, unc_lyr


def test_untimestamped_kml_hygiene_in_mixed_reconstruct_and_publication_export(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    m_path, _ = sample_slice_files
    ts_kml = tmp_path / "timestamped_anchors.kml"
    ts_kml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2">\n'
        "  <Document>\n"
        "    <Placemark><TimeStamp><when>2026-02-19T16:25:01Z</when></TimeStamp>"
        "<Point><coordinates>7.6850,45.0700,240</coordinates></Point></Placemark>\n"
        "    <Placemark><TimeStamp><when>2026-02-19T16:28:01Z</when></TimeStamp>"
        "<Point><coordinates>7.6862,45.0708,240</coordinates></Point></Placemark>\n"
        "    <Placemark><TimeStamp><when>2026-02-19T16:31:01Z</when></TimeStamp>"
        "<Point><coordinates>7.6875,45.0716,240</coordinates></Point></Placemark>\n"
        "  </Document>\n"
        "</kml>\n",
        encoding="utf-8",
    )
    untimestamped_kml = SAMPLE_DIR / "user_positions.kml"

    base_out = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": m_path,
            "POSITIONS_FILE": ts_kml,
            "AUX_KML_FILE": "",
            "OUTPUT_POINTS": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_ROUTES": "SKIP_OUTPUT",
            "OUTPUT_UNCERTAINTY": "SKIP_OUTPUT",
            "OUTPUT_CSV": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )
    rev_out = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": m_path,
            "POSITIONS_FILE": untimestamped_kml,
            "AUX_KML_FILE": ts_kml,
            "OUTPUT_POINTS": QgsProcessing.TEMPORARY_OUTPUT,
            "OUTPUT_ROUTES": "SKIP_OUTPUT",
            "OUTPUT_UNCERTAINTY": "SKIP_OUTPUT",
            "OUTPUT_CSV": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )
    assert base_out["RESOLVED_COUNT"] > 0
    assert rev_out["RESOLVED_COUNT"] == base_out["RESOLVED_COUNT"]
    assert rev_out["OUTLIERS_FILTERED"] == base_out["OUTLIERS_FILTERED"] == 0

    pub_html = tmp_path / "untimestamped_pub" / "report.html"
    processing.run(
        "env_data_interpolator:export_publication_outputs",
        {
            "MEASURES_CSV": m_path,
            "POSITIONS_FILE": untimestamped_kml,
            "OUTPUT_GPKG": "SKIP_OUTPUT",
            "OUTPUT_MAP_PDF": "SKIP_OUTPUT",
            "OUTPUT_MAP_PNG": "SKIP_OUTPUT",
            "OUTPUT_MAP_SVG": "SKIP_OUTPUT",
            "OUTPUT_CHART_PNG": "SKIP_OUTPUT",
            "OUTPUT_CHART_SVG": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": pub_html,
        },
    )
    assert pub_html.is_file()
    html_txt = pub_html.read_text(encoding="utf-8")
    assert "No spatial cross-validation benchmark attached" in html_txt


def test_gpkg_geom_column_preservation_across_points_routes_and_uncertainty(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    _, p_path = sample_slice_files
    geom_csv = tmp_path / "measures_geom_collide.csv"
    geom_csv.write_text(
        "timestamp,fid,FID,geom,GEOM,source_geom,pm10\n"
        "1771518305,1.0,2.0,1.5,10.5,100.5,25.0\n"
        "1771518365,1.1,2.1,2.5,20.5,200.5,26.0\n"
        "1771518425,1.2,2.2,3.5,30.5,300.5,27.0\n"
        "1771518485,1.3,2.3,4.5,40.5,400.5,28.0\n",
        encoding="utf-8",
    )
    pts_gpkg = tmp_path / "geom_pts.gpkg"
    rts_gpkg = tmp_path / "geom_rts.gpkg"
    unc_gpkg = tmp_path / "geom_unc.gpkg"

    processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": geom_csv,
            "POSITIONS_FILE": p_path,
            "INTERPOLATION_METHOD": "turn_damped_pchip",
            "OUTPUT_POINTS": pts_gpkg,
            "OUTPUT_ROUTES": rts_gpkg,
            "OUTPUT_UNCERTAINTY": unc_gpkg,
            "OUTPUT_CSV": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )

    pts_lyr = QgsVectorLayer(str(pts_gpkg), "pts", "ogr")
    rts_lyr = QgsVectorLayer(str(rts_gpkg), "rts", "ogr")
    unc_lyr = QgsVectorLayer(str(unc_gpkg), "unc", "ogr")
    assert pts_lyr.isValid() and pts_lyr.featureCount() == 4
    assert rts_lyr.isValid() and rts_lyr.featureCount() >= 1
    assert unc_lyr.isValid() and unc_lyr.featureCount() >= 1

    for lyr in (pts_lyr, unc_lyr):
        fnames = [f.name() for f in lyr.fields()]
        assert "source_geom" in fnames
        assert "source_geom_1" in fnames
        assert "source_geom_2" in fnames
        feats = sorted(lyr.getFeatures(), key=lambda ft: float(ft["timestamp"]))
        assert abs(float(feats[0]["source_geom"]) - 1.5) < 1e-6
        assert abs(float(feats[0]["source_geom_1"]) - 10.5) < 1e-6
        assert abs(float(feats[0]["source_geom_2"]) - 100.5) < 1e-6

    rts_fields = [f.name() for f in rts_lyr.fields()]
    assert "mean_geom" in rts_fields and "mean_GEOM_1" in rts_fields and "mean_source_geom" in rts_fields
    del pts_lyr, rts_lyr, unc_lyr


def test_strict_basemap_preset_validation_blocks_tos_and_substring_wildcards(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    alg = ExportPublicationOutputsAlgorithm()
    alg.initAlgorithm()
    pdef = alg.parameterDefinition("BASEMAP_PRESET")
    assert pdef is not None

    rejected_tokens = (
        "Carto Positron",
        "CartoDB Positron",
        "CartoDB Dark Matter",
        "Carto_Dark_Matter",
        "Carto-Dark-Matter",
        "Bing Satellite",
        "Google Satellite",
        "Mapbox Streets",
        "Stadia Alidade",
        "a",
        "e",
        "m",
        "map",
        "totally_bogus_offline_xyz",
    )
    for bad in rejected_tokens:
        assert pdef.checkValueIsAcceptable(bad, ctx) is False, f"Expected False for {bad!r}"
        ok, _ = alg.checkParameterValues(
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "BASEMAP_PRESET": bad},
            ctx,
        )
        assert ok is False, f"Expected checkParameterValues False for {bad!r}"
        with pytest.raises(QgsProcessingException):
            processing.run(
                "env_data_interpolator:export_publication_outputs",
                {
                    "MEASURES_CSV": m_path,
                    "POSITIONS_FILE": p_path,
                    "BASEMAP_PRESET": bad,
                    "OUTPUT_GPKG": "SKIP_OUTPUT",
                    "OUTPUT_MAP_PDF": "SKIP_OUTPUT",
                    "OUTPUT_MAP_PNG": "SKIP_OUTPUT",
                    "OUTPUT_MAP_SVG": "SKIP_OUTPUT",
                    "OUTPUT_CHART_PNG": "SKIP_OUTPUT",
                    "OUTPUT_CHART_SVG": "SKIP_OUTPUT",
                    "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
                },
                context=ctx,
            )

    accepted_tokens = (
        "Positron Light (OSM Street-Level)",
        "positron_light",
        "dark-matter",
        "osm",
        "osm_standard",
        "esri_light_gray",
        "esri-dark-gray",
        "esri_topo",
        "esri_world_imagery",
        "opentopomap",
        "offline_graticule",
        "Offline Clean Graticule",
        "none",
    )
    for good in accepted_tokens:
        assert pdef.checkValueIsAcceptable(good, ctx) is True, f"Expected True for {good!r}"


def test_two_pass_exact_first_target_field_and_gpkg_case_collision_fidelity(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    _, p_path = sample_slice_files
    case_csv = tmp_path / "pm10_three_way_case.csv"
    case_csv.write_text(
        "timestamp,pm10,PM10,Pm10\n"
        "1771518305,11.0,220.0,3300.0\n"
        "1771518365,12.0,230.0,3400.0\n"
        "1771518425,13.0,240.0,3500.0\n"
        "1771518485,14.0,250.0,3600.0\n",
        encoding="utf-8",
    )
    gpkg_mixed = tmp_path / "pub_mixed" / "bundle.gpkg"
    chart_svg_mixed = tmp_path / "pub_mixed" / "chart.svg"
    map_svg_mixed = tmp_path / "pub_mixed" / "map.svg"

    processing.run(
        "env_data_interpolator:export_publication_outputs",
        {
            "MEASURES_CSV": case_csv,
            "POSITIONS_FILE": p_path,
            "TARGET_FIELD": "Pm10",
            "SURFACE_MODE": "hex_grid",
            "BASEMAP_PRESET": "Offline Clean Graticule",
            "OUTPUT_GPKG": gpkg_mixed,
            "OUTPUT_MAP_PDF": "SKIP_OUTPUT",
            "OUTPUT_MAP_PNG": "SKIP_OUTPUT",
            "OUTPUT_MAP_SVG": map_svg_mixed,
            "OUTPUT_CHART_PNG": "SKIP_OUTPUT",
            "OUTPUT_CHART_SVG": chart_svg_mixed,
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )

    chart_txt = chart_svg_mixed.read_text(encoding="utf-8")
    assert "Pm10" in chart_txt
    assert "Peak: 3600" in chart_txt
    assert "Pm10" in map_svg_mixed.read_text(encoding="utf-8")

    surf_lyr = QgsVectorLayer(f"{gpkg_mixed}|layername=urban_exposure_surface", "surf", "ogr")
    pts_lyr = QgsVectorLayer(f"{gpkg_mixed}|layername=sensor_measurements", "pts", "ogr")
    assert surf_lyr.isValid() and surf_lyr.featureCount() >= 1
    assert pts_lyr.isValid() and pts_lyr.featureCount() == 4
    surf_feat = next(surf_lyr.getFeatures())
    assert surf_feat["target_field"] == "Pm10"
    assert float(surf_feat["mean_value"]) >= 3300.0
    assert "Pm10" in [f.name() for f in pts_lyr.fields()]
    pts_vals = [float(f["Pm10"]) for f in pts_lyr.getFeatures()]
    assert min(pts_vals) >= 3300.0 and max(pts_vals) <= 3600.0
    del surf_lyr, pts_lyr

    # Lowercase TARGET_FIELD="pm10" must select lowercase pm10 (11..14)
    gpkg_low = tmp_path / "pub_low" / "bundle.gpkg"
    processing.run(
        "env_data_interpolator:export_publication_outputs",
        {
            "MEASURES_CSV": case_csv,
            "POSITIONS_FILE": p_path,
            "TARGET_FIELD": "pm10",
            "SURFACE_MODE": "hex_grid",
            "BASEMAP_PRESET": "Offline Clean Graticule",
            "OUTPUT_GPKG": gpkg_low,
            "OUTPUT_MAP_PDF": "SKIP_OUTPUT",
            "OUTPUT_MAP_PNG": "SKIP_OUTPUT",
            "OUTPUT_MAP_SVG": "SKIP_OUTPUT",
            "OUTPUT_CHART_PNG": "SKIP_OUTPUT",
            "OUTPUT_CHART_SVG": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
    )
    surf_low = QgsVectorLayer(f"{gpkg_low}|layername=urban_exposure_surface", "surf_low", "ogr")
    assert surf_low.isValid() and surf_low.featureCount() >= 1
    assert float(next(surf_low.getFeatures())["mean_value"]) <= 20.0
    del surf_low


def test_hostile_sip_containers_and_deleted_feedback_context_guards(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    from collections import deque
    from types import MappingProxyType
    import processing
    from environmental_data_interpolator.processing.algorithms import FlexibleFeatureSourceParameter

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    dead_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadRoad2", "memory")
    sip.delete(dead_lyr)

    cyc_list: list[object] = []
    cyc_list.append(cyc_list)
    cyc_list.append(dead_lyr)

    hostile_containers: tuple[object, ...] = (
        frozenset([dead_lyr]),
        deque([dead_lyr]),
        MappingProxyType({"nested": dead_lyr}),
        cyc_list,
    )
    src_param = FlexibleFeatureSourceParameter("ROAD_NETWORK", "Road network")
    for container in hostile_containers:
        assert src_param.checkValueIsAcceptable(container, ctx) is False

    alg_classes = (
        (
            "env_data_interpolator:reconstruct_trajectory",
            ReconstructTrajectoryAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path)},
        ),
        (
            "env_data_interpolator:cross_validate_trajectory",
            CrossValidateTrajectoryAlgorithm,
            {"POSITIONS_FILE": str(p_path)},
        ),
        (
            "env_data_interpolator:export_publication_outputs",
            ExportPublicationOutputsAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path)},
        ),
    )

    for alg_id, alg_cls, base_params in alg_classes:
        alg = alg_cls()
        alg.initAlgorithm()
        for container in hostile_containers:
            bad_params = dict(base_params, ROAD_NETWORK=container)
            ok, err_msg = alg.checkParameterValues(bad_params, ctx)
            assert ok is False and "deleted" in err_msg.lower()
            assert alg.validateInputCrs(bad_params, ctx) is False
            with pytest.raises(QgsProcessingException, match="deleted"):
                alg.processAlgorithm(bad_params, ctx, fb)
            with pytest.raises(QgsProcessingException):
                processing.run(alg_id, bad_params, context=ctx, feedback=fb)

        # Deleted feedback and deleted context must raise QgsProcessingException / return False (never RuntimeError)
        dead_fb = QgsProcessingFeedback()
        sip.delete(dead_fb)
        with pytest.raises(QgsProcessingException, match="deleted"):
            alg.processAlgorithm(dict(base_params), ctx, dead_fb)

        dead_ctx = QgsProcessingContext()
        sip.delete(dead_ctx)
        assert src_param.checkValueIsAcceptable(str(p_path), dead_ctx) is False
        ok_ctx, err_ctx = alg.checkParameterValues(dict(base_params), dead_ctx)
        assert ok_ctx is False and "deleted" in err_ctx.lower()
        assert alg.validateInputCrs(dict(base_params), dead_ctx) is False
        with pytest.raises(QgsProcessingException, match="deleted"):
            alg.processAlgorithm(dict(base_params), dead_ctx, fb)


def test_cyclic_containers_deep_nesting_and_diamond_dag_safety(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    from collections import deque
    from types import MappingProxyType
    import numpy as np
    import processing
    from environmental_data_interpolator.processing.algorithms import _is_deleted_qgis_wrapper

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    cyc_only: list[object] = []
    cyc_only.append(cyc_only)

    cyc_dict: dict[str, object] = {}
    cyc_dict["self"] = cyc_dict

    cyc_deque: deque[object] = deque()
    cyc_deque.append(cyc_deque)

    cyc_arr_2d = np.empty((1, 1), dtype=object)
    cyc_arr_2d[0, 0] = cyc_arr_2d

    dead_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadDeep", "memory")
    sip.delete(dead_lyr)

    arr_0d_dead = np.empty((), dtype=object)
    arr_0d_dead[()] = dead_lyr

    deep_dead: object = dead_lyr
    deep_str: object = "leaf"
    for _ in range(40):
        deep_dead = [deep_dead]
        deep_str = [deep_str]

    unsafe_values: tuple[object, ...] = (
        cyc_only,
        cyc_dict,
        MappingProxyType(cyc_dict),
        (cyc_deque,),
        cyc_arr_2d,
        arr_0d_dead,
        deep_dead,
        deep_str,
    )

    for bad_val in unsafe_values:
        assert _is_deleted_qgis_wrapper(bad_val) is True

    # Non-cyclic shared references (diamond DAG) must remain fast and valid
    shared_mode = "loocv"
    shared_pair = [shared_mode, shared_mode]
    assert _is_deleted_qgis_wrapper(shared_pair) is False
    dag: object = [1, 2]
    for _ in range(25):
        dag = [dag, dag]
    assert _is_deleted_qgis_wrapper(dag) is False

    alg_specs = (
        (
            "env_data_interpolator:reconstruct_trajectory",
            ReconstructTrajectoryAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path)},
        ),
        (
            "env_data_interpolator:cross_validate_trajectory",
            CrossValidateTrajectoryAlgorithm,
            {"POSITIONS_FILE": str(p_path)},
        ),
        (
            "env_data_interpolator:export_publication_outputs",
            ExportPublicationOutputsAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path)},
        ),
    )

    for alg_id, alg_cls, base_params in alg_specs:
        alg = alg_cls()
        alg.initAlgorithm()
        road_pdef = alg.parameterDefinition("ROAD_NETWORK")
        assert road_pdef is not None
        for bad_val in unsafe_values:
            assert road_pdef.checkValueIsAcceptable(bad_val, ctx) is False
            bad_params = dict(base_params, ROAD_NETWORK=bad_val)
            ok, _ = alg.checkParameterValues(bad_params, ctx)
            assert ok is False
            assert alg.validateInputCrs(bad_params, ctx) is False
            with pytest.raises(QgsProcessingException):
                alg.processAlgorithm(bad_params, ctx, fb)
            with pytest.raises(QgsProcessingException):
                processing.run(alg_id, bad_params, context=ctx, feedback=fb)

        # Self-referential parameters dict itself must not segfault
        self_params: dict[str, object] = dict(base_params)
        self_params["ROAD_NETWORK"] = self_params
        assert alg.checkParameterValues(self_params, ctx)[0] is False
        assert alg.validateInputCrs(self_params, ctx) is False
        with pytest.raises(QgsProcessingException):
            alg.processAlgorithm(self_params, ctx, fb)


def test_all_forty_parameter_definitions_guard_deleted_context_and_unsafe_values(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    from environmental_data_interpolator.processing.algorithms import (
        FlexibleBooleanParameter,
        FlexibleNumberParameter,
        FlexibleStringParameter,
    )

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    dead_ctx = QgsProcessingContext()
    sip.delete(dead_ctx)

    dead_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadParamCheck", "memory")
    sip.delete(dead_lyr)

    cyc: list[object] = []
    cyc.append(cyc)

    valid_sample_by_name: dict[str, object] = {
        "MEASURES_CSV": str(m_path),
        "POSITIONS_FILE": str(p_path),
        "AUX_KML_FILE": "",
        "ROAD_NETWORK": None,
        "INTERPOLATION_METHOD": 0,
        "EXACT_MATCH_SECONDS": 5.0,
        "DWELL_RADIUS_M": 30.0,
        "DWELL_MIN_SECONDS": 180.0,
        "MAX_DWELL_GAP_SECONDS": 3600.0,
        "MAX_INTERP_GAP_SECONDS": 1800.0,
        "ENABLE_SPIKE_FILTER": True,
        "MASK_SENTINEL_ZEROS": True,
        "OSRM_BASE_URL": "",
        "METHODS": [0],
        "HOLDOUT_MODES": [0],
        "TARGET_FIELD": "",
        "SURFACE_MODE": 0,
        "COLOR_RAMP": 0,
        "CHART_THEME": 0,
        "BASEMAP_PRESET": 0,
    }

    registry = QgsApplication.processingRegistry()
    alg_ids = (
        ("env_data_interpolator:reconstruct_trajectory", ReconstructTrajectoryAlgorithm, 18),
        ("env_data_interpolator:cross_validate_trajectory", CrossValidateTrajectoryAlgorithm, 7),
        ("env_data_interpolator:export_publication_outputs", ExportPublicationOutputsAlgorithm, 15),
    )

    checked_total = 0
    for alg_id, alg_cls, expected_count in alg_ids:
        direct_alg = alg_cls()
        direct_alg.initAlgorithm()
        created_alg = direct_alg.createInstance()
        created_alg.initAlgorithm()
        reg_alg = registry.algorithmById(alg_id)
        assert reg_alg is not None

        for inst in (direct_alg, created_alg, reg_alg):
            pdefs = list(inst.parameterDefinitions())
            assert len(pdefs) == expected_count
            for pdef in pdefs:
                valid_val = valid_sample_by_name.get(pdef.name(), QgsProcessing.TEMPORARY_OUTPUT)
                for candidate_pdef in (pdef, pdef.clone()):
                    assert candidate_pdef.checkValueIsAcceptable(valid_val, ctx) is True
                    assert candidate_pdef.checkValueIsAcceptable(valid_val) is True
                    assert candidate_pdef.checkValueIsAcceptable(valid_val, dead_ctx) is False
                    assert candidate_pdef.checkValueIsAcceptable(cyc, ctx) is False
                    assert candidate_pdef.checkValueIsAcceptable(dead_lyr, ctx) is False
                    assert candidate_pdef.checkValueIsAcceptable(iter(["x"]), ctx) is False
                checked_total += 1

    assert checked_total == 40 * 3

    # Verify clone fidelity and NaN/bool rejection on FlexibleNumber/Boolean/String
    num_p = FlexibleNumberParameter("N", "num", defaultValue=5.0, minValue=0.5, maxValue=50.0)
    num_p.setMetadata({"unit": "s"})
    num_p.setHelp("Seconds help")
    num_clone = num_p.clone()
    assert isinstance(num_clone, FlexibleNumberParameter)
    assert num_clone.minimum() == 0.5 and num_clone.maximum() == 50.0
    assert num_clone.metadata() == {"unit": "s"}
    assert num_clone.help() == "Seconds help"
    assert num_clone.checkValueIsAcceptable(True, ctx) is False
    assert num_clone.checkValueIsAcceptable(float("nan"), ctx) is False
    assert num_clone.checkValueIsAcceptable(float("inf"), ctx) is False
    assert num_clone.checkValueIsAcceptable(0.1, ctx) is False
    assert num_clone.checkValueIsAcceptable(10.0, ctx) is True

    bool_p = FlexibleBooleanParameter("B", "bool", defaultValue=True)
    assert isinstance(bool_p.clone(), FlexibleBooleanParameter)
    str_p = FlexibleStringParameter("S", "str", defaultValue="ok", multiLine=True, optional=True)
    str_clone = str_p.clone()
    assert isinstance(str_clone, FlexibleStringParameter) and str_clone.multiLine() is True


def test_export_publication_outputs_preserves_all_case_colliding_siblings_and_html_target(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import sqlite3
    import processing
    from environmental_data_interpolator.core import MergeEngine, load_measures_csv, load_positions_file
    from environmental_data_interpolator.processing.algorithms import (
        _prioritize_result_for_cartography,
        _prioritize_result_for_report,
    )

    _, p_path = sample_slice_files
    case_csv = tmp_path / "full_case_collision_9cols.csv"
    case_csv.write_text(
        "timestamp,fid,FID,source_fid,geom,GEOM,source_geom,pm10,PM10,Pm10\n"
        "1771518305,101.5,201.5,301.5,401.5,501.5,601.5,11.0,220.0,3300.0\n"
        "1771518365,102.5,202.5,302.5,402.5,502.5,602.5,12.0,230.0,3400.0\n"
        "1771518425,103.5,203.5,303.5,403.5,503.5,603.5,13.0,240.0,3500.0\n"
        "1771518485,104.5,204.5,304.5,404.5,504.5,604.5,14.0,250.0,3600.0\n",
        encoding="utf-8",
    )

    # Confirm non-mutation of input MergeResult in helper functions
    measures, m_fields, _ = load_measures_csv(case_csv)
    positions = load_positions_file(p_path)
    orig_res = MergeEngine.merge(measures=measures, positions=positions, measure_fields=m_fields)
    orig_order_snap = list(orig_res.field_order)
    orig_num_snap = list(orig_res.numeric_fields)
    orig_rec0_vals = dict(orig_res.records[0].values)
    _ = _prioritize_result_for_cartography(orig_res, "Pm10")
    _ = _prioritize_result_for_report(orig_res, "Pm10")
    assert orig_res.field_order == orig_order_snap
    assert orig_res.numeric_fields == orig_num_snap
    assert orig_res.records[0].values == orig_rec0_vals

    out_gpkg = tmp_path / "pub_9cols" / "bundle.gpkg"
    out_html = tmp_path / "pub_9cols" / "report.html"
    processing.run(
        "env_data_interpolator:export_publication_outputs",
        {
            "MEASURES_CSV": case_csv,
            "POSITIONS_FILE": p_path,
            "TARGET_FIELD": "Pm10",
            "SURFACE_MODE": "hex_grid",
            "BASEMAP_PRESET": "Offline Clean Graticule",
            "OUTPUT_GPKG": out_gpkg,
            "OUTPUT_MAP_PDF": "SKIP_OUTPUT",
            "OUTPUT_MAP_PNG": "SKIP_OUTPUT",
            "OUTPUT_MAP_SVG": "SKIP_OUTPUT",
            "OUTPUT_CHART_PNG": "SKIP_OUTPUT",
            "OUTPUT_CHART_SVG": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": out_html,
        },
    )

    expected_9 = {
        "Pm10",
        "fid",
        "FID_1",
        "source_fid",
        "geom",
        "GEOM_1",
        "source_geom",
        "pm10_1",
        "PM10_2",
    }
    tables = (
        "sensor_measurements",
        "trajectory_segments",
        "uncertainty_ellipses",
        "urban_exposure_surface",
    )
    with sqlite3.connect(out_gpkg) as conn:
        for tbl in tables:
            sqlite_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({tbl})")}
            assert expected_9.issubset(sqlite_cols), f"SQLite {tbl} missing {expected_9 - sqlite_cols}"

    for tbl in tables:
        lyr = QgsVectorLayer(f"{out_gpkg}|layername={tbl}", tbl, "ogr")
        assert lyr.isValid() and lyr.featureCount() >= 1
        ogr_cols = {f.name() for f in lyr.fields()}
        assert expected_9.issubset(ogr_cols), f"OGR {tbl} missing {expected_9 - ogr_cols}"
        if tbl == "sensor_measurements":
            feats = sorted(lyr.getFeatures(), key=lambda f: float(f["timestamp"]))
            assert len(feats) == 4
            assert abs(float(feats[0]["fid"]) - 101.5) < 1e-6
            assert abs(float(feats[0]["FID_1"]) - 201.5) < 1e-6
            assert abs(float(feats[0]["source_fid"]) - 301.5) < 1e-6
            assert abs(float(feats[0]["geom"]) - 401.5) < 1e-6
            assert abs(float(feats[0]["GEOM_1"]) - 501.5) < 1e-6
            assert abs(float(feats[0]["source_geom"]) - 601.5) < 1e-6
            assert abs(float(feats[0]["Pm10"]) - 3300.0) < 1e-6
            assert abs(float(feats[0]["pm10_1"]) - 11.0) < 1e-6
            assert abs(float(feats[0]["PM10_2"]) - 220.0) < 1e-6
        elif tbl == "urban_exposure_surface":
            s_feats = list(lyr.getFeatures())
            weighted_mean = sum(
                float(f["mean_value"]) * int(f["sample_count"]) for f in s_feats
            ) / sum(int(f["sample_count"]) for f in s_feats)
            assert abs(weighted_mean - 3450.0) < 1e-6
            for sf in s_feats:
                assert sf["target_field"] == "Pm10"
                assert 3300.0 <= float(sf["mean_value"]) <= 3600.0
        del lyr

    html_txt = out_html.read_text(encoding="utf-8")
    assert "Gap-aware time series for Pm10" in html_txt
    assert "Stratified KDE violin/IQR distribution for Pm10" in html_txt
    assert "Gap-aware time series for pm10 " not in html_txt
    assert "Gap-aware time series for fid " not in html_txt
    for orig_col in ("Pm10", "fid", "FID", "source_fid", "geom", "GEOM", "source_geom", "pm10", "PM10"):
        assert f"<td><strong>{orig_col}</strong></td>" in html_txt


def test_single_pass_iterators_and_generators_rejected_while_reusable_collections_succeed(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    from collections import deque
    import processing

    _, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    alg_cv = CrossValidateTrajectoryAlgorithm()
    alg_cv.initAlgorithm()
    pdef_methods = alg_cv.parameterDefinition("METHODS")
    assert pdef_methods is not None

    # Single-pass Iterators & generators must never be accepted or silently exhausted
    assert pdef_methods.checkValueIsAcceptable(iter(["TOTALLY_BOGUS_INVALID_METHOD"]), ctx) is False
    assert pdef_methods.checkValueIsAcceptable((m for m in ["linear_baseline"]), ctx) is False
    assert pdef_methods.checkValueIsAcceptable(map(str, ["linear_baseline"]), ctx) is False

    ok_iter, _ = alg_cv.checkParameterValues(
        {"POSITIONS_FILE": str(p_path), "METHODS": iter(["TOTALLY_BOGUS_INVALID_METHOD"])},
        ctx,
    )
    assert ok_iter is False

    for make_bad_iter in (
        lambda: iter(["TOTALLY_BOGUS_INVALID_METHOD"]),
        lambda: (m for m in ["linear_baseline"]),
        lambda: map(str, ["linear_baseline"]),
    ):
        with pytest.raises(QgsProcessingException):
            alg_cv.processAlgorithm(
                {
                    "POSITIONS_FILE": str(p_path),
                    "METHODS": make_bad_iter(),
                    "OUTPUT_JSON": "SKIP_OUTPUT",
                    "OUTPUT_CHART": "SKIP_OUTPUT",
                },
                ctx,
                fb,
            )
        with pytest.raises(QgsProcessingException):
            processing.run(
                "env_data_interpolator:cross_validate_trajectory",
                {
                    "POSITIONS_FILE": p_path,
                    "METHODS": make_bad_iter(),
                    "OUTPUT_JSON": "SKIP_OUTPUT",
                    "OUTPUT_CHART": "SKIP_OUTPUT",
                },
                context=ctx,
            )

    # Reusable Collections (list, tuple, set, frozenset, deque) continue to work 100% cleanly
    reusable_collections: tuple[object, ...] = (
        ["linear_baseline"],
        ("linear_baseline",),
        {"linear_baseline"},
        frozenset(["linear_baseline"]),
        deque(["linear_baseline"]),
    )
    for coll in reusable_collections:
        assert pdef_methods.checkValueIsAcceptable(coll, ctx) is True
        assert alg_cv.checkParameterValues({"POSITIONS_FILE": str(p_path), "METHODS": coll}, ctx)[0] is True
        res = processing.run(
            "env_data_interpolator:cross_validate_trajectory",
            {
                "POSITIONS_FILE": p_path,
                "METHODS": coll,
                "HOLDOUT_MODES": ["loocv"],
                "OUTPUT_JSON": "SKIP_OUTPUT",
                "OUTPUT_CHART": "SKIP_OUTPUT",
            },
            context=ctx,
        )
        assert res["BEST_METHOD"] == "linear_baseline"


def test_diamond_dag_25_level_pre_rejection_and_qvariant_dead_layer_safety(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import time
    import processing
    from qgis.PyQt.QtCore import QVariant
    from environmental_data_interpolator.processing.algorithms import _is_deleted_qgis_wrapper

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    # 1. QVariant(dead_lyr) ("QObject*") & container/PyObject QVariants must be rejected without calling .value()
    tmp_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadQV", "memory")
    qv_dead = QVariant(tmp_lyr)
    sip.delete(tmp_lyr)
    assert qv_dead.typeName() == "QObject*"
    assert _is_deleted_qgis_wrapper(qv_dead) is True
    assert _is_deleted_qgis_wrapper(QVariant([1, 2])) is True
    assert _is_deleted_qgis_wrapper(QVariant({"a": 1})) is True
    assert _is_deleted_qgis_wrapper(QVariant(object())) is True
    for safe_qv in (QVariant(), QVariant(42), QVariant(3.5), QVariant(True), QVariant("ok")):
        assert _is_deleted_qgis_wrapper(safe_qv) is False

    # 2. 25-level & 31-level diamond DAGs: _is_deleted_qgis_wrapper stays O(N) (< 20 ms)
    dag_list: object = "leaf"
    dag_tuple: object = "leaf"
    dag_dict: object = "leaf"
    for _ in range(25):
        dag_list = [dag_list, dag_list]
        dag_tuple = (dag_tuple, dag_tuple)
        dag_dict = {"left": dag_dict, "right": dag_dict}
    dag_31: object = "leaf"
    for _ in range(31):
        dag_31 = [dag_31, dag_31]
    dag_10: object = "leaf"
    for _ in range(10):
        dag_10 = [dag_10, dag_10]

    t0 = time.perf_counter()
    assert _is_deleted_qgis_wrapper(dag_list) is False
    assert _is_deleted_qgis_wrapper(dag_tuple) is False
    assert _is_deleted_qgis_wrapper(dag_dict) is False
    assert _is_deleted_qgis_wrapper(dag_31) is False
    assert (time.perf_counter() - t0) < 0.05

    # 3. All 40/40 parameter definitions reject 25-level diamond DAGs & QVariant(dead_lyr) in pure Python
    registry = QgsApplication.processingRegistry()
    alg_specs = (
        (
            "env_data_interpolator:reconstruct_trajectory",
            ReconstructTrajectoryAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path)},
        ),
        (
            "env_data_interpolator:cross_validate_trajectory",
            CrossValidateTrajectoryAlgorithm,
            {"POSITIONS_FILE": str(p_path)},
        ),
        (
            "env_data_interpolator:export_publication_outputs",
            ExportPublicationOutputsAlgorithm,
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path)},
        ),
    )

    t_pdefs = time.perf_counter()
    total_checked = 0
    for alg_id, alg_cls, base_params in alg_specs:
        alg = alg_cls()
        alg.initAlgorithm()
        reg_alg = registry.algorithmById(alg_id)
        assert reg_alg is not None
        for pdef in alg.parameterDefinitions():
            for cand in (pdef, pdef.clone(), reg_alg.parameterDefinition(pdef.name())):
                assert cand is not None
                for hostile in (dag_list, dag_tuple, dag_dict, qv_dead):
                    assert cand.checkValueIsAcceptable(hostile, ctx) is False
            total_checked += 1

        # Unknown EXTRA_DAG keys (25-level, 31-level, & multi-key amplification) rejected in < 50 ms
        # BEFORE C++ QgsProcessingAlgorithm::run(const QVariantMap &) can expand 2^25 / 2^31 paths!
        multi_key_amp = dict(base_params, **{f"EXTRA_{k}": dag_10 for k in range(16)})
        for extra_bad in (
            dict(base_params, EXTRA_DAG=dag_list, EXTRA_DICT_DAG=dag_dict),
            dict(base_params, EXTRA_DAG=dag_31),
            multi_key_amp,
        ):
            t_chk = time.perf_counter()
            ok_extra, _ = alg.checkParameterValues(extra_bad, ctx)
            assert ok_extra is False
            assert alg.validateInputCrs(extra_bad, ctx) is False
            with pytest.raises(QgsProcessingException):
                alg.processAlgorithm(extra_bad, ctx, fb)
            with pytest.raises(QgsProcessingException):
                processing.run(alg_id, extra_bad, context=ctx, feedback=fb)
            assert (time.perf_counter() - t_chk) < 0.10

        # Benign small unknown keys continue to pass checkParameterValues & validateInputCrs
        benign_extra = dict(base_params, EXTRA_SMALL={"tag": [1, 2, 3]})
        assert alg.checkParameterValues(benign_extra, ctx)[0] is True
        assert alg.validateInputCrs(benign_extra, ctx) is True

        # Known parameter keys holding 25-level diamond DAG or QVariant(dead_lyr) fail in < 20 ms
        probe_keys = ["ROAD_NETWORK", "POSITIONS_FILE"]
        if alg.parameterDefinition("METHODS") is not None:
            probe_keys.append("METHODS")
        if alg.parameterDefinition("EXACT_MATCH_SECONDS") is not None:
            probe_keys.append("EXACT_MATCH_SECONDS")
        if alg.parameterDefinition("TARGET_FIELD") is not None:
            probe_keys.append("TARGET_FIELD")

        for p_key in probe_keys:
            for hostile in (dag_list, dag_dict, dag_31, qv_dead):
                bad_p = dict(base_params, **{p_key: hostile})
                t_call = time.perf_counter()
                assert alg.checkParameterValues(bad_p, ctx)[0] is False
                assert alg.validateInputCrs(bad_p, ctx) is False
                with pytest.raises(QgsProcessingException):
                    alg.processAlgorithm(bad_p, ctx, fb)
                with pytest.raises(QgsProcessingException):
                    processing.run(alg_id, bad_p, context=ctx, feedback=fb)
                assert (time.perf_counter() - t_call) < 0.10

    assert total_checked == 40
    assert (time.perf_counter() - t_pdefs) < 2.5

    # Benign small unknown key executes cleanly through both processAlgorithm and processing.run
    cv_alg = CrossValidateTrajectoryAlgorithm()
    cv_alg.initAlgorithm()
    cv_benign_params = {
        "POSITIONS_FILE": str(p_path),
        "METHODS": ["linear_baseline"],
        "HOLDOUT_MODES": ["loocv"],
        "OUTPUT_JSON": "SKIP_OUTPUT",
        "OUTPUT_CHART": "SKIP_OUTPUT",
        "EXTRA_SMALL": {"tag": [1, 2, 3]},
    }
    cv_out = cv_alg.processAlgorithm(cv_benign_params, ctx, fb)
    assert cv_out["BEST_METHOD"] == "linear_baseline"
    cv_run_out = processing.run(
        "env_data_interpolator:cross_validate_trajectory",
        cv_benign_params,
        context=ctx,
        feedback=fb,
    )
    assert cv_run_out["BEST_METHOD"] == "linear_baseline"


def test_unicode_superscript_digits_and_strict_number_boolean_validation(
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    from decimal import Decimal
    from types import SimpleNamespace
    import numpy as np
    import processing
    from environmental_data_interpolator.processing.algorithms import (
        _safe_param_repr,
        _validate_boolean,
        _validate_number,
    )

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    alg_rec = ReconstructTrajectoryAlgorithm()
    alg_rec.initAlgorithm()
    alg_cv = CrossValidateTrajectoryAlgorithm()
    alg_cv.initAlgorithm()

    # 1. Unicode superscript & non-ASCII digits must never raise ValueError or trigger PyQt5 SIGABRT
    pdef_method = alg_rec.parameterDefinition("INTERPOLATION_METHOD")
    pdef_holdout = alg_cv.parameterDefinition("HOLDOUT_MODES")
    assert pdef_method is not None and pdef_holdout is not None

    unicode_method_tokens = ("²", "³", "¹", "⁰", "٢", "２", "½", "0" * 5000)
    for utok in unicode_method_tokens:
        assert pdef_method.checkValueIsAcceptable(utok, ctx) is False
        ok_m, _ = alg_rec.checkParameterValues(
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "INTERPOLATION_METHOD": utok},
            ctx,
        )
        assert ok_m is False
        with pytest.raises(QgsProcessingException):
            alg_rec.processAlgorithm(
                {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "INTERPOLATION_METHOD": utok},
                ctx,
                fb,
            )

    unicode_holdout_tokens = ("²", "³", "block_²s", "block_³s", "block_٢s", "block_" + "9" * 5000 + "s")
    for htok in unicode_holdout_tokens:
        assert pdef_holdout.checkValueIsAcceptable([htok], ctx) is False
        assert pdef_holdout.checkValueIsAcceptable(htok, ctx) is False
        ok_h, _ = alg_cv.checkParameterValues({"POSITIONS_FILE": str(p_path), "HOLDOUT_MODES": [htok]}, ctx)
        assert ok_h is False
        with pytest.raises(QgsProcessingException):
            alg_cv.processAlgorithm({"POSITIONS_FILE": str(p_path), "HOLDOUT_MODES": [htok]}, ctx, fb)
        with pytest.raises(QgsProcessingException):
            processing.run(
                "env_data_interpolator:cross_validate_trajectory",
                {"POSITIONS_FILE": p_path, "HOLDOUT_MODES": [htok]},
                context=ctx,
            )

    # Valid ASCII digits & block_Ns continue to pass
    assert pdef_method.checkValueIsAcceptable("3", ctx) is True
    assert pdef_holdout.checkValueIsAcceptable(["block_120s"], ctx) is True

    # 2. Strict _validate_number, FlexibleNumberParameter, _validate_boolean & _safe_param_repr
    dead_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadInsideNS", "memory")
    sip.delete(dead_lyr)
    ns_dead = SimpleNamespace(lyr=dead_lyr)
    assert _safe_param_repr(ns_dead) == "<SimpleNamespace>"
    assert "bit_length" in _safe_param_repr(1 << 20000)

    pdef_exact = alg_rec.parameterDefinition("EXACT_MATCH_SECONDS")
    assert pdef_exact is not None
    invalid_numbers: tuple[object, ...] = (
        True,
        False,
        np.bool_(True),
        np.bool_(False),
        "not_a_number",
        "",
        "   ",
        "nan",
        "inf",
        "-inf",
        np.float32("nan"),
        np.float32("inf"),
        np.float32("-inf"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("1e1000"),
        10**400,
        -(10**400),
        1 << 20000,
        b"5.0",
        ns_dead,
    )
    for bad_num in invalid_numbers:
        assert pdef_exact.checkValueIsAcceptable(bad_num, ctx) is False, f"Accepted {type(bad_num)}"
        ok_n, _ = alg_rec.checkParameterValues(
            {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "EXACT_MATCH_SECONDS": bad_num},
            ctx,
        )
        assert ok_n is False
        with pytest.raises(QgsProcessingException):
            _validate_number(alg_rec, {"EXACT_MATCH_SECONDS": bad_num}, "EXACT_MATCH_SECONDS", ctx, 0.0)
        with pytest.raises(QgsProcessingException):
            alg_rec.processAlgorithm(
                {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "EXACT_MATCH_SECONDS": bad_num},
                ctx,
                fb,
            )

    for good_num in (0, 5.5, "5.5", " 6.25 ", np.float32(5.5), np.int64(4), Decimal("5.5")):
        assert pdef_exact.checkValueIsAcceptable(good_num, ctx) is True
        parsed_v = _validate_number(alg_rec, {"EXACT_MATCH_SECONDS": good_num}, "EXACT_MATCH_SECONDS", ctx, 0.0)
        assert parsed_v >= 0.0

    pdef_bool = alg_rec.parameterDefinition("ENABLE_SPIKE_FILTER")
    assert pdef_bool is not None
    for bad_bool in ("not_a_bool", 5.5, 99, Decimal("NaN"), b"true", ns_dead):
        assert pdef_bool.checkValueIsAcceptable(bad_bool, ctx) is False
        with pytest.raises(QgsProcessingException):
            _validate_boolean(alg_rec, {"ENABLE_SPIKE_FILTER": bad_bool}, "ENABLE_SPIKE_FILTER", ctx)
        with pytest.raises(QgsProcessingException):
            alg_rec.processAlgorithm(
                {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "ENABLE_SPIKE_FILTER": bad_bool},
                ctx,
                fb,
            )


def test_export_publication_outputs_uppercase_regime_target_field_end_to_end(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing

    _, p_path = sample_slice_files
    regime_csv = tmp_path / "uppercase_regime_measures.csv"
    regime_csv.write_text(
        "timestamp,REGIME,pm10\n"
        "1771518305,510.0,11.0\n"
        "1771518365,520.0,12.0\n"
        "1771518425,530.0,13.0\n"
        "1771518485,540.0,14.0\n",
        encoding="utf-8",
    )

    out_gpkg = tmp_path / "pub_regime" / "bundle.gpkg"
    out_chart_svg = tmp_path / "pub_regime" / "chart.svg"
    out_html = tmp_path / "pub_regime" / "report.html"

    processing.run(
        "env_data_interpolator:export_publication_outputs",
        {
            "MEASURES_CSV": regime_csv,
            "POSITIONS_FILE": p_path,
            "TARGET_FIELD": "REGIME",
            "SURFACE_MODE": "hex_grid",
            "BASEMAP_PRESET": "Offline Clean Graticule",
            "OUTPUT_GPKG": out_gpkg,
            "OUTPUT_MAP_PDF": "SKIP_OUTPUT",
            "OUTPUT_MAP_PNG": "SKIP_OUTPUT",
            "OUTPUT_MAP_SVG": "SKIP_OUTPUT",
            "OUTPUT_CHART_PNG": "SKIP_OUTPUT",
            "OUTPUT_CHART_SVG": out_chart_svg,
            "OUTPUT_HTML_REPORT": out_html,
        },
    )

    chart_svg_txt = out_chart_svg.read_text(encoding="utf-8")
    assert "REGIME" in chart_svg_txt and "Peak: 540" in chart_svg_txt

    html_txt = out_html.read_text(encoding="utf-8")
    assert "Gap-aware time series for REGIME" in html_txt
    assert "Stratified KDE violin/IQR distribution for REGIME" in html_txt
    assert "Gap-aware time series for pm10" not in html_txt
    assert "<td><strong>REGIME</strong></td>" in html_txt
    assert "<td><strong>pm10</strong></td>" in html_txt
    assert "<strong>540</strong>" in html_txt

    surf_lyr = QgsVectorLayer(f"{out_gpkg}|layername=urban_exposure_surface", "surf_reg", "ogr")
    assert surf_lyr.isValid() and surf_lyr.featureCount() >= 1
    for sf in surf_lyr.getFeatures():
        assert 510.0 <= float(sf["mean_value"]) <= 540.0
    del surf_lyr


def test_qvariant_scalar_collection_and_null_parity_across_all_algorithms(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    import processing
    from qgis.core import NULL
    from qgis.PyQt.QtCore import QVariant

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    alg_rec = ReconstructTrajectoryAlgorithm()
    alg_rec.initAlgorithm()
    alg_cv = CrossValidateTrajectoryAlgorithm()
    alg_cv.initAlgorithm()
    alg_pub = ExportPublicationOutputsAlgorithm()
    alg_pub.initAlgorithm()

    # 1. Cross-parameter POSITIONS_FILE / AUX_KML_FILE null QVariant parity on ReconstructTrajectoryAlgorithm
    for null_v in (None, "", QVariant(), NULL, QVariant(QVariant.String)):
        ok_missing, msg_missing = alg_rec.checkParameterValues(
            {"MEASURES_CSV": QVariant(str(m_path)), "POSITIONS_FILE": null_v},
            ctx,
        )
        assert ok_missing is False and "POSITIONS_FILE" in msg_missing
        with pytest.raises(QgsProcessingException):
            alg_rec.processAlgorithm(
                {"MEASURES_CSV": QVariant(str(m_path)), "POSITIONS_FILE": null_v},
                ctx,
                fb,
            )

    # 2. Valid scalar & null QVariants across checkParameterValues, validateInputCrs, processAlgorithm, processing.run
    rec_qv_params = {
        "MEASURES_CSV": QVariant(str(m_path)),
        "POSITIONS_FILE": QVariant(str(p_path)),
        "AUX_KML_FILE": QVariant(QVariant.String),
        "ROAD_NETWORK": QVariant(),
        "INTERPOLATION_METHOD": QVariant("turn_damped_pchip"),
        "EXACT_MATCH_SECONDS": QVariant(5.0),
        "DWELL_RADIUS_M": QVariant(30),
        "DWELL_MIN_SECONDS": NULL,
        "MAX_DWELL_GAP_SECONDS": QVariant(QVariant.Double),
        "MAX_INTERP_GAP_SECONDS": QVariant("1800.0"),
        "ENABLE_SPIKE_FILTER": QVariant(True),
        "MASK_SENTINEL_ZEROS": QVariant(QVariant.Bool),
        "OSRM_BASE_URL": NULL,
        "OUTPUT_POINTS": QVariant("TEMPORARY_OUTPUT"),
        "OUTPUT_ROUTES": QVariant(),
        "OUTPUT_UNCERTAINTY": NULL,
        "OUTPUT_CSV": QVariant(QVariant.String),
        "OUTPUT_HTML_REPORT": QVariant(""),
    }
    assert alg_rec.checkParameterValues(rec_qv_params, ctx) == (True, "")
    assert alg_rec.validateInputCrs(rec_qv_params, ctx) is True
    rec_direct = alg_rec.processAlgorithm(rec_qv_params, ctx, fb)
    assert rec_direct["RESOLVED_COUNT"] > 0
    assert rec_direct["OUTPUT_ROUTES"] == ""
    assert rec_direct["OUTPUT_UNCERTAINTY"] == ""
    assert rec_direct["OUTPUT_CSV"] == ""
    assert rec_direct["OUTPUT_HTML_REPORT"] == ""
    rec_run = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        rec_qv_params,
        context=ctx,
        feedback=fb,
    )
    assert rec_run["RESOLVED_COUNT"] == rec_direct["RESOLVED_COUNT"]
    assert rec_run["OUTPUT_ROUTES"] == ""

    # 3. Multi-enum collection & CSV QVariants on CrossValidateTrajectoryAlgorithm
    cv_qv_params = {
        "POSITIONS_FILE": QVariant(str(p_path)),
        "ROAD_NETWORK": NULL,
        "METHODS": QVariant("turn_damped_pchip,legacy_nearest"),
        "HOLDOUT_MODES": [QVariant("loocv"), QVariant(1)],
        "ENABLE_SPIKE_FILTER": QVariant(1),
        "OUTPUT_JSON": QVariant(),
        "OUTPUT_CHART": NULL,
    }
    assert alg_cv.checkParameterValues(cv_qv_params, ctx) == (True, "")
    assert alg_cv.validateInputCrs(cv_qv_params, ctx) is True
    cv_direct = alg_cv.processAlgorithm(cv_qv_params, ctx, fb)
    assert cv_direct["BEST_METHOD"] in {"turn_damped_pchip", "legacy_nearest"}
    assert cv_direct["OUTPUT_JSON"] == "" and cv_direct["OUTPUT_CHART"] == ""
    cv_run = processing.run(
        "env_data_interpolator:cross_validate_trajectory",
        cv_qv_params,
        context=ctx,
        feedback=fb,
    )
    assert cv_run["BEST_METHOD"] == cv_direct["BEST_METHOD"]

    # Invalid QVariant items inside multi-enum collection must be rejected
    pdef_methods = alg_cv.parameterDefinition("METHODS")
    assert pdef_methods is not None
    for bad_coll in ([QVariant()], [NULL], [QVariant(True)], [QVariant(3.5)]):
        assert pdef_methods.checkValueIsAcceptable(bad_coll, ctx) is False

    # 4. Alias & integer index QVariants on ExportPublicationOutputsAlgorithm
    out_svg = tmp_path / "qv_pub_chart.svg"
    pub_qv_params = {
        "MEASURES_CSV": QVariant(str(m_path)),
        "POSITIONS_FILE": QVariant(str(p_path)),
        "ROAD_NETWORK": QVariant(),
        "TARGET_FIELD": QVariant(""),
        "SURFACE_MODE": QVariant("corridor"),
        "COLOR_RAMP": QVariant(0),
        "CHART_THEME": NULL,
        "BASEMAP_PRESET": QVariant("offline"),
        "OUTPUT_GPKG": QVariant(),
        "OUTPUT_MAP_PDF": NULL,
        "OUTPUT_MAP_PNG": QVariant(QVariant.String),
        "OUTPUT_MAP_SVG": QVariant("SKIP_OUTPUT"),
        "OUTPUT_CHART_PNG": QVariant(),
        "OUTPUT_CHART_SVG": QVariant(str(out_svg)),
        "OUTPUT_HTML_REPORT": NULL,
    }
    assert alg_pub.checkParameterValues(pub_qv_params, ctx) == (True, "")
    pub_out = processing.run(
        "env_data_interpolator:export_publication_outputs",
        pub_qv_params,
        context=ctx,
        feedback=fb,
    )
    assert pub_out["OUTPUT_GPKG"] == ""
    assert out_svg.is_file() and "<svg" in out_svg.read_text(encoding="utf-8")


def test_cpp_virtual_exception_firewall_hostile_objects_complex_and_qgs_property_safety(
    tmp_path: Path,
    registered_provider,
    sample_slice_files: tuple[Path, Path],
) -> None:
    from collections.abc import Collection, Mapping
    from types import SimpleNamespace
    import warnings
    import numpy as np
    import processing
    from qgis.core import QgsProcessingAlgorithm, QgsProperty
    from qgis.PyQt.QtCore import QVariant
    from environmental_data_interpolator.processing.algorithms import (
        _is_deleted_qgis_wrapper,
        _validate_boolean,
        _validate_number,
    )

    m_path, p_path = sample_slice_files
    ctx = QgsProcessingContext()
    fb = QgsProcessingFeedback()

    class HostileStr(str):
        def strip(self, *args, **kwargs):
            raise KeyError("hostile strip")

        def lower(self):
            raise AttributeError("hostile lower")

        def __repr__(self) -> str:
            raise RuntimeError("hostile repr")

        def __str__(self) -> str:
            raise LookupError("hostile str")

        def __hash__(self) -> int:
            raise KeyError("hostile hash")

        def __eq__(self, other: object) -> bool:
            raise RuntimeError("hostile eq")

    class BadPathRuntime(os.PathLike):
        def __fspath__(self) -> str:
            raise RuntimeError("boom fspath runtime")

    class BadPathKey(os.PathLike):
        def __fspath__(self) -> str:
            raise KeyError("boom fspath key")

    class StatefulHostileDict(Mapping):
        def __init__(self) -> None:
            self._calls = 0

        def __getitem__(self, key: str) -> object:
            if key == "POSITIONS_FILE":
                return str(p_path)
            raise KeyError(key)

        def __iter__(self):
            self._calls += 1
            if self._calls > 1:
                raise RuntimeError("exploded on second scan")
            yield "POSITIONS_FILE"
            yield "HOLDOUT_MODES"

        def items(self):
            self._calls += 1
            if self._calls > 1:
                raise RuntimeError("exploded on second items() scan")
            return [("POSITIONS_FILE", str(p_path)), ("HOLDOUT_MODES", HostileStr("loocv"))]

        def __len__(self) -> int:
            return 2

    class LyingCollection(Collection):
        def __len__(self) -> int:
            return 1

        def __contains__(self, x: object) -> bool:
            return False

        def __iter__(self):
            for _ in range(400):
                yield "loocv"

    class ExplodingFloat:
        def __float__(self) -> float:
            raise KeyError("exploding float")

    alg_rec = ReconstructTrajectoryAlgorithm()
    alg_rec.initAlgorithm()
    alg_cv = CrossValidateTrajectoryAlgorithm()
    alg_cv.initAlgorithm()

    class HostileKeyStr(str):
        def strip(self, *args, **kwargs):
            raise KeyError("hostile key strip")

        def lower(self):
            raise AttributeError("hostile key lower")

        def __repr__(self) -> str:
            raise RuntimeError("hostile key repr")

        def __str__(self) -> str:
            raise LookupError("hostile key str")

        def __eq__(self, other: object) -> bool:
            raise RuntimeError("hostile key eq")

        def __hash__(self) -> int:
            return str.__hash__(self)

    class UnhashableKeyMapping(Mapping):
        def __getitem__(self, key: object) -> object:
            raise KeyError(key)

        def __iter__(self):
            yield HostileStr("EXTRA")

        def items(self):
            return [(HostileStr("EXTRA"), "val")]

        def __len__(self) -> int:
            return 1

    # 1. C++ virtual dispatch QgsProcessingAlgorithm.checkParameterValues -> Flexible*Parameter -> 0 SIGABRT!
    cpp_virtual_cases = [
        {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "INTERPOLATION_METHOD": HostileStr("x")},
        {
            "MEASURES_CSV": str(m_path),
            "POSITIONS_FILE": str(p_path),
            "INTERPOLATION_METHOD": HostileStr("auto_hybrid"),
        },
        {"MEASURES_CSV": BadPathRuntime(), "POSITIONS_FILE": str(p_path)},
        {"MEASURES_CSV": BadPathKey(), "POSITIONS_FILE": str(p_path)},
        {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "EXACT_MATCH_SECONDS": ExplodingFloat()},
    ]
    for c_params in cpp_virtual_cases:
        ok_cpp, _ = QgsProcessingAlgorithm.checkParameterValues(alg_rec, c_params, ctx)
        assert ok_cpp is False

    hostile_cases: list[object] = [
        *cpp_virtual_cases,
        {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), 123: "non_str_key"},
        {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), HostileKeyStr("EXTRA"): "val"},
        UnhashableKeyMapping(),
    ]
    for h_params in hostile_cases:
        assert alg_rec.checkParameterValues(h_params, ctx)[0] is False  # type: ignore[arg-type]
        assert alg_rec.validateInputCrs(h_params, ctx) is False  # type: ignore[arg-type]
        with pytest.raises(QgsProcessingException):
            alg_rec.processAlgorithm(h_params, ctx, fb)  # type: ignore[arg-type]
        with pytest.raises(QgsProcessingException):
            processing.run("env_data_interpolator:reconstruct_trajectory", h_params, context=ctx, feedback=fb)

    assert alg_cv.checkParameterValues(StatefulHostileDict(), ctx)[0] is False  # type: ignore[arg-type]
    with pytest.raises(QgsProcessingException):
        alg_cv.processAlgorithm(StatefulHostileDict(), ctx, fb)  # type: ignore[arg-type]

    lying_params = {"POSITIONS_FILE": str(p_path), "HOLDOUT_MODES": LyingCollection()}
    assert QgsProcessingAlgorithm.checkParameterValues(alg_cv, lying_params, ctx)[0] is False
    with pytest.raises(QgsProcessingException):
        alg_cv.processAlgorithm(lying_params, ctx, fb)

    # 2. Reject complex & np.complexfloating with 0 ComplexWarning
    pdef_exact = alg_rec.parameterDefinition("EXACT_MATCH_SECONDS")
    assert pdef_exact is not None
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for c_val in (1 + 2j, complex(5, 0), np.complex64(1 + 2j), np.complex128(1 + 2j)):
            assert pdef_exact.checkValueIsAcceptable(c_val, ctx) is False
            assert (
                alg_rec.checkParameterValues(
                    {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "EXACT_MATCH_SECONDS": c_val},
                    ctx,
                )[0]
                is False
            )
            with pytest.raises(QgsProcessingException):
                _validate_number(alg_rec, {"EXACT_MATCH_SECONDS": c_val}, "EXACT_MATCH_SECONDS", ctx, 0.0)
            with pytest.raises(QgsProcessingException):
                alg_rec.processAlgorithm(
                    {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "EXACT_MATCH_SECONDS": c_val},
                    ctx,
                    fb,
                )

    # 3. QgsProperty safety without calling .staticValue() (0 SIGSEGV on QgsProperty.fromValue(dead_lyr))
    dead_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "DeadPropLyr", "memory")
    prop_dead = QgsProperty.fromValue(dead_lyr)
    qv_dead = QVariant(dead_lyr)
    prop_qv_dead = QgsProperty.fromValue(qv_dead)
    prop_list_dead = QgsProperty.fromValue([dead_lyr])
    prop_map_dead = QgsProperty.fromValue({"a": dead_lyr})
    prop_ns_dead = QgsProperty.fromValue(SimpleNamespace(lyr=dead_lyr))
    sip.delete(dead_lyr)

    for unsafe_prop in (
        prop_dead,
        prop_qv_dead,
        prop_list_dead,
        prop_map_dead,
        prop_ns_dead,
        QgsProperty.fromValue(1 + 2j),
    ):
        assert _is_deleted_qgis_wrapper(unsafe_prop) is True

    pdef_bool = alg_rec.parameterDefinition("ENABLE_SPIKE_FILTER")
    pdef_mfile = alg_rec.parameterDefinition("MEASURES_CSV")
    assert pdef_bool is not None and pdef_mfile is not None

    bad_num_props = (
        prop_dead,
        prop_qv_dead,
        prop_list_dead,
        prop_map_dead,
        prop_ns_dead,
        QgsProperty.fromValue(1 + 2j),
        QgsProperty.fromValue(True),
        QgsProperty.fromValue(float("nan")),
        QgsProperty.fromValue(-5.0),
        QgsProperty.fromValue("abc"),
        QgsProperty.fromValue(None),
        QgsProperty.fromExpression("1 + *"),
        QgsProperty.fromField("pm25"),
        QgsProperty(),
    )
    for bp in bad_num_props:
        assert pdef_exact.checkValueIsAcceptable(bp, ctx) is False
        with pytest.raises(QgsProcessingException):
            _validate_number(alg_rec, {"EXACT_MATCH_SECONDS": bp}, "EXACT_MATCH_SECONDS", ctx, 0.0)
        with pytest.raises(QgsProcessingException):
            alg_rec.processAlgorithm(
                {"MEASURES_CSV": str(m_path), "POSITIONS_FILE": str(p_path), "EXACT_MATCH_SECONDS": bp},
                ctx,
                fb,
            )

    for bp_bool in (
        prop_dead,
        QgsProperty.fromValue("abc"),
        QgsProperty.fromValue(None),
        QgsProperty.fromExpression("1 + *"),
        QgsProperty.fromField("pm25"),
        QgsProperty(),
    ):
        assert pdef_bool.checkValueIsAcceptable(bp_bool, ctx) is False
        with pytest.raises(QgsProcessingException):
            _validate_boolean(alg_rec, {"ENABLE_SPIKE_FILTER": bp_bool}, "ENABLE_SPIKE_FILTER", ctx)

    for bp_file in (
        prop_dead,
        QgsProperty.fromValue(None),
        QgsProperty.fromValue(""),
        QgsProperty.fromValue(5),
        QgsProperty.fromValue(True),
        QgsProperty.fromExpression("1 + *"),
        QgsProperty.fromField("pm25"),
        QgsProperty(),
    ):
        assert pdef_mfile.checkValueIsAcceptable(bp_file, ctx) is False

    # Valid StaticProperty & ExpressionBasedProperty values succeed end-to-end
    assert pdef_exact.checkValueIsAcceptable(QgsProperty.fromValue(5.0), ctx) is True
    assert pdef_exact.checkValueIsAcceptable(QgsProperty.fromExpression("2.5 + 3.5"), ctx) is True
    assert _validate_number(
        alg_rec, {"EXACT_MATCH_SECONDS": QgsProperty.fromExpression("2.5 + 3.5")}, "EXACT_MATCH_SECONDS", ctx, 0.0
    ) == pytest.approx(6.0)
    assert pdef_bool.checkValueIsAcceptable(QgsProperty.fromValue(True), ctx) is True
    assert pdef_bool.checkValueIsAcceptable(QgsProperty.fromExpression("1 = 1"), ctx) is True
    assert _validate_boolean(
        alg_rec, {"ENABLE_SPIKE_FILTER": QgsProperty.fromExpression("1 = 1")}, "ENABLE_SPIKE_FILTER", ctx
    ) is True

    valid_prop_run = processing.run(
        "env_data_interpolator:reconstruct_trajectory",
        {
            "MEASURES_CSV": QgsProperty.fromValue(str(m_path)),
            "POSITIONS_FILE": QgsProperty.fromExpression(f"'{p_path}'"),
            "ROAD_NETWORK": QgsProperty.fromValue(""),
            "EXACT_MATCH_SECONDS": QgsProperty.fromExpression("2.5 + 2.5"),
            "ENABLE_SPIKE_FILTER": QgsProperty.fromValue(True),
            "OUTPUT_POINTS": "TEMPORARY_OUTPUT",
            "OUTPUT_ROUTES": QgsProperty.fromValue("SKIP_OUTPUT"),
            "OUTPUT_UNCERTAINTY": QgsProperty.fromValue(""),
            "OUTPUT_CSV": "SKIP_OUTPUT",
            "OUTPUT_HTML_REPORT": "SKIP_OUTPUT",
        },
        context=ctx,
        feedback=fb,
    )
    assert valid_prop_run["RESOLVED_COUNT"] > 0
    assert valid_prop_run["OUTPUT_ROUTES"] == ""
