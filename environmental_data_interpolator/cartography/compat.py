# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-version QGIS 3.28-4.x (Qt5/Qt6) compatibility, layer liveness, and path safety."""

from __future__ import annotations

import math
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Optional

from qgis.core import (
    NULL,
    Qgis,
    QgsField,
    QgsMapLayer,
    QgsMessageLog,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QMetaType, Qt, QVariant
from qgis.PyQt.QtGui import QFont, QImage, QPainter

try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt import QtWidgets as _QtWidgetsFallback

    QAction = _QtWidgetsFallback.QAction

QGIS_338_INT = 33800
LOG_TAG = "Environmental Data Interpolator"

# Scoped Qt5/Qt6-compatible enum re-exports
ALIGN_LEFT = Qt.AlignmentFlag.AlignLeft
ALIGN_RIGHT = Qt.AlignmentFlag.AlignRight
ALIGN_HCENTER = Qt.AlignmentFlag.AlignHCenter
ALIGN_VCENTER = Qt.AlignmentFlag.AlignVCenter
ALIGN_TOP = Qt.AlignmentFlag.AlignTop
ALIGN_BOTTOM = Qt.AlignmentFlag.AlignBottom
ALIGN_CENTER = Qt.AlignmentFlag.AlignCenter

KEEP_ASPECT_RATIO = Qt.AspectRatioMode.KeepAspectRatio
SMOOTH_TRANSFORM = Qt.TransformationMode.SmoothTransformation

PEN_NONE = Qt.PenStyle.NoPen
PEN_SOLID = Qt.PenStyle.SolidLine
PEN_DASH = Qt.PenStyle.DashLine
PEN_DOT = Qt.PenStyle.DotLine
PEN_DASHDOT = Qt.PenStyle.DashDotLine

CAP_FLAT = Qt.PenCapStyle.FlatCap
CAP_SQUARE = Qt.PenCapStyle.SquareCap
CAP_ROUND = Qt.PenCapStyle.RoundCap

JOIN_MITER = Qt.PenJoinStyle.MiterJoin
JOIN_BEVEL = Qt.PenJoinStyle.BevelJoin
JOIN_ROUND = Qt.PenJoinStyle.RoundJoin

BRUSH_NONE = Qt.BrushStyle.NoBrush
BRUSH_SOLID = Qt.BrushStyle.SolidPattern

RENDER_ANTIALIASING = QPainter.RenderHint.Antialiasing
RENDER_TEXT_ANTIALIASING = QPainter.RenderHint.TextAntialiasing
RENDER_SMOOTH_PIXMAP = QPainter.RenderHint.SmoothPixmapTransform
ANTIALIASING = RENDER_ANTIALIASING
TEXT_ANTIALIASING = RENDER_TEXT_ANTIALIASING

IMAGE_ARGB32 = QImage.Format.Format_ARGB32
IMAGE_ARGB32_PREMULTIPLIED = QImage.Format.Format_ARGB32_Premultiplied

FONT_NORMAL = QFont.Weight.Normal
FONT_DEMIBOLD = QFont.Weight.DemiBold
FONT_BOLD = QFont.Weight.Bold

KNOWN_FILE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".csv",
        ".tsv",
        ".txt",
        ".kml",
        ".kmz",
        ".gpx",
        ".geojson",
        ".json",
        ".gpkg",
        ".shp",
        ".pdf",
        ".png",
        ".svg",
        ".zip",
        ".html",
        ".htm",
        ".qgz",
        ".qgs",
        ".qml",
    }
)

_STRING_TOKENS: frozenset[str] = frozenset({"string", "str", "text", "varchar", "char", "qstring"})
_INT_TOKENS: frozenset[str] = frozenset({"int", "int32", "integer", "smallint", "short"})
_LONGLONG_TOKENS: frozenset[str] = frozenset({"longlong", "int64", "bigint", "long", "qlonglong"})
_DOUBLE_TOKENS: frozenset[str] = frozenset({"double", "float", "float64", "real", "numeric", "decimal"})
_BOOL_TOKENS: frozenset[str] = frozenset({"bool", "boolean"})


