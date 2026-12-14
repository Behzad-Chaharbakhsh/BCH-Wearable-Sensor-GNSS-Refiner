# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless, Modeler-ready QGIS Processing algorithms for trajectory reconstruction & publication."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import replace as dc_replace
from decimal import Decimal
import importlib
import json
import math
import os
from pathlib import Path
from typing import Callable, Optional, Sequence

import numpy as np
from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsExpression,
    QgsExpressionContext,
    QgsFeature,
    QgsFeatureRequest,
    QgsFeatureSink,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsLayoutExporter,
    QgsLayoutItemLabel,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsLayoutItemScaleBar,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsMapLayer,
    QgsPointXY,
    QgsPrintLayout,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingFeatureSourceDefinition,
    QgsProcessingFeedback,
    QgsProcessingOutputLayerDefinition,
    QgsProcessingOutputNumber,
    QgsProcessingOutputString,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFile,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterString,
    QgsProject,
    QgsProperty,
    QgsRectangle,
    QgsStyle,
    QgsUnitTypes,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QMetaType, QSize, QVariant
from qgis.PyQt.QtGui import QIcon

from ..analytics import CHART_THEMES, export_chart, generate_html_report
from ..core import (
    CrossValidator,
    EngineOptions,
    MergeDiagnostics,
    MergeEngine,
    MergeResult,
    ValidationReport,
    load_measures_csv,
    load_positions_file,
    write_merged_csv,
)
from ..core.geodesy import (
    CHI2_2D_95_SCALE,
    is_valid_lon_lat,
    split_antimeridian_linestring,
    uncertainty_ellipse_polygons,
)
from ..core.io_handlers import build_field_order
from ..core.models import (
    MERGED_LEADING_FIELDS,
    MERGED_METADATA_FIELDS,
    MERGED_TRAILING_FIELDS,
)

INTERPOLATION_METHODS: list[str] = [
    "auto_hybrid",
    "offline_hmm_network",
    "online_osrm_network",
    "turn_damped_pchip",
    "kalman_rts",
    "corridor_metro",
    "linear_baseline",
]

CV_METHODS: list[str] = [
    "auto_hybrid",
    "offline_hmm_network",
    "online_osrm_network",
    "turn_damped_pchip",
    "kalman_rts",
    "corridor_metro",
    "linear_baseline",
    "legacy_nearest",
]

CV_HOLDOUT_MODES: list[str] = [
    "loocv",
    "block_60s",
    "block_180s",
    "block_300s",
]

SURFACE_MODES: list[str] = [
    "hex_grid",
    "dwell_hubs",
    "none",
]

SURFACE_MODE_ALIASES: dict[str, str] = {
    "hex": "hex_grid",
    "hexagonal": "hex_grid",
    "hexagon": "hex_grid",
    "spatial_hex_grid": "hex_grid",
    "corridor": "dwell_hubs",
    "corridor_ribbon": "dwell_hubs",
    "street_corridor": "dwell_hubs",
    "ribbon": "dwell_hubs",
    "extruded_25d": "dwell_hubs",
    "columns_25d": "dwell_hubs",
    "2.5d": "dwell_hubs",
    "25d": "dwell_hubs",
    "2.5d_columns": "dwell_hubs",
    "dwell_columns_25d": "dwell_hubs",
    "extruded_columns": "dwell_hubs",
    "columns": "dwell_hubs",
    "stationary_hubs": "dwell_hubs",
    "hub_rings": "dwell_hubs",
    "off": "none",
    "disabled": "none",
}

COLOR_RAMPS: list[str] = [
    "Viridis",
    "Cividis",
    "Inferno",
    "Magma",
    "Plasma",
    "Turbo",
    "YlOrRd",
    "Spectral",
    "RdYlBu",
    "Spectral (Reversed)",
    "RdYlBu (Reversed)",
    "Mako",
]

COLOR_RAMP_ALIASES: dict[str, str] = {
    "spectral_reversed": "Spectral (Reversed)",
    "rdylbu_reversed": "RdYlBu (Reversed)",
}

CHART_THEME_ALIASES: dict[str, str] = {
    t.lower().replace(" ", "_"): t for t in CHART_THEMES
}

