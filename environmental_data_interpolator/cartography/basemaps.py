# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Policy-compliant high-DPI XYZ basemap manager and offline graticule mode."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
import urllib.parse

from qgis.core import (
    QgsBrightnessContrastFilter,
    QgsHueSaturationFilter,
    QgsLayerTreeGroup,
    QgsLayerTreeLayer,
    QgsProject,
    QgsRasterLayer,
)
from qgis.PyQt.QtGui import QColor

from .compat import is_layer_alive, is_project_alive

BASEMAP_PRESETS: list[str] = [
    "Positron Light (OSM Street-Level)",
    "Dark Matter (OSM Street-Level Dark)",
    "Esri World Light Gray Canvas",
    "Esri World Dark Gray Canvas",
    "OpenStreetMap Standard",
    "Esri World Topographic Map",
    "Esri World Imagery",
    "OpenTopoMap",
    "Offline Clean Graticule",
]


@dataclass(frozen=True)
class _BasemapSpec:
    name: str
    url: Optional[str]
    zmax: int
    attribution: str
    invert_colors: bool = False
    colorize_hex: Optional[str] = None
    colorize_strength: int = 100
    saturation: int = 0
    brightness: int = 0
    contrast: int = 0


_OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
_OSM_ATTRIBUTION = "© OpenStreetMap contributors (ODbL)"

_PRESET_SPECS: dict[str, _BasemapSpec] = {
    "Positron Light (OSM Street-Level)": _BasemapSpec(
        name="Positron Light (OSM Street-Level)",
        url=_OSM_TILE_URL,
        zmax=19,
        attribution=_OSM_ATTRIBUTION,
        invert_colors=False,
        colorize_hex=None,
        saturation=-85,
        brightness=38,
        contrast=-12,
    ),
    "Dark Matter (OSM Street-Level Dark)": _BasemapSpec(
        name="Dark Matter (OSM Street-Level Dark)",
        url=_OSM_TILE_URL,
        zmax=19,
        attribution=_OSM_ATTRIBUTION,
        invert_colors=True,
        colorize_hex="#1e293b",
        colorize_strength=22,
        saturation=-78,
        brightness=10,
        contrast=-8,
    ),
    "Esri World Light Gray Canvas": _BasemapSpec(
        name="Esri World Light Gray Canvas",
        url=(
            "https://server.arcgisonline.com/ArcGIS/rest/services/"
            "Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}"
        ),
        zmax=16,
        attribution="Tiles © Esri — Esri, DeLorme, NAVTEQ",
    ),
    "Esri World Dark Gray Canvas": _BasemapSpec(
        name="Esri World Dark Gray Canvas",
        url=(
            "https://server.arcgisonline.com/ArcGIS/rest/services/"
            "Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
        ),
        zmax=16,
        attribution="Tiles © Esri — Esri, DeLorme, NAVTEQ",
    ),
    "OpenStreetMap Standard": _BasemapSpec(
        name="OpenStreetMap Standard",
        url=_OSM_TILE_URL,
        zmax=19,
        attribution=_OSM_ATTRIBUTION,
    ),
    "Esri World Topographic Map": _BasemapSpec(
        name="Esri World Topographic Map",
        url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
        zmax=19,
        attribution="Tiles © Esri — Esri, HERE, Garmin, FAO, NOAA, USGS",
    ),
    "Esri World Imagery": _BasemapSpec(
        name="Esri World Imagery",
        url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        zmax=19,
        attribution="Tiles © Esri — Source: Esri, Maxar, Earthstar Geographics",
    ),
    "OpenTopoMap": _BasemapSpec(
        name="OpenTopoMap",
        url="https://a.tile.opentopomap.org/{z}/{x}/{y}.png",
        zmax=17,
        attribution="Map data: © OpenStreetMap contributors, SRTM | Map style: © OpenTopoMap (CC-BY-SA)",
    ),
    "Offline Clean Graticule": _BasemapSpec(
        name="Offline Clean Graticule",
        url=None,
        zmax=0,
        attribution="Coordinate Graticule (Offline Mode — No Web Tiles)",
    ),
}

