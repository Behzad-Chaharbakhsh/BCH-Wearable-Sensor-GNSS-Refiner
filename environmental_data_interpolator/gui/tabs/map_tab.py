# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tab 4 ('Map'): Policy-compliant basemaps, CRS controls, QgsMapToolExtent & vector layouts."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Optional

from qgis.core import Qgis, QgsMessageLog, QgsProject, QgsRasterLayer, QgsRectangle
from qgis.gui import QgsMapCanvas, QgsMapToolExtent
from qgis.PyQt import sip
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...analytics.charts import ChartEngine
from ...cartography.basemaps import (
    BASEMAP_PRESETS,
    BasemapManager,
    add_or_activate_basemap,
    get_basemap_attribution,
)
from ...cartography.compat import LOG_TAG, is_project_alive
from ...cartography.print_layout import (
    PrintLayoutComposer,
    export_all_field_maps_zip,
)
from ...core.tasks import guard_gui_export_path, safe_qsettings_bool, safe_qsettings_str
from ..widgets.branding import BrandedProgressBar, PLUGIN_DISPLAY_NAME

if TYPE_CHECKING:
    from ..dock_widget import EnvDataInterpolatorDock

_DEFAULT_BASEMAP: str = (
    "Positron Light (OSM Street-Level)"
    if "Positron Light (OSM Street-Level)" in BASEMAP_PRESETS
    else BASEMAP_PRESETS[0]
)

_LEGACY_BASEMAP_MAP: dict[str, str] = {
    "carto light": "Positron Light (OSM Street-Level)",
    "cartodb positron": "Positron Light (OSM Street-Level)",
    "positron": "Positron Light (OSM Street-Level)",
    "positron light": "Positron Light (OSM Street-Level)",
    "carto dark": "Dark Matter (OSM Street-Level Dark)",
    "cartodb dark matter": "Dark Matter (OSM Street-Level Dark)",
    "dark matter": "Dark Matter (OSM Street-Level Dark)",
    "dark matter (osm street-level)": "Dark Matter (OSM Street-Level Dark)",
    "google satellite": "Esri World Imagery",
    "google hybrid": "Esri World Imagery",
    "esri satellite": "Esri World Imagery",
    "google maps": "OpenStreetMap Standard",
    "google streets": "OpenStreetMap Standard",
    "openstreetmap": "OpenStreetMap Standard",
    "osm": "OpenStreetMap Standard",
}


def _resolve_safe_basemap(raw_name: object) -> str:
    """Resolve any QSettings or UI basemap string safely to a canonical BASEMAP_PRESETS item."""
    if raw_name is None or isinstance(raw_name, bool):
        return _DEFAULT_BASEMAP
    cand = str(raw_name).strip()
    if not cand:
        return _DEFAULT_BASEMAP
    mapped = _LEGACY_BASEMAP_MAP.get(cand.lower(), cand)
    try:
        canonical = BasemapManager.normalize_preset_name(mapped)
    except ValueError:
        return _DEFAULT_BASEMAP
    return canonical if canonical in BASEMAP_PRESETS else _DEFAULT_BASEMAP


def _safe_basemap_attribution(raw_name: object) -> str:
    """Return legal attribution text without ever raising ValueError on empty/unknown names."""
    preset = _resolve_safe_basemap(raw_name)
    try:
        return get_basemap_attribution(preset)
    except ValueError:
        return "© OpenStreetMap contributors (ODbL)"


