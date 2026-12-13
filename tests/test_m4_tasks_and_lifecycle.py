# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M4 Tests: Background QgsTask Workers, Plugin Lifecycle, Vector Menu & Reloader Safety."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Optional

import pytest
from qgis.core import (
    QgsApplication,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas, QgsMapToolExtent
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QCoreApplication, QEvent, QEventLoop, QSettings, Qt, QTimer
from qgis.PyQt.QtGui import QAction
from qgis.PyQt.QtWidgets import QMainWindow
from processing.core.Processing import Processing

from environmental_data_interpolator import __version__, classFactory
from environmental_data_interpolator.cartography.compat import make_qgs_field
from environmental_data_interpolator.core.models import (
    EngineOptions,
    MeasureRecord,
    PositionRecord,
)
from environmental_data_interpolator.core.tasks import (
    _ACTIVE_TASKS,
    TASK_CAN_CANCEL,
    BatchExportTask,
    CrossValidationTask,
    TrajectoryMergeTask,
    _resolve_can_cancel_flag,
    cancel_task_safely,
    clone_road_layer_for_task,
    clone_road_layer_for_worker,
    is_task_finished,
    submit_task,
)
from environmental_data_interpolator.dock_widget import (
    BrandedProgressBar,
    ChartCanvasWidget,
    EnvDataInterpolatorDock,
)
from environmental_data_interpolator.gui.dock_widget import (
    EnvDataInterpolatorDock as GuiDockClass,
)
from environmental_data_interpolator.plugin import EnvDataInterpolatorPlugin


def _clean_qgis_atexit() -> None:
    import gc

    proj = QgsProject.instance()
    if proj is not None and not sip.isdeleted(proj):
        proj.clear()
    gc.collect()
    app = QgsApplication.instance()
    if app is not None and not sip.isdeleted(app):
        app.exitQgis()


def _ensure_qgis_and_processing() -> QgsApplication:
    import atexit

    app = QgsApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QgsApplication.setPrefixPath("/usr", True)
        app = QgsApplication([], True)
        app.initQgis()
        setattr(sys, "_edi_qgs_app", app)
    if not getattr(sys, "_edi_qgs_atexit_registered", False):
        atexit.register(_clean_qgis_atexit)
        setattr(sys, "_edi_qgs_atexit_registered", True)
    Processing.initialize()
    return app


_QGS = _ensure_qgis_and_processing()
PKG_ROOT = Path(__file__).resolve().parents[1] / "environmental_data_interpolator"


class _MockMessageBar:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def pushMessage(self, title: str, text: str, **_kwargs: object) -> None:  # noqa: N802
        self.messages.append((str(title), str(text)))


class MockQgisInterface:
    """Realistic PyQGIS QgisInterface harness with QMainWindow and QgsMapCanvas."""

    def __init__(self) -> None:
        self.win = QMainWindow()
        self.canvas = QgsMapCanvas(self.win)
        self.bar = _MockMessageBar()
        self.vector_menu_actions: list[tuple[str, QAction]] = []
        self.plugin_menu_actions: list[tuple[str, QAction]] = []
        self.toolbar_actions: list[QAction] = []
        self.docks: list[tuple[object, object]] = []

    def mainWindow(self) -> QMainWindow:  # noqa: N802
        return self.win

    def mapCanvas(self) -> QgsMapCanvas:  # noqa: N802
        return self.canvas

    def messageBar(self) -> _MockMessageBar:  # noqa: N802
        return self.bar

    def addPluginToVectorMenu(self, name: str, action: QAction) -> None:  # noqa: N802
        self.vector_menu_actions.append((name, action))

    def removePluginVectorMenu(self, name: str, action: QAction) -> None:  # noqa: N802
        self.vector_menu_actions = [
            item for item in self.vector_menu_actions if item != (name, action)
        ]

    def addPluginToMenu(self, name: str, action: QAction) -> None:  # noqa: N802
        self.plugin_menu_actions.append((name, action))

    def removePluginMenu(self, name: str, action: QAction) -> None:  # noqa: N802
        self.plugin_menu_actions = [
            item for item in self.plugin_menu_actions if item != (name, action)
        ]

    def addToolBarIcon(self, action: QAction) -> None:  # noqa: N802
        self.toolbar_actions.append(action)

    def removeToolBarIcon(self, action: QAction) -> None:  # noqa: N802
        self.toolbar_actions = [a for a in self.toolbar_actions if a is not action]

    def addDockWidget(self, area: object, dock: object) -> None:  # noqa: N802
        self.docks.append((area, dock))
        self.win.addDockWidget(area, dock)  # type: ignore[arg-type]

    def removeDockWidget(self, dock: object) -> None:  # noqa: N802
        self.docks = [pair for pair in self.docks if pair[1] is not dock]
        self.win.removeDockWidget(dock)  # type: ignore[arg-type]

    def dispose(self) -> None:
        if not sip.isdeleted(self.canvas):
            sip.delete(self.canvas)
        if not sip.isdeleted(self.win):
            self.win.close()
            sip.delete(self.win)


def _build_synthetic_corridor() -> tuple[
    list[MeasureRecord], list[PositionRecord], list[str], QgsVectorLayer
]:
    base_ts = 1772000000.0
    positions = [
        PositionRecord(
            source_row=idx + 1,
            timestamp=base_ts + idx * 60.0,
            datetime_utc=f"2026-02-25 08:{idx:02d}:00",
            latitude=45.0700,
            longitude=7.6800 + idx * 0.0010,
            accuracy_m=5.0,
        )
        for idx in range(8)
    ]
    measures = [
        MeasureRecord(
            source_row=idx + 1,
            timestamp=base_ts + idx * 30.0,
            datetime_utc=f"2026-02-25 08:{idx // 2:02d}:{(idx % 2) * 30:02d}",
            values={"NO2 (ppb)": str(20.0 + idx * 1.5), "PM2.5 (ug/m3)": str(12.0 + idx * 0.8)},
            numeric_values={"NO2 (ppb)": 20.0 + idx * 1.5, "PM2.5 (ug/m3)": 12.0 + idx * 0.8},
        )
        for idx in range(15)
    ]
    road = QgsVectorLayer("LineString?crs=EPSG:4326", "test_roads", "memory")
    dp = road.dataProvider()
    field: QgsField = make_qgs_field("highway", "string")
    dp.addAttributes([field])
    road.updateFields()
    feat = QgsFeature(road.fields())
    feat.setAttributes(["residential"])
    feat.setGeometry(
        QgsGeometry.fromPolylineXY(
            [QgsPointXY(7.6790, 45.0700), QgsPointXY(7.6900, 45.0700)]
        )
    )
    dp.addFeatures([feat])
    road.updateExtents()
    return measures, positions, ["NO2 (ppb)", "PM2.5 (ug/m3)"], road


def _wait_task(task: object, timeout_ms: int = 180000) -> None:
    if task is None or sip.isdeleted(task):  # type: ignore[arg-type]
        return
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timed_out = {"flag": False}

    def _on_timeout() -> None:
        timed_out["flag"] = True
        loop.quit()

    try:
        task.taskCompleted.connect(loop.quit)  # type: ignore[attr-defined]
        task.taskTerminated.connect(loop.quit)  # type: ignore[attr-defined]
    except RuntimeError:
        return
    timer.timeout.connect(_on_timeout)
    try:
        if is_task_finished(task):  # type: ignore[arg-type]
            timer.start(15)
        else:
            timer.start(max(50, int(timeout_ms)))
        run_loop = getattr(loop, "exec" if hasattr(loop, "exec") else "exec_")
        run_loop(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    finally:
        timer.stop()
        for sig, slot in (
            (getattr(task, "taskCompleted", None), loop.quit),
            (getattr(task, "taskTerminated", None), loop.quit),
            (timer.timeout, _on_timeout),
        ):
            if sig is not None:
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
    if timed_out["flag"] and not is_task_finished(task):  # type: ignore[arg-type]
        cancel_task_safely(task, detach=True)  # type: ignore[arg-type]
        pytest.fail(f"Timed out after {timeout_ms} ms waiting for QgsTask {task!r}")


def test_can_cancel_flag_and_road_layer_materialization() -> None:
    assert TASK_CAN_CANCEL is not None
    assert _resolve_can_cancel_flag() == TASK_CAN_CANCEL
    assert clone_road_layer_for_task is clone_road_layer_for_worker
    assert clone_road_layer_for_worker(None) is None

    _m, _p, _f, road = _build_synthetic_corridor()
    cloned = clone_road_layer_for_worker(road)
    assert cloned is not None
    assert cloned is not road
    assert cloned.isValid()
    assert cloned.featureCount() == 1

    # Deleting source C++ layer must not invalidate worker's materialized clone
    sip.delete(road)
    assert cloned.isValid()
    assert cloned.featureCount() == 1


def test_trajectory_merge_task_progress_cv_and_task_manager() -> None:
    measures, positions, fields, road = _build_synthetic_corridor()
    progress_log: list[int] = []
    finished_flags: list[bool] = []

    opts = EngineOptions(interpolation_method="offline_hmm_network", prefer_network=True)
    task = TrajectoryMergeTask(
        measures=measures,
        positions=positions,
        measure_fields=fields,
        options=opts,
        road_layer=road,
        run_cross_validation=True,
        cv_methods=["auto_hybrid", "turn_damped_pchip", "legacy_nearest"],
        cv_holdout_modes=["loocv"],
        on_finished=lambda _t, ok: finished_flags.append(ok),
    )
    task.statusChanged.connect(lambda _msg, pct: progress_log.append(int(pct)))

    submit_task(task)
    _wait_task(task)

    assert finished_flags == [True]
    assert task not in _ACTIVE_TASKS
    assert task.exception is None
    assert task.result is not None
    assert len(task.result.records) == 15
    assert task.result.diagnostics.resolved_count == 15
    assert task.cv_report is not None
    assert len(task.cv_report.metrics) >= 2
    assert progress_log
    assert progress_log == sorted(progress_log)
    assert progress_log[-1] == 100


def test_task_cancellation_and_exception_containment(tmp_path: Path) -> None:
    measures, positions, fields, _road = _build_synthetic_corridor()
    cancel_task = TrajectoryMergeTask(
        measures=measures,
        positions=positions,
        measure_fields=fields,
    )
    cancel_task.statusChanged.connect(lambda _m, _p: cancel_task.cancel())
    ok = cancel_task.run()
    assert ok is False
    assert cancel_task.was_canceled is True
    assert cancel_task.exception is None

    bad_task = TrajectoryMergeTask(
        measures_path=tmp_path / "nonexistent_measures.csv",
        positions_path=tmp_path / "nonexistent_positions.csv",
    )
    bad_ok = bad_task.run()
    assert bad_ok is False
    assert bad_task.exception is not None
    assert bad_task.error_message != ""

    cv_bad = CrossValidationTask(positions=positions[:2])
    assert cv_bad.run() is False
    assert isinstance(cv_bad.exception, ValueError)


def test_batch_export_task_and_plugin_dir_guard(tmp_path: Path) -> None:
    measures, positions, fields, _road = _build_synthetic_corridor()
    m_task = TrajectoryMergeTask(
        measures=measures,
        positions=positions,
        measure_fields=fields,
        run_cross_validation=True,
        cv_methods=["turn_damped_pchip", "legacy_nearest"],
        cv_holdout_modes=["loocv"],
    )
    assert m_task.run() is True
    assert m_task.result is not None
    assert m_task.cv_report is not None

    with pytest.raises(ValueError, match="Refusing to write"):
        BatchExportTask(
            result=m_task.result,
            csv_path=PKG_ROOT / "sample" / "forbidden_inside_plugin.csv",
        )

    out_csv = tmp_path / "merged.csv"
    out_pts = tmp_path / "points.geojson"
    out_rts = tmp_path / "routes.geojson"
    out_unc = tmp_path / "uncertainty.geojson"
    out_svg = tmp_path / "timeseries.svg"
    out_zip = tmp_path / "charts.zip"
    out_html = tmp_path / "report.html"
    out_cv = tmp_path / "cv.json"
    finalized: dict[str, Optional[bool]] = {"ran": False}

    def _main_fin() -> dict[str, object]:
        finalized["ran"] = True
        return {"layout_finalized": True}

    exp_task = BatchExportTask(
        result=m_task.result,
        csv_path=out_csv,
        points_geojson_path=out_pts,
        routes_geojson_path=out_rts,
        uncertainty_geojson_path=out_unc,
        chart_exports=[{"output_path": out_svg, "kind": "timeseries", "fmt": "svg", "dpi": 120}],
        charts_zip_path=out_zip,
        html_report_path=out_html,
        cv_json_path=out_cv,
        cv_report=m_task.cv_report,
        main_thread_finalize=_main_fin,
    )
    submit_task(exp_task)
    _wait_task(exp_task)

    assert exp_task.exception is None
    assert finalized["ran"] is True
    assert exp_task.outputs.get("layout_finalized") is True
    for target in (out_csv, out_pts, out_rts, out_unc, out_svg, out_zip, out_html, out_cv):
        assert target.is_file() and target.stat().st_size > 0


def test_bare_object_iface_and_reexport_shim() -> None:
    assert __version__ == "1.2.0"
    assert EnvDataInterpolatorDock is GuiDockClass
    assert BrandedProgressBar is not None
    assert ChartCanvasWidget is not None

    plugin = classFactory(object())
    assert isinstance(plugin, EnvDataInterpolatorPlugin)
    assert plugin.initGui() is None
    assert plugin.show_dock() is None
    assert plugin.unload() is None


def test_full_plugin_lifecycle_vector_menu_processing_and_reloader_cycles(
    tmp_path: Path,
) -> None:
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path))
    QgsProject.instance().clear()

    iface = MockQgisInterface()
    try:
        plugin = classFactory(iface)
        assert isinstance(plugin, EnvDataInterpolatorPlugin)

        # Cycle 1: initGui -> show_dock -> activate map tool -> unload
        assert plugin.initGui() is None
        assert isinstance(plugin.action, QAction)
        assert len(iface.vector_menu_actions) == 1
        assert len(iface.toolbar_actions) == 1

        reg = QgsApplication.processingRegistry()
        prov = reg.providerById("env_data_interpolator")
        assert prov is not None
        alg_ids = {alg.id() for alg in prov.algorithms()}
        assert alg_ids == {
            "env_data_interpolator:reconstruct_trajectory",
            "env_data_interpolator:cross_validate_trajectory",
            "env_data_interpolator:export_publication_outputs",
        }

        assert plugin.show_dock() is None
        assert len(iface.docks) == 1
        assert iface.docks[0][0] == Qt.DockWidgetArea.RightDockWidgetArea
        assert len(QgsProject.instance().mapLayers()) == 0

        dock = plugin.dock_widget
        assert isinstance(dock, EnvDataInterpolatorDock)
        assert dock._start_extent_selection() is True
        assert isinstance(iface.canvas.mapTool(), QgsMapToolExtent)

        assert plugin.unload() is None
        assert not isinstance(iface.canvas.mapTool(), QgsMapToolExtent)
        assert reg.providerById("env_data_interpolator") is None
        assert iface.vector_menu_actions == []
        assert iface.toolbar_actions == []
        assert iface.docks == []

        # Cycle 2: Plugin Reloader idempotency check
        assert plugin.initGui() is None
        assert reg.providerById("env_data_interpolator") is not None
        assert plugin.show_dock() is None
        assert plugin.unload() is None
        assert reg.providerById("env_data_interpolator") is None
    finally:
        QgsProject.instance().clear()
        iface.dispose()