_PRESET_ALIASES: dict[str, str] = {
    "positron": "Positron Light (OSM Street-Level)",
    "positron light": "Positron Light (OSM Street-Level)",
    "positron light (osm street-level)": "Positron Light (OSM Street-Level)",
    "light": "Positron Light (OSM Street-Level)",
    "dark matter": "Dark Matter (OSM Street-Level Dark)",
    "dark matter (osm street-level dark)": "Dark Matter (OSM Street-Level Dark)",
    "dark": "Dark Matter (OSM Street-Level Dark)",
    "esri light gray": "Esri World Light Gray Canvas",
    "esri world light gray": "Esri World Light Gray Canvas",
    "esri world light gray canvas": "Esri World Light Gray Canvas",
    "esri dark gray": "Esri World Dark Gray Canvas",
    "esri world dark gray": "Esri World Dark Gray Canvas",
    "esri world dark gray canvas": "Esri World Dark Gray Canvas",
    "osm": "OpenStreetMap Standard",
    "openstreetmap": "OpenStreetMap Standard",
    "openstreetmap standard": "OpenStreetMap Standard",
    "esri topo": "Esri World Topographic Map",
    "esri topographic": "Esri World Topographic Map",
    "esri world topographic map": "Esri World Topographic Map",
    "esri imagery": "Esri World Imagery",
    "esri satellite": "Esri World Imagery",
    "esri world imagery": "Esri World Imagery",
    "esri world imagery (satellite)": "Esri World Imagery",
    "opentopomap": "OpenTopoMap",
    "open topo map": "OpenTopoMap",
    "offline": "Offline Clean Graticule",
    "none": "Offline Clean Graticule",
    "graticule": "Offline Clean Graticule",
    "offline clean graticule": "Offline Clean Graticule",
    "offline clean graticule (no web tiles)": "Offline Clean Graticule",
}


def _apply_raster_pipe_style(rl: QgsRasterLayer, spec: _BasemapSpec) -> None:
    pipe = rl.pipe()
    if pipe is None:
        return

    needs_hs = (
        spec.invert_colors
        or spec.colorize_hex is not None
        or spec.saturation != 0
    )
    if needs_hs:
        hs = pipe.hueSaturationFilter()
        if hs is None:
            hs = QgsHueSaturationFilter()
            pipe.set(hs)
        hs.setInvertColors(bool(spec.invert_colors))
        if spec.colorize_hex is not None:
            hs.setColorizeOn(True)
            hs.setColorizeColor(QColor(spec.colorize_hex))
            hs.setColorizeStrength(int(spec.colorize_strength))
        else:
            hs.setColorizeOn(False)
        hs.setSaturation(int(spec.saturation))

    needs_bc = spec.brightness != 0 or spec.contrast != 0
    if needs_bc:
        bc = pipe.brightnessFilter()
        if bc is None:
            bc = QgsBrightnessContrastFilter()
            pipe.set(bc)
        bc.setBrightness(int(spec.brightness))
        bc.setContrast(int(spec.contrast))


def _apply_layer_attribution(rl: QgsRasterLayer, spec: _BasemapSpec) -> None:
    attribution = spec.attribution
    sp = rl.serverProperties() if hasattr(rl, "serverProperties") else None
    if sp is not None and hasattr(sp, "setAttribution"):
        sp.setAttribution(attribution)
    if hasattr(rl, "setAttribution"):
        rl.setAttribution(attribution)

    meta = rl.metadata()
    meta.setRights([attribution])
    rl.setMetadata(meta)

    rl.setCustomProperty("attribution", attribution)
    rl.setCustomProperty("edi/attribution", attribution)
    rl.setCustomProperty("basemap_preset", spec.name)


def _ensure_bottom_basemap_group(project: QgsProject, group_name: str) -> QgsLayerTreeGroup:
    root = project.layerTreeRoot()
    existing = root.findGroup(group_name)
    if existing is None:
        return root.insertGroup(len(root.children()), group_name)

    children = root.children()
    if children and children[-1] is not existing and existing.parent() is root:
        bridge = project.layerTreeRegistryBridge()
        was_enabled = bridge.isEnabled() if bridge is not None else False
        if bridge is not None and was_enabled:
            bridge.setEnabled(False)
        try:
            cloned = existing.clone()
            root.insertChildNode(len(root.children()), cloned)
            root.removeChildNode(existing)
        finally:
            if bridge is not None and was_enabled:
                bridge.setEnabled(True)
        if isinstance(cloned, QgsLayerTreeGroup):
            return cloned

    return existing


