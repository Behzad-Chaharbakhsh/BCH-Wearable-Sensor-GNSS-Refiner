# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tab 3 ('Charts'): 6 diagnostic chart kinds, 6 themes, dual-backend preview & HTML5 report."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

from qgis.PyQt.QtCore import QEvent
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...analytics.charts import CHART_THEMES, ChartEngine
from ...analytics.html_report import generate_html_report
from ...core.tasks import guard_gui_export_path, safe_qsettings_bool, safe_qsettings_str
from ..widgets.branding import make_width_clamped_scroll, resolve_panel_theme
from ..widgets.chart_canvas import ChartCanvasWidget

if TYPE_CHECKING:
    from ..dock_widget import EnvDataInterpolatorDock

CHART_KIND_ITEMS: tuple[tuple[str, str], ...] = (
    ("1. Pollutant Time Series & Stays", "timeseries"),
    ("2. Exposure by Regime (Stay vs. Street)", "regime_distribution"),
    ("3. Multi-Pollutant Overview", "multi_pollutant"),
    ("4. Movement Speed & GPS Outliers", "kinematics"),
    ("5. GPS Uncertainty & Signal Gaps", "uncertainty_gaps"),
    ("6. Cross-Validation Accuracy Benchmark", "cv_benchmark"),
)

_SINGLE_POLLUTANT_KINDS: frozenset[str] = frozenset({"timeseries", "regime_distribution"})

_CHART_HINTS: dict[str, str] = {
    "timeseries": (
        "Shows your selected pollutant over time, highlighting stationary stays and GPS dropouts."
    ),
    "regime_distribution": (
        "Compares pollutant exposure across Direct GPS Matches, Stationary Stays, and Street Routes."
    ),
    "multi_pollutant": (
        "Compares all detected pollutants normalized together, plus correlations and WHO 24-h limits."
    ),
    "kinematics": (
        "Shows movement speed (m/s & km/h), travel mode bands, and filtered GPS outlier spikes."
    ),
    "uncertainty_gaps": (
        "Shows 95% positional uncertainty (meters), phone GPS gap intervals, and confidence scores."
    ),
    "cv_benchmark": (
        "Compares spatial error across methods (click 'Run Cross-Validation' in Merge tab first)."
    ),
}


def _pick_preferred_chart_field(numeric_fields: Sequence[str]) -> str:
    for kw in ("pm 2.5", "pm2.5", "pm2,5", "no2", "pm 10", "pm10", "voc", "pm 1"):
        for col in numeric_fields:
            low = col.lower()
            if "aqi" not in low and kw in low:
                return col
    return numeric_fields[0] if numeric_fields else ""


