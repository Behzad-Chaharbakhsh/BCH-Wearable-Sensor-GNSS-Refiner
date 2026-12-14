# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tab 5 ('Info'): Author identity, ORCID, academic BibTeX/APA citation & GPL-3.0-or-later."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from qgis.PyQt.QtCore import QEvent
from qgis.PyQt.QtWidgets import (
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..widgets.branding import (
    AUTHOR_ORCID_ID,
    AUTHOR_ORCID_URL,
    OFFICIAL_QGIS_PLUGIN_URL,
    OFFICIAL_ZENODO_DOI,
    OFFICIAL_ZENODO_DOI_URL,
    OWNER_GITHUB_URL,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_GITHUB_URL,
    ClickableImageLabel,
    resolve_panel_theme,
)

if TYPE_CHECKING:
    from ..dock_widget import EnvDataInterpolatorDock

ACADEMIC_APA_CITATION = (
    f"Chaharbakhsh, B. (2026). {PLUGIN_DISPLAY_NAME} (Version 1.2.0) [Computer software]. "
    f"Zenodo / Official QGIS Plugin Repository (#7223). {OFFICIAL_ZENODO_DOI_URL} "
    f"(ORCID: {AUTHOR_ORCID_URL})"
)

ACADEMIC_BIBTEX_CITATION = (
    "@software{chaharbakhsh_2026_bch_gnss_refiner,\n"
    "  author       = {Chaharbakhsh, Behzad},\n"
    f"  title        = {{{PLUGIN_DISPLAY_NAME}}},\n"
    "  year         = {2026},\n"
    "  version      = {1.2.0},\n"
    "  publisher    = {Zenodo / Official QGIS Plugin Repository (Plugin \\#7223)},\n"
    f"  doi          = {{{OFFICIAL_ZENODO_DOI}}},\n"
    f"  url          = {{{OFFICIAL_ZENODO_DOI_URL}}},\n"
    f"  note         = {{QGIS Repo: {OFFICIAL_QGIS_PLUGIN_URL} ; GitHub: {PLUGIN_GITHUB_URL} ; "
    f"ORCID: {AUTHOR_ORCID_URL}}}\n"
    "}"
)


def _build_info_overview_html(widget: Optional[QWidget] = None) -> str:
    t = resolve_panel_theme(widget, use_base_role=True)
    c_style = (
        f"background-color:{t['code_bg']}; color:{t['code_fg']}; "
        "padding:1px 4px; border-radius:3px;"
    )
    a_style = f"color:{t['link']};"
    return f"""
<div style="font-family: sans-serif; line-height: 1.55; color: {t['text']};">
  <h3 style="margin-top: 0; color: {t['h3']};">
    {PLUGIN_DISPLAY_NAME} &mdash; v1.2.0
  </h3>
  <p>
    Publication-grade scientific GPS/GNSS trajectory refinement, multimodal sidewalk/lane/rail
    map-matching, split conformal 95% uncertainty quantification, spatial holdout cross-validation,
    and vector cartography for wearable and mobile environmental sensors in QGIS 3.28+ &amp; QGIS 4.x
    (Qt5 &amp; Qt6 compatible, zero external <code style="{c_style}">pip</code> packages required).
  </p>

  <h4 style="color: {t['h4']};">Core Scientific Capabilities</h4>
  <ul>
    <li><b>GNSS Multipath &amp; Cellular Spike Peeling:</b> Eliminates urban-canyon building bounces,
        lookup-table cell-tower latches, and warm-up <code style="{c_style}">AQI = 0</code> sentinel rows
        while preserving raw vs. refined coordinates and geodesic displacement
        (<code style="{c_style}">refinement_shift_m</code>).</li>
    <li><b>Multimodal Street, Sidewalk &amp; Rail Map-Matching:</b> Automatically downloads and caches
        OpenStreetMap corridors, routing pedestrians onto sidewalks, cyclists/vehicles onto directional
        traffic lanes (global RHT/LHT), and rapid transit onto rail/metro corridors.</li>
    <li><b>Huber M-Estimator Stay Hubs &amp; Conformal Uncertainty:</b> Summarizes stationary microenvironments
        with compact <code style="{c_style}">STAY 1..N</code> badges, calibrated spatial confidence scores,
        and finite-sample 95% error ellipses.</li>
    <li><b>Self-Contained GeoPackage Projects &amp; Vector Publications:</b> Embeds full openable QGIS Projects
        directly inside <code style="{c_style}">.gpkg</code> files alongside clipped vector SVG/PDF/PNG map suites,
        diagnostic charts, standalone HTML5 scientific reports, and QGIS Processing algorithms
        (<code style="{c_style}">env_data_interpolator</code>).</li>
  </ul>

  <h4 style="color: {t['h4']};">How to Cite This Software (Official DOI &amp; ORCID)</h4>
  <p>
    <b>APA / Harvard:</b><br/>
    Chaharbakhsh, B. (2026). <i>{PLUGIN_DISPLAY_NAME}</i> (Version 1.2.0) [Computer software].
    Zenodo &middot; DOI: <a style="{a_style}" href="{OFFICIAL_ZENODO_DOI_URL}"><b>{OFFICIAL_ZENODO_DOI}</b></a> &middot;
    Official QGIS Plugin <a style="{a_style}" href="{OFFICIAL_QGIS_PLUGIN_URL}">#7223</a> &middot;
    ORCID: <a style="{a_style}" href="{AUTHOR_ORCID_URL}">{AUTHOR_ORCID_ID}</a>.
    <br/>
    <span style="color: {t['muted']};"><i>Machine-readable citation metadata (CFF 1.2.0 with Zenodo DOI
    <code style="{c_style}">{OFFICIAL_ZENODO_DOI}</code>) is bundled in
    <code style="{c_style}">CITATION.cff</code>. Use the buttons above to copy formatted BibTeX, APA,
    or the DOI URL directly to your clipboard. Citation is a scientific courtesy request and is not an
    additional condition of the GNU GPL.</i></span>
  </p>

  <h4 style="color: {t['h4']};">Institutional Disclaimer &amp; License</h4>
  <p>
    Developed independently by Behzad Chaharbakhsh (M.Sc. Student in Territorial, Urban,
    Environmental and Landscape Planning at Politecnico di Torino) in a personal capacity,
    without institutional sponsorship, representation, or endorsement.
    Licensed under the <b>GNU General Public License v3.0 or later
    (<code style="{c_style}">GPL-3.0-or-later</code>)</b>; see bundled
    <code style="{c_style}">LICENSE</code> for complete terms.
  </p>
</div>
"""


class InfoTab(QWidget):
    """Modular Info tab presenting author DOI/ORCID credentials, one-click BibTeX/APA citation, and license."""

    def __init__(
        self,
        dock: "EnvDataInterpolatorDock",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.dock = dock

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        author_group = QGroupBox("Author, Official DOI, ORCID && Academic Citation", self)
        a_col = QVBoxLayout(author_group)
        a_col.setSpacing(8)

        a_row = QHBoxLayout()
        a_row.setSpacing(14)

        svg_path = Path(self.dock.plugin_dir) / "assets" / "bch_icon.svg"
        self.bch_brand_label = ClickableImageLabel(
            url=PLUGIN_GITHUB_URL,
            svg_path=svg_path,
            parent=author_group,
        )
        self.bch_brand_label.setFixedSize(82, 82)
        a_row.addWidget(self.bch_brand_label, 0)

        self.bio_label = QLabel(author_group)
        self.bio_label.setWordWrap(True)
        self.bio_label.setOpenExternalLinks(True)
        a_row.addWidget(self.bio_label, 1)
        a_col.addLayout(a_row)

        cite_btns = QHBoxLayout()
        self.copy_bibtex_button = QPushButton("Copy BibTeX", author_group)
        self.copy_apa_button = QPushButton("Copy APA", author_group)
        self.copy_doi_button = QPushButton("Copy DOI", author_group)
        self.copy_bibtex_button.setToolTip(
            "Copy standard LaTeX/BibTeX @software entry (with Zenodo DOI & ORCID) to clipboard."
        )
        self.copy_apa_button.setToolTip(
            "Copy standard APA 7th edition software citation (with Zenodo DOI & ORCID) to clipboard."
        )
        self.copy_doi_button.setToolTip(
            f"Copy official permanent Zenodo DOI ({OFFICIAL_ZENODO_DOI_URL}) to clipboard."
        )
        self.copy_bibtex_button.clicked.connect(self.copy_bibtex_citation)
        self.copy_apa_button.clicked.connect(self.copy_apa_citation)
        self.copy_doi_button.clicked.connect(self.copy_doi_url)
        cite_btns.addWidget(self.copy_bibtex_button)
        cite_btns.addWidget(self.copy_apa_button)
        cite_btns.addWidget(self.copy_doi_button)
        a_col.addLayout(cite_btns)

        self.cite_feedback_label = QLabel("", author_group)
        self.cite_feedback_label.setVisible(False)
        a_col.addWidget(self.cite_feedback_label)

        layout.addWidget(author_group)

        self.about_browser = QTextBrowser(self)
        self.about_browser.setOpenExternalLinks(True)
        self.about_browser.setMinimumHeight(280)
        layout.addWidget(self.about_browser, 1)
        self.refresh_theme_styles()

    def copy_bibtex_citation(self) -> str:
        """Copy BibTeX citation entry to system clipboard and return the text."""
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(ACADEMIC_BIBTEX_CITATION)
        win_t = resolve_panel_theme(self, use_base_role=False)
        self.cite_feedback_label.setText(
            f"<small style='color:{win_t['hint_accent']};'>"
            f"&#10003; Copied BibTeX citation (DOI: {OFFICIAL_ZENODO_DOI}) to clipboard.</small>"
        )
        self.cite_feedback_label.setVisible(True)
        return ACADEMIC_BIBTEX_CITATION

    def copy_apa_citation(self) -> str:
        """Copy APA 7th edition software citation to system clipboard and return the text."""
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(ACADEMIC_APA_CITATION)
        win_t = resolve_panel_theme(self, use_base_role=False)
        self.cite_feedback_label.setText(
            f"<small style='color:{win_t['hint_accent']};'>"
            f"&#10003; Copied APA citation (DOI: {OFFICIAL_ZENODO_DOI}) to clipboard.</small>"
        )
        self.cite_feedback_label.setVisible(True)
        return ACADEMIC_APA_CITATION

    def copy_doi_url(self) -> str:
        """Copy official Zenodo DOI URL to system clipboard and return the URL."""
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(OFFICIAL_ZENODO_DOI_URL)
        win_t = resolve_panel_theme(self, use_base_role=False)
        self.cite_feedback_label.setText(
            f"<small style='color:{win_t['hint_accent']};'>"
            f"&#10003; Copied DOI ({OFFICIAL_ZENODO_DOI_URL}) to clipboard.</small>"
        )
        self.cite_feedback_label.setVisible(True)
        return OFFICIAL_ZENODO_DOI_URL

    def refresh_theme_styles(self) -> None:
        """Re-render InfoTab HTML using high-contrast colors matching the active QGIS theme."""
        win_t = resolve_panel_theme(self, use_base_role=False)
        link_col = "#60a5fa" if win_t["hint_accent"] == "#5eead4" else "#1d4ed8"
        orcid_badge = (
            "<span style='background-color:#a6ce39; color:#0f172a; font-weight:bold; "
            "padding:1px 5px; border-radius:3px; font-size:8pt;'>iD</span>"
        )
        doi_badge = (
            "<span style='background-color:#0284c7; color:#ffffff; font-weight:bold; "
            "padding:1px 5px; border-radius:3px; font-size:8pt;'>DOI</span>"
        )
        self.bio_label.setText(
            f"<span style='color:{win_t['hint_fg']};'>"
            "<b>Behzad Chaharbakhsh</b><br/>"
            "M.Sc. Student in Territorial, Urban, Environmental and Landscape Planning, "
            "Politecnico di Torino<br/>"
            f"{doi_badge} <a style='color:{link_col};' href='{OFFICIAL_ZENODO_DOI_URL}'>"
            f"<b>{OFFICIAL_ZENODO_DOI}</b></a> &nbsp;|&nbsp; "
            f"{orcid_badge} ORCID: <a style='color:{link_col};' href='{AUTHOR_ORCID_URL}'>"
            f"{AUTHOR_ORCID_ID}</a><br/>"
            f"Email: <a style='color:{link_col};' href='mailto:b.chaharbakhsh@studenti.polito.it'>"
            "b.chaharbakhsh@studenti.polito.it</a> &nbsp;|&nbsp; "
            f"GitHub: <a style='color:{link_col};' href='{OWNER_GITHUB_URL}'>"
            "Behzad-Chaharbakhsh</a></span>"
        )
        self.about_browser.setHtml(_build_info_overview_html(self.about_browser))

    def changeEvent(self, event: Optional[QEvent]) -> None:  # noqa: N802
        """Automatically adapt text contrast when the user changes QGIS UI theme."""
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.refresh_theme_styles()

    def restore_settings(self, settings: object, prefix: str) -> None:
        """No persistent QSettings state on InfoTab."""
        _ = (settings, prefix)

    def save_settings(self, settings: object, prefix: str) -> None:
        """No persistent QSettings state on InfoTab."""
        _ = (settings, prefix)

    def connect_settings_signals(self, callback: object) -> None:
        """No persistent QSettings signals on InfoTab."""
        _ = callback