FALLBACK_BASEMAP_PRESETS: list[str] = [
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

FORBIDDEN_BASEMAP_TOKENS: tuple[str, ...] = (
    "google",
    "carto",
    "cartocdn",
    "bing",
    "mapbox",
    "stadia",
)

BASEMAP_PRESET_ALIASES: dict[str, str] = {
    "positron": "Positron Light (OSM Street-Level)",
    "positron light": "Positron Light (OSM Street-Level)",
    "dark matter": "Dark Matter (OSM Street-Level Dark)",
    "osm dark": "Dark Matter (OSM Street-Level Dark)",
    "osm": "OpenStreetMap Standard",
    "osm standard": "OpenStreetMap Standard",
    "openstreetmap": "OpenStreetMap Standard",
    "openstreetmap standard": "OpenStreetMap Standard",
    "esri light": "Esri World Light Gray Canvas",
    "esri light gray": "Esri World Light Gray Canvas",
    "esri light grey": "Esri World Light Gray Canvas",
    "esri world light gray": "Esri World Light Gray Canvas",
    "esri world light gray canvas": "Esri World Light Gray Canvas",
    "esri dark": "Esri World Dark Gray Canvas",
    "esri dark gray": "Esri World Dark Gray Canvas",
    "esri dark grey": "Esri World Dark Gray Canvas",
    "esri world dark gray": "Esri World Dark Gray Canvas",
    "esri world dark gray canvas": "Esri World Dark Gray Canvas",
    "esri topo": "Esri World Topographic Map",
    "esri topographic": "Esri World Topographic Map",
    "esri world topo": "Esri World Topographic Map",
    "esri world topographic map": "Esri World Topographic Map",
    "esri imagery": "Esri World Imagery",
    "esri satellite": "Esri World Imagery",
    "esri world imagery": "Esri World Imagery",
    "esri world imagery (satellite)": "Esri World Imagery",
    "opentopomap": "OpenTopoMap",
    "open topo map": "OpenTopoMap",
    "offline": "Offline Clean Graticule",
    "offline graticule": "Offline Clean Graticule",
    "offline clean graticule": "Offline Clean Graticule",
    "offline clean graticule (no web tiles)": "Offline Clean Graticule",
    "graticule": "Offline Clean Graticule",
    "none": "Offline Clean Graticule",
}


def make_qgs_field(name: str, kind: str) -> QgsField:
    """Construct QgsField across QGIS 3.28-3.36 (QVariant) and QGIS 3.38+/4.x (QMetaType)."""
    norm_kind = kind.strip().lower()
    if Qgis.QGIS_VERSION_INT >= 33800:
        qmt_map = {
            "string": QMetaType.Type.QString,
            "int": QMetaType.Type.Int,
            "longlong": QMetaType.Type.LongLong,
            "double": QMetaType.Type.Double,
            "bool": QMetaType.Type.Bool,
        }
        return QgsField(str(name), qmt_map.get(norm_kind, QMetaType.Type.QString))
    qvt_map = {
        "string": QVariant.String,
        "int": QVariant.Int,
        "longlong": QVariant.LongLong,
        "double": QVariant.Double,
        "bool": QVariant.Bool,
    }
    return QgsField(str(name), qvt_map.get(norm_kind, QVariant.String))


MAX_PARAM_CONTAINER_DEPTH = 32
MAX_PARAM_CONTAINER_ITEMS = 10000
MAX_PARAM_QVARIANT_EXPANSION_NODES = 10000
MAX_ENUM_MULTI_ITEMS = 256

_SAFE_QVARIANT_TYPENAMES: frozenset[str] = frozenset(
    {"int", "uint", "qlonglong", "qulonglong", "double", "float", "bool", "QString"}
)
_SCALAR_NUM_QVARIANT_TYPENAMES: frozenset[str] = frozenset(
    {"int", "uint", "qlonglong", "qulonglong", "double", "float", "QString"}
)
_EXACT_SAFE_PRIMITIVE_TYPES: tuple[type, ...] = (bool, int, float, complex, str, bytes, bytearray)
_REJECTED_NUMERIC_TYPES: tuple[type, ...] = (bool, np.bool_, complex, np.complexfloating)

_PROP_TYPE_OWNER = (
    getattr(QgsProperty, "Type", None)
    or getattr(QgsProperty, "PropertyType", None)
    or getattr(Qgis, "PropertyType", None)
    or QgsProperty
)
_PROP_INVALID: int = int(getattr(_PROP_TYPE_OWNER, "InvalidProperty", 0))
_PROP_STATIC: int = int(getattr(_PROP_TYPE_OWNER, "StaticProperty", 1))
_PROP_FIELD: int = int(getattr(_PROP_TYPE_OWNER, "FieldBasedProperty", 2))
_PROP_EXPRESSION: int = int(getattr(_PROP_TYPE_OWNER, "ExpressionBasedProperty", 3))


def _unwrap_safe_qvariant(val: object) -> object:
    """Unwrap null or safe-scalar QVariant to None or plain Python scalar without touching unsafe pointers."""
    if not isinstance(val, QVariant):
        return val
    if type(val) is not QVariant:
        return val
    try:
        if sip.isdeleted(val):
            return val
        tname = QVariant.typeName(val)
        if QVariant.isNull(val):
            if tname is None or tname in _SAFE_QVARIANT_TYPENAMES:
                return None
            return val
        if tname in _SAFE_QVARIANT_TYPENAMES:
            unwrapped = QVariant.value(val)
            if isinstance(unwrapped, QVariant) and QVariant.isNull(unwrapped):
                return None
            return unwrapped
    except Exception:
        return val
    return val


def _is_ascii_digits(tok: object, max_len: int = 9) -> bool:
    """Return True iff tok is an exact bounded ASCII base-10 digit str ('0'..'9')."""
    return type(tok) is str and 0 < len(tok) <= max_len and tok.isascii() and tok.isdecimal()


def _is_accepted_numeric_input(val: object) -> bool:
    """Return True iff val is an exact int/float/Decimal/str or genuine numpy integer/floating scalar."""
    if isinstance(val, _REJECTED_NUMERIC_TYPES):
        return False
    if type(val) in (int, float, Decimal, str):
        return True
    return isinstance(val, (np.integer, np.floating)) and type(val).__module__ == "numpy"


def _is_non_string_container(val: object) -> bool:
    """Return True if val is a Mapping, np.ndarray, or non-string/bytes/PathLike Iterable."""
    try:
        if type(val) in (str, bytes, bytearray):
            return False
        if isinstance(val, (str, bytes, bytearray, os.PathLike)):
            return False
        return isinstance(val, (Mapping, Collection, Iterable, np.ndarray))
    except Exception:
        return True


def _safe_param_repr(val: object) -> str:
    """Format a parameter value safely without invoking user-overridden __repr__/__str__/__fspath__."""
    try:
        if val is None or type(val) is bool:
            return repr(val)
        if type(val) is int:
            return repr(val) if val.bit_length() <= 512 else f"<int bit_length={val.bit_length()}>"
        if type(val) is float or type(val) is complex:
            return repr(val)
        if type(val).__module__ == "numpy":
            if isinstance(val, np.bool_):
                return f"np.bool_({bool(val)!r})"
            if isinstance(val, np.integer):
                ival = int(val)
                return repr(ival) if ival.bit_length() <= 512 else f"<{type(val).__name__}>"
            if isinstance(val, np.floating):
                return repr(float(val))
            if isinstance(val, np.complexfloating):
                return repr(complex(val))
        if type(val) is Decimal:
            s_dec = Decimal.__str__(val)
            return repr(s_dec if len(s_dec) <= 120 else s_dec[:120] + "...")
        if type(val) is str:
            return repr(val if len(val) <= 160 else val[:160] + "...")
        if isinstance(val, str):
            plain_s = str.__str__(val)
            clipped = plain_s if len(plain_s) <= 80 else plain_s[:80] + "..."
            return f"<{type(val).__name__} {clipped!r}>"
        if type(val) in (bytes, bytearray):
            prefix = bytes(val[:64])
            return repr(prefix) + ("..." if len(val) > 64 else "")
        if isinstance(val, os.PathLike):
            fsp = os.fspath(val)
            if type(fsp) is str:
                return repr(fsp if len(fsp) <= 160 else fsp[:160] + "...")
            if type(fsp) is bytes:
                prefix_b = fsp[:64]
                return repr(prefix_b) + ("..." if len(fsp) > 64 else "")
            return f"<{type(val).__name__}>"
        return f"<{type(val).__name__}>"
    except Exception:
        return f"<{type(val).__name__}>"


def _coerce_str_pathlike(val: object) -> tuple[bool, object]:
    """Convert os.PathLike to plain str, rejecting bytes, str subclasses, and raising __fspath__."""
    if type(val) is str:
        return True, val
    if isinstance(val, str):
        return False, val
    try:
        is_pl = isinstance(val, os.PathLike)
    except Exception:
        return False, val
    if is_pl:
        try:
            fsp = os.fspath(val)  # type: ignore[arg-type]
        except Exception:
            return False, val
        if type(fsp) is not str:
            return False, val
        return True, fsp
    return True, val


def _parse_strict_bool_token(val: object) -> Optional[bool]:
    """Parse strict boolean values, returning None on arbitrary strings, NaNs, or custom subclasses."""
    if type(val) is bool:
        return val
    if isinstance(val, np.bool_) and type(val).__module__ == "numpy":
        return bool(val)
    if type(val) is int:
        return bool(val) if val in (0, 1) else None
    if (
        isinstance(val, np.integer)
        and not isinstance(val, (bool, np.bool_))
        and type(val).__module__ == "numpy"
    ):
        ival = int(val)
        return bool(ival) if ival in (0, 1) else None
    if type(val) is str:
        low = val.strip().lower()
        if low in {"true", "1", "yes", "t", "on"}:
            return True
        if low in {"false", "0", "no", "f", "off"}:
            return False
    return None


def _is_unsafe_qgs_property(prop: object) -> bool:
    """Return True if QgsProperty is deleted, subclassed, or wraps a non-scalar static QVariant.

    NEVER calls prop.staticValue() (which segfaults on dangling QObject* QVariants).
    Uses C++ QgsProperty::toVariant() + valueAsString() in O(1) without unwrapping mStaticValue.
    """
    if type(prop) is not QgsProperty:
        return True
    try:
        if sip.isdeleted(prop):
            return True
        if int(prop.propertyType()) == _PROP_STATIC:
            tv = prop.toVariant()
            if not isinstance(tv, Mapping):
                return True
            raw_s = tv.get("val")
            if type(raw_s) is str:
                return False
            _, ok_s = prop.valueAsString(QgsExpressionContext(), "")
            return bool(ok_s)
        return False
    except Exception:
        return True


def _is_deleted_qgis_wrapper(
    val: object,
    _ancestors: Optional[set[int]] = None,
    _safe_depths: Optional[dict[int, int]] = None,
    _keepalive: Optional[list[object]] = None,
    _depth: int = 0,
) -> bool:
    """Return True if val is or contains a deleted SIP wrapper, unsafe QVariant/QgsProperty, cycle, or depth > 32."""
    try:
        if _depth > MAX_PARAM_CONTAINER_DEPTH:
            return True
        if val is None or type(val) in _EXACT_SAFE_PRIMITIVE_TYPES or type(val) is Decimal:
            return False
        if isinstance(val, np.generic) and type(val).__module__ == "numpy":
            return False
        if isinstance(val, sip.simplewrapper):
            try:
                if sip.isdeleted(val):
                    return True
            except Exception:
                return True
            if isinstance(val, QVariant):
                if type(val) is not QVariant:
                    return True
                tname = QVariant.typeName(val)
                if QVariant.isNull(val) and (tname is None or tname in _SAFE_QVARIANT_TYPENAMES):
                    return False
                return tname not in _SAFE_QVARIANT_TYPENAMES
            if isinstance(val, QgsProperty):
                return _is_unsafe_qgs_property(val)
            return isinstance(val, Iterator)
        if isinstance(val, Iterator):
            return True
        if isinstance(val, (int, float, complex, str, bytes, bytearray, Decimal)):
            return True

        ancestors = _ancestors if _ancestors is not None else set()
        safe_depths = _safe_depths if _safe_depths is not None else {}
        keepalive = _keepalive if _keepalive is not None else []

        obj_id = id(val)
        if obj_id in ancestors:
            return True
        prev_safe_depth = safe_depths.get(obj_id)
        if prev_safe_depth is not None and _depth <= prev_safe_depth:
            return False

        if isinstance(val, np.ndarray):
            if val.ndim > MAX_PARAM_CONTAINER_DEPTH or val.size > MAX_PARAM_CONTAINER_ITEMS:
                return True
            if val.dtype != object:
                return False
            ancestors.add(obj_id)
            try:
                next_depth = _depth + max(1, int(val.ndim))
                if next_depth - 1 > MAX_PARAM_CONTAINER_DEPTH:
                    return True
                for item in val.flat:
                    if _is_deleted_qgis_wrapper(item, ancestors, safe_depths, keepalive, next_depth):
                        return True
            except Exception:
                return True
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            safe_depths[obj_id] = max(_depth, prev_safe_depth if prev_safe_depth is not None else -1)
            return False

        if isinstance(val, Mapping):
            ancestors.add(obj_id)
            try:
                if len(val) > MAX_PARAM_CONTAINER_ITEMS:
                    return True
                for count, (k, v) in enumerate(val.items(), start=1):
                    if count > MAX_PARAM_CONTAINER_ITEMS:
                        return True
                    if _is_deleted_qgis_wrapper(k, ancestors, safe_depths, keepalive, _depth + 1) or (
                        _is_deleted_qgis_wrapper(v, ancestors, safe_depths, keepalive, _depth + 1)
                    ):
                        return True
            except Exception:
                return True
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            safe_depths[obj_id] = max(_depth, prev_safe_depth if prev_safe_depth is not None else -1)
            return False

        if isinstance(val, Iterable):
            if not isinstance(val, Collection):
                return True
            ancestors.add(obj_id)
            try:
                if len(val) > MAX_PARAM_CONTAINER_ITEMS:
                    return True
                for count, item in enumerate(val, start=1):
                    if count > MAX_PARAM_CONTAINER_ITEMS:
                        return True
                    if _is_deleted_qgis_wrapper(item, ancestors, safe_depths, keepalive, _depth + 1):
                        return True
            except Exception:
                return True
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            safe_depths[obj_id] = max(_depth, prev_safe_depth if prev_safe_depth is not None else -1)
            return False

        try:
            inst_dict = object.__getattribute__(val, "__dict__")
        except AttributeError:
            inst_dict = None
        except Exception:
            return True
        if isinstance(inst_dict, Mapping) and inst_dict:
            ancestors.add(obj_id)
            try:
                if len(inst_dict) > MAX_PARAM_CONTAINER_ITEMS:
                    return True
                for count, attr_v in enumerate(inst_dict.values(), start=1):
                    if count > MAX_PARAM_CONTAINER_ITEMS:
                        return True
                    if _is_deleted_qgis_wrapper(attr_v, ancestors, safe_depths, keepalive, _depth + 1):
                        return True
            except Exception:
                return True
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            safe_depths[obj_id] = max(_depth, prev_safe_depth if prev_safe_depth is not None else -1)

        return False
    except Exception:
        return True


_has_unsafe_qgis_param_value = _is_deleted_qgis_wrapper


def _expanded_qvariant_nodes(
    val: object,
    rem_budget: int,
    ancestors: set[int],
    memo: dict[int, int],
    keepalive: list[object],
    depth: int = 0,
) -> int:
    """Return exact unmemoized container-expansion node count if <= rem_budget, else > rem_budget."""
    try:
        if rem_budget < 1 or depth > MAX_PARAM_CONTAINER_DEPTH:
            return rem_budget + 1
        if val is None or type(val) in _EXACT_SAFE_PRIMITIVE_TYPES or type(val) is Decimal:
            return 1
        if isinstance(val, np.generic) and type(val).__module__ == "numpy":
            return 1
        if isinstance(val, (int, float, complex, str, bytes, bytearray, Decimal)):
            return rem_budget + 1
        if isinstance(val, os.PathLike) and not isinstance(val, (Mapping, Collection, Iterable, np.ndarray)):
            return 1
        if isinstance(val, sip.simplewrapper):
            try:
                if sip.isdeleted(val):
                    return rem_budget + 1
            except Exception:
                return rem_budget + 1
            if isinstance(val, QVariant):
                if type(val) is not QVariant:
                    return rem_budget + 1
                tname = QVariant.typeName(val)
                if QVariant.isNull(val) and (tname is None or tname in _SAFE_QVARIANT_TYPENAMES):
                    return 1
                return 1 if tname in _SAFE_QVARIANT_TYPENAMES else rem_budget + 1
            if isinstance(val, QgsProperty):
                return rem_budget + 1 if _is_unsafe_qgs_property(val) else 1
            return rem_budget + 1 if isinstance(val, Iterator) else 1
        if isinstance(val, Iterator):
            return rem_budget + 1

        obj_id = id(val)
        if obj_id in ancestors:
            return rem_budget + 1
        cached = memo.get(obj_id)
        if cached is not None:
            return cached if cached <= rem_budget else rem_budget + 1

        if isinstance(val, np.ndarray):
            ndim = int(val.ndim)
            arr_size = int(val.size)
            if ndim > MAX_PARAM_CONTAINER_DEPTH or 1 + arr_size > rem_budget:
                return rem_budget + 1
            if val.dtype != object:
                total = 1 + arr_size
                keepalive.append(val)
                memo[obj_id] = total
                return total
            next_depth = depth + max(1, ndim)
            if next_depth - 1 > MAX_PARAM_CONTAINER_DEPTH:
                return rem_budget + 1
            ancestors.add(obj_id)
            try:
                total = 1
                for item in val.flat:
                    total += _expanded_qvariant_nodes(
                        item, rem_budget - total, ancestors, memo, keepalive, next_depth
                    )
                    if total > rem_budget:
                        return rem_budget + 1
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            memo[obj_id] = total
            return total

        if isinstance(val, Mapping):
            ancestors.add(obj_id)
            try:
                if len(val) > rem_budget:
                    return rem_budget + 1
                total = 1
                for k, v in val.items():
                    total += _expanded_qvariant_nodes(
                        k, rem_budget - total, ancestors, memo, keepalive, depth + 1
                    )
                    if total > rem_budget:
                        return rem_budget + 1
                    total += _expanded_qvariant_nodes(
                        v, rem_budget - total, ancestors, memo, keepalive, depth + 1
                    )
                    if total > rem_budget:
                        return rem_budget + 1
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            memo[obj_id] = total
            return total

        if isinstance(val, Iterable) and not isinstance(val, (str, bytes, bytearray, os.PathLike)):
            if not isinstance(val, Collection):
                return rem_budget + 1
            ancestors.add(obj_id)
            try:
                if len(val) > rem_budget:
                    return rem_budget + 1
                total = 1
                for item in val:
                    total += _expanded_qvariant_nodes(
                        item, rem_budget - total, ancestors, memo, keepalive, depth + 1
                    )
                    if total > rem_budget:
                        return rem_budget + 1
            finally:
                ancestors.discard(obj_id)
            keepalive.append(val)
            memo[obj_id] = total
            return total

        return 1
    except Exception:
        return rem_budget + 1


def _exceeds_qvariant_expansion_budget(
    val: object,
    max_nodes: int = MAX_PARAM_QVARIANT_EXPANSION_NODES,
) -> bool:
    """Return True if unmemoized by-value container expansion of val exceeds max_nodes."""
    if max_nodes < 1:
        return True
    ancestors: set[int] = set()
    memo: dict[int, int] = {}
    keepalive: list[object] = []
    return _expanded_qvariant_nodes(val, max_nodes, ancestors, memo, keepalive, 0) > max_nodes


def _check_entries_expansion_budget(
    entries: Sequence[tuple[str, object]],
    max_nodes: int = MAX_PARAM_QVARIANT_EXPANSION_NODES,
) -> tuple[bool, Optional[str]]:
    """Verify cumulative unmemoized QVariant expansion across materialized (key, val) pairs."""
    if max_nodes < 1:
        return False, entries[0][0] if entries else None
    ancestors: set[int] = set()
    memo: dict[int, int] = {}
    keepalive: list[object] = []
    total = 1
    for key, val in entries:
        total += 1
        if total > max_nodes:
            return False, key
        val_nodes = _expanded_qvariant_nodes(val, max_nodes - total, ancestors, memo, keepalive, 1)
        total += val_nodes
        if total > max_nodes:
            return False, key
    return True, None


def _copy_param_meta_and_flags(src: object, dst: object) -> None:
    """Copy flags, metadata, and help text across cloned QgsProcessingParameterDefinition instances."""
    try:
        dst.setFlags(src.flags())  # type: ignore[attr-defined]
        meta = src.metadata()  # type: ignore[attr-defined]
        if meta:
            dst.setMetadata(dict(meta))  # type: ignore[attr-defined]
        hlp = src.help()  # type: ignore[attr-defined]
        if hlp:
            dst.setHelp(hlp)  # type: ignore[attr-defined]
    except Exception:
        return None


def _is_invalid_context(context: object) -> bool:
    """Return True if context is non-None and either not a QgsProcessingContext or SIP-deleted."""
    if context is None:
        return False
    if not isinstance(context, QgsProcessingContext):
        return True
    return _is_deleted_qgis_wrapper(context)


def _safe_expr_context(context: Optional[QgsProcessingContext]) -> QgsExpressionContext:
    """Extract QgsExpressionContext from context safely, falling back to an empty QgsExpressionContext."""
    if isinstance(context, QgsProcessingContext) and not _is_deleted_qgis_wrapper(context):
        try:
            exp_ctx = context.expressionContext()
            if isinstance(exp_ctx, QgsExpressionContext) and not sip.isdeleted(exp_ctx):
                return exp_ctx
        except Exception:
            return QgsExpressionContext()
    return QgsExpressionContext()


def _resolve_qgs_property_number(
    prop: QgsProperty,
    context: Optional[QgsProcessingContext],
) -> tuple[bool, float]:
    """Validate and evaluate QgsProperty for numeric parameters without calling staticValue()."""
    try:
        if _is_unsafe_qgs_property(prop) or not prop.isActive():
            return False, float("nan")
        ptype = int(prop.propertyType())
        if ptype == _PROP_STATIC:
            tv = prop.toVariant()
            raw_s = tv.get("val") if isinstance(tv, Mapping) else None
            if type(raw_s) is not str:
                return False, float("nan")
            expr = prop.asExpression().strip()
            if not expr or expr.upper() in {"TRUE", "FALSE", "NULL"}:
                return False, float("nan")
            stripped = raw_s.strip()
            if not stripped:
                return False, float("nan")
            fval = float(stripped)
            return (True, fval) if math.isfinite(fval) else (False, float("nan"))
        if ptype == _PROP_EXPRESSION:
            expr_str = prop.expressionString().strip()
            if not expr_str or expr_str.upper() in {"TRUE", "FALSE", "NULL"}:
                return False, float("nan")
            if QgsExpression(expr_str).hasParserError():
                return False, float("nan")
            exp_ctx = _safe_expr_context(context)
            s_eval, ok_s = prop.valueAsString(exp_ctx, "")
            if not ok_s or s_eval.strip().lower() in {"", "true", "false", "null"}:
                return False, float("nan")
            fval, ok_d = prop.valueAsDouble(exp_ctx, float("nan"))
            if not ok_d or not math.isfinite(fval):
                return False, float("nan")
            return True, float(fval)
        return False, float("nan")
    except Exception:
        return False, float("nan")


def _resolve_qgs_property_bool(
    prop: QgsProperty,
    context: Optional[QgsProcessingContext],
) -> Optional[bool]:
    """Validate and evaluate QgsProperty for boolean parameters without calling staticValue()."""
    try:
        if _is_unsafe_qgs_property(prop) or not prop.isActive():
            return None
        ptype = int(prop.propertyType())
        if ptype == _PROP_STATIC:
            tv = prop.toVariant()
            raw_s = tv.get("val") if isinstance(tv, Mapping) else None
            if type(raw_s) is not str:
                return None
            expr = prop.asExpression().strip()
            if expr.upper() == "TRUE":
                return True
            if expr.upper() == "FALSE":
                return False
            if expr in {"1", "0"}:
                return expr == "1"
            if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
                return _parse_strict_bool_token(raw_s)
            return None
        if ptype == _PROP_EXPRESSION:
            expr_str = prop.expressionString().strip()
            if not expr_str or QgsExpression(expr_str).hasParserError():
                return None
            exp_ctx = _safe_expr_context(context)
            s_eval, ok_s = prop.valueAsString(exp_ctx, "")
            if not ok_s:
                return None
            return _parse_strict_bool_token(s_eval)
        return None
    except Exception:
        return None


def _resolve_qgs_property_str(
    prop: QgsProperty,
    context: Optional[QgsProcessingContext],
) -> tuple[bool, Optional[str]]:
    """Validate and resolve QgsProperty for string/file/sink/source parameters without staticValue()."""
    try:
        if _is_unsafe_qgs_property(prop) or not prop.isActive():
            return False, None
        ptype = int(prop.propertyType())
        if ptype == _PROP_STATIC:
            tv = prop.toVariant()
            raw_s = tv.get("val") if isinstance(tv, Mapping) else None
            if type(raw_s) is not str:
                return True, None
            expr = prop.asExpression().strip()
            if not (expr.startswith("'") and expr.endswith("'") and len(expr) >= 2):
                return False, None
            return True, raw_s
        if ptype == _PROP_EXPRESSION:
            expr_str = prop.expressionString().strip()
            if not expr_str:
                return False, None
            qexpr = QgsExpression(expr_str)
            if qexpr.hasParserError():
                return False, None
            exp_ctx = _safe_expr_context(context)
            s_eval, ok_s = prop.valueAsString(exp_ctx, "")
            if not ok_s:
                _ = qexpr.evaluate(exp_ctx)
                if qexpr.hasEvalError():
                    return False, None
                return True, None
            return True, s_eval
        return False, None
    except Exception:
        return False, None


def _is_acceptable_qgs_property_for_str(
    prop: QgsProperty,
    context: Optional[QgsProcessingContext],
    is_optional: bool,
    allow_empty_when_required: bool = False,
) -> bool:
    """Validate QgsProperty for string/file/sink/source parameters without calling staticValue()."""
    ok_prop, s_val = _resolve_qgs_property_str(prop, context)
    if not ok_prop:
        return False
    if s_val is None:
        return bool(is_optional or allow_empty_when_required)
    if not s_val.strip() and not (is_optional or allow_empty_when_required):
        return False
    return True


class FlexibleEnumParameter(QgsProcessingParameterEnum):
    """QgsProcessingParameterEnum accepting both integer indices and canonical/alias string names."""

    def __init__(
        self,
        name: str,
        description: str = "",
        options: Optional[Sequence[str]] = None,
        allowMultiple: bool = False,
        defaultValue: object = None,
        optional: bool = False,
        aliases: Optional[dict[str, str]] = None,
        custom_validator: Optional[Callable[[str], bool]] = None,
    ) -> None:
        super().__init__(
            name,
            description,
            list(options or []),
            allowMultiple,
            defaultValue,
            optional,
        )
        self._aliases: dict[str, str] = {k.strip().lower(): v for k, v in (aliases or {}).items()}
        self._custom_validator = custom_validator

    def clone(self) -> "FlexibleEnumParameter":
        cloned = FlexibleEnumParameter(
            self.name(),
            self.description(),
            list(self.options()),
            self.allowMultiple(),
            self.defaultValue(),
            bool(self.flags() & QgsProcessingParameterEnum.Flag.FlagOptional),
            aliases=dict(self._aliases),
            custom_validator=self._custom_validator,
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def _is_single_token_valid(self, item: object) -> bool:
        if isinstance(item, (bool, np.bool_)):
            return False
        opts = list(self.options())
        opts_lower = {o.strip().lower() for o in opts}
        if type(item) is int or (isinstance(item, np.integer) and type(item).__module__ == "numpy"):
            return 0 <= int(item) < len(opts)
        if type(item) is str:
            tok = item.strip()
            if not tok:
                return False
            low = tok.lower()
            if low in opts_lower or low in self._aliases:
                return True
            if _is_ascii_digits(tok) and 0 <= int(tok) < len(opts):
                return True
            if self._custom_validator is not None and self._custom_validator(tok):
                return True
        return False

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if (
                _is_deleted_qgis_wrapper(value)
                or _exceeds_qvariant_expansion_budget(value)
                or _is_invalid_context(context)
            ):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if isinstance(
                value,
                (
                    Mapping,
                    np.ndarray,
                    bytes,
                    bytearray,
                    os.PathLike,
                    bool,
                    np.bool_,
                    float,
                    np.floating,
                    complex,
                    np.complexfloating,
                ),
            ):
                return False
            is_opt = bool(self.flags() & QgsProcessingParameterEnum.Flag.FlagOptional)
            if value is None:
                return is_opt or (self.defaultValue() is not None)
            if self.allowMultiple():
                if type(value) is str:
                    if not value.strip():
                        return is_opt
                    parts = [p.strip() for p in value.split(",") if p.strip()]
                    return 0 < len(parts) <= MAX_ENUM_MULTI_ITEMS and all(
                        self._is_single_token_valid(p) for p in parts
                    )
                if type(value) is int or (isinstance(value, np.integer) and type(value).__module__ == "numpy"):
                    return self._is_single_token_valid(int(value))
                if isinstance(value, Collection) and not isinstance(
                    value, (str, bytes, bytearray, Mapping, Iterator)
                ):
                    if len(value) > MAX_ENUM_MULTI_ITEMS:
                        return False
                    count = 0
                    for raw_x in value:
                        count += 1
                        if count > MAX_ENUM_MULTI_ITEMS:
                            return False
                        x = _unwrap_safe_qvariant(raw_x)
                        if x is None or isinstance(x, (QVariant, bool, np.bool_)):
                            return False
                        if not (
                            type(x) in (int, str)
                            or (isinstance(x, np.integer) and type(x).__module__ == "numpy")
                        ):
                            return False
                        if not self._is_single_token_valid(x):
                            return False
                    return is_opt if count == 0 else True
                return False
            if _is_non_string_container(value):
                return False
            if isinstance(value, str) and type(value) is not str:
                return False
            if type(value) is str and not value.strip():
                return is_opt
            return self._is_single_token_valid(value)
        except Exception:
            return False


class FlexibleNumberParameter(QgsProcessingParameterNumber):
    """QgsProcessingParameterNumber guarding deleted SIP wrappers, DAGs, iterators, NaN/Inf, Overflow, and bool."""

    def clone(self) -> "FlexibleNumberParameter":
        cloned = FlexibleNumberParameter(
            self.name(),
            self.description(),
            type=self.dataType(),
            defaultValue=self.defaultValue(),
            optional=bool(self.flags() & QgsProcessingParameterNumber.Flag.FlagOptional),
            minValue=self.minimum(),
            maxValue=self.maximum(),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value) or isinstance(value, _REJECTED_NUMERIC_TYPES):
                return False
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            is_int_type = self.dataType() == QgsProcessingParameterNumber.Type.Integer
            if isinstance(value, QgsProperty):
                ok_prop, fval = _resolve_qgs_property_number(value, context)
                if not ok_prop or not math.isfinite(fval):
                    return False
                if is_int_type and not fval.is_integer():
                    return False
            else:
                if not _is_accepted_numeric_input(value):
                    return False
                if type(value) is Decimal and not value.is_finite():
                    return False
                if type(value) is str:
                    stripped = value.strip()
                    if not stripped:
                        return bool(self.flags() & QgsProcessingParameterNumber.Flag.FlagOptional)
                    raw_to_parse: object = stripped
                else:
                    raw_to_parse = value
                fval = float(raw_to_parse)  # type: ignore[arg-type]
                if not math.isfinite(fval):
                    return False
                if is_int_type:
                    if not fval.is_integer():
                        return False
                    if isinstance(value, (int, np.integer)) and int(fval) != int(value):
                        return False
            min_v = self.minimum()
            if min_v is not None and math.isfinite(float(min_v)) and fval < float(min_v):
                return False
            max_v = self.maximum()
            if max_v is not None and math.isfinite(float(max_v)) and fval > float(max_v):
                return False
            coerced: object = int(fval) if is_int_type else fval
            return bool(super().checkValueIsAcceptable(coerced, context))
        except Exception:
            return False


class FlexibleBooleanParameter(QgsProcessingParameterBoolean):
    """QgsProcessingParameterBoolean guarding deleted SIP wrappers, DAGs, iterators, and non-booleans."""

    def clone(self) -> "FlexibleBooleanParameter":
        cloned = FlexibleBooleanParameter(
            self.name(),
            self.description(),
            defaultValue=self.defaultValue(),
            optional=bool(self.flags() & QgsProcessingParameterBoolean.Flag.FlagOptional),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value):
                return False
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            if isinstance(value, QgsProperty):
                parsed_prop = _resolve_qgs_property_bool(value, context)
                return parsed_prop is not None and bool(super().checkValueIsAcceptable(parsed_prop, context))
            if isinstance(value, str) and type(value) is not str:
                return False
            if type(value) is str and not value.strip():
                return bool(self.flags() & QgsProcessingParameterBoolean.Flag.FlagOptional)
            parsed = _parse_strict_bool_token(value)
            if parsed is None:
                return False
            return bool(super().checkValueIsAcceptable(parsed, context))
        except Exception:
            return False


class FlexibleStringParameter(QgsProcessingParameterString):
    """QgsProcessingParameterString guarding deleted SIP wrappers, DAGs, iterators, and non-strings."""

    def clone(self) -> "FlexibleStringParameter":
        cloned = FlexibleStringParameter(
            self.name(),
            self.description(),
            defaultValue=self.defaultValue(),
            multiLine=self.multiLine(),
            optional=bool(self.flags() & QgsProcessingParameterString.Flag.FlagOptional),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value) or isinstance(value, (bool, np.bool_)):
                return False
            is_opt = bool(self.flags() & QgsProcessingParameterString.Flag.FlagOptional)
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            if isinstance(value, QgsProperty):
                return _is_acceptable_qgs_property_for_str(
                    value, context, is_opt, allow_empty_when_required=bool(self.defaultValue() == "")
                ) and bool(super().checkValueIsAcceptable(value, context))
            if type(value) is not str:
                return False
            return bool(super().checkValueIsAcceptable(value, context))
        except Exception:
            return False


class FlexibleFileParameter(QgsProcessingParameterFile):
    """QgsProcessingParameterFile accepting str and pathlib.Path while rejecting containers/DAGs."""

    def clone(self) -> "FlexibleFileParameter":
        cloned = FlexibleFileParameter(
            self.name(),
            self.description(),
            self.behavior(),
            self.extension(),
            self.defaultValue(),
            bool(self.flags() & QgsProcessingParameterFile.Flag.FlagOptional),
            self.fileFilter(),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value) or isinstance(value, (bool, np.bool_)):
                return False
            ok_path, value = _coerce_str_pathlike(value)
            if not ok_path:
                return False
            is_opt = bool(self.flags() & QgsProcessingParameterFile.Flag.FlagOptional)
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            if isinstance(value, QgsProperty):
                return _is_acceptable_qgs_property_for_str(value, context, is_opt) and bool(
                    super().checkValueIsAcceptable(value, context)
                )
            if type(value) is not str:
                return False
            return bool(super().checkValueIsAcceptable(value, context))
        except Exception:
            return False


class FlexibleFileDestinationParameter(QgsProcessingParameterFileDestination):
    """QgsProcessingParameterFileDestination accepting str and pathlib.Path while rejecting containers/DAGs."""

    def clone(self) -> "FlexibleFileDestinationParameter":
        cloned = FlexibleFileDestinationParameter(
            self.name(),
            self.description(),
            self.fileFilter(),
            self.defaultValue(),
            bool(self.flags() & QgsProcessingParameterFileDestination.Flag.FlagOptional),
            self.createByDefault(),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value) or isinstance(value, (bool, np.bool_)):
                return False
            ok_path, value = _coerce_str_pathlike(value)
            if not ok_path:
                return False
            is_opt = bool(self.flags() & QgsProcessingParameterFileDestination.Flag.FlagOptional)
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            if isinstance(value, QgsProperty):
                return _is_acceptable_qgs_property_for_str(value, context, is_opt) and bool(
                    super().checkValueIsAcceptable(value, context)
                )
            if isinstance(value, QgsProcessingOutputLayerDefinition):
                return bool(super().checkValueIsAcceptable(value, context))
            if type(value) is not str:
                return False
            return bool(super().checkValueIsAcceptable(value, context))
        except Exception:
            return False


class FlexibleFeatureSinkParameter(QgsProcessingParameterFeatureSink):
    """QgsProcessingParameterFeatureSink accepting str and pathlib.Path while rejecting containers/DAGs."""

    def clone(self) -> "FlexibleFeatureSinkParameter":
        cloned = FlexibleFeatureSinkParameter(
            self.name(),
            self.description(),
            self.dataType(),
            self.defaultValue(),
            bool(self.flags() & QgsProcessingParameterFeatureSink.Flag.FlagOptional),
            self.createByDefault(),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value) or isinstance(value, (bool, np.bool_)):
                return False
            ok_path, value = _coerce_str_pathlike(value)
            if not ok_path:
                return False
            is_opt = bool(self.flags() & QgsProcessingParameterFeatureSink.Flag.FlagOptional)
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            if isinstance(value, QgsProperty):
                return _is_acceptable_qgs_property_for_str(value, context, is_opt) and bool(
                    super().checkValueIsAcceptable(value, context)
                )
            if isinstance(value, QgsProcessingOutputLayerDefinition):
                return bool(super().checkValueIsAcceptable(value, context))
            if type(value) is not str:
                return False
            return bool(super().checkValueIsAcceptable(value, context))
        except Exception:
            return False


class FlexibleFeatureSourceParameter(QgsProcessingParameterFeatureSource):
    """QgsProcessingParameterFeatureSource accepting QgsVectorLayer, str, and pathlib.Path."""

    def clone(self) -> "FlexibleFeatureSourceParameter":
        cloned = FlexibleFeatureSourceParameter(
            self.name(),
            self.description(),
            list(self.dataTypes()),
            self.defaultValue(),
            bool(self.flags() & QgsProcessingParameterFeatureSource.Flag.FlagOptional),
        )
        _copy_param_meta_and_flags(self, cloned)
        return cloned

    def checkValueIsAcceptable(self, value: object, context: Optional[QgsProcessingContext] = None) -> bool:
        try:
            if _is_deleted_qgis_wrapper(value) or _is_invalid_context(context):
                return False
            value = _unwrap_safe_qvariant(value)
            if isinstance(value, QVariant):
                return False
            if _is_non_string_container(value) or isinstance(value, (bool, np.bool_)):
                return False
            ok_path, value = _coerce_str_pathlike(value)
            if not ok_path:
                return False
            is_opt = bool(self.flags() & QgsProcessingParameterFeatureSource.Flag.FlagOptional)
            if value is None:
                return bool(super().checkValueIsAcceptable(None, context))
            if isinstance(value, QgsProperty):
                return _is_acceptable_qgs_property_for_str(value, context, is_opt) and bool(
                    super().checkValueIsAcceptable(value, context)
                )
            if isinstance(value, (QgsMapLayer, QgsProcessingFeatureSourceDefinition)):
                return bool(super().checkValueIsAcceptable(value, context))
            if type(value) is not str:
                return False
            return bool(super().checkValueIsAcceptable(value, context))
        except Exception:
            return False


def _plugin_icon() -> QIcon:
    try:
        assets_dir = Path(__file__).resolve().parent.parent / "assets"
        png = assets_dir / "icon.png"
        if png.is_file():
            ic = QIcon(str(png))
            if not ic.isNull():
                return ic
        svg = assets_dir / "bch_icon.svg"
        return QIcon(str(svg)) if svg.is_file() else QIcon()
    except Exception:
        return QIcon()


def _safe_param_key_str(key: object) -> str:
    try:
        if type(key) is str:
            return key if len(key) <= 256 else key[:256] + "..."
        if isinstance(key, str):
            plain = str.__str__(key)
            return plain if len(plain) <= 256 else plain[:256] + "..."
        return _safe_param_repr(key)
    except Exception:
        return f"<{type(key).__name__}>"


def _normalize_known_value_for_qgis(pdef: object, val: object) -> object:
    """Convert already-validated Python/QVariant parameter values into safe scalar/1D forms."""
    try:
        unwrapped = _unwrap_safe_qvariant(val)
        ok_path, coerced = _coerce_str_pathlike(unwrapped)
        if not ok_path:
            return unwrapped
        if (
            isinstance(pdef, FlexibleNumberParameter)
            and not isinstance(coerced, _REJECTED_NUMERIC_TYPES)
            and (
                type(coerced) is Decimal
                or (isinstance(coerced, (np.integer, np.floating)) and type(coerced).__module__ == "numpy")
            )
        ):
            fval = float(coerced)
            return int(fval) if pdef.dataType() == QgsProcessingParameterNumber.Type.Integer else fval
        if isinstance(pdef, FlexibleBooleanParameter) and isinstance(coerced, np.bool_):
            return bool(coerced)
        if (
            isinstance(pdef, FlexibleEnumParameter)
            and isinstance(coerced, np.integer)
            and not isinstance(coerced, (bool, np.bool_))
            and type(coerced).__module__ == "numpy"
        ):
            return int(coerced)
        if (
            isinstance(pdef, FlexibleEnumParameter)
            and pdef.allowMultiple()
            and isinstance(coerced, Collection)
            and not isinstance(coerced, (str, bytes, bytearray, Mapping, Iterator))
        ):
            out_items: list[object] = []
            for idx, item in enumerate(coerced):
                if idx >= MAX_ENUM_MULTI_ITEMS:
                    break
                u_item = _unwrap_safe_qvariant(item)
                if (
                    isinstance(u_item, np.integer)
                    and not isinstance(u_item, (bool, np.bool_))
                    and type(u_item).__module__ == "numpy"
                ):
                    u_item = int(u_item)
                out_items.append(u_item)
            return out_items
        return coerced
    except Exception:
        return val


def _snapshot_parameter_entries(
    parameters: Mapping[object, object],
) -> tuple[bool, str, list[tuple[str, object]]]:
    """Materialize (key, value) pairs once, rejecting hostile Mappings, >10000 items, or non-str keys."""
    entries: list[tuple[str, object]] = []
    try:
        inst_dict = None
        try:
            inst_dict = object.__getattribute__(parameters, "__dict__")
        except AttributeError:
            inst_dict = None
        if isinstance(inst_dict, Mapping) and inst_dict and _is_deleted_qgis_wrapper(inst_dict, _depth=1):
            return (
                False,
                "Parameters reference a deleted C++ QGIS object or unsafe/cyclic/iterator value.",
                [],
            )
        if len(parameters) > MAX_PARAM_CONTAINER_ITEMS:
            return False, "Parameters exceed maximum allowed entry count.", []
        for count, (key, val) in enumerate(parameters.items(), start=1):
            if count > MAX_PARAM_CONTAINER_ITEMS:
                return False, "Parameters exceed maximum allowed entry count.", []
            if type(key) is not str:
                return False, f"Parameter key {_safe_param_key_str(key)} must be a plain string.", []
            entries.append((key, val))
    except Exception as exc:
        return False, f"Parameters mapping failed inspection ({type(exc).__name__}).", []
    return True, "", entries


def _guard_process_env_and_params(
    alg: QgsProcessingAlgorithm,
    parameters: object,
    context: Optional[QgsProcessingContext],
    feedback: Optional[QgsProcessingFeedback],
) -> tuple[dict[str, object], dict[str, object], QgsProcessingContext, QgsProcessingFeedback]:
    """Validate context, feedback, and known parameter mappings prior to any C++ QVariantMap conversion."""
    if (feedback is not None and not isinstance(feedback, QgsProcessingFeedback)) or _is_deleted_qgis_wrapper(
        feedback
    ):
        raise QgsProcessingException(
            "Processing feedback is invalid or references a deleted C++ QgsProcessingFeedback object."
        )
    if context is None or not isinstance(context, QgsProcessingContext) or _is_deleted_qgis_wrapper(context):
        raise QgsProcessingException(
            "Processing context is missing, invalid, or references a deleted C++ QgsProcessingContext object."
        )
    if parameters is not None and not isinstance(parameters, Mapping):
        raise QgsProcessingException("Parameters must be a mapping of parameter names to values.")
    if parameters is not None and isinstance(parameters, sip.simplewrapper) and _is_deleted_qgis_wrapper(parameters):
        raise QgsProcessingException(
            "Parameters reference a deleted C++ QGIS object or unsafe/cyclic/iterator value."
        )

    entries: list[tuple[str, object]] = []
    if isinstance(parameters, Mapping):
        ok_snap, snap_err, entries = _snapshot_parameter_entries(parameters)
        if not ok_snap:
            raise QgsProcessingException(snap_err)
        param_ancestors: set[int] = {id(parameters)}
        for key, val in entries:
            if _is_deleted_qgis_wrapper(val, _ancestors=set(param_ancestors), _depth=1):
                raise QgsProcessingException(
                    f"Parameter {_safe_param_key_str(key)} references a deleted C++ QGIS object "
                    "or unsafe/cyclic/iterator value."
                )
        ok_budget, bad_budget_key = _check_entries_expansion_budget(entries)
        if not ok_budget:
            if bad_budget_key is not None:
                raise QgsProcessingException(
                    f"Parameter {_safe_param_key_str(bad_budget_key)} exceeds maximum QVariant container "
                    f"expansion budget ({MAX_PARAM_QVARIANT_EXPANSION_NODES} nodes)."
                )
            raise QgsProcessingException(
                f"Parameters exceed maximum QVariant container expansion budget "
                f"({MAX_PARAM_QVARIANT_EXPANSION_NODES} nodes)."
            )

    fb = feedback if feedback is not None else QgsProcessingFeedback()
    known_pdefs = {p.name(): p for p in alg.parameterDefinitions()}
    if not known_pdefs:
        alg.initAlgorithm()
        known_pdefs = {p.name(): p for p in alg.parameterDefinitions()}

    raw_params: dict[str, object] = {key: val for key, val in entries if key in known_pdefs}

    norm_params: dict[str, object] = {}
    for p_name, pdef in known_pdefs.items():
        if p_name in raw_params:
            raw_val = raw_params[p_name]
            if not pdef.checkValueIsAcceptable(raw_val, context):
                raise QgsProcessingException(
                    f"Invalid value {_safe_param_repr(raw_val)} for parameter {p_name}."
                )
            norm_params[p_name] = _normalize_known_value_for_qgis(pdef, raw_val)
        else:
            if not pdef.checkValueIsAcceptable(None, context):
                raise QgsProcessingException(f"Missing required parameter {p_name}.")

    return raw_params, norm_params, context, fb


def _is_explicitly_skipped(
    parameters: dict[str, object],
    name: str,
    context: Optional[QgsProcessingContext] = None,
) -> bool:
    if name not in parameters:
        return False
    raw = _unwrap_safe_qvariant(parameters[name])
    if isinstance(raw, QgsProperty):
        ok_p, s_p = _resolve_qgs_property_str(raw, context)
        if not ok_p:
            return False
        raw = s_p
    if raw is None:
        return True
    if type(raw) is str:
        stripped = raw.strip()
        return (not stripped) or stripped.upper() == "SKIP_OUTPUT"
    return False


def _resolve_file_output(
    alg: QgsProcessingAlgorithm,
    raw_parameters: dict[str, object],
    norm_parameters: dict[str, object],
    name: str,
    context: QgsProcessingContext,
) -> str:
    if _is_explicitly_skipped(raw_parameters, name, context):
        return ""
    out_path = alg.parameterAsFileOutput(norm_parameters, name, context)
    if not out_path or out_path.strip().upper() == "SKIP_OUTPUT":
        return ""
    try:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        raise QgsProcessingException(f"Invalid output path for {name}: {exc}") from exc
    return out_path


def _resolve_single_enum(
    parameters: dict[str, object],
    name: str,
    options: Sequence[str],
    default: str,
    aliases: Optional[dict[str, str]] = None,
    custom_resolver: Optional[Callable[[str], Optional[str]]] = None,
) -> str:
    raw = _unwrap_safe_qvariant(parameters.get(name))
    if raw is None or (type(raw) is str and not raw.strip()):
        return default
    alias_map = {k.strip().lower(): v for k, v in (aliases or {}).items()}
    lower_to_canon = {opt.strip().lower(): opt for opt in options}

    if type(raw) is int or (
        isinstance(raw, np.integer) and not isinstance(raw, (bool, np.bool_)) and type(raw).__module__ == "numpy"
    ):
        idx = int(raw)
        if 0 <= idx < len(options):
            return options[idx]
        raise QgsProcessingException(f"Parameter {name} index {idx} out of range [0, {len(options) - 1}].")

    if type(raw) is str:
        tok = raw.strip()
        low = tok.lower()
        if low in lower_to_canon:
            return lower_to_canon[low]
        if low in alias_map:
            return alias_map[low]
        if _is_ascii_digits(tok) and 0 <= int(tok) < len(options):
            return options[int(tok)]
        if custom_resolver is not None:
            resolved = custom_resolver(tok)
            if resolved is not None:
                return resolved
    raise QgsProcessingException(
        f"Invalid value {_safe_param_repr(raw)} for {name}; expected one of {list(options)}."
    )


def _resolve_multi_enum(
    parameters: dict[str, object],
    name: str,
    options: Sequence[str],
    default: Optional[Sequence[str]],
    custom_resolver: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[list[str]]:
    if name not in parameters:
        return list(default) if default is not None else None
    raw = _unwrap_safe_qvariant(parameters[name])
    if raw is None:
        return list(default) if default is not None else None
    if type(raw) is str:
        if not raw.strip():
            return list(default) if default is not None else None
        items: Sequence[object] = [p.strip() for p in raw.split(",") if p.strip()]
    elif type(raw) is int or (
        isinstance(raw, np.integer) and not isinstance(raw, (bool, np.bool_)) and type(raw).__module__ == "numpy"
    ):
        items = [int(raw)]
    elif isinstance(raw, Collection) and not isinstance(raw, (str, bytes, bytearray, Mapping, Iterator)):
        if len(raw) > MAX_ENUM_MULTI_ITEMS:
            raise QgsProcessingException(
                f"Parameter {name} exceeds maximum item count ({MAX_ENUM_MULTI_ITEMS})."
            )
        buf_items: list[object] = []
        for count, elem in enumerate(raw, start=1):
            if count > MAX_ENUM_MULTI_ITEMS:
                raise QgsProcessingException(
                    f"Parameter {name} exceeds maximum item count ({MAX_ENUM_MULTI_ITEMS})."
                )
            buf_items.append(elem)
        items = buf_items
        if not items:
            return list(default) if default is not None else None
    else:
        raise QgsProcessingException(f"Invalid value {_safe_param_repr(raw)} for {name}.")

    resolved: list[str] = []
    for idx, item in enumerate(items):
        u_item = _unwrap_safe_qvariant(item)
        if u_item is None or isinstance(u_item, (QVariant, bool, np.bool_)):
            raise QgsProcessingException(f"Invalid value {_safe_param_repr(item)} for {name}.")
        if not (
            type(u_item) in (int, str)
            or (isinstance(u_item, np.integer) and type(u_item).__module__ == "numpy")
        ):
            raise QgsProcessingException(f"Invalid value {_safe_param_repr(item)} for {name}.")
        choice = _resolve_single_enum(
            {f"{name}_{idx}": u_item},
            f"{name}_{idx}",
            options,
            default="",
            custom_resolver=custom_resolver,
        )
        if choice not in resolved:
            resolved.append(choice)
    return resolved


def _validate_number(
    alg: QgsProcessingAlgorithm,
    parameters: dict[str, object],
    name: str,
    context: QgsProcessingContext,
    min_value: float,
    strict_gt: bool = False,
    max_value: Optional[float] = None,
) -> float:
    raw_in = parameters[name] if name in parameters else None
    raw = _unwrap_safe_qvariant(raw_in)
    if raw is not None:
        if isinstance(raw, QVariant):
            raise QgsProcessingException(
                f"Parameter {name} must be a finite number (got {_safe_param_repr(raw_in)})."
            )
        if isinstance(raw, QgsProperty):
            ok_prop, val = _resolve_qgs_property_number(raw, context)
            if not ok_prop:
                raise QgsProcessingException(
                    f"Parameter {name} has an invalid or non-numeric QgsProperty ({_safe_param_repr(raw)})."
                )
        else:
            if not _is_accepted_numeric_input(raw):
                raise QgsProcessingException(
                    f"Parameter {name} must be a finite number (got {_safe_param_repr(raw)})."
                )
            if type(raw) is Decimal and not raw.is_finite():
                raise QgsProcessingException(
                    f"Parameter {name} must be a finite number (got {_safe_param_repr(raw)})."
                )
            if type(raw) is str:
                stripped = raw.strip()
                if not stripped:
                    raise QgsProcessingException(
                        f"Parameter {name} must be a finite number (got {_safe_param_repr(raw)})."
                    )
                to_parse: object = stripped
            else:
                to_parse = raw
            try:
                val = float(to_parse)  # type: ignore[arg-type]
            except Exception as exc:
                raise QgsProcessingException(
                    f"Parameter {name} must be a finite number (got {_safe_param_repr(raw)})."
                ) from exc
    else:
        val = float(alg.parameterAsDouble({}, name, context))

    if not math.isfinite(val):
        raise QgsProcessingException(
            f"Parameter {name} must be a finite number (got {_safe_param_repr(raw_in)})."
        )
    if strict_gt and val <= min_value:
        raise QgsProcessingException(f"Parameter {name} must be > {min_value} (got {val}).")
    if not strict_gt and val < min_value:
        raise QgsProcessingException(f"Parameter {name} must be >= {min_value} (got {val}).")
    if max_value is not None and math.isfinite(max_value) and val > max_value:
        raise QgsProcessingException(f"Parameter {name} must be <= {max_value} (got {val}).")
    pdef = alg.parameterDefinition(name)
    if isinstance(pdef, QgsProcessingParameterNumber):
        p_min = pdef.minimum()
        p_max = pdef.maximum()
        if p_min is not None and math.isfinite(float(p_min)) and val < float(p_min):
            raise QgsProcessingException(f"Parameter {name} must be >= {float(p_min)} (got {val}).")
        if p_max is not None and math.isfinite(float(p_max)) and val > float(p_max):
            raise QgsProcessingException(f"Parameter {name} must be <= {float(p_max)} (got {val}).")
    return val


def _validate_boolean(
    alg: QgsProcessingAlgorithm,
    parameters: dict[str, object],
    name: str,
    context: QgsProcessingContext,
) -> bool:
    raw_in = parameters[name] if name in parameters else None
    raw = _unwrap_safe_qvariant(raw_in)
    if raw is not None:
        if isinstance(raw, QVariant):
            raise QgsProcessingException(
                f"Parameter {name} must be a boolean value (got {_safe_param_repr(raw_in)})."
            )
        if isinstance(raw, QgsProperty):
            parsed_prop = _resolve_qgs_property_bool(raw, context)
            if parsed_prop is None:
                raise QgsProcessingException(
                    f"Parameter {name} has an invalid or non-boolean QgsProperty ({_safe_param_repr(raw)})."
                )
            return parsed_prop
        parsed = _parse_strict_bool_token(raw)
        if parsed is None:
            raise QgsProcessingException(
                f"Parameter {name} must be a boolean value (got {_safe_param_repr(raw)})."
            )
        return parsed
    return bool(alg.parameterAsBool({}, name, context))


def _resolve_road_layer(
    alg: QgsProcessingAlgorithm,
    raw_parameters: dict[str, object],
    norm_parameters: dict[str, object],
    name: str,
    context: QgsProcessingContext,
    feedback: QgsProcessingFeedback,
) -> tuple[Optional[QgsVectorLayer], Optional[QgsVectorLayer]]:
    raw_orig = raw_parameters.get(name)
    raw_val = _unwrap_safe_qvariant(raw_orig)
    if isinstance(raw_val, QVariant):
        raise QgsProcessingException(f"Unable to load {name} vector layer from {_safe_param_repr(raw_orig)}.")
    effective_norm = norm_parameters
    if isinstance(raw_val, QgsProperty):
        ok_p, s_p = _resolve_qgs_property_str(raw_val, context)
        if not ok_p:
            raise QgsProcessingException(f"Invalid {name} QgsProperty {_safe_param_repr(raw_orig)}.")
        raw_val = s_p
        effective_norm = dict(norm_parameters)
        effective_norm[name] = s_p
    ok_path, raw_val = _coerce_str_pathlike(raw_val)
    if not ok_path:
        raise QgsProcessingException(f"Invalid {name} path {_safe_param_repr(raw_orig)}.")
    if raw_val is None or (type(raw_val) is str and not raw_val.strip()):
        return None, None
    if isinstance(raw_val, QgsVectorLayer) and sip.isdeleted(raw_val):
        raise QgsProcessingException(f"{name} references a deleted QgsVectorLayer.")

    owned_layer: Optional[QgsVectorLayer] = None
    vlayer = alg.parameterAsVectorLayer(effective_norm, name, context)
    if vlayer is None:
        source = alg.parameterAsSource(effective_norm, name, context)
        if source is None:
            raise QgsProcessingException(
                f"Unable to load {name} vector layer from {_safe_param_repr(raw_orig)}."
            )
        owned_layer = source.materialize(QgsFeatureRequest(), feedback)
        vlayer = owned_layer

    if vlayer is None or sip.isdeleted(vlayer) or not vlayer.isValid():
        raise QgsProcessingException(f"{name} is not a valid vector layer: {_safe_param_repr(raw_orig)}.")

    if QgsWkbTypes.geometryType(vlayer.wkbType()) != QgsWkbTypes.GeometryType.LineGeometry:
        raise QgsProcessingException(
            f"{name} must have LineString/MultiLineString geometry "
            f"(got {QgsWkbTypes.displayString(vlayer.wkbType())})."
        )

    if vlayer.featureCount() <= 0:
        feedback.pushWarning(
            f"{name} contains 0 features; skipping road map-matching and using free-space interpolation."
        )
        return None, owned_layer

    return vlayer, owned_layer


def _dedup_field_name(candidate: str, seen_lower: set[str]) -> str:
    """Deduplicate column names case-insensitively and avoid GeoPackage 'fid'/'geom' reserved names."""
    raw_base = candidate.strip() or "field"
    low_raw = raw_base.lower()
    if low_raw == "fid":
        base = "source_fid"
    elif low_raw == "geom":
        base = "source_geom"
    else:
        base = raw_base
    safe = base
    suffix = 1
    while safe.lower() in seen_lower:
        safe = f"{base}_{suffix}"
        suffix += 1
    seen_lower.add(safe.lower())
    return safe


def _build_safe_point_fields(result: MergeResult) -> tuple[QgsFields, list[str]]:
    src_cols = list(result.field_order) if result.field_order else build_field_order([])
    seen_lower: set[str] = {"fid", "geom"}
    qfields = QgsFields()
    for col in src_cols:
        safe_name = _dedup_field_name(col, seen_lower)
        qfields.append(make_qgs_field(safe_name, result.field_types.get(col, "string")))
    return qfields, src_cols


def _write_points_sink(
    alg: QgsProcessingAlgorithm,
    raw_parameters: dict[str, object],
    norm_parameters: dict[str, object],
    param_name: str,
    result: MergeResult,
    context: QgsProcessingContext,
    feedback: QgsProcessingFeedback,
) -> str:
    if _is_explicitly_skipped(raw_parameters, param_name, context):
        return ""
    qfields, src_cols = _build_safe_point_fields(result)
    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)
    sink, dest_id = alg.parameterAsSink(
        norm_parameters, param_name, context, qfields, QgsWkbTypes.Type.Point, wgs84
    )
    if sink is None:
        raise QgsProcessingException(f"Could not create feature sink for {param_name}.")

    for rec in result.records:
        if feedback.isCanceled():
            break
        if rec.latitude is None or rec.longitude is None:
            continue
        if not is_valid_lon_lat(rec.longitude, rec.latitude):
            continue
        row = rec.to_row_dict(src_cols)
        feat = QgsFeature(qfields)
        feat.setAttributes([None if row.get(col) is None else row.get(col) for col in src_cols])
        feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(float(rec.longitude), float(rec.latitude))))
        if not sink.addFeature(feat, QgsFeatureSink.Flag.FastInsert):
            raise QgsProcessingException(f"Failed writing point feature (row {rec.source_row}) to {param_name}.")
    return dest_id


