# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Modular 6-tab QDockWidget coordinator for BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from qgis.core import Qgis, QgsCoordinateReferenceSystem, QgsMessageLog, QgsProject, QgsTask, QgsVectorLayer
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtGui import QCloseEvent
from qgis.PyQt.QtWidgets import QDockWidget, QTabWidget, QVBoxLayout, QWidget

from ..cartography.compat import (
    LOG_TAG, derive_dataset_export_stem, format_suggested_export_path,
    is_layer_alive, is_project_alive, resolve_safe_export_dir,
)
from ..core.merge_engine import MergeEngine
from ..core.models import EngineOptions, MergeResult, ValidationReport
from ..core.tasks import (
    CrossValidationTask, TrajectoryMergeTask, cancel_task_safely, safe_disconnect,
    safe_qsettings_str, submit_task, wait_for_qgstask,
)
from ..core.validation import CrossValidator
from .tabs import LEGACY_DOCK_METHOD_MAP, ChartsTab, InfoTab, InputTab, LayersTab, MapTab, MergeTab
from .widgets.branding import BrandRibbonBanner, PLUGIN_DISPLAY_NAME, make_width_clamped_scroll


class EnvDataInterpolatorDock(QDockWidget):
    """Main 6-tab dock coordinator delegating tab panels, QSettings, and QgsTask execution."""

    SETTINGS_PREFIX = "EnvDataInterpolator"

    def __init__(
        self, iface: object, parent: Optional[QWidget] = None, settings: Optional[QSettings] = None
    ) -> None:
        mw = iface.mainWindow() if callable(getattr(iface, "mainWindow", None)) else None
        eff_p = parent if isinstance(parent, QWidget) else (mw if isinstance(mw, QWidget) else None)
        super().__init__(PLUGIN_DISPLAY_NAME, eff_p)
        self.setObjectName("EnvDataInterpolatorDock")
        self.iface, self.plugin_dir = iface, str(Path(__file__).resolve().parent.parent)
        self.settings: QSettings = settings if settings is not None else QSettings()
        self._restoring_settings = self._project_signals_connected = False
        self._active_task: Optional[QgsTask] = None
        self._spawned_tasks, self._owned_timers = set(), []
        self._last_user_export_dir = safe_qsettings_str(
            self.settings.value(f"{self.SETTINGS_PREFIX}/last_export_dir", ""), ""
        ).strip()
        self.merge_run_count = 0
        self.last_merge_time_str = self.last_merge_method_label = self.last_merge_routing_label = ""
        self._cv_options_signature = self.last_warning = self.last_error = ""
        self.measure_records, self.position_records, self.kml_records = [], [], []
        self.measure_fields, self.ingest_stats = [], {}
        self.merge_result = self.cv_report = self.detected_crs = self.export_extent = self.layer_bundle = None
        self._merged_layer = self._route_layer = self._columns_layer = None

        root = QWidget(self)
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(8)
        self.brand_banner = BrandRibbonBanner(self.plugin_dir, parent=root)
        root_layout.addWidget(self.brand_banner)

        self.tabs = QTabWidget(root)
        self.tabs.setDocumentMode(True)
        self.input_panel, self.merge_panel = InputTab(self, self.tabs), MergeTab(self, self.tabs)
        self.layers_panel, self.charts_panel = LayersTab(self, self.tabs), ChartsTab(self, self.tabs)
        self.map_panel, self.info_panel = MapTab(self, self.tabs), InfoTab(self, self.tabs)
        self._panels = (
            self.input_panel, self.merge_panel, self.layers_panel,
            self.charts_panel, self.map_panel, self.info_panel,
        )
        self.input_tab = make_width_clamped_scroll(self.input_panel, self.tabs)
        self.merge_tab = make_width_clamped_scroll(self.merge_panel, self.tabs)
        self.layers_tab = make_width_clamped_scroll(self.layers_panel, self.tabs)
        self.charts_tab, self.map_tab = self.charts_panel, self.map_panel
        self.info_tab = self.about_tab = make_width_clamped_scroll(self.info_panel, self.tabs)
        for idx, (widget, title, tip) in enumerate((
            (self.input_tab, "Input", "Load the source CSV and optional KML/GPX files."),
            (self.merge_tab, "Merge", "Run the merge engine, cross-validation, and review diagnostics."),
            (self.layers_tab, "QGIS", "Add trajectory layers to QGIS and style symbology."),
            (self.charts_tab, "Charts", "Preview diagnostic charts and export graphics or HTML5 reports."),
            (self.map_tab, "Map", "Manage basemaps, CRS behavior, and publication map exports."),
            (self.about_tab, "Info", "Read plugin information, academic citation, ORCID, and license."),
        )):
            self.tabs.addTab(widget, title)
            self.tabs.setTabToolTip(idx, tip)
        root_layout.addWidget(self.tabs, 1)
        self.setWidget(root)
        self._restore_settings()
        self._connect_settings_signals()
        self._connect_project_signals()

    def __getattr__(self, name: str) -> object:
        mapped = LEGACY_DOCK_METHOD_MAP.get(name)
        if mapped is not None and mapped[0] in self.__dict__:
            return getattr(self.__dict__[mapped[0]], mapped[1])
        for panel in self.__dict__.get("_panels", ()):
            if hasattr(panel, name):
                return getattr(panel, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _alive_vec(self, lyr: Optional[QgsVectorLayer]) -> Optional[QgsVectorLayer]:
        proj = QgsProject.instance()
        return lyr if (is_layer_alive(lyr, proj) or is_layer_alive(lyr)) else None

    merged_layer = property(lambda s: s._alive_vec(s._merged_layer), lambda s, v: setattr(s, "_merged_layer", v))
    route_layer = property(lambda s: s._alive_vec(s._route_layer), lambda s, v: setattr(s, "_route_layer", v))
    columns_layer = property(lambda s: s._alive_vec(s._columns_layer), lambda s, v: setattr(s, "_columns_layer", v))

    def _push_bar(self, message: str, level: Qgis.MessageLevel, duration: int) -> None:
        QgsMessageLog.logMessage(message, LOG_TAG, level)
        bar_fn = getattr(self.iface, "messageBar", None)
        bar = bar_fn() if callable(bar_fn) else None
        if bar is not None and callable(getattr(bar, "pushMessage", None)):
            bar.pushMessage(LOG_TAG, message, level=level, duration=duration)

    def _notify_warning(self, message: str) -> None:
        self.last_warning = message
        self._push_bar(message, Qgis.MessageLevel.Warning, 5)

    def _notify_error(self, message: str) -> None:
        self.last_error = message
        self._push_bar(message, Qgis.MessageLevel.Critical, 7)

    def _default_export_dir(self) -> str:
        return str(resolve_safe_export_dir(self._last_user_export_dir or None, self.plugin_dir, QgsProject.instance()))

    def remember_export_path(self, chosen_path: Optional[str | Path]) -> None:
        if chosen_path is None:
            return
        p = Path(chosen_path).expanduser()
        cand_dir = p if p.is_dir() else p.parent
        safe = resolve_safe_export_dir(cand_dir, self.plugin_dir, None)
        if safe == cand_dir.resolve(strict=False):
            self._last_user_export_dir = str(safe)
            if callable(getattr(self.settings, "setValue", None)):
                self.settings.setValue(f"{self.SETTINGS_PREFIX}/last_export_dir", self._last_user_export_dir)

    def active_dataset_stem(self) -> str:
        ip = self.input_panel
        return derive_dataset_export_stem(
            ip.measures_path_edit.text(), ip.positions_path_edit.text(), ip.kml_path_edit.text()
        )

    def suggested_export_path(self, suffix: str, ext: str) -> str:
        return format_suggested_export_path(self._default_export_dir(), self.active_dataset_stem(), suffix, ext)

    def _options_signature(self, opts: EngineOptions) -> str:
        return "|".join(str(x) for x in (
            opts.interpolation_method, opts.smart_autopilot, opts.auto_fetch_osm_streets, opts.prefer_network,
            opts.osrm_base_url, opts.enable_spike_filter, opts.exact_match_seconds, opts.dwell_radius_m,
            opts.dwell_min_seconds, opts.max_interpolation_gap_seconds, opts.allow_coarse_long_gap_hold,
        ))

    def _connect_project_signals(self) -> None:
        proj = QgsProject.instance()
        if not is_project_alive(proj) or self._project_signals_connected:
            return
        proj.layerWillBeRemoved.connect(self._on_layer_will_be_removed)
        proj.layersAdded.connect(self._on_project_layers_changed)
        proj.cleared.connect(self._on_project_cleared)
        self._project_signals_connected = True

    def _disconnect_project_signals(self) -> None:
        if not self._project_signals_connected:
            return
        proj = QgsProject.instance()
        if is_project_alive(proj):
            safe_disconnect(proj.layerWillBeRemoved, self._on_layer_will_be_removed)
            safe_disconnect(proj.layersAdded, self._on_project_layers_changed)
            safe_disconnect(proj.cleared, self._on_project_cleared)
        self._project_signals_connected = False

    def _on_layer_will_be_removed(self, layer_id: str) -> None:
        if self.layer_bundle is not None:
            for slot in (
                "points_layer", "anchors_layer", "routes_layer", "uncertainty_layer", "surface_layer", "kml_layer",
            ):
                lyr = getattr(self.layer_bundle, slot, None)
                if lyr is not None and (not is_layer_alive(lyr) or lyr.id() == layer_id):
                    setattr(self.layer_bundle, slot, None)
        for priv in ("_merged_layer", "_route_layer", "_columns_layer"):
            cur = getattr(self, priv, None)
            if cur is not None and (not is_layer_alive(cur) or cur.id() == layer_id):
                setattr(self, priv, None)
        self.merge_panel.refresh_road_layers(exclude_id=layer_id)
        self.layers_panel.apply_symbology_button.setEnabled(self.merged_layer is not None)

    def _on_project_layers_changed(self, _layers: object = None) -> None:
        self.merge_panel.refresh_road_layers()

    def _on_project_cleared(self) -> None:
        self.layer_bundle = None
        self._merged_layer = self._route_layer = self._columns_layer = None
        self.merge_panel.refresh_road_layers()
        self.layers_panel.apply_symbology_button.setEnabled(False)

    def _restore_settings(self) -> None:
        self._restoring_settings = True
        try:
            for panel in self._panels:
                panel.restore_settings(self.settings, self.SETTINGS_PREFIX)
        finally:
            self._restoring_settings = False

    def _save_settings(self, *_args: object) -> None:
        if not self._restoring_settings:
            for panel in self._panels:
                panel.save_settings(self.settings, self.SETTINGS_PREFIX)

    def _connect_settings_signals(self) -> None:
        for panel in self._panels:
            panel.connect_settings_signals(self._save_settings)

    def ensure_startup_state(self) -> None:
        self.merge_panel.refresh_road_layers()

    run_startup_experience = ensure_startup_state

    def reset_for_reopen(self) -> None:
        self.cancel_active_task()
        self.map_panel.clear_export_extent()
        for coll in (
            self.measure_records, self.position_records, self.kml_records, self.measure_fields, self.ingest_stats,
        ):
            coll.clear()
        self.merge_result = self.cv_report = None
        self.merge_run_count, self.last_merge_time_str = 0, ""
        self.input_panel.reset_inputs()
        mp = self.merge_panel
        mp.merge_progress_bar.setValue(0)
        mp.merge_sub_progress_bar.setValue(0)
        mp.merge_status_label.setText("Ready to reconstruct trajectory.")
        mp.merge_sub_status_label.setText("Sub-step: Idle")
        mp.merge_summary_text.clear()
        mp.export_csv_button.setEnabled(False)
        mp.export_geojson_button.setEnabled(False)
        self.charts_panel.chart_view.clear_chart()

    def build_engine_options(self) -> EngineOptions:
        return self.merge_panel.build_engine_options()

    def selected_road_layer(self) -> Optional[QgsVectorLayer]:
        return self.merge_panel.selected_road_layer()

    def set_road_layer(self, layer: Optional[QgsVectorLayer]) -> None:
        self.merge_panel.set_road_layer(layer)

    def _ensure_inputs_ready(self) -> bool:
        return bool(self.measure_records and self.position_records) or self.input_panel.load_input_files(False)

    def _apply_merge_result(self, result: MergeResult, active_opts: Optional[EngineOptions] = None) -> None:
        opts = active_opts if active_opts is not None else self.build_engine_options()
        sig = self._options_signature(opts)
        if self.cv_report is not None and self._cv_options_signature and self._cv_options_signature != sig:
            self.cv_report = None
        self.merge_result = result
        self.merge_run_count += 1
        self.last_merge_time_str = datetime.now().strftime("%H:%M:%S")
        mp = self.merge_panel
        self.last_merge_method_label = mp.interpolation_method_combo.currentText().strip()
        self.last_merge_routing_label = mp.routing_combo.currentText().strip()
        epsg = result.diagnostics.detected_projected_epsg
        if epsg is not None and QgsCoordinateReferenceSystem.fromEpsgId(int(epsg)).isValid():
            self.detected_crs = QgsCoordinateReferenceSystem.fromEpsgId(int(epsg))
        self.map_panel.apply_detected_crs()
        mp.merge_progress_bar.setValue(100)
        mp.merge_sub_progress_bar.setValue(100)
        mp.merge_status_label.setText(
            f"Run #{self.merge_run_count}: Merged {len(result.records):,} records "
            f"({result.diagnostics.resolved_count:,} resolved) via {self.last_merge_method_label}."
        )
        mp.merge_sub_status_label.setText(
            f"Completed at {self.last_merge_time_str} — ready for QGIS layers, charts & exports."
        )
        mp.export_csv_button.setEnabled(True)
        mp.export_geojson_button.setEnabled(True)
        self.layers_panel.populate_symbology_fields(result.numeric_fields)
        self.charts_panel.populate_chart_fields(result.numeric_fields)
        mp.render_summary(result, self.cv_report)
        self.charts_panel.refresh_chart()

    def _apply_cv_report(self, report: ValidationReport, active_opts: Optional[EngineOptions] = None) -> None:
        opts = active_opts if active_opts is not None else self.build_engine_options()
        self._cv_options_signature, self.cv_report = self._options_signature(opts), report
        mp = self.merge_panel
        mp.merge_progress_bar.setValue(100)
        mp.merge_sub_progress_bar.setValue(100)
        mp.merge_status_label.setText(
            f"CV complete — best: {report.best_method} (median {report.best_median_error_m:.2f} m)."
        )
        mp.merge_sub_status_label.setText("Cross-validation holdout evaluation complete.")
        mp.render_summary(self.merge_result, report)
        if self.merge_result is not None:
            self.charts_panel.refresh_chart()

    def _valid_task_sender(self) -> bool:
        if sip.isdeleted(self) or sip.isdeleted(self.merge_panel):
            return False
        return self.sender() is None or self.sender() is self._active_task

    def _on_task_status(self, message: str, pct: int) -> None:
        if self._valid_task_sender():
            self.merge_panel.merge_progress_bar.setValue(max(0, min(100, int(pct))))
            if message:
                self.merge_panel.merge_status_label.setText(message)

    def _on_task_sub_status(self, message: str, sub_pct: int) -> None:
        if self._valid_task_sender():
            self.merge_panel.update_sub_progress(message, sub_pct)

    def _launch_task(self, task: QgsTask, status_text: str) -> None:
        spawned = self._spawned_tasks
        spawned.add(task)
        task.taskCompleted.connect(lambda t=task: spawned.discard(t))
        task.taskTerminated.connect(lambda t=task: spawned.discard(t))
        task.statusChanged.connect(self._on_task_status)  # type: ignore[attr-defined]
        if hasattr(task, "subStatusChanged"):
            task.subStatusChanged.connect(self._on_task_sub_status)  # type: ignore[attr-defined]
        self._active_task = task
        self.merge_panel.set_busy_state(True, status_text)
        submit_task(task)

    def _finish_task_ui(self, task: QgsTask, label: str) -> None:
        if sip.isdeleted(self) or sip.isdeleted(self.merge_panel):
            return
        if self._active_task is not None and self._active_task is not task:
            return
        if self._active_task is task:
            self._active_task = None
        self.merge_panel.set_busy_state(False)
        if getattr(task, "was_canceled", False):
            self.merge_panel.merge_status_label.setText(f"{label} canceled.")
            self.merge_panel.merge_sub_status_label.setText("Sub-step: Canceled by user.")
        elif getattr(task, "error_message", ""):
            self._notify_error(f"{label} failed: {getattr(task, 'error_message', '')}")

    def _run_merge(self) -> Optional[TrajectoryMergeTask]:
        if not self._ensure_inputs_ready():
            return None
        self.cancel_active_task()
        opts = self.build_engine_options()

        def _done(t: TrajectoryMergeTask, ok: bool) -> None:
            if not (sip.isdeleted(self) or sip.isdeleted(self.merge_panel) or self._active_task is not t):
                self._finish_task_ui(t, "Merge")
                if ok and not getattr(t, "was_canceled", False) and not t.isCanceled() and t.result is not None:
                    self._apply_merge_result(t.result, active_opts=opts)

        task = TrajectoryMergeTask(
            measures=self.measure_records, positions=self.position_records, measure_fields=self.measure_fields,
            options=opts, road_layer=self.selected_road_layer(), on_finished=_done,
        )
        self._launch_task(task, "Running trajectory reconstruction in background...")
        return task

    def run_merge_sync(self) -> Optional[MergeResult]:
        if not self._ensure_inputs_ready():
            return None
        opts = self.build_engine_options()
        res = MergeEngine.merge(
            measures=self.measure_records, positions=self.position_records,
            measure_fields=self.measure_fields, options=opts, road_layer=self.selected_road_layer(),
        )
        self._apply_merge_result(res, active_opts=opts)
        return res

    def _run_cross_validation(self) -> Optional[CrossValidationTask]:
        if not self.position_records and not self.input_panel.load_input_files(False):
            return None
        self.cancel_active_task()
        opts = self.build_engine_options()

        def _done(t: CrossValidationTask, ok: bool) -> None:
            if not (sip.isdeleted(self) or sip.isdeleted(self.merge_panel) or self._active_task is not t):
                self._finish_task_ui(t, "Cross-validation")
                if ok and not getattr(t, "was_canceled", False) and not t.isCanceled() and t.report is not None:
                    self._apply_cv_report(t.report, active_opts=opts)

        task = CrossValidationTask(
            positions=self.position_records, options=opts, road_layer=self.selected_road_layer(), on_finished=_done,
        )
        self._launch_task(task, "Running holdout cross-validation in background...")
        return task

    def run_cross_validation_sync(self) -> Optional[ValidationReport]:
        if not self.position_records and not self.input_panel.load_input_files(False):
            return None
        opts = self.build_engine_options()
        rep = CrossValidator.evaluate(
            positions=self.position_records, options=opts, road_layer=self.selected_road_layer()
        )
        self._apply_cv_report(rep, active_opts=opts)
        return rep

    def _detach_task(self, t: QgsTask) -> None:
        if not sip.isdeleted(t):
            safe_disconnect(getattr(t, "statusChanged", None), self._on_task_status)
            safe_disconnect(getattr(t, "subStatusChanged", None), self._on_task_sub_status)
        cancel_task_safely(t, detach=True)

    def cancel_active_task(self) -> None:
        t, self._active_task = self._active_task, None
        if t is not None:
            self._detach_task(t)
        if not sip.isdeleted(self) and not sip.isdeleted(self.merge_panel):
            self.merge_panel.set_busy_state(False, "Task canceled." if t is not None else "")

    def wait_for_active_task(self, timeout_ms: int = 120000) -> bool:
        task = self._active_task
        if task is None or sip.isdeleted(task):
            return True
        wait_for_qgstask(task, self, self._owned_timers, lambda: self._active_task is task, timeout_ms)
        return self._active_task is None

    def cleanup(self) -> None:
        tracked = list(self._spawned_tasks)
        if self._active_task is not None and self._active_task not in self._spawned_tasks:
            tracked.append(self._active_task)
        self._active_task = None
        self._spawned_tasks.clear()
        for t in tracked:
            self._detach_task(t)
        for tmr in list(self._owned_timers):
            if not sip.isdeleted(tmr):
                tmr.stop()
        self._owned_timers.clear()
        if not sip.isdeleted(self.map_panel):
            self.map_panel.unset_extent_tool()
        if not sip.isdeleted(self.charts_panel):
            self.charts_panel.chart_view.clear_chart()
        self._disconnect_project_signals()

    cleanup_for_unload = cleanup
    save_settings = _save_settings

    def closeEvent(self, event: Optional[QCloseEvent]) -> None:  # noqa: N802
        self.cancel_active_task()
        self.map_panel.unset_extent_tool()
        super().closeEvent(event)
