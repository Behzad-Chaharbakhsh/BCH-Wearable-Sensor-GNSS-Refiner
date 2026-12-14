# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Vector-crisp Qt5/Qt6 branding widgets using QSvgRenderer and QPainter (zero /tmp files)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from qgis.PyQt.QtCore import QRectF, QSize, Qt, QUrl
from qgis.PyQt.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
)
from qgis.PyQt.QtSvg import QSvgRenderer
from qgis.PyQt.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from ...cartography.compat import (
    ALIGN_CENTER,
    ALIGN_LEFT,
    ALIGN_VCENTER,
    FONT_BOLD,
    FONT_DEMIBOLD,
    FONT_NORMAL,
    IMAGE_ARGB32_PREMULTIPLIED,
    KEEP_ASPECT_RATIO,
    PEN_NONE,
    RENDER_ANTIALIASING,
    RENDER_SMOOTH_PIXMAP,
    RENDER_TEXT_ANTIALIASING,
    SMOOTH_TRANSFORM,
)

OWNER_GITHUB_URL = "https://github.com/Behzad-Chaharbakhsh"
PLUGIN_GITHUB_URL = "https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner"
OFFICIAL_QGIS_PLUGIN_URL = "https://plugins.qgis.org/plugins/environmental_data_interpolator/"
OFFICIAL_ZENODO_DOI = "10.5281/zenodo.25201600"
OFFICIAL_ZENODO_DOI_URL = f"https://doi.org/{OFFICIAL_ZENODO_DOI}"
AUTHOR_ORCID_ID = "0009-0001-7334-3069"
AUTHOR_ORCID_URL = f"https://orcid.org/{AUTHOR_ORCID_ID}"
PLUGIN_DISPLAY_NAME = "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"
PLUGIN_SHORT_BADGE = "BCH Sensor GPS/GNSS\nScientific Refiner (EDI)"


def _color_luminance(col: QColor) -> float:
    return 0.299 * float(col.red()) + 0.587 * float(col.green()) + 0.114 * float(col.blue())


def resolve_panel_theme(widget: Optional[QWidget] = None, use_base_role: bool = True) -> dict[str, str]:
    """Return high-contrast CSS hex tokens adapted to QGIS Light, Blend-of-Gray, and Dark themes."""
    pal = widget.palette() if widget is not None else QApplication.palette()
    bg_role = QPalette.ColorRole.Base if use_base_role else QPalette.ColorRole.Window
    bg_col = pal.color(bg_role)
    win_col = pal.color(QPalette.ColorRole.Window)

    is_dark_box = _color_luminance(bg_col) < 128.0
    is_dark_win = _color_luminance(win_col) < 145.0

    if is_dark_box:
        return {
            "is_dark": "1",
            "text": "#e2e8f0",
            "muted": "#cbd5e1",
            "h3": "#2dd4bf",
            "h4": "#38bdf8",
            "link": "#60a5fa",
            "banner_bg": "#115e59",
            "banner_fg": "#f0fdfa",
            "banner_sub": "#99f6e4",
            "tbl_hdr_bg": "#334155",
            "tbl_hdr_fg": "#f8fafc",
            "tbl_border": "#475569",
            "tbl_alt_bg": "#263142",
            "code_bg": "#334155",
            "code_fg": "#f8fafc",
            "hint_fg": "#e2e8f0" if is_dark_win else "#334155",
            "hint_accent": "#5eead4" if is_dark_win else "#0f766e",
        }

    return {
        "is_dark": "0",
        "text": "#0f172a",
        "muted": "#334155",
        "h3": "#0f766e",
        "h4": "#1e3a8a",
        "link": "#1d4ed8",
        "banner_bg": "#ccfbf1",
        "banner_fg": "#115e59",
        "banner_sub": "#0f766e",
        "tbl_hdr_bg": "#e2e8f0",
        "tbl_hdr_fg": "#0f172a",
        "tbl_border": "#94a3b8",
        "tbl_alt_bg": "#f1f5f9",
        "code_bg": "#e2e8f0",
        "code_fg": "#0f172a",
        "hint_fg": "#f1f5f9" if is_dark_win else "#334155",
        "hint_accent": "#5eead4" if is_dark_win else "#0f766e",
    }


