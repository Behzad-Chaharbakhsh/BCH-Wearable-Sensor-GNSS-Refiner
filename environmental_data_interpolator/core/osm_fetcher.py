# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic OpenStreetMap street-network downloader and local cache via QgsNetworkAccessManager."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import time
from typing import Callable, Optional, Sequence
import urllib.parse

import numpy as np
from qgis.core import (
    Qgis,
    QgsBlockingNetworkRequest,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsFeedback,
    QgsField,
    QgsGeometry,
    QgsMessageLog,
    QgsPointXY,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QMetaType, QStandardPaths, QUrl, QVariant
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from .geodesy import MetricProjector, is_valid_lon_lat
from .models import PositionRecord

DEFAULT_OVERPASS_MIRRORS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
)

_OSM_HIGHWAY_REGEX = (
    "^(primary|primary_link|secondary|secondary_link|tertiary|tertiary_link|"
    "residential|living_street|pedestrian|unclassified|service|footway|path|"
    "cycleway|steps|trunk|trunk_link)$"
)

_OSM_HIGHWAY_MOTORWAY_REGEX = (
    "^(motorway|motorway_link|trunk|trunk_link|primary|primary_link|secondary|secondary_link|"
    "tertiary|tertiary_link|residential|living_street|pedestrian|unclassified|service|"
    "footway|path|cycleway|steps)$"
)

_OSM_RAILWAY_REGEX = "^(rail|subway|light_rail|tram|monorail|narrow_gauge)$"


def _make_str_field(name: str) -> QgsField:
    if Qgis.QGIS_VERSION_INT >= 33800:
        return QgsField(name, QMetaType.Type.QString)
    return QgsField(name, QVariant.String)


def default_osm_cache_dir() -> Path:
    """Return persistent OSM road cache directory outside plugin_dir and system temp folders."""
    env_override = os.environ.get("ENV_DATA_INTERPOLATOR_CACHE_DIR", "").strip()
    if env_override:
        return Path(env_override) / "osm_streets"
    q_cache = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericCacheLocation)
    base_dir = Path(q_cache) if q_cache else (Path.home() / ".cache")
    return base_dir / "env_data_interpolator" / "osm_streets"


