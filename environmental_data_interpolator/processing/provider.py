# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""QGIS Processing Toolbox Provider for Environmental Data Interpolator by BCH."""

from __future__ import annotations

from pathlib import Path
from typing import Optional
import weakref

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtCore import QObject
from qgis.PyQt.QtGui import QIcon

from .algorithms import (
    CrossValidateTrajectoryAlgorithm,
    ExportPublicationOutputsAlgorithm,
    ReconstructTrajectoryAlgorithm,
)

_LIVE_PROVIDERS: set["EnvDataInterpolatorProvider"] = set()


class EnvDataInterpolatorProvider(QgsProcessingProvider):
    """Native QGIS Processing provider exposing headless trajectory & cartography algorithms."""

    PROVIDER_ID = "env_data_interpolator"

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._destroyed_connected = False

    def _pin_live_wrapper(self) -> None:
        """Pin Python subclass wrapper while registered in QgsProcessingRegistry."""
        _LIVE_PROVIDERS.add(self)
        if not self._destroyed_connected:
            self_ref = weakref.ref(self)
            self.destroyed.connect(
                lambda _obj=None, _ref=self_ref: (
                    _LIVE_PROVIDERS.discard(inst) if (inst := _ref()) is not None else None
                )
            )
            self._destroyed_connected = True

    def load(self) -> bool:
        """Load provider and pin Python wrapper across registry lifetime."""
        try:
            ok = bool(super().load())
            if ok:
                self._pin_live_wrapper()
            return ok
        except Exception:
            return False

    def unload(self) -> None:
        """Release pinned Python wrapper reference when provider is unloaded from registry."""
        _LIVE_PROVIDERS.discard(self)
        try:
            super().unload()
        except Exception:
            return None

    def id(self) -> str:  # noqa: A003
        """Return unique PEP 8 Processing provider identifier."""
        return self.PROVIDER_ID

    def name(self) -> str:
        """Return short human-readable provider name for Processing Toolbox."""
        return "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"

    def longName(self) -> str:
        """Return full provider title with attribution."""
        return "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"

    def versionInfo(self) -> str:
        """Return semantic version string of the provider."""
        return "1.2.0"

    def icon(self) -> QIcon:
        """Load raster plugin icon with vector SVG fallback."""
        try:
            assets_dir = Path(__file__).resolve().parent.parent / "assets"
            png_path = assets_dir / "icon.png"
            if png_path.is_file():
                png_icon = QIcon(str(png_path))
                if not png_icon.isNull():
                    return png_icon
            svg_path = assets_dir / "bch_icon.svg"
            if svg_path.is_file():
                svg_icon = QIcon(str(svg_path))
                if not svg_icon.isNull():
                    return svg_icon
            return super().icon()
        except Exception:
            return QIcon()

    def svgIconPath(self) -> str:
        """Return vector SVG icon path if bundled."""
        try:
            svg_path = Path(__file__).resolve().parent.parent / "assets" / "bch_icon.svg"
            return str(svg_path) if svg_path.is_file() else ""
        except Exception:
            return ""

    def loadAlgorithms(self) -> None:
        """Register all headless Processing algorithms."""
        try:
            self._pin_live_wrapper()
            self.addAlgorithm(ReconstructTrajectoryAlgorithm())
            self.addAlgorithm(CrossValidateTrajectoryAlgorithm())
            self.addAlgorithm(ExportPublicationOutputsAlgorithm())
        except Exception:
            return None