def _resolve_bch_svg_path(plugin_dir: Optional[str | Path] = None) -> Path:
    """Resolve bundled assets/bch_icon.svg without touching temporary directories."""
    if plugin_dir is not None:
        base = Path(plugin_dir)
    else:
        base = Path(__file__).resolve().parent.parent.parent
    return base / "assets" / "bch_icon.svg"


def render_svg_to_pixmap(svg_path: str | Path, width: int = 72, height: int = 72) -> QPixmap:
    """Render an SVG file into a crisp transparent QPixmap in memory."""
    p = Path(svg_path)
    w = max(16, int(width))
    h = max(16, int(height))
    img = QImage(w, h, IMAGE_ARGB32_PREMULTIPLIED)
    img.fill(QColor(0, 0, 0, 0))
    if p.is_file():
        renderer = QSvgRenderer(str(p))
        if renderer.isValid():
            painter = QPainter(img)
            painter.setRenderHint(RENDER_ANTIALIASING, True)
            painter.setRenderHint(RENDER_SMOOTH_PIXMAP, True)
            renderer.render(painter, QRectF(0.0, 0.0, float(w), float(h)))
            painter.end()
    return QPixmap.fromImage(img)


class BrandRibbonBanner(QFrame):
    """Top dock header banner painted directly via QPainter and QSvgRenderer."""

    def __init__(
        self,
        plugin_dir: Optional[str | Path] = None,
        title: str = PLUGIN_DISPLAY_NAME,
        subtitle: str = (
            "Scientific GNSS trajectory refinement, street map-matching & exposure analytics"
        ),
        parent: Optional[QWidget] = None,
    ) -> None:
        if isinstance(plugin_dir, QWidget) and parent is None:
            parent = plugin_dir
            plugin_dir = None
        super().__init__(parent)
        self._title = title
        self._subtitle = subtitle
        svg_path = _resolve_bch_svg_path(plugin_dir)
        self._svg_renderer: Optional[QSvgRenderer] = None
        if svg_path.is_file():
            cand = QSvgRenderer(str(svg_path))
            if cand.isValid():
                self._svg_renderer = cand
        self.setObjectName("ediBrandRibbonBanner")
        self.setFixedHeight(92)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def paintEvent(self, event: Optional[QPaintEvent]) -> None:  # noqa: N802
        """Paint gradient ribbon, vector icon plate, and auto-fitted multi-line typography."""
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(RENDER_ANTIALIASING, True)
        painter.setRenderHint(RENDER_TEXT_ANTIALIASING, True)

        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        path = QPainterPath()
        path.addRoundedRect(rect, 12.0, 12.0)

        grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        grad.setColorAt(0.0, QColor("#0f766e"))
        grad.setColorAt(0.52, QColor("#155e75"))
        grad.setColorAt(1.0, QColor("#1d4ed8"))
        painter.fillPath(path, QBrush(grad))

        border_pen = QPen(QColor(255, 255, 255, 42), 1.0)
        painter.setPen(border_pen)
        painter.drawPath(path)

        plate_size = 56.0
        plate_x = rect.left() + 14.0
        plate_y = rect.center().y() - plate_size / 2.0
        plate_rect = QRectF(plate_x, plate_y, plate_size, plate_size)
        plate_path = QPainterPath()
        plate_path.addRoundedRect(plate_rect, 12.0, 12.0)
        painter.setPen(PEN_NONE)
        painter.fillPath(plate_path, QBrush(QColor(248, 250, 252, 240)))

        if self._svg_renderer is not None and self._svg_renderer.isValid():
            icon_rect = plate_rect.adjusted(5.0, 5.0, -5.0, -5.0)
            self._svg_renderer.render(painter, icon_rect)

        text_left = plate_rect.right() + 12.0
        avail_w = max(40, int(rect.right() - text_left - 12.0))

        title_font = QFont(self.font())
        title_font.setWeight(FONT_BOLD)
        chosen_pt = 10.5
        for cand_pt in (10.5, 10.0, 9.5, 9.0, 8.6):
            title_font.setPointSizeF(cand_pt)
            painter.setFont(title_font)
            if painter.fontMetrics().horizontalAdvance(self._title) <= avail_w:
                chosen_pt = cand_pt
                break
        else:
            chosen_pt = 9.0
        title_font.setPointSizeF(chosen_pt)
        painter.setFont(title_font)
        painter.setPen(QColor("#ffffff"))

        if painter.fontMetrics().horizontalAdvance(self._title) <= avail_w:
            title_rect = QRectF(text_left, rect.top() + 15.0, float(avail_w), 26.0)
            painter.drawText(title_rect, int(ALIGN_LEFT | ALIGN_VCENTER), self._title)
            sub_top = rect.top() + 45.0
        else:
            wrap_flags = int(ALIGN_LEFT | ALIGN_VCENTER | Qt.TextFlag.TextWordWrap)
            title_rect = QRectF(text_left, rect.top() + 9.0, float(avail_w), 38.0)
            painter.drawText(title_rect, wrap_flags, self._title)
            sub_top = rect.top() + 50.0

        sub_font = QFont(self.font())
        sub_font.setPointSizeF(8.4)
        sub_font.setWeight(FONT_NORMAL)
        painter.setFont(sub_font)
        painter.setPen(QColor("#dbeafe"))
        elided_sub = painter.fontMetrics().elidedText(
            self._subtitle, Qt.TextElideMode.ElideRight, avail_w
        )
        sub_rect = QRectF(text_left, sub_top, float(avail_w), 22.0)
        painter.drawText(sub_rect, int(ALIGN_LEFT | ALIGN_VCENTER), elided_sub)
        painter.end()


