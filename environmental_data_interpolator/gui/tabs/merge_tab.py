# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tab 1 ('Merge'): Trajectory reconstruction controls, road network picker, QgsTask & CV runner."""

from __future__ import annotations

import html
import math
from pathlib import Path
import time
from typing import TYPE_CHECKING, Optional

import numpy as np
from qgis.core import Qgis, QgsProject, QgsVectorLayer, QgsWkbTypes
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QEvent, QTimer
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ...cartography.compat import is_layer_alive, is_project_alive
from ...core.io_handlers import write_merged_csv, write_merged_geojson
from ...core.models import (
    EngineOptions,
    MergeResult,
    ValidationReport,
    describe_scientific_method,
)
from ...core.tasks import (
    guard_gui_export_path,
    safe_qsettings_bool,
    safe_qsettings_float,
    safe_qsettings_str,
)
from ..widgets.branding import BrandedProgressBar, SubStepProgressBar, resolve_panel_theme

if TYPE_CHECKING:
    from ..dock_widget import EnvDataInterpolatorDock

INTERPOLATION_METHOD_ITEMS: tuple[tuple[str, str], ...] = (
    ("Auto Hybrid (Recommended)", "auto_hybrid"),
    ("Offline QGIS Road Network (HMM Viterbi)", "offline_hmm_network"),
    ("Online Multi-Profile OSRM (Opt-In)", "online_osrm_network"),
    ("Turn-Damped Monotone Hermite (PCHIP)", "turn_damped_pchip"),
    ("Adaptive Kalman-RTS Smoother", "kalman_rts"),
    ("Urban Rapid-Transit Corridor", "corridor_metro"),
    ("Metric Linear Baseline", "linear_baseline"),
)

GEOJSON_EXPORT_ITEMS: tuple[tuple[str, str], ...] = (
    ("GeoJSON: Sensor Points", "points"),
    ("GeoJSON: Street Routes", "routes"),
    ("GeoJSON: Uncertainty Zones", "uncertainty"),
)

_GENERATED_GROUP_MARKERS: tuple[str, ...] = (
    "raw gps",
    "observed gps anchors",
    "sensor measurements",
    "directional trajectory segments",
    "95% positional uncertainty",
    "urban exposure surface",
    "reference kml/gpx trajectory",
    "sampling regime classification",
    "positional confidence score",
    "travel & mobility mode",
    "trajectory reconstruction method",
)