def test_generic_menu_stub_iface_fallback() -> None:
    added: list[tuple[str, object]] = []
    stub = SimpleNamespace(
        mainWindow=lambda: SimpleNamespace(not_a_qwidget=True),
        addPluginToMenu=lambda menu, act: added.append((menu, act)),
        removePluginMenu=lambda menu, act: added.remove((menu, act)),
    )
    plugin = EnvDataInterpolatorPlugin(stub)
    assert plugin.initGui() is None
    assert len(added) == 1
    assert plugin.unload() is None
    assert added == []


def test_engine_options_default_not_shared_and_post_init_export_guard(tmp_path: Path) -> None:
    t1 = TrajectoryMergeTask()
    t2 = TrajectoryMergeTask()
    assert t1.options is not t2.options
    t1.options.dwell_radius_m = 99.5
    assert t2.options.dwell_radius_m == pytest.approx(30.0)

    c1 = CrossValidationTask()
    c2 = CrossValidationTask()
    assert c1.options is not c2.options
    c1.options.exact_match_seconds = 45.0
    assert c2.options.exact_match_seconds == pytest.approx(5.0)

    measures, positions, fields, _road = _build_synthetic_corridor()
    m_task = TrajectoryMergeTask(measures=measures, positions=positions, measure_fields=fields)
    assert m_task.run() is True
    exp = BatchExportTask(result=m_task.result, csv_path=tmp_path / "safe.csv")
    # Mutating csv_path post-__init__ into plugin_dir must still be blocked inside run()
    forbidden_csv = PKG_ROOT / "sample" / "post_init_evil.csv"
    exp.csv_path = forbidden_csv
    assert exp.run() is False
    assert isinstance(exp.exception, ValueError)
    assert "Refusing to write" in exp.error_message
    assert not forbidden_csv.exists()


