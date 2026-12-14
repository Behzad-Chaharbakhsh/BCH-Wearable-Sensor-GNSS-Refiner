# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic spatio-temporal trajectory reconstruction orchestrator (MergeEngine)."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import replace
import inspect
import math
import os
from typing import Callable, Optional, Sequence

import numpy as np
from qgis.core import QgsFeedback, QgsVectorLayer

from .filters import (
    DwellCluster,
    classify_measure_record,
    compute_local_anchor_modes,
    detect_stay_points,
    filter_multipath_outliers,
    is_dwell_interval,
    is_transit_interval,
    segment_sessions,
)
from .geodesy import (
    MetricProjector,
    cumulative_arc_lengths_m,
    ellipsoidal_polyline_length_m,
    safe_azimuth_deg,
)
from .interpolators import (
    RAYLEIGH_Q95_UNIT,
    HermiteSessionCurve,
    calibrate_conformal_q95_by_mode,
    compute_unnormalized_sigmas,
    scale_uncertainty_to_95,
)
from .io_handlers import (
    build_field_order,
    format_utc,
    fuse_cotimestamped_positions,
    infer_field_types,
    sanitize_measure_records,
)
from .models import (
    EngineOptions,
    LonLat,
    MeasureRecord,
    MergeDiagnostics,
    MergedRecord,
    MergeResult,
    PositionRecord,
    TrajectorySegment,
    describe_refinement_status,
    describe_scientific_method,
)
from .osm_fetcher import OverpassStreetFetcher
from .routing import LocalNetworkMatcher, OsrmNetworkMatcher, ParameterizedRoute, TransitRunInput

VALID_INTERPOLATION_METHODS: frozenset[str] = frozenset(
    {
        "auto_hybrid",
        "auto_osm_network",
        "offline_hmm_network",
        "online_osrm_network",
        "turn_damped_pchip",
        "kalman_rts",
        "corridor_metro",
        "linear_baseline",
    }
)


def infer_smart_engine_options(
    measures: Sequence[MeasureRecord],
    positions: Sequence[PositionRecord],
    all_en: np.ndarray,
    options: EngineOptions,
) -> EngineOptions:
    """Adapt engine thresholds to empirical sensor cadence, GNSS accuracy, and sparse app gaps."""
    m_ts = np.fromiter((float(m.timestamp) for m in measures), dtype=np.float64, count=len(measures))
    if len(m_ts) >= 2:
        m_diffs = np.diff(np.sort(m_ts))
        pos_m_diffs = m_diffs[m_diffs > 0.5]
        med_m_dt = float(np.median(pos_m_diffs)) if len(pos_m_diffs) > 0 else 60.0
    else:
        med_m_dt = 60.0

    exact_s = max(float(options.exact_match_seconds), min(20.0, max(6.0, round(0.25 * med_m_dt, 1))))

    accs = np.fromiter((float(p.accuracy_m) for p in positions), dtype=np.float64, count=len(positions))
    med_acc = float(np.median(accs)) if len(accs) > 0 else 8.0
    step_floor = 32.0
    if len(all_en) >= 3:
        steps = np.hypot(np.diff(all_en[:, 0]), np.diff(all_en[:, 1]))
        short_steps = steps[(steps >= 5.0) & (steps <= 55.0)]
        if len(short_steps) >= 5:
            step_floor = max(32.0, min(46.0, float(np.percentile(short_steps, 40.0)) * 1.15))
    dwell_rad = round(max(float(options.dwell_radius_m), min(52.0, max(step_floor, 2.5 * med_acc))), 1)

    return replace(
        options,
        exact_match_seconds=exact_s,
        dwell_radius_m=dwell_rad,
        max_dwell_gap_seconds=max(float(options.max_dwell_gap_seconds), 7200.0),
        max_interpolation_gap_seconds=max(float(options.max_interpolation_gap_seconds), 10800.0),
        extended_dwell_max_gap_seconds=max(float(options.extended_dwell_max_gap_seconds), 172800.0),
        extended_dwell_radius_m=max(float(options.extended_dwell_radius_m), max(85.0, 2.0 * dwell_rad)),
    )


def _invoke_progress_callback(
    callback: Optional[Callable[..., object]],
    message: str,
    percent: int,
) -> None:
    """Invoke either a 2-arg (message, percent) or 1-arg (percent) progress callback."""
    if callback is None:
        return
    pct = max(0, min(100, int(percent)))
    sig = None
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        sig = None

    if sig is not None:
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if not has_varargs and len(pos_params) == 1:
            callback(pct)
            return

    try:
        callback(str(message), pct)
    except TypeError:
        callback(pct)


class _DualMergeMethod:
    """Descriptor allowing both MergeEngine.merge(...) and MergeEngine(...).merge(...)."""

    def __init__(self, func: Callable[..., MergeResult]) -> None:
        self._func = func

    def __get__(
        self,
        instance: Optional["MergeEngine"],
        owner: Optional[type] = None,
    ) -> Callable[..., MergeResult]:
        target = instance if instance is not None else (owner() if owner is not None else MergeEngine())
        return self._func.__get__(target, owner or type(target))


def _align_untimestamped_positions(
    positions: Sequence[PositionRecord],
    t_min: float,
    t_max: float,
) -> list[PositionRecord]:
    """Map untimestamped geometry tracks proportionally by cumulative geodesic arc-length."""
    n_pos = len(positions)
    if n_pos == 0:
        return []
    coords = [LonLat(lon=float(p.longitude), lat=float(p.latitude)) for p in positions]
    cum_s = cumulative_arc_lengths_m(coords)
    total_s = float(cum_s[-1]) if len(cum_s) > 0 else 0.0
    raw_span_t = float(t_max - t_min)
    if raw_span_t > 0.0:
        span_t = raw_span_t
    elif n_pos > 1:
        span_t = max(float(n_pos - 1), total_s / 5.0)
    else:
        span_t = 0.0

    aligned: list[PositionRecord] = []
    for idx, pos in enumerate(positions):
        if total_s > 1e-6 and span_t > 0.0:
            frac = float(cum_s[idx]) / total_s
        else:
            frac = idx / float(max(1, n_pos - 1))
        ts_val = min(253402300799.0, max(0.0, float(t_min + frac * span_t)))
        raw_copy = {k: v for k, v in pos.raw.items() if k != "_untimestamped"}
        raw_copy["_arc_length_aligned"] = "true"
        aligned.append(
            PositionRecord(
                source_row=int(pos.source_row),
                timestamp=ts_val,
                datetime_utc=format_utc(ts_val),
                latitude=float(pos.latitude),
                longitude=float(pos.longitude),
                accuracy_m=max(float(pos.accuracy_m), 15.0),
                speed_mps=pos.speed_mps,
                altitude_m=pos.altitude_m,
                is_outlier=False,
                outlier_reason="",
                raw=raw_copy,
            )
        )
    return aligned


def _anchor_local_azimuth_and_speed(
    idx: int,
    clean_en: np.ndarray,
    clean_ts: np.ndarray,
    session_ids: np.ndarray,
    is_stationary: bool,
) -> tuple[float, float]:
    if is_stationary or len(clean_en) < 2:
        return 0.0, 0.0
    m_pos = len(clean_en)
    vecs: list[np.ndarray] = []
    spds: list[float] = []
    if idx + 1 < m_pos and session_ids[idx + 1] == session_ids[idx]:
        dv = clean_en[idx + 1] - clean_en[idx]
        dt = max(1e-6, float(clean_ts[idx + 1] - clean_ts[idx]))
        d = float(np.hypot(dv[0], dv[1]))
        if d > 1e-6:
            vecs.append(dv / d)
            spds.append(d / dt)
    if idx - 1 >= 0 and session_ids[idx - 1] == session_ids[idx]:
        dv = clean_en[idx] - clean_en[idx - 1]
        dt = max(1e-6, float(clean_ts[idx] - clean_ts[idx - 1]))
        d = float(np.hypot(dv[0], dv[1]))
        if d > 1e-6:
            vecs.append(dv / d)
            spds.append(d / dt)
    if not vecs:
        return 0.0, 0.0
    mean_v = np.mean(vecs, axis=0)
    az = safe_azimuth_deg(float(mean_v[0]), float(mean_v[1]))
    spd = float(sum(spds) / len(spds))
    return az, round(spd, 4)


