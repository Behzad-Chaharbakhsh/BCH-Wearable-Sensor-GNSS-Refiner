# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""WGS84 ellipsoidal geodesy and antimeridian/polar-safe metric projections."""

from __future__ import annotations

import math
import threading
from typing import Optional, Sequence

import numpy as np
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsCsException,
    QgsDistanceArea,
    QgsLineString,
    QgsPointXY,
)

from .models import LonLat, PositionRecord

_THREAD_LOCAL = threading.local()
CHI2_2D_95_SCALE = math.sqrt(-2.0 * math.log(0.05))  # ~2.447746830680816


def _get_distance_area() -> QgsDistanceArea:
    da = getattr(_THREAD_LOCAL, "distance_area", None)
    if da is None or not da.willUseEllipsoid():
        ctx = QgsCoordinateTransformContext()
        crs_wgs84 = QgsCoordinateReferenceSystem.fromEpsgId(4326)
        da = QgsDistanceArea()
        da.setSourceCrs(crs_wgs84, ctx)
        da.setEllipsoid("WGS84")
        _THREAD_LOCAL.distance_area = da
    return da


def is_valid_lon_lat(lon: float, lat: float) -> bool:
    """Validate finite WGS84 coordinates and reject (0.0, 0.0) Null Island."""
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    if abs(lat) > 90.0 or abs(lon) > 180.0:
        return False
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return False
    return True


def normalize_longitude_deg(lon: float) -> float:
    """Wrap longitude into [-180.0, 180.0], preserving +180.0 when exact."""
    if not math.isfinite(lon):
        return 0.0
    wrapped = ((lon + 180.0) % 360.0) - 180.0
    if wrapped == -180.0 and lon > 0.0:
        return 180.0
    return wrapped


def safe_azimuth_deg(ve: float, vn: float) -> float:
    """Compute clockwise azimuth from North in [0.0, 360.0), guarding IEEE-754 wrap."""
    if not (math.isfinite(ve) and math.isfinite(vn)):
        return 0.0
    if abs(ve) < 1e-12 and abs(vn) < 1e-12:
        return 0.0
    az = math.degrees(math.atan2(ve, vn)) % 360.0
    if az >= 360.0 or az < 0.0 or not math.isfinite(az):
        return 0.0
    return az


def ellipsoidal_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Exact WGS84 ellipsoidal geodesic distance in meters via QgsDistanceArea."""
    if abs(lat1 - lat2) < 1e-12 and abs(lon1 - lon2) < 1e-12:
        return 0.0
    da = _get_distance_area()
    dist = float(da.measureLine(QgsPointXY(float(lon1), float(lat1)), QgsPointXY(float(lon2), float(lat2))))
    return dist if (math.isfinite(dist) and dist >= 0.0) else 0.0


def _as_lon_lat_pair(coord: LonLat | Sequence[float]) -> tuple[float, float]:
    if isinstance(coord, LonLat):
        return float(coord.lon), float(coord.lat)
    return float(coord[0]), float(coord[1])


def polyline_length_m(coordinates: Sequence[LonLat | Sequence[float]]) -> float:
    """Compute WGS84 ellipsoidal arc-length of a sequence of (lon, lat) coordinates."""
    if len(coordinates) < 2:
        return 0.0
    pts = [QgsPointXY(*_as_lon_lat_pair(c)) for c in coordinates]
    da = _get_distance_area()
    dist = float(da.measureLine(pts))
    return dist if (math.isfinite(dist) and dist >= 0.0) else 0.0


ellipsoidal_polyline_length_m = polyline_length_m


def cumulative_arc_lengths_m(coordinates: Sequence[LonLat | Sequence[float]]) -> np.ndarray:
    """Return cumulative WGS84 geodesic arc-lengths in meters along (lon, lat) vertices."""
    n_pts = len(coordinates)
    if n_pts == 0:
        return np.zeros(0, dtype=np.float64)
    cum = np.zeros(n_pts, dtype=np.float64)
    da = _get_distance_area()
    prev_lon, prev_lat = _as_lon_lat_pair(coordinates[0])
    for idx in range(1, n_pts):
        cur_lon, cur_lat = _as_lon_lat_pair(coordinates[idx])
        if abs(cur_lat - prev_lat) < 1e-12 and abs(cur_lon - prev_lon) < 1e-12:
            step = 0.0
        else:
            step = float(da.measureLine(QgsPointXY(prev_lon, prev_lat), QgsPointXY(cur_lon, cur_lat)))
            if not math.isfinite(step) or step < 0.0:
                step = 0.0
        cum[idx] = cum[idx - 1] + step
        prev_lon, prev_lat = cur_lon, cur_lat
    return cum


def initial_azimuth_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute initial forward WGS84 geodesic azimuth in [0.0, 360.0) clockwise from North."""
    if abs(lat1 - lat2) < 1e-12 and abs(lon1 - lon2) < 1e-12:
        return 0.0
    da = _get_distance_area()
    bearing_rad = float(da.bearing(QgsPointXY(float(lon1), float(lat1)), QgsPointXY(float(lon2), float(lat2))))
    if not math.isfinite(bearing_rad):
        return 0.0
    az = (math.degrees(bearing_rad) + 360.0) % 360.0
    if az >= 360.0 or az < 0.0:
        return 0.0
    return az