class MergeTab(QWidget):
    """Modular Merge tab exposing mathematical parameters, road layers, CV, and typed exports."""

    def __init__(
        self,
        dock: "EnvDataInterpolatorDock",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.dock = dock
        self._sub_stage_started_mono: float = 0.0
        self._sub_stage_base_text: str = ""
        self._sub_stage_is_network: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        engine_group = QGroupBox("Smart Spatio-Temporal Reconstruction", self)
        form = QFormLayout(engine_group)
        form.setSpacing(7)

        self.smart_autopilot_check = QCheckBox(
            "Smart AutoPilot (Recommended)",
            engine_group,
        )
        self.smart_autopilot_check.setChecked(True)
        self.smart_autopilot_hint = QLabel(engine_group)
        self.smart_autopilot_hint.setWordWrap(True)

        self.interpolation_method_combo = QComboBox(engine_group)
        for label, code in INTERPOLATION_METHOD_ITEMS:
            self.interpolation_method_combo.addItem(label, code)

        road_row = QHBoxLayout()
        self.road_layer_combo = QComboBox(engine_group)
        self.refresh_road_layers_button = QPushButton("Refresh", engine_group)
        self.refresh_road_layers_button.clicked.connect(
            lambda _checked=False: self.refresh_road_layers()
        )
        road_row.addWidget(self.road_layer_combo, 1)
        road_row.addWidget(self.refresh_road_layers_button, 0)

        self.manual_thresholds_widget = QWidget(engine_group)
        m_form = QFormLayout(self.manual_thresholds_widget)
        m_form.setContentsMargins(0, 0, 0, 0)
        m_form.setSpacing(6)

        self.exact_match_seconds_spin = QDoubleSpinBox(self.manual_thresholds_widget)
        self.exact_match_seconds_spin.setRange(0.5, 3600.0)
        self.exact_match_seconds_spin.setDecimals(1)
        self.exact_match_seconds_spin.setSingleStep(1.0)
        self.exact_match_seconds_spin.setSuffix(" s")
        self.exact_match_seconds_spin.setValue(5.0)
        self.nearest_seconds_spin = self.exact_match_seconds_spin

        self.dwell_radius_spin = QDoubleSpinBox(self.manual_thresholds_widget)
        self.dwell_radius_spin.setRange(5.0, 500.0)
        self.dwell_radius_spin.setDecimals(1)
        self.dwell_radius_spin.setSingleStep(5.0)
        self.dwell_radius_spin.setSuffix(" m")
        self.dwell_radius_spin.setValue(30.0)
        self.stationary_radius_spin = self.dwell_radius_spin

        self.dwell_min_seconds_spin = QDoubleSpinBox(self.manual_thresholds_widget)
        self.dwell_min_seconds_spin.setRange(10.0, 14400.0)
        self.dwell_min_seconds_spin.setDecimals(1)
        self.dwell_min_seconds_spin.setSingleStep(30.0)
        self.dwell_min_seconds_spin.setSuffix(" s")
        self.dwell_min_seconds_spin.setValue(180.0)
        self.stationary_minutes_spin = self.dwell_min_seconds_spin

        self.max_dwell_gap_seconds_spin = QDoubleSpinBox(self.manual_thresholds_widget)
        self.max_dwell_gap_seconds_spin.setRange(60.0, 86400.0)
        self.max_dwell_gap_seconds_spin.setDecimals(0)
        self.max_dwell_gap_seconds_spin.setSingleStep(300.0)
        self.max_dwell_gap_seconds_spin.setSuffix(" s")
        self.max_dwell_gap_seconds_spin.setValue(3600.0)

        self.max_interpolation_gap_seconds_spin = QDoubleSpinBox(self.manual_thresholds_widget)
        self.max_interpolation_gap_seconds_spin.setRange(30.0, 14400.0)
        self.max_interpolation_gap_seconds_spin.setDecimals(0)
        self.max_interpolation_gap_seconds_spin.setSingleStep(60.0)
        self.max_interpolation_gap_seconds_spin.setSuffix(" s")
        self.max_interpolation_gap_seconds_spin.setValue(1800.0)
        self.max_gap_minutes_spin = self.max_interpolation_gap_seconds_spin

        m_form.addRow("Exact Match Window:", self.exact_match_seconds_spin)
        m_form.addRow("Stay-Point Radius:", self.dwell_radius_spin)
        m_form.addRow("Min Stay Duration:", self.dwell_min_seconds_spin)
        m_form.addRow("Max Dwell Hold Gap:", self.max_dwell_gap_seconds_spin)
        m_form.addRow("Max Transit Interp Gap:", self.max_interpolation_gap_seconds_spin)
        self.manual_thresholds_widget.setVisible(False)
        self.smart_autopilot_check.toggled.connect(self._on_smart_autopilot_toggled)

        self.enable_spike_filter_check = QCheckBox(
            "Filter GNSS multipath && ping-pong spikes", engine_group
        )
        self.enable_spike_filter_check.setChecked(True)

        self.mask_sentinel_zeros_check = QCheckBox(
            "Mask sentinel AQI=0 on missing PM rows", engine_group
        )
        self.mask_sentinel_zeros_check.setChecked(True)

        form.addRow("Mode:", self.smart_autopilot_check)
        form.addRow(self.smart_autopilot_hint)
        form.addRow("Method:", self.interpolation_method_combo)
        form.addRow("Road Layer:", road_row)
        form.addRow(self.manual_thresholds_widget)
        form.addRow("", self.enable_spike_filter_check)
        form.addRow("", self.mask_sentinel_zeros_check)
        layout.addWidget(engine_group)

        routing_group = QGroupBox("Street Network Routing && Long-Gap Behavior", self)
        r_form = QFormLayout(routing_group)
        self.routing_combo = QComboBox(routing_group)
        self.routing_combo.addItems(
            [
                "Auto OpenStreetMap Streets (Recommended)",
                "Local QGIS Road Layer",
                "Online OSRM Service",
                "Disabled",
            ]
        )
        for cmb in (
            self.interpolation_method_combo,
            self.road_layer_combo,
            self.routing_combo,
        ):
            cmb.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            cmb.setMinimumContentsLength(16)
        self.osrm_url_edit = QLineEdit(routing_group)
        self.osrm_url_edit.setPlaceholderText("https://routing.openstreetmap.de (Online OSRM only)")
        self.linear_fallback_check = QCheckBox(
            "Hold nearest anchor across unbridgeable gaps", routing_group
        )
        self.linear_fallback_check.setChecked(False)
        self.osrm_privacy_label = QLabel(routing_group)
        self.osrm_privacy_label.setWordWrap(True)
        r_form.addRow("Routing Mode:", self.routing_combo)
        r_form.addRow("OSRM Endpoint:", self.osrm_url_edit)
        r_form.addRow("", self.osrm_privacy_label)
        r_form.addRow("", self.linear_fallback_check)
        layout.addWidget(routing_group)

        run_group = QGroupBox("Execution, Results Summary && File Export", self)
        run_layout = QVBoxLayout(run_group)

        exec_row = QHBoxLayout()
        self.run_merge_button = QPushButton("Run Merge", run_group)
        self.run_merge_button.setToolTip(
            "Reconstructs all sensor points, street routes, stay hubs, and uncertainty zones "
            "together in a single pass."
        )
        self.cancel_task_button = QPushButton("Cancel", run_group)
        self.cancel_task_button.setEnabled(False)
        self.run_cv_button = QPushButton("Run Cross-Validation", run_group)
        self.run_cv_button.setToolTip(
            "Optional scientific accuracy check: hides real GPS points and measures how "
            "accurately each method reconstructs them."
        )
        self.run_merge_button.clicked.connect(lambda _checked=False: self.dock._run_merge())
        self.cancel_task_button.clicked.connect(
            lambda _checked=False: self.dock.cancel_active_task()
        )
        self.run_cv_button.clicked.connect(
            lambda _checked=False: self.dock._run_cross_validation()
        )
        exec_row.addWidget(self.run_merge_button)
        exec_row.addWidget(self.cancel_task_button)
        exec_row.addWidget(self.run_cv_button)
        run_layout.addLayout(exec_row)

        self.merge_progress_bar = BrandedProgressBar(self.dock.plugin_dir, run_group)
        self.merge_status_label = QLabel("Ready to reconstruct trajectory.", run_group)
        self.merge_status_label.setWordWrap(True)
        self.merge_status_label.setMinimumHeight(18)
        self.merge_status_label.setContentsMargins(1, 1, 1, 1)

        self.merge_sub_progress_bar = SubStepProgressBar(run_group)
        self.merge_sub_status_label = QLabel("Sub-step: Idle", run_group)
        self.merge_sub_status_label.setWordWrap(True)
        self.merge_sub_status_label.setMinimumHeight(18)
        self.merge_sub_status_label.setContentsMargins(1, 0, 1, 2)

        self._sub_ticker = QTimer(self)
        self._sub_ticker.setInterval(450)
        self._sub_ticker.timeout.connect(self._on_sub_ticker_tick)
        self.dock._owned_timers.append(self._sub_ticker)

        self.merge_summary_text = QTextBrowser(run_group)
        self.merge_summary_text.setReadOnly(True)
        self.merge_summary_text.setMinimumHeight(240)
        self.merge_summary_text.setPlaceholderText(
            "Click 'Run Merge' to clean your data, reconstruct missing GPS locations, "
            "and view a compact before/after summary card here."
        )
        run_layout.setSpacing(5)
        run_layout.addWidget(self.merge_progress_bar)
        run_layout.addWidget(self.merge_status_label)
        run_layout.addWidget(self.merge_sub_progress_bar)
        run_layout.addWidget(self.merge_sub_status_label)
        run_layout.addWidget(self.merge_summary_text, 1)

        exp_row = QHBoxLayout()
        self.export_csv_button = QPushButton("Export CSV", run_group)
        self.export_csv_button.setEnabled(False)
        self.export_csv_button.setToolTip("Save the complete reconstructed sensor table as a CSV file.")
        self.geojson_kind_combo = QComboBox(run_group)
        for label, code in GEOJSON_EXPORT_ITEMS:
            self.geojson_kind_combo.addItem(label, code)
        self.geojson_kind_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.geojson_kind_combo.setMinimumContentsLength(14)
        self.geojson_kind_combo.setToolTip(
            "Run Merge already computes everything in one pass. Because a single .geojson file "
            "can only store one geometry type, choose here whether to save Points, Routes, or "
            "Uncertainty Zones when clicking 'Export GeoJSON'."
        )
        self.export_geojson_button = QPushButton("Export GeoJSON", run_group)
        self.export_geojson_button.setEnabled(False)
        self.export_geojson_button.setToolTip(
            "Save the geometry layer selected on the left into a .geojson file."
        )
        self.export_csv_button.clicked.connect(self.export_csv)
        self.export_geojson_button.clicked.connect(self.export_geojson)
        exp_row.addWidget(self.export_csv_button)
        exp_row.addWidget(self.geojson_kind_combo, 1)
        exp_row.addWidget(self.export_geojson_button)
        run_layout.addLayout(exp_row)
        layout.addWidget(run_group, 1)

        self._custom_road_layer: Optional[QgsVectorLayer] = None
        self.refresh_road_layers()
        self.refresh_theme_styles()

    def refresh_road_layers(self, exclude_id: Optional[str] = None) -> None:
        """Populate road_layer_combo with live Line QgsVectorLayer instances in QgsProject."""
        prev_id = self.road_layer_combo.currentData()
        self.road_layer_combo.blockSignals(True)
        self.road_layer_combo.clear()
        self.road_layer_combo.addItem("None (No local road layer)", None)

        project = QgsProject.instance()
        if is_project_alive(project):
            for lyr_id, lyr in project.mapLayers().items():
                if exclude_id and lyr_id == exclude_id:
                    continue
                if not is_layer_alive(lyr, project) or not isinstance(lyr, QgsVectorLayer):
                    continue
                if QgsWkbTypes.geometryType(lyr.wkbType()) != Qgis.GeometryType.Line:
                    continue
                if str(lyr.customProperty("edi/generated_layer", "") or "") == "1":
                    continue
                low_name = lyr.name().strip().lower()
                if any(marker in low_name for marker in _GENERATED_GROUP_MARKERS):
                    continue
                self.road_layer_combo.addItem(f"{lyr.name()} ({lyr.featureCount()})", lyr_id)

        if self._custom_road_layer is not None and is_layer_alive(self._custom_road_layer):
            cid = self._custom_road_layer.id()
            if cid != exclude_id and self.road_layer_combo.findData(cid) < 0:
                self.road_layer_combo.addItem(
                    f"{self._custom_road_layer.name()} (detached)", cid
                )
        elif exclude_id and self._custom_road_layer is not None:
            self._custom_road_layer = None

        if prev_id is not None and prev_id != exclude_id:
            idx = self.road_layer_combo.findData(prev_id)
            if idx >= 0:
                self.road_layer_combo.setCurrentIndex(idx)
        self.road_layer_combo.blockSignals(False)

    def set_road_layer(self, layer: Optional[QgsVectorLayer]) -> None:
        """Select a specific road QgsVectorLayer (including standalone memory layers)."""
        if layer is None or not is_layer_alive(layer):
            self._custom_road_layer = None
            self.road_layer_combo.setCurrentIndex(0)
            return
        self._custom_road_layer = layer
        self.refresh_road_layers()
        idx = self.road_layer_combo.findData(layer.id())
        if idx >= 0:
            self.road_layer_combo.setCurrentIndex(idx)

    def selected_road_layer(self) -> Optional[QgsVectorLayer]:
        """Return currently selected live Line QgsVectorLayer, or None if deleted/unselected."""
        lyr_id = self.road_layer_combo.currentData()
        if not lyr_id:
            return None
        project = QgsProject.instance()
        if is_project_alive(project):
            cand = project.mapLayer(str(lyr_id))
            if is_layer_alive(cand, project) and isinstance(cand, QgsVectorLayer):
                return cand
        if (
            self._custom_road_layer is not None
            and is_layer_alive(self._custom_road_layer)
            and self._custom_road_layer.id() == str(lyr_id)
        ):
            return self._custom_road_layer
        return None

    def selected_interpolation_method(self) -> str:
        """Return canonical interpolation method identifier from combo box."""
        data = self.interpolation_method_combo.currentData()
        if isinstance(data, str) and data:
            return data
        raw_txt = self.interpolation_method_combo.currentText().strip()
        for label, code in INTERPOLATION_METHOD_ITEMS:
            if raw_txt in (label, code):
                return code
        return "auto_hybrid"

    def set_interpolation_method(self, method: str) -> None:
        """Select interpolation method by canonical code or display label."""
        norm = str(method or "auto_hybrid").strip()
        idx = self.interpolation_method_combo.findData(norm)
        if idx >= 0:
            self.interpolation_method_combo.setCurrentIndex(idx)
            return
        txt_idx = self.interpolation_method_combo.findText(norm)
        if txt_idx >= 0:
            self.interpolation_method_combo.setCurrentIndex(txt_idx)

    def _on_smart_autopilot_toggled(self, checked: bool) -> None:
        """Show manual threshold spinboxes only when Smart AutoPilot is unchecked."""
        self.manual_thresholds_widget.setVisible(not bool(checked))
        self.smart_autopilot_hint.setVisible(bool(checked))

    def build_engine_options(self) -> EngineOptions:
        """Build EngineOptions from current MergeTab controls with Smart AutoPilot & Auto OSM routing."""
        method = self.selected_interpolation_method()
        road_lyr = self.selected_road_layer()
        routing_mode = self.routing_combo.currentText().strip()
        raw_osrm = self.osrm_url_edit.text().strip()
        if "project-osrm.org" in raw_osrm.lower():
            raw_osrm = ""

        osrm_enabled = (method == "online_osrm_network") or (
            routing_mode == "Online OSRM Service" and bool(raw_osrm)
        )
        effective_osrm = raw_osrm if osrm_enabled else ""
        if method == "online_osrm_network" and not effective_osrm:
            effective_osrm = "https://routing.openstreetmap.de"

        auto_osm = (routing_mode == "Auto OpenStreetMap Streets (Recommended)") and (
            road_lyr is None
        )
        prefer_network = bool(
            auto_osm
            or road_lyr is not None
            or method in {"offline_hmm_network", "online_osrm_network"}
            or (routing_mode == "Local QGIS Road Layer" and road_lyr is not None)
            or bool(effective_osrm)
        )
        return EngineOptions(
            interpolation_method=method,
            exact_match_seconds=float(self.exact_match_seconds_spin.value()),
            dwell_radius_m=float(self.dwell_radius_spin.value()),
            dwell_min_seconds=float(self.dwell_min_seconds_spin.value()),
            max_dwell_gap_seconds=float(self.max_dwell_gap_seconds_spin.value()),
            max_interpolation_gap_seconds=float(self.max_interpolation_gap_seconds_spin.value()),
            allow_coarse_long_gap_hold=bool(self.linear_fallback_check.isChecked()),
            enable_spike_filter=bool(self.enable_spike_filter_check.isChecked()),
            mask_sentinel_zeros=bool(self.mask_sentinel_zeros_check.isChecked()),
            deduplicate_measures=True,
            prefer_network=prefer_network,
            osrm_base_url=effective_osrm,
            smart_autopilot=bool(self.smart_autopilot_check.isChecked()),
            auto_fetch_osm_streets=bool(auto_osm),
        )

    def describe_options_labels(self, opts: EngineOptions) -> tuple[str, str]:
        """Derive human-readable (method_label, routing_label) from captured EngineOptions."""
        method_code = str(getattr(opts, "interpolation_method", "auto_hybrid") or "auto_hybrid").strip()
        method_label = next(
            (lbl for lbl, code in INTERPOLATION_METHOD_ITEMS if code == method_code),
            method_code,
        )
        if bool(getattr(opts, "auto_fetch_osm_streets", False)):
            routing_label = "Auto OpenStreetMap Streets (Recommended)"
        elif bool(getattr(opts, "osrm_base_url", "").strip()) or method_code == "online_osrm_network":
            routing_label = "Online OSRM Service"
        elif bool(getattr(opts, "prefer_network", False)):
            routing_label = "Local QGIS Road Layer"
        else:
            routing_label = "Disabled"
        return method_label, routing_label

    def refresh_theme_styles(self) -> None:
        """Apply high-contrast theme colors to MergeTab helper labels and summary card."""
        win_t = resolve_panel_theme(self, use_base_role=False)
        self.smart_autopilot_hint.setText(
            f"<small style='color:{win_t['hint_accent']};'>Automatically detects sensor cadence, "
            "holds multi-hour stationary stays, and hides advanced numeric settings. "
            "Uncheck for manual tuning.</small>"
        )
        self.osrm_privacy_label.setText(
            f"<small style='color:{win_t['hint_fg']};'><b>Auto OpenStreetMap Streets</b> downloads "
            "and caches public street geometry for your study area so interpolated points follow "
            "real sidewalks/streets and never fall inside buildings. Use <b>Local QGIS Road Layer</b> "
            "or <b>Disabled</b> for 100% offline operation.</small>"
        )
        if self.dock.merge_result is not None or self.dock.cv_report is not None:
            self.render_summary(self.dock.merge_result, self.dock.cv_report)

    def changeEvent(self, event: Optional[QEvent]) -> None:  # noqa: N802
        """Re-style helper hints and summary table when QGIS UI theme changes."""
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.refresh_theme_styles()

    def update_sub_progress(self, message: str, sub_pct: int) -> None:
        """Update secondary sub-stage bar & label, activating live elapsed-time ticker on network waits."""
        if sip.isdeleted(self) or sip.isdeleted(self.merge_sub_progress_bar):
            return
        clamped = max(0, min(100, int(sub_pct)))
        self.merge_sub_progress_bar.setValue(clamped)
        txt = str(message or "").strip()
        if txt:
            low = txt.lower()
            is_net_wait = ("downloading openstreetmap" in low or "querying osrm" in low) and clamped < 82
            if txt != self._sub_stage_base_text:
                self._sub_stage_base_text = txt
                self._sub_stage_started_mono = time.monotonic()
            self._sub_stage_is_network = is_net_wait
            self._set_styled_sub_label(txt)
            if is_net_wait and not self._sub_ticker.isActive():
                self._sub_ticker.start()
            elif not is_net_wait and self._sub_ticker.isActive():
                self._sub_ticker.stop()

    def _set_styled_sub_label(self, text: str) -> None:
        if sip.isdeleted(self.merge_sub_status_label):
            return
        win_t = resolve_panel_theme(self, use_base_role=False)
        esc = html.escape(text)
        self.merge_sub_status_label.setText(
            f"<span style='font-size:7.6pt; color:{win_t['hint_accent']};'>&#9656; {esc}</span>"
        )

    def _on_sub_ticker_tick(self) -> None:
        if sip.isdeleted(self) or not self._sub_stage_is_network:
            if not sip.isdeleted(self) and self._sub_ticker.isActive():
                self._sub_ticker.stop()
            return
        elapsed = max(0.0, time.monotonic() - self._sub_stage_started_mono)
        cur_v = self.merge_sub_progress_bar.value()
        if cur_v < 76:
            # Gentle asymptotic creep during server-side Overpass spatial query execution
            target_v = min(76, max(cur_v, int(18 + 56.0 * (1.0 - math.exp(-elapsed / 12.0)))))
            self.merge_sub_progress_bar.setValue(target_v)
        self._set_styled_sub_label(f"{self._sub_stage_base_text} [{elapsed:.1f}s elapsed]")

    def set_busy_state(self, busy: bool, status_text: str = "") -> None:
        """Toggle Run / Cancel button enablement while a background QgsTask is active."""
        if sip.isdeleted(self) or sip.isdeleted(self.run_merge_button):
            return
        self.run_merge_button.setEnabled(not busy)
        if not sip.isdeleted(self.run_cv_button):
            self.run_cv_button.setEnabled(not busy)
        if not sip.isdeleted(self.cancel_task_button):
            self.cancel_task_button.setEnabled(busy)
        if busy:
            self._sub_stage_started_mono = time.monotonic()
            self._sub_stage_base_text = "Initializing background worker..."
            self._sub_stage_is_network = False
            if not sip.isdeleted(self.merge_sub_progress_bar):
                self.merge_sub_progress_bar.setValue(5)
            self._set_styled_sub_label("Initializing background worker...")
        else:
            self._sub_stage_is_network = False
            if self._sub_ticker.isActive():
                self._sub_ticker.stop()
        if status_text and not sip.isdeleted(self.merge_status_label):
            self.merge_status_label.setText(status_text)

    def format_diagnostics_summary(
        self,
        result: Optional[MergeResult],
        cv_report: Optional[ValidationReport],
    ) -> str:
        """Render concise plain-text diagnostics & cross-validation summary."""
        parts: list[str] = []
        if result is not None:
            d = result.diagnostics
            pct = 100.0 * float(d.resolved_count) / float(max(1, d.total_measures_dedup))
            parts.extend(
                [
                    f"Mapped Sensor Readings: {d.resolved_count:,} / {d.total_measures_dedup:,} ({pct:.1f}%)",
                    f"Input Cleaning: {d.duplicates_removed:,} duplicates removed, "
                    f"{d.sentinel_zeros_masked:,} warm-up AQI=0 errors cleaned",
                    f"Phone GPS Fixes: {d.clean_positions_used:,} clean / {d.total_positions_raw:,} raw "
                    f"({d.multipath_outliers_flagged:,} noisy GPS jumps removed)",
                    f"Location Breakdown: direct_match={d.regime_counts.get('exact_match', 0):,}, "
                    f"stationary_stays={d.regime_counts.get('dwell_hold', 0):,} "
                    f"({d.dwell_clusters_found:,} spots), "
                    f"street_route_estimated={d.regime_counts.get('transit_interpolated', 0):,}, "
                    f"unassigned_gaps={d.unresolved_count:,}",
                ]
            )
            if d.detected_projected_epsg is not None:
                parts.append(f"Map Projection (CRS): EPSG:{d.detected_projected_epsg}")
        if cv_report is not None:
            parts.append("")
            parts.append("--- Spatial Cross-Validation Benchmark ---")
            parts.append(cv_report.summary_text)
        return "\n".join(parts)

    @staticmethod
    def _friendly_cv_method_name(method_code: str) -> str:
        mapping = {
            "auto_hybrid": "Smart Hybrid",
            "turn_damped_pchip": "Smooth Curve (PCHIP)",
            "kalman_rts": "Kalman-RTS Smoother",
            "offline_hmm_network": "Street Network (HMM)",
            "online_osrm_network": "OSRM Street Routing",
            "linear_metric": "Straight-Line Linear",
            "linear_baseline": "Straight-Line Linear",
            "legacy_nearest": "Basic Nearest Match",
        }
        return mapping.get(str(method_code).strip(), str(method_code))

    @staticmethod
    def _friendly_holdout_label(mode_code: str) -> str:
        raw = str(mode_code).strip().lower()
        if raw == "loocv":
            return "Single-Point"
        if raw.startswith("block_"):
            return f"{raw.replace('block_', '')} Gap"
        return mode_code

    def _build_cv_card_html(
        self,
        cv_report: ValidationReport,
        t: dict[str, str],
    ) -> str:
        bdr = t["tbl_border"]
        th_s = (
            f"background-color:{t['tbl_hdr_bg']}; color:{t['tbl_hdr_fg']}; "
            f"padding:3px 5px; border:1px solid {bdr}; font-size:7.5pt; text-align:left;"
        )
        th_r = (
            f"background-color:{t['tbl_hdr_bg']}; color:{t['tbl_hdr_fg']}; "
            f"padding:3px 5px; border:1px solid {bdr}; font-size:7.5pt; text-align:right;"
        )
        best_label = html.escape(self._friendly_cv_method_name(cv_report.best_method))
        imp_pct = 0.0
        if cv_report.legacy_median_error_m > 1e-6:
            imp_pct = (
                100.0
                * (cv_report.legacy_median_error_m - cv_report.best_median_error_m)
                / cv_report.legacy_median_error_m
            )
        imp_txt = (
            f"<b>{imp_pct:+.0f}%</b> error vs. basic nearest match ({cv_report.legacy_median_error_m:.1f} m)"
            if cv_report.legacy_median_error_m > 1e-6
            else f"RMSE: {cv_report.best_rmse_m:.1f} m"
        )

        loocv_rows = [m for m in cv_report.metrics if m.holdout_mode == "loocv"]
        disp_metrics = loocv_rows[:5] if loocv_rows else list(cv_report.metrics[:5])
        row_html: list[str] = []
        for idx, m in enumerate(disp_metrics):
            is_best = m.method == cv_report.best_method and (
                not loocv_rows or m.holdout_mode == "loocv"
            )
            bg = f"background-color:{t['tbl_alt_bg']};" if idx % 2 == 1 else ""
            star = "&#9733; " if is_best else ""
            m_lbl = html.escape(self._friendly_cv_method_name(m.method))
            h_lbl = html.escape(self._friendly_holdout_label(m.holdout_mode))
            cov_pct = 100.0 * float(m.empirical_coverage_95)
            td_base = f"padding:2px 5px; border:1px solid {bdr}; font-size:7.5pt;"
            row_html.append(
                f"<tr style='{bg}'>"
                f"<td style='{td_base}'><b>{star}{m_lbl}</b></td>"
                f"<td style='{td_base} color:{t['muted']};'>{h_lbl}</td>"
                f"<td style='{td_base} text-align:right;'><b>{m.median_error_m:.1f} m</b></td>"
                f"<td style='{td_base} text-align:right;'>{cov_pct:.0f}%</td></tr>"
            )
        table_block = (
            "<table width='100%' cellspacing='0' cellpadding='0' "
            "style='border-collapse:collapse; margin-top:4px;'>"
            f"<tr><th style='{th_s}'>Method</th><th style='{th_s}'>Holdout</th>"
            f"<th style='{th_r}'>Typical Error</th><th style='{th_r}'>95% Zone</th></tr>"
            f"{''.join(row_html)}</table>"
            if row_html
            else ""
        )
        return (
            f"<div style='border:1px solid {t['h3']}; background-color:{t['tbl_alt_bg']}; "
            "padding:6px 8px; border-radius:5px; margin-bottom:7px;'>"
            f"<div style='color:{t['h3']}; font-weight:bold; font-size:8.5pt;'>"
            f"&#10003; Accuracy Check (Cross-Validation) &mdash; Best: {best_label} "
            f"({cv_report.best_median_error_m:.1f} m typical error)</div>"
            f"<div style='color:{t['muted']}; font-size:7.5pt; margin-top:2px;'>"
            "<b>What this did:</b> Temporarily hid real GPS points from your track, asked each "
            "method to re-estimate them, and measured the distance to your true GPS fixes "
            f"({imp_txt}). <i>95% Zone</i> shows how often the true location fell inside our "
            "predicted 95% uncertainty ellipse (target &approx; 95%).</div>"
            f"{table_block}</div>"
        )

    def format_diagnostics_html(
        self,
        result: Optional[MergeResult],
        cv_report: Optional[ValidationReport],
    ) -> str:
        """Render compact, modern dashboard summary card & tables updating visibly per run/model."""
        t = resolve_panel_theme(self.merge_summary_text, use_base_role=True)
        bdr = t["tbl_border"]
        font_stack = "'Segoe UI', Inter, Calibri, 'DejaVu Sans', sans-serif"
        th_style = (
            f"background-color:{t['tbl_hdr_bg']}; color:{t['tbl_hdr_fg']}; "
            f"padding:3px 6px; border:1px solid {bdr}; text-align:left; font-size:7.5pt;"
        )
        td_l = f"padding:3px 6px; border:1px solid {bdr}; font-size:8pt;"
        td_r = (
            f"padding:3px 6px; border:1px solid {bdr}; text-align:right; "
            "font-weight:bold; font-size:8pt; white-space:nowrap;"
        )

        blocks: list[str] = [
            f"<div style=\"font-family:{font_stack}; font-size:8pt; "
            f"line-height:1.32; color:{t['text']};\">"
        ]

        if result is not None:
            d = result.diagnostics
            total_m = max(1, d.total_measures_dedup)
            pct = 100.0 * float(d.resolved_count) / float(total_m)
            exact_n = d.regime_counts.get("exact_match", 0)
            dwell_n = d.regime_counts.get("dwell_hold", 0)
            transit_n = d.regime_counts.get("transit_interpolated", 0)
            bound_n = d.regime_counts.get("boundary_hold", 0)
            crs_txt = (
                f"EPSG:{d.detected_projected_epsg}"
                if d.detected_projected_epsg is not None
                else "Auto Local Metric"
            )

            run_no = int(getattr(self.dock, "merge_run_count", 0) or 1)
            run_ts = str(getattr(self.dock, "last_merge_time_str", "") or "")
            meth_lbl = html.escape(
                str(getattr(self.dock, "last_merge_method_label", "") or self.interpolation_method_combo.currentText())
            )
            rout_lbl = html.escape(
                str(getattr(self.dock, "last_merge_routing_label", "") or self.routing_combo.currentText())
            )
            run_badge = f"Run #{run_no}" + (f" ({run_ts})" if run_ts else "")

            resolved_recs = [
                r for r in result.records if r.latitude is not None and r.longitude is not None
            ]
            confs = [float(r.confidence_score) for r in resolved_recs]
            r95s = [
                float(r.uncertainty_radius_95_m)
                for r in resolved_recs
                if r.uncertainty_radius_95_m is not None and math.isfinite(float(r.uncertainty_radius_95_m))
            ]
            shifts = [
                float(r.refinement_shift_m)
                for r in resolved_recs
                if r.refinement_shift_m is not None and math.isfinite(float(r.refinement_shift_m))
            ]
            mean_conf_str = f"{float(np.mean(confs)):.1f}%" if confs else "N/A"
            med_r95_str = f"{float(np.median(r95s)):.1f} m" if r95s else "N/A"
            med_shift_str = f"{float(np.median(shifts)):.1f} m" if shifts else "0.0 m"

            blocks.append(
                f"<div style='background-color:{t['banner_bg']}; color:{t['banner_fg']}; "
                "padding:5px 8px; border-radius:5px; margin-bottom:6px;'>"
                f"<b style='font-size:8.5pt;'>&#10003; [{html.escape(run_badge)}] Refined {d.resolved_count:,} of "
                f"{d.total_measures_dedup:,} Sensor Readings ({pct:.1f}% Coverage)</b><br/>"
                f"<span style='color:{t['banner_sub']}; font-size:7.5pt;'>"
                f"Model: <b>{meth_lbl}</b> &middot; Routing: <b>{rout_lbl}</b><br/>"
                f"Mean Confidence: <b>{mean_conf_str}</b> &middot; Median R95: <b>{med_r95_str}</b> &middot; "
                f"Median Shift: <b>{med_shift_str}</b> &middot; CRS: <b>{crs_txt}</b></span></div>"
            )

            if cv_report is not None:
                blocks.append(self._build_cv_card_html(cv_report, t))

            # Table 1: Input Data & Automatic Quality Cleaning
            blocks.append(
                f"<div style='margin:6px 0 2px 0; color:{t['h4']}; "
                "font-weight:bold; font-size:8pt;'>"
                "1. Input Data &amp; Automatic Quality Cleaning</div>"
                "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>"
                f"<tr><th style='{th_style}'>Source</th><th style='{th_style}'>Summary</th></tr>"
                f"<tr><td style='{td_l}; width:24%;'><b>Sensor CSV</b></td>"
                f"<td style='{td_l}'><b>{d.total_measures_dedup:,}</b> valid rows "
                f"<span style='color:{t['muted']};'>(from {d.total_measures_raw:,}; "
                f"{d.duplicates_removed:,} dupes &amp; {d.sentinel_zeros_masked:,} warm-up "
                "<code>AQI=0</code> cleaned)</span></td></tr>"
                f"<tr style='background-color:{t['tbl_alt_bg']};'>"
                f"<td style='{td_l}'><b>Raw GPS</b></td>"
                f"<td style='{td_l}'><b>{d.clean_positions_used:,}</b> clean anchors "
                f"<span style='color:{t['muted']};'>(from {d.total_positions_raw:,}; "
                f"{d.multipath_outliers_flagged:,} multipath spikes removed)</span></td></tr></table>"
            )

            # Table 2: Active Scientific Methods Breakdown (changes visibly whenever model/routing changes!)
            meth_counts = dict(d.method_counts)
            if not meth_counts and result.records:
                for r in result.records:
                    meth_counts[r.location_method] = meth_counts.get(r.location_method, 0) + 1
            meth_rows: list[str] = []
            for idx_m, (m_key, m_cnt) in enumerate(
                sorted(meth_counts.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))
            ):
                if m_key == "unresolved" or int(m_cnt) <= 0:
                    continue
                alt_bg = f" style='background-color:{t['tbl_alt_bg']};'" if idx_m % 2 == 1 else ""
                sci_lbl = html.escape(describe_scientific_method("", str(m_key)))
                meth_rows.append(
                    f"<tr{alt_bg}><td style='{td_l}'><b>{sci_lbl}</b></td>"
                    f"<td style='{td_r}'>{int(m_cnt):,}</td></tr>"
                )
            if meth_rows:
                blocks.append(
                    f"<div style='margin:6px 0 2px 0; color:{t['h4']}; "
                    "font-weight:bold; font-size:8pt;'>"
                    "2. How Sensor Locations Were Reconstructed (Active Scientific Methods)</div>"
                    "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>"
                    f"<tr><th style='{th_style}'>Scientific Algorithm</th>"
                    f"<th style='{th_style}; text-align:right;'>Rows</th></tr>"
                    f"{''.join(meth_rows)}</table>"
                )

            # Table 3: Spatio-Temporal Sampling Regimes
            extra_bound_row = (
                f"<tr><td style='{td_l}'><b>Held at Nearest Anchor</b> "
                f"<span style='color:{t['muted']}; font-size:7.5pt;'>(coarse gap hold)</span></td>"
                f"<td style='{td_r}'>{bound_n:,}</td></tr>"
                if bound_n > 0
                else ""
            )
            blocks.append(
                f"<div style='margin:6px 0 2px 0; color:{t['h4']}; "
                "font-weight:bold; font-size:8pt;'>"
                "3. Sampling Regimes &amp; Stay Hubs</div>"
                "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>"
                f"<tr><th style='{th_style}'>Regime</th>"
                f"<th style='{th_style}; text-align:right;'>Rows</th></tr>"
                f"<tr><td style='{td_l}'><b>Direct GNSS Co-Match</b> "
                f"<span style='color:{t['muted']}; font-size:7.5pt;'>(co-recorded)</span></td>"
                f"<td style='{td_r}'>{exact_n:,}</td></tr>"
                f"<tr style='background-color:{t['tbl_alt_bg']};'>"
                f"<td style='{td_l}'><b>Stationary Stay Hubs</b> "
                f"<span style='color:{t['muted']}; font-size:7.5pt;'>({d.dwell_clusters_found:,} "
                "stays)</span></td>"
                f"<td style='{td_r}'>{dwell_n:,}</td></tr>"
                f"<tr><td style='{td_l}'><b>Transit Reconstructed</b> "
                f"<span style='color:{t['muted']}; font-size:7.5pt;'>({len(result.segments):,} "
                "segments)</span></td>"
                f"<td style='{td_r}'>{transit_n:,}</td></tr>"
                f"{extra_bound_row}"
                f"<tr style='background-color:{t['tbl_alt_bg']};'>"
                f"<td style='{td_l}'><b>Unassigned Long Gaps</b> "
                f"<span style='color:{t['muted']}; font-size:7.5pt;'>(GPS off / subway tunnel)</span></td>"
                f"<td style='{td_r}'>{d.unresolved_count:,}</td></tr></table>"
            )

            blocks.append(
                f"<div style='margin-top:5px; font-size:7.8pt; color:{t['h3']};'>"
                "<b>Next:</b> Open <b>QGIS</b> tab &rarr; click "
                "<b>Add Trajectory Layers to Map</b>.</div>"
                f"<div style='margin-top:4px; padding-top:3px; border-top:1px solid {bdr}; "
                f"font-size:7.3pt; color:{t['muted']};'>"
                "<b>Academic Citation:</b> Chaharbakhsh, B. (2026) &middot; "
                "<b>DOI:</b> <code>10.5281/zenodo.25201600</code> &middot; "
                "<b>ORCID:</b> <code>0009-0001-7334-3069</code></div>"
            )
        elif cv_report is not None:
            blocks.append(self._build_cv_card_html(cv_report, t))

        blocks.append("</div>")
        return "".join(blocks)

    def render_summary(
        self,
        result: Optional[MergeResult],
        cv_report: Optional[ValidationReport],
    ) -> None:
        """Render rich HTML summary into merge_summary_text, forcing immediate refresh & top scroll."""
        if result is None and cv_report is None:
            self.merge_summary_text.clear()
            return
        html_doc = self.format_diagnostics_html(result, cv_report)
        self.merge_summary_text.clear()
        self.merge_summary_text.setHtml(html_doc)
        vbar = self.merge_summary_text.verticalScrollBar()
        if vbar is not None:
            vbar.setValue(0)
        self.merge_summary_text.viewport().update()

    def export_csv(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export reconstructed MergeResult records to a typed UTF-8 CSV file."""
        explicit = path is not None and not isinstance(path, bool)
        if explicit:
            checked = guard_gui_export_path(self.dock, Path(path), "CSV", explicit=True)  # type: ignore[arg-type]
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting CSV.")
            return None
        if not explicit:
            default_p = self.dock.suggested_export_path("refined_locations", "csv")
            selected, _ = QFileDialog.getSaveFileName(
                self, "Export Scientifically Refined CSV", default_p, "CSV files (*.csv)"
            )
            if not selected:
                return None
            checked = guard_gui_export_path(self.dock, Path(selected), "CSV", explicit=False)
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return None
        rows = write_merged_csv(checked, self.dock.merge_result)
        self.merge_status_label.setText(f"Exported {rows:,} rows to {checked.name}.")
        return checked

    def export_geojson(
        self,
        path: Optional[str | Path] = None,
        layer_kind: Optional[str] = None,
    ) -> Optional[Path]:
        """Export reconstructed points, routes, or 95% uncertainty ellipses to RFC 7946 GeoJSON."""
        explicit = path is not None and not isinstance(path, bool)
        if explicit:
            checked = guard_gui_export_path(
                self.dock, Path(path), "GeoJSON", explicit=True  # type: ignore[arg-type]
            )
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting GeoJSON.")
            return None
        combo_data = self.geojson_kind_combo.currentData()
        default_kind = (
            str(combo_data)
            if isinstance(combo_data, str) and combo_data
            else self.geojson_kind_combo.currentText().strip() or "points"
        )
        kind = (
            layer_kind
            if (isinstance(layer_kind, str) and layer_kind)
            else default_kind
        )
        if not explicit:
            default_p = self.dock.suggested_export_path(f"refined_{kind}", "geojson")
            selected, _ = QFileDialog.getSaveFileName(
                self, "Export RFC 7946 GeoJSON", default_p, "GeoJSON files (*.geojson *.json)"
            )
            if not selected:
                return None
            checked = guard_gui_export_path(self.dock, Path(selected), "GeoJSON", explicit=False)
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return None
        count = write_merged_geojson(checked, self.dock.merge_result, layer_kind=kind)
        self.merge_status_label.setText(
            f"Exported {count:,} {kind} features to {checked.name}."
        )
        return checked

    def restore_settings(self, s: object, p: str) -> None:
        """Restore MergeTab routing and spatio-temporal reconstruction settings safely."""
        default_routing = "Auto OpenStreetMap Streets (Recommended)"
        r_prov = safe_qsettings_str(
            s.value(f"{p}/routing_provider", default_routing), default_routing  # type: ignore[attr-defined]
        )
        if self.routing_combo.findText(r_prov) >= 0:
            self.routing_combo.setCurrentText(r_prov)
        self.smart_autopilot_check.setChecked(
            safe_qsettings_bool(
                s.value(f"{p}/smart_autopilot", True), True  # type: ignore[attr-defined]
            )
        )
        self._on_smart_autopilot_toggled(self.smart_autopilot_check.isChecked())
        raw_url = safe_qsettings_str(
            s.value(f"{p}/routing_url", ""), ""  # type: ignore[attr-defined]
        ).strip()
        if "project-osrm.org" in raw_url.lower():
            raw_url = ""
            if callable(getattr(s, "setValue", None)):
                s.setValue(f"{p}/routing_url", "")  # type: ignore[attr-defined]
        self.osrm_url_edit.setText(raw_url)
        self.linear_fallback_check.setChecked(
            safe_qsettings_bool(
                s.value(f"{p}/routing_linear_fallback", False), False  # type: ignore[attr-defined]
            )
        )
        self.exact_match_seconds_spin.setValue(
            safe_qsettings_float(
                s.value(f"{p}/exact_match_seconds", 5.0),  # type: ignore[attr-defined]
                5.0,
                min_val=0.5,
                max_val=3600.0,
            )
        )
        self.dwell_radius_spin.setValue(
            safe_qsettings_float(
                s.value(f"{p}/dwell_radius_m", 30.0),  # type: ignore[attr-defined]
                30.0,
                min_val=5.0,
                max_val=500.0,
            )
        )
        self.dwell_min_seconds_spin.setValue(
            safe_qsettings_float(
                s.value(f"{p}/dwell_min_seconds", 180.0),  # type: ignore[attr-defined]
                180.0,
                min_val=10.0,
                max_val=14400.0,
            )
        )
        self.max_dwell_gap_seconds_spin.setValue(
            safe_qsettings_float(
                s.value(f"{p}/max_dwell_gap_seconds", 3600.0),  # type: ignore[attr-defined]
                3600.0,
                min_val=60.0,
                max_val=86400.0,
            )
        )
        self.max_interpolation_gap_seconds_spin.setValue(
            safe_qsettings_float(
                s.value(f"{p}/max_interpolation_gap_seconds", 1800.0),  # type: ignore[attr-defined]
                1800.0,
                min_val=30.0,
                max_val=14400.0,
            )
        )
        self.set_interpolation_method(
            safe_qsettings_str(
                s.value(f"{p}/interpolation_method", "auto_hybrid"),  # type: ignore[attr-defined]
                "auto_hybrid",
            )
        )
        self.enable_spike_filter_check.setChecked(
            safe_qsettings_bool(
                s.value(f"{p}/enable_spike_filter", True), True  # type: ignore[attr-defined]
            )
        )
        self.mask_sentinel_zeros_check.setChecked(
            safe_qsettings_bool(
                s.value(f"{p}/mask_sentinel_zeros", True), True  # type: ignore[attr-defined]
            )
        )

    def save_settings(self, s: object, p: str) -> None:
        """Persist MergeTab routing and spatio-temporal reconstruction settings."""
        sv = s.setValue  # type: ignore[attr-defined]
        sv(f"{p}/routing_provider", self.routing_combo.currentText())
        sv(f"{p}/smart_autopilot", self.smart_autopilot_check.isChecked())
        sv(f"{p}/routing_url", self.osrm_url_edit.text())
        sv(f"{p}/routing_linear_fallback", self.linear_fallback_check.isChecked())
        sv(f"{p}/exact_match_seconds", float(self.exact_match_seconds_spin.value()))
        sv(f"{p}/dwell_radius_m", float(self.dwell_radius_spin.value()))
        sv(f"{p}/dwell_min_seconds", float(self.dwell_min_seconds_spin.value()))
        sv(f"{p}/max_dwell_gap_seconds", float(self.max_dwell_gap_seconds_spin.value()))
        sv(f"{p}/max_interpolation_gap_seconds", float(self.max_interpolation_gap_seconds_spin.value()))
        sv(f"{p}/interpolation_method", self.selected_interpolation_method())
        sv(f"{p}/enable_spike_filter", self.enable_spike_filter_check.isChecked())
        sv(f"{p}/mask_sentinel_zeros", self.mask_sentinel_zeros_check.isChecked())

    def connect_settings_signals(self, callback: object) -> None:
        """Connect MergeTab controls to dock _save_settings slot."""
        for chk in (
            self.smart_autopilot_check,
            self.linear_fallback_check,
            self.enable_spike_filter_check,
            self.mask_sentinel_zeros_check,
        ):
            chk.toggled.connect(callback)  # type: ignore[arg-type]
        self.osrm_url_edit.textChanged.connect(callback)  # type: ignore[arg-type]
        self.interpolation_method_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
        self.routing_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
        for spn in (
            self.exact_match_seconds_spin,
            self.dwell_radius_spin,
            self.dwell_min_seconds_spin,
            self.max_dwell_gap_seconds_spin,
            self.max_interpolation_gap_seconds_spin,
        ):
            spn.valueChanged.connect(callback)  # type: ignore[arg-type]