def _write_routes_sink(
    alg: QgsProcessingAlgorithm,
    raw_parameters: dict[str, object],
    norm_parameters: dict[str, object],
    param_name: str,
    result: MergeResult,
    context: QgsProcessingContext,
    feedback: QgsProcessingFeedback,
) -> str:
    if _is_explicitly_skipped(raw_parameters, param_name, context):
        return ""
    qfields = QgsFields()
    base_defs = [
        ("segment_id", "int"),
        ("session_id", "int"),
        ("start_timestamp", "double"),
        ("end_timestamp", "double"),
        ("location_method", "string"),
        ("movement_mode", "string"),
        ("length_m", "double"),
        ("duration_s", "double"),
        ("mean_speed_mps", "double"),
        ("mean_confidence", "double"),
        ("mean_uncertainty_m", "double"),
    ]
    seen_lower: set[str] = {"fid", "geom"}
    for fname, fkind in base_defs:
        safe_base = _dedup_field_name(fname, seen_lower)
        qfields.append(make_qgs_field(safe_base, fkind))
    for ncol in result.numeric_fields:
        safe_mean = _dedup_field_name(f"mean_{ncol}", seen_lower)
        safe_max = _dedup_field_name(f"max_{ncol}", seen_lower)
        qfields.append(make_qgs_field(safe_mean, "double"))
        qfields.append(make_qgs_field(safe_max, "double"))

    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)
    sink, dest_id = alg.parameterAsSink(
        norm_parameters, param_name, context, qfields, QgsWkbTypes.Type.LineString, wgs84
    )
    if sink is None:
        raise QgsProcessingException(f"Could not create feature sink for {param_name}.")

    for seg in result.segments:
        if feedback.isCanceled():
            break
        if len(seg.coordinates) < 2:
            continue
        parts = split_antimeridian_linestring(seg.coordinates)
        if not parts:
            continue
        attrs: list[object] = [
            int(seg.segment_id),
            int(seg.session_id),
            float(seg.start_timestamp),
            float(seg.end_timestamp),
            str(seg.location_method),
            str(seg.movement_mode),
            float(seg.length_m),
            float(seg.duration_s),
            float(seg.mean_speed_mps),
            float(seg.mean_confidence),
            float(seg.mean_uncertainty_m),
        ]
        for ncol in result.numeric_fields:
            mval = seg.pollutant_means.get(ncol)
            xval = seg.pollutant_maxima.get(ncol)
            attrs.append(float(mval) if (mval is not None and math.isfinite(float(mval))) else None)
            attrs.append(float(xval) if (xval is not None and math.isfinite(float(xval))) else None)

        for part in parts:
            if len(part) < 2:
                continue
            feat = QgsFeature(qfields)
            feat.setAttributes(attrs)
            feat.setGeometry(
                QgsGeometry.fromPolylineXY([QgsPointXY(float(c.lon), float(c.lat)) for c in part])
            )
            if not sink.addFeature(feat, QgsFeatureSink.Flag.FastInsert):
                raise QgsProcessingException(f"Failed writing route segment {seg.segment_id} to {param_name}.")
    return dest_id