class BrandedProgressBar(QProgressBar):
    """Smooth rounded progress bar with vector BCH badge and centered status readout."""

    def __init__(
        self,
        plugin_dir: Optional[str | Path] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        if isinstance(plugin_dir, QWidget) and parent is None:
            parent = plugin_dir
            plugin_dir = None
        super().__init__(parent)
        svg_path = _resolve_bch_svg_path(plugin_dir)
        self._svg_renderer: Optional[QSvgRenderer] = None
        if svg_path.is_file():
            cand = QSvgRenderer(str(svg_path))
            if cand.isValid():
                self._svg_renderer = cand
        self.setRange(0, 100)
        self.setValue(0)
        self.setTextVisible(True)
        self.setMinimumHeight(26)

    def paintEvent(self, event: Optional[QPaintEvent]) -> None:  # noqa: N802
        """Paint slate track, cyan-emerald gradient fill, vector chip, and percentage label."""
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(RENDER_ANTIALIASING, True)
        painter.setRenderHint(RENDER_TEXT_ANTIALIASING, True)

        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(9.0, outer.height() / 2.0)
        track_path = QPainterPath()
        track_path.addRoundedRect(outer, radius, radius)
        painter.setPen(QPen(QColor("#cbd5e1"), 1.0))
        painter.fillPath(track_path, QBrush(QColor("#0f172a")))
        painter.drawPath(track_path)

        span = max(1, self.maximum() - self.minimum())
        ratio = max(0.0, min(1.0, (self.value() - self.minimum()) / float(span)))
        if ratio > 0.0:
            fill_w = max(radius * 2.0, outer.width() * ratio)
            fill_rect = QRectF(outer.left(), outer.top(), min(outer.width(), fill_w), outer.height())
            fill_path = QPainterPath()
            fill_path.addRoundedRect(fill_rect, radius, radius)
            grad = QLinearGradient(outer.topLeft(), outer.topRight())
            grad.setColorAt(0.0, QColor("#38bdf8"))
            grad.setColorAt(0.55, QColor("#14b8a6"))
            grad.setColorAt(1.0, QColor("#84cc16"))
            painter.save()
            painter.setClipPath(track_path)
            painter.setPen(PEN_NONE)
            painter.fillPath(fill_path, QBrush(grad))
            painter.restore()

        if self._svg_renderer is not None and self._svg_renderer.isValid() and outer.width() > 90:
            chip_sz = max(14.0, outer.height() - 8.0)
            chip_rect = QRectF(
                outer.left() + 6.0,
                outer.center().y() - chip_sz / 2.0,
                chip_sz,
                chip_sz,
            )
            self._svg_renderer.render(painter, chip_rect)

        if self.isTextVisible():
            label_font = QFont(self.font())
            label_font.setPointSize(8)
            label_font.setWeight(FONT_DEMIBOLD)
            painter.setFont(label_font)
            painter.setPen(QColor("#f8fafc"))
            pct_text = self.text() or f"{int(round(ratio * 100.0))}%"
            painter.drawText(outer, int(ALIGN_CENTER), pct_text)

        painter.end()


class SubStepProgressBar(QProgressBar):
    """Slim secondary sub-stage progress bar rendering active sub-task % beneath the main bar."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setRange(0, 100)
        self.setValue(0)
        self.setTextVisible(True)
        self.setFixedHeight(14)

    def paintEvent(self, event: Optional[QPaintEvent]) -> None:  # noqa: N802
        """Paint compact rounded sub-stage bar with sky-teal fill and crisp 7pt readout."""
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(RENDER_ANTIALIASING, True)
        painter.setRenderHint(RENDER_TEXT_ANTIALIASING, True)

        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(6.0, outer.height() / 2.0)
        track_path = QPainterPath()
        track_path.addRoundedRect(outer, radius, radius)
        painter.setPen(QPen(QColor("#94a3b8"), 0.8))
        painter.fillPath(track_path, QBrush(QColor("#1e293b")))
        painter.drawPath(track_path)

        span = max(1, self.maximum() - self.minimum())
        ratio = max(0.0, min(1.0, (self.value() - self.minimum()) / float(span)))
        if ratio > 0.0:
            fill_w = max(radius * 2.0, outer.width() * ratio)
            fill_rect = QRectF(outer.left(), outer.top(), min(outer.width(), fill_w), outer.height())
            fill_path = QPainterPath()
            fill_path.addRoundedRect(fill_rect, radius, radius)
            grad = QLinearGradient(outer.topLeft(), outer.topRight())
            grad.setColorAt(0.0, QColor("#0284c7"))
            grad.setColorAt(1.0, QColor("#0d9488"))
            painter.save()
            painter.setClipPath(track_path)
            painter.setPen(PEN_NONE)
            painter.fillPath(fill_path, QBrush(grad))
            painter.restore()

        if self.isTextVisible():
            label_font = QFont(self.font())
            label_font.setPointSizeF(7.0)
            label_font.setWeight(FONT_DEMIBOLD)
            painter.setFont(label_font)
            painter.setPen(QColor("#f1f5f9"))
            pct_text = f"Sub-step: {int(round(ratio * 100.0))}%"
            painter.drawText(outer, int(ALIGN_CENTER), pct_text)

        painter.end()


class ClickableImageLabel(QLabel):
    """Clickable vector/pixmap badge opening an external URL on left mouse click."""

    def __init__(
        self,
        url: str = PLUGIN_GITHUB_URL,
        svg_path: Optional[str | Path] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.url = str(url or PLUGIN_GITHUB_URL)
        self._base_pixmap: Optional[QPixmap] = None
        self.setAlignment(ALIGN_CENTER)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"Open {self.url}")
        if svg_path is not None:
            self.set_svg(svg_path, size=76)

    def set_svg(self, svg_path: str | Path, size: int = 76) -> None:
        """Render bundled SVG at crisp resolution and assign pixmap."""
        pix = render_svg_to_pixmap(svg_path, width=size, height=size)
        self._base_pixmap = pix
        super().setPixmap(pix)

    def setPixmap(self, pixmap: QPixmap) -> None:  # noqa: N802
        """Store original pixmap and display smoothly scaled version."""
        self._base_pixmap = pixmap
        super().setPixmap(pixmap)

    def mouseReleaseEvent(self, event: Optional[QMouseEvent]) -> None:  # noqa: N802
        """Open configured URL when left-clicked."""
        if (
            event is not None
            and event.button() == Qt.MouseButton.LeftButton
            and self.url.strip()
        ):
            QDesktopServices.openUrl(QUrl(self.url))
        super().mouseReleaseEvent(event)


class ScaledPixmapLabel(QLabel):
    """Aspect-ratio-preserving pixmap label compatible with legacy callers."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._source_pixmap: Optional[QPixmap] = None
        self.setAlignment(ALIGN_CENTER)

    def setPixmap(self, pixmap: QPixmap) -> None:  # noqa: N802
        """Store source pixmap and rescale to label viewport."""
        self._source_pixmap = pixmap
        self._apply_scaled()

    def resizeEvent(self, event: Optional[QResizeEvent]) -> None:  # noqa: N802
        """Rescale pixmap smoothly on widget resize."""
        super().resizeEvent(event)
        self._apply_scaled()

    def _apply_scaled(self) -> None:
        if self._source_pixmap is None or self._source_pixmap.isNull():
            super().setPixmap(QPixmap())
            return
        target = self.size()
        if target.width() <= 4 or target.height() <= 4:
            target = QSize(64, 64)
        scaled = self._source_pixmap.scaled(target, KEEP_ASPECT_RATIO, SMOOTH_TRANSFORM)
        super().setPixmap(scaled)


class StudioShadowPixmapLabel(ScaledPixmapLabel):
    """Framed preview pixmap label compatible with legacy studio preview callers."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)


class GlassBadge(QLabel):
    """Compact pill badge widget compatible with legacy dock imports."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setAlignment(ALIGN_CENTER)
        self.setContentsMargins(8, 3, 8, 3)


class WidthClampedScrollArea(QScrollArea):
    """Vertical-only QScrollArea clamping inner panel width to viewport so docks never clip horizontally."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def resizeEvent(self, event: Optional[QResizeEvent]) -> None:  # noqa: N802
        super().resizeEvent(event)
        inner = self.widget()
        vp = self.viewport()
        if inner is not None and vp is not None and vp.width() > 40:
            inner.setMaximumWidth(vp.width())


def make_width_clamped_scroll(panel: QWidget, parent: Optional[QWidget] = None) -> QScrollArea:
    """Wrap panel in WidthClampedScrollArea and relax child QComboBox/QCheckBox minimum widths."""
    from qgis.PyQt.QtWidgets import QCheckBox, QComboBox, QLineEdit, QPushButton

    panel.setMinimumWidth(0)
    for cb in panel.findChildren(QComboBox):
        cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb.setMinimumContentsLength(8)
        cb.setMinimumWidth(0)
    for w_cls in (QCheckBox, QLineEdit, QPushButton):
        for child in panel.findChildren(w_cls):
            child.setMinimumWidth(0)
    scroll = WidthClampedScrollArea(parent)
    scroll.setWidget(panel)
    return scroll


__all__ = [
    "AUTHOR_ORCID_ID",
    "AUTHOR_ORCID_URL",
    "BrandRibbonBanner",
    "BrandedProgressBar",
    "ClickableImageLabel",
    "GlassBadge",
    "OFFICIAL_QGIS_PLUGIN_URL",
    "OWNER_GITHUB_URL",
    "PLUGIN_DISPLAY_NAME",
    "PLUGIN_GITHUB_URL",
    "PLUGIN_SHORT_BADGE",
    "ScaledPixmapLabel",
    "StudioShadowPixmapLabel",
    "SubStepProgressBar",
    "WidthClampedScrollArea",
    "make_width_clamped_scroll",
    "render_svg_to_pixmap",
    "resolve_panel_theme",
]
