# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""QGIS Desktop & Headless Plugin Lifecycle Manager for Environmental Data Interpolator by BCH."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from qgis.core import Qgis, QgsApplication, QgsMessageLog
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QApplication

from .cartography.compat import LOG_TAG, QAction
from .processing.provider import EnvDataInterpolatorProvider


class EnvDataInterpolatorPlugin:
    """Official QGIS plugin controller managing Vector menu, toolbar, dock, and Processing."""

    PLUGIN_NAME = "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"
    MENU_NAME = "&BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"
    RIGHT_DOCK_AREA = Qt.DockWidgetArea.RightDockWidgetArea

    def __init__(self, iface: object) -> None:
        self.iface = iface
        self.plugin_dir = Path(__file__).resolve().parent
        self.action: Optional[QAction] = None
        self.dock_widget: object = None
        self.provider: Optional[EnvDataInterpolatorProvider] = None
        self._owns_provider: bool = False
        self._registered_vector_menu: bool = False
        self._registered_plugin_menu: bool = False
        self._registered_toolbar: bool = False

    def _resolve_icon(self) -> QIcon:
        """Load raster assets/icon.png with vector assets/bch_icon.svg fallback."""
        png_path = self.plugin_dir / "assets" / "icon.png"
        if png_path.is_file():
            png_icon = QIcon(str(png_path))
            if not png_icon.isNull():
                return png_icon
        svg_path = self.plugin_dir / "assets" / "bch_icon.svg"
        if svg_path.is_file():
            svg_icon = QIcon(str(svg_path))
            if not svg_icon.isNull():
                return svg_icon
        return QIcon()

    def initProcessing(self) -> None:  # noqa: N802
        """Idempotently register EnvDataInterpolatorProvider in QgsApplication.processingRegistry()."""
        if QgsApplication.instance() is None:
            return
        registry = QgsApplication.processingRegistry()
        if registry is None or sip.isdeleted(registry):
            return
        existing = registry.providerById(EnvDataInterpolatorProvider.PROVIDER_ID)
        if existing is not None and not sip.isdeleted(existing):
            if self.provider is existing and self._owns_provider:
                return
            registry.removeProvider(existing)
        provider = EnvDataInterpolatorProvider()
        if registry.addProvider(provider):
            self.provider = provider
            self._owns_provider = True

    def _cleanup_action(self) -> None:
        """Remove and dispose existing QAction cleanly."""
        act = self.action
        self.action = None
        if act is not None and not sip.isdeleted(act):
            try:
                act.triggered.disconnect(self.show_dock)
            except (RuntimeError, TypeError) as exc:
                QgsMessageLog.logMessage(
                    f"Action disconnect note: {exc}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
            if self._registered_vector_menu and callable(
                getattr(self.iface, "removePluginVectorMenu", None)
            ):
                self.iface.removePluginVectorMenu(self.MENU_NAME, act)  # type: ignore[attr-defined]
            if self._registered_plugin_menu and callable(
                getattr(self.iface, "removePluginMenu", None)
            ):
                self.iface.removePluginMenu(self.MENU_NAME, act)  # type: ignore[attr-defined]
            if self._registered_toolbar and callable(
                getattr(self.iface, "removeToolBarIcon", None)
            ):
                self.iface.removeToolBarIcon(act)  # type: ignore[attr-defined]
            act.deleteLater()
        self._registered_vector_menu = False
        self._registered_plugin_menu = False
        self._registered_toolbar = False

    def initGui(self) -> None:  # noqa: N802
        """Initialize Processing provider, toolbar action, and Vector menu entry."""
        self.initProcessing()
        if self.action is not None:
            self._cleanup_action()
        if QApplication.instance() is None:
            return None

        main_win = (
            self.iface.mainWindow()  # type: ignore[attr-defined]
            if callable(getattr(self.iface, "mainWindow", None))
            else None
        )
        parent_obj = main_win if isinstance(main_win, QObject) else None

        self.action = QAction(self._resolve_icon(), self.PLUGIN_NAME, parent_obj)
        self.action.setObjectName("ediToggleDockAction")
        self.action.setStatusTip(
            "Open BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI) workspace"
        )
        self.action.triggered.connect(self.show_dock)

        if callable(getattr(self.iface, "addPluginToVectorMenu", None)):
            self.iface.addPluginToVectorMenu(self.MENU_NAME, self.action)  # type: ignore[attr-defined]
            self._registered_vector_menu = True
        elif callable(getattr(self.iface, "addPluginToMenu", None)):
            self.iface.addPluginToMenu(self.MENU_NAME, self.action)  # type: ignore[attr-defined]
            self._registered_plugin_menu = True

        if callable(getattr(self.iface, "addToolBarIcon", None)):
            self.iface.addToolBarIcon(self.action)  # type: ignore[attr-defined]
            self._registered_toolbar = True
        return None

    def show_dock(self, _checked: bool = False) -> None:
        """Instantiate or raise EnvDataInterpolatorDock without unsolicited project mutations."""
        _ = _checked
        if QApplication.instance() is None:
            return None

        from .dock_widget import EnvDataInterpolatorDock

        if self.dock_widget is not None and sip.isdeleted(self.dock_widget):  # type: ignore[arg-type]
            self.dock_widget = None

        if self.dock_widget is None:
            dock = EnvDataInterpolatorDock(self.iface)
            self.dock_widget = dock
            if callable(getattr(self.iface, "addDockWidget", None)):
                self.iface.addDockWidget(self.RIGHT_DOCK_AREA, dock)  # type: ignore[attr-defined]
        else:
            dock = self.dock_widget  # type: ignore[assignment]
            if not dock.isVisible() and callable(getattr(dock, "reset_for_reopen", None)):
                dock.reset_for_reopen()

        dock.show()
        dock.raise_()
        if callable(getattr(dock, "ensure_startup_state", None)):
            dock.ensure_startup_state()
        return None

    def unload(self) -> None:
        """Cancel active tasks/map tools, remove UI actions/dock, and unregister Processing."""
        dock = self.dock_widget
        self.dock_widget = None
        if dock is not None and not sip.isdeleted(dock):  # type: ignore[arg-type]
            if callable(getattr(dock, "cleanup_for_unload", None)):
                dock.cleanup_for_unload()  # type: ignore[attr-defined]
            elif callable(getattr(dock, "cleanup", None)):
                dock.cleanup()  # type: ignore[attr-defined]
            if callable(getattr(self.iface, "removeDockWidget", None)):
                self.iface.removeDockWidget(dock)  # type: ignore[attr-defined]
            if callable(getattr(dock, "close", None)):
                dock.close()  # type: ignore[attr-defined]
            if callable(getattr(dock, "deleteLater", None)):
                dock.deleteLater()  # type: ignore[attr-defined]

        self._cleanup_action()

        if QgsApplication.instance() is not None:
            registry = QgsApplication.processingRegistry()
            if registry is not None and not sip.isdeleted(registry):
                live = registry.providerById(EnvDataInterpolatorProvider.PROVIDER_ID)
                if (
                    self.provider is not None
                    and not sip.isdeleted(self.provider)
                    and live is self.provider
                ):
                    registry.removeProvider(self.provider)
        self.provider = None
        self._owns_provider = False
        return None