def _write_uncertainty_sink(
    alg: QgsProcessingAlgorithm,
    raw_parameters: dict[str, object],
    norm_parameters: dict[str, object],
    param_name: str,
    result: MergeResult,
    context: QgsProcessingContext,
    feedback: QgsProcessingFeedback,
) -> str:
    if _is_explicitly_skipped(raw_parameters, param_name, context):
        return ""
    qfields, src_cols = _build_safe_point_fields(result)
    wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)
    sink, dest_id = alg.parameterAsSink(
        norm_parameters, param_name, context, qfields, QgsWkbTypes.Type.Polygon, wgs84
    )
    if sink is None:
        raise QgsProcessingException(f"Could not create feature sink for {param_name}.")

    for rec in result.records:
        if feedback.isCanceled():
            break
        if rec.latitude is None or rec.longitude is None:
            continue
        r95 = rec.uncertainty_radius_95_m
        if r95 is None or not math.isfinite(float(r95)) or float(r95) <= 0.0:
            continue
        if not is_valid_lon_lat(rec.longitude, rec.latitude):
            continue

        sig_a = (
            float(rec.sigma_along_m)
            if (rec.sigma_along_m is not None and float(rec.sigma_along_m) > 0.0)
            else float(r95) / CHI2_2D_95_SCALE
        )
        sig_c = (
            float(rec.sigma_cross_m)
            if (rec.sigma_cross_m is not None and float(rec.sigma_cross_m) > 0.0)
            else sig_a
        )
        scale_to_95 = (float(r95) * math.sqrt(2.0)) / max(1e-6, math.hypot(sig_a, sig_c))
        rings = uncertainty_ellipse_polygons(
            lat=float(rec.latitude),
            lon=float(rec.longitude),
            sigma_along_m=sig_a,
            sigma_cross_m=sig_c,
            azimuth_deg=float(rec.azimuth_deg),
            scale_to_95=scale_to_95,
        )
        if not rings:
            continue
        row = rec.to_row_dict(src_cols)
        attrs = [None if row.get(col) is None else row.get(col) for col in src_cols]
        for ring in rings:
            if len(ring) < 4:
                continue
            geom = QgsGeometry.fromPolygonXY([[QgsPointXY(float(c.lon), float(c.lat)) for c in ring]])
            if geom is None or geom.isNull() or geom.isEmpty():
                continue
            feat = QgsFeature(qfields)
            feat.setAttributes(attrs)
            feat.setGeometry(geom)
            if not sink.addFeature(feat, QgsFeatureSink.Flag.FastInsert):
                raise QgsProcessingException(
                    f"Failed writing uncertainty ellipse (row {rec.source_row}) to {param_name}."
                )
    return dest_id