def project_geodesic(lat: float, lon: float, distance_m: float, azimuth_deg: float) -> tuple[float, float]:
    """Solve direct WGS84 geodesic problem returning (lat_deg, lon_deg)."""
    if distance_m <= 1e-9:
        return float(lat), normalize_longitude_deg(float(lon))
    da = _get_distance_area()
    pt = da.computeSpheroidProject(
        QgsPointXY(float(lon), float(lat)),
        float(distance_m),
        math.radians(float(azimuth_deg)),
    )
    proj_lat = max(-90.0, min(90.0, float(pt.y())))
    proj_lon = normalize_longitude_deg(float(pt.x()))
    return proj_lat, proj_lon


def robust_geographic_origin(
    lats: Sequence[float] | np.ndarray,
    lons: Sequence[float] | np.ndarray,
) -> tuple[float, float]:
    """Compute antimeridian-safe coordinate median (lat_0, lon_0) in degrees."""
    lat_arr = np.asarray(lats, dtype=np.float64)
    lon_arr = np.asarray(lons, dtype=np.float64)
    if lat_arr.size == 0 or lon_arr.size == 0:
        raise ValueError("Cannot compute geographic origin from an empty coordinate sequence.")

    lat_0 = float(np.median(lat_arr))
    lon_rad = np.deg2rad(lon_arr)
    mean_sin = float(np.mean(np.sin(lon_rad)))
    mean_cos = float(np.mean(np.cos(lon_rad)))
    if abs(mean_sin) < 1e-12 and abs(mean_cos) < 1e-12:
        bar_lon = float(lon_arr[0])
    else:
        bar_lon = math.degrees(math.atan2(mean_sin, mean_cos))

    delta_lon = ((lon_arr - bar_lon + 180.0) % 360.0) - 180.0
    med_delta = float(np.median(delta_lon))
    raw_lon_0 = bar_lon + med_delta
    if abs(abs(raw_lon_0) - 180.0) < 1e-12 and np.any(lon_arr > 0.0) and not np.any(lon_arr < 0.0):
        lon_0 = 180.0
    else:
        lon_0 = normalize_longitude_deg(raw_lon_0)
    return lat_0, lon_0


def _extract_valid_lat_lon_arrays(
    coordinates: Sequence[LonLat | Sequence[float]],
) -> tuple[np.ndarray, np.ndarray]:
    valid_lats: list[float] = []
    valid_lons: list[float] = []
    for item in coordinates:
        if isinstance(item, LonLat):
            lat, lon = float(item.lat), float(item.lon)
        else:
            lat, lon = float(item[0]), float(item[1])
        if is_valid_lon_lat(lon, lat):
            valid_lats.append(lat)
            valid_lons.append(lon)
    return np.asarray(valid_lats, dtype=np.float64), np.asarray(valid_lons, dtype=np.float64)