def test_road_layer_clone_released_on_main_thread_not_worker_thread() -> None:
    main_tid = threading.get_ident()
    measures, positions, fields, road = _build_synthetic_corridor()

    # 1. TrajectoryMergeTask via submit_task: clone must stay alive in worker and die on main thread
    merge_destroyed_tids: list[int] = []
    worker_saw_clone: list[bool] = []
    finished_saw_cleared: list[tuple[int, bool]] = []

    m_task = TrajectoryMergeTask(
        measures=measures,
        positions=positions,
        measure_fields=fields,
        options=EngineOptions(interpolation_method="offline_hmm_network", prefer_network=True),
        road_layer=road,
        on_finished=lambda t, _ok: finished_saw_cleared.append(
            (threading.get_ident(), t._road_layer_clone is None)
        ),
    )
    assert m_task._road_layer_clone is not None
    m_task._road_layer_clone.destroyed.connect(
        lambda *_args: merge_destroyed_tids.append(threading.get_ident())
    )
    orig_emit = m_task._emit_merge_progress

    def _probe_emit(msg: str, pct: int) -> None:
        if threading.get_ident() != main_tid:
            worker_saw_clone.append(m_task._road_layer_clone is not None)
        orig_emit(msg, pct)

    m_task._emit_merge_progress = _probe_emit  # type: ignore[method-assign]
    submit_task(m_task)
    _wait_task(m_task)

    assert m_task.exception is None
    assert worker_saw_clone and all(worker_saw_clone)
    assert finished_saw_cleared == [(main_tid, True)]
    assert m_task._road_layer_clone is None
    assert merge_destroyed_tids == [main_tid]

    # 2. CrossValidationTask via submit_task: clone also destroyed on main thread
    cv_destroyed_tids: list[int] = []
    cv_task = CrossValidationTask(
        positions=positions,
        options=EngineOptions(interpolation_method="offline_hmm_network", prefer_network=True),
        road_layer=road,
        methods=["turn_damped_pchip", "legacy_nearest"],
        holdout_modes=["loocv"],
    )
    assert cv_task._road_layer_clone is not None
    cv_task._road_layer_clone.destroyed.connect(
        lambda *_args: cv_destroyed_tids.append(threading.get_ident())
    )
    submit_task(cv_task)
    _wait_task(cv_task)
    assert cv_task.exception is None
    assert cv_task._road_layer_clone is None
    assert cv_destroyed_tids == [main_tid]

    # 3. Direct synchronous .run() (not managed by taskManager) still clears _road_layer_clone
    sync_task = TrajectoryMergeTask(
        measures=measures,
        positions=positions,
        measure_fields=fields,
        road_layer=road,
    )
    assert sync_task._road_layer_clone is not None
    assert sync_task.run() is True
    assert sync_task._road_layer_clone is None