def normalize_field_kind(kind: object = "string") -> str:
    """Normalize field type specification into 'string', 'int', 'longlong', 'double', or 'bool'."""
    if kind is None:
        QgsMessageLog.logMessage(
            "QgsField kind is None; falling back to 'string'.",
            LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        return "string"
    if kind is bool:
        return "bool"
    if kind is int:
        return "int"
    if kind is float:
        return "double"
    if kind is str:
        return "string"

    if isinstance(kind, str):
        token = kind.strip().lower()
        if token in _STRING_TOKENS:
            return "string"
        if token in _INT_TOKENS:
            return "int"
        if token in _LONGLONG_TOKENS:
            return "longlong"
        if token in _DOUBLE_TOKENS:
            return "double"
        if token in _BOOL_TOKENS:
            return "bool"
        QgsMessageLog.logMessage(
            f"Unrecognized QgsField kind {kind!r}; falling back to 'string'.",
            LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        return "string"

    qmt_type = getattr(QMetaType, "Type", None)
    if qmt_type is not None and isinstance(kind, qmt_type):
        if kind == QMetaType.Type.QString:
            return "string"
        if kind == QMetaType.Type.Int:
            return "int"
        if kind == QMetaType.Type.LongLong:
            return "longlong"
        if kind in (QMetaType.Type.Double, QMetaType.Type.Float):
            return "double"
        if kind == QMetaType.Type.Bool:
            return "bool"

    qvt_type = getattr(QVariant, "Type", None)
    if qvt_type is not None and isinstance(kind, qvt_type):
        if kind == QVariant.String:
            return "string"
        if kind == QVariant.Int:
            return "int"
        if kind == QVariant.LongLong:
            return "longlong"
        if kind == QVariant.Double:
            return "double"
        if kind == QVariant.Bool:
            return "bool"

    QgsMessageLog.logMessage(
        f"Unrecognized QgsField kind {kind!r}; falling back to 'string'.",
        LOG_TAG,
        Qgis.MessageLevel.Warning,
    )
    return "string"


def make_qgs_field(name: str, kind: object = "string") -> QgsField:
    """Construct a QgsField safely across QGIS 3.28-3.36 (QVariant) and 3.38+/4.x (QMetaType.Type)."""
    if name is None:
        raise ValueError("QgsField name must be non-empty.")
    field_name = str(name)
    if not field_name.strip():
        raise ValueError("QgsField name must be non-empty.")

    canonical = normalize_field_kind(kind)
    version_int = int(getattr(Qgis, "QGIS_VERSION_INT", 33400))

    if version_int >= QGIS_338_INT:
        qmt_map = {
            "string": QMetaType.Type.QString,
            "int": QMetaType.Type.Int,
            "longlong": QMetaType.Type.LongLong,
            "double": QMetaType.Type.Double,
            "bool": QMetaType.Type.Bool,
        }
        return QgsField(field_name, qmt_map[canonical])

    qvt_map = {
        "string": QVariant.String,
        "int": QVariant.Int,
        "longlong": QVariant.LongLong,
        "double": QVariant.Double,
        "bool": QVariant.Bool,
    }
    return QgsField(field_name, qvt_map[canonical])


def is_project_alive(project: object) -> bool:
    """Return True iff project is a live, non-deleted QgsProject instance."""
    if project is None or isinstance(project, bool) or not isinstance(project, QgsProject):
        return False
    try:
        return not sip.isdeleted(project)
    except TypeError:
        return False


def is_layer_alive(layer: object, project: Optional[QgsProject] = None) -> bool:
    """Return True iff layer is a live, non-deleted, valid QgsMapLayer (and registered if project given)."""
    if layer is None or isinstance(layer, bool):
        return False
    if not isinstance(layer, QgsMapLayer):
        return False
    try:
        if sip.isdeleted(layer):
            return False
    except TypeError:
        return False

    try:
        valid = bool(layer.isValid())
        layer_id = layer.id()
    except RuntimeError:
        return False

    if not valid:
        return False

    if project is not None:
        if not is_project_alive(project) or not isinstance(project, QgsProject):
            return False
        try:
            registered = project.mapLayer(layer_id)
        except (RuntimeError, TypeError):
            return False
        if registered is None:
            return False
        try:
            if sip.isdeleted(registered):
                return False
            if registered is not layer and registered.id() != layer_id:
                return False
        except (RuntimeError, TypeError):
            return False

    return True


def resolve_safe_export_dir(
    candidate_path: object,
    plugin_dir: str | Path,
    project: Optional[QgsProject] = None,
) -> Path:
    """Resolve a writable user export directory strictly outside plugin_dir (raw & symlink-resolved)."""
    plugin_raw = Path(plugin_dir).expanduser()
    plugin_abs = plugin_raw.absolute()
    plugin_res = plugin_raw.resolve(strict=False)

    def _is_inside_plugin(target: Path) -> bool:
        t_abs = target.expanduser().absolute()
        t_res = target.expanduser().resolve(strict=False)
        return t_abs.is_relative_to(plugin_abs) or t_res.is_relative_to(plugin_res)

    def _extract_candidate_dir(raw_val: object) -> Optional[Path]:
        if raw_val is None or isinstance(raw_val, bool):
            return None
        txt = str(raw_val).strip()
        if not txt or txt in {"SKIP_OUTPUT", "TEMPORARY_OUTPUT"}:
            return None
        cand = Path(txt).expanduser()
        if cand.exists():
            cand_dir = cand if cand.is_dir() else cand.parent
        else:
            cand_dir = cand.parent if cand.suffix.lower() in KNOWN_FILE_SUFFIXES else cand
        if _is_inside_plugin(cand_dir):
            return None
        return cand_dir.resolve(strict=False)

    resolved_cand = _extract_candidate_dir(candidate_path)
    if resolved_cand is not None:
        return resolved_cand

    if is_project_alive(project) and isinstance(project, QgsProject):
        home_str = ""
        file_str = ""
        try:
            home_str = str(project.homePath() or "").strip()
            file_str = str(project.fileName() or "").strip()
        except RuntimeError:
            home_str = ""
            file_str = ""

        if home_str:
            proj_home = Path(home_str).expanduser()
            if not _is_inside_plugin(proj_home):
                return proj_home.resolve(strict=False)

        if file_str:
            proj_parent = Path(file_str).expanduser().parent
            if not _is_inside_plugin(proj_parent):
                return proj_parent.resolve(strict=False)

    try:
        from qgis.PyQt.QtCore import QStandardPaths

        dl_str = str(
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation) or ""
        ).strip()
    except (ImportError, RuntimeError, TypeError):
        dl_str = ""

    if dl_str:
        dl_dir = Path(dl_str).expanduser()
        if dl_dir.is_dir() and not _is_inside_plugin(dl_dir):
            return dl_dir.resolve(strict=False)

    user_downloads = Path.home() / "Downloads"
    if user_downloads.is_dir() and not _is_inside_plugin(user_downloads):
        return user_downloads.resolve(strict=False)

    user_home = Path.home()
    if not _is_inside_plugin(user_home):
        return user_home.resolve(strict=False)

    return Path(tempfile.gettempdir()).resolve(strict=False)


def slugify_export_token(raw: str, fallback: str = "") -> str:
    """Sanitize a filename stem or suffix into a safe cross-platform ASCII/identifier token."""
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", str(raw or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return cleaned or fallback


def derive_dataset_export_stem(*raw_paths: str, fallback: str = "sensor_campaign") -> str:
    """Derive a clean, recognizable filename stem from the active measures/GNSS/KML input paths."""
    for raw_txt in raw_paths:
        if raw_txt and str(raw_txt).strip():
            stem = slugify_export_token(Path(str(raw_txt).strip()).stem)
            if stem:
                return stem[:64]
    return fallback


def format_suggested_export_path(base_dir: str | Path, stem: str, suffix: str, ext: str) -> str:
    """Format a Save-dialog default file path inside base_dir matching the active dataset stem."""
    clean_stem = slugify_export_token(stem, "sensor_campaign")
    clean_suf = slugify_export_token(suffix)
    clean_ext = str(ext or "").lstrip(".")
    fname = f"{clean_stem}_{clean_suf}.{clean_ext}" if clean_suf else f"{clean_stem}.{clean_ext}"
    return str(Path(base_dir) / fname)


def coerce_qgs_attribute(val: object, kind: str = "string") -> object:
    """Coerce a Python value to a QGIS attribute value without float-to-int truncation."""
    if val is None or val == NULL:
        return None

    canonical = normalize_field_kind(kind)

    if canonical == "double":
        if isinstance(val, bool):
            return None
        if isinstance(val, (int, float)):
            fval = float(val)
            return fval if math.isfinite(fval) else None
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                return None
            try:
                fval = float(stripped)
            except ValueError:
                return None
            return fval if math.isfinite(fval) else None
        return None

    if canonical in ("int", "longlong"):
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, int):
            return int(val)
        if isinstance(val, float):
            return int(round(val)) if math.isfinite(val) else None
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                return None
            try:
                return int(stripped)
            except ValueError:
                try:
                    fval = float(stripped)
                except ValueError:
                    return None
                return int(round(fval)) if math.isfinite(fval) else None
        return None

    if canonical == "bool":
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val) if math.isfinite(float(val)) else None
        if isinstance(val, str):
            low = val.strip().lower()
            if low in {"true", "1", "yes"}:
                return True
            if low in {"false", "0", "no"}:
                return False
        return None

    if isinstance(val, float) and not math.isfinite(val):
        return None
    return str(val)