def detect_projected_epsg(coordinates: Sequence[LonLat | Sequence[float]]) -> Optional[int]:
    """Detect polar/Norway/Svalbard/antimeridian-safe metric EPSG code from (lat, lon) or LonLat."""
    lats, lons = _extract_valid_lat_lon_arrays(coordinates)
    if lats.size == 0:
        return None

    lat_0, lon_0 = robust_geographic_origin(lats, lons)
    if lat_0 > 84.0:
        return 32661
    if lat_0 < -80.0:
        return 32761

    zone = min(60, max(1, int(math.floor((lon_0 + 180.0) / 6.0)) + 1))
    if 56.0 <= lat_0 < 64.0 and 3.0 <= lon_0 < 12.0:
        zone = 32
    elif 72.0 <= lat_0 <= 84.0 and 0.0 <= lon_0 < 42.0:
        if lon_0 < 9.0:
            zone = 31
        elif lon_0 < 21.0:
            zone = 33
        elif lon_0 < 33.0:
            zone = 35
        else:
            zone = 37

    return (32600 + zone) if lat_0 >= 0.0 else (32700 + zone)


class MetricProjector:
    """Thread-safe local Transverse Mercator / Polar Stereographic metric projector (ENU meters)."""

    def __init__(self, lat_0: float, lon_0: float, detected_epsg: Optional[int] = None) -> None:
        self.lat_0 = float(lat_0)
        self.lon_0 = normalize_longitude_deg(float(lon_0))
        if detected_epsg is None:
            self.detected_epsg = detect_projected_epsg([(self.lat_0, self.lon_0)])
        else:
            self.detected_epsg = int(detected_epsg)

        if abs(self.lat_0) > 88.5:
            pole_lat = 90.0 if self.lat_0 >= 0.0 else -90.0
            proj_str = (
                f"+proj=stere +lat_0={pole_lat:.1f} +lon_0={self.lon_0:.10f} "
                "+k=1 +x_0=0 +y_0=0 +ellps=WGS84 +units=m +no_defs"
            )
        else:
            proj_str = (
                f"+proj=tmerc +lat_0={self.lat_0:.10f} +lon_0={self.lon_0:.10f} "
                "+k=1 +x_0=0 +y_0=0 +ellps=WGS84 +units=m +no_defs"
            )

        self._ctx = QgsCoordinateTransformContext()
        self.wgs84_crs = QgsCoordinateReferenceSystem.fromEpsgId(4326)
        self.metric_crs = QgsCoordinateReferenceSystem.fromProj(proj_str)
        if not self.metric_crs.isValid() and self.detected_epsg is not None:
            self.metric_crs = QgsCoordinateReferenceSystem.fromEpsgId(self.detected_epsg)
        if not self.metric_crs.isValid():
            raise ValueError(f"Failed to initialize valid metric CRS for origin ({self.lat_0}, {self.lon_0}).")

        self._fwd = QgsCoordinateTransform(self.wgs84_crs, self.metric_crs, self._ctx)
        self._inv = QgsCoordinateTransform(self.metric_crs, self.wgs84_crs, self._ctx)

    @classmethod
    def from_positions(cls, positions: Sequence[PositionRecord]) -> "MetricProjector":
        """Construct projector centered on valid PositionRecord coordinates."""
        lats = [float(p.latitude) for p in positions if is_valid_lon_lat(p.longitude, p.latitude)]
        lons = [float(p.longitude) for p in positions if is_valid_lon_lat(p.longitude, p.latitude)]
        if not lats:
            raise ValueError("Cannot construct MetricProjector: no valid position coordinates.")
        lat_0, lon_0 = robust_geographic_origin(lats, lons)
        epsg = detect_projected_epsg(list(zip(lats, lons)))
        return cls(lat_0=lat_0, lon_0=lon_0, detected_epsg=epsg)

    @classmethod
    def from_coordinates(cls, coordinates: Sequence[LonLat | Sequence[float]]) -> "MetricProjector":
        """Construct projector from (lat, lon) pairs or LonLat instances."""
        lats, lons = _extract_valid_lat_lon_arrays(coordinates)
        if lats.size == 0:
            raise ValueError("Cannot construct MetricProjector: no valid coordinates.")
        lat_0, lon_0 = robust_geographic_origin(lats, lons)
        epsg = detect_projected_epsg(coordinates)
        return cls(lat_0=lat_0, lon_0=lon_0, detected_epsg=epsg)

    def to_metric(self, lat: float, lon: float) -> tuple[float, float]:
        """Transform WGS84 (lat, lon) into local (east_m, north_m)."""
        try:
            pt = self._fwd.transform(QgsPointXY(float(lon), float(lat)))
        except QgsCsException as exc:
            raise ValueError(f"Forward projection failed for ({lat}, {lon}): {exc}") from exc
        return float(pt.x()), float(pt.y())

    forward = to_metric

    def to_wgs84(self, east_m: float, north_m: float) -> tuple[float, float]:
        """Transform local (east_m, north_m) back into WGS84 (lat, lon)."""
        try:
            pt = self._inv.transform(QgsPointXY(float(east_m), float(north_m)))
        except QgsCsException as exc:
            raise ValueError(f"Inverse projection failed for ({east_m}, {north_m}): {exc}") from exc
        lat = max(-90.0, min(90.0, float(pt.y())))
        lon = normalize_longitude_deg(float(pt.x()))
        return lat, lon

    inverse = to_wgs84

    def forward_many(
        self,
        lats: Sequence[float] | np.ndarray,
        lons: Sequence[float] | np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Batch-transform WGS84 (lats, lons) into (east_arr, north_arr) via C++ QgsLineString."""
        lat_list = [float(v) for v in lats]
        lon_list = [float(v) for v in lons]
        if len(lat_list) != len(lon_list):
            raise ValueError("forward_many requires equal-length latitude and longitude sequences.")
        n_pts = len(lat_list)
        if n_pts == 0:
            return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64)
        for lat_v, lon_v in zip(lat_list, lon_list):
            if not (math.isfinite(lat_v) and math.isfinite(lon_v) and abs(lat_v) <= 90.0 and abs(lon_v) <= 180.0):
                raise ValueError(f"Invalid WGS84 coordinate in forward_many: ({lat_v}, {lon_v})")
        if n_pts == 1:
            e, n = self.to_metric(lat_list[0], lon_list[0])
            return np.array([e], dtype=np.float64), np.array([n], dtype=np.float64)

        line = QgsLineString(lon_list, lat_list)
        try:
            line.transform(self._fwd)
        except QgsCsException as exc:
            raise ValueError(f"Batch forward projection failed: {exc}") from exc
        east_arr = np.fromiter((line.xAt(i) for i in range(n_pts)), dtype=np.float64, count=n_pts)
        north_arr = np.fromiter((line.yAt(i) for i in range(n_pts)), dtype=np.float64, count=n_pts)
        if not (np.all(np.isfinite(east_arr)) and np.all(np.isfinite(north_arr))):
            raise ValueError("Batch forward projection produced non-finite metric coordinates.")
        return east_arr, north_arr

    def to_metric_many(
        self,
        lats: Sequence[float] | np.ndarray,
        lons: Sequence[float] | np.ndarray,
    ) -> np.ndarray:
        """Batch-transform WGS84 (lats, lons) into an (N, 2) float64 array of [east_m, north_m]."""
        east_arr, north_arr = self.forward_many(lats, lons)
        if east_arr.size == 0:
            return np.zeros((0, 2), dtype=np.float64)
        return np.column_stack((east_arr, north_arr))

    def inverse_many(
        self,
        east_arr: Sequence[float] | np.ndarray,
        north_arr: Sequence[float] | np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Batch-transform local (east_arr, north_arr) back into (lat_arr, lon_arr)."""
        e_list = [float(v) for v in east_arr]
        n_list = [float(v) for v in north_arr]
        if len(e_list) != len(n_list):
            raise ValueError("inverse_many requires equal-length east and north sequences.")
        n_pts = len(e_list)
        if n_pts == 0:
            return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64)
        for ev, nv in zip(e_list, n_list):
            if not (math.isfinite(ev) and math.isfinite(nv)):
                raise ValueError(f"Non-finite metric coordinate in inverse_many: ({ev}, {nv})")
        if n_pts == 1:
            lat, lon = self.to_wgs84(e_list[0], n_list[0])
            return np.array([lat], dtype=np.float64), np.array([lon], dtype=np.float64)

        line = QgsLineString(e_list, n_list)
        try:
            line.transform(self._inv)
        except QgsCsException as exc:
            raise ValueError(f"Batch inverse projection failed: {exc}") from exc
        raw_y = np.fromiter((line.yAt(i) for i in range(n_pts)), dtype=np.float64, count=n_pts)
        lon_raw = np.fromiter((line.xAt(i) for i in range(n_pts)), dtype=np.float64, count=n_pts)
        if not (np.all(np.isfinite(raw_y)) and np.all(np.isfinite(lon_raw))):
            raise ValueError("Batch inverse projection produced non-finite WGS84 coordinates.")
        lat_arr = np.clip(raw_y, -90.0, 90.0)
        lon_arr = ((lon_raw + 180.0) % 360.0) - 180.0
        return lat_arr, lon_arr

    def to_wgs84_many(self, en_coords: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Batch-transform (N, 2) metric array [east_m, north_m] into (lat_arr, lon_arr)."""
        arr = np.asarray(en_coords, dtype=np.float64)
        if arr.size == 0:
            return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64)
        return self.inverse_many(arr[:, 0], arr[:, 1])


LocalTangentProjector = MetricProjector
LocalMetricProjector = MetricProjector


def _shoelace_area2(pts: Sequence[tuple[float, float]]) -> float:
    """Compute twice the signed planar area in (lon, lat); > 0 indicates counter-clockwise."""
    n_pts = len(pts)
    if n_pts < 3:
        return 0.0
    area2 = 0.0
    for idx in range(n_pts):
        nxt = (idx + 1) % n_pts
        area2 += pts[idx][0] * pts[nxt][1] - pts[nxt][0] * pts[idx][1]
    return area2


def _clip_polygon_lon_halfplane(
    pts: Sequence[tuple[float, float]],
    bound_lon: float,
    keep_less_equal: bool,
) -> list[tuple[float, float]]:
    """Sutherland-Hodgman polygon half-plane clip against vertical meridian lon == bound_lon."""
    n_pts = len(pts)
    if n_pts < 3:
        return []
    clipped: list[tuple[float, float]] = []
    for idx in range(n_pts):
        x1, y1 = pts[idx]
        x2, y2 = pts[(idx + 1) % n_pts]
        in1 = (x1 <= bound_lon) if keep_less_equal else (x1 >= bound_lon)
        in2 = (x2 <= bound_lon) if keep_less_equal else (x2 >= bound_lon)
        if in1 and in2:
            clipped.append((x2, y2))
        elif in1 and not in2:
            dx = x2 - x1
            frac = max(0.0, min(1.0, (bound_lon - x1) / dx)) if abs(dx) > 1e-15 else 0.0
            clipped.append((bound_lon, y1 + frac * (y2 - y1)))
        elif (not in1) and in2:
            dx = x2 - x1
            frac = max(0.0, min(1.0, (bound_lon - x1) / dx)) if abs(dx) > 1e-15 else 0.0
            clipped.append((bound_lon, y1 + frac * (y2 - y1)))
            clipped.append((x2, y2))
    return clipped


def _finalize_ccw_ring(
    raw_pts: Sequence[tuple[float, float]],
    dedup_tol: float = 1e-12,
) -> list[LonLat]:
    """Clamp to [-180, 180]x[-90, 90], remove duplicate adjacent vertices, enforce CCW, and close."""
    cleaned: list[tuple[float, float]] = []
    for rx, ry in raw_pts:
        cx = max(-180.0, min(180.0, float(rx)))
        cy = max(-90.0, min(90.0, float(ry)))
        if cleaned and math.hypot(cx - cleaned[-1][0], cy - cleaned[-1][1]) <= dedup_tol:
            continue
        cleaned.append((cx, cy))
    while len(cleaned) >= 2 and math.hypot(cleaned[-1][0] - cleaned[0][0], cleaned[-1][1] - cleaned[0][1]) <= dedup_tol:
        cleaned.pop()
    if len(cleaned) < 3:
        return []
    area2 = _shoelace_area2(cleaned)
    if abs(area2) <= 1e-18:
        return []
    if area2 < 0.0:
        cleaned.reverse()
    ring = [LonLat(lon=px, lat=py) for px, py in cleaned]
    ring.append(ring[0])
    return ring


def uncertainty_ellipse_polygons(
    lat: float,
    lon: float,
    sigma_along_m: float,
    sigma_cross_m: float,
    azimuth_deg: float,
    scale_to_95: float = CHI2_2D_95_SCALE,
    n_vertices: int = 36,
) -> list[list[LonLat]]:
    """Construct RFC 7946 § 3.1.6 & § 3.1.9 counter-clockwise uncertainty ellipse ring(s).

    Returns a 1-element list for standard polygons and a 2-element list (for MultiPolygon)
    when the ellipse straddles the ±180° antimeridian.
    """
    n_verts = max(12, int(n_vertices))
    a_m = max(0.1, float(scale_to_95) * max(0.0, float(sigma_along_m)))
    b_m = max(0.1, float(scale_to_95) * max(0.0, float(sigma_cross_m)))
    psi = math.radians(float(azimuth_deg) if math.isfinite(float(azimuth_deg)) else 0.0)
    sin_psi = math.sin(psi)
    cos_psi = math.cos(psi)

    lon_c = normalize_longitude_deg(float(lon))
    lat_c = max(-90.0, min(90.0, float(lat)))
    da = _get_distance_area()
    origin_pt = QgsPointXY(lon_c, lat_c)
    unwrapped: list[tuple[float, float]] = []

    for j in range(n_verts):
        theta = (2.0 * math.pi * j) / n_verts
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)
        de = a_m * cos_t * sin_psi - b_m * sin_t * cos_psi
        dn = a_m * cos_t * cos_psi + b_m * sin_t * sin_psi
        dist = math.hypot(de, dn)
        bearing = math.atan2(de, dn)
        pt = da.computeSpheroidProject(origin_pt, dist, bearing)
        v_lon_wrapped = normalize_longitude_deg(float(pt.x()))
        v_lat = max(-90.0, min(90.0, float(pt.y())))
        v_lon_unwrapped = lon_c + (((v_lon_wrapped - lon_c + 180.0) % 360.0) - 180.0)
        unwrapped.append((v_lon_unwrapped, v_lat))

    if _shoelace_area2(unwrapped) < 0.0:
        unwrapped.reverse()

    min_lon = min(p[0] for p in unwrapped)
    max_lon = max(p[0] for p in unwrapped)

    if min_lon >= -180.0 and max_lon <= 180.0:
        ring = [LonLat(lon=px, lat=py) for px, py in unwrapped]
        ring.append(ring[0])
        return [ring]

    candidate_pieces: list[list[tuple[float, float]]] = []
    if max_lon > 180.0:
        piece_le = _clip_polygon_lon_halfplane(unwrapped, 180.0, keep_less_equal=True)
        piece_ge = _clip_polygon_lon_halfplane(unwrapped, 180.0, keep_less_equal=False)
        candidate_pieces.append(piece_le)
        candidate_pieces.append([(px - 360.0, py) for px, py in piece_ge])
    elif min_lon < -180.0:
        piece_ge = _clip_polygon_lon_halfplane(unwrapped, -180.0, keep_less_equal=False)
        piece_le = _clip_polygon_lon_halfplane(unwrapped, -180.0, keep_less_equal=True)
        candidate_pieces.append(piece_ge)
        candidate_pieces.append([(px + 360.0, py) for px, py in piece_le])

    rings: list[list[LonLat]] = []
    for piece in candidate_pieces:
        fin = _finalize_ccw_ring(piece)
        if len(fin) >= 4:
            rings.append(fin)
    return rings


def uncertainty_ellipse_polygon(
    lat: float,
    lon: float,
    sigma_along_m: float,
    sigma_cross_m: float,
    azimuth_deg: float,
    scale_to_95: float = CHI2_2D_95_SCALE,
    n_vertices: int = 36,
) -> list[LonLat]:
    """Construct a single closed counter-clockwise RFC 7946 WGS84 uncertainty ellipse ring."""
    rings = uncertainty_ellipse_polygons(
        lat=lat,
        lon=lon,
        sigma_along_m=sigma_along_m,
        sigma_cross_m=sigma_cross_m,
        azimuth_deg=azimuth_deg,
        scale_to_95=scale_to_95,
        n_vertices=n_vertices,
    )
    if not rings:
        c = LonLat(lon=normalize_longitude_deg(float(lon)), lat=max(-90.0, min(90.0, float(lat))))
        return [c, c, c, c]
    if len(rings) == 1:
        return rings[0]
    return max(rings, key=lambda r: _shoelace_area2([(p.lon, p.lat) for p in r[:-1]]))


def split_antimeridian_linestring(
    coordinates: Sequence[LonLat | Sequence[float]],
) -> list[list[LonLat]]:
    """Split a WGS84 polyline across ±180° per RFC 7946 § 3.1.9 so consecutive |dlon| <= 180°."""
    if len(coordinates) < 2:
        return []

    first_lon, first_lat = _as_lon_lat_pair(coordinates[0])
    first_lon = normalize_longitude_deg(first_lon)
    first_lat = max(-90.0, min(90.0, first_lat))

    parts: list[list[LonLat]] = []
    current: list[LonLat] = [LonLat(lon=first_lon, lat=first_lat)]

    for idx in range(1, len(coordinates)):
        raw_lon2, raw_lat2 = _as_lon_lat_pair(coordinates[idx])
        lon2 = normalize_longitude_deg(raw_lon2)
        lat2 = max(-90.0, min(90.0, raw_lat2))
        lon1 = current[-1].lon
        lat1 = current[-1].lat
        dlon = lon2 - lon1

        if abs(dlon) <= 180.0:
            current.append(LonLat(lon=lon2, lat=lat2))
            continue

        if dlon < -180.0:
            # Eastward crossing across +180.0 -> -180.0
            lon2_unwrapped = lon2 + 360.0
            denom = lon2_unwrapped - lon1
            frac = max(0.0, min(1.0, (180.0 - lon1) / denom)) if abs(denom) > 1e-15 else 0.0
            lat_cross = max(-90.0, min(90.0, lat1 + frac * (lat2 - lat1)))
            if abs(lon1 - 180.0) <= 1e-7 and abs(lat1 - lat_cross) <= 1e-7:
                current[-1] = LonLat(lon=180.0, lat=lat_cross)
            else:
                current.append(LonLat(lon=180.0, lat=lat_cross))
            if len(current) >= 2:
                parts.append(current)
            current = [LonLat(lon=-180.0, lat=lat_cross)]
            if abs(lon2 - (-180.0)) > 1e-7 or abs(lat2 - lat_cross) > 1e-7:
                current.append(LonLat(lon=lon2, lat=lat2))
        else:
            # Westward crossing across -180.0 -> +180.0
            lon2_unwrapped = lon2 - 360.0
            denom = lon2_unwrapped - lon1
            frac = max(0.0, min(1.0, (-180.0 - lon1) / denom)) if abs(denom) > 1e-15 else 0.0
            lat_cross = max(-90.0, min(90.0, lat1 + frac * (lat2 - lat1)))
            if abs(lon1 - (-180.0)) <= 1e-7 and abs(lat1 - lat_cross) <= 1e-7:
                current[-1] = LonLat(lon=-180.0, lat=lat_cross)
            else:
                current.append(LonLat(lon=-180.0, lat=lat_cross))
            if len(current) >= 2:
                parts.append(current)
            current = [LonLat(lon=180.0, lat=lat_cross)]
            if abs(lon2 - 180.0) > 1e-7 or abs(lat2 - lat_cross) > 1e-7:
                current.append(LonLat(lon=lon2, lat=lat2))

    if len(current) >= 2:
        parts.append(current)
    elif not parts and current:
        parts.append([current[0], current[0]])

    return parts


def detect_traffic_hand(lat: float, lon: float) -> str:
    """Return 'left' for Left-Hand Traffic countries/regions and 'right' otherwise."""
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return "right"
    la = float(lat)
    lo = normalize_longitude_deg(float(lon))

    # 1. UK & Ireland (excluding continental France/Belgium channel coast)
    if 49.90 <= la <= 60.95 and -10.80 <= lo <= 1.78:
        if not (la < 51.05 and lo > 1.30) and not (la < 50.10 and lo > -2.00):
            return "left"

    # 2. Cyprus & Malta
    if (34.50 <= la <= 35.75 and 32.20 <= lo <= 34.65) or (
        35.78 <= la <= 36.10 and 14.18 <= lo <= 14.58
    ):
        return "left"

    # 3. Japan (Honshu, Hokkaido, Kyushu, Shikoku, Okinawa — excluding Korean peninsula & Russia)
    if (
        (30.00 <= la <= 45.60 and 129.55 <= lo <= 146.00 and not (la > 34.80 and lo < 130.10))
        or (24.00 <= la < 30.00 and 122.90 <= lo <= 132.00)
    ):
        return "left"

    # 4. Australia, New Zealand, Papua New Guinea, Fiji
    if (-48.00 <= la <= -10.00 and 112.00 <= lo <= 180.00) or (
        -11.50 <= la <= -1.00 and 140.80 <= lo <= 156.00
    ):
        return "left"

    # 5. Hong Kong & Macau (distinct from mainland China RHT at lat >= 22.55)
    if (22.14 <= la <= 22.54 and 113.82 <= lo <= 114.44) or (
        22.10 <= la <= 22.22 and 113.52 <= lo <= 113.60
    ):
        return "left"

    # 6. Indian Subcontinent (India, Pakistan, Bangladesh, Sri Lanka, Nepal, Bhutan)
    if 5.80 <= la <= 35.50 and 61.50 <= lo <= 92.80:
        if not (la > 29.50 and lo < 66.20) and not (la > 30.50 and lo > 80.50):
            return "left"
    if 21.50 <= la <= 28.50 and 88.00 <= lo <= 97.40 and la <= 28.20:
        return "left"

    # 7. Southeast Asia LHT (Thailand, Malaysia, Singapore, Indonesia, Brunei, Timor-Leste)
    if -11.20 <= la <= 6.80 and 95.00 <= lo <= 141.00:
        if not (la > 4.50 and lo > 119.30):  # Exclude southern Philippines
            return "left"
    if 6.80 < la <= 20.45 and 97.30 <= lo <= 105.65:
        # Thailand (exclude Cambodia/Vietnam/Myanmar)
        if lo >= 98.20 and not (la < 14.30 and lo > 102.60) and not (la > 18.00 and lo > 101.20):
            return "left"

    # 8. Southern & Eastern Africa LHT (South Africa, Kenya, Tanzania, Uganda, Zambia, Zimbabwe,
    #    Botswana, Namibia, Mozambique, Malawi, Lesotho, Eswatini, Mauritius)
    if -35.00 <= la <= -8.50 and 11.50 <= lo <= 41.00:
        if not (la > -18.00 and lo < 22.00):  # Exclude Angola (RHT)
            return "left"
    if -8.50 < la <= 4.50 and 29.50 <= lo <= 42.00:
        return "left"

    # 9. Guyana, Suriname & Caribbean LHT (Jamaica, Bahamas, Trinidad)
    if (1.20 <= la <= 8.60 and -61.40 <= lo <= -53.95) or (
        17.65 <= la <= 18.55 and -78.40 <= lo <= -76.15
    ):
        return "left"

    return "right"