def test_cancel_active_task_followed_immediately_by_unload_and_deferred_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path))
    QgsProject.instance().clear()

    unhandled_errors: list[BaseException] = []
    orig_excepthook = sys.excepthook

    def _hook(exc_type: type[BaseException], exc_val: BaseException, exc_tb: object) -> None:
        unhandled_errors.append(exc_val)
        orig_excepthook(exc_type, exc_val, exc_tb)  # type: ignore[arg-type]

    monkeypatch.setattr(sys, "excepthook", _hook)

    iface = MockQgisInterface()
    try:
        plugin = classFactory(iface)
        assert plugin.initGui() is None
        assert plugin.show_dock() is None
        dock = plugin.dock_widget
        assert isinstance(dock, EnvDataInterpolatorDock)

        assert dock._load_sample_data() is True
        task = dock._run_merge()
        assert task is not None
        assert task in _ACTIVE_TASKS

        # Wait until worker thread actually starts emitting progress so task is mid-flight
        started_loop = QEventLoop()
        started_tmr = QTimer()
        started_tmr.setSingleShot(True)

        def _on_start(*_a: object) -> None:
            started_loop.quit()

        if not sip.isdeleted(task) and not is_task_finished(task):
            task.statusChanged.connect(_on_start)
            task.taskCompleted.connect(_on_start)
            task.taskTerminated.connect(_on_start)
            started_tmr.timeout.connect(_on_start)
            try:
                started_tmr.start(2000)
                getattr(started_loop, "exec" if hasattr(started_loop, "exec") else "exec_")(
                    QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                )
            finally:
                started_tmr.stop()
                for sig in (
                    getattr(task, "statusChanged", None),
                    getattr(task, "taskCompleted", None),
                    getattr(task, "taskTerminated", None),
                    started_tmr.timeout,
                ):
                    if sig is not None and not sip.isdeleted(task):
                        try:
                            sig.disconnect(_on_start)
                        except (RuntimeError, TypeError):
                            pass

        # Cancel task (setting dock._active_task = None) and immediately unload + DeferredDelete
        dock.cancel_active_task()
        if not is_task_finished(task):
            assert task in _ACTIVE_TASKS
        assert plugin.unload() is None
        QCoreApplication.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))

        _wait_task(task)
        # Drain any remaining taskManager cleanup events
        drain_loop = QEventLoop()
        QTimer.singleShot(30, drain_loop.quit)
        getattr(drain_loop, "exec" if hasattr(drain_loop, "exec") else "exec_")(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
        )
        assert QgsApplication.taskManager().countActiveTasks() == 0
        assert task not in _ACTIVE_TASKS
        assert unhandled_errors == []
    finally:
        QgsProject.instance().clear()
        iface.dispose()