class ChartsTab(QWidget):
    """Modular Charts tab providing interactive/SVG diagnostics and PNG/SVG/PDF/ZIP/HTML5 exports."""

    def __init__(
        self,
        dock: "EnvDataInterpolatorDock",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.dock = dock
        self._user_selected_chart_field: bool = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        content = QWidget(self)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # 1. Clean Top Selector Card
        cfg_group = QGroupBox("1. Select Diagnostic Chart && Pollutant", content)
        form = QFormLayout(cfg_group)
        form.setSpacing(6)

        self.chart_kind_combo = QComboBox(cfg_group)
        for label, code in CHART_KIND_ITEMS:
            self.chart_kind_combo.addItem(label, code)

        self.chart_field_combo = QComboBox(cfg_group)
        self.chart_field_combo.activated.connect(self._on_user_chart_field_selected)

        theme_row = QHBoxLayout()
        self.chart_style_combo = QComboBox(cfg_group)
        self.chart_style_combo.addItems(list(CHART_THEMES))
        self.chart_style_combo.setCurrentText("Scientific")
        self.refresh_chart_button = QPushButton("Refresh", cfg_group)
        self.refresh_chart_button.setToolTip("Re-render the active diagnostic chart.")
        self.refresh_chart_button.clicked.connect(lambda _checked=False: self.refresh_chart())
        theme_row.addWidget(self.chart_style_combo, 1)
        theme_row.addWidget(self.refresh_chart_button, 0)

        self.chart_description_label = QLabel(cfg_group)
        self.chart_description_label.setWordWrap(True)

        form.addRow("Chart Type:", self.chart_kind_combo)
        form.addRow("Pollutant:", self.chart_field_combo)
        form.addRow("Visual Theme:", theme_row)
        form.addRow("", self.chart_description_label)
        layout.addWidget(cfg_group)

        # 2. Eye-Level Interactive Chart Preview
        self.chart_view = ChartCanvasWidget(content)
        layout.addWidget(self.chart_view, 1)

        # 3. Compact Export & Attribution Footer Card
        exp_group = QGroupBox("2. Export Charts, Report && Attribution", content)
        exp_layout = QVBoxLayout(exp_group)
        exp_layout.setSpacing(6)

        wm_row = QHBoxLayout()
        self.chart_watermark_check = QCheckBox("Footer:", exp_group)
        self.chart_watermark_check.setChecked(True)
        self.chart_watermark_text_edit = QLineEdit("Behzad Chaharbakhsh", exp_group)
        self.chart_watermark_plume_check = QCheckBox("BCH && EDI Refiner badge", exp_group)
        self.chart_watermark_plume_check.setChecked(True)
        wm_row.addWidget(self.chart_watermark_check, 0)
        wm_row.addWidget(self.chart_watermark_text_edit, 1)
        wm_row.addWidget(self.chart_watermark_plume_check, 0)
        exp_layout.addLayout(wm_row)

        row1 = QHBoxLayout()
        self.export_chart_button = QPushButton("Export PNG", exp_group)
        self.export_chart_svg_button = QPushButton("Export SVG", exp_group)
        self.export_chart_pdf_button = QPushButton("Export PDF", exp_group)
        self.export_chart_button.clicked.connect(self.export_chart_png)
        self.export_chart_svg_button.clicked.connect(self.export_chart_svg)
        self.export_chart_pdf_button.clicked.connect(self.export_chart_pdf)
        row1.addWidget(self.export_chart_button)
        row1.addWidget(self.export_chart_svg_button)
        row1.addWidget(self.export_chart_pdf_button)
        exp_layout.addLayout(row1)

        row2 = QHBoxLayout()
        self.export_all_charts_button = QPushButton("Export All Charts (.zip)", exp_group)
        self.export_html_report_button = QPushButton("Export HTML5 Report", exp_group)
        self.export_all_charts_button.clicked.connect(self.export_all_charts_zip)
        self.export_html_report_button.clicked.connect(self.export_html_report)
        row2.addWidget(self.export_all_charts_button)
        row2.addWidget(self.export_html_report_button)
        exp_layout.addLayout(row2)

        layout.addWidget(exp_group)
        outer.addWidget(make_width_clamped_scroll(content, self))

        self.chart_kind_combo.currentIndexChanged.connect(
            lambda _idx=0: self._on_chart_control_changed()
        )
        self.chart_field_combo.currentIndexChanged.connect(
            lambda _idx=0: self._on_chart_field_changed()
        )
        self.chart_style_combo.currentIndexChanged.connect(
            lambda _idx=0: self._on_chart_control_changed()
        )
        self._sync_chart_kind_ui()

    def _on_user_chart_field_selected(self, _idx: int = 0) -> None:
        self._user_selected_chart_field = True

    def _on_chart_field_changed(self) -> None:
        if not self.dock._restoring_settings:
            self._user_selected_chart_field = True
        self._on_chart_control_changed()

    def selected_pollutant_field(self) -> str:
        """Resolve user-selected numeric pollutant channel from ChartsTab (or LayersTab fallback)."""
        cur = self.chart_field_combo.currentText().strip()
        lp = getattr(self.dock, "layers_panel", None)
        if not self._user_selected_chart_field and lp is not None:
            sym_cur = lp.symbology_combo.currentText().strip()
            if (
                sym_cur
                and getattr(lp, "_user_selected_symbology_field", False)
                and self.chart_field_combo.findText(sym_cur) >= 0
            ):
                return sym_cur
        return cur

    def sync_pollutant_field(self, field_name: str) -> bool:
        """Synchronize Pollutant combo when user chooses a numeric pollutant in LayersTab."""
        cand = str(field_name or "").strip()
        if not cand:
            return False
        idx = self.chart_field_combo.findText(cand)
        if idx < 0:
            low = cand.lower()
            for i in range(self.chart_field_combo.count()):
                if self.chart_field_combo.itemText(i).strip().lower() == low:
                    idx = i
                    break
        if idx < 0:
            return False
        self._user_selected_chart_field = True
        if self.chart_field_combo.currentIndex() != idx:
            self.chart_field_combo.setCurrentIndex(idx)
        return True

    def _sync_chart_kind_ui(self) -> None:
        kind = self.selected_chart_kind()
        uses_field = kind in _SINGLE_POLLUTANT_KINDS
        self.chart_field_combo.setEnabled(uses_field)
        self.chart_field_combo.setToolTip(
            "Select which environmental pollutant to plot (also sets the primary channel in Export HTML5 Report)."
            if uses_field
            else (
                "Disabled for this chart preview; active selection is still used as the primary channel "
                "when exporting the HTML5 Scientific Report."
            )
        )
        win_t = resolve_panel_theme(self, use_base_role=False)
        desc = _CHART_HINTS.get(kind, "")
        self.chart_description_label.setText(
            f"<small style='color:{win_t['hint_fg']};'>{desc}</small>"
        )

    def changeEvent(self, event: Optional[QEvent]) -> None:  # noqa: N802
        """Update helper description contrast when QGIS UI theme changes."""
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        ):
            self._sync_chart_kind_ui()

    def _on_chart_control_changed(self) -> None:
        self._sync_chart_kind_ui()
        if self.dock._restoring_settings:
            return
        self.dock._save_settings()
        if self.dock.merge_result is not None:
            self.refresh_chart()

    def selected_chart_kind(self) -> str:
        """Return canonical chart kind token."""
        data = self.chart_kind_combo.currentData()
        return str(data) if isinstance(data, str) and data else "timeseries"

    def set_chart_kind(self, kind: str) -> None:
        """Select chart kind by canonical code or display text."""
        norm = str(kind or "timeseries").strip()
        idx = self.chart_kind_combo.findData(norm)
        if idx >= 0:
            self.chart_kind_combo.setCurrentIndex(idx)
            self._sync_chart_kind_ui()
            return
        t_idx = self.chart_kind_combo.findText(norm)
        if t_idx >= 0:
            self.chart_kind_combo.setCurrentIndex(t_idx)
            self._sync_chart_kind_ui()

    def populate_chart_fields(self, numeric_fields: Sequence[str]) -> None:
        """Populate numeric sensor field selector preferring primary pollutant on initial load."""
        prev = self.chart_field_combo.currentText().strip()
        self.chart_field_combo.blockSignals(True)
        self.chart_field_combo.clear()
        if numeric_fields:
            self.chart_field_combo.addItems(list(numeric_fields))
            preferred = _pick_preferred_chart_field(numeric_fields)
            if self._user_selected_chart_field and prev and prev in numeric_fields:
                self.chart_field_combo.setCurrentText(prev)
            elif preferred in numeric_fields:
                self.chart_field_combo.setCurrentText(preferred)
        self.chart_field_combo.blockSignals(False)

    def effective_watermark_text(self) -> str:
        """Resolve active watermark text based on checkbox state."""
        if not self.chart_watermark_check.isChecked():
            return ""
        base = self.chart_watermark_text_edit.text().strip()
        if self.chart_watermark_plume_check.isChecked() and base:
            return f"{base} • BCH GPS/GNSS Scientific Refiner (EDI)"
        return base

    def refresh_chart(self) -> None:
        """Render active chart into embedded ChartCanvasWidget."""
        self._sync_chart_kind_ui()
        if self.dock.merge_result is None or not self.dock.merge_result.records:
            self.chart_view.clear_chart()
            return
        self.chart_view.render_chart(
            result=self.dock.merge_result,
            kind=self.selected_chart_kind(),
            field_name=self.chart_field_combo.currentText().strip(),
            theme=self.chart_style_combo.currentText().strip() or "Scientific",
            cv_report=self.dock.cv_report,
            watermark_text=self.effective_watermark_text(),
            include_logo=bool(self.chart_watermark_plume_check.isChecked()),
        )

    def _export_single_chart(
        self,
        fmt: str,
        path: Optional[str | Path] = None,
    ) -> Optional[Path]:
        explicit = path is not None and not isinstance(path, bool)
        if explicit:
            checked = guard_gui_export_path(
                self.dock,
                Path(path),  # type: ignore[arg-type]
                f"Chart ({fmt.upper()})",
                explicit=True,
            )
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting charts.")
            return None
        kind = self.selected_chart_kind()
        fld = self.chart_field_combo.currentText().strip()
        if not explicit:
            tag = f"chart_{kind}_{fld}" if (kind in _SINGLE_POLLUTANT_KINDS and fld) else f"chart_{kind}"
            default_p = self.dock.suggested_export_path(tag, fmt)
            selected, _ = QFileDialog.getSaveFileName(
                self,
                f"Export Diagnostic Chart ({fmt.upper()})",
                default_p,
                f"{fmt.upper()} files (*.{fmt})",
            )
            if not selected:
                return None
            checked = guard_gui_export_path(
                self.dock, Path(selected), f"Chart ({fmt.upper()})", explicit=False
            )
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return None

        return ChartEngine.export_chart(
            result=self.dock.merge_result,
            output_path=checked,
            kind=kind,
            field_name=fld,
            theme=self.chart_style_combo.currentText().strip() or "Scientific",
            fmt=fmt,
            dpi=300,
            cv_report=self.dock.cv_report,
            watermark_text=self.effective_watermark_text(),
            include_logo=bool(self.chart_watermark_plume_check.isChecked()),
        )

    def export_chart_png(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export active diagnostic chart as a 300-DPI PNG."""
        return self._export_single_chart("png", path)

    def export_chart_svg(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export active diagnostic chart as a vector SVG."""
        return self._export_single_chart("svg", path)

    def export_chart_pdf(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export active diagnostic chart as a vector PDF."""
        return self._export_single_chart("pdf", path)

    def export_all_charts_zip_to_path(self, zip_path: str | Path) -> int:
        """Export full chart suite into zip_path; always returns int >= 0 (never None)."""
        checked = guard_gui_export_path(self.dock, Path(zip_path), "Charts ZIP", explicit=True)
        if checked is None or self.dock.merge_result is None:
            return 0
        return int(
            ChartEngine.export_all_charts_zip(
                result=self.dock.merge_result,
                zip_path=checked,
                theme=self.chart_style_combo.currentText().strip() or "Scientific",
                cv_report=self.dock.cv_report,
                watermark_text=self.effective_watermark_text(),
                include_logo=bool(self.chart_watermark_plume_check.isChecked()),
                target_field=self.selected_pollutant_field(),
            )
        )

    def export_all_charts_zip(self, zip_path: Optional[str | Path] = None) -> int:
        """Export all pollutant timeseries and diagnostic charts into a ZIP archive."""
        explicit = zip_path is not None and not isinstance(zip_path, bool)
        if explicit:
            checked = guard_gui_export_path(
                self.dock, Path(zip_path), "Charts ZIP", explicit=True  # type: ignore[arg-type]
            )
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting all charts.")
            return 0
        if not explicit:
            default_p = self.dock.suggested_export_path("all_diagnostic_charts", "zip")
            selected, _ = QFileDialog.getSaveFileName(
                self, "Export All Diagnostic Charts ZIP", default_p, "ZIP archive (*.zip)"
            )
            if not selected:
                return 0
            checked = guard_gui_export_path(
                self.dock, Path(selected), "Charts ZIP", explicit=False
            )
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return 0
        return self.export_all_charts_zip_to_path(checked)

    def export_html_report(self, path: Optional[str | Path] = None) -> Optional[Path]:
        """Export standalone offline HTML5 report with inline vector SVG charts."""
        explicit = path is not None and not isinstance(path, bool)
        if explicit:
            checked = guard_gui_export_path(
                self.dock, Path(path), "HTML5 Report", explicit=True  # type: ignore[arg-type]
            )
        else:
            checked = None
        if self.dock.merge_result is None:
            self.dock._notify_warning("Run Merge before exporting the HTML5 report.")
            return None
        active_fld = self.selected_pollutant_field()
        if not explicit:
            rpt_tag = f"scientific_report_{active_fld}" if active_fld else "scientific_report"
            default_p = self.dock.suggested_export_path(rpt_tag, "html")
            selected, _ = QFileDialog.getSaveFileName(
                self, "Export Standalone HTML5 Scientific Report", default_p, "HTML files (*.html *.htm)"
            )
            if not selected:
                return None
            checked = guard_gui_export_path(
                self.dock, Path(selected), "HTML5 Report", explicit=False
            )
            if checked is not None:
                self.dock.remember_export_path(checked)
        if checked is None:
            return None
        return generate_html_report(
            result=self.dock.merge_result,
            output_path=checked,
            cv_report=self.dock.cv_report,
            theme=self.chart_style_combo.currentText().strip() or "Scientific",
            dataset_name=self.dock.active_dataset_stem(),
            target_field=active_fld,
        )

    def restore_settings(self, s: object, p: str) -> None:
        """Restore ChartsTab watermark, theme, and chart kind settings safely."""
        self.chart_watermark_text_edit.setText(
            safe_qsettings_str(
                s.value(f"{p}/chart_watermark_text", "Behzad Chaharbakhsh"),  # type: ignore[attr-defined]
                "Behzad Chaharbakhsh",
            )
        )
        self.chart_watermark_check.setChecked(
            safe_qsettings_bool(
                s.value(f"{p}/chart_watermark_enabled", True), True  # type: ignore[attr-defined]
            )
        )
        self.chart_watermark_plume_check.setChecked(
            safe_qsettings_bool(
                s.value(f"{p}/chart_watermark_plume", True), True  # type: ignore[attr-defined]
            )
        )
        style_val = safe_qsettings_str(
            s.value(f"{p}/chart_style", "Scientific"), "Scientific"  # type: ignore[attr-defined]
        )
        if style_val in CHART_THEMES:
            self.chart_style_combo.setCurrentText(style_val)
        self.set_chart_kind(
            safe_qsettings_str(
                s.value(f"{p}/chart_kind", "timeseries"), "timeseries"  # type: ignore[attr-defined]
            )
        )

    def save_settings(self, s: object, p: str) -> None:
        """Persist ChartsTab watermark, theme, and chart kind settings."""
        sv = s.setValue  # type: ignore[attr-defined]
        sv(f"{p}/chart_watermark_text", self.chart_watermark_text_edit.text())
        sv(f"{p}/chart_watermark_enabled", self.chart_watermark_check.isChecked())
        sv(f"{p}/chart_watermark_plume", self.chart_watermark_plume_check.isChecked())
        sv(f"{p}/chart_style", self.chart_style_combo.currentText())
        sv(f"{p}/chart_kind", self.selected_chart_kind())

    def connect_settings_signals(self, callback: object) -> None:
        """Connect ChartsTab watermark controls to dock _save_settings slot."""
        self.chart_watermark_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.chart_watermark_plume_check.toggled.connect(callback)  # type: ignore[arg-type]
        self.chart_watermark_text_edit.textChanged.connect(callback)  # type: ignore[arg-type]