class MergeEngine:
    """Unified spatio-temporal trajectory reconstruction and uncertainty engine."""

    def __init__(self, progress_callback: Optional[Callable[..., object]] = None) -> None:
        self.progress_callback = progress_callback

    @_DualMergeMethod
    def merge(
        self,
        measures: Sequence[MeasureRecord],
        positions: Sequence[PositionRecord],
        measure_fields: Sequence[str],
        options: EngineOptions = EngineOptions(),
        road_layer: Optional[QgsVectorLayer] = None,
        feedback: Optional[QgsFeedback] = None,
        progress_callback: Optional[Callable[..., object]] = None,
        sub_progress_callback: Optional[Callable[[str, int], None]] = None,
    ) -> MergeResult:
        """Reconstruct sensor trajectory, segments, conformal R95 ellipses, and diagnostics."""
        if not measures:
            raise ValueError("Cannot merge empty measurement sequence.")
        if not positions:
            raise ValueError("Cannot merge empty position sequence.")

        method_opt = (options.interpolation_method or "auto_hybrid").strip().lower()
        if method_opt not in VALID_INTERPOLATION_METHODS:
            raise ValueError(
                f"Unsupported interpolation_method {options.interpolation_method!r}; "
                f"expected one of {sorted(VALID_INTERPOLATION_METHODS)}."
            )

        active_cb = progress_callback if progress_callback is not None else self.progress_callback
        messages: list[str] = []

        def _sub_notify(sub_msg: str, sub_pct: int) -> None:
            _invoke_progress_callback(
                sub_progress_callback,
                str(sub_msg),
                max(0, min(100, int(sub_pct))),
            )

        def _notify(msg: str, pct: int) -> bool:
            _invoke_progress_callback(active_cb, msg, pct)
            if feedback is not None:
                feedback.setProgress(float(max(0, min(100, pct))))
                if feedback.isCanceled():
                    return False
            return True

        field_order = build_field_order(measure_fields)
        _sub_notify("Deduplicating sensor rows & masking warm-up sentinel zeros...", 15)
        if not _notify("Sanitizing measurements and GNSS positions...", 5):
            return self._empty_canceled_result(field_order, len(measures), len(positions), messages)

        sanitized_measures, ingest_stats = sanitize_measure_records(
            measures,
            measure_fields,
            mask_sentinel_zeros=bool(options.mask_sentinel_zeros),
            deduplicate=bool(options.deduplicate_measures),
        )
        if not sanitized_measures:
            raise ValueError("No valid measurement rows remain after sanitization.")

        raw_pos_count = len(positions)
        if all(p.raw.get("_untimestamped") == "true" for p in positions):
            working_positions = _align_untimestamped_positions(
                positions,
                t_min=float(sanitized_measures[0].timestamp),
                t_max=float(sanitized_measures[-1].timestamp),
            )
            messages.append(
                "Aligned untimestamped track geometry proportionally by cumulative "
                "geodesic arc-length across measurement timespan."
            )
        else:
            working_positions = list(positions)

        _sub_notify("Fusing co-timestamped GNSS observations...", 65)
        fused_positions = fuse_cotimestamped_positions(working_positions)
        if not fused_positions:
            raise ValueError("No valid WGS84 position coordinates remain after sanitization.")

        t_meas_lo = float(sanitized_measures[0].timestamp)
        t_meas_hi = float(sanitized_measures[-1].timestamp)
        pos_window_pad_s = max(
            172800.0,
            float(options.extended_dwell_max_gap_seconds),
            float(options.max_interpolation_gap_seconds),
            float(options.boundary_hold_seconds),
        )
        if len(fused_positions) > 8:
            fused_ts = [float(p.timestamp) for p in fused_positions]
            lo_idx = max(0, bisect_left(fused_ts, t_meas_lo - pos_window_pad_s) - 3)
            hi_idx = min(len(fused_positions), bisect_right(fused_ts, t_meas_hi + pos_window_pad_s) + 3)
            if 0 < (hi_idx - lo_idx) < len(fused_positions):
                n_unscoped = len(fused_positions)
                fused_positions = fused_positions[lo_idx:hi_idx]
                messages.append(
                    f"Scoped multi-campaign GNSS track from {n_unscoped} to "
                    f"{len(fused_positions)} anchors around measurement window."
                )

        # Keep chronologically sorted raw pre-filter GNSS timestamps for raw_latitude / refinement_shift_m audit
        raw_ref_positions = list(fused_positions)
        raw_ref_ts = np.fromiter(
            (float(p.timestamp) for p in raw_ref_positions),
            dtype=np.float64,
            count=len(raw_ref_positions),
        )

        projector = MetricProjector.from_positions(fused_positions)
        pos_lats = np.fromiter((p.latitude for p in fused_positions), dtype=np.float64, count=len(fused_positions))
        pos_lons = np.fromiter((p.longitude for p in fused_positions), dtype=np.float64, count=len(fused_positions))
        all_en = projector.to_metric_many(pos_lats, pos_lons)

        if bool(getattr(options, "smart_autopilot", False)):
            options = infer_smart_engine_options(sanitized_measures, fused_positions, all_en, options)
            messages.append(
                f"Smart AutoPilot: adapted dwell_radius={options.dwell_radius_m:.1f} m, "
                f"extended stationary hold <={options.extended_dwell_max_gap_seconds / 3600.0:.0f} h "
                f"(<={options.extended_dwell_radius_m:.0f} m), "
                f"transit gap <={options.max_interpolation_gap_seconds / 60.0:.0f} min."
            )

        _sub_notify("Peeling urban-canyon multipath & cellular tower bounce spikes...", 35)
        if not _notify("Filtering GNSS multipath spikes...", 18):
            return self._empty_canceled_result(
                field_order,
                ingest_stats["total_measures_raw"],
                raw_pos_count,
                messages,
                epsg=projector.detected_epsg,
            )

        clean_positions, flagged_outliers, keep_mask = filter_multipath_outliers(
            fused_positions,
            all_en,
            options,
        )
        clean_en = all_en[keep_mask]
        m_clean = len(clean_positions)
        clean_ts = np.fromiter((p.timestamp for p in clean_positions), dtype=np.float64, count=m_clean)
        clean_sigmas = np.maximum(
            np.fromiter((p.accuracy_m for p in clean_positions), dtype=np.float64, count=m_clean),
            1.0,
        )

        if flagged_outliers:
            messages.append(f"Flagged {len(flagged_outliers)} GNSS multipath/cellular spike outliers.")

        _sub_notify("Clustering stationary Stay Hubs (Huber M-estimator) & trajectory sessions...", 50)
        if not _notify("Detecting Stay-Point hubs and trajectory sessions...", 30):
            return self._partial_canceled_result(
                records=[],
                segments=[],
                clean_positions=clean_positions,
                flagged_outliers=flagged_outliers,
                field_order=field_order,
                ingest_stats=ingest_stats,
                raw_pos_count=raw_pos_count,
                dwell_count=0,
                q95_map={},
                epsg=projector.detected_epsg,
                messages=messages,
            )

        cluster_ids, clusters = detect_stay_points(clean_positions, clean_en, projector, options)
        session_ids = segment_sessions(clean_en, clean_ts, cluster_ids, options)
        local_anchor_modes = compute_local_anchor_modes(
            clean_positions,
            clean_en,
            clean_ts,
            cluster_ids,
            session_ids,
            options,
        )

        # Build per-session free-space fallback curves
        if method_opt in {"kalman_rts", "turn_damped_pchip", "corridor_metro", "linear_baseline"}:
            free_space_method = method_opt
        else:
            free_space_method = "auto_hybrid"

        session_slices: dict[int, tuple[int, int, HermiteSessionCurve]] = {}
        if m_clean > 0:
            s_idx = 0
            while s_idx < m_clean:
                s_end = s_idx
                cur_sid = int(session_ids[s_idx])
                while s_end + 1 < m_clean and int(session_ids[s_end + 1]) == cur_sid:
                    s_end += 1
                curve = HermiteSessionCurve(
                    en_coords=clean_en[s_idx:s_end + 1],
                    timestamps=clean_ts[s_idx:s_end + 1],
                    sigmas=clean_sigmas[s_idx:s_end + 1],
                    cluster_ids=cluster_ids[s_idx:s_end + 1],
                    projector=projector,
                    method=free_space_method,
                )
                session_slices[cur_sid] = (s_idx, s_end, curve)
                s_idx = s_end + 1

        # Identify transit intervals & optional network map-matching
        transit_scope_pad_s = max(
            3600.0,
            float(options.max_interpolation_gap_seconds),
            float(options.boundary_hold_seconds),
        )
        transit_interval_modes: dict[int, str] = {}
        for k in range(max(0, m_clean - 1)):
            if session_ids[k] != session_ids[k + 1]:
                continue
            if float(clean_ts[k + 1]) < (t_meas_lo - transit_scope_pad_s):
                continue
            if float(clean_ts[k]) > (t_meas_hi + transit_scope_pad_s):
                continue
            dt_k = float(clean_ts[k + 1] - clean_ts[k])
            d_k = float(np.hypot(*(clean_en[k + 1] - clean_en[k])))
            same_cl = bool(cluster_ids[k] > 0 and cluster_ids[k] == cluster_ids[k + 1])
            if is_dwell_interval(d_k, dt_k, same_cl, options):
                continue
            ok_tr, t_mode = is_transit_interval(d_k, dt_k, options)
            if ok_tr:
                transit_interval_modes[k] = t_mode

        network_routes: dict[int, ParameterizedRoute] = {}
        _sub_notify("Preparing kinematic curves & multimodal street routing...", 10)
        if not _notify("Reconstructing transit curves and map-matching...", 48):
            return self._partial_canceled_result(
                records=[],
                segments=[],
                clean_positions=clean_positions,
                flagged_outliers=flagged_outliers,
                field_order=field_order,
                ingest_stats=ingest_stats,
                raw_pos_count=raw_pos_count,
                dwell_count=len(clusters),
                q95_map={},
                epsg=projector.detected_epsg,
                messages=messages,
            )

        eff_road_layer = road_layer
        want_auto_osm = (
            eff_road_layer is None
            and bool(transit_interval_modes)
            and (
                method_opt == "auto_osm_network"
                or (
                    method_opt in {"auto_hybrid", "offline_hmm_network"}
                    and bool(getattr(options, "auto_fetch_osm_streets", False))
                )
            )
        )
        if want_auto_osm:
            _notify("Downloading / loading OpenStreetMap street network...", 52)
            osm_lyr, osm_msg = OverpassStreetFetcher.fetch_road_layer(
                positions=clean_positions,
                projector=projector,
                transit_leg_indices=sorted(transit_interval_modes.keys()),
                overpass_url=str(getattr(options, "overpass_url", "") or ""),
                feedback=feedback,
                sub_progress_callback=_sub_notify,
            )
            messages.append(osm_msg)
            if osm_lyr is not None:
                eff_road_layer = osm_lyr

        want_local = (method_opt in {"offline_hmm_network", "auto_osm_network"}) or (
            method_opt == "auto_hybrid" and eff_road_layer is not None
        )
        want_osrm = (not want_local or eff_road_layer is None) and (
            method_opt == "online_osrm_network"
            or (
                method_opt in {"auto_hybrid", "auto_osm_network"}
                and bool(options.prefer_network)
                and bool(options.osrm_base_url.strip())
            )
        )

        transit_runs, run_interval_indices = self._build_transit_runs(
            clean_positions=clean_positions,
            clean_en=clean_en,
            cluster_ids=cluster_ids,
            transit_interval_modes=transit_interval_modes,
        )

        active_local_matcher: Optional[LocalNetworkMatcher] = None
        if want_local and eff_road_layer is not None:
            _notify("Matching trajectory onto sidewalks, lanes & rail corridors...", 58)
            _sub_notify("Building spatial R-tree index over local street & rail graph...", 15)
            bounds = (
                (
                    float(np.min(clean_en[:, 0])),
                    float(np.min(clean_en[:, 1])),
                    float(np.max(clean_en[:, 0])),
                    float(np.max(clean_en[:, 1])),
                )
                if m_clean > 0
                else None
            )
            local_matcher = LocalNetworkMatcher(
                road_layer=eff_road_layer,
                projector=projector,
                trajectory_bounds_metric=bounds,
                max_snap_distance_m=float(options.max_snap_distance_m),
            )
            if not local_matcher.is_ready:
                messages.append(
                    "Supplied road_layer is empty or invalid; falling back to free-space interpolation."
                )
            else:
                active_local_matcher = local_matcher
                if transit_runs:
                    _sub_notify(
                        f"Running Viterbi HMM street map-matching across {len(transit_runs)} transit chain(s)...",
                        45,
                    )
                    orig_run_mode_by_k: dict[int, str] = {}
                    for tr_obj in transit_runs:
                        for k_m in run_interval_indices.get(tr_obj.run_id, []):
                            orig_run_mode_by_k[k_m] = tr_obj.movement_mode

                    matched_by_run = local_matcher.match_runs(transit_runs, feedback=feedback)
                    for r_id, leg_list in matched_by_run.items():
                        k_indices = run_interval_indices[r_id]
                        for leg_i, route_obj in enumerate(leg_list):
                            if route_obj is not None:
                                network_routes[k_indices[leg_i]] = route_obj

                    # Cross-mode street rescue for unmatched legs (e.g. pedestrian campus walkways
                    # inside a slightly faster chain, or vehicle boarding right after a walk)
                    street_rescue_runs: list[TransitRunInput] = []
                    street_rescue_meta: dict[int, tuple[int, str, float]] = {}
                    next_sr_id = 1
                    for k_int, t_mode in sorted(transit_interval_modes.items()):
                        if k_int in network_routes or t_mode == "rapid_transit":
                            continue
                        dt_int = max(1e-6, float(clean_ts[k_int + 1] - clean_ts[k_int]))
                        d_int = float(np.hypot(*(clean_en[k_int + 1] - clean_en[k_int])))
                        spd_int = d_int / dt_int
                        tried_m = orig_run_mode_by_k.get(k_int, "")
                        alt_modes: list[str] = []
                        if spd_int <= 3.4 and tried_m != "walking":
                            alt_modes.append("walking")
                        if 1.6 <= spd_int <= 13.5 and tried_m != "cycling":
                            alt_modes.append("cycling")
                        if spd_int >= 3.6 and tried_m != "driving":
                            alt_modes.append("driving")
                        for alt_m in alt_modes:
                            street_rescue_runs.append(
                                TransitRunInput(
                                    run_id=next_sr_id,
                                    positions=[clean_positions[k_int], clean_positions[k_int + 1]],
                                    metric_coords=clean_en[k_int:k_int + 2],
                                    movement_mode=alt_m,
                                    ease_in=bool(cluster_ids[k_int] > 0),
                                    ease_out=bool(cluster_ids[k_int + 1] > 0),
                                )
                            )
                            street_rescue_meta[next_sr_id] = (k_int, alt_m, spd_int)
                            next_sr_id += 1

                    if street_rescue_runs:
                        _sub_notify("Refining multimodal sidewalk & lane transition legs...", 75)
                        sr_matched = local_matcher.match_runs(street_rescue_runs, feedback=feedback)
                        best_sr_by_k: dict[int, tuple[int, ParameterizedRoute]] = {}
                        for sr_id, sr_legs in sr_matched.items():
                            if not sr_legs or sr_legs[0] is None:
                                continue
                            k_abs, alt_m, spd_v = street_rescue_meta[sr_id]
                            if spd_v <= 3.0:
                                pref = {"walking": 3, "cycling": 2, "driving": 1}.get(alt_m, 0)
                            elif spd_v <= 7.5:
                                pref = {"cycling": 3, "walking": 2, "driving": 2}.get(alt_m, 0)
                            else:
                                pref = {"driving": 3, "cycling": 2, "walking": 1}.get(alt_m, 0)
                            cur = best_sr_by_k.get(k_abs)
                            if cur is None or pref > cur[0]:
                                best_sr_by_k[k_abs] = (pref, sr_legs[0])
                        for k_abs, (_, r_best) in best_sr_by_k.items():
                            network_routes[k_abs] = r_best

                    # Rescue urban subway/metro hops (including 3..8.5 m/s station-dwell subway hops)
                    rail_rescue_runs: list[TransitRunInput] = []
                    rail_rescue_map: dict[int, tuple[int, float]] = {}
                    next_rr_id = 1
                    for k_int, t_mode in sorted(transit_interval_modes.items()):
                        if t_mode == "rapid_transit":
                            continue
                        dt_int = max(1e-6, float(clean_ts[k_int + 1] - clean_ts[k_int]))
                        d_int = float(np.hypot(*(clean_en[k_int + 1] - clean_en[k_int])))
                        spd_int = d_int / dt_int
                        is_long_blackout = d_int >= 750.0 and dt_int >= 90.0 and spd_int >= 9.0
                        is_unmatched_rail_cand = (
                            k_int not in network_routes
                            and d_int >= 240.0
                            and dt_int >= 35.0
                            and spd_int >= 2.8
                        )
                        if is_long_blackout or is_unmatched_rail_cand:
                            rail_rescue_runs.append(
                                TransitRunInput(
                                    run_id=next_rr_id,
                                    positions=[clean_positions[k_int], clean_positions[k_int + 1]],
                                    metric_coords=clean_en[k_int:k_int + 2],
                                    movement_mode="rapid_transit",
                                    ease_in=bool(cluster_ids[k_int] > 0),
                                    ease_out=bool(cluster_ids[k_int + 1] > 0),
                                )
                            )
                            rail_rescue_map[next_rr_id] = (k_int, spd_int)
                            next_rr_id += 1
                    if rail_rescue_runs:
                        _sub_notify("Checking rail & underground metro corridors...", 90)
                        rescued = local_matcher.match_runs(rail_rescue_runs, feedback=feedback)
                        for rr_id, rr_legs in rescued.items():
                            if rr_legs and rr_legs[0] is not None:
                                k_abs, spd_v = rail_rescue_map[rr_id]
                                r_cand = rr_legs[0]
                                if spd_v < 8.5 and r_cand.location_method not in {
                                    "hmm_rail_underground",
                                    "hmm_rail_surface",
                                }:
                                    continue
                                if k_abs not in network_routes or r_cand.location_method in {
                                    "hmm_rail_underground",
                                    "hmm_rail_surface",
                                }:
                                    network_routes[k_abs] = r_cand
                    _sub_notify(
                        f"Matched {len(network_routes)}/{max(1, len(transit_interval_modes))} "
                        "transit legs onto street/rail network.",
                        100,
                    )
        elif want_local and eff_road_layer is None and not want_auto_osm and not want_osrm:
            messages.append(
                "offline_hmm_network requested without road_layer; falling back to free-space interpolation."
            )

        # Automatic OSRM backup when Auto OpenStreetMap Streets is active and Overpass or partial cache
        # left major unmatched transit corridors on a live-internet desktop session
        need_osrm_backup = (
            eff_road_layer is None
            or bool(options.osrm_base_url.strip())
            or len(network_routes) < int(0.65 * max(1, len(transit_interval_modes)))
        )
        if (
            want_auto_osm
            and need_osrm_backup
            and transit_runs
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            unmatched_auto_runs = [
                r
                for r in transit_runs
                if any((k not in network_routes) for k in run_interval_indices.get(r.run_id, []))
            ]
            if unmatched_auto_runs:
                _sub_notify("Querying OSRM backup router for remaining unmatched legs...", 50)
                fallback_osrm_url = (
                    options.osrm_base_url.strip() or "https://routing.openstreetmap.de"
                )
                auto_osrm = OsrmNetworkMatcher(
                    base_url=fallback_osrm_url,
                    projector=projector,
                    max_snap_distance_m=float(options.max_snap_distance_m),
                )
                if auto_osrm.is_ready:
                    osrm_by_run = auto_osrm.match_runs(unmatched_auto_runs, feedback=feedback)
                    osrm_rescued = 0
                    for r_id, leg_list in osrm_by_run.items():
                        k_indices = run_interval_indices[r_id]
                        for leg_i, route_obj in enumerate(leg_list):
                            k_abs = k_indices[leg_i]
                            if route_obj is not None and k_abs not in network_routes:
                                network_routes[k_abs] = route_obj
                                osrm_rescued += 1
                    if osrm_rescued > 0:
                        messages.append(
                            f"Matched {osrm_rescued} additional street leg(s) via OSRM street backup."
                        )

        if not network_routes and want_osrm:
            if not options.osrm_base_url.strip():
                messages.append(
                    "online_osrm_network requested with empty osrm_base_url; falling back to free-space interpolation."
                )
            else:
                osrm_matcher = OsrmNetworkMatcher(
                    base_url=options.osrm_base_url,
                    projector=projector,
                    max_snap_distance_m=float(options.max_snap_distance_m),
                )
                if not osrm_matcher.is_ready:
                    messages.append(
                        "Invalid osrm_base_url configured; falling back to free-space interpolation."
                    )
                elif transit_runs:
                    _sub_notify("Routing transit chains via configured OSRM server...", 50)
                    matched_by_run = osrm_matcher.match_runs(transit_runs, feedback=feedback)
                    matched_any = False
                    for r_id, leg_list in matched_by_run.items():
                        k_indices = run_interval_indices[r_id]
                        for leg_i, route_obj in enumerate(leg_list):
                            if route_obj is not None:
                                network_routes[k_indices[leg_i]] = route_obj
                                matched_any = True
                    if not matched_any:
                        messages.append(
                            "OSRM returned zero matched legs; fell back to free-space interpolation."
                        )

        has_active_network = bool(network_routes) or (
            active_local_matcher is not None and active_local_matcher.is_ready
        )
        strict_no_building_cut = bool(getattr(options, "smart_autopilot", False)) or bool(
            getattr(options, "auto_fetch_osm_streets", False)
        )
        suppressed_rapid_intervals: set[int] = set()
        if has_active_network:
            for k_int, t_mode in transit_interval_modes.items():
                if k_int in network_routes:
                    continue
                dt_int = max(1e-6, float(clean_ts[k_int + 1] - clean_ts[k_int]))
                d_int = float(np.hypot(*(clean_en[k_int + 1] - clean_en[k_int])))
                spd_int = d_int / dt_int
                if (
                    t_mode == "rapid_transit"
                    or (d_int > 350.0 and spd_int > 13.0)
                    or (d_int >= 500.0 and dt_int >= 70.0 and spd_int >= 8.5)
                    or (strict_no_building_cut and d_int >= 75.0)
                ):
                    suppressed_rapid_intervals.add(k_int)
            if suppressed_rapid_intervals:
                messages.append(
                    f"Suppressed {len(suppressed_rapid_intervals)} unrouted indoor/underground/high-speed "
                    "GNSS jump(s) so trajectories never cut across buildings."
                )

        if feedback is not None and feedback.isCanceled():
            return self._partial_canceled_result(
                records=[],
                segments=[],
                clean_positions=clean_positions,
                flagged_outliers=flagged_outliers,
                field_order=field_order,
                ingest_stats=ingest_stats,
                raw_pos_count=raw_pos_count,
                dwell_count=len(clusters),
                q95_map={},
                epsg=projector.detected_epsg,
                messages=messages,
            )

        _sub_notify("Running split conformal 95% uncertainty calibration...", 50)
        if not _notify("Calibrating conformal uncertainty quantiles...", 68):
            return self._partial_canceled_result(
                records=[],
                segments=[],
                clean_positions=clean_positions,
                flagged_outliers=flagged_outliers,
                field_order=field_order,
                ingest_stats=ingest_stats,
                raw_pos_count=raw_pos_count,
                dwell_count=len(clusters),
                q95_map={},
                epsg=projector.detected_epsg,
                messages=messages,
            )

        q95_by_mode = calibrate_conformal_q95_by_mode(
            clean_en=clean_en,
            clean_ts=clean_ts,
            clean_sigmas=clean_sigmas,
            cluster_ids=cluster_ids,
            session_ids=session_ids,
            method=method_opt,
            max_interpolation_gap_s=float(options.max_interpolation_gap_seconds),
            enable_calibration=bool(options.conformal_calibrate),
        )

        _sub_notify(f"Refining locations for {len(sanitized_measures):,} sensor measurements (0%)...", 0)
        if not _notify("Assigning spatio-temporal positions to measurements...", 80):
            return self._partial_canceled_result(
                records=[],
                segments=[],
                clean_positions=clean_positions,
                flagged_outliers=flagged_outliers,
                field_order=field_order,
                ingest_stats=ingest_stats,
                raw_pos_count=raw_pos_count,
                dwell_count=len(clusters),
                q95_map=q95_by_mode,
                epsg=projector.detected_epsg,
                messages=messages,
            )

        merged_records: list[MergedRecord] = []
        n_meas = len(sanitized_measures)
        check_stride = max(50, n_meas // 10)
        n_raw_ref = len(raw_ref_positions)

        for m_idx, meas in enumerate(sanitized_measures):
            if m_idx > 0 and m_idx % check_stride == 0:
                sub_p = int(round(100.0 * (m_idx / float(max(1, n_meas)))))
                _sub_notify(
                    f"Refining locations for sensor measurements ({m_idx:,} / {n_meas:,})...",
                    sub_p,
                )
                pct = 80 + int(10.0 * (m_idx / float(n_meas)))
                if not _notify("Assigning spatio-temporal positions to measurements...", pct):
                    return self._partial_canceled_result(
                        records=merged_records,
                        segments=[],
                        clean_positions=clean_positions,
                        flagged_outliers=flagged_outliers,
                        field_order=field_order,
                        ingest_stats=ingest_stats,
                        raw_pos_count=raw_pos_count,
                        dwell_count=len(clusters),
                        q95_map=q95_by_mode,
                        epsg=projector.detected_epsg,
                        messages=messages,
                    )

            m_rec = self._reconstruct_single_measure(
                meas=meas,
                clean_positions=clean_positions,
                clean_en=clean_en,
                clean_ts=clean_ts,
                clean_sigmas=clean_sigmas,
                cluster_ids=cluster_ids,
                clusters=clusters,
                session_ids=session_ids,
                local_anchor_modes=local_anchor_modes,
                session_slices=session_slices,
                network_routes=network_routes,
                q95_by_mode=q95_by_mode,
                projector=projector,
                options=options,
                local_matcher=active_local_matcher,
                suppressed_rapid_intervals=suppressed_rapid_intervals,
            )

            # Attach nearest raw pre-filter GNSS fix + geodesic refinement shift (meters) + self-explanatory tags
            if n_raw_ref > 0:
                t_m = float(meas.timestamp)
                ins_r = int(np.searchsorted(raw_ref_ts, t_m))
                if ins_r <= 0:
                    near_r = 0
                elif ins_r >= n_raw_ref:
                    near_r = n_raw_ref - 1
                else:
                    if abs(t_m - float(raw_ref_ts[ins_r - 1])) <= abs(float(raw_ref_ts[ins_r]) - t_m):
                        near_r = ins_r - 1
                    else:
                        near_r = ins_r
                raw_p = raw_ref_positions[near_r]
                m_rec.raw_latitude = round(float(raw_p.latitude), 7)
                m_rec.raw_longitude = round(float(raw_p.longitude), 7)
                m_rec.raw_gps_accuracy_m = round(float(raw_p.accuracy_m), 2)
                if m_rec.latitude is not None and m_rec.longitude is not None:
                    shift_m = ellipsoidal_polyline_length_m(
                        [
                            LonLat(lon=float(raw_p.longitude), lat=float(raw_p.latitude)),
                            LonLat(lon=float(m_rec.longitude), lat=float(m_rec.latitude)),
                        ]
                    )
                    m_rec.refinement_shift_m = round(float(shift_m), 2)

            m_rec.refinement_status = describe_refinement_status(
                m_rec.regime,
                m_rec.location_method,
                m_rec.movement_mode,
                m_rec.notes,
            )
            m_rec.scientific_method = describe_scientific_method(
                m_rec.regime,
                m_rec.location_method,
            )
            merged_records.append(m_rec)

        field_types, numeric_fields = infer_field_types(merged_records, field_order)

        _sub_notify("Assembling directional sidewalk, traffic-lane & rail segments...", 60)
        if not _notify("Building curved trajectory segments...", 93):
            return self._partial_canceled_result(
                records=merged_records,
                segments=[],
                clean_positions=clean_positions,
                flagged_outliers=flagged_outliers,
                field_order=field_order,
                ingest_stats=ingest_stats,
                raw_pos_count=raw_pos_count,
                dwell_count=len(clusters),
                q95_map=q95_by_mode,
                epsg=projector.detected_epsg,
                messages=messages,
            )

        segments = self._build_trajectory_segments(
            clean_positions=clean_positions,
            clean_en=clean_en,
            clean_ts=clean_ts,
            clean_sigmas=clean_sigmas,
            session_ids=session_ids,
            transit_interval_modes=transit_interval_modes,
            session_slices=session_slices,
            network_routes=network_routes,
            merged_records=merged_records,
            numeric_fields=numeric_fields,
            q95_by_mode=q95_by_mode,
            options=options,
            suppressed_rapid_intervals=suppressed_rapid_intervals,
        )

        diagnostics = self._compile_diagnostics(
            merged_records=merged_records,
            clean_positions=clean_positions,
            flagged_outliers=flagged_outliers,
            ingest_stats=ingest_stats,
            raw_pos_count=raw_pos_count,
            dwell_count=len(clusters),
            q95_map=q95_by_mode,
            epsg=projector.detected_epsg,
            messages=messages,
        )

        _sub_notify("Trajectory scientific refinement complete.", 100)
        _notify("Trajectory reconstruction complete.", 100)
        return MergeResult(
            records=merged_records,
            segments=segments,
            clean_positions=clean_positions,
            flagged_outliers=flagged_outliers,
            field_order=field_order,
            numeric_fields=numeric_fields,
            field_types=field_types,
            diagnostics=diagnostics,
        )

    @staticmethod
    def _build_transit_runs(
        clean_positions: Sequence[PositionRecord],
        clean_en: np.ndarray,
        cluster_ids: np.ndarray,
        transit_interval_modes: dict[int, str],
    ) -> tuple[list[TransitRunInput], dict[int, list[int]]]:
        runs: list[TransitRunInput] = []
        run_intervals: dict[int, list[int]] = {}
        sorted_ks = sorted(transit_interval_modes.keys())
        if not sorted_ks:
            return runs, run_intervals

        def _leg_kinematics(k_leg: int) -> tuple[float, float, str]:
            t_m = transit_interval_modes[k_leg]
            dt_l = max(
                1e-6,
                float(clean_positions[k_leg + 1].timestamp - clean_positions[k_leg].timestamp),
            )
            d_l = float(np.hypot(*(clean_en[k_leg + 1] - clean_en[k_leg])))
            v_l = d_l / dt_l
            if t_m == "rapid_transit":
                return d_l, v_l, "rapid_transit"
            if t_m == "walking" or v_l <= 3.3:
                return d_l, v_l, "walking"
            if v_l <= 8.2:
                return d_l, v_l, "cycling"
            return d_l, v_l, "driving"

        run_id = 0
        idx = 0
        n_ks = len(sorted_ks)
        while idx < n_ks:
            c_start = idx
            c_end = idx
            is_rapid_chain = transit_interval_modes[sorted_ks[c_start]] == "rapid_transit"
            while (
                c_end + 1 < n_ks
                and sorted_ks[c_end + 1] == sorted_ks[c_end] + 1
                and ((transit_interval_modes[sorted_ks[c_end + 1]] == "rapid_transit") == is_rapid_chain)
            ):
                c_end += 1

            chain_ks = sorted_ks[c_start:c_end + 1]
            if is_rapid_chain:
                sub_groups = [(chain_ks, "rapid_transit")]
            elif len(chain_ks) == 1:
                d_1, v_1, b_1 = _leg_kinematics(chain_ks[0])
                first_m = transit_interval_modes[chain_ks[0]]
                if first_m == "walking" or (first_m == "cycling" and v_1 <= 3.3 and d_1 <= 110.0):
                    rm_1 = "walking"
                else:
                    rm_1 = b_1
                sub_groups = [(chain_ks, rm_1)]
            else:
                kins = [_leg_kinematics(k_c) for k_c in chain_ks]
                buckets = [it[2] for it in kins]
                # Smooth isolated 1-leg minor GPS boundary flicker (<85 m) between two identical modes
                for bi in range(1, len(buckets) - 1):
                    d_b, v_b, b_cur = kins[bi]
                    if (
                        buckets[bi - 1] == buckets[bi + 1]
                        and b_cur != buckets[bi - 1]
                        and d_b < 85.0
                        and not (buckets[bi - 1] == "walking" and v_b >= 4.4)
                    ):
                        buckets[bi] = buckets[bi - 1]

                sub_groups = []
                g_start = 0
                for bi in range(1, len(chain_ks)):
                    prev_b = buckets[g_start]
                    cur_b = buckets[bi]
                    if cur_b == prev_b:
                        continue
                    d_cur, v_cur, _ = kins[bi]
                    next_same = (bi + 1 < len(chain_ks)) and (buckets[bi + 1] == cur_b)
                    strong_jump = (
                        (prev_b == "walking" and v_cur >= 4.3 and d_cur >= 75.0)
                        or (cur_b == "walking" and v_cur <= 2.4 and d_cur >= 65.0)
                        or (prev_b == "cycling" and cur_b == "driving" and v_cur >= 9.0 and d_cur >= 120.0)
                        or (prev_b == "driving" and cur_b == "cycling" and v_cur <= 6.5 and d_cur >= 100.0)
                    )
                    if next_same or strong_jump:
                        sub_groups.append((chain_ks[g_start:bi], prev_b))
                        g_start = bi
                sub_groups.append((chain_ks[g_start:], buckets[g_start]))

            for grp_ks, grp_mode in sub_groups:
                gk0 = grp_ks[0]
                gk1 = grp_ks[-1]
                pos_slice = list(clean_positions[gk0:gk1 + 2])
                en_slice = clean_en[gk0:gk1 + 2]
                runs.append(
                    TransitRunInput(
                        run_id=run_id,
                        positions=pos_slice,
                        metric_coords=en_slice,
                        movement_mode=grp_mode,
                        ease_in=bool(cluster_ids[gk0] > 0),
                        ease_out=bool(cluster_ids[gk1 + 1] > 0),
                    )
                )
                run_intervals[run_id] = list(grp_ks)
                run_id += 1

            idx = c_end + 1

        return runs, run_intervals

    @staticmethod
    def _resolve_anchor_on_street_or_hub(
        t_val: float,
        nk: int,
        mode: str,
        cls_cid: Optional[int],
        clean_positions: Sequence[PositionRecord],
        clean_en: np.ndarray,
        clean_ts: np.ndarray,
        session_ids: np.ndarray,
        clusters: dict[int, DwellCluster],
        network_routes: dict[int, ParameterizedRoute],
        local_matcher: Optional[LocalNetworkMatcher],
    ) -> tuple[float, float, float, float, float, bool]:
        """Resolve an anchor-based record onto its Stay-Hub centroid or matched sidewalk/lane route."""
        if cls_cid is not None and cls_cid in clusters:
            cl = clusters[cls_cid]
            az, spd = _anchor_local_azimuth_and_speed(nk, clean_en, clean_ts, session_ids, True)
            return cl.latitude, cl.longitude, az, spd, cl.sigma_dwell_m, True

        is_stat = mode == "stationary"
        az, spd = _anchor_local_azimuth_and_speed(nk, clean_en, clean_ts, session_ids, is_stat)
        anchor = clean_positions[nk]
        lat, lon = float(anchor.latitude), float(anchor.longitude)

        if not is_stat:
            chosen_route: Optional[ParameterizedRoute] = None
            if t_val >= float(clean_ts[nk]) and nk in network_routes:
                chosen_route = network_routes[nk]
            elif t_val < float(clean_ts[nk]) and (nk - 1) in network_routes:
                chosen_route = network_routes[nk - 1]
            elif nk in network_routes:
                chosen_route = network_routes[nk]
            elif (nk - 1) in network_routes:
                chosen_route = network_routes[nk - 1]

            if chosen_route is not None:
                rs = chosen_route.evaluate(t_val)
                lat, lon = rs.latitude, rs.longitude
                az = rs.azimuth_deg
                spd = round(rs.speed_mps, 4)
            elif local_matcher is not None and local_matcher.is_ready:
                hdg = az if spd > 0.25 else None
                snapped = local_matcher.snap_point_wgs84(
                    float(clean_en[nk, 0]),
                    float(clean_en[nk, 1]),
                    movement_mode=mode,
                    heading_deg=hdg,
                )
                if snapped is None and mode == "rapid_transit":
                    # Station entrance pin without railway layer: snap cleanly to adjacent public sidewalk
                    snapped = local_matcher.snap_point_wgs84(
                        float(clean_en[nk, 0]),
                        float(clean_en[nk, 1]),
                        movement_mode="walking",
                        heading_deg=hdg,
                    )
                if snapped is not None:
                    lat, lon = snapped

        return lat, lon, az, spd, 0.0, is_stat

    @staticmethod
    def _reconstruct_single_measure(
        meas: MeasureRecord,
        clean_positions: Sequence[PositionRecord],
        clean_en: np.ndarray,
        clean_ts: np.ndarray,
        clean_sigmas: np.ndarray,
        cluster_ids: np.ndarray,
        clusters: dict[int, DwellCluster],
        session_ids: np.ndarray,
        local_anchor_modes: Sequence[str],
        session_slices: dict[int, tuple[int, int, HermiteSessionCurve]],
        network_routes: dict[int, ParameterizedRoute],
        q95_by_mode: dict[str, float],
        projector: MetricProjector,
        options: EngineOptions,
        local_matcher: Optional[LocalNetworkMatcher] = None,
        suppressed_rapid_intervals: Optional[set[int]] = None,
    ) -> MergedRecord:
        cls = classify_measure_record(
            timestamp=meas.timestamp,
            clean_en=clean_en,
            clean_ts=clean_ts,
            cluster_ids=cluster_ids,
            session_ids=session_ids,
            local_anchor_modes=local_anchor_modes,
            options=options,
        )

        t_val = float(meas.timestamp)
        regime = cls.regime
        mode = cls.movement_mode
        notes = ""

        if regime == "unresolved_gap" and options.allow_coarse_long_gap_hold and cls.nearest_anchor_idx is not None:
            nk = cls.nearest_anchor_idx
            cid = int(cluster_ids[nk]) if cluster_ids[nk] > 0 else None
            regime = "boundary_hold"
            mode = "stationary" if cid is not None else local_anchor_modes[nk]
            notes = "coarse_long_gap_hold"
            cls_cid = cid
        else:
            cls_cid = cls.dwell_cluster_id

        if regime == "unresolved_gap":
            return MergedRecord(
                source_row=meas.source_row,
                timestamp=t_val,
                datetime_utc=meas.datetime_utc,
                latitude=None,
                longitude=None,
                values=dict(meas.values),
                numeric_values=dict(meas.numeric_values),
                regime="unresolved_gap",
                location_method="unresolved",
                movement_mode="unknown",
                confidence_score=0,
                uncertainty_radius_95_m=None,
                sigma_along_m=None,
                sigma_cross_m=None,
                azimuth_deg=0.0,
                speed_mps=None,
                gap_seconds=cls.gap_seconds,
                anchor_distance_m=cls.anchor_distance_m,
                session_id=cls.session_id,
                dwell_cluster_id=None,
                notes="",
            )

        q95_m = q95_by_mode.get(mode, RAYLEIGH_Q95_UNIT)

        if regime == "exact_match":
            nk = int(cls.nearest_anchor_idx or 0)
            lat, lon, az, spd, _, _ = MergeEngine._resolve_anchor_on_street_or_hub(
                t_val=t_val,
                nk=nk,
                mode=mode,
                cls_cid=cls_cid,
                clean_positions=clean_positions,
                clean_en=clean_en,
                clean_ts=clean_ts,
                session_ids=session_ids,
                clusters=clusters,
                network_routes=network_routes,
                local_matcher=local_matcher,
            )
            dt_near = abs(t_val - float(clean_ts[nk]))
            sig_p0, sig_c0, stp_cap = compute_unnormalized_sigmas(
                regime="exact_match",
                movement_mode=mode,
                location_method="exact_match",
                timestamp=t_val,
                sigma_a_m=float(clean_sigmas[nk]),
                nearest_dt_s=dt_near,
                local_speed_mps=spd,
            )
            sig_a, sig_c, r95, conf = scale_uncertainty_to_95(
                sig_p0,
                sig_c0,
                q95_m,
                stp_cap,
                regime="exact_match",
                location_method="exact_match",
                gap_seconds=cls.gap_seconds,
            )
            return MergedRecord(
                source_row=meas.source_row,
                timestamp=t_val,
                datetime_utc=meas.datetime_utc,
                latitude=lat,
                longitude=lon,
                values=dict(meas.values),
                numeric_values=dict(meas.numeric_values),
                regime="exact_match",
                location_method="exact_match",
                movement_mode=mode,
                confidence_score=conf,
                uncertainty_radius_95_m=r95,
                sigma_along_m=sig_a,
                sigma_cross_m=sig_c,
                azimuth_deg=az,
                speed_mps=spd,
                gap_seconds=cls.gap_seconds,
                anchor_distance_m=0.0,
                session_id=cls.session_id,
                dwell_cluster_id=cls_cid,
                notes=notes,
            )

        if regime == "dwell_hold":
            pk = int(cls.prev_anchor_idx or 0)
            xk = int(cls.next_anchor_idx or pk)
            cl_pts = 2
            if cls_cid is not None and cls_cid in clusters:
                cl = clusters[cls_cid]
                lat, lon = cl.latitude, cl.longitude
                sig_dw = cl.sigma_dwell_m
                cl_pts = int(getattr(cl, "point_count", 2) or 2)
            else:
                wa = 1.0 / (float(clean_sigmas[pk]) ** 2)
                wb = 1.0 / (float(clean_sigmas[xk]) ** 2)
                mid_e = (wa * float(clean_en[pk, 0]) + wb * float(clean_en[xk, 0])) / (wa + wb)
                mid_n = (wa * float(clean_en[pk, 1]) + wb * float(clean_en[xk, 1])) / (wa + wb)
                lat, lon = projector.to_wgs84(mid_e, mid_n)
                sig_dw = max(2.5, 1.0 / math.sqrt(wa + wb))

            sig_p0, sig_c0, stp_cap = compute_unnormalized_sigmas(
                regime="dwell_hold",
                movement_mode="stationary",
                location_method="dwell_cluster",
                timestamp=t_val,
                t_a=float(clean_ts[pk]),
                t_b=float(clean_ts[xk]),
                sigma_dwell_m=sig_dw,
            )
            sig_a, sig_c, r95, conf = scale_uncertainty_to_95(
                sig_p0,
                sig_c0,
                q95_m,
                stp_cap,
                regime="dwell_hold",
                location_method="dwell_cluster",
                cluster_point_count=cl_pts,
                gap_seconds=cls.gap_seconds,
            )
            dwell_notes = (
                "extended_stationary_dwell"
                if (not notes and (cls.gap_seconds or 0.0) > 3600.0)
                else notes
            )
            return MergedRecord(
                source_row=meas.source_row,
                timestamp=t_val,
                datetime_utc=meas.datetime_utc,
                latitude=lat,
                longitude=lon,
                values=dict(meas.values),
                numeric_values=dict(meas.numeric_values),
                regime="dwell_hold",
                location_method="dwell_cluster",
                movement_mode="stationary",
                confidence_score=conf,
                uncertainty_radius_95_m=r95,
                sigma_along_m=sig_a,
                sigma_cross_m=sig_c,
                azimuth_deg=0.0,
                speed_mps=0.0,
                gap_seconds=cls.gap_seconds,
                anchor_distance_m=cls.anchor_distance_m,
                session_id=cls.session_id,
                dwell_cluster_id=cls_cid,
                notes=dwell_notes,
            )

        if regime == "transit_interpolated":
            pk = int(cls.prev_anchor_idx or 0)
            xk = int(cls.next_anchor_idx or (pk + 1))
            net_route = network_routes.get(pk)
            if net_route is not None:
                if net_route.location_method == "hmm_rail_underground" and (
                    bool(getattr(options, "smart_autopilot", False))
                    or bool(getattr(options, "auto_fetch_osm_streets", False))
                ):
                    return MergedRecord(
                        source_row=meas.source_row,
                        timestamp=t_val,
                        datetime_utc=meas.datetime_utc,
                        latitude=None,
                        longitude=None,
                        values=dict(meas.values),
                        numeric_values=dict(meas.numeric_values),
                        regime="unresolved_gap",
                        location_method="unresolved",
                        movement_mode="rapid_transit",
                        confidence_score=0,
                        uncertainty_radius_95_m=None,
                        sigma_along_m=None,
                        sigma_cross_m=None,
                        azimuth_deg=0.0,
                        speed_mps=None,
                        gap_seconds=cls.gap_seconds,
                        anchor_distance_m=cls.anchor_distance_m,
                        session_id=cls.session_id,
                        dwell_cluster_id=None,
                        notes="underground_subway_tunnel_no_surface_gnss",
                    )
                rs = net_route.evaluate(t_val)
                lat, lon = rs.latitude, rs.longitude
                az = rs.azimuth_deg
                spd = round(rs.speed_mps, 4)
                loc_m = net_route.location_method
                mode = net_route.movement_mode
            elif suppressed_rapid_intervals is not None and pk in suppressed_rapid_intervals:
                return MergedRecord(
                    source_row=meas.source_row,
                    timestamp=t_val,
                    datetime_utc=meas.datetime_utc,
                    latitude=None,
                    longitude=None,
                    values=dict(meas.values),
                    numeric_values=dict(meas.numeric_values),
                    regime="unresolved_gap",
                    location_method="unresolved",
                    movement_mode="unknown",
                    confidence_score=0,
                    uncertainty_radius_95_m=None,
                    sigma_along_m=None,
                    sigma_cross_m=None,
                    azimuth_deg=0.0,
                    speed_mps=None,
                    gap_seconds=cls.gap_seconds,
                    anchor_distance_m=cls.anchor_distance_m,
                    session_id=cls.session_id,
                    dwell_cluster_id=None,
                    notes="underground_or_unrouted_rapid_gap",
                )
            else:
                s_start, _, s_curve = session_slices[cls.session_id]
                fs = s_curve.evaluate_interval(pk - s_start, t_val)
                lat, lon = fs.latitude, fs.longitude
                az = fs.azimuth_deg
                spd = round(fs.speed_mps, 4)
                loc_m = fs.location_method

            chord_m = float(np.hypot(*(clean_en[xk] - clean_en[pk])))
            sig_p0, sig_c0, stp_cap = compute_unnormalized_sigmas(
                regime="transit_interpolated",
                movement_mode=mode,
                location_method=loc_m,
                timestamp=t_val,
                t_a=float(clean_ts[pk]),
                t_b=float(clean_ts[xk]),
                sigma_a_m=float(clean_sigmas[pk]),
                sigma_b_m=float(clean_sigmas[xk]),
                chord_dist_m=chord_m,
            )
            sig_a, sig_c, r95, conf = scale_uncertainty_to_95(
                sig_p0,
                sig_c0,
                q95_m,
                stp_cap,
                regime="transit_interpolated",
                location_method=loc_m,
                gap_seconds=cls.gap_seconds,
            )
            return MergedRecord(
                source_row=meas.source_row,
                timestamp=t_val,
                datetime_utc=meas.datetime_utc,
                latitude=lat,
                longitude=lon,
                values=dict(meas.values),
                numeric_values=dict(meas.numeric_values),
                regime="transit_interpolated",
                location_method=loc_m,
                movement_mode=mode,
                confidence_score=conf,
                uncertainty_radius_95_m=r95,
                sigma_along_m=sig_a,
                sigma_cross_m=sig_c,
                azimuth_deg=az,
                speed_mps=spd,
                gap_seconds=cls.gap_seconds,
                anchor_distance_m=cls.anchor_distance_m,
                session_id=cls.session_id,
                dwell_cluster_id=None,
                notes=notes,
            )

        # boundary_hold (including opt-in coarse_long_gap_hold)
        nk = int(cls.nearest_anchor_idx or 0)
        lat, lon, az, spd, dw_sig, is_stat_cl = MergeEngine._resolve_anchor_on_street_or_hub(
            t_val=t_val,
            nk=nk,
            mode=mode,
            cls_cid=cls_cid,
            clean_positions=clean_positions,
            clean_en=clean_en,
            clean_ts=clean_ts,
            session_ids=session_ids,
            clusters=clusters,
            network_routes=network_routes,
            local_matcher=local_matcher,
        )
        sig_anchor = dw_sig if (cls_cid is not None and cls_cid in clusters) else float(clean_sigmas[nk])
        dt_near = abs(t_val - float(clean_ts[nk]))
        sig_p0, sig_c0, stp_cap = compute_unnormalized_sigmas(
            regime="boundary_hold",
            movement_mode=mode,
            location_method="boundary_anchor_hold",
            timestamp=t_val,
            sigma_a_m=sig_anchor,
            nearest_dt_s=dt_near,
            local_speed_mps=spd,
            is_stationary_cluster=is_stat_cl,
        )
        sig_a, sig_c, r95, conf = scale_uncertainty_to_95(
            sig_p0,
            sig_c0,
            q95_m,
            stp_cap,
            regime="boundary_hold",
            location_method="boundary_anchor_hold",
            gap_seconds=dt_near,
        )
        return MergedRecord(
            source_row=meas.source_row,
            timestamp=t_val,
            datetime_utc=meas.datetime_utc,
            latitude=lat,
            longitude=lon,
            values=dict(meas.values),
            numeric_values=dict(meas.numeric_values),
            regime="boundary_hold",
            location_method="boundary_anchor_hold",
            movement_mode=mode,
            confidence_score=conf,
            uncertainty_radius_95_m=r95,
            sigma_along_m=sig_a,
            sigma_cross_m=sig_c,
            azimuth_deg=az,
            speed_mps=spd,
            gap_seconds=round(float(dt_near), 4),
            anchor_distance_m=cls.anchor_distance_m if cls.anchor_distance_m is not None else 0.0,
            session_id=int(session_ids[nk]),
            dwell_cluster_id=cls_cid,
            notes=notes,
        )

    @staticmethod
    def _build_trajectory_segments(
        clean_positions: Sequence[PositionRecord],
        clean_en: np.ndarray,
        clean_ts: np.ndarray,
        clean_sigmas: np.ndarray,
        session_ids: np.ndarray,
        transit_interval_modes: dict[int, str],
        session_slices: dict[int, tuple[int, int, HermiteSessionCurve]],
        network_routes: dict[int, ParameterizedRoute],
        merged_records: Sequence[MergedRecord],
        numeric_fields: Sequence[str],
        q95_by_mode: dict[str, float],
        options: EngineOptions,
        suppressed_rapid_intervals: Optional[set[int]] = None,
    ) -> list[TrajectorySegment]:
        resolved_recs = [r for r in merged_records if r.latitude is not None and r.longitude is not None]
        rec_ts = [float(r.timestamp) for r in resolved_recs]
        pad_s = float(options.exact_match_seconds)

        segments: list[TrajectorySegment] = []
        seg_id = 1

        for k in sorted(transit_interval_modes.keys()):
            net_route = network_routes.get(k)
            if net_route is None and suppressed_rapid_intervals is not None and k in suppressed_rapid_intervals:
                continue

            t_start = float(clean_ts[k])
            t_end = float(clean_ts[k + 1])
            dur_s = max(1e-6, t_end - t_start)
            sess_id = int(session_ids[k])
            mode = net_route.movement_mode if net_route is not None else transit_interval_modes[k]

            if net_route is not None:
                coords = list(net_route.wgs84_vertices)
                loc_m = net_route.location_method
            else:
                s_start, _, s_curve = session_slices[sess_id]
                coords = s_curve.sample_segment_wgs84(k - s_start, max_step_m=12.0)
                loc_m = s_curve.interval_methods[k - s_start]

            if len(coords) < 2:
                c0 = LonLat(lon=float(clean_positions[k].longitude), lat=float(clean_positions[k].latitude))
                c1 = LonLat(
                    lon=float(clean_positions[k + 1].longitude),
                    lat=float(clean_positions[k + 1].latitude),
                )
                coords = [c0, c1]

            length_m = ellipsoidal_polyline_length_m(coords)
            mean_spd = length_m / dur_s

            lo_i = bisect_left(rec_ts, t_start - pad_s)
            hi_i = bisect_right(rec_ts, t_end + pad_s)
            seg_recs = [r for r in resolved_recs[lo_i:hi_i] if r.session_id == sess_id]

            if seg_recs:
                mean_conf = float(np.mean([r.confidence_score for r in seg_recs]))
                unc_vals = [
                    float(r.uncertainty_radius_95_m)
                    for r in seg_recs
                    if r.uncertainty_radius_95_m is not None
                ]
                mean_unc = float(np.mean(unc_vals)) if unc_vals else 10.0
            else:
                t_mid = 0.5 * (t_start + t_end)
                chord_m = float(np.hypot(*(clean_en[k + 1] - clean_en[k])))
                sp0, sc0, stp_c = compute_unnormalized_sigmas(
                    regime="transit_interpolated",
                    movement_mode=mode,
                    location_method=loc_m,
                    timestamp=t_mid,
                    t_a=t_start,
                    t_b=t_end,
                    sigma_a_m=float(clean_sigmas[k]),
                    sigma_b_m=float(clean_sigmas[k + 1]),
                    chord_dist_m=chord_m,
                )
                _, _, r95_mid, conf_mid = scale_uncertainty_to_95(
                    sp0,
                    sc0,
                    q95_by_mode.get(mode, RAYLEIGH_Q95_UNIT),
                    stp_c,
                    regime="transit_interpolated",
                    location_method=loc_m,
                    gap_seconds=dur_s,
                )
                mean_conf = float(conf_mid)
                mean_unc = float(r95_mid)

            pollutant_means: dict[str, float] = {}
            pollutant_maxima: dict[str, float] = {}
            t_mid = 0.5 * (t_start + t_end)
            mid_ins = bisect_left(rec_ts, t_mid)

            for col in numeric_fields:
                in_vals = [
                    float(r.numeric_values[col])  # type: ignore[arg-type]
                    for r in seg_recs
                    if r.numeric_values.get(col) is not None
                ]
                if in_vals:
                    pollutant_means[col] = round(float(np.mean(in_vals)), 4)
                    pollutant_maxima[col] = round(float(np.max(in_vals)), 4)
                    continue

                # Bracketing same-session sensor interpolation when GPS cadence < sensor cadence (<= 180s)
                r_prev: Optional[MergedRecord] = None
                for b_i in range(mid_ins - 1, -1, -1):
                    cand = resolved_recs[b_i]
                    if cand.session_id != sess_id or (t_mid - cand.timestamp) > 180.0:
                        break
                    if cand.numeric_values.get(col) is not None:
                        r_prev = cand
                        break

                r_next: Optional[MergedRecord] = None
                for f_i in range(mid_ins, len(resolved_recs)):
                    cand = resolved_recs[f_i]
                    if cand.session_id != sess_id or (cand.timestamp - t_mid) > 180.0:
                        break
                    if cand.numeric_values.get(col) is not None:
                        r_next = cand
                        break

                if r_prev is not None and r_next is not None and (r_next.timestamp - r_prev.timestamp) <= 180.0:
                    vp = float(r_prev.numeric_values[col])  # type: ignore[arg-type]
                    vn = float(r_next.numeric_values[col])  # type: ignore[arg-type]
                    dt_r = max(1e-6, float(r_next.timestamp - r_prev.timestamp))
                    w_r = max(0.0, min(1.0, (t_mid - float(r_prev.timestamp)) / dt_r))
                    v_interp = (1.0 - w_r) * vp + w_r * vn
                    pollutant_means[col] = round(v_interp, 4)
                    pollutant_maxima[col] = round(max(vp, vn), 4)

            segments.append(
                TrajectorySegment(
                    segment_id=seg_id,
                    session_id=sess_id,
                    start_timestamp=t_start,
                    end_timestamp=t_end,
                    location_method=loc_m,
                    movement_mode=mode,
                    length_m=round(length_m, 3),
                    duration_s=round(dur_s, 3),
                    mean_speed_mps=round(mean_spd, 4),
                    mean_confidence=round(mean_conf, 2),
                    mean_uncertainty_m=round(mean_unc, 3),
                    coordinates=coords,
                    pollutant_means=pollutant_means,
                    pollutant_maxima=pollutant_maxima,
                )
            )
            seg_id += 1

        return segments

    @staticmethod
    def _compile_diagnostics(
        merged_records: Sequence[MergedRecord],
        clean_positions: Sequence[PositionRecord],
        flagged_outliers: Sequence[PositionRecord],
        ingest_stats: dict[str, int],
        raw_pos_count: int,
        dwell_count: int,
        q95_map: dict[str, float],
        epsg: Optional[int],
        messages: list[str],
    ) -> MergeDiagnostics:
        method_counts: dict[str, int] = {}
        regime_counts: dict[str, int] = {}
        mode_counts: dict[str, int] = {}
        resolved_count = 0
        interpolated_count = 0
        unresolved_count = 0

        for rec in merged_records:
            method_counts[rec.location_method] = method_counts.get(rec.location_method, 0) + 1
            regime_counts[rec.regime] = regime_counts.get(rec.regime, 0) + 1
            mode_counts[rec.movement_mode] = mode_counts.get(rec.movement_mode, 0) + 1
            if rec.latitude is not None and rec.longitude is not None:
                resolved_count += 1
            else:
                unresolved_count += 1
            if rec.regime == "transit_interpolated":
                interpolated_count += 1

        return MergeDiagnostics(
            total_measures_raw=int(ingest_stats.get("total_measures_raw", len(merged_records))),
            total_measures_dedup=len(merged_records),
            duplicates_removed=int(ingest_stats.get("duplicates_removed", 0)),
            sentinel_zeros_masked=int(ingest_stats.get("sentinel_zeros_masked", 0)),
            total_positions_raw=int(raw_pos_count),
            multipath_outliers_flagged=len(flagged_outliers),
            clean_positions_used=len(clean_positions),
            dwell_clusters_found=int(dwell_count),
            resolved_count=resolved_count,
            interpolated_count=interpolated_count,
            unresolved_count=unresolved_count,
            method_counts=method_counts,
            regime_counts=regime_counts,
            mode_counts=mode_counts,
            conformal_q95_by_mode=dict(q95_map),
            detected_projected_epsg=epsg,
            messages=list(messages),
        )

    @classmethod
    def _empty_canceled_result(
        cls,
        field_order: list[str],
        raw_meas: int,
        raw_pos: int,
        messages: list[str],
        epsg: Optional[int] = None,
    ) -> MergeResult:
        msgs = list(messages) + ["Merge canceled via QgsFeedback."]
        field_types, numeric_fields = infer_field_types([], field_order)
        diag = MergeDiagnostics(
            total_measures_raw=raw_meas,
            total_measures_dedup=0,
            total_positions_raw=raw_pos,
            detected_projected_epsg=epsg,
            messages=msgs,
        )
        return MergeResult(
            records=[],
            segments=[],
            clean_positions=[],
            flagged_outliers=[],
            field_order=field_order,
            numeric_fields=numeric_fields,
            field_types=field_types,
            diagnostics=diag,
        )

    @classmethod
    def _partial_canceled_result(
        cls,
        records: list[MergedRecord],
        segments: list[TrajectorySegment],
        clean_positions: list[PositionRecord],
        flagged_outliers: list[PositionRecord],
        field_order: list[str],
        ingest_stats: dict[str, int],
        raw_pos_count: int,
        dwell_count: int,
        q95_map: dict[str, float],
        epsg: Optional[int],
        messages: list[str],
    ) -> MergeResult:
        msgs = list(messages) + ["Merge canceled via QgsFeedback."]
        field_types, numeric_fields = infer_field_types(records, field_order)
        diag = cls._compile_diagnostics(
            merged_records=records,
            clean_positions=clean_positions,
            flagged_outliers=flagged_outliers,
            ingest_stats=ingest_stats,
            raw_pos_count=raw_pos_count,
            dwell_count=dwell_count,
            q95_map=q95_map,
            epsg=epsg,
            messages=msgs,
        )
        return MergeResult(
            records=records,
            segments=segments,
            clean_positions=clean_positions,
            flagged_outliers=flagged_outliers,
            field_order=field_order,
            numeric_fields=numeric_fields,
            field_types=field_types,
            diagnostics=diag,
        )