def test_multi_instance_reloader_preserves_replacement_provider() -> None:
    iface1 = MockQgisInterface()
    iface2 = MockQgisInterface()
    reg = QgsApplication.processingRegistry()
    try:
        p1 = classFactory(iface1)
        p2 = classFactory(iface2)
        assert isinstance(p1, EnvDataInterpolatorPlugin)
        assert isinstance(p2, EnvDataInterpolatorPlugin)

        assert p1.initGui() is None
        prov1 = reg.providerById("env_data_interpolator")
        assert prov1 is not None and prov1 is p1.provider

        # Second instance initializes before first instance unloads (Plugin Reloader overlap)
        assert p2.initGui() is None
        prov2 = reg.providerById("env_data_interpolator")
        assert prov2 is not None and prov2 is p2.provider

        # Unloading p1 MUST NOT remove p2's live provider!
        assert p1.unload() is None
        live_after_p1_unload = reg.providerById("env_data_interpolator")
        assert live_after_p1_unload is p2.provider
        assert len(live_after_p1_unload.algorithms()) == 3

        assert p2.unload() is None
        assert reg.providerById("env_data_interpolator") is None
    finally:
        iface1.dispose()
        iface2.dispose()


def test_cancel_or_replace_active_task_does_not_clobber_second_running_task_ui(
    tmp_path: Path,
) -> None:
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path))
    QgsProject.instance().clear()

    iface = MockQgisInterface()
    try:
        plugin = classFactory(iface)
        assert plugin.initGui() is None
        assert plugin.show_dock() is None
        dock = plugin.dock_widget
        assert isinstance(dock, EnvDataInterpolatorDock)

        assert dock._load_sample_data() is True
        t1 = dock._run_merge()
        assert t1 is not None
        assert dock._active_task is t1

        # Wait until t1 emits its first progress update so it is mid-execution on worker thread
        start_loop = QEventLoop()
        start_tmr = QTimer()
        start_tmr.setSingleShot(True)
        t1.statusChanged.connect(lambda *_a: start_loop.quit())
        t1.taskCompleted.connect(start_loop.quit)
        t1.taskTerminated.connect(start_loop.quit)
        start_tmr.timeout.connect(start_loop.quit)
        start_tmr.start(2000)
        getattr(start_loop, "exec" if hasattr(start_loop, "exec") else "exec_")(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
        )
        start_tmr.stop()

        # Launch replacement task t2 while t1 is running; t1 must wind down without clobbering t2
        t2 = dock._run_cross_validation()
        assert t2 is not None
        assert dock._active_task is t2

        # Wait specifically for t1 to finish winding down while t2 is still executing
        _wait_task(t1, timeout_ms=20000)
        assert not is_task_finished(t2)
        assert dock._active_task is t2
        assert dock.merge_panel.cancel_task_button.isEnabled() is True
        assert dock.merge_panel.run_merge_button.isEnabled() is False
        assert dock.merge_panel.run_cv_button.isEnabled() is False
        assert dock.merge_panel.merge_status_label.text() != "Merge canceled."

        assert dock.wait_for_active_task(timeout_ms=120000) is True
        assert is_task_finished(t2)
        assert dock._active_task is None
        assert dock.cv_report is not None
        assert dock.merge_result is None
        assert dock.merge_panel.cancel_task_button.isEnabled() is False
        assert dock.merge_panel.run_merge_button.isEnabled() is True
        assert dock.merge_panel.run_cv_button.isEnabled() is True

        assert plugin.unload() is None
    finally:
        QgsProject.instance().clear()
        iface.dispose()