def extract_gpkg_path(layer: object) -> Optional[Path]:
    """Return the GeoPackage file Path if layer is a live OGR .gpkg layer, else None."""
    if not is_layer_alive(layer) or not isinstance(layer, QgsMapLayer):
        return None
    if layer.providerType() != "ogr":
        return None
    raw_src = str(layer.source() or "").strip()
    if not raw_src:
        return None
    file_part = raw_src.split("|", 1)[0].strip()
    if not file_part or ".gpkg" not in file_part.lower():
        return None
    cand = Path(file_part).expanduser()
    if cand.suffix.lower() != ".gpkg":
        return None
    return cand


def ensure_gpkg_delete_journal_mode(gpkg_path: Path | str) -> bool:
    """Reset a GeoPackage SQLite header from WAL to DELETE journal mode for parallel OGR readers."""
    target = Path(gpkg_path).expanduser()
    if not target.is_file():
        return False
    try:
        conn = sqlite3.connect(str(target), timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=DELETE;")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        QgsMessageLog.logMessage(
            f"SQLite journal_mode=DELETE warning on {target.name}: {exc}",
            LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        return False
    return True


def save_layer_default_style(
    layer: Optional[QgsVectorLayer],
    style_name: str = "default",
    description: str = "",
) -> bool:
    """Persist a GeoPackage-backed QgsVectorLayer's current renderer to SQLite layer_styles."""
    if not is_layer_alive(layer) or not isinstance(layer, QgsVectorLayer):
        return False
    gpkg_file = extract_gpkg_path(layer)
    if gpkg_file is None:
        return False

    desc = description or f"BCH {layer.name()} Default Style"
    try:
        res = layer.saveStyleToDatabase(style_name, desc, True, "")
    except RuntimeError as exc:
        QgsMessageLog.logMessage(
            f"Failed saving default style for {layer.name()}: {exc}",
            LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        return False

    if isinstance(res, tuple):
        ok = bool(res[-1]) if len(res) >= 2 else (not bool(res[0]))
        err_msg = str(res[0]) if res else ""
    else:
        err_msg = str(res).strip()
        ok = err_msg == ""

    if not ok and err_msg:
        QgsMessageLog.logMessage(
            f"GeoPackage saveStyleToDatabase warning on {layer.name()}: {err_msg}",
            LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        return False

    if ok:
        ensure_gpkg_delete_journal_mode(gpkg_file)
        prov = layer.dataProvider()
        if prov is not None:
            prov.reloadData()

        gpkg_resolved = gpkg_file.resolve(strict=False)
        proj_inst = QgsProject.instance()
        if is_project_alive(proj_inst) and isinstance(proj_inst, QgsProject):
            for sibling in list(proj_inst.mapLayers().values()):
                if sibling is layer or not is_layer_alive(sibling):
                    continue
                sib_gpkg = extract_gpkg_path(sibling)
                if sib_gpkg is not None and sib_gpkg.resolve(strict=False) == gpkg_resolved:
                    sib_prov = sibling.dataProvider()
                    if sib_prov is not None:
                        sib_prov.reloadData()

    return ok


__all__ = [
    "ALIGN_BOTTOM",
    "ALIGN_CENTER",
    "ALIGN_HCENTER",
    "ALIGN_LEFT",
    "ALIGN_RIGHT",
    "ALIGN_TOP",
    "ALIGN_VCENTER",
    "ANTIALIASING",
    "BRUSH_NONE",
    "BRUSH_SOLID",
    "CAP_FLAT",
    "CAP_ROUND",
    "CAP_SQUARE",
    "FONT_BOLD",
    "FONT_DEMIBOLD",
    "FONT_NORMAL",
    "IMAGE_ARGB32",
    "IMAGE_ARGB32_PREMULTIPLIED",
    "JOIN_BEVEL",
    "JOIN_MITER",
    "JOIN_ROUND",
    "KEEP_ASPECT_RATIO",
    "KNOWN_FILE_SUFFIXES",
    "LOG_TAG",
    "PEN_DASH",
    "PEN_DASHDOT",
    "PEN_DOT",
    "PEN_NONE",
    "PEN_SOLID",
    "QAction",
    "QGIS_338_INT",
    "RENDER_ANTIALIASING",
    "RENDER_SMOOTH_PIXMAP",
    "RENDER_TEXT_ANTIALIASING",
    "SMOOTH_TRANSFORM",
    "TEXT_ANTIALIASING",
    "coerce_qgs_attribute",
    "derive_dataset_export_stem",
    "ensure_gpkg_delete_journal_mode",
    "extract_gpkg_path",
    "format_suggested_export_path",
    "is_layer_alive",
    "is_project_alive",
    "make_qgs_field",
    "normalize_field_kind",
    "resolve_safe_export_dir",
    "save_layer_default_style",
    "slugify_export_token",
]