def compute_corridor_bboxes(
    positions: Sequence[PositionRecord],
    projector: MetricProjector,
    transit_leg_indices: Optional[Sequence[int]] = None,
    pad_m: float = 160.0,
    merge_gap_m: float = 110.0,
    max_single_span_m: float = 2600.0,
    max_boxes: int = 24,
    area_inflation_cap: float = 1.24,
) -> list[tuple[float, float, float, float]]:
    """Extract tight trajectory-following WGS84 micro-corridor boxes with area-inflation guard."""
    if not positions:
        return []

    lats = np.fromiter((float(p.latitude) for p in positions), dtype=np.float64, count=len(positions))
    lons = np.fromiter((float(p.longitude) for p in positions), dtype=np.float64, count=len(positions))
    en = projector.to_metric_many(lats, lons)

    cell_m = 300.0
    # Map quantized 300m grid cell (gx, gy) -> [e_lo, n_lo, e_hi, n_hi, weight]
    grid_cells: dict[tuple[int, int], list[float]] = {}

    def _add_tube_point(px: float, py: float, buf: float, weight: float = 1.0) -> None:
        gx = int(math.floor(px / cell_m))
        gy = int(math.floor(py / cell_m))
        rec = grid_cells.get((gx, gy))
        x0, y0, x1, y1 = px - buf, py - buf, px + buf, py + buf
        if rec is None:
            grid_cells[(gx, gy)] = [x0, y0, x1, y1, weight]
        else:
            rec[0] = min(rec[0], x0)
            rec[1] = min(rec[1], y0)
            rec[2] = max(rec[2], x1)
            rec[3] = max(rec[3], y1)
            rec[4] += weight

    added_legs = 0
    if transit_leg_indices:
        for k in transit_leg_indices:
            if 0 <= k < len(en) - 1:
                e0, n0 = float(en[k, 0]), float(en[k, 1])
                e1, n1 = float(en[k + 1, 0]), float(en[k + 1, 1])
                leg_len = math.hypot(e1 - e0, n1 - n0)
                if leg_len > 6500.0:
                    continue
                # Adaptive corridor radius: tight 135m on dense street GPS, up to 320m on 1.4km metro legs
                buf_k = min(320.0, max(135.0, float(pad_m), 95.0 + 0.26 * leg_len))
                n_steps = max(1, int(math.ceil(leg_len / 90.0)))
                w_step = 1.0 / float(n_steps + 1)
                for s_i in range(n_steps + 1):
                    frac = float(s_i) / float(n_steps)
                    _add_tube_point(
                        e0 + frac * (e1 - e0),
                        n0 + frac * (n1 - n0),
                        buf_k,
                        weight=max(0.25, w_step),
                    )
                added_legs += 1

    if added_legs == 0:
        e_min, n_min = float(np.min(en[:, 0])) - pad_m, float(np.min(en[:, 1])) - pad_m
        e_max, n_max = float(np.max(en[:, 0])) + pad_m, float(np.max(en[:, 1])) + pad_m
        if (e_max - e_min) <= max_single_span_m and (n_max - n_min) <= max_single_span_m:
            grid_cells[(0, 0)] = [e_min, n_min, e_max, n_max, float(len(en))]
        else:
            for pt_e, pt_n in en:
                _add_tube_point(float(pt_e), float(pt_n), max(135.0, float(pad_m)), weight=1.0)

    # Coalesce adjacent corridor boxes ONLY when union rectangle does not inflate empty city area
    merged = [list(v) for v in grid_cells.values()]
    cap_ratio = max(1.05, float(area_inflation_cap))
    changed = True
    while changed and len(merged) > 1:
        changed = False
        next_list: list[list[float]] = []
        used = [False] * len(merged)
        for i in range(len(merged)):
            if used[i]:
                continue
            cur = list(merged[i])
            for j in range(i + 1, len(merged)):
                if used[j]:
                    continue
                other = merged[j]
                dx = max(0.0, max(cur[0] - other[2], other[0] - cur[2]))
                dy = max(0.0, max(cur[1] - other[3], other[1] - cur[3]))
                if math.hypot(dx, dy) > merge_gap_m:
                    continue
                cand_x0 = min(cur[0], other[0])
                cand_y0 = min(cur[1], other[1])
                cand_x1 = max(cur[2], other[2])
                cand_y1 = max(cur[3], other[3])
                w_cand = cand_x1 - cand_x0
                h_cand = cand_y1 - cand_y0
                if w_cand > max_single_span_m or h_cand > max_single_span_m:
                    continue
                area_cur = max(1.0, (cur[2] - cur[0]) * (cur[3] - cur[1]))
                area_oth = max(1.0, (other[2] - other[0]) * (other[3] - other[1]))
                area_cand = w_cand * h_cand
                if area_cand <= cap_ratio * (area_cur + area_oth):
                    cur = [cand_x0, cand_y0, cand_x1, cand_y1, cur[4] + other[4]]
                    used[j] = True
                    changed = True
            next_list.append(cur)
        merged = next_list

    # Never drop active intra-city transit corridors when > max_boxes: coalesce closest pairs
    # with minimum added empty area (capped at 8.5 km span so separate cities stay separate)
    max_cap = max(1, int(max_boxes))
    while len(merged) > max_cap:
        best_pair: Optional[tuple[int, int]] = None
        best_added = math.inf
        for i in range(len(merged)):
            a = merged[i]
            area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
            for j in range(i + 1, len(merged)):
                b = merged[j]
                ux0, uy0 = min(a[0], b[0]), min(a[1], b[1])
                ux1, uy1 = max(a[2], b[2]), max(a[3], b[3])
                if (ux1 - ux0) > 8500.0 or (uy1 - uy0) > 8500.0:
                    continue
                area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
                added = (ux1 - ux0) * (uy1 - uy0) - (area_a + area_b)
                if added < best_added:
                    best_added = added
                    best_pair = (i, j)
        if best_pair is None:
            break
        pi, pj = best_pair
        a, b = merged[pi], merged[pj]
        merged[pi] = [
            min(a[0], b[0]),
            min(a[1], b[1]),
            max(a[2], b[2]),
            max(a[3], b[3]),
            a[4] + b[4],
        ]
        merged.pop(pj)

    # Prioritize corridors with the most active transit points, breaking ties by corridor length
    merged.sort(key=lambda b: (b[4], (b[2] - b[0]) + (b[3] - b[1])), reverse=True)
    selected = merged[:max_cap]

    wgs_boxes: list[tuple[float, float, float, float]] = []
    for e_lo, n_lo, e_hi, n_hi, _ in selected:
        corners = [
            projector.to_wgs84(e_lo, n_lo),
            projector.to_wgs84(e_lo, n_hi),
            projector.to_wgs84(e_hi, n_lo),
            projector.to_wgs84(e_hi, n_hi),
        ]
        c_lats = [c[0] for c in corners if is_valid_lon_lat(c[1], c[0])]
        c_lons = [c[1] for c in corners if is_valid_lon_lat(c[1], c[0])]
        if len(c_lats) == 4:
            south = max(-89.9, round(min(c_lats), 4))
            north = min(89.9, round(max(c_lats), 4))
            west = max(-179.99, round(min(c_lons), 4))
            east = min(179.99, round(max(c_lons), 4))
            if north > south and east > west:
                wgs_boxes.append((south, west, north, east))
    return wgs_boxes