def _is_block_holdout_token(tok: str) -> Optional[str]:
    low = tok.strip().lower()
    if low.startswith("block_") and low.endswith("s") and _is_ascii_digits(low[6:-1]):
        secs = int(low[6:-1])
        if secs > 0:
            return low
    return None


def _is_known_qgs_ramp(tok: str) -> Optional[str]:
    clean = tok.strip()
    if not clean:
        return None
    base = clean.replace(" (Reversed)", "").replace(" (reversed)", "").strip()
    style = QgsStyle.defaultStyle()
    if style is not None and base in style.colorRampNames():
        return clean
    return None


def _get_live_basemap_presets() -> list[str]:
    try:
        bm_mod = importlib.import_module("..cartography.basemaps", package=__package__)
        presets = getattr(bm_mod, "BASEMAP_PRESETS", None)
        if presets is None and hasattr(bm_mod, "BasemapManager"):
            presets = getattr(bm_mod.BasemapManager, "BASEMAP_PRESETS", None)
        return list(presets) if presets else list(FALLBACK_BASEMAP_PRESETS)
    except Exception:
        return list(FALLBACK_BASEMAP_PRESETS)


def _normalize_basemap_key(raw: str) -> str:
    return " ".join(raw.strip().lower().replace("_", " ").replace("-", " ").split())


def _match_basemap_preset(token: str, presets: Sequence[str]) -> Optional[str]:
    if not isinstance(token, str):
        return None
    norm_low = _normalize_basemap_key(token)
    if not norm_low or any(banned in norm_low for banned in FORBIDDEN_BASEMAP_TOKENS):
        return None
    canon_by_norm = {_normalize_basemap_key(p): p for p in presets}
    if norm_low in canon_by_norm:
        return canon_by_norm[norm_low]
    target_canon = BASEMAP_PRESET_ALIASES.get(norm_low)
    if target_canon is not None:
        target_norm = _normalize_basemap_key(target_canon)
        if target_norm in canon_by_norm:
            return canon_by_norm[target_norm]
    return None


_CARTO_ROUTE_FIXED_FIELDS: tuple[str, ...] = (
    "segment_id",
    "session_id",
    "start_timestamp",
    "end_timestamp",
    "start_utc",
    "end_utc",
    "location_method",
    "movement_mode",
    "length_m",
    "duration_s",
    "mean_speed_mps",
    "speed_kmh",
    "mean_confidence",
    "mean_uncertainty_m",
)

_CARTO_SURFACE_FIXED_FIELDS: tuple[str, ...] = (
    "cell_id",
    "surface_mode",
    "target_field",
    "sample_count",
    "value",
    "mean_value",
    "median_value",
    "p95_value",
    "max_value",
    "mean_confidence",
    "mean_uncertainty_m",
    "dominant_mode",
    "extrude_height_m",
)

_CARTO_RESERVED_LOWER: frozenset[str] = frozenset(
    {
        *(c.lower() for c in MERGED_METADATA_FIELDS),
        "semi_major_95_m",
        "semi_minor_95_m",
        *(c.lower() for c in _CARTO_ROUTE_FIXED_FIELDS),
        *(c.lower() for c in _CARTO_SURFACE_FIXED_FIELDS),
        "edi_fid",
        "edi_geom",
    }
)


def _move_field_first(cols: Sequence[str], target_field: str) -> list[str]:
    out = list(cols)
    if target_field and target_field in out:
        out.remove(target_field)
        out.insert(0, target_field)
    return out


def _prioritize_result_for_report(result: MergeResult, target_field: str) -> MergeResult:
    """Return a shallow MergeResult copy with target_field placed first for HTML5 primary charts."""
    new_numeric = _move_field_first(result.numeric_fields, target_field)
    if result.field_order and target_field and target_field not in MERGED_METADATA_FIELDS:
        leading = [c for c in result.field_order if c in MERGED_LEADING_FIELDS]
        trailing = [c for c in result.field_order if c in MERGED_TRAILING_FIELDS]
        user_cols = _move_field_first(
            [c for c in result.field_order if c not in MERGED_METADATA_FIELDS],
            target_field,
        )
        new_order = [*leading, *user_cols, *trailing]
    else:
        new_order = list(result.field_order)
    if new_order == result.field_order and new_numeric == result.numeric_fields:
        return result
    return dc_replace(result, field_order=new_order, numeric_fields=new_numeric)


def _can_claim_carto_col(name: str, is_num: bool, used_lower: set[str]) -> bool:
    low = name.lower()
    if low in used_lower:
        return False
    if is_num and (f"mean_{name}".lower() in used_lower or f"max_{name}".lower() in used_lower):
        return False
    return True


def _claim_carto_col(name: str, is_num: bool, used_lower: set[str]) -> None:
    used_lower.add(name.lower())
    if is_num:
        used_lower.add(f"mean_{name}".lower())
        used_lower.add(f"max_{name}".lower())


def _prepare_result_for_cartography(result: MergeResult, target_field: str) -> tuple[MergeResult, str]:
    """Return a non-mutating MergeResult copy preserving all case-colliding columns for GeoPackage."""
    user_cols = [c for c in result.field_order if c not in MERGED_METADATA_FIELDS]
    ordered_user_cols = _move_field_first(user_cols, target_field) if target_field in user_cols else user_cols
    ordered_numeric_cols = _move_field_first(result.numeric_fields, target_field)
    numeric_set = set(ordered_numeric_cols)

    used_lower: set[str] = set(_CARTO_RESERVED_LOWER)
    if result.records:
        known_user = set(ordered_user_cols)
        for k in result.records[0].values:
            if k not in known_user and k not in MERGED_METADATA_FIELDS:
                used_lower.add(k.lower())

    rename_map: dict[str, str] = {}
    if target_field in ordered_user_cols:
        is_num = target_field in numeric_set
        cand = target_field
        suffix = 1
        while not _can_claim_carto_col(cand, is_num, used_lower):
            cand = f"{target_field}_{suffix}"
            suffix += 1
        _claim_carto_col(cand, is_num, used_lower)
        rename_map[target_field] = cand

    deferred: list[str] = []
    for col in ordered_user_cols:
        if col in rename_map:
            continue
        is_num = col in numeric_set
        if _can_claim_carto_col(col, is_num, used_lower):
            _claim_carto_col(col, is_num, used_lower)
            rename_map[col] = col
        else:
            deferred.append(col)

    for col in deferred:
        is_num = col in numeric_set
        base = col.strip() or "field"
        suffix = 1
        cand = f"{base}_{suffix}"
        while not _can_claim_carto_col(cand, is_num, used_lower):
            suffix += 1
            cand = f"{base}_{suffix}"
        _claim_carto_col(cand, is_num, used_lower)
        rename_map[col] = cand

    if result.field_order:
        leading = [c for c in result.field_order if c in MERGED_LEADING_FIELDS]
        trailing = [c for c in result.field_order if c in MERGED_TRAILING_FIELDS]
        new_field_order = [*leading, *(rename_map[c] for c in ordered_user_cols), *trailing]
    else:
        new_field_order = []
    new_numeric_fields = [rename_map.get(c, c) for c in ordered_numeric_cols]
    carto_target = rename_map.get(target_field, target_field)

    has_renames = any(src != dst for src, dst in rename_map.items())
    if not has_renames and new_field_order == result.field_order and new_numeric_fields == result.numeric_fields:
        return result, carto_target

    if has_renames:
        new_field_types = {rename_map.get(k, k): v for k, v in result.field_types.items()}
        new_records = [
            dc_replace(
                rec,
                values={rename_map.get(k, k): v for k, v in rec.values.items()},
                numeric_values={rename_map.get(k, k): v for k, v in rec.numeric_values.items()},
            )
            for rec in result.records
        ]
        new_segments = [
            dc_replace(
                seg,
                pollutant_means={rename_map.get(k, k): v for k, v in seg.pollutant_means.items()},
                pollutant_maxima={rename_map.get(k, k): v for k, v in seg.pollutant_maxima.items()},
            )
            for seg in result.segments
        ]
    else:
        new_field_types = dict(result.field_types)
        new_records = result.records
        new_segments = result.segments

    carto_result = dc_replace(
        result,
        records=new_records,
        segments=new_segments,
        field_order=new_field_order,
        numeric_fields=new_numeric_fields,
        field_types=new_field_types,
    )
    return carto_result, carto_target


