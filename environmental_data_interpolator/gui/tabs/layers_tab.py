# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tab 2 ('QGIS'): 6-layer publication LayerBundle builder, GeoPackage persistence & symbology."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
)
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
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ...cartography.compat import is_layer_alive, is_project_alive
from ...cartography.layers import LayerBundle, build_trajectory_layers
from ...cartography.symbology import (
    SUPPORTED_CLASSIFICATIONS,
    SUPPORTED_COLOR_RAMPS,
    apply_publication_symbology,
)
from ...core.tasks import (
    guard_gui_export_path,
    safe_qsettings_bool,
    safe_qsettings_int,
    safe_qsettings_str,
)
from ..widgets.branding import resolve_panel_theme

if TYPE_CHECKING:
    from ..dock_widget import EnvDataInterpolatorDock

SURFACE_MODE_ITEMS: tuple[tuple[str, str], ...] = (
    ("Stationary Dwell Hubs & Street Corridors", "dwell_hubs"),
    ("Spatial Hex Grid", "hex_grid"),
    ("None (No Exposure Surface)", "none"),
)

_CATEGORICAL_SYMBOLOGY_FIELDS: tuple[str, ...] = (
    "confidence_score",
    "regime",
    "location_method",
    "movement_mode",
)


def _pick_preferred_pollutant_field(numeric_fields: Sequence[str]) -> str:
    for kw in ("pm 2.5", "pm2.5", "pm2,5", "no2", "pm 10", "pm10", "voc", "pm 1"):
        for col in numeric_fields:
            low = col.lower()
            if "aqi" not in low and kw in low:
                return col
    if numeric_fields:
        return numeric_fields[0]
    return "confidence_score"