def build_overpass_ql(
    bboxes: Sequence[tuple[float, float, float, float]],
    timeout_s: int = 25,
    include_railways: bool = False,
    include_motorways: bool = False,
) -> str:
    """Build a compact Overpass QL union query tailored to the dataset's observed movement modes."""
    hw_regex = _OSM_HIGHWAY_MOTORWAY_REGEX if include_motorways else _OSM_HIGHWAY_REGEX
    clauses: list[str] = []
    for s, w, n, e in bboxes:
        clauses.append(f'way["highway"~"{hw_regex}"]({s:.4f},{w:.4f},{n:.4f},{e:.4f});')
        if include_railways:
            clauses.append(f'way["railway"~"{_OSM_RAILWAY_REGEX}"]({s:.4f},{w:.4f},{n:.4f},{e:.4f});')
    joined = "".join(clauses)
    return f"[out:json][timeout:{max(5, int(timeout_s))}];({joined});out geom;"


_UNREACHABLE_UNTIL: dict[str, float] = {}


def _qgis_overpass_get(
    endpoint_url: str,
    overpass_ql: str,
    feedback: Optional[QgsFeedback] = None,
    sub_progress_callback: Optional[Callable[[str, int], None]] = None,
    progress_prefix: str = "Downloading OpenStreetMap streets",
    min_pct: int = 20,
    max_pct: int = 80,
) -> tuple[int, bytes, str]:
    """Execute Overpass query via thread-safe QgsBlockingNetworkRequest (zero urllib.request)."""
    is_loopback = endpoint_url.startswith("http://127.0.0.1") or endpoint_url.startswith(
        "http://localhost"
    )
    if not is_loopback and os.environ.get("PYTEST_CURRENT_TEST"):
        return 0, b"", "external Overpass disabled during automated pytest run"

    now_mono = time.monotonic()
    if not is_loopback and _UNREACHABLE_UNTIL.get(endpoint_url, 0.0) > now_mono:
        return 0, b"", "Overpass mirror temporarily marked offline"

    ua = (
        "QGIS-BCH-GNSS-Scientific-Refiner/1.2 "
        "(+https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner)"
    )

    def _hook_bnr_progress(bnr_obj: QgsBlockingNetworkRequest) -> None:
        if sub_progress_callback is None or not hasattr(bnr_obj, "downloadProgress"):
            return

        def _on_dl(rec_b: int, tot_b: int) -> None:
            if rec_b <= 0:
                return
            kb = rec_b / 1024.0
            if tot_b > 0:
                frac = min(1.0, float(rec_b) / float(tot_b))
                pct_val = int(round(min_pct + frac * max(1, max_pct - min_pct)))
                msg = f"{progress_prefix} ({kb:,.0f} / {tot_b / 1024.0:,.0f} KB received)..."
            else:
                frac = 1.0 - math.exp(-kb / 480.0)
                pct_val = int(round(min_pct + frac * max(1, max_pct - min_pct)))
                msg = f"{progress_prefix} ({kb:,.0f} KB received — caching locally afterwards)..."
            try:
                sub_progress_callback(msg, max(min_pct, min(max_pct, pct_val)))
            except (RuntimeError, TypeError, ValueError):
                return None

        if hasattr(bnr_obj, "downloadProgress"):
            try:
                bnr_obj.downloadProgress.connect(_on_dl)
            except (RuntimeError, TypeError):
                return None

    def _run_get() -> tuple[QgsBlockingNetworkRequest.ErrorCode, int, bytes, str]:
        sep = "&" if "?" in endpoint_url else "?"
        full_url = f"{endpoint_url}{sep}data={urllib.parse.quote(overpass_ql, safe='')}"
        req = QNetworkRequest(QUrl(full_url))
        if hasattr(req, "setTransferTimeout"):
            req.setTransferTimeout(25000)
        req.setHeader(QNetworkRequest.KnownHeaders.UserAgentHeader, ua)
        req.setRawHeader(b"Referer", b"https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner")
        req.setRawHeader(b"X-QGIS-Plugin", ua.encode("utf-8"))
        bnr = QgsBlockingNetworkRequest()
        _hook_bnr_progress(bnr)
        err = bnr.get(req, True, feedback) if feedback is not None else bnr.get(req, True)
        rep = bnr.reply()
        st_attr = rep.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        st_code = int(st_attr) if st_attr is not None else 0
        if (
            err != QgsBlockingNetworkRequest.ErrorCode.NoError
            or rep.error() != QNetworkReply.NetworkError.NoError
        ):
            return err, st_code, b"", str(bnr.errorMessage() or rep.errorString())
        return err, (st_code or 200), bytes(rep.content()), ""

    if is_loopback:
        err_code, http_status, body, err_str = _run_get()
    else:
        req = QNetworkRequest(QUrl(endpoint_url))
        if hasattr(req, "setTransferTimeout"):
            req.setTransferTimeout(25000)
        req.setHeader(QNetworkRequest.KnownHeaders.UserAgentHeader, ua)
        req.setHeader(
            QNetworkRequest.KnownHeaders.ContentTypeHeader,
            "application/x-www-form-urlencoded; charset=utf-8",
        )
        req.setRawHeader(b"Referer", b"https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner")
        req.setRawHeader(b"X-QGIS-Plugin", ua.encode("utf-8"))
        post_data = f"data={urllib.parse.quote(overpass_ql, safe='')}".encode("utf-8")
        bnr = QgsBlockingNetworkRequest()
        _hook_bnr_progress(bnr)
        err_code = (
            bnr.post(req, post_data, True, feedback)
            if feedback is not None
            else bnr.post(req, post_data, True)
        )
        rep = bnr.reply()
        st_attr = rep.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        http_status = int(st_attr) if st_attr is not None else 0
        if (
            err_code != QgsBlockingNetworkRequest.ErrorCode.NoError
            or rep.error() != QNetworkReply.NetworkError.NoError
        ):
            if http_status in {400, 405}:
                err_code, http_status, body, err_str = _run_get()
            else:
                body = b""
                err_str = str(bnr.errorMessage() or rep.errorString())
        else:
            http_status = http_status or 200
            body = bytes(rep.content())
            err_str = ""

    if err_str or not body:
        if not is_loopback and http_status == 0:
            _UNREACHABLE_UNTIL[endpoint_url] = time.monotonic() + 45.0
        return http_status, b"", (err_str or f"HTTP {http_status}")
    return http_status, body, ""