def _prioritize_result_for_cartography(result: MergeResult, target_field: str) -> MergeResult:
    """Return a non-mutating MergeResult copy with target_field prioritized and siblings deduplicated."""
    return _prepare_result_for_cartography(result, target_field)[0]


def _invoke_flexible_callable(
    module_obj: object,
    class_name: str,
    func_name: str,
    *args: object,
    **kwargs: object,
) -> object:
    fn = getattr(module_obj, func_name, None)
    if callable(fn):
        return fn(*args, **kwargs)
    cls_obj = getattr(module_obj, class_name, None)
    if cls_obj is None:
        raise AttributeError(f"Neither {func_name} nor {class_name}.{func_name} found on {module_obj!r}")
    method = getattr(cls_obj, func_name)
    try:
        return method(*args, **kwargs)
    except TypeError:
        instance = cls_obj()
        return getattr(instance, func_name)(*args, **kwargs)


def _fallback_cartography_export(
    project: QgsProject,
    result: MergeResult,
    target_field: str,
    out_gpkg: str,
    out_map_pdf: str,
    out_map_png: str,
    out_map_svg: str,
    attribution: str,
) -> None:
    """Self-contained PyQGIS fallback if cartography package is still finalizing."""
    pts_fields, src_cols = _build_safe_point_fields(result)
    pts_lyr = QgsVectorLayer("Point?crs=EPSG:4326", "Sensor Measurements", "memory")
    pts_dp = pts_lyr.dataProvider()
    pts_dp.addAttributes(pts_fields.toList())
    pts_lyr.updateFields()
    pts_feats: list[QgsFeature] = []
    for rec in result.records:
        if rec.latitude is None or rec.longitude is None or not is_valid_lon_lat(rec.longitude, rec.latitude):
            continue
        row = rec.to_row_dict(src_cols)
        ft = QgsFeature(pts_lyr.fields())
        ft.setAttributes([None if row.get(col) is None else row.get(col) for col in src_cols])
        ft.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(float(rec.longitude), float(rec.latitude))))
        pts_feats.append(ft)
    pts_dp.addFeatures(pts_feats)
    pts_lyr.updateExtents()
    project.addMapLayer(pts_lyr)

    rts_lyr = QgsVectorLayer("LineString?crs=EPSG:4326", "Trajectory Segments", "memory")
    rts_dp = rts_lyr.dataProvider()
    rts_dp.addAttributes([make_qgs_field("segment_id", "int"), make_qgs_field("length_m", "double")])
    rts_lyr.updateFields()
    rts_feats: list[QgsFeature] = []
    for seg in result.segments:
        for part in split_antimeridian_linestring(seg.coordinates):
            if len(part) >= 2:
                rf = QgsFeature(rts_lyr.fields())
                rf.setAttributes([int(seg.segment_id), float(seg.length_m)])
                rf.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(float(c.lon), float(c.lat)) for c in part]))
                rts_feats.append(rf)
    rts_dp.addFeatures(rts_feats)
    rts_lyr.updateExtents()
    project.addMapLayer(rts_lyr)

    if out_gpkg:
        Path(out_gpkg).parent.mkdir(parents=True, exist_ok=True)
        for idx, (lyr, tname) in enumerate([(pts_lyr, "sensor_measurements"), (rts_lyr, "trajectory_segments")]):
            opts = QgsVectorFileWriter.SaveVectorOptions()
            opts.driverName = "GPKG"
            opts.layerName = tname
            opts.actionOnExistingFile = (
                QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
                if idx == 0
                else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
            )
            err, msg, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(
                lyr, out_gpkg, project.transformContext(), opts
            )
            if err != QgsVectorFileWriter.WriterError.NoError:
                raise QgsProcessingException(f"GeoPackage export failed ({tname}): {msg}")

    if not (out_map_pdf or out_map_png or out_map_svg):
        return

    layout = QgsPrintLayout(project)
    layout.initializeDefaults()
    map_item = QgsLayoutItemMap(layout)
    map_item.attemptMove(QgsLayoutPoint(12.0, 22.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    map_item.attemptResize(QgsLayoutSize(205.0, 172.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    layout.addLayoutItem(map_item)

    ext = pts_lyr.extent()
    if ext.isNull() or ext.isEmpty():
        ext = QgsRectangle(7.60, 45.00, 7.75, 45.12)
    pad_x = max(0.002, ext.width() * 0.12)
    pad_y = max(0.002, ext.height() * 0.12)
    map_item.zoomToExtent(
        QgsRectangle(ext.xMinimum() - pad_x, ext.yMinimum() - pad_y, ext.xMaximum() + pad_x, ext.yMaximum() + pad_y)
    )

    title_lbl = QgsLayoutItemLabel(layout)
    title_lbl.setText(f"Environmental Trajectory — {target_field}")
    title_lbl.attemptMove(QgsLayoutPoint(12.0, 6.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    title_lbl.attemptResize(QgsLayoutSize(270.0, 12.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    layout.addLayoutItem(title_lbl)

    legend = QgsLayoutItemLegend(layout)
    legend.setLinkedMap(map_item)
    legend.attemptMove(QgsLayoutPoint(222.0, 22.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    legend.attemptResize(QgsLayoutSize(64.0, 120.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    layout.addLayoutItem(legend)

    sb = QgsLayoutItemScaleBar(layout)
    sb.setLinkedMap(map_item)
    sb.applyDefaultSize()
    sb.attemptMove(QgsLayoutPoint(14.0, 182.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    layout.addLayoutItem(sb)

    attr_lbl = QgsLayoutItemLabel(layout)
    attr_lbl.setText(attribution or "Environmental Data Interpolator by BCH (GPL-3.0-or-later)")
    attr_lbl.attemptMove(QgsLayoutPoint(12.0, 196.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    attr_lbl.attemptResize(QgsLayoutSize(270.0, 10.0, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
    layout.addLayoutItem(attr_lbl)

    exporter = QgsLayoutExporter(layout)
    if out_map_pdf:
        pdf_cfg = QgsLayoutExporter.PdfExportSettings()
        pdf_cfg.dpi = 300
        pdf_cfg.rasterizeWholeImage = False
        res = exporter.exportToPdf(out_map_pdf, pdf_cfg)
        if res != QgsLayoutExporter.ExportResult.Success:
            raise QgsProcessingException(f"Failed exporting PDF layout to {out_map_pdf} (code {res}).")
    if out_map_png:
        img_cfg = QgsLayoutExporter.ImageExportSettings()
        img_cfg.dpi = 300
        img_cfg.imageSize = QSize(3508, 2480)
        res = exporter.exportToImage(out_map_png, img_cfg)
        if res != QgsLayoutExporter.ExportResult.Success:
            raise QgsProcessingException(f"Failed exporting PNG layout to {out_map_png} (code {res}).")
    if out_map_svg:
        svg_cfg = QgsLayoutExporter.SvgExportSettings()
        svg_cfg.dpi = 300
        res = exporter.exportToSvg(out_map_svg, svg_cfg)
        if res != QgsLayoutExporter.ExportResult.Success:
            raise QgsProcessingException(f"Failed exporting SVG layout to {out_map_svg} (code {res}).")


class _EdiProcessingAlgorithmBase(QgsProcessingAlgorithm):
    """Shared base class guarding deleted C++ SIP wrappers and nested DAGs before C++ QVariantMap conversion."""

    def _known_parameter_defs(self) -> dict[str, object]:
        pdefs = {p.name(): p for p in self.parameterDefinitions()}
        if not pdefs:
            self.initAlgorithm()
            pdefs = {p.name(): p for p in self.parameterDefinitions()}
        return pdefs

    def checkParameterValues(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
    ) -> tuple[bool, str]:
        try:
            if context is None or not isinstance(context, QgsProcessingContext) or _is_deleted_qgis_wrapper(context):
                return False, "Processing context is missing, invalid, or references a deleted C++ QGIS object."
            if parameters is not None and not isinstance(parameters, Mapping):
                return False, "Parameters must be a mapping."
            if (
                parameters is not None
                and isinstance(parameters, sip.simplewrapper)
                and _is_deleted_qgis_wrapper(parameters)
            ):
                return False, "Parameters reference a deleted C++ QGIS object or unsafe/cyclic/iterator value."

            entries: list[tuple[str, object]] = []
            if isinstance(parameters, Mapping):
                ok_snap, snap_err, entries = _snapshot_parameter_entries(parameters)
                if not ok_snap:
                    return False, snap_err
                param_ancestors: set[int] = {id(parameters)}
                for key, val in entries:
                    if _is_deleted_qgis_wrapper(val, _ancestors=set(param_ancestors), _depth=1):
                        return (
                            False,
                            f"Parameter {_safe_param_key_str(key)} references a deleted C++ QGIS object "
                            "or unsafe/cyclic/iterator value.",
                        )
                ok_budget, bad_budget_key = _check_entries_expansion_budget(entries)
                if not ok_budget:
                    if bad_budget_key is not None:
                        return (
                            False,
                            f"Parameter {_safe_param_key_str(bad_budget_key)} exceeds maximum QVariant container "
                            f"expansion budget ({MAX_PARAM_QVARIANT_EXPANSION_NODES} nodes).",
                        )
                    return (
                        False,
                        f"Parameters exceed maximum QVariant container expansion budget "
                        f"({MAX_PARAM_QVARIANT_EXPANSION_NODES} nodes).",
                    )

            known_pdefs = self._known_parameter_defs()
            raw_known = {key: val for key, val in entries if key in known_pdefs}

            norm_for_check: dict[str, object] = {}
            for p_name, pdef in known_pdefs.items():
                if p_name in raw_known:
                    raw_val = raw_known[p_name]
                    if not pdef.checkValueIsAcceptable(raw_val, context):  # type: ignore[attr-defined]
                        return False, f"Invalid value {_safe_param_repr(raw_val)} for parameter {p_name}."
                    norm_for_check[p_name] = _normalize_known_value_for_qgis(pdef, raw_val)
                else:
                    if not pdef.checkValueIsAcceptable(None, context):  # type: ignore[attr-defined]
                        return False, f"Missing required parameter {p_name}."

            res = super().checkParameterValues(norm_for_check, context)
            return bool(res[0]), str(res[1])
        except Exception as exc:
            return False, f"Invalid Processing parameters ({type(exc).__name__})."

    def validateInputCrs(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
    ) -> bool:
        try:
            if context is None or not isinstance(context, QgsProcessingContext) or _is_deleted_qgis_wrapper(context):
                return False
            if parameters is not None and not isinstance(parameters, Mapping):
                return False
            if (
                parameters is not None
                and isinstance(parameters, sip.simplewrapper)
                and _is_deleted_qgis_wrapper(parameters)
            ):
                return False

            entries: list[tuple[str, object]] = []
            if isinstance(parameters, Mapping):
                ok_snap, _, entries = _snapshot_parameter_entries(parameters)
                if not ok_snap:
                    return False
                param_ancestors: set[int] = {id(parameters)}
                for _, val in entries:
                    if _is_deleted_qgis_wrapper(val, _ancestors=set(param_ancestors), _depth=1):
                        return False
                ok_budget, _ = _check_entries_expansion_budget(entries)
                if not ok_budget:
                    return False

            known_pdefs = self._known_parameter_defs()
            raw_known = {key: val for key, val in entries if key in known_pdefs}

            norm_for_check: dict[str, object] = {}
            for p_name, pdef in known_pdefs.items():
                if p_name in raw_known:
                    raw_val = raw_known[p_name]
                    if not pdef.checkValueIsAcceptable(raw_val, context):  # type: ignore[attr-defined]
                        return False
                    norm_for_check[p_name] = _normalize_known_value_for_qgis(pdef, raw_val)
                else:
                    if not pdef.checkValueIsAcceptable(None, context):  # type: ignore[attr-defined]
                        return False

            return bool(super().validateInputCrs(norm_for_check, context))
        except Exception:
            return False

    def _run_algorithm(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
        feedback: Optional[QgsProcessingFeedback],
    ) -> dict[str, object]:
        raise NotImplementedError

    def processAlgorithm(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
        feedback: Optional[QgsProcessingFeedback],
    ) -> dict[str, object]:
        try:
            return self._run_algorithm(parameters, context, feedback)
        except QgsProcessingException:
            raise
        except Exception as exc:
            raise QgsProcessingException(f"{self.name()} failed: {exc}") from exc


class ReconstructTrajectoryAlgorithm(_EdiProcessingAlgorithmBase):
    """Headless trajectory reconstruction, multipath spike filtering, and uncertainty algorithm."""

    def name(self) -> str:
        return "reconstruct_trajectory"

    def displayName(self) -> str:
        return "Reconstruct Environmental Trajectory"

    def group(self) -> str:
        return "Trajectory Reconstruction & Analytics"

    def groupId(self) -> str:
        return "trajectory_analytics"

    def icon(self) -> QIcon:
        return _plugin_icon()

    def shortHelpString(self) -> str:
        return (
            "Reconstructs sparse GNSS mobile environmental sensor logs using WGS84 ellipsoidal "
            "geodesy, multipath spike filtering, stay-point clustering, Turn-Damped Monotone "
            "Hermite PCHIP / Kalman-RTS / offline HMM map-matching, and conformal R95 ellipses."
        )

    def createInstance(self) -> "ReconstructTrajectoryAlgorithm":
        return ReconstructTrajectoryAlgorithm()

    def checkParameterValues(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
    ) -> tuple[bool, str]:
        try:
            ok, msg = super().checkParameterValues(parameters, context)
            if not ok:
                return False, msg
            pos_raw = (
                _unwrap_safe_qvariant(parameters.get("POSITIONS_FILE")) if isinstance(parameters, Mapping) else None
            )
            aux_raw = (
                _unwrap_safe_qvariant(parameters.get("AUX_KML_FILE")) if isinstance(parameters, Mapping) else None
            )
            if isinstance(pos_raw, QgsProperty):
                ok_pos_p, pos_raw = _resolve_qgs_property_str(pos_raw, context)
                if not ok_pos_p:
                    return False, "Invalid QgsProperty for POSITIONS_FILE."
            if isinstance(aux_raw, QgsProperty):
                ok_aux_p, aux_raw = _resolve_qgs_property_str(aux_raw, context)
                if not ok_aux_p:
                    return False, "Invalid QgsProperty for AUX_KML_FILE."
            ok_pos_pl, pos_coerced = _coerce_str_pathlike(pos_raw)
            ok_aux_pl, aux_coerced = _coerce_str_pathlike(aux_raw)
            if not ok_pos_pl or not ok_aux_pl:
                return False, "Invalid file path parameter."
            pos_ok = type(pos_coerced) is str and bool(pos_coerced.strip())
            aux_ok = type(aux_coerced) is str and bool(aux_coerced.strip())
            if not pos_ok and not aux_ok:
                return False, "Either POSITIONS_FILE or AUX_KML_FILE must be provided."
            return True, ""
        except Exception as exc:
            return False, f"Invalid Processing parameters ({type(exc).__name__})."

    def initAlgorithm(self, config: Optional[dict[str, object]] = None) -> None:
        self.addParameter(
            FlexibleFileParameter(
                "MEASURES_CSV",
                "Environmental measurements CSV",
                behavior=QgsProcessingParameterFile.Behavior.File,
                fileFilter="CSV files (*.csv *.tsv);;All files (*.*)",
                optional=False,
            )
        )
        self.addParameter(
            FlexibleFileParameter(
                "POSITIONS_FILE",
                "GNSS positions file (CSV, KML, GPX, GeoJSON)",
                behavior=QgsProcessingParameterFile.Behavior.File,
                defaultValue="",
                fileFilter="Position files (*.csv *.kml *.kmz *.gpx *.geojson *.json);;All files (*.*)",
                optional=True,
            )
        )
        self.addParameter(
            FlexibleFileParameter(
                "AUX_KML_FILE",
                "Auxiliary KML/GPX trajectory file",
                behavior=QgsProcessingParameterFile.Behavior.File,
                defaultValue="",
                fileFilter="Track files (*.kml *.kmz *.gpx);;All files (*.*)",
                optional=True,
            )
        )
        self.addParameter(
            FlexibleFeatureSourceParameter(
                "ROAD_NETWORK",
                "Local road/path vector network (LineString)",
                types=[QgsProcessing.SourceType.TypeVectorLine],
                defaultValue=None,
                optional=True,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "INTERPOLATION_METHOD",
                "Trajectory interpolation method",
                options=INTERPOLATION_METHODS,
                allowMultiple=False,
                defaultValue=0,
                optional=False,
            )
        )
        self.addParameter(
            FlexibleNumberParameter(
                "EXACT_MATCH_SECONDS",
                "Exact timestamp match tolerance (seconds)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=5.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            FlexibleNumberParameter(
                "DWELL_RADIUS_M",
                "Stay-point dwell cluster radius (meters)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=30.0,
                minValue=0.1,
            )
        )
        self.addParameter(
            FlexibleNumberParameter(
                "DWELL_MIN_SECONDS",
                "Minimum stay-point dwell duration (seconds)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=180.0,
                minValue=1.0,
            )
        )
        self.addParameter(
            FlexibleNumberParameter(
                "MAX_DWELL_GAP_SECONDS",
                "Maximum dwell hold gap (seconds)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=3600.0,
                minValue=1.0,
            )
        )
        self.addParameter(
            FlexibleNumberParameter(
                "MAX_INTERP_GAP_SECONDS",
                "Maximum transit interpolation gap (seconds)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=1800.0,
                minValue=1.0,
            )
        )
        self.addParameter(
            FlexibleBooleanParameter(
                "ENABLE_SPIKE_FILTER",
                "Filter GNSS multipath & cell ping-pong spikes",
                defaultValue=True,
            )
        )
        self.addParameter(
            FlexibleBooleanParameter(
                "MASK_SENTINEL_ZEROS",
                "Mask firmware AQI=0 sentinel dropouts when raw PM is missing",
                defaultValue=True,
            )
        )
        self.addParameter(
            FlexibleStringParameter(
                "OSRM_BASE_URL",
                "Optional online OSRM server base URL",
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            FlexibleFeatureSinkParameter(
                "OUTPUT_POINTS",
                "Reconstructed sensor measurement points",
                type=QgsProcessing.SourceType.TypeVectorPoint,
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFeatureSinkParameter(
                "OUTPUT_ROUTES",
                "Reconstructed directional trajectory segments",
                type=QgsProcessing.SourceType.TypeVectorLine,
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFeatureSinkParameter(
                "OUTPUT_UNCERTAINTY",
                "95% conformal positional uncertainty ellipses",
                type=QgsProcessing.SourceType.TypeVectorPolygon,
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_CSV",
                "Merged trajectory CSV table",
                fileFilter="CSV files (*.csv)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_HTML_REPORT",
                "Standalone offline HTML5 diagnostic report",
                fileFilter="HTML files (*.html)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )

        self.addOutput(QgsProcessingOutputNumber("TOTAL_MEASURES", "Total deduplicated measurements"))
        self.addOutput(QgsProcessingOutputNumber("RESOLVED_COUNT", "Resolved records with valid coordinates"))
        self.addOutput(QgsProcessingOutputNumber("INTERPOLATED_COUNT", "Transit-interpolated records"))
        self.addOutput(QgsProcessingOutputNumber("OUTLIERS_FILTERED", "Multipath GNSS outliers filtered"))

    def _run_algorithm(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
        feedback: Optional[QgsProcessingFeedback],
    ) -> dict[str, object]:
        raw_params, norm_params, context, fb = _guard_process_env_and_params(
            self, parameters, context, feedback
        )
        if fb.isCanceled():
            return {}

        measures_str = self.parameterAsFile(norm_params, "MEASURES_CSV", context).strip()
        if not measures_str:
            raise QgsProcessingException("MEASURES_CSV must be provided.")
        enable_spike = _validate_boolean(self, raw_params, "ENABLE_SPIKE_FILTER", context)
        mask_sentinel = _validate_boolean(self, raw_params, "MASK_SENTINEL_ZEROS", context)

        try:
            measures, measure_fields, _ = load_measures_csv(
                measures_str, mask_sentinel_zeros=mask_sentinel, deduplicate=True
            )
        except (FileNotFoundError, OSError, ValueError) as exc:
            raise QgsProcessingException(f"Failed loading MEASURES_CSV: {exc}") from exc

        pos_str = self.parameterAsFile(norm_params, "POSITIONS_FILE", context).strip()
        aux_str = self.parameterAsFile(norm_params, "AUX_KML_FILE", context).strip()
        if not pos_str and not aux_str:
            raise QgsProcessingException("Either POSITIONS_FILE or AUX_KML_FILE must be provided.")

        primary_positions = []
        if pos_str:
            try:
                primary_positions = load_positions_file(pos_str)
            except (FileNotFoundError, OSError, ValueError) as exc:
                raise QgsProcessingException(f"Failed loading POSITIONS_FILE: {exc}") from exc

        aux_positions = []
        if aux_str:
            try:
                aux_positions = load_positions_file(aux_str)
            except (FileNotFoundError, OSError, ValueError) as exc:
                raise QgsProcessingException(f"Failed loading AUX_KML_FILE: {exc}") from exc

        combined_positions = list(primary_positions) + list(aux_positions)
        timestamped_positions = [
            p for p in combined_positions if p.raw.get("_untimestamped") != "true"
        ]
        if timestamped_positions:
            candidate_positions = timestamped_positions
        elif primary_positions:
            candidate_positions = list(primary_positions)
        else:
            candidate_positions = list(aux_positions)

        if fb.isCanceled():
            return {}

        exact_s = _validate_number(self, norm_params, "EXACT_MATCH_SECONDS", context, 0.0, strict_gt=False)
        dwell_r = _validate_number(self, norm_params, "DWELL_RADIUS_M", context, 0.0, strict_gt=True)
        dwell_min_s = _validate_number(self, norm_params, "DWELL_MIN_SECONDS", context, 0.0, strict_gt=True)
        max_dwell_s = _validate_number(self, norm_params, "MAX_DWELL_GAP_SECONDS", context, 0.0, strict_gt=True)
        max_interp_s = _validate_number(self, norm_params, "MAX_INTERP_GAP_SECONDS", context, 0.0, strict_gt=True)
        method_str = _resolve_single_enum(
            norm_params, "INTERPOLATION_METHOD", INTERPOLATION_METHODS, default="auto_hybrid"
        )
        osrm_url = self.parameterAsString(norm_params, "OSRM_BASE_URL", context).strip()
        road_layer, _owned_road = _resolve_road_layer(self, raw_params, norm_params, "ROAD_NETWORK", context, fb)

        options = EngineOptions(
            interpolation_method=method_str,
            exact_match_seconds=exact_s,
            dwell_radius_m=dwell_r,
            dwell_min_seconds=dwell_min_s,
            max_dwell_gap_seconds=max_dwell_s,
            max_interpolation_gap_seconds=max_interp_s,
            enable_spike_filter=enable_spike,
            mask_sentinel_zeros=mask_sentinel,
            deduplicate_measures=True,
            prefer_network=bool(road_layer is not None or osrm_url),
            osrm_base_url=osrm_url,
        )

        try:
            result = MergeEngine.merge(
                measures=measures,
                positions=candidate_positions,
                measure_fields=measure_fields,
                options=options,
                road_layer=road_layer,
                feedback=fb,
            )
        except ValueError as exc:
            raise QgsProcessingException(f"Trajectory reconstruction failed: {exc}") from exc

        if fb.isCanceled():
            return {}

        dest_points = _write_points_sink(self, raw_params, norm_params, "OUTPUT_POINTS", result, context, fb)
        if fb.isCanceled():
            return {}
        dest_routes = _write_routes_sink(self, raw_params, norm_params, "OUTPUT_ROUTES", result, context, fb)
        if fb.isCanceled():
            return {}
        dest_uncertainty = _write_uncertainty_sink(
            self, raw_params, norm_params, "OUTPUT_UNCERTAINTY", result, context, fb
        )
        if fb.isCanceled():
            return {}

        out_csv = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_CSV", context)
        if out_csv:
            write_merged_csv(out_csv, result)

        out_html = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_HTML_REPORT", context)
        if out_html:
            generate_html_report(result, Path(out_html), cv_report=None, theme="Scientific")

        if fb.isCanceled():
            return {}
        fb.setProgress(100.0)
        return {
            "OUTPUT_POINTS": dest_points,
            "OUTPUT_ROUTES": dest_routes,
            "OUTPUT_UNCERTAINTY": dest_uncertainty,
            "OUTPUT_CSV": out_csv,
            "OUTPUT_HTML_REPORT": out_html,
            "TOTAL_MEASURES": int(result.diagnostics.total_measures_dedup),
            "RESOLVED_COUNT": int(result.diagnostics.resolved_count),
            "INTERPOLATED_COUNT": int(result.diagnostics.interpolated_count),
            "OUTLIERS_FILTERED": int(result.diagnostics.multipath_outliers_flagged),
        }


class CrossValidateTrajectoryAlgorithm(_EdiProcessingAlgorithmBase):
    """Spatial LOOCV and contiguous block-holdout cross-validation benchmark algorithm."""

    def name(self) -> str:
        return "cross_validate_trajectory"

    def displayName(self) -> str:
        return "Cross-Validate Trajectory Accuracy"

    def group(self) -> str:
        return "Trajectory Reconstruction & Analytics"

    def groupId(self) -> str:
        return "trajectory_analytics"

    def icon(self) -> QIcon:
        return _plugin_icon()

    def shortHelpString(self) -> str:
        return (
            "Evaluates spatial reconstruction error (Mean, Median, P90, Max, RMSE, empirical "
            "95% coverage, and % improvement over legacy baselines) across LOOCV and contiguous "
            "60s/180s/300s block holdouts."
        )

    def createInstance(self) -> "CrossValidateTrajectoryAlgorithm":
        return CrossValidateTrajectoryAlgorithm()

    def initAlgorithm(self, config: Optional[dict[str, object]] = None) -> None:
        self.addParameter(
            FlexibleFileParameter(
                "POSITIONS_FILE",
                "GNSS positions file for holdout evaluation",
                behavior=QgsProcessingParameterFile.Behavior.File,
                fileFilter="Position files (*.csv *.kml *.kmz *.gpx *.geojson *.json);;All files (*.*)",
                optional=False,
            )
        )
        self.addParameter(
            FlexibleFeatureSourceParameter(
                "ROAD_NETWORK",
                "Optional road/path vector network (LineString)",
                types=[QgsProcessing.SourceType.TypeVectorLine],
                defaultValue=None,
                optional=True,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "METHODS",
                "Interpolation methods to benchmark",
                options=CV_METHODS,
                allowMultiple=True,
                defaultValue=[0, 3, 4, 6, 7],
                optional=True,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "HOLDOUT_MODES",
                "Holdout evaluation modes",
                options=CV_HOLDOUT_MODES,
                allowMultiple=True,
                defaultValue=[0, 1, 2, 3],
                optional=True,
                custom_validator=lambda tok: _is_block_holdout_token(tok) is not None,
            )
        )
        self.addParameter(
            FlexibleBooleanParameter(
                "ENABLE_SPIKE_FILTER",
                "Filter GNSS multipath outliers before holdout evaluation",
                defaultValue=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_JSON",
                "Cross-validation metrics JSON report",
                fileFilter="JSON files (*.json)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_CHART",
                "Cross-validation error CDF & benchmark chart",
                fileFilter="PNG files (*.png);;SVG files (*.svg);;PDF files (*.pdf)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )

        self.addOutput(QgsProcessingOutputString("BEST_METHOD", "Best-performing interpolation method"))
        self.addOutput(QgsProcessingOutputNumber("BEST_MEDIAN_ERROR_M", "Best method median spatial error (m)"))
        self.addOutput(QgsProcessingOutputNumber("BEST_RMSE_M", "Best method RMSE (m)"))
        self.addOutput(QgsProcessingOutputNumber("EMPIRICAL_COV_95", "Best method empirical 95% coverage"))

    def _run_algorithm(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
        feedback: Optional[QgsProcessingFeedback],
    ) -> dict[str, object]:
        raw_params, norm_params, context, fb = _guard_process_env_and_params(
            self, parameters, context, feedback
        )
        if fb.isCanceled():
            return {}

        pos_str = self.parameterAsFile(norm_params, "POSITIONS_FILE", context).strip()
        if not pos_str:
            raise QgsProcessingException("POSITIONS_FILE must be provided.")
        try:
            positions = load_positions_file(pos_str)
        except (FileNotFoundError, OSError, ValueError) as exc:
            raise QgsProcessingException(f"Failed loading POSITIONS_FILE: {exc}") from exc

        if fb.isCanceled():
            return {}

        road_layer, _owned_road = _resolve_road_layer(self, raw_params, norm_params, "ROAD_NETWORK", context, fb)
        enable_spike = _validate_boolean(self, raw_params, "ENABLE_SPIKE_FILTER", context)
        methods = _resolve_multi_enum(norm_params, "METHODS", CV_METHODS, default=None)
        holdout_modes = _resolve_multi_enum(
            norm_params,
            "HOLDOUT_MODES",
            CV_HOLDOUT_MODES,
            default=CV_HOLDOUT_MODES,
            custom_resolver=_is_block_holdout_token,
        )

        options = EngineOptions(
            enable_spike_filter=enable_spike,
            prefer_network=bool(road_layer is not None),
        )
        try:
            report = CrossValidator.evaluate(
                positions=positions,
                options=options,
                road_layer=road_layer,
                methods=methods,
                holdout_modes=holdout_modes,
                feedback=fb,
            )
        except ValueError as exc:
            raise QgsProcessingException(f"Cross-validation failed: {exc}") from exc

        if fb.isCanceled():
            return {}

        out_json = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_JSON", context)
        if out_json:
            Path(out_json).write_text(
                json.dumps(report.to_dict(), ensure_ascii=False, allow_nan=False, indent=2),
                encoding="utf-8",
            )

        out_chart = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_CHART", context)
        if out_chart:
            ext = Path(out_chart).suffix.lower().lstrip(".")
            fmt = ext if ext in {"png", "svg", "pdf"} else "png"
            shell_result = MergeResult(
                records=[],
                segments=[],
                clean_positions=list(positions),
                flagged_outliers=[],
                field_order=[],
                numeric_fields=[],
                field_types={},
                diagnostics=MergeDiagnostics(
                    total_positions_raw=len(positions),
                    clean_positions_used=len(positions),
                ),
            )
            export_chart(
                result=shell_result,
                output_path=Path(out_chart),
                kind="cv_benchmark",
                theme="Scientific",
                fmt=fmt,
                dpi=300,
                cv_report=report,
            )

        primary_mode = (
            "loocv"
            if (holdout_modes and "loocv" in holdout_modes)
            else (holdout_modes[0] if holdout_modes else "loocv")
        )
        emp_cov_95 = next(
            (
                m.empirical_coverage_95
                for m in report.metrics
                if m.method == report.best_method and m.holdout_mode == primary_mode
            ),
            next(
                (m.empirical_coverage_95 for m in report.metrics if m.method == report.best_method),
                0.0,
            ),
        )

        if fb.isCanceled():
            return {}
        fb.setProgress(100.0)
        return {
            "OUTPUT_JSON": out_json,
            "OUTPUT_CHART": out_chart,
            "BEST_METHOD": str(report.best_method),
            "BEST_MEDIAN_ERROR_M": float(report.best_median_error_m),
            "BEST_RMSE_M": float(report.best_rmse_m),
            "EMPIRICAL_COV_95": float(emp_cov_95),
        }


class ExportPublicationOutputsAlgorithm(_EdiProcessingAlgorithmBase):
    """End-to-end headless publication cartography, GeoPackage, chart & HTML5 export algorithm."""

    def flags(self) -> QgsProcessingAlgorithm.Flags:
        return (
            super().flags()
            | QgsProcessingAlgorithm.Flag.FlagCanCancel
            | QgsProcessingAlgorithm.Flag.FlagNoThreading
        )

    def name(self) -> str:
        return "export_publication_outputs"

    def displayName(self) -> str:
        return "Export Publication Maps, Charts & Report"

    def group(self) -> str:
        return "Trajectory Reconstruction & Analytics"

    def groupId(self) -> str:
        return "trajectory_analytics"

    def icon(self) -> QIcon:
        return _plugin_icon()

    def shortHelpString(self) -> str:
        return (
            "Reconstructs sensor trajectories and exports a styled multi-layer GeoPackage, "
            "A4 vector/raster print layouts (PDF, PNG, SVG), scientific diagnostic charts "
            "(PNG, SVG), and a self-contained offline HTML5 report using an isolated QgsProject."
        )

    def createInstance(self) -> "ExportPublicationOutputsAlgorithm":
        return ExportPublicationOutputsAlgorithm()

    def initAlgorithm(self, config: Optional[dict[str, object]] = None) -> None:
        bm_options = _get_live_basemap_presets()
        offline_idx = (
            bm_options.index("Offline Clean Graticule")
            if "Offline Clean Graticule" in bm_options
            else 0
        )
        self.addParameter(
            FlexibleFileParameter(
                "MEASURES_CSV",
                "Environmental measurements CSV",
                behavior=QgsProcessingParameterFile.Behavior.File,
                fileFilter="CSV files (*.csv *.tsv);;All files (*.*)",
                optional=False,
            )
        )
        self.addParameter(
            FlexibleFileParameter(
                "POSITIONS_FILE",
                "GNSS positions file (CSV, KML, GPX, GeoJSON)",
                behavior=QgsProcessingParameterFile.Behavior.File,
                fileFilter="Position files (*.csv *.kml *.kmz *.gpx *.geojson *.json);;All files (*.*)",
                optional=False,
            )
        )
        self.addParameter(
            FlexibleFeatureSourceParameter(
                "ROAD_NETWORK",
                "Optional road/path vector network (LineString)",
                types=[QgsProcessing.SourceType.TypeVectorLine],
                defaultValue=None,
                optional=True,
            )
        )
        self.addParameter(
            FlexibleStringParameter(
                "TARGET_FIELD",
                "Target pollutant/attribute field (blank = primary numeric channel)",
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "SURFACE_MODE",
                "Urban exposure surface mode",
                options=SURFACE_MODES,
                allowMultiple=False,
                defaultValue=0,
                optional=False,
                aliases=SURFACE_MODE_ALIASES,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "COLOR_RAMP",
                "Perceptual color ramp",
                options=COLOR_RAMPS,
                allowMultiple=False,
                defaultValue=0,
                optional=False,
                aliases=COLOR_RAMP_ALIASES,
                custom_validator=lambda tok: _is_known_qgs_ramp(tok) is not None,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "CHART_THEME",
                "Scientific chart & HTML5 report theme",
                options=CHART_THEMES,
                allowMultiple=False,
                defaultValue=CHART_THEMES.index("Scientific"),
                optional=False,
                aliases=CHART_THEME_ALIASES,
            )
        )
        self.addParameter(
            FlexibleEnumParameter(
                "BASEMAP_PRESET",
                "Policy-compliant basemap preset",
                options=bm_options,
                allowMultiple=False,
                defaultValue=offline_idx,
                optional=False,
                custom_validator=lambda tok: _match_basemap_preset(tok, bm_options) is not None,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_GPKG",
                "Multi-layer styled GeoPackage",
                fileFilter="GeoPackage (*.gpkg)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_MAP_PDF",
                "Publication map layout (Vector PDF)",
                fileFilter="PDF files (*.pdf)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_MAP_PNG",
                "Publication map layout (300-DPI PNG)",
                fileFilter="PNG files (*.png)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_MAP_SVG",
                "Publication map layout (Vector SVG)",
                fileFilter="SVG files (*.svg)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_CHART_PNG",
                "Diagnostic chart (PNG)",
                fileFilter="PNG files (*.png)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_CHART_SVG",
                "Diagnostic chart (Vector SVG)",
                fileFilter="SVG files (*.svg)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            FlexibleFileDestinationParameter(
                "OUTPUT_HTML_REPORT",
                "Standalone offline HTML5 diagnostic report",
                fileFilter="HTML files (*.html)",
                defaultValue=QgsProcessing.TEMPORARY_OUTPUT,
                optional=True,
                createByDefault=True,
            )
        )

    def _run_algorithm(
        self,
        parameters: dict[str, object],
        context: QgsProcessingContext,
        feedback: Optional[QgsProcessingFeedback],
    ) -> dict[str, object]:
        raw_params, norm_params, context, fb = _guard_process_env_and_params(
            self, parameters, context, feedback
        )
        if fb.isCanceled():
            return {}

        measures_str = self.parameterAsFile(norm_params, "MEASURES_CSV", context).strip()
        pos_str = self.parameterAsFile(norm_params, "POSITIONS_FILE", context).strip()
        if not measures_str or not pos_str:
            raise QgsProcessingException("Both MEASURES_CSV and POSITIONS_FILE must be provided.")

        bm_options = _get_live_basemap_presets()
        default_bm = (
            "Offline Clean Graticule"
            if "Offline Clean Graticule" in bm_options
            else bm_options[0]
        )
        surface_mode = _resolve_single_enum(
            norm_params, "SURFACE_MODE", SURFACE_MODES, default="hex_grid", aliases=SURFACE_MODE_ALIASES
        )
        color_ramp = _resolve_single_enum(
            norm_params,
            "COLOR_RAMP",
            COLOR_RAMPS,
            default="Viridis",
            aliases=COLOR_RAMP_ALIASES,
            custom_resolver=_is_known_qgs_ramp,
        )
        chart_theme = _resolve_single_enum(
            norm_params,
            "CHART_THEME",
            CHART_THEMES,
            default="Scientific",
            aliases=CHART_THEME_ALIASES,
        )
        basemap_preset = _resolve_single_enum(
            norm_params,
            "BASEMAP_PRESET",
            bm_options,
            default=default_bm,
            custom_resolver=lambda tok: _match_basemap_preset(tok, bm_options),
        )

        try:
            measures, measure_fields, _ = load_measures_csv(measures_str, mask_sentinel_zeros=True, deduplicate=True)
            positions = load_positions_file(pos_str)
        except (FileNotFoundError, OSError, ValueError) as exc:
            raise QgsProcessingException(f"Input file loading failed: {exc}") from exc

        road_layer, _owned_road = _resolve_road_layer(self, raw_params, norm_params, "ROAD_NETWORK", context, fb)
        options = EngineOptions(
            interpolation_method="auto_hybrid",
            prefer_network=bool(road_layer is not None),
        )
        try:
            result = MergeEngine.merge(
                measures=measures,
                positions=positions,
                measure_fields=measure_fields,
                options=options,
                road_layer=road_layer,
                feedback=fb,
            )
        except ValueError as exc:
            raise QgsProcessingException(f"Trajectory reconstruction failed: {exc}") from exc

        if fb.isCanceled():
            return {}

        raw_target = self.parameterAsString(norm_params, "TARGET_FIELD", context).strip()
        if raw_target:
            matched_col = next((c for c in result.field_order if c == raw_target), None)
            if matched_col is None:
                raw_low = raw_target.lower()
                matched_col = next((c for c in result.field_order if c.lower() == raw_low), None)
            if matched_col is None:
                raise QgsProcessingException(
                    f"TARGET_FIELD {_safe_param_repr(raw_target)} not found in reconstructed fields "
                    f"{result.field_order}."
                )
            target_field = matched_col
        else:
            target_field = result.numeric_fields[0] if result.numeric_fields else "confidence_score"

        cv_report: Optional[ValidationReport] = None
        timestamped_positions = [
            p for p in positions if p.raw.get("_untimestamped") != "true"
        ]
        if len(timestamped_positions) >= 3 and len(result.clean_positions) >= 3:
            try:
                cv_report = CrossValidator.evaluate(
                    positions=timestamped_positions,
                    options=options,
                    road_layer=road_layer,
                    methods=["auto_hybrid", "legacy_nearest"],
                    holdout_modes=["loocv"],
                    feedback=fb,
                )
            except ValueError:
                cv_report = None

        if fb.isCanceled():
            return {}

        out_gpkg = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_GPKG", context)
        out_map_pdf = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_MAP_PDF", context)
        out_map_png = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_MAP_PNG", context)
        out_map_svg = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_MAP_SVG", context)
        out_chart_png = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_CHART_PNG", context)
        out_chart_svg = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_CHART_SVG", context)
        out_html = _resolve_file_output(self, raw_params, norm_params, "OUTPUT_HTML_REPORT", context)

        if out_chart_png:
            export_chart(
                result=result,
                output_path=Path(out_chart_png),
                kind="timeseries",
                field_name=target_field,
                theme=chart_theme,
                fmt="png",
                dpi=300,
                cv_report=cv_report,
            )
        if out_chart_svg:
            export_chart(
                result=result,
                output_path=Path(out_chart_svg),
                kind="timeseries",
                field_name=target_field,
                theme=chart_theme,
                fmt="svg",
                dpi=300,
                cv_report=cv_report,
            )
        if out_html:
            report_result = _prioritize_result_for_report(result, target_field)
            generate_html_report(
                result=report_result,
                output_path=Path(out_html),
                cv_report=cv_report,
                theme=chart_theme,
                target_field=target_field,
            )

        if fb.isCanceled():
            return {}

        if out_gpkg or out_map_pdf or out_map_png or out_map_svg:
            project = QgsProject()
            spark_svg_path: Optional[Path] = None
            first_map_out = out_map_pdf or out_map_png or out_map_svg
            try:
                if first_map_out:
                    stage_dir = Path(first_map_out).resolve().parent
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    spark_svg_path = stage_dir / f"._edi_spark_{os.getpid()}.svg"
                    export_chart(
                        result=result,
                        output_path=spark_svg_path,
                        kind="timeseries",
                        field_name=target_field,
                        theme=chart_theme,
                        fmt="svg",
                        dpi=150,
                        include_logo=False,
                    )

                try:
                    layers_mod = importlib.import_module("..cartography.layers", package=__package__)
                    symbology_mod = importlib.import_module("..cartography.symbology", package=__package__)
                    basemaps_mod = importlib.import_module("..cartography.basemaps", package=__package__)
                    layout_mod = importlib.import_module("..cartography.print_layout", package=__package__)
                    carto_ready = True
                except ImportError:
                    carto_ready = False

                carto_result, carto_target_field = _prepare_result_for_cartography(result, target_field)
                if carto_ready:
                    bundle = layers_mod.build_trajectory_layers(
                        result=carto_result,
                        project=project,
                        gpkg_path=Path(out_gpkg) if out_gpkg else None,
                        kml_path=None,
                        surface_mode=surface_mode,
                        target_field=carto_target_field,
                        cell_size_m=40.0,
                    )
                    symbology_mod.apply_publication_symbology(
                        bundle=bundle,
                        result=carto_result,
                        field_name=carto_target_field,
                        ramp_name=color_ramp,
                        classification="Quantile",
                        classes=7,
                        use_who_bands=False,
                    )
                    _invoke_flexible_callable(
                        basemaps_mod, "BasemapManager", "add_or_activate_basemap", project, basemap_preset
                    )
                    attribution = str(
                        _invoke_flexible_callable(
                            basemaps_mod, "BasemapManager", "get_basemap_attribution", basemap_preset
                        )
                        or ""
                    )
                    for m_fmt, m_out in (("pdf", out_map_pdf), ("png", out_map_png), ("svg", out_map_svg)):
                        if not m_out:
                            continue
                        if fb.isCanceled():
                            return {}
                        _invoke_flexible_callable(
                            layout_mod,
                            "PrintLayoutComposer",
                            "export_publication_map",
                            project=project,
                            bundle=bundle,
                            result=carto_result,
                            output_path=Path(m_out),
                            fmt=m_fmt,
                            field_name=carto_target_field,
                            title=f"Environmental Trajectory — {target_field}",
                            subtitle=f"Surface: {surface_mode} | Ramp: {color_ramp}",
                            extent=None,
                            page_size="A4",
                            orientation="landscape",
                            dpi=300,
                            cv_report=cv_report,
                            attribution=attribution,
                            sparkline_svg_path=spark_svg_path,
                        )
                else:
                    _fallback_cartography_export(
                        project=project,
                        result=carto_result,
                        target_field=carto_target_field,
                        out_gpkg=out_gpkg,
                        out_map_pdf=out_map_pdf,
                        out_map_png=out_map_png,
                        out_map_svg=out_map_svg,
                        attribution=f"Basemap: {basemap_preset}",
                    )
            except (RuntimeError, ValueError, OSError) as exc:
                raise QgsProcessingException(f"Publication cartography export failed: {exc}") from exc
            finally:
                if spark_svg_path is not None and spark_svg_path.exists():
                    try:
                        spark_svg_path.unlink(missing_ok=True)
                    except OSError as _unlink_err:
                        _ = _unlink_err
                project.removeAllMapLayers()
                project.clear()

        if fb.isCanceled():
            return {}
        fb.setProgress(100.0)
        return {
            "OUTPUT_GPKG": out_gpkg,
            "OUTPUT_MAP_PDF": out_map_pdf,
            "OUTPUT_MAP_PNG": out_map_png,
            "OUTPUT_MAP_SVG": out_map_svg,
            "OUTPUT_CHART_PNG": out_chart_png,
            "OUTPUT_CHART_SVG": out_chart_svg,
            "OUTPUT_HTML_REPORT": out_html,
        }