class BasemapManager:
    """Manage ToS-compliant XYZ basemap presets in a bottom 'Basemaps' layer-tree group."""

    BASEMAP_PRESETS: list[str] = BASEMAP_PRESETS
    GROUP_NAME: str = "Basemaps"

    @staticmethod
    def normalize_preset_name(preset_name: str) -> str:
        """Resolve a user or alias preset string to its canonical BASEMAP_PRESETS name."""
        raw = str(preset_name or "").strip()
        if raw in _PRESET_SPECS:
            return raw
        low = raw.lower()
        if low in _PRESET_ALIASES:
            return _PRESET_ALIASES[low]
        raise ValueError(f"Unknown basemap preset: {preset_name!r}")

    @staticmethod
    def get_basemap_attribution(preset_name: str) -> str:
        """Return legal attribution text for a basemap preset name."""
        raw = str(preset_name or "").strip()
        if not raw:
            return _PRESET_SPECS["Offline Clean Graticule"].attribution
        canonical = BasemapManager.normalize_preset_name(raw)
        return _PRESET_SPECS[canonical].attribution

    @staticmethod
    def add_or_activate_basemap(
        project: QgsProject,
        preset_name: str,
    ) -> Optional[QgsRasterLayer]:
        """Add or toggle the requested basemap inside a bottom 'Basemaps' group (or None if offline)."""
        proj = (
            project
            if (is_project_alive(project) and isinstance(project, QgsProject))
            else QgsProject.instance()
        )
        canonical = BasemapManager.normalize_preset_name(preset_name)
        spec = _PRESET_SPECS[canonical]
        root = proj.layerTreeRoot()
        is_dark_bg = ("dark" in canonical.lower()) or ("imagery" in canonical.lower())
        from qgis.core import QgsExpressionContextUtils

        QgsExpressionContextUtils.setProjectVariable(
            proj,
            "edi_dark_basemap",
            "1" if is_dark_bg else "0",
        )

        if spec.url is None:
            old_group = root.findGroup(BasemapManager.GROUP_NAME)
            if old_group is not None:
                for lyr_node in list(old_group.findLayers()):
                    lyr_node.setItemVisibilityChecked(False)
                old_group.setItemVisibilityChecked(False)
            return None

        group = _ensure_bottom_basemap_group(proj, BasemapManager.GROUP_NAME)
        group.setItemVisibilityChecked(True)

        matched_layer: Optional[QgsRasterLayer] = None
        for node in list(group.children()):
            if not isinstance(node, QgsLayerTreeLayer):
                continue
            lyr = node.layer()
            if not is_layer_alive(lyr, proj) or not isinstance(lyr, QgsRasterLayer):
                group.removeChildNode(node)
                continue

            prop_preset = str(lyr.customProperty("basemap_preset", "") or "")
            if matched_layer is None and (prop_preset == canonical or lyr.name() == canonical):
                node.setItemVisibilityChecked(True)
                matched_layer = lyr
            else:
                node.setItemVisibilityChecked(False)

        if matched_layer is not None:
            return matched_layer

        encoded_url = urllib.parse.quote(spec.url, safe=":/{}?=")
        uri = f"type=xyz&url={encoded_url}&zmin=0&zmax={spec.zmax}"
        rl = QgsRasterLayer(uri, canonical, "wms")
        if not rl.isValid():
            raise RuntimeError(f"Failed to initialize XYZ raster layer for preset {canonical!r}.")

        _apply_raster_pipe_style(rl, spec)
        _apply_layer_attribution(rl, spec)

        proj.addMapLayer(rl, False)
        added_node = group.addLayer(rl)
        if added_node is not None:
            added_node.setItemVisibilityChecked(True)
        return rl

    @staticmethod
    def get_active_basemap_attribution(project: Optional[QgsProject]) -> str:
        """Inspect visible raster basemaps in project and return active attribution text."""
        if not is_project_alive(project) or not isinstance(project, QgsProject):
            return _PRESET_SPECS["Offline Clean Graticule"].attribution

        root = project.layerTreeRoot()
        for lyr in root.checkedLayers():
            if not is_layer_alive(lyr, project) or not isinstance(lyr, QgsRasterLayer):
                continue
            custom_attr = str(
                lyr.customProperty("edi/attribution", "")
                or lyr.customProperty("attribution", "")
                or ""
            ).strip()
            if custom_attr:
                return custom_attr
            if hasattr(lyr, "attribution"):
                direct_attr = str(lyr.attribution() or "").strip()
                if direct_attr:
                    return direct_attr
            sp = lyr.serverProperties() if hasattr(lyr, "serverProperties") else None
            if sp is not None and hasattr(sp, "attribution"):
                sp_attr = str(sp.attribution() or "").strip()
                if sp_attr:
                    return sp_attr
            rights = [str(r).strip() for r in lyr.metadata().rights() if str(r).strip()]
            if rights:
                return "; ".join(rights)
            if lyr.name() in _PRESET_SPECS:
                return _PRESET_SPECS[lyr.name()].attribution

        return _PRESET_SPECS["Offline Clean Graticule"].attribution


def add_or_activate_basemap(
    project: QgsProject,
    preset_name: str,
) -> Optional[QgsRasterLayer]:
    """Module-level convenience wrapper for BasemapManager.add_or_activate_basemap."""
    return BasemapManager.add_or_activate_basemap(project, preset_name)


def get_basemap_attribution(preset_name: str) -> str:
    """Module-level convenience wrapper for BasemapManager.get_basemap_attribution."""
    return BasemapManager.get_basemap_attribution(preset_name)


__all__ = [
    "BASEMAP_PRESETS",
    "BasemapManager",
    "add_or_activate_basemap",
    "get_basemap_attribution",
]