def parse_overpass_ways_payload(raw_bytes: bytes) -> list[dict[str, object]]:
    """Extract clean OSM road way dictionaries from an Overpass JSON response."""
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []
    elements = payload.get("elements")
    if not isinstance(elements, list):
        return []

    ways: list[dict[str, object]] = []
    seen_ids: set[int] = set()
    for elem in elements:
        if not isinstance(elem, dict) or elem.get("type") != "way":
            continue
        way_id = int(elem.get("id", 0) or 0)
        if way_id in seen_ids:
            continue
        geom = elem.get("geometry")
        if not isinstance(geom, list) or len(geom) < 2:
            continue
        coords: list[list[float]] = []
        for pt in geom:
            if not isinstance(pt, dict):
                continue
            lat = pt.get("lat")
            lon = pt.get("lon")
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                if is_valid_lon_lat(float(lon), float(lat)):
                    coords.append([round(float(lon), 7), round(float(lat), 7)])
        if len(coords) < 2:
            continue
        tags = elem.get("tags") if isinstance(elem.get("tags"), dict) else {}
        indoor_tag = str(tags.get("indoor", "") or "").strip().lower()
        pt_tag = str(tags.get("public_transport", "") or "").strip().lower()
        hw_tag = str(tags.get("highway", "") or "")
        rw_tag = str(tags.get("railway", "") or "")
        if indoor_tag in {"yes", "corridor", "room", "area", "level"}:
            continue
        if pt_tag == "platform" or rw_tag.strip().lower() == "platform":
            continue
        if not hw_tag and not rw_tag:
            hw_tag = "residential"
        seen_ids.add(way_id)
        ways.append(
            {
                "osm_id": str(way_id),
                "highway": hw_tag,
                "railway": rw_tag,
                "tunnel": str(tags.get("tunnel", "") or ""),
                "sidewalk": str(tags.get("sidewalk", "") or ""),
                "lanes": str(tags.get("lanes", "") or ""),
                "oneway": str(tags.get("oneway", "") or ""),
                "oneway:bicycle": str(tags.get("oneway:bicycle", "") or ""),
                "junction": str(tags.get("junction", "") or ""),
                "maxspeed": str(tags.get("maxspeed", "") or ""),
                "name": str(tags.get("name", "") or ""),
                "coords": coords,
            }
        )
    return ways


def build_road_layer_from_ways(
    ways: Sequence[dict[str, object]],
    layer_name: str = "OpenStreetMap Street Network (Auto)",
) -> Optional[QgsVectorLayer]:
    """Construct an in-memory EPSG:4326 LineString QgsVectorLayer compatible with LocalNetworkMatcher."""
    if not ways:
        return None
    vl = QgsVectorLayer("LineString?crs=EPSG:4326", layer_name, "memory")
    vl.setCrs(QgsCoordinateReferenceSystem.fromEpsgId(4326))
    dp = vl.dataProvider()
    if dp is None:
        return None

    field_names = (
        "osm_id",
        "highway",
        "railway",
        "tunnel",
        "sidewalk",
        "lanes",
        "oneway",
        "oneway:bicycle",
        "junction",
        "maxspeed",
        "name",
    )
    dp.addAttributes([_make_str_field(fn) for fn in field_names])
    vl.updateFields()

    feats: list[QgsFeature] = []
    fields = vl.fields()
    for w_obj in ways:
        coords = w_obj.get("coords")
        if not isinstance(coords, list) or len(coords) < 2:
            continue
        pts = [
            QgsPointXY(float(c[0]), float(c[1]))
            for c in coords
            if isinstance(c, (list, tuple)) and len(c) >= 2
        ]
        if len(pts) < 2:
            continue
        feat = QgsFeature(fields)
        feat.setGeometry(QgsGeometry.fromPolylineXY(pts))
        feat.setAttributes([str(w_obj.get(fn, "") or "") for fn in field_names])
        feats.append(feat)

    if not feats:
        return None
    dp.addFeatures(feats)
    vl.updateExtents()
    return vl