class _StatusLogBrowser(QTextBrowser):
    """Theme-adaptive HTML status log browser preserving QPlainTextEdit.appendPlainText API."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self._entries: list[str] = []
        self._card_state: Optional[dict[str, object]] = None

    def set_card_state(self, state: dict[str, object]) -> None:
        self._card_state = dict(state)
        self.render_html()

    def appendPlainText(self, text: str) -> None:  # noqa: N802
        msg = str(text or "").strip()
        if msg:
            self._entries.append(msg)
            self._entries = self._entries[-6:]
        self.render_html()

    def clear(self) -> None:
        self._entries.clear()
        self._card_state = None
        super().clear()

    def render_html(self) -> None:
        if self._card_state is None and not self._entries:
            super().clear()
            return
        t = resolve_panel_theme(self, use_base_role=True)
        bdr = t["tbl_border"]
        font_stack = "'Segoe UI', Inter, Calibri, 'DejaVu Sans', sans-serif"
        parts: list[str] = [
            f"<div style=\"font-family:{font_stack}; font-size:7.8pt; "
            f"line-height:1.32; color:{t['text']};\">"
        ]
        if self._card_state is not None:
            st = self._card_state
            grp = html.escape(str(st.get("group_name", "Environmental Trajectory")))
            fld = html.escape(str(st.get("field", "")))
            ramp = html.escape(str(st.get("ramp", "Viridis")))
            crs_txt = html.escape(str(st.get("crs", "Auto Metric")))
            vis_list = [html.escape(str(x)) for x in st.get("visible_layers", [])]  # type: ignore[union-attr]
            hid_list = [html.escape(str(x)) for x in st.get("hidden_layers", [])]  # type: ignore[union-attr]
            stays = st.get("stay_schedule", [])
            parts.append(
                f"<div style='background-color:{t['banner_bg']}; color:{t['banner_fg']}; "
                "padding:4px 7px; border-radius:4px; margin-bottom:4px;'>"
                f"<b>&#10003; {grp}</b> &middot; "
                f"<span style='color:{t['banner_sub']};'>CRS: <b>{crs_txt}</b></span></div>"
                f"<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>"
                f"<tr><td style='padding:2px 5px; border:1px solid {bdr}; width:30%;'><b>Points &amp; Lines</b></td>"
                f"<td style='padding:2px 5px; border:1px solid {bdr};'><b>{fld}</b> "
                f"<span style='color:{t['muted']};'>({ramp}; &#10148; Travel Dir.)</span></td></tr>"
                f"<tr style='background-color:{t['tbl_alt_bg']};'>"
                f"<td style='padding:2px 5px; border:1px solid {bdr};'><b>Visible ({len(vis_list)})</b></td>"
                f"<td style='padding:2px 5px; border:1px solid {bdr};'>"
                f"{', '.join(vis_list) if vis_list else 'None'}</td></tr>"
            )
            if hid_list:
                parts.append(
                    f"<tr><td style='padding:2px 5px; border:1px solid {bdr};'>"
                    f"<span style='color:{t['muted']};'>Optional Off</span></td>"
                    f"<td style='padding:2px 5px; border:1px solid {bdr}; color:{t['muted']};'>"
                    f"{', '.join(hid_list)}</td></tr>"
                )
            if isinstance(stays, list) and stays:
                stay_html = "<br/>".join(
                    f"<b>{html.escape(str(it.get('code', '')))}:</b> "
                    f"{html.escape(str(it.get('detail', '')))}"
                    for it in stays
                    if isinstance(it, dict) and it.get("code")
                )
                if stay_html:
                    parts.append(
                        f"<tr style='background-color:{t['tbl_alt_bg']};'>"
                        f"<td style='padding:2px 5px; border:1px solid {bdr}; vertical-align:top;'>"
                        f"<b>Stay-Hubs</b></td>"
                        f"<td style='padding:2px 5px; border:1px solid {bdr}; font-size:7.4pt;'>"
                        f"{stay_html}</td></tr>"
                    )
            parts.append("</table>")
        if self._entries:
            recent = "<br/>".join(f"&bull; {html.escape(e)}" for e in reversed(self._entries[-3:]))
            parts.append(
                f"<div style='margin-top:4px; color:{t['muted']}; font-size:7.3pt;'>{recent}</div>"
            )
        parts.append(
            f"<div style='margin-top:4px; padding-top:3px; border-top:1px solid {bdr}; "
            f"color:{t['muted']}; font-size:7.2pt;'>"
            "<b>Cite:</b> DOI <code>10.5281/zenodo.25201600</code> &middot; "
            "ORCID <code>0009-0001-7334-3069</code></div></div>"
        )
        self.setHtml("".join(parts))


class LayersTab(QWidget):
    """Modular QGIS tab building the 6-layer hierarchy, GeoPackage styles, and color ramps."""

    def __init__(
        self,
        dock: "EnvDataInterpolatorDock",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.dock = dock
        self._user_selected_symbology_field: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        build_group = QGroupBox("QGIS Map Layers && GeoPackage Export", self)
        b_form = QFormLayout(build_group)
        b_form.setSpacing(7)

        self.surface_mode_combo = QComboBox(build_group)
        for label, code in SURFACE_MODE_ITEMS:
            self.surface_mode_combo.addItem(label, code)

        self.cell_size_spin = QDoubleSpinBox(build_group)
        self.cell_size_spin.setRange(10.0, 500.0)
        self.cell_size_spin.setDecimals(1)
        self.cell_size_spin.setSingleStep(5.0)
        self.cell_size_spin.setSuffix(" m")
        self.cell_size_spin.setValue(40.0)

        self.show_anchors_check = QCheckBox(
            "Show Raw GPS points (unrefined)", build_group
        )
        self.show_anchors_check.setToolTip(
            "Toggle Raw GPS observations (useful for comparing raw building-drifted "
            "GPS dots against the scientifically refined trajectory)."
        )
        self.show_anchors_check.setChecked(False)
        self.show_anchors_check.toggled.connect(self._on_anchors_visibility_toggled)

        self.show_uncertainty_check = QCheckBox(
            "Show 95% uncertainty ellipses", build_group
        )
        self.show_uncertainty_check.setChecked(False)
        self.show_uncertainty_check.toggled.connect(self._on_uncertainty_visibility_toggled)

        # Hidden backward-compatible attribute: GeoPackage exports now ALWAYS save styles & embedded project
        self.gpkg_persist_check = QCheckBox(build_group)
        self.gpkg_persist_check.setChecked(True)
        self.gpkg_persist_check.setVisible(False)

        gpkg_row = QHBoxLayout()
        self.gpkg_path_edit = QLineEdit(build_group)
        self.gpkg_path_edit.setPlaceholderText("Optional output .gpkg path (embeds styles + QGIS project)...")
        self.gpkg_browse_button = QPushButton("Browse", build_group)
        self.gpkg_browse_button.clicked.connect(self.browse_gpkg_path)
        gpkg_row.addWidget(self.gpkg_path_edit, 1)
        gpkg_row.addWidget(self.gpkg_browse_button, 0)

        b_form.addRow("Exposure Surface:", self.surface_mode_combo)
        b_form.addRow("Grid / Hub Scale:", self.cell_size_spin)
        b_form.addRow("", self.show_anchors_check)
        b_form.addRow("", self.show_uncertainty_check)
        b_form.addRow("GeoPackage Path:", gpkg_row)

        self.build_layers_button = QPushButton("Add Trajectory Layers to Map", build_group)
        self.build_layers_button.setToolTip(
            "Adds the styled trajectory layer group (Sensor Measurements, Raw GPS, "
            "Directional Trajectory Segments, Exposure Surface, and optional Uncertainty Ellipses) "
            "to QGIS and sets the regional metric CRS immediately."
        )
        self.create_columns_button = QPushButton("2.5D Columns", build_group)
        self.create_columns_button.setVisible(False)
        self.add_points_button = QPushButton("Add Points Layer", build_group)
        self.add_points_button.setVisible(False)
        self.add_routes_button = QPushButton("Add Routes Layer", build_group)
        self.add_routes_button.setVisible(False)

        self.build_layers_button.clicked.connect(
            lambda _checked=False: self.build_layers_bundle()
        )
        self.create_columns_button.clicked.connect(
            lambda _checked=False: self.create_columns_layer()
        )
        self.add_points_button.clicked.connect(lambda _checked=False: self.add_points_layer())
        self.add_routes_button.clicked.connect(lambda _checked=False: self.add_routes_layer())
        b_form.addRow("Map Layers:", self.build_layers_button)

        self.export_gpkg_button = QPushButton("Save Project + Layers (.gpkg)", build_group)
        self.export_gpkg_button.setToolTip(
            "Saves all vector layers, default symbology, basemap, and an embedded openable "
            "QGIS Project directly inside a single .gpkg file (openable from QGIS Browser)."
        )
        self.export_gpkg_button.clicked.connect(self.export_gpkg)
        b_form.addRow("GeoPackage:", self.export_gpkg_button)

        layout.addWidget(build_group)

        sym_group = QGroupBox("Publication Symbology && Health Thresholds", self)
        s_form = QFormLayout(sym_group)
        s_form.setSpacing(7)

        self.symbology_combo = QComboBox(sym_group)
        self.symbology_combo.addItems(list(_CATEGORICAL_SYMBOLOGY_FIELDS))
        self.symbology_combo.activated.connect(self._on_user_symbology_selected)

        self.color_ramp_combo = QComboBox(sym_group)
        self.color_ramp_combo.addItems(list(SUPPORTED_COLOR_RAMPS))
        self.color_ramp_combo.setCurrentText("YlOrRd")

        self.classification_combo = QComboBox(sym_group)
        self.classification_combo.addItems(list(SUPPORTED_CLASSIFICATIONS))

        self.class_count_spin = QSpinBox(sym_group)
        self.class_count_spin.setRange(3, 10)
        self.class_count_spin.setValue(7)

        self.who_bands_check = QCheckBox(
            "Use WHO 2021 / EU AQI health bands", sym_group
        )
        self.who_bands_check.setChecked(True)

        self.apply_symbology_button = QPushButton("Apply Symbology", sym_group)
        self.apply_symbology_button.setEnabled(False)
        self.apply_symbology_button.clicked.connect(lambda _checked=False: self.apply_symbology())

        s_form.addRow("Target Attribute:", self.symbology_combo)
        s_form.addRow("Color Ramp:", self.color_ramp_combo)
        s_form.addRow("Classification:", self.classification_combo)
        s_form.addRow("Class Count:", self.class_count_spin)
        s_form.addRow("", self.who_bands_check)
        s_form.addRow("", self.apply_symbology_button)
        layout.addWidget(sym_group)

        log_group = QGroupBox("Cartography && Layer Status", self)
        log_layout = QVBoxLayout(log_group)
        self.layers_log_text = _StatusLogBrowser(log_group)
        self.layers_log_text.setMinimumHeight(110)
        self.layers_log_text.setPlaceholderText(
            "Click 'Add Trajectory Layers to Map' after running Merge to view active map layers, "
            "CRS, and pollutant color styling here."
        )
        log_layout.addWidget(self.layers_log_text)
        layout.addWidget(log_group, 1)

    def _on_user_symbology_selected(self, _idx: int = 0) -> None:
        self._user_selected_symbology_field = True
        self._sync_pollutant_to_charts_tab(self.symbology_combo.currentText().strip())

    def _sync_pollutant_to_charts_tab(self, field_name: str) -> None:
        cp = getattr(self.dock, "charts_panel", None)
        if cp is not None and field_name and field_name not in _CATEGORICAL_SYMBOLOGY_FIELDS:
            cp.sync_pollutant_field(field_name)

    def changeEvent(self, event: Optional[QEvent]) -> None:  # noqa: N802
        """Re-render status card when QGIS UI palette changes."""
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.layers_log_text.render_html()

    def selected_surface_mode(self) -> str:
        """Return canonical surface mode token."""
        data = self.surface_mode_combo.currentData()
        return str(data) if isinstance(data, str) and data else "dwell_hubs"

    def set_surface_mode(self, mode: str) -> None:
        """Select surface mode by canonical token or label."""
        norm = str(mode or "dwell_hubs").strip()
        if norm.lower() in {
            "columns_25d",
            "column_25d",
            "extruded_25d",
            "2.5d",
            "25d",
            "corridor_ribbon",
            "corridor",
            "ribbon",
            "street_corridor",
        }:
            norm = "dwell_hubs"
        idx = self.surface_mode_combo.findData(norm)
        if idx >= 0:
            self.surface_mode_combo.setCurrentIndex(idx)
            return
        t_idx = self.surface_mode_combo.findText(norm)
        if t_idx >= 0:
            self.surface_mode_combo.setCurrentIndex(t_idx)

    def populate_symbology_fields(self, numeric_fields: Sequence[str]) -> None:
        """Populate symbology_combo with environmental pollutants first, auto-selecting primary pollutant."""
        prev = self.symbology_combo.currentText().strip()
        self.symbology_combo.blockSignals(True)
        self.symbology_combo.clear()
        items: list[str] = []
        for nf in numeric_fields:
            if nf and nf not in items:
                items.append(nf)
        for cat in _CATEGORICAL_SYMBOLOGY_FIELDS:
            if cat not in items:
                items.append(cat)
        self.symbology_combo.addItems(items)
        preferred = _pick_preferred_pollutant_field(numeric_fields)
        if self._user_selected_symbology_field and prev and prev in items:
            self.symbology_combo.setCurrentText(prev)
        elif preferred in items:
            self.symbology_combo.setCurrentText(preferred)
        self.symbology_combo.blockSignals(False)

    def browse_gpkg_path(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Prompt for or assign output GeoPackage file path."""
        if path is None or isinstance(path, bool):
            default_p = self.dock.suggested_export_path("project", "gpkg")
            selected, _ = QFileDialog.getSaveFileName(
                self, "Save Trajectory & QGIS Project GeoPackage", default_p, "GeoPackage (*.gpkg)"
            )
            if not selected:
                return None
            out = Path(selected)
            self.dock.remember_export_path(out)
        else:
            out = Path(path)
        self.gpkg_path_edit.setText(str(out))
        return out

    def _zoom_canvas_to_layer(self, layer: Optional[QgsVectorLayer]) -> None:
        """Zoom iface.mapCanvas() safely using the active project/detected metric CRS."""
        project = QgsProject.instance()
        if not is_layer_alive(layer, project) or not isinstance(layer, QgsVectorLayer):
            return
        canvas_fn = getattr(self.dock.iface, "mapCanvas", None)
        canvas = canvas_fn() if callable(canvas_fn) else None
        if canvas is None or not callable(getattr(canvas, "setExtent", None)):
            return
        ext = layer.extent()
        if ext.isNull() or ext.isEmpty():
            return
        padded = QgsRectangle(ext)
        padded.scale(1.26)

        target_crs = project.crs()
        if not target_crs.isValid():
            dest_crs_fn = getattr(canvas, "mapSettings", None)
            if callable(dest_crs_fn):
                ms = dest_crs_fn()
                if ms is not None:
                    target_crs = ms.destinationCrs()
        if callable(getattr(canvas, "setDestinationCrs", None)) and target_crs.isValid():
            canvas.setDestinationCrs(target_crs)
        if target_crs.isValid() and layer.crs().isValid() and target_crs != layer.crs():
            xform = QgsCoordinateTransform(layer.crs(), target_crs, project)
            padded = xform.transformBoundingBox(padded)
        canvas.setExtent(padded)
        if callable(getattr(canvas, "refresh", None)):
            canvas.refresh()

    def _refresh_status_card(
        self,
        bundle: Optional[LayerBundle],
        target_field: str = "",
    ) -> None:
        project = QgsProject.instance()
        if bundle is None or not is_project_alive(project):
            return
        root = project.layerTreeRoot()
        vis_layers: list[str] = []
        hid_layers: list[str] = []
        for lyr in bundle.all_layers():
            if not is_layer_alive(lyr, project):
                continue
            node = root.findLayer(lyr.id())
            if node is not None and not node.isVisible():
                hid_layers.append(lyr.name())
            else:
                vis_layers.append(lyr.name())
        crs_auth = project.crs().authid() if project.crs().isValid() else "Auto Metric"
        eff_field = (
            target_field
            or self.symbology_combo.currentText().strip()
            or "confidence_score"
        )
        ramp_txt = self.color_ramp_combo.currentText().strip() or "Viridis"
        cls_txt = self.classification_combo.currentText().strip() or "Quantile"
        if self.who_bands_check.isChecked():
            ramp_label = f"{ramp_txt} · WHO/EU Bands"
        else:
            ramp_label = f"{ramp_txt} · {cls_txt}"
        stay_sched: list[object] = []
        if is_layer_alive(bundle.points_layer, project):
            raw_sched = str(
                bundle.points_layer.customProperty("edi/stationary_hub_schedule", "") or ""  # type: ignore[union-attr]
            ).strip()
            if raw_sched:
                try:
                    parsed_s = json.loads(raw_sched)
                except (ValueError, TypeError):
                    parsed_s = None
                if isinstance(parsed_s, list):
                    stay_sched = parsed_s
        self.layers_log_text.set_card_state(
            {
                "group_name": bundle.group_name,
                "crs": crs_auth,
                "field": eff_field,
                "ramp": ramp_label,
                "visible_layers": vis_layers,
                "hidden_layers": hid_layers,
                "stay_schedule": stay_sched,
            }
        )

    def _on_anchors_visibility_toggled(self, checked: bool) -> None:
        """Toggle live visibility of Raw GPS points in QgsProject."""
        project = QgsProject.instance()
        bundle = self.dock.layer_bundle
        if (
            not is_project_alive(project)
            or bundle is None
            or not is_layer_alive(bundle.anchors_layer, project)
        ):
            return
        node = project.layerTreeRoot().findLayer(bundle.anchors_layer.id())
        if node is not None:
            node.setItemVisibilityChecked(bool(checked))
        self._refresh_status_card(bundle)
        canvas_fn = getattr(self.dock.iface, "mapCanvas", None)
        canvas = canvas_fn() if callable(canvas_fn) else None
        if canvas is not None and callable(getattr(canvas, "refresh", None)):
            canvas.refresh()

    def _on_uncertainty_visibility_toggled(self, checked: bool) -> None:
        """Toggle live visibility of 95% Positional Uncertainty Ellipses in QgsProject."""
        project = QgsProject.instance()
        bundle = self.dock.layer_bundle
        if (
            not is_project_alive(project)
            or bundle is None
            or not is_layer_alive(bundle.uncertainty_layer, project)
        ):
            return
        node = project.layerTreeRoot().findLayer(bundle.uncertainty_layer.id())
        if node is not None:
            node.setItemVisibilityChecked(bool(checked))
        self._refresh_status_card(bundle)
        canvas_fn = getattr(self.dock.iface, "mapCanvas", None)
        canvas = canvas_fn() if callable(canvas_fn) else None
        if canvas is not None and callable(getattr(canvas, "refresh", None)):
            canvas.refresh()

    def build_layers_bundle(
        self,
        gpkg_path: Optional[str | Path] = None,
        surface_mode: Optional[str] = None,
    ) -> Optional[LayerBundle]:
        """Build 6-layer publication bundle in QgsProject.instance() and apply active symbology."""
        explicit_gpkg = gpkg_path is not None and not isinstance(gpkg_path, bool)
        eff_gpkg: Optional[Path] = None
        if explicit_gpkg:
            eff_gpkg = guard_gui_export_path(
                self.dock, Path(gpkg_path), "GeoPackage", explicit=True  # type: ignore[arg-type]
            )
        elif self.gpkg_path_edit.text().strip():
            eff_gpkg = guard_gui_export_path(
                self.dock,
                Path(self.gpkg_path_edit.text().strip()),
                "GeoPackage",
                explicit=False,
            )
            if eff_gpkg is None:
                return None

        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before building QGIS trajectory layers.")
            return None
        project = QgsProject.instance()
        if not is_project_alive(project):
            self.dock._notify_error("QgsProject.instance() is unavailable.")
            return None

        epsg = self.dock.merge_result.diagnostics.detected_projected_epsg
        if epsg is not None and (
            self.dock.detected_crs is None or not self.dock.detected_crs.isValid()
        ):
            crs_cand = QgsCoordinateReferenceSystem.fromEpsgId(int(epsg))
            if crs_cand.isValid():
                self.dock.detected_crs = crs_cand
        self.dock.map_panel.apply_detected_crs()

        kml_txt = self.dock.input_panel.kml_path_edit.text().strip()
        pos_txt = self.dock.input_panel.positions_path_edit.text().strip()
        eff_kml = Path(kml_txt) if (kml_txt and Path(kml_txt).is_file()) else None
        eff_surface = (
            surface_mode
            if (isinstance(surface_mode, str) and surface_mode)
            else self.selected_surface_mode()
        )
        target_field = (
            self.symbology_combo.currentText().strip()
            or _pick_preferred_pollutant_field(self.dock.merge_result.numeric_fields)
        )
        if self._user_selected_symbology_field:
            self._sync_pollutant_to_charts_tab(target_field)

        # Ensure a basemap is present when saving an embedded GeoPackage project or when auto-basemap is checked
        if self.dock.map_panel.auto_add_basemap_check.isChecked() or eff_gpkg is not None:
            has_bm = any(
                str(lyr.customProperty("edi/basemap", "") or "") == "1"
                or lyr.type() != lyr.VectorLayer
                for lyr in project.mapLayers().values()
                if is_layer_alive(lyr, project)
            )
            if self.dock.map_panel.auto_add_basemap_check.isChecked() or not has_bm:
                self.dock.map_panel.add_or_activate_basemap()

        bundle = build_trajectory_layers(
            result=self.dock.merge_result,
            project=project,
            gpkg_path=eff_gpkg,
            kml_path=eff_kml,
            surface_mode=eff_surface,
            target_field=target_field,
            cell_size_m=float(self.cell_size_spin.value()),
            show_uncertainty=bool(self.show_uncertainty_check.isChecked()),
            show_anchors=bool(self.show_anchors_check.isChecked()),
        )
        if (
            pos_txt
            and bundle.kml_layer is not None
            and is_layer_alive(bundle.kml_layer, project)
        ):
            kml_node = project.layerTreeRoot().findLayer(bundle.kml_layer.id())
            if kml_node is not None:
                kml_node.setItemVisibilityChecked(False)

        self.dock.layer_bundle = bundle
        self.dock.merged_layer = bundle.points_layer
        self.dock.route_layer = bundle.routes_layer
        self.dock.columns_layer = bundle.surface_layer

        apply_publication_symbology(
            bundle=bundle,
            result=self.dock.merge_result,
            field_name=target_field,
            ramp_name=self.color_ramp_combo.currentText().strip() or "Viridis",
            classification=self.classification_combo.currentText().strip() or "Quantile",
            classes=int(self.class_count_spin.value()),
            use_who_bands=bool(self.who_bands_check.isChecked()),
        )

        self.dock.map_panel.apply_detected_crs()
        self.apply_symbology_button.setEnabled(self.dock.merged_layer is not None)
        self._zoom_canvas_to_layer(bundle.points_layer)

        if eff_gpkg is not None:
            from ...cartography.layers import embed_qgis_project_in_geopackage

            embed_qgis_project_in_geopackage(
                project=project,
                gpkg_path=eff_gpkg,
                project_title=f"{self.dock.active_dataset_stem()}_BCH_Refined_Project",
            )

        pts_ref = bundle.points_layer
        t_guard = QTimer(self)
        t_guard.setSingleShot(True)

        def _deferred_crs_and_zoom() -> None:
            if sip.isdeleted(self) or sip.isdeleted(self.dock):
                return
            if self.dock.map_panel.apply_detected_crs():
                self._zoom_canvas_to_layer(pts_ref)

        t_guard.timeout.connect(_deferred_crs_and_zoom)
        self.dock._owned_timers.append(t_guard)
        t_guard.start(0)

        live_names = [lyr.name() for lyr in bundle.all_layers()]
        self._refresh_status_card(bundle, target_field=target_field)
        self.layers_log_text.appendPlainText(
            f"Added {len(live_names)} layers styled by '{target_field}'."
        )
        return bundle

    def add_points_layer(self) -> Optional[QgsVectorLayer]:
        """Build/refresh trajectory layer bundle and return Sensor Measurements points layer."""
        bundle = self.build_layers_bundle()
        return bundle.points_layer if bundle is not None else None

    def add_routes_layer(self) -> Optional[QgsVectorLayer]:
        """Build/refresh trajectory layer bundle and return Directional Trajectory Segments layer."""
        bundle = self.build_layers_bundle()
        return bundle.routes_layer if bundle is not None else None

    def create_columns_layer(self) -> Optional[QgsVectorLayer]:
        """Headless backward-compatible API building extruded_25d surface without UI exposure."""
        bundle = self.build_layers_bundle(surface_mode="columns_25d")
        return bundle.surface_layer if bundle is not None else None

    def apply_symbology(self) -> bool:
        """Apply publication symbology safely to live LayerBundle (and sync dynamic layer title & GPKG project)."""
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before applying symbology.")
            return False
        project = QgsProject.instance()
        bundle = self.dock.layer_bundle
        if bundle is None or not bundle.all_layers() or self.dock.merged_layer is None:
            self.apply_symbology_button.setEnabled(False)
            self.dock._notify_warning(
                "No live trajectory layers found in QgsProject; rebuild layers first."
            )
            return False
        if not is_project_alive(project):
            return False

        target_field = self.symbology_combo.currentText().strip() or "confidence_score"
        self._sync_pollutant_to_charts_tab(target_field)
        ramp_name = self.color_ramp_combo.currentText().strip() or "Viridis"
        classification = self.classification_combo.currentText().strip() or "Quantile"
        classes = int(self.class_count_spin.value())
        who_bands = bool(self.who_bands_check.isChecked())

        apply_publication_symbology(
            bundle=bundle,
            result=self.dock.merge_result,
            field_name=target_field,
            ramp_name=ramp_name,
            classification=classification,
            classes=classes,
            use_who_bands=who_bands,
        )
        # If backed by a GeoPackage, update the embedded QGIS project inside .gpkg too
        pts_lyr = bundle.points_layer
        if is_layer_alive(pts_lyr, project) and pts_lyr.providerType() == "ogr":  # type: ignore[union-attr]
            from ...cartography.compat import extract_gpkg_path
            from ...cartography.layers import embed_qgis_project_in_geopackage

            gp = extract_gpkg_path(bundle.points_layer)  # type: ignore[arg-type]
            if gp is not None and gp.is_file():
                embed_qgis_project_in_geopackage(
                    project=project,
                    gpkg_path=gp,
                    project_title=f"{self.dock.active_dataset_stem()}_BCH_Refined_Project",
                )

        self._refresh_status_card(bundle, target_field=target_field)
        self.layers_log_text.appendPlainText(
            f"Updated style & layer title: '{bundle.points_layer.name() if bundle.points_layer else target_field}'."
        )
        return True

    def export_gpkg(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export multi-layer GeoPackage with embedded QGIS default styles and full QGIS project."""
        explicit = path is not None and not isinstance(path, bool)
        if explicit:
            checked = guard_gui_export_path(
                self.dock, Path(path), "GeoPackage", explicit=True  # type: ignore[arg-type]
            )
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting GeoPackage.")
            return None
        if not explicit:
            typed = self.gpkg_path_edit.text().strip()
            if typed:
                raw_out = Path(typed)
            else:
                default_p = self.dock.suggested_export_path("project", "gpkg")
                selected, _ = QFileDialog.getSaveFileName(
                    self,
                    "Save GeoPackage (Layers + Symbology + Embedded QGIS Project)",
                    default_p,
                    "GeoPackage (*.gpkg)",
                )
                if not selected:
                    return None
                raw_out = Path(selected)
            checked = guard_gui_export_path(self.dock, raw_out, "GeoPackage", explicit=False)
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return None

        bundle = self.build_layers_bundle(gpkg_path=checked)
        if bundle is None:
            return None
        self.layers_log_text.appendPlainText(
            f"Saved GeoPackage with embedded QGIS project: {checked.name}"
        )
        return checked

    def restore_settings(self, s: object, p: str) -> None:
        """Restore LayersTab symbology and surface mode preferences safely."""
        ramp = safe_qsettings_str(
            s.value(f"{p}/color_ramp", "YlOrRd"), "YlOrRd"  # type: ignore[attr-defined]
        )
        if ramp in SUPPORTED_COLOR_RAMPS:
            self.color_ramp_combo.setCurrentText(ramp)
        cls_m = safe_qsettings_str(
            s.value(f"{p}/classification_method", "Quantile"), "Quantile"  # type: ignore[attr-defined]
        )
        if cls_m in SUPPORTED_CLASSIFICATIONS:
            self.classification_combo.setCurrentText(cls_m)
        self.class_count_spin.setValue(
            safe_qsettings_int(
                s.value(f"{p}/class_count", 7), 7, min_val=3, max_val=10  # type: ignore[attr-defined]
            )
        )
        raw_surf = s.value(f"{p}/surface_mode_v12", "dwell_hubs")  # type: ignore[attr-defined]
        self.set_surface_mode(safe_qsettings_str(raw_surf, "dwell_hubs"))
        self.show_anchors_check.setChecked(
            safe_qsettings_bool(s.value(f"{p}/show_anchors", False), False)  # type: ignore[attr-defined]
        )
        self.show_uncertainty_check.setChecked(
            safe_qsettings_bool(s.value(f"{p}/show_uncertainty", False), False)  # type: ignore[attr-defined]
        )
        self.who_bands_check.setChecked(
            safe_qsettings_bool(s.value(f"{p}/use_who_bands", True), True)  # type: ignore[attr-defined]
        )

    def save_settings(self, s: object, p: str) -> None:
        """Persist LayersTab symbology and surface mode preferences."""
        sv = s.setValue  # type: ignore[attr-defined]
        sv(f"{p}/color_ramp", self.color_ramp_combo.currentText())
        sv(f"{p}/classification_method", self.classification_combo.currentText())
        sv(f"{p}/class_count", int(self.class_count_spin.value()))
        sv(f"{p}/surface_mode_v12", self.selected_surface_mode())
        sv(f"{p}/show_anchors", self.show_anchors_check.isChecked())
        sv(f"{p}/show_uncertainty", self.show_uncertainty_check.isChecked())
        sv(f"{p}/use_who_bands", self.who_bands_check.isChecked())

    def connect_settings_signals(self, callback: object) -> None:
        """Connect LayersTab controls to dock _save_settings slot."""
        self.color_ramp_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
        self.classification_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
        self.surface_mode_combo.currentIndexChanged.connect(callback)  # type: ignore[arg-type]
        self.class_count_spin.valueChanged.connect(callback)  # type: ignore[arg-type]
        self.show_anchors_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.show_uncertainty_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.who_bands_check.toggled.connect(callback)  # type: ignore[arg-type]