class MapTab(QWidget):
    """Modular Map tab managing ToS-compliant basemaps, extent capture, and PrintLayout exports."""

    def __init__(
        self,
        dock: "EnvDataInterpolatorDock",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.dock = dock
        self.extent_map_tool: Optional[QgsMapToolExtent] = None
        self._previous_map_tool: object = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget(scroll)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        bm_group = QGroupBox("Policy-Compliant High-DPI Basemap Manager", content)
        bm_form = QFormLayout(bm_group)
        bm_form.setSpacing(7)

        self.basemap_combo = QComboBox(bm_group)
        self.basemap_combo.addItems(list(BASEMAP_PRESETS))
        self.basemap_combo.setCurrentText(_DEFAULT_BASEMAP)

        self.auto_add_basemap_check = QCheckBox(
            "Automatically add/activate basemap when building layers or exporting maps",
            bm_group,
        )
        is_interactive_desktop = (
            os.environ.get("QT_QPA_PLATFORM", "").strip().lower() != "offscreen"
            and self._live_map_canvas() is not None
        )
        self.auto_add_basemap_check.setChecked(is_interactive_desktop)

        self.add_basemap_button = QPushButton("Add / Activate Basemap", bm_group)
        self.add_basemap_button.clicked.connect(
            lambda _checked=False: self.add_or_activate_basemap()
        )

        self.basemap_attribution_label = QLabel(
            _safe_basemap_attribution(_DEFAULT_BASEMAP), bm_group
        )
        self.basemap_attribution_label.setWordWrap(True)

        bm_form.addRow("Basemap Preset:", self.basemap_combo)
        bm_form.addRow("", self.auto_add_basemap_check)
        bm_form.addRow("", self.add_basemap_button)
        bm_form.addRow("Attribution:", self.basemap_attribution_label)
        layout.addWidget(bm_group)

        crs_group = QGroupBox("Metric Projection && Project CRS Behavior", content)
        crs_form = QFormLayout(crs_group)
        self.detected_crs_label = QLabel("Auto local Transverse Mercator", crs_group)
        self.detected_crs_label.setWordWrap(True)
        self.auto_project_check = QCheckBox(
            "Use ellipsoidal WGS84 + auto metric projection for distance && surface cells",
            crs_group,
        )
        self.auto_project_check.setChecked(True)
        self.set_project_crs_check = QCheckBox(
            "Automatically set QGIS Project && Canvas CRS to detected regional metric zone",
            crs_group,
        )
        self.set_project_crs_check.setChecked(True)
        crs_form.addRow("Detected CRS:", self.detected_crs_label)
        crs_form.addRow("", self.auto_project_check)
        crs_form.addRow("", self.set_project_crs_check)
        layout.addWidget(crs_group)

        page_group = QGroupBox("Publication Print Layout && Extent Framing", content)
        p_form = QFormLayout(page_group)
        p_form.setSpacing(7)

        self.map_title_edit = QLineEdit(PLUGIN_DISPLAY_NAME, page_group)
        self.map_subtitle_edit = QLineEdit(
            "Scientifically refined mobile sensor trajectory & street-level exposure analytics",
            page_group,
        )

        self.page_size_combo = QComboBox(page_group)
        self.page_size_combo.addItems(["A4", "A3"])

        self.orientation_combo = QComboBox(page_group)
        self.orientation_combo.addItem("Landscape", "landscape")
        self.orientation_combo.addItem("Portrait", "portrait")

        self.export_dpi_spin = QSpinBox(page_group)
        self.export_dpi_spin.setRange(72, 600)
        self.export_dpi_spin.setSingleStep(50)
        self.export_dpi_spin.setSuffix(" DPI")
        self.export_dpi_spin.setValue(300)

        self.include_sparkline_check = QCheckBox(
            "Embed temporal pollutant sparkline inside print layout card", page_group
        )
        self.include_sparkline_check.setChecked(True)

        self.selected_extent_label = QLabel("Auto-fit trajectory extent (with margin)", page_group)
        self.selected_extent_label.setWordWrap(True)

        ext_btns = QHBoxLayout()
        self.select_extent_button = QPushButton("Draw Export Rectangle", page_group)
        self.use_current_view_button = QPushButton("Use Current View", page_group)
        self.clear_extent_button = QPushButton("Clear Custom Extent", page_group)
        self.select_extent_button.clicked.connect(
            lambda _checked=False: self.start_extent_selection()
        )
        self.use_current_view_button.clicked.connect(
            lambda _checked=False: self.use_current_canvas_extent()
        )
        self.clear_extent_button.clicked.connect(
            lambda _checked=False: self.clear_export_extent()
        )
        ext_btns.addWidget(self.select_extent_button)
        ext_btns.addWidget(self.use_current_view_button)
        ext_btns.addWidget(self.clear_extent_button)

        p_form.addRow("Map Title:", self.map_title_edit)
        p_form.addRow("Map Subtitle:", self.map_subtitle_edit)
        p_form.addRow("Page Size:", self.page_size_combo)
        p_form.addRow("Orientation:", self.orientation_combo)
        p_form.addRow("Export Resolution:", self.export_dpi_spin)
        p_form.addRow("", self.include_sparkline_check)
        p_form.addRow("Export Extent:", self.selected_extent_label)
        p_form.addRow("", ext_btns)
        layout.addWidget(page_group)

        exp_group = QGroupBox("Vector && High-Resolution Map Exports", content)
        exp_layout = QVBoxLayout(exp_group)

        m_row1 = QHBoxLayout()
        self.export_map_png_button = QPushButton("Export Current Map PNG", exp_group)
        self.export_map_pdf_button = QPushButton("Export Current Map PDF", exp_group)
        self.export_map_svg_button = QPushButton("Export Current Map SVG", exp_group)
        self.export_map_png_button.clicked.connect(self.export_map_png)
        self.export_map_pdf_button.clicked.connect(self.export_map_pdf)
        self.export_map_svg_button.clicked.connect(self.export_map_svg)
        m_row1.addWidget(self.export_map_png_button)
        m_row1.addWidget(self.export_map_pdf_button)
        m_row1.addWidget(self.export_map_svg_button)
        exp_layout.addLayout(m_row1)

        m_row2 = QHBoxLayout()
        self.export_all_maps_button = QPushButton("Export All Field Maps ZIP", exp_group)
        self.export_all_maps_button.clicked.connect(self.export_all_maps_zip)
        m_row2.addWidget(self.export_all_maps_button)
        exp_layout.addLayout(m_row2)

        self.map_export_progress_bar = BrandedProgressBar(self.dock.plugin_dir, exp_group)
        self.map_log_text = QPlainTextEdit(exp_group)
        self.map_log_text.setReadOnly(True)
        self.map_log_text.setMinimumHeight(100)
        exp_layout.addWidget(self.map_export_progress_bar)
        exp_layout.addWidget(self.map_log_text)
        layout.addWidget(exp_group, 1)

        scroll.setWidget(content)
        outer.addWidget(scroll)

        self.basemap_combo.currentTextChanged.connect(self._on_basemap_combo_changed)

    def _on_basemap_combo_changed(self, text: str) -> None:
        self.basemap_attribution_label.setText(_safe_basemap_attribution(text))
        if not self.dock._restoring_settings:
            self.dock._save_settings()

    def update_detected_crs_display(self, label_text: str) -> None:
        """Update human-readable metric CRS indicator."""
        self.detected_crs_label.setText(label_text)

    def selected_orientation(self) -> str:
        """Return canonical page orientation ('landscape' or 'portrait')."""
        data = self.orientation_combo.currentData()
        return str(data) if isinstance(data, str) and data else "landscape"

    def set_orientation(self, orientation: str) -> None:
        """Select page orientation by canonical token or label."""
        norm = str(orientation or "landscape").strip().lower()
        idx = self.orientation_combo.findData(norm)
        if idx >= 0:
            self.orientation_combo.setCurrentIndex(idx)

    def _live_map_canvas(self) -> Optional[QgsMapCanvas]:
        """Return live QgsMapCanvas from iface if present and not C++-deleted."""
        canvas_fn = getattr(self.dock.iface, "mapCanvas", None)
        if not callable(canvas_fn):
            return None
        cand = canvas_fn()
        if isinstance(cand, QgsMapCanvas) and not sip.isdeleted(cand):
            return cand
        return None

    def apply_detected_crs(self) -> bool:
        """Apply detected regional metric CRS (e.g. EPSG:32632 for Turin) to Project and Canvas."""
        if not self.set_project_crs_check.isChecked():
            return False
        crs = self.dock.detected_crs
        if crs is None or not crs.isValid():
            return False
        project = QgsProject.instance()
        if not is_project_alive(project):
            return False
        if project.crs() != crs:
            project.setCrs(crs)
        canvas_fn = getattr(self.dock.iface, "mapCanvas", None)
        cand = canvas_fn() if callable(canvas_fn) else None
        if cand is not None and not (isinstance(cand, QWidget) and sip.isdeleted(cand)):
            if callable(getattr(cand, "setDestinationCrs", None)):
                cand.setDestinationCrs(crs)
            if callable(getattr(cand, "refresh", None)):
                cand.refresh()
        return True

    def add_or_activate_basemap(self) -> Optional[QgsRasterLayer]:
        """Explicitly add or activate selected policy-compliant basemap in QgsProject."""
        project = QgsProject.instance()
        if not is_project_alive(project):
            return None
        preset = _resolve_safe_basemap(self.basemap_combo.currentText())
        layer = add_or_activate_basemap(project, preset)
        attr = _safe_basemap_attribution(preset)
        self.basemap_attribution_label.setText(attr)
        self.map_log_text.appendPlainText(f"Activated basemap preset: {preset}")
        return layer

    def start_extent_selection(self) -> bool:
        """Activate interactive QgsMapToolExtent on iface.mapCanvas() when available."""
        canvas = self._live_map_canvas()
        if canvas is None:
            self.dock._notify_warning("Interactive map canvas is unavailable in this environment.")
            return False
        self.unset_extent_tool()
        self._previous_map_tool = canvas.mapTool()
        tool = QgsMapToolExtent(canvas)
        tool.extentChanged.connect(self._on_extent_drawn)
        self.extent_map_tool = tool
        canvas.setMapTool(tool)
        self.map_log_text.appendPlainText("Drag a rectangle on the QGIS canvas to set export extent.")
        return True

    def _on_extent_drawn(self, rect: QgsRectangle) -> None:
        if rect is not None and not rect.isNull() and not rect.isEmpty():
            self.dock.export_extent = QgsRectangle(rect)
            self.selected_extent_label.setText(
                f"Custom extent: [{rect.xMinimum():.5f}, {rect.yMinimum():.5f}] -> "
                f"[{rect.xMaximum():.5f}, {rect.yMaximum():.5f}]"
            )
            self.map_log_text.appendPlainText("Captured custom map export rectangle.")
        self.unset_extent_tool()

    def capture_extent_from_tool(self) -> None:
        """Capture current extent from active QgsMapToolExtent if one is active."""
        if self.extent_map_tool is not None and not sip.isdeleted(self.extent_map_tool):
            rect = self.extent_map_tool.extent()
            self._on_extent_drawn(rect)

    def unset_extent_tool(self) -> None:
        """Safely unset and clean up any active QgsMapToolExtent on iface.mapCanvas()."""
        tool = self.extent_map_tool
        self.extent_map_tool = None
        if tool is None:
            self._previous_map_tool = None
            return

        if not sip.isdeleted(tool):
            try:
                tool.extentChanged.disconnect(self._on_extent_drawn)
            except (RuntimeError, TypeError) as exc:
                QgsMessageLog.logMessage(
                    f"Extent tool disconnect note: {exc}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )

            canvas = self._live_map_canvas()
            if canvas is not None:
                try:
                    if canvas.mapTool() is tool:
                        canvas.unsetMapTool(tool)
                        prev = self._previous_map_tool
                        if prev is not None and not sip.isdeleted(prev):  # type: ignore[arg-type]
                            canvas.setMapTool(prev)  # type: ignore[arg-type]
                except RuntimeError as exc:
                    QgsMessageLog.logMessage(
                        f"Canvas unsetMapTool note: {exc}",
                        LOG_TAG,
                        Qgis.MessageLevel.Info,
                    )
            tool.deleteLater()
        self._previous_map_tool = None

    def use_current_canvas_extent(self) -> Optional[QgsRectangle]:
        """Set export_extent from the current iface.mapCanvas() viewport."""
        canvas = self._live_map_canvas()
        if canvas is None:
            self.dock._notify_warning("Map canvas is unavailable; using automatic trajectory bounds.")
            return None
        ext = canvas.extent()
        if ext.isNull() or ext.isEmpty():
            return None
        self.dock.export_extent = QgsRectangle(ext)
        self.selected_extent_label.setText(
            f"Canvas view: [{ext.xMinimum():.5f}, {ext.yMinimum():.5f}] -> "
            f"[{ext.xMaximum():.5f}, {ext.yMaximum():.5f}]"
        )
        return self.dock.export_extent

    def clear_export_extent(self) -> None:
        """Reset export_extent back to automatic trajectory-fitting bounds."""
        self.unset_extent_tool()
        self.dock.export_extent = None
        self.selected_extent_label.setText("Auto-fit trajectory extent (with margin)")

    def _ensure_map_export_ready(self) -> bool:
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting publication maps.")
            return False
        bundle = self.dock.layer_bundle
        if bundle is None or not bundle.all_layers() or self.dock.merged_layer is None:
            bundle = self.dock.layers_panel.build_layers_bundle()
        if bundle is None:
            return False
        if self.auto_add_basemap_check.isChecked():
            self.add_or_activate_basemap()
        return True

    def _export_single_map(
        self,
        fmt: str,
        path: Optional[str | Path] = None,
    ) -> Optional[Path]:
        explicit = path is not None and not isinstance(path, bool)
        if explicit:
            out_path = guard_gui_export_path(
                self.dock,
                Path(path),  # type: ignore[arg-type]
                f"Map ({fmt.upper()})",
                explicit=True,
            )
        else:
            out_path = None
        if not self._ensure_map_export_ready():
            return None
        if self.dock.merge_result is None or self.dock.layer_bundle is None:
            return None

        field_name = self.dock.layers_panel.symbology_combo.currentText().strip()
        if not explicit:
            map_tag = f"{field_name}_map" if field_name else "publication_map"
            default_p = self.dock.suggested_export_path(map_tag, fmt)
            selected, _ = QFileDialog.getSaveFileName(
                self,
                f"Export Publication Map ({fmt.upper()})",
                default_p,
                f"{fmt.upper()} files (*.{fmt})",
            )
            if not selected:
                return None
            out_path = guard_gui_export_path(
                self.dock, Path(selected), f"Map ({fmt.upper()})", explicit=False
            )
            if out_path is not None:
                self.dock.remember_export_path(out_path)
        if out_path is None:
            return None

        out_path.parent.mkdir(parents=True, exist_ok=True)
        self.map_export_progress_bar.setValue(25)

        project = QgsProject.instance()
        preset = _resolve_safe_basemap(self.basemap_combo.currentText())
        attr = BasemapManager.get_active_basemap_attribution(project) or _safe_basemap_attribution(
            preset
        )

        with tempfile.TemporaryDirectory(dir=str(out_path.parent)) as tmp_dir:
            spark_path: Optional[Path] = None
            if self.include_sparkline_check.isChecked():
                from ...cartography.symbology import pick_default_target_field

                spark_field = (
                    field_name
                    if field_name
                    else pick_default_target_field(self.dock.merge_result, "")
                )
                svg_str = ChartEngine.render_print_sparkline_svg_string(
                    result=self.dock.merge_result,
                    field_name=spark_field,
                )
                spark_path = Path(tmp_dir) / "sparkline.svg"
                spark_path.write_text(svg_str, encoding="utf-8")

            written = PrintLayoutComposer.export_publication_map(
                project=project,
                bundle=self.dock.layer_bundle,
                result=self.dock.merge_result,
                output_path=out_path,
                fmt=fmt,
                field_name=field_name,
                title=self.map_title_edit.text().strip(),
                subtitle=self.map_subtitle_edit.text().strip(),
                extent=self.dock.export_extent,
                page_size=self.page_size_combo.currentText().strip() or "A4",
                orientation=self.selected_orientation(),
                dpi=int(self.export_dpi_spin.value()),
                cv_report=self.dock.cv_report,
                attribution=attr,
                sparkline_svg_path=spark_path,
            )

        self.map_export_progress_bar.setValue(100)
        self.map_log_text.appendPlainText(f"Exported {fmt.upper()} map: {written}")
        return written

    def export_map_png(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export publication print layout as high-DPI PNG."""
        return self._export_single_map("png", path)

    def export_map_pdf(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export publication print layout as vector PDF."""
        return self._export_single_map("pdf", path)

    def export_map_svg(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export publication print layout as vector SVG."""
        return self._export_single_map("svg", path)

    def export_all_maps_zip_to_path(self, zip_path: str | Path) -> int:
        """Export publication & diagnostic maps into zip_path; returns int >= 0."""
        checked = guard_gui_export_path(self.dock, Path(zip_path), "Maps ZIP", explicit=True)
        if checked is None or not self._ensure_map_export_ready():
            return 0
        if self.dock.merge_result is None or self.dock.layer_bundle is None:
            return 0
        project = QgsProject.instance()
        preset = _resolve_safe_basemap(self.basemap_combo.currentText())
        attr = BasemapManager.get_active_basemap_attribution(project) or _safe_basemap_attribution(
            preset
        )
        self.map_export_progress_bar.setValue(20)
        count = int(
            export_all_field_maps_zip(
                project=project,
                bundle=self.dock.layer_bundle,
                result=self.dock.merge_result,
                zip_path=checked,
                fmt="png",
                ramp_name=self.dock.layers_panel.color_ramp_combo.currentText().strip()
                or "Viridis",
                classification=self.dock.layers_panel.classification_combo.currentText().strip()
                or "Quantile",
                classes=int(self.dock.layers_panel.class_count_spin.value()),
                use_who_bands=bool(self.dock.layers_panel.who_bands_check.isChecked()),
                title=self.map_title_edit.text().strip(),
                subtitle=self.map_subtitle_edit.text().strip(),
                extent=self.dock.export_extent,
                page_size=self.page_size_combo.currentText().strip() or "A4",
                orientation=self.selected_orientation(),
                dpi=int(self.export_dpi_spin.value()),
                cv_report=self.dock.cv_report,
                attribution=attr,
                include_sparkline=bool(self.include_sparkline_check.isChecked()),
            )
        )
        self.map_export_progress_bar.setValue(100)
        self.map_log_text.appendPlainText(
            f"Exported {count} publication & diagnostic maps into {checked.name}."
        )
        return count

    def export_all_maps_zip(self, zip_path: Optional[str | Path] = None) -> int:
        """Prompt for or write ZIP archive containing publication & diagnostic maps."""
        explicit = zip_path is not None and not isinstance(zip_path, bool)
        if explicit:
            checked = guard_gui_export_path(
                self.dock, Path(zip_path), "Maps ZIP", explicit=True  # type: ignore[arg-type]
            )
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting all field maps.")
            return 0
        if not explicit:
            default_p = self.dock.suggested_export_path("all_maps_suite", "zip")
            selected, _ = QFileDialog.getSaveFileName(
                self, "Export All Pollutant & Diagnostic Maps ZIP", default_p, "ZIP archive (*.zip)"
            )
            if not selected:
                return 0
            checked = guard_gui_export_path(
                self.dock, Path(selected), "Maps ZIP", explicit=False
            )
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return 0
        return self.export_all_maps_zip_to_path(checked)

    def restore_settings(self, s: object, p: str) -> None:
        """Restore MapTab basemap, CRS, title/subtitle, and page layout settings safely."""
        raw_bm = safe_qsettings_str(
            s.value(f"{p}/basemap_name", _DEFAULT_BASEMAP),  # type: ignore[attr-defined]
            _DEFAULT_BASEMAP,
        )
        self.basemap_combo.setCurrentText(_resolve_safe_basemap(raw_bm))
        self.auto_add_basemap_check.setChecked(
            safe_qsettings_bool(s.value(f"{p}/auto_add_basemap", False), False)  # type: ignore[attr-defined]
        )
        self.auto_project_check.setChecked(
            safe_qsettings_bool(s.value(f"{p}/auto_project_layers", True), True)  # type: ignore[attr-defined]
        )
        self.set_project_crs_check.setChecked(
            safe_qsettings_bool(s.value(f"{p}/set_project_crs", True), True)  # type: ignore[attr-defined]
        )
        stored_title = safe_qsettings_str(
            s.value(f"{p}/map_title", PLUGIN_DISPLAY_NAME),  # type: ignore[attr-defined]
            PLUGIN_DISPLAY_NAME,
        ).strip()
        if stored_title in {"", "Environmental Data Interpolator by BCH"}:
            stored_title = PLUGIN_DISPLAY_NAME
        self.map_title_edit.setText(stored_title)
        self.map_subtitle_edit.setText(
            safe_qsettings_str(
                s.value(  # type: ignore[attr-defined]
                    f"{p}/map_subtitle",
                    "Scientifically refined mobile sensor trajectory & street-level exposure analytics",
                ),
                "Scientifically refined mobile sensor trajectory & street-level exposure analytics",
            )
        )
        pg = safe_qsettings_str(s.value(f"{p}/page_size", "A4"), "A4")  # type: ignore[attr-defined]
        if pg in {"A4", "A3"}:
            self.page_size_combo.setCurrentText(pg)
        self.set_orientation(
            safe_qsettings_str(s.value(f"{p}/page_orientation", "landscape"), "landscape")  # type: ignore[attr-defined]
        )

    def save_settings(self, s: object, p: str) -> None:
        """Persist MapTab basemap, CRS, title/subtitle, and page layout settings."""
        sv = s.setValue  # type: ignore[attr-defined]
        sv(f"{p}/basemap_name", self.basemap_combo.currentText())
        sv(f"{p}/auto_add_basemap", self.auto_add_basemap_check.isChecked())
        sv(f"{p}/auto_project_layers", self.auto_project_check.isChecked())
        sv(f"{p}/set_project_crs", self.set_project_crs_check.isChecked())
        sv(f"{p}/map_title", self.map_title_edit.text())
        sv(f"{p}/map_subtitle", self.map_subtitle_edit.text())
        sv(f"{p}/page_size", self.page_size_combo.currentText())
        sv(f"{p}/page_orientation", self.selected_orientation())

    def _on_set_project_crs_toggled(self, checked: bool) -> None:
        if checked and not self.dock._restoring_settings:
            self.apply_detected_crs()

    def connect_settings_signals(self, callback: object) -> None:
        """Connect MapTab controls to dock _save_settings slot."""
        self.auto_add_basemap_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.auto_project_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.set_project_crs_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.set_project_crs_check.toggled.connect(self._on_set_project_crs_toggled)
        self.map_title_edit.textChanged.connect(callback)  # type: ignore[arg-type]
        self.map_subtitle_edit.textChanged.connect(callback)  # type: ignore[arg-type]
        self.page_size_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
        self.orientation_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