def _way_hits_bbox(w_obj: dict[str, object], box: tuple[float, float, float, float]) -> bool:
    b_s, b_w, b_n, b_e = box
    coords = w_obj.get("coords")
    if not isinstance(coords, list) or len(coords) < 2:
        return False
    for pt in coords:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            plon, plat = float(pt[0]), float(pt[1])
            if b_s <= plat <= b_n and b_w <= plon <= b_e:
                return True
    return False


def _bbox_is_covered_by_ways(
    box: tuple[float, float, float, float],
    ways: Sequence[dict[str, object]],
    min_ways: int = 8,
) -> bool:
    b_s, b_w, b_n, b_e = box
    d_lat = max(1e-5, b_n - b_s)
    d_lon = max(1e-5, b_e - b_w)
    c_s = b_s + 0.12 * d_lat
    c_w = b_w + 0.12 * d_lon
    c_n = b_n - 0.12 * d_lat
    c_e = b_e - 0.12 * d_lon
    core_box = (c_s, c_w, c_n, c_e)

    street_ways = [
        w_obj
        for w_obj in ways
        if not (w_obj.get("railway") and not w_obj.get("highway"))
    ]

    if d_lat > 0.0045 or d_lon > 0.0060:
        ny = min(4, max(2, int(math.ceil((c_n - c_s) / 0.0055))))
        nx = min(4, max(2, int(math.ceil((c_e - c_w) / 0.0075))))
        step_lat = (c_n - c_s) / float(ny)
        step_lon = (c_e - c_w) / float(nx)
        subcells = [
            (
                c_s + iy * step_lat,
                c_w + ix * step_lon,
                c_s + (iy + 1) * step_lat,
                c_w + (ix + 1) * step_lon,
            )
            for iy in range(ny)
            for ix in range(nx)
        ]
        n_cells = len(subcells)
        q_need = max(2, min_ways // max(4, n_cells))
        q_hits = [0] * n_cells
        total_hits = 0
        for w_obj in street_ways:
            hit_any = False
            for qi, qbox in enumerate(subcells):
                if q_hits[qi] < q_need and _way_hits_bbox(w_obj, qbox):
                    q_hits[qi] += 1
                    hit_any = True
            if hit_any or (total_hits < min_ways and _way_hits_bbox(w_obj, core_box)):
                total_hits += 1
            if total_hits >= min_ways and all(h >= q_need for h in q_hits):
                return True
        return False

    hits = 0
    for w_obj in street_ways:
        if _way_hits_bbox(w_obj, core_box):
            hits += 1
            if hits >= min_ways:
                return True
    return False


def _anchors_covered_in_bbox(
    box: tuple[float, float, float, float],
    positions: Sequence[PositionRecord],
    transit_leg_indices: Optional[Sequence[int]],
    ways: Sequence[dict[str, object]],
) -> bool:
    """Verify every active transit neighborhood inside box has cached highway ways within ~165 m."""
    if not positions:
        return True
    b_s, b_w, b_n, b_e = box
    indices = list(transit_leg_indices) if transit_leg_indices else list(range(max(0, len(positions) - 1)))
    anchor_ids: set[int] = set()
    for k in indices:
        if 0 <= k < len(positions):
            anchor_ids.add(k)
        if 0 <= k + 1 < len(positions):
            anchor_ids.add(k + 1)

    in_box_pts = [
        (float(positions[i].latitude), float(positions[i].longitude))
        for i in sorted(anchor_ids)
        if b_s <= float(positions[i].latitude) <= b_n and b_w <= float(positions[i].longitude) <= b_e
    ]
    if not in_box_pts:
        return True

    street_ways = [
        w_obj
        for w_obj in ways
        if not (w_obj.get("railway") and not w_obj.get("highway"))
    ]
    if not street_ways:
        return False

    pad_lat = 0.0016
    pad_lon = 0.0022
    uncovered_pts = 0
    for plat, plon in in_box_pts:
        pbox = (plat - pad_lat, plon - pad_lon, plat + pad_lat, plon + pad_lon)
        if not any(_way_hits_bbox(w_obj, pbox) for w_obj in street_ways):
            uncovered_pts += 1
            if uncovered_pts >= 2 or len(in_box_pts) <= 3:
                return False
    return True


def _detect_needed_network_classes(
    positions: Sequence[PositionRecord],
    projector: MetricProjector,
    transit_leg_indices: Optional[Sequence[int]],
) -> tuple[bool, bool]:
    """Infer from trajectory kinematics whether railway/subway or motorway classes are needed."""
    if len(positions) < 2:
        return False, False
    lats = np.fromiter((float(p.latitude) for p in positions), dtype=np.float64, count=len(positions))
    lons = np.fromiter((float(p.longitude) for p in positions), dtype=np.float64, count=len(positions))
    en = projector.to_metric_many(lats, lons)
    indices = list(transit_leg_indices) if transit_leg_indices else list(range(len(positions) - 1))
    need_rail = False
    need_motorway = False
    for k in indices:
        if 0 <= k < len(positions) - 1:
            dt = float(positions[k + 1].timestamp - positions[k].timestamp)
            if dt <= 0.5:
                continue
            dist = float(math.hypot(en[k + 1, 0] - en[k, 0], en[k + 1, 1] - en[k, 1]))
            if dist > 6500.0:
                continue
            spd = dist / dt
            if (
                spd >= 11.5
                or (spd >= 8.5 and dist >= 350.0)
                or (spd >= 5.0 and dist >= 340.0 and dt >= 45.0)
            ):
                need_rail = True
            if spd >= 14.0:
                need_motorway = True
    return need_rail, need_motorway


class OverpassStreetFetcher:
    """Automatic, cache-backed OpenStreetMap street & rail network fetcher for global map-matching."""

    @staticmethod
    def _cache_file_for_bboxes(
        bboxes: Sequence[tuple[float, float, float, float]],
        cache_dir: Optional[Path] = None,
        include_railways: bool = False,
    ) -> Path:
        quantized = [tuple(round(float(v), 3) for v in box) for box in sorted(bboxes)]
        payload_key = {"v": 2, "boxes": quantized, "rail": bool(include_railways)}
        digest = hashlib.sha256(json.dumps(payload_key, sort_keys=True).encode("utf-8")).hexdigest()[:20]
        root = cache_dir if cache_dir is not None else default_osm_cache_dir()
        return root / f"osm_ways_{digest}.json"

    @staticmethod
    def _collect_cached_ways_for_bboxes(
        bboxes: Sequence[tuple[float, float, float, float]],
        cache_root: Path,
        exclude_file: Optional[Path] = None,
    ) -> list[dict[str, object]]:
        if not cache_root.is_dir():
            return []
        candidate_files = [
            cf for cf in sorted(cache_root.glob("osm_ways_*.json")) if cf != exclude_file
        ]
        matched_ways: list[dict[str, object]] = []
        seen_wids: set[str] = set()
        for cf in candidate_files:
            try:
                raw_list = json.loads(cf.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                QgsMessageLog.logMessage(
                    f"Ignoring unreadable OSM street cache {cf.name}: {exc}",
                    "EnvironmentalDataInterpolator",
                    Qgis.MessageLevel.Warning,
                )
                continue
            if not isinstance(raw_list, list):
                continue
            for w_obj in raw_list:
                if not isinstance(w_obj, dict):
                    continue
                wid = str(w_obj.get("osm_id", "") or "")
                if wid and wid in seen_wids:
                    continue
                if any(_way_hits_bbox(w_obj, bx) for bx in bboxes):
                    if wid:
                        seen_wids.add(wid)
                    matched_ways.append(w_obj)
        return matched_ways

    @staticmethod
    def _download_bboxes_from_endpoints(
        target_bboxes: Sequence[tuple[float, float, float, float]],
        endpoints: Sequence[str],
        include_railways: bool = False,
        include_motorways: bool = False,
        feedback: Optional[QgsFeedback] = None,
        sub_progress_callback: Optional[Callable[[str, int], None]] = None,
        progress_prefix: str = "Downloading OpenStreetMap streets",
        min_pct: int = 20,
        max_pct: int = 80,
    ) -> tuple[list[dict[str, object]], str]:
        if not target_bboxes:
            return [], ""
        query_ql = build_overpass_ql(
            target_bboxes,
            timeout_s=25,
            include_railways=include_railways,
            include_motorways=include_motorways,
        )
        last_err = "no Overpass endpoint configured"
        for ep_idx, ep in enumerate(endpoints, start=1):
            if feedback is not None and feedback.isCanceled():
                return [], "OpenStreetMap download canceled."
            is_allowed_ep = (
                ep.startswith("https://")
                or ep.startswith("http://127.0.0.1")
                or ep.startswith("http://localhost")
            )
            if not is_allowed_ep:
                last_err = f"Rejected insecure Overpass URL: {ep}"
                continue
            if sub_progress_callback is not None:
                host_hint = urllib.parse.urlparse(ep).netloc or ep
                mirror_note = f" [mirror {ep_idx}/{len(endpoints)}: {host_hint}]" if ep_idx > 1 else ""
                sub_progress_callback(
                    f"{progress_prefix}{mirror_note} "
                    "(first-time download, cached locally; speed depends on internet)...",
                    min_pct,
                )
            status, body, err_txt = _qgis_overpass_get(
                ep,
                query_ql,
                feedback=feedback,
                sub_progress_callback=sub_progress_callback,
                progress_prefix=progress_prefix,
                min_pct=min_pct,
                max_pct=max_pct,
            )
            if status == 200 and body:
                if not body.lstrip().startswith(b"{"):
                    if not (ep.startswith("http://127.0.0.1") or ep.startswith("http://localhost")):
                        _UNREACHABLE_UNTIL[ep] = time.monotonic() + 45.0
                    last_err = "Overpass mirror returned non-JSON maintenance response"
                    continue
                if sub_progress_callback is not None:
                    sub_progress_callback(
                        f"Parsing OpenStreetMap street & sidewalk geometry ({len(body) / 1024.0:,.0f} KB)...",
                        min(92, max_pct + 4),
                    )
                ways = parse_overpass_ways_payload(body)
                if ways:
                    return ways, ""
                last_err = "Overpass returned 0 street ways in corridor bounds"
            else:
                last_err = err_txt or f"HTTP {status}"
        return [], last_err

    @classmethod
    def fetch_road_layer(
        cls,
        positions: Sequence[PositionRecord],
        projector: MetricProjector,
        transit_leg_indices: Optional[Sequence[int]] = None,
        overpass_url: str = "",
        cache_dir: Optional[Path] = None,
        feedback: Optional[QgsFeedback] = None,
        sub_progress_callback: Optional[Callable[[str, int], None]] = None,
    ) -> tuple[Optional[QgsVectorLayer], str]:
        """Fetch or load cached OpenStreetMap street & rail graph for the trajectory's corridors."""
        def _emit_sub(msg: str, pct: int) -> None:
            if sub_progress_callback is not None:
                try:
                    sub_progress_callback(msg, max(0, min(100, int(pct))))
                except (RuntimeError, TypeError, ValueError):
                    return None

        _emit_sub("Scanning study-area street corridors & local OSM cache...", 6)
        bboxes = compute_corridor_bboxes(
            positions=positions,
            projector=projector,
            transit_leg_indices=transit_leg_indices,
        )
        if not bboxes:
            _emit_sub("No bounded street corridors required.", 100)
            return None, "No bounded street corridors identified for OpenStreetMap download."

        need_rail, need_motorway = _detect_needed_network_classes(
            positions=positions,
            projector=projector,
            transit_leg_indices=transit_leg_indices,
        )

        cache_file = cls._cache_file_for_bboxes(
            bboxes, cache_dir=cache_dir, include_railways=need_rail
        )
        if cache_file.is_file():
            try:
                _emit_sub("Loading cached OpenStreetMap street network from local disk...", 65)
                cached_ways = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached_ways, list) and cached_ways:
                    lyr = build_road_layer_from_ways(cached_ways)
                    if lyr is not None and lyr.featureCount() > 0:
                        _emit_sub(
                            f"Loaded cached OpenStreetMap street network ({lyr.featureCount():,} ways).",
                            100,
                        )
                        return (
                            lyr,
                            f"Loaded cached OpenStreetMap street network ({lyr.featureCount()} ways).",
                        )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                QgsMessageLog.logMessage(
                    f"Ignoring unreadable OSM street cache {cache_file.name}: {exc}",
                    "EnvironmentalDataInterpolator",
                    Qgis.MessageLevel.Warning,
                )

        primary = str(overpass_url or "").strip()
        cache_root = cache_dir if cache_dir is not None else default_osm_cache_dir()
        overlap_ways = cls._collect_cached_ways_for_bboxes(
            bboxes=bboxes,
            cache_root=cache_root,
            exclude_file=cache_file,
        )
        has_cached_rail = any(bool(str(w.get("railway", "") or "").strip()) for w in overlap_ways)
        uncovered_bboxes = [
            bx
            for bx in bboxes
            if (
                not _bbox_is_covered_by_ways(bx, overlap_ways, min_ways=8)
                or not _anchors_covered_in_bbox(bx, positions, transit_leg_indices, overlap_ways)
            )
        ]
        if not uncovered_bboxes and len(overlap_ways) >= 15 and (not need_rail or has_cached_rail):
            _emit_sub("Building street graph from overlapping local OSM cache...", 80)
            lyr = build_road_layer_from_ways(overlap_ways)
            if lyr is not None and lyr.featureCount() > 0:
                _emit_sub(
                    f"Loaded cached OpenStreetMap street network ({lyr.featureCount():,} ways).",
                    100,
                )
                return (
                    lyr,
                    f"Loaded overlapping cached OpenStreetMap street network ({lyr.featureCount()} ways).",
                )

        endpoints: list[str] = []
        if primary:
            endpoints.append(primary)
        for mirror in DEFAULT_OVERPASS_MIRRORS:
            if mirror not in endpoints and (not primary or primary in DEFAULT_OVERPASS_MIRRORS):
                endpoints.append(mirror)

        target_boxes = (
            list(bboxes)
            if (need_rail and not has_cached_rail)
            else (uncovered_bboxes if uncovered_bboxes else list(bboxes))
        )
        n_boxes = len(target_boxes)
        _emit_sub(
            f"Downloading OpenStreetMap streets ({n_boxes} corridor{'s' if n_boxes != 1 else ''} — "
            "first-time download, cached locally afterwards; speed depends on internet)...",
            16,
        )
        downloaded_ways, last_err = cls._download_bboxes_from_endpoints(
            target_bboxes=target_boxes,
            endpoints=endpoints,
            include_railways=need_rail,
            include_motorways=need_motorway,
            feedback=feedback,
            sub_progress_callback=sub_progress_callback,
            progress_prefix=(
                f"Downloading OpenStreetMap street network ({n_boxes} corridor{'s' if n_boxes != 1 else ''})"
            ),
            min_pct=18,
            max_pct=82,
        )
        if feedback is not None and feedback.isCanceled():
            return None, "OpenStreetMap download canceled."

        # Per-corridor fallback if a multi-box union query timed out on public Overpass
        if not downloaded_ways and len(target_boxes) > 1:
            per_box_ways: list[dict[str, object]] = []
            seen_dl: set[str] = set()
            for b_idx, single_box in enumerate(target_boxes, start=1):
                if feedback is not None and feedback.isCanceled():
                    return None, "OpenStreetMap download canceled."
                lo_p = 18 + int(68.0 * (b_idx - 1) / float(n_boxes))
                hi_p = 18 + int(68.0 * b_idx / float(n_boxes))
                box_ways, box_err = cls._download_bboxes_from_endpoints(
                    target_bboxes=[single_box],
                    endpoints=endpoints,
                    include_railways=need_rail,
                    include_motorways=need_motorway,
                    feedback=feedback,
                    sub_progress_callback=sub_progress_callback,
                    progress_prefix=f"Downloading OpenStreetMap corridor {b_idx}/{n_boxes}",
                    min_pct=lo_p,
                    max_pct=hi_p,
                )
                if box_err:
                    last_err = box_err
                for w_obj in box_ways:
                    wid = str(w_obj.get("osm_id", "") or "")
                    if wid and wid in seen_dl:
                        continue
                    if wid:
                        seen_dl.add(wid)
                    per_box_ways.append(w_obj)
                if box_ways:
                    try:
                        sub_cf = cls._cache_file_for_bboxes(
                            [single_box], cache_dir=cache_dir, include_railways=need_rail
                        )
                        sub_cf.parent.mkdir(parents=True, exist_ok=True)
                        sub_cf.write_text(json.dumps(box_ways), encoding="utf-8")
                    except OSError as exc:
                        QgsMessageLog.logMessage(
                            f"Could not write per-corridor OSM street cache: {exc}",
                            "EnvironmentalDataInterpolator",
                            Qgis.MessageLevel.Warning,
                        )
            downloaded_ways = per_box_ways

        if downloaded_ways:
            _emit_sub("Indexing & caching OpenStreetMap street graph locally...", 92)
            merged_ways: list[dict[str, object]] = []
            seen_union: set[str] = set()
            for w_obj in [*downloaded_ways, *overlap_ways]:
                wid = str(w_obj.get("osm_id", "") or "")
                if wid and wid in seen_union:
                    continue
                if wid:
                    seen_union.add(wid)
                merged_ways.append(w_obj)
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(merged_ways), encoding="utf-8")
            except OSError as exc:
                QgsMessageLog.logMessage(
                    f"Could not write OSM street cache {cache_file.name}: {exc}",
                    "EnvironmentalDataInterpolator",
                    Qgis.MessageLevel.Warning,
                )
            lyr = build_road_layer_from_ways(merged_ways)
            if lyr is not None and lyr.featureCount() > 0:
                msg = (
                    f"Downloaded OpenStreetMap street network "
                    f"({lyr.featureCount()} street ways across {len(bboxes)} corridor(s))."
                )
                _emit_sub(f"OpenStreetMap street network ready ({lyr.featureCount():,} ways).", 100)
                return lyr, msg

        if len(overlap_ways) >= 15:
            lyr = build_road_layer_from_ways(overlap_ways)
            if lyr is not None and lyr.featureCount() > 0:
                _emit_sub(f"Loaded partial cached OSM network ({lyr.featureCount():,} ways).", 100)
                return (
                    lyr,
                    f"Loaded overlapping cached OpenStreetMap street network ({lyr.featureCount()} ways).",
                )

        _emit_sub("OpenStreetMap server unreachable; falling back to kinematic curve.", 100)
        return None, f"Auto OpenStreetMap download unavailable ({last_err}); used kinematic fallback."
