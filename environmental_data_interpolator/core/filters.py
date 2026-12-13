# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""GNSS multipath spike gate, Stay-Point M-estimator, and 5-regime Space-Time Prism classifier."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional, Sequence

import numpy as np

from .geodesy import MetricProjector
from .models import EngineOptions, PositionRecord

MAX_PLAUSIBLE_TRANSIT_SPEED_MPS = 90.0


@dataclass(frozen=True)
class DwellCluster:
    """Stay-point cluster estimated via accuracy-weighted Huber IRLS."""

    cluster_id: int
    start_idx: int
    end_idx: int
    center_e: float
    center_n: float
    latitude: float
    longitude: float
    sigma_dwell_m: float
    duration_s: float
    n_fixes: int


@dataclass(frozen=True)
class MeasureClassification:
    """Space-Time Prism regime and bracketing anchor metadata for one measurement."""

    regime: str
    movement_mode: str
    prev_anchor_idx: Optional[int]
    next_anchor_idx: Optional[int]
    nearest_anchor_idx: Optional[int]
    gap_seconds: Optional[float]
    anchor_distance_m: Optional[float]
    session_id: int
    dwell_cluster_id: Optional[int]


def classify_transit_speed(speed_mps: float) -> str:
    """Map metric chord speed (m/s) to canonical urban movement mode."""
    if not math.isfinite(speed_mps) or speed_mps < 0.0 or speed_mps > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS:
        return "unknown"
    if speed_mps <= 2.2:
        return "walking"
    if speed_mps <= 8.0:
        return "cycling"
    if speed_mps <= 18.0:
        return "driving"
    return "rapid_transit"


def _clone_position(rec: PositionRecord, is_outlier: bool = False, reason: str = "") -> PositionRecord:
    return PositionRecord(
        source_row=int(rec.source_row),
        timestamp=float(rec.timestamp),
        datetime_utc=str(rec.datetime_utc),
        latitude=float(rec.latitude),
        longitude=float(rec.longitude),
        accuracy_m=float(rec.accuracy_m),
        speed_mps=rec.speed_mps,
        altitude_m=rec.altitude_m,
        is_outlier=is_outlier,
        outlier_reason=reason,
        raw=dict(rec.raw),
    )


def filter_multipath_outliers(
    positions: Sequence[PositionRecord],
    en_coords: np.ndarray,
    options: EngineOptions,
    max_iter: int = 5,
    max_spike_window_s: float = 600.0,
    super_kinematic_mps: float = 55.0,
) -> tuple[list[PositionRecord], list[PositionRecord], np.ndarray]:
    """Iteratively flag GNSS multipath and cellular ping-pong excursions as outliers."""
    n_pos = len(positions)
    if n_pos == 0:
        return [], [], np.zeros(0, dtype=bool)

    if not options.enable_spike_filter or n_pos < 3:
        clean = [_clone_position(p, False, "") for p in positions]
        return clean, [], np.ones(n_pos, dtype=bool)

    coords = np.asarray(en_coords, dtype=np.float64)
    ts = np.fromiter((float(p.timestamp) for p in positions), dtype=np.float64, count=n_pos)
    accs = np.fromiter((float(p.accuracy_m) for p in positions), dtype=np.float64, count=n_pos)
    keep = np.ones(n_pos, dtype=bool)
    reasons = [""] * n_pos

    min_jump = max(1.0, float(options.spike_min_jump_m))
    detour_thresh = float(options.spike_detour_ratio)
    max_interp_gap = max(60.0, float(options.max_interpolation_gap_seconds))

    orig_dt_all = ts[1:] - ts[:-1]
    orig_dt_safe = np.maximum(orig_dt_all, 1e-6)
    orig_d_all = np.hypot(coords[1:, 0] - coords[:-1, 0], coords[1:, 1] - coords[:-1, 1])
    orig_raw_super_edge = (
        (orig_dt_all <= max_spike_window_s)
        & (orig_d_all > min_jump)
        & ((orig_d_all / orig_dt_safe) > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)
    )
    orig_raw_super_left = np.concatenate(([False], orig_raw_super_edge))
    orig_raw_super_right = np.concatenate((orig_raw_super_edge, [False]))
    orig_short_super_edge = (
        (orig_dt_all <= max_interp_gap)
        & (orig_d_all > min_jump)
        & ((orig_d_all / orig_dt_safe) > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)
    )
    orig_super_prefix = np.concatenate(([0], np.cumsum(orig_short_super_edge.astype(np.int32))))

    for iteration in range(1, max_iter + 1):
        active_idx = np.where(keep)[0]
        m_act = len(active_idx)
        if m_act < 3:
            break

        pts = coords[active_idx]
        t_act = ts[active_idx]

        v1 = pts[1:-1] - pts[:-2]
        v2 = pts[2:] - pts[1:-1]
        d1 = np.hypot(v1[:, 0], v1[:, 1])
        d2 = np.hypot(v2[:, 0], v2[:, 1])
        d_ac = np.hypot(pts[2:, 0] - pts[:-2, 0], pts[2:, 1] - pts[:-2, 1])

        dt1 = np.maximum(t_act[1:-1] - t_act[:-2], 1e-6)
        dt2 = np.maximum(t_act[2:] - t_act[1:-1], 1e-6)
        dt_ac = t_act[2:] - t_act[:-2]

        detour = d_ac / np.maximum(d1 + d2, 1e-9)
        cos_theta = np.clip(
            np.sum(v1 * v2, axis=1) / np.maximum(d1 * d2, 1e-9),
            -1.0,
            1.0,
        )
        v_in = d1 / dt1
        v_out = d2 / dt2

        is_smart = bool(getattr(options, "smart_autopilot", False))
        v_bridge = d_ac / np.maximum(dt_ac, 1e-6)

        cond_ping_pong = (
            (dt_ac <= max_spike_window_s)
            & (d1 > min_jump)
            & (d2 > min_jump)
            & (detour < detour_thresh)
        )
        cond_long_hairpin = (
            is_smart
            & (dt_ac <= max(max_spike_window_s, 3600.0))
            & (np.minimum(dt1, dt2) <= max_spike_window_s)
            & (d1 > np.maximum(105.0, 1.4 * min_jump))
            & (d2 > np.maximum(105.0, 1.4 * min_jump))
            & (detour < np.minimum(0.16, 0.70 * detour_thresh))
            & (cos_theta < -0.88)
        )
        cond_asymmetric_fast_hairpin = (
            is_smart
            & (dt_ac <= max_spike_window_s)
            & (np.minimum(d1, d2) > np.maximum(150.0, 2.0 * min_jump))
            & (np.maximum(v_in, v_out) > 24.0)
            & (v_bridge < 0.40 * np.maximum(v_in, v_out))
            & (detour < 0.36)
            & (cos_theta < -0.75)
        )
        cond_cellular_v_reversal = (
            is_smart
            & (dt_ac <= 210.0)
            & (np.minimum(d1, d2) >= np.maximum(140.0, 2.2 * min_jump))
            & (np.maximum(d1, d2) >= np.maximum(240.0, 3.5 * min_jump))
            & (d_ac < 0.78 * np.maximum(d1, d2))
            & (np.minimum(v_in, v_out) >= 4.2)
            & (cos_theta < -0.82)
        )
        cond_tunnel_reacq_bounce = (
            is_smart
            & (dt2 <= 90.0)
            & (dt_ac <= 300.0)
            & (d1 >= min_jump)
            & (v_out > 32.0)
            & (v_bridge <= np.minimum(24.0, 0.55 * v_out))
            & (cos_theta < -0.35)
        )
        cond_kinematic = (
            (dt_ac <= max_spike_window_s)
            & (np.maximum(v_in, v_out) > super_kinematic_mps)
            & (cos_theta < -0.5)
            & (detour < 0.60)
        )

        flagged_local: dict[int, str] = {}
        for j in range(m_act - 2):
            if (
                cond_ping_pong[j]
                or cond_long_hairpin[j]
                or cond_asymmetric_fast_hairpin[j]
                or cond_cellular_v_reversal[j]
            ):
                flagged_local[j + 1] = (
                    f"multipath_outlier:ping_pong(iter={iteration},"
                    f"d_in={d1[j]:.1f}m,d_out={d2[j]:.1f}m,detour={detour[j]:.3f})"
                )
            elif cond_tunnel_reacq_bounce[j]:
                flagged_local[j + 1] = (
                    f"multipath_outlier:tunnel_reacquisition_bounce(iter={iteration},"
                    f"v_out={v_out[j]:.1f}mps,v_bridge={v_bridge[j]:.1f}mps)"
                )
            elif cond_kinematic[j]:
                flagged_local[j + 1] = (
                    f"multipath_outlier:kinematic_reversal(iter={iteration},"
                    f"v_max={max(v_in[j], v_out[j]):.1f}mps,cos={cos_theta[j]:.2f})"
                )

        if is_smart and m_act >= 4:
            # Multi-fix (2-point or 3-point) short-plateau cellular ping-pong excursions
            min_plat_jump = max(95.0, 1.5 * min_jump)
            max_plat_net = max(52.0, 0.90 * min_jump)
            for k_plat in (2, 3):
                if m_act < k_plat + 2:
                    continue
                for j in range(m_act - k_plat - 1):
                    if any((j + off) in flagged_local for off in range(k_plat + 2)):
                        continue
                    dt_tot = float(t_act[j + k_plat + 1] - t_act[j])
                    if dt_tot <= 0.0 or dt_tot > 300.0:
                        continue
                    vec_in = pts[j + 1] - pts[j]
                    vec_out = pts[j + k_plat + 1] - pts[j + k_plat]
                    d_in_p = float(math.hypot(vec_in[0], vec_in[1]))
                    d_out_p = float(math.hypot(vec_out[0], vec_out[1]))
                    if d_in_p < min_plat_jump or d_out_p < min_plat_jump:
                        continue
                    mid_steps = [
                        float(math.hypot(*(pts[j + s + 1] - pts[j + s])))
                        for s in range(1, k_plat)
                    ]
                    if max(mid_steps) > 0.48 * min(d_in_p, d_out_p):
                        continue
                    d_net_p = float(math.hypot(*(pts[j + k_plat + 1] - pts[j])))
                    d_path_p = d_in_p + sum(mid_steps) + d_out_p
                    det_p = d_net_p / max(d_path_p, 1e-9)
                    if d_net_p > max_plat_net or det_p > 0.14:
                        continue
                    cos_io = float(vec_in[0] * vec_out[0] + vec_in[1] * vec_out[1]) / max(
                        d_in_p * d_out_p, 1e-9
                    )
                    v_in_p = d_in_p / max(1e-6, float(t_act[j + 1] - t_act[j]))
                    v_out_p = d_out_p / max(
                        1e-6, float(t_act[j + k_plat + 1] - t_act[j + k_plat])
                    )
                    if cos_io < -0.82 and max(v_in_p, v_out_p) >= 3.6:
                        for s in range(1, k_plat + 1):
                            flagged_local[j + s] = (
                                f"multipath_outlier:plateau_ping_pong(iter={iteration},"
                                f"k={k_plat},d_in={d_in_p:.1f}m,d_out={d_out_p:.1f}m,detour={det_p:.3f})"
                            )

            # Non-adjacent repeated lookup-table cell-tower centroid latch during active transit
            if iteration == 1 and m_act >= 5:
                for ja in range(1, m_act - 3):
                    for jb in range(ja + 2, m_act - 1):
                        dt_ab = float(t_act[jb] - t_act[ja])
                        if dt_ab > 300.0:
                            break
                        if dt_ab <= 0.0:
                            continue
                        if float(math.hypot(*(pts[jb] - pts[ja]))) > 1.5:
                            continue
                        exc_max = max(
                            float(math.hypot(*(pts[jm] - pts[ja]))) for jm in range(ja + 1, jb)
                        )
                        if exc_max < max(150.0, 2.5 * min_jump):
                            continue
                        da_prev = float(math.hypot(*(pts[ja] - pts[ja - 1])))
                        da_next = float(math.hypot(*(pts[ja + 1] - pts[ja])))
                        db_prev = float(math.hypot(*(pts[jb] - pts[jb - 1])))
                        db_next = float(math.hypot(*(pts[jb + 1] - pts[jb])))
                        if min(da_prev, da_next, db_prev, db_next) <= min_jump:
                            continue
                        va_max = max(
                            da_prev / max(1e-6, float(t_act[ja] - t_act[ja - 1])),
                            da_next / max(1e-6, float(t_act[ja + 1] - t_act[ja])),
                        )
                        vb_max = max(
                            db_prev / max(1e-6, float(t_act[jb] - t_act[jb - 1])),
                            db_next / max(1e-6, float(t_act[jb + 1] - t_act[jb])),
                        )
                        if min(va_max, vb_max) >= 3.0:
                            flagged_local.setdefault(
                                ja,
                                f"multipath_outlier:cell_tower_repeat(iter={iteration},exc={exc_max:.1f}m)",
                            )
                            flagged_local.setdefault(
                                jb,
                                f"multipath_outlier:cell_tower_repeat(iter={iteration},exc={exc_max:.1f}m)",
                            )

        seg_raw_dt = t_act[1:] - t_act[:-1]
        seg_dt_safe = np.maximum(seg_raw_dt, 1e-6)
        seg_d_legs = np.hypot(pts[1:, 0] - pts[:-1, 0], pts[1:, 1] - pts[:-1, 1])
        seg_super_legs = (
            (seg_raw_dt <= max_spike_window_s)
            & (seg_d_legs > min_jump)
            & ((seg_d_legs / seg_dt_safe) > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)
        )

        # Session-boundary sub-supersonic single-fix teleport check (>90 m/s deferred to Phase 2)
        gap_breaks = np.where(seg_raw_dt > max_interp_gap)[0]
        starts = [0] + [int(b + 1) for b in gap_breaks]
        ends = [int(b) for b in gap_breaks] + [m_act - 1]
        for s_start, s_end in zip(starts, ends):
            seg_len = s_end - s_start + 1
            if seg_len < 3:
                continue
            dt_01 = float(seg_dt_safe[s_start])
            d_01 = float(seg_d_legs[s_start])
            v_01 = d_01 / dt_01
            dt_12 = float(seg_dt_safe[s_start + 1])
            v_12 = float(seg_d_legs[s_start + 1]) / dt_12
            defer_start = (v_01 > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS) or (
                seg_len >= 4 and bool(seg_super_legs[s_start + 2])
            )
            if (
                not defer_start
                and dt_01 <= 300.0
                and d_01 > min_jump
                and v_01 > super_kinematic_mps
                and dt_12 <= 600.0
                and v_12 <= 25.0
            ):
                if s_start not in flagged_local and (s_start + 1) not in flagged_local:
                    flagged_local[s_start] = (
                        f"multipath_outlier:boundary_teleport(iter={iteration},v={v_01:.1f}mps,d={d_01:.1f}m)"
                    )

            if seg_len >= 4 or s_start not in flagged_local:
                dt_end = float(seg_dt_safe[s_end - 1])
                d_end = float(seg_d_legs[s_end - 1])
                v_end = d_end / dt_end
                dt_prev = float(seg_dt_safe[s_end - 2])
                v_prev = float(seg_d_legs[s_end - 2]) / dt_prev
                defer_end = (v_end > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS) or (
                    seg_len >= 4 and bool(seg_super_legs[s_end - 3])
                )
                if (
                    not defer_end
                    and dt_end <= 300.0
                    and d_end > min_jump
                    and v_end > super_kinematic_mps
                    and dt_prev <= 600.0
                    and v_prev <= 25.0
                    and (s_end - 1) not in flagged_local
                ):
                    flagged_local[s_end] = (
                        f"multipath_outlier:boundary_teleport(iter={iteration},v={v_end:.1f}mps,d={d_end:.1f}m)"
                    )

        if not flagged_local:
            break

        # Guard against emptying the entire position sequence on pathological synthetic bursts
        if m_act - len(flagged_local) < 1:
            best_local = min(flagged_local.keys(), key=lambda lk: positions[active_idx[lk]].accuracy_m)
            flagged_local.pop(best_local, None)
            if not flagged_local:
                break

        for loc_idx, reason_str in flagged_local.items():
            orig_i = int(active_idx[loc_idx])
            keep[orig_i] = False
            reasons[orig_i] = reason_str

    # Isolate sparse in-flight relocation glitches strictly between established ground trajectory cores
    inflight_peeled = np.zeros(n_pos, dtype=bool)
    core_active = np.where(keep)[0]
    if len(core_active) >= 10:
        c_pts = coords[core_active]
        c_ts = ts[core_active]
        c_acc = accs[core_active]
        c_dt = c_ts[1:] - c_ts[:-1]
        c_dt_safe = np.maximum(c_dt, 1e-6)
        c_d = np.hypot(c_pts[1:, 0] - c_pts[:-1, 0], c_pts[1:, 1] - c_pts[:-1, 1])
        c_v = c_d / c_dt_safe
        c_super_short = (
            (c_dt <= max_interp_gap)
            & (c_d > min_jump)
            & (c_v > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)
        )

        n_c_edges = len(c_dt)
        c_ok = np.zeros(n_c_edges, dtype=bool)
        for e_i in range(n_c_edges):
            dt_e = float(c_dt[e_i])
            d_e = float(c_d[e_i])
            v_e = float(c_v[e_i])
            if dt_e <= 300.0:
                if d_e <= min_jump or v_e <= MAX_PLAUSIBLE_TRANSIT_SPEED_MPS:
                    c_ok[e_i] = True
            elif dt_e <= max_interp_gap:
                max_ep_acc = max(float(c_acc[e_i]), float(c_acc[e_i + 1]))
                if d_e <= min_jump:
                    left_sup_sing = (
                        e_i > 0 and bool(c_super_short[e_i - 1]) and float(c_acc[e_i]) > 20.0
                    )
                    right_sup_sing = (
                        (e_i + 1) < n_c_edges
                        and bool(c_super_short[e_i + 1])
                        and float(c_acc[e_i + 1]) > 20.0
                    )
                    if not (left_sup_sing or right_sup_sing):
                        c_ok[e_i] = True
                elif d_e <= 2500.0 and (
                    v_e <= 4.5 or (v_e <= 8.0 and max_ep_acc <= 15.0)
                ):
                    left_sup_sing = (
                        e_i > 0
                        and bool(c_super_short[e_i - 1])
                        and not (
                            (e_i + 1) < n_c_edges
                            and 60.0 < float(c_dt[e_i + 1]) <= max_interp_gap
                            and float(c_d[e_i + 1]) <= 2500.0
                            and float(c_v[e_i + 1]) <= 8.0
                            and float(c_acc[e_i]) <= 20.0
                        )
                    )
                    right_sup_sing = (
                        (e_i + 1) < n_c_edges
                        and bool(c_super_short[e_i + 1])
                        and not (
                            e_i > 0
                            and 60.0 < float(c_dt[e_i - 1]) <= max_interp_gap
                            and float(c_d[e_i - 1]) <= 2500.0
                            and float(c_v[e_i - 1]) <= 8.0
                            and float(c_acc[e_i + 1]) <= 20.0
                        )
                    )
                    if not (left_sup_sing or right_sup_sing):
                        c_ok[e_i] = True

        c_d_prefix = np.concatenate(([0.0], np.cumsum(c_d)))
        c_acc_prefix = np.concatenate(([0.0], np.cumsum(c_acc)))
        dwell_floor_s = max(float(options.dwell_min_seconds), 180.0)
        last_hi = len(core_active) - 1

        def _qualifies_ground_core(r_lo: int, r_hi: int) -> bool:
            n_core = r_hi - r_lo + 1
            if n_core < 3:
                return False
            dur = float(c_ts[r_hi] - c_ts[r_lo])
            path_dist = float(c_d_prefix[r_hi] - c_d_prefix[r_lo])
            net_disp = float(
                np.hypot(c_pts[r_hi, 0] - c_pts[r_lo, 0], c_pts[r_hi, 1] - c_pts[r_lo, 1])
            )
            med_v = float(np.median(c_v[r_lo:r_hi]))
            if med_v > super_kinematic_mps:
                return False
            mean_acc = float(c_acc_prefix[r_hi + 1] - c_acc_prefix[r_lo]) / float(n_core)
            if n_core >= 5 and dur >= 30.0:
                if mean_acc <= 20.0 and (
                    path_dist > min_jump
                    or net_disp > 25.0
                    or dur >= dwell_floor_s
                    or n_core >= 18
                ):
                    return True
                if net_disp > max(150.0, 4.0 * mean_acc):
                    return True
            if dur >= dwell_floor_s and med_v <= 25.0 and mean_acc <= 20.0:
                return True
            iso_left = (r_lo == 0) or (float(c_dt[r_lo - 1]) > max_interp_gap)
            iso_right = (r_hi == last_hi) or (float(c_dt[r_hi]) > max_interp_gap)
            return bool(
                iso_left
                and iso_right
                and n_core >= 3
                and dur >= 20.0
                and path_dist > 15.0
                and net_disp > 15.0
                and med_v <= 25.0
                and mean_acc <= 20.0
            )

        dense_cores: list[tuple[int, int]] = []
        run_lo = 0
        for c_edge in range(n_c_edges):
            if not bool(c_ok[c_edge]):
                if _qualifies_ground_core(run_lo, c_edge):
                    dense_cores.append((run_lo, c_edge))
                run_lo = c_edge + 1
        if _qualifies_ground_core(run_lo, last_hi):
            dense_cores.append((run_lo, last_hi))

        for dc_i in range(len(dense_cores) - 1):
            _, end_m = dense_cores[dc_i]
            start_next, _ = dense_cores[dc_i + 1]
            if start_next - end_m <= 1:
                continue
            dt_cores = float(c_ts[start_next] - c_ts[end_m])
            d_cores = float(
                np.hypot(
                    c_pts[start_next, 0] - c_pts[end_m, 0],
                    c_pts[start_next, 1] - c_pts[end_m, 1],
                )
            )
            if (
                dt_cores > max_interp_gap
                and d_cores > min_jump
                and (d_cores / dt_cores) > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS
            ):
                eff_end = end_m
                while eff_end + 1 < start_next:
                    sub_lo = eff_end + 1
                    sub_hi = sub_lo
                    while (
                        sub_hi + 1 < start_next
                        and float(c_dt[sub_hi]) <= 300.0
                        and (float(c_d[sub_hi]) <= min_jump or float(c_v[sub_hi]) <= 25.0)
                    ):
                        sub_hi += 1
                    sub_len = sub_hi - sub_lo + 1
                    sub_path = float(c_d_prefix[sub_hi] - c_d_prefix[sub_lo])
                    sub_mean_acc = (
                        float(c_acc_prefix[sub_hi + 1] - c_acc_prefix[sub_lo]) / float(sub_len)
                    )
                    dt_br = float(c_dt[eff_end])
                    d_br = float(c_d[eff_end])
                    v_br = float(c_v[eff_end])
                    if (
                        sub_len >= 2
                        and dt_br <= max_interp_gap
                        and v_br <= 35.0
                        and sub_path > 15.0
                        and sub_mean_acc <= 20.0
                    ) or (
                        d_br <= 2500.0
                        and v_br <= 4.5
                        and sub_mean_acc <= 20.0
                        and ((sub_len >= 2 and sub_path > 15.0) or not bool(c_super_short[sub_hi]))
                    ):
                        eff_end = sub_hi
                    else:
                        break

                eff_start = start_next
                while eff_start - 1 > eff_end:
                    sub_hi = eff_start - 1
                    sub_lo = sub_hi
                    while (
                        sub_lo - 1 > eff_end
                        and float(c_dt[sub_lo - 1]) <= 300.0
                        and (float(c_d[sub_lo - 1]) <= min_jump or float(c_v[sub_lo - 1]) <= 25.0)
                    ):
                        sub_lo -= 1
                    sub_len = sub_hi - sub_lo + 1
                    sub_path = float(c_d_prefix[sub_hi] - c_d_prefix[sub_lo])
                    sub_mean_acc = (
                        float(c_acc_prefix[sub_hi + 1] - c_acc_prefix[sub_lo]) / float(sub_len)
                    )
                    dt_br = float(c_dt[sub_hi])
                    d_br = float(c_d[sub_hi])
                    v_br = float(c_v[sub_hi])
                    if (
                        sub_len >= 2
                        and dt_br <= max_interp_gap
                        and v_br <= 35.0
                        and sub_path > 15.0
                        and sub_mean_acc <= 20.0
                    ) or (
                        d_br <= 2500.0
                        and v_br <= 4.5
                        and sub_mean_acc <= 20.0
                        and ((sub_len >= 2 and sub_path > 15.0) or not bool(c_super_short[sub_lo - 1]))
                    ):
                        eff_start = sub_lo
                    else:
                        break

                v_reloc = d_cores / dt_cores
                for mid_loc in range(eff_end + 1, eff_start):
                    orig_mid = int(core_active[mid_loc])
                    keep[orig_mid] = False
                    inflight_peeled[orig_mid] = True
                    reasons[orig_mid] = (
                        f"multipath_outlier:inflight_relocation("
                        f"v_cores={v_reloc:.1f}mps,dt={dt_cores:.0f}s)"
                    )

    # Phase 2: Iterative supersonic (> 90 m/s) mutual-corroboration & Mach-burst gate
    orig_session_step = np.concatenate(
        ([0], np.cumsum((np.diff(ts) > max_interp_gap).astype(np.int32)))
    )
    _, sess_first_idx, sess_counts = np.unique(
        orig_session_step, return_index=True, return_counts=True
    )
    sess_last_idx = sess_first_idx + sess_counts - 1
    sess_raw_sup_count = np.zeros(len(sess_counts), dtype=np.int32)
    for e_orig in np.where(orig_short_super_edge)[0]:
        s_l = int(orig_session_step[int(e_orig)])
        s_r = int(orig_session_step[int(e_orig) + 1])
        if s_l == s_r:
            sess_raw_sup_count[s_l] += 1

    dwell_cap_s = max(float(options.dwell_min_seconds), 180.0)
    dwell_rad_m = max(15.0, float(options.dwell_radius_m))
    peeled_sup_left = np.zeros(n_pos, dtype=bool)
    peeled_sup_right = np.zeros(n_pos, dtype=bool)
    inflight_prefix = np.concatenate(([0], np.cumsum(inflight_peeled.astype(np.int32))))

    def _classify_runs(
        pts_arr: np.ndarray,
        s_arr: np.ndarray,
        e_arr: np.ndarray,
        dist_arr: np.ndarray,
        dur_arr: np.ndarray,
        acc_arr: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        n_arr = e_arr - s_arr + 1
        net_arr = np.hypot(
            pts_arr[e_arr, 0] - pts_arr[s_arr, 0],
            pts_arr[e_arr, 1] - pts_arr[s_arr, 1],
        )
        diag_arr = np.zeros(len(n_arr), dtype=np.float64)
        max_exc_arr = np.zeros(len(n_arr), dtype=np.float64)
        idx_k = 0
        while idx_k < len(n_arr):
            sk = int(s_arr[idx_k])
            ek = int(e_arr[idx_k])
            if ek > sk:
                sl = pts_arr[sk:ek + 1]
                diag_val = float(
                    math.hypot(
                        float(np.max(sl[:, 0]) - np.min(sl[:, 0])),
                        float(np.max(sl[:, 1]) - np.min(sl[:, 1])),
                    )
                )
                if ek - sk + 1 >= 6:
                    exc_val = float(
                        np.max(np.hypot(sl[:, 0] - sl[0, 0], sl[:, 1] - sl[0, 1]))
                    )
                else:
                    exc_val = float(net_arr[idx_k])
            else:
                diag_val = 0.0
                exc_val = 0.0
            end_same = idx_k + 1
            while (
                end_same < len(n_arr)
                and int(s_arr[end_same]) == sk
                and int(e_arr[end_same]) == ek
            ):
                end_same += 1
            diag_arr[idx_k:end_same] = diag_val
            max_exc_arr[idx_k:end_same] = exc_val
            idx_k = end_same

        directness_arr = net_arr / np.maximum(dist_arr, 1e-9)
        mov_walk = (
            (
                (n_arr >= 3)
                & (directness_arr >= 0.50)
                & ((dist_arr > min_jump) | ((net_arr / np.maximum(dur_arr, 1e-6)) >= 0.75))
                & (
                    ((acc_arr <= 20.0) & (net_arr > np.maximum(25.0, 1.75 * acc_arr)))
                    | ((acc_arr <= 25.0) & (net_arr > np.maximum(35.0, 2.0 * acc_arr)))
                    | (
                        (n_arr >= 6)
                        & (directness_arr >= 0.60)
                        & (net_arr > np.maximum(150.0, 4.0 * acc_arr))
                    )
                )
            )
            | (
                (n_arr >= 6)
                & (acc_arr <= 20.0)
                & (dist_arr > np.maximum(min_jump, 4.0 * acc_arr))
                & (diag_arr > np.maximum(min_jump, 2.5 * acc_arr))
                & (max_exc_arr > np.maximum(dwell_rad_m, 2.0 * acc_arr))
            )
        )
        max_jit_dist = np.maximum(
            min_jump,
            np.maximum(1, n_arr - 1) * 2.5 * acc_arr,
        )
        is_jitter = (
            (dist_arr <= min_jump)
            | ((diag_arr <= dwell_rad_m) & (net_arr <= 25.0))
            | (
                (acc_arr > 15.0)
                & (dist_arr <= max_jit_dist)
                & (net_arr <= np.maximum(min_jump, 2.5 * acc_arr))
            )
            | (
                (acc_arr >= 25.0)
                & (net_arr <= np.maximum(150.0, 3.0 * acc_arr))
                & (diag_arr <= np.maximum(180.0, 3.5 * acc_arr))
            )
        )
        tight5 = (n_arr == 1) | (
            (n_arr <= 5) & (dur_arr < dwell_cap_s) & (~mov_walk) & is_jitter
        )
        stat_lock = (n_arr == 1) | (
            (n_arr <= 16) & (dur_arr < dwell_cap_s) & (~mov_walk) & is_jitter
        )
        return tight5, stat_lock, mov_walk, is_jitter, net_arr

    max_sup_iters = max(64, n_pos)
    for sup_iter in range(1, max_sup_iters + 1):
        active_idx = np.where(keep)[0]
        m_act = len(active_idx)
        if m_act == 1:
            only_orig = int(active_idx[0])
            only_sess = int(orig_session_step[only_orig])
            sess_del = int(sess_counts[only_sess]) - 1
            if (
                int(sess_raw_sup_count[only_sess]) >= 12
                and sess_del >= 12
                and (
                    bool(peeled_sup_left[only_orig])
                    or bool(peeled_sup_right[only_orig])
                    or bool(orig_raw_super_left[only_orig])
                    or bool(orig_raw_super_right[only_orig])
                    or int(sess_raw_sup_count[only_sess]) >= 14
                )
            ):
                keep[only_orig] = False
                reasons[only_orig] = (
                    f"multipath_outlier:supersonic_burst(iter={sup_iter},v=0.0mps)"
                )
            break
        if m_act < 2:
            break

        pts = coords[active_idx]
        t_act = ts[active_idx]
        acc_act = accs[active_idx]
        raw_dt = t_act[1:] - t_act[:-1]
        dt_safe = np.maximum(raw_dt, 1e-6)
        d_legs = np.hypot(pts[1:, 0] - pts[:-1, 0], pts[1:, 1] - pts[:-1, 1])
        v_legs = d_legs / dt_safe
        raw_super = (d_legs > min_jump) & (v_legs > MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)

        acc_prefix = np.concatenate(([0.0], np.cumsum(acc_act)))
        prec_prefix = np.concatenate(([0.0], np.cumsum(1.0 / np.maximum(acc_act, 1.0) ** 2)))
        leg_prefix = np.concatenate(([0.0], np.cumsum(d_legs)))

        orig_gap = active_idx[1:] - active_idx[:-1]
        act_sess = orig_session_step[active_idx]
        same_prev_sess = act_sess[1:] == act_sess[:-1]
        del_before = active_idx - sess_first_idx[act_sess]
        del_before[1:] = np.where(same_prev_sess, orig_gap - 1, del_before[1:])
        del_after = sess_last_idx[act_sess] - active_idx
        del_after[:-1] = np.where(same_prev_sess, orig_gap - 1, del_after[:-1])

        del_int_sup_edge = (~keep[:-1]) & (~keep[1:]) & orig_short_super_edge
        del_int_sup_prefix = np.concatenate(([0], np.cumsum(del_int_sup_edge.astype(np.int32))))

        span_l_lo = sess_first_idx[act_sess].copy()
        span_l_lo[1:] = np.where(same_prev_sess, active_idx[:-1], span_l_lo[1:])
        span_r_hi = sess_last_idx[act_sess].copy()
        span_r_hi[:-1] = np.where(same_prev_sess, active_idx[1:], span_r_hi[:-1])
        sup_cnt_left = orig_super_prefix[active_idx] - orig_super_prefix[span_l_lo]
        sup_cnt_right = orig_super_prefix[span_r_hi] - orig_super_prefix[active_idx]
        int_sup_left = del_int_sup_prefix[active_idx] - del_int_sup_prefix[span_l_lo]
        int_sup_right = del_int_sup_prefix[span_r_hi] - del_int_sup_prefix[active_idx]

        vert_peeled_sup_in = peeled_sup_left[active_idx] | ((del_before >= 1) & (sup_cnt_left >= 1))
        vert_peeled_sup_out = peeled_sup_right[active_idx] | ((del_after >= 1) & (sup_cnt_right >= 1))
        vert_any_sup_in = orig_raw_super_left[active_idx] | vert_peeled_sup_in
        vert_any_sup_out = orig_raw_super_right[active_idx] | vert_peeled_sup_out
        vert_burst_in = ((del_before >= 2) & (int_sup_left >= 1)) | (
            (del_before >= 15) & ((sup_cnt_left >= 1) | peeled_sup_left[active_idx])
        )
        vert_burst_out = ((del_after >= 2) & (int_sup_right >= 1)) | (
            (del_after >= 15) & ((sup_cnt_right >= 1) | peeled_sup_right[active_idx])
        )

        # Pre-compute tight/coarse stationary clusters before peeled_session_break
        pair_mean_acc = 0.5 * (acc_act[:-1] + acc_act[1:])
        stat_step_lim = np.where(
            pair_mean_acc > 15.0,
            np.maximum(min_jump, 2.5 * pair_mean_acc),
            min_jump,
        )
        pre_stat_cont = (
            (raw_dt <= max_interp_gap)
            & (~raw_super)
            & (orig_gap < 5)
            & (
                (d_legs <= stat_step_lim)
                | (
                    (raw_dt <= 60.0)
                    & (d_legs <= 150.0)
                    & (np.minimum(acc_act[:-1], acc_act[1:]) >= 25.0)
                )
            )
        )
        pre_s = np.arange(m_act, dtype=np.int32)
        for idx_s in range(1, m_act):
            if bool(pre_stat_cont[idx_s - 1]):
                pre_s[idx_s] = pre_s[idx_s - 1]
        pre_e = np.arange(m_act, dtype=np.int32)
        for idx_s in range(m_act - 2, -1, -1):
            if bool(pre_stat_cont[idx_s]):
                pre_e[idx_s] = pre_e[idx_s + 1]
        pre_len = pre_e - pre_s + 1
        pre_dist = leg_prefix[pre_e] - leg_prefix[pre_s]
        pre_dur = t_act[pre_e] - t_act[pre_s]
        pre_acc = (acc_prefix[pre_e + 1] - acc_prefix[pre_s]) / np.maximum(pre_len, 1)
        _, pre_cap, _, _, _ = _classify_runs(pts, pre_s, pre_e, pre_dist, pre_dur, pre_acc)
        pre_has_sup = vert_any_sup_in[pre_s] | vert_any_sup_out[pre_e]
        pre_edge_sup_cap = (pre_cap[:-1] & pre_has_sup[:-1]) | (pre_cap[1:] & pre_has_sup[1:])

        intra_sub_ok = (
            (raw_dt <= max_interp_gap)
            & (~raw_super)
            & (~(pre_edge_sup_cap & ((d_legs > 800.0) | (v_legs > 18.0))))
        )
        sub_s = np.arange(m_act, dtype=np.int32)
        for idx_r in range(1, m_act):
            if bool(intra_sub_ok[idx_r - 1]):
                sub_s[idx_r] = sub_s[idx_r - 1]
        sub_e = np.arange(m_act, dtype=np.int32)
        for idx_r in range(m_act - 2, -1, -1):
            if bool(intra_sub_ok[idx_r]):
                sub_e[idx_r] = sub_e[idx_r + 1]
        sub_len = sub_e - sub_s + 1
        sub_dist = leg_prefix[sub_e] - leg_prefix[sub_s]
        sub_dur = t_act[sub_e] - t_act[sub_s]
        sub_mean_acc = (acc_prefix[sub_e + 1] - acc_prefix[sub_s]) / np.maximum(sub_len, 1)
        _, sub_is_cap, sub_mov_walk, _, sub_net_disp = _classify_runs(
            pts, sub_s, sub_e, sub_dist, sub_dur, sub_mean_acc
        )
        sub_adj_sup = vert_any_sup_in[sub_s] | vert_any_sup_out[sub_e]
        sub_sess_pure_burst = (
            sub_is_cap
            & (sess_raw_sup_count[act_sess] >= 12)
            & ((del_before[sub_s] + del_after[sub_e]) >= 12)
        )
        sub_established = (~sub_is_cap) & (
            ((sub_len >= 3) & (sub_dur >= dwell_cap_s) & (sub_mean_acc <= 25.0))
            | sub_mov_walk
            | (
                (sub_len >= 6)
                & (sub_dist > np.maximum(min_jump, 3.0 * sub_mean_acc))
                & (sub_net_disp > np.maximum(min_jump, 2.0 * sub_mean_acc))
            )
            | ((sub_len >= 18) & (sub_mean_acc <= 20.0))
        )
        valid_sub_sess = (
            sub_established
            & (~(sub_is_cap & sub_adj_sup))
            & (~(pre_cap & pre_has_sup))
            & (~sub_sess_pure_burst)
        )

        edge_inflight_cnt = inflight_prefix[active_idx[1:] + 1] - inflight_prefix[active_idx[:-1]]
        edge_sup_cnt = orig_super_prefix[active_idx[1:]] - orig_super_prefix[active_idx[:-1]]
        edge_int_sup_cnt = del_int_sup_prefix[active_idx[1:]] - del_int_sup_prefix[active_idx[:-1]]
        has_orig_break = (orig_session_step[active_idx[1:]] - orig_session_step[active_idx[:-1]]) > 0
        peeled_session_break = (
            (raw_dt > max_interp_gap)
            & valid_sub_sess[:-1]
            & valid_sub_sess[1:]
            & (
                (~raw_super)
                | (
                    (v_legs <= 340.0)
                    & ((edge_inflight_cnt >= 1) | (orig_gap < 15))
                )
            )
        )
        is_short = ((raw_dt <= max_interp_gap) | (~has_orig_break)) & (~peeled_session_break)
        is_super = is_short & raw_super

        coherent_rail_leg = np.zeros(m_act - 1, dtype=bool)
        if m_act >= 3:
            dv_prev = pts[1:-1] - pts[:-2]
            dv_next = pts[2:] - pts[1:-1]
            cos_adj = np.sum(dv_prev * dv_next, axis=1) / np.maximum(
                d_legs[:-1] * d_legs[1:], 1e-9
            )
            pair_collinear = (
                is_short[:-1]
                & is_short[1:]
                & (~is_super[:-1])
                & (~is_super[1:])
                & (raw_dt[:-1] <= 120.0)
                & (raw_dt[1:] <= 120.0)
                & (d_legs[:-1] > min_jump)
                & (d_legs[1:] > min_jump)
                & (v_legs[:-1] >= 15.0)
                & (v_legs[1:] >= 15.0)
                & (cos_adj >= 0.70)
                & (
                    np.maximum(v_legs[:-1], v_legs[1:])
                    <= 2.2 * np.minimum(v_legs[:-1], v_legs[1:])
                )
            )
            coherent_rail_leg[:-1] |= pair_collinear
            coherent_rail_leg[1:] |= pair_collinear

        stat_cont = is_short & pre_stat_cont
        stat_s = np.arange(m_act, dtype=np.int32)
        for idx_s in range(1, m_act):
            if bool(stat_cont[idx_s - 1]):
                stat_s[idx_s] = stat_s[idx_s - 1]
        stat_e = np.arange(m_act, dtype=np.int32)
        for idx_s in range(m_act - 2, -1, -1):
            if bool(stat_cont[idx_s]):
                stat_e[idx_s] = stat_e[idx_s + 1]
        stat_len = stat_e - stat_s + 1
        stat_dist = leg_prefix[stat_e] - leg_prefix[stat_s]
        stat_obs_dur = t_act[stat_e] - t_act[stat_s]
        stat_mean_acc = (acc_prefix[stat_e + 1] - acc_prefix[stat_s]) / np.maximum(stat_len, 1)
        _, stat_lock, _, _, _ = _classify_runs(
            pts, stat_s, stat_e, stat_dist, stat_obs_dur, stat_mean_acc
        )
        stat_has_sup = vert_any_sup_in[stat_s] | vert_any_sup_out[stat_e]
        edge_adj_sup_cap = (
            ((stat_lock[:-1] & stat_has_sup[:-1]) | (stat_lock[1:] & stat_has_sup[1:]))
            & (~coherent_rail_leg)
        )

        clean_cont = (
            is_short
            & (~is_super)
            & (orig_gap < 5)
            & (
                (d_legs <= min_jump)
                | (
                    (raw_dt <= 120.0)
                    & ((v_legs <= super_kinematic_mps) | coherent_rail_leg)
                    & (edge_sup_cnt == 0)
                    & (~edge_adj_sup_cap)
                )
                | (
                    (d_legs <= 800.0)
                    & (v_legs <= 4.5)
                    & (edge_sup_cnt == 0)
                    & (~vert_any_sup_in[:-1])
                    & (~vert_any_sup_out[:-1])
                    & (~vert_any_sup_in[1:])
                    & (~vert_any_sup_out[1:])
                    & (~edge_adj_sup_cap)
                )
            )
        )
        run_s = np.arange(m_act, dtype=np.int32)
        for idx_r in range(1, m_act):
            if bool(clean_cont[idx_r - 1]):
                run_s[idx_r] = run_s[idx_r - 1]
        run_e = np.arange(m_act, dtype=np.int32)
        for idx_r in range(m_act - 2, -1, -1):
            if bool(clean_cont[idx_r]):
                run_e[idx_r] = run_e[idx_r + 1]
        run_len = run_e - run_s + 1
        run_dist = leg_prefix[run_e] - leg_prefix[run_s]
        run_obs_dur = t_act[run_e] - t_act[run_s]
        run_dt = np.maximum(run_obs_dur, 1e-6)
        run_seg_v = np.where(run_len >= 2, run_dist / run_dt, 0.0)
        run_mean_acc = (acc_prefix[run_e + 1] - acc_prefix[run_s]) / np.maximum(run_len, 1)

        run_tight5, run_stat_lock, _, _, _ = _classify_runs(
            pts, run_s, run_e, run_dist, run_obs_dur, run_mean_acc
        )
        left_tight5 = run_tight5[:-1]
        right_tight5 = run_tight5[1:]
        left_stat_lock = run_stat_lock[:-1]
        right_stat_lock = run_stat_lock[1:]

        run_peeled_sup = vert_peeled_sup_in[run_s] | vert_peeled_sup_out[run_e]
        run_any_sup = vert_any_sup_in[run_s] | vert_any_sup_out[run_e]
        both_adj_sup = run_any_sup[:-1] & run_any_sup[1:]

        inner_has_raw_burst = ((orig_gap >= 3) & (edge_int_sup_cnt >= 1)) | (
            (orig_gap >= 15)
            & (
                (edge_sup_cnt >= 1)
                | vert_any_sup_out[:-1]
                | vert_any_sup_in[1:]
            )
        )
        left_has_raw_burst = inner_has_raw_burst | vert_burst_in[run_s[:-1]]
        right_has_raw_burst = inner_has_raw_burst | vert_burst_out[run_e[1:]]
        left_has_large_burst = ((orig_gap >= 15) & vert_any_sup_out[:-1]) | (
            (del_before[run_s[:-1]] >= 15) & vert_any_sup_in[run_s[:-1]]
        )
        right_has_large_burst = ((orig_gap >= 15) & vert_any_sup_in[1:]) | (
            (del_after[run_e[1:]] >= 15) & vert_any_sup_out[run_e[1:]]
        )
        left_has_med_burst = ((orig_gap >= 6) & vert_any_sup_out[:-1]) | (
            (del_before[run_s[:-1]] >= 5) & vert_any_sup_in[run_s[:-1]]
        )
        right_has_med_burst = ((orig_gap >= 6) & vert_any_sup_in[1:]) | (
            (del_after[run_e[1:]] >= 5) & vert_any_sup_out[run_e[1:]]
        )

        left_burst_jump = (
            (d_legs > 800.0)
            | (v_legs > np.maximum(2.5 * run_seg_v[1:], 3.0))
            | (run_mean_acc[:-1] > 15.0)
        )
        right_burst_jump = (
            (d_legs > 800.0)
            | (v_legs > np.maximum(2.5 * run_seg_v[:-1], 3.0))
            | (run_mean_acc[1:] > 15.0)
        )
        left_med_jump = (
            ((d_legs > 800.0) & (v_legs > np.maximum(4.0 * run_seg_v[1:], 35.0)))
            | (v_legs > super_kinematic_mps)
            | ((run_mean_acc[:-1] > 15.0) & left_burst_jump)
        )
        right_med_jump = (
            ((d_legs > 800.0) & (v_legs > np.maximum(4.0 * run_seg_v[:-1], 35.0)))
            | (v_legs > super_kinematic_mps)
            | ((run_mean_acc[1:] > 15.0) & right_burst_jump)
        )

        # Mid-run excursion cap / isolated long-dropout hairpin check
        mid_excursion_edge = np.zeros(m_act - 1, dtype=bool)
        idx_m = 0
        while idx_m < m_act:
            rm_s = int(run_s[idx_m])
            rm_e = int(run_e[idx_m])
            if (
                bool(run_stat_lock[rm_s])
                and rm_s > 0
                and rm_e + 1 < m_act
                and bool(is_short[rm_s - 1])
                and bool(is_short[rm_e])
            ):
                d_in_m = float(d_legs[rm_s - 1])
                d_out_m = float(d_legs[rm_e])
                if d_in_m > min_jump and d_out_m > min_jump and max(d_in_m, d_out_m) > 800.0:
                    d_chord_m = float(
                        math.hypot(
                            float(pts[rm_e + 1, 0] - pts[rm_s - 1, 0]),
                            float(pts[rm_e + 1, 1] - pts[rm_s - 1, 1]),
                        )
                    )
                    detour_m = d_chord_m / max(d_in_m + d_out_m, 1e-9)
                    long_sing_hairpin = (
                        rm_s == rm_e
                        and int(run_len[rm_s - 1]) >= 3
                        and int(run_len[rm_e + 1]) >= 3
                        and min(d_in_m, d_out_m) > 2500.0
                        and detour_m < 0.15
                        and float(v_legs[rm_s - 1]) > max(4.0 * float(run_seg_v[rm_s - 1]), 5.0)
                        and float(v_legs[rm_e]) > max(4.0 * float(run_seg_v[rm_e + 1]), 5.0)
                    )
                    if (bool(run_any_sup[rm_s]) and detour_m < 0.40) or long_sing_hairpin:
                        mid_excursion_edge[rm_s - 1] = True
                        mid_excursion_edge[rm_e] = True
            idx_m = rm_e + 1

        left_cap_for_sub15 = left_tight5 | (
            left_stat_lock
            & ((run_mean_acc[:-1] > 15.0) | (d_legs > 800.0) | (v_legs > 18.0))
        )
        right_cap_for_sub15 = right_tight5 | (
            right_stat_lock
            & ((run_mean_acc[1:] > 15.0) | (d_legs > 800.0) | (v_legs > 18.0))
        )
        peeled_single_sup_side = (~coherent_rail_leg) & (
            (
                left_cap_for_sub15
                & run_peeled_sup[:-1]
                & (run_len[1:] >= 3)
                & (
                    ((run_mean_acc[:-1] > 15.0) & left_burst_jump)
                    | (
                        (raw_dt <= 120.0)
                        & (d_legs > 800.0)
                        & (v_legs > np.maximum(2.5 * run_seg_v[1:], 3.0))
                    )
                    | (
                        (raw_dt > max_spike_window_s)
                        & (v_legs > np.maximum(4.0 * run_seg_v[1:], 25.0))
                    )
                )
            )
            | (
                right_cap_for_sub15
                & run_peeled_sup[1:]
                & (run_len[:-1] >= 3)
                & (
                    ((run_mean_acc[1:] > 15.0) & right_burst_jump)
                    | (
                        (raw_dt <= 120.0)
                        & (d_legs > 800.0)
                        & (v_legs > np.maximum(2.5 * run_seg_v[:-1], 3.0))
                    )
                    | (
                        (raw_dt > max_spike_window_s)
                        & (v_legs > np.maximum(4.0 * run_seg_v[:-1], 25.0))
                    )
                )
            )
        )

        burst_base = is_short & (~is_super) & (d_legs > min_jump)
        raw_burst_pair = (
            burst_base
            & left_stat_lock
            & right_stat_lock
            & ((orig_gap >= 12) | (d_legs > 800.0) | (v_legs > 3.0))
            & (
                (
                    (orig_gap >= 12)
                    & (both_adj_sup | vert_any_sup_out[:-1] | vert_any_sup_in[1:])
                )
                | (
                    left_has_raw_burst
                    & right_has_raw_burst
                    & (
                        (left_tight5 & right_tight5)
                        | (orig_gap >= 15)
                        | (d_legs > 800.0)
                        | (run_mean_acc[:-1] > 15.0)
                        | (run_mean_acc[1:] > 15.0)
                    )
                )
            )
        )
        raw_burst_side = (
            burst_base
            & (
                (left_stat_lock & left_has_large_burst & left_burst_jump)
                | (right_stat_lock & right_has_large_burst & right_burst_jump)
                | (left_cap_for_sub15 & left_has_raw_burst & left_burst_jump)
                | (right_cap_for_sub15 & right_has_raw_burst & right_burst_jump)
                | (left_stat_lock & left_has_med_burst & left_med_jump)
                | (right_stat_lock & right_has_med_burst & right_med_jump)
                | (
                    left_stat_lock
                    & run_any_sup[:-1]
                    & (run_mean_acc[:-1] > 15.0)
                    & (d_legs > 800.0)
                    & (v_legs > np.maximum(2.5 * run_seg_v[1:], 3.0))
                )
                | (
                    right_stat_lock
                    & run_any_sup[1:]
                    & (run_mean_acc[1:] > 15.0)
                    & (d_legs > 800.0)
                    & (v_legs > np.maximum(2.5 * run_seg_v[:-1], 3.0))
                )
                | peeled_single_sup_side
                | mid_excursion_edge
            )
        )
        diluted_multi = (
            burst_base
            & (orig_gap >= 10)
            & ((raw_dt > 60.0) | (d_legs > 800.0))
            & (
                (
                    left_stat_lock
                    & (run_len[1:] >= 2)
                    & (
                        (run_len[1:] > run_len[:-1])
                        | ((run_dist[1:] > min_jump) & (run_mean_acc[1:] <= 20.0))
                        | (~right_stat_lock)
                    )
                    & (v_legs > np.maximum(2.5 * run_seg_v[1:], 3.0))
                )
                | (
                    right_stat_lock
                    & (run_len[:-1] >= 2)
                    & (
                        (run_len[:-1] > run_len[1:])
                        | ((run_dist[:-1] > min_jump) & (run_mean_acc[:-1] <= 20.0))
                        | (~left_stat_lock)
                    )
                    & (v_legs > np.maximum(2.5 * run_seg_v[:-1], 3.0))
                )
            )
        )
        diluted_sing = (
            burst_base
            & (orig_gap >= 5)
            & ((raw_dt > 60.0) | (d_legs > 800.0) | both_adj_sup)
            & left_tight5
            & right_tight5
            & (v_legs > 3.0)
        )
        is_burst_diluted = raw_burst_pair | raw_burst_side | diluted_multi | diluted_sing
        is_split = is_super | is_burst_diluted

        if not bool(np.any(is_split)):
            # Check for surviving single-cap remnants of pure supersonic bursts
            pure_remnant_flagged = False
            g_br = np.where(~is_short)[0]
            gs_list = [0] + [int(b + 1) for b in g_br]
            ge_list = [int(b) for b in g_br] + [m_act - 1]
            for gs_i, ge_i in zip(gs_list, ge_list):
                gl_i = ge_i - gs_i + 1
                if gl_i <= 16:
                    gd_i = float(leg_prefix[ge_i] - leg_prefix[gs_i])
                    gt_i = float(t_act[ge_i] - t_act[gs_i])
                    ga_i = float(acc_prefix[ge_i + 1] - acc_prefix[gs_i]) / float(gl_i)
                    _, cap_arr_i, _, _, _ = _classify_runs(
                        pts,
                        np.array([gs_i], dtype=np.int32),
                        np.array([ge_i], dtype=np.int32),
                        np.array([gd_i], dtype=np.float64),
                        np.array([gt_i], dtype=np.float64),
                        np.array([ga_i], dtype=np.float64),
                    )
                    orig_gs = int(active_idx[gs_i])
                    orig_ge = int(active_idx[ge_i])
                    sess_gs = int(orig_session_step[orig_gs])
                    sess_sup_cnt = int(sess_raw_sup_count[sess_gs])
                    rem_del = (
                        (orig_ge - orig_gs + 1 - gl_i)
                        + int(del_before[gs_i])
                        + int(del_after[ge_i])
                    )
                    if (
                        bool(cap_arr_i[0])
                        and sess_sup_cnt >= 12
                        and rem_del >= max(12, gl_i)
                        and (
                            bool(vert_any_sup_in[gs_i])
                            or bool(vert_any_sup_out[ge_i])
                            or (sess_sup_cnt >= 14 and rem_del >= max(14, 2 * gl_i))
                        )
                    ):
                        for k_rem in range(gs_i, ge_i + 1):
                            keep[int(active_idx[k_rem])] = False
                            reasons[int(active_idx[k_rem])] = (
                                f"multipath_outlier:supersonic_burst(iter={sup_iter},v=0.0mps)"
                            )
                        pure_remnant_flagged = True
            if pure_remnant_flagged:
                continue
            break

        sup_flagged: dict[int, str] = {}
        group_breaks = np.where(~is_short)[0]
        g_starts = [0] + [int(b + 1) for b in group_breaks]
        g_ends = [int(b) for b in group_breaks] + [m_act - 1]

        for g_start, g_end in zip(g_starts, g_ends):
            g_len = g_end - g_start + 1
            if g_len < 2 or not bool(np.any(is_split[g_start:g_end])):
                continue

            # Fast O(g_len)-memory check for pure mutually-supersonic bursts of any length
            if bool(np.all(is_super[g_start:g_end])):
                sub_pts = pts[g_start:g_end + 1]
                sub_t = t_act[g_start:g_end + 1]
                any_compatible_pair = False
                for u_idx in range(g_len - 1):
                    dt_row = np.maximum(sub_t[u_idx + 1:] - sub_t[u_idx], 1e-6)
                    d_row = np.hypot(
                        sub_pts[u_idx + 1:, 0] - sub_pts[u_idx, 0],
                        sub_pts[u_idx + 1:, 1] - sub_pts[u_idx, 1],
                    )
                    if bool(
                        np.any(
                            (d_row <= min_jump)
                            | ((d_row / dt_row) <= MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)
                        )
                    ):
                        any_compatible_pair = True
                        break
                if not any_compatible_pair:
                    for k_loc in range(g_start, g_end + 1):
                        v_ref = float(v_legs[k_loc] if k_loc < g_end else v_legs[k_loc - 1])
                        sup_flagged[k_loc] = (
                            f"multipath_outlier:supersonic_burst(iter={sup_iter},v={v_ref:.1f}mps)"
                        )
                    continue

            # Partition group along split edges and jump-bounded locks into sub-components
            comps: list[tuple[int, int]] = []
            c_start = g_start
            for edge_k in range(g_start, g_end):
                split_here = bool(is_split[edge_k]) or (float(raw_dt[edge_k]) > max_interp_gap)
                if not split_here and float(d_legs[edge_k]) > min_jump:
                    d_ek = float(d_legs[edge_k])
                    v_ek = float(v_legs[edge_k])
                    if v_ek > super_kinematic_mps and not bool(coherent_rail_leg[edge_k]):
                        split_here = True
                    elif not bool(coherent_rail_leg[edge_k]):
                        cur_sub_len = edge_k - c_start + 1
                        cur_sub_dist = float(leg_prefix[edge_k] - leg_prefix[c_start])
                        cur_sub_acc = (
                            float(acc_prefix[edge_k + 1] - acc_prefix[c_start])
                            / float(cur_sub_len)
                        )
                        cur_sub_lim = (
                            max(min_jump, max(1, cur_sub_len - 1) * 2.5 * cur_sub_acc)
                            if cur_sub_acc > 15.0
                            else min_jump
                        )
                        left_bounded = (
                            c_start > g_start and bool(is_split[c_start - 1])
                        ) or bool(vert_peeled_sup_in[c_start])
                        if left_bounded and (
                            cur_sub_len <= 5
                            or (
                                cur_sub_len <= 16
                                and (cur_sub_dist <= cur_sub_lim or cur_sub_acc >= 25.0)
                            )
                        ):
                            r_end = edge_k + 1
                            r_lim = min(g_end, edge_k + 16)
                            while (
                                r_end < r_lim
                                and not bool(is_split[r_end])
                                and float(raw_dt[r_end]) <= 300.0
                                and float(v_legs[r_end]) <= super_kinematic_mps
                            ):
                                r_end += 1
                            right_v = (
                                float(leg_prefix[r_end] - leg_prefix[edge_k + 1])
                                / max(float(t_act[r_end] - t_act[edge_k + 1]), 1e-6)
                                if r_end > edge_k + 1
                                else 0.0
                            )
                            right_acc = (
                                float(acc_prefix[r_end + 1] - acc_prefix[edge_k + 1])
                                / float(r_end - edge_k)
                            )
                            min_pair_acc = min(
                                float(acc_act[edge_k]), float(acc_act[edge_k + 1])
                            )
                            coarse_pair_jit = (
                                min_pair_acc >= 25.0
                                and float(raw_dt[edge_k]) <= 60.0
                                and d_ek <= max(150.0, 2.5 * min_pair_acc)
                            )
                            if cur_sub_len == 1:
                                if not coarse_pair_jit and (
                                    float(acc_act[edge_k])
                                    > max(15.0, float(acc_act[edge_k + 1]) * 1.5)
                                    or v_ek > max(2.5 * right_v, 5.0)
                                    or d_ek > 800.0
                                ):
                                    split_here = True
                            elif not coarse_pair_jit and (
                                v_ek > max(3.5 * right_v, 18.0)
                                or d_ek > 800.0
                                or (cur_sub_acc > 15.0 and right_acc <= 15.0)
                            ):
                                split_here = True

                        if not split_here:
                            right_split_dist = 0
                            for step_r in range(1, 17):
                                cand_edge = edge_k + step_r
                                if cand_edge >= g_end:
                                    if cand_edge == g_end and bool(vert_peeled_sup_out[g_end]):
                                        right_split_dist = step_r
                                    break
                                if bool(is_split[cand_edge]):
                                    right_split_dist = step_r
                                    break
                            if right_split_dist >= 1:
                                right_sub_dist = float(
                                    leg_prefix[edge_k + right_split_dist] - leg_prefix[edge_k + 1]
                                )
                                right_sub_acc = (
                                    float(
                                        acc_prefix[edge_k + right_split_dist + 1]
                                        - acc_prefix[edge_k + 1]
                                    )
                                    / float(right_split_dist)
                                )
                                right_sub_lim = (
                                    max(
                                        min_jump,
                                        max(1, right_split_dist - 1) * 2.5 * right_sub_acc,
                                    )
                                    if right_sub_acc > 15.0
                                    else min_jump
                                )
                                if right_split_dist <= 5 or (
                                    right_split_dist <= 16
                                    and (
                                        right_sub_dist <= right_sub_lim
                                        or right_sub_acc >= 25.0
                                    )
                                ):
                                    l_beg = edge_k
                                    l_lim = max(c_start, edge_k - 16)
                                    while (
                                        l_beg > l_lim
                                        and not bool(is_split[l_beg - 1])
                                        and float(raw_dt[l_beg - 1]) <= 300.0
                                        and float(v_legs[l_beg - 1]) <= super_kinematic_mps
                                    ):
                                        l_beg -= 1
                                    left_v = (
                                        float(leg_prefix[edge_k] - leg_prefix[l_beg])
                                        / max(float(t_act[edge_k] - t_act[l_beg]), 1e-6)
                                        if edge_k > l_beg
                                        else 0.0
                                    )
                                    left_acc = (
                                        float(acc_prefix[edge_k + 1] - acc_prefix[l_beg])
                                        / float(edge_k - l_beg + 1)
                                    )
                                    min_pair_acc_r = min(
                                        float(acc_act[edge_k]), float(acc_act[edge_k + 1])
                                    )
                                    coarse_pair_jit_r = (
                                        min_pair_acc_r >= 25.0
                                        and float(raw_dt[edge_k]) <= 60.0
                                        and d_ek <= max(150.0, 2.5 * min_pair_acc_r)
                                    )
                                    if right_split_dist == 1:
                                        if not coarse_pair_jit_r and (
                                            float(acc_act[edge_k + 1])
                                            > max(15.0, float(acc_act[edge_k]) * 1.5)
                                            or v_ek > max(2.5 * left_v, 5.0)
                                            or d_ek > 800.0
                                        ):
                                            split_here = True
                                    elif not coarse_pair_jit_r and (
                                        v_ek > max(3.5 * left_v, 18.0)
                                        or d_ek > 800.0
                                        or (right_sub_acc > 15.0 and left_acc <= 15.0)
                                    ):
                                        split_here = True

                if split_here:
                    comps.append((c_start, edge_k))
                    c_start = edge_k + 1
            comps.append((c_start, g_end))

            n_c = len(comps)
            c0_arr = np.fromiter((c[0] for c in comps), dtype=np.int32, count=n_c)
            c1_arr = np.fromiter((c[1] for c in comps), dtype=np.int32, count=n_c)
            c_len_arr = c1_arr - c0_arr + 1

            p0 = pts[c0_arr]
            p1 = pts[c1_arr]
            t0 = t_act[c0_arr]
            t1 = t_act[c1_arr]
            orig0 = active_idx[c0_arr]
            orig1 = active_idx[c1_arr]
            comp_acc_sum = acc_prefix[c1_arr + 1] - acc_prefix[c0_arr]
            comp_prec_sum = prec_prefix[c1_arr + 1] - prec_prefix[c0_arr]
            comp_obs_dur = t1 - t0
            seg_dist = leg_prefix[c1_arr] - leg_prefix[c0_arr]
            seg_dt = np.maximum(comp_obs_dur, 1e-6)
            seg_v_arr = np.where(c_len_arr >= 2, seg_dist / seg_dt, 0.0)
            for sc_v in range(n_c):
                if int(c_len_arr[sc_v]) >= 4:
                    med_v = float(np.median(v_legs[int(c0_arr[sc_v]):int(c1_arr[sc_v])]))
                    if med_v < float(seg_v_arr[sc_v]):
                        seg_v_arr[sc_v] = med_v

            comp_mean_acc = comp_acc_sum / np.maximum(c_len_arr, 1)
            (
                comp_tight5_arr,
                comp_stat_lock_arr,
                comp_coherent_walk,
                comp_is_jitter,
                comp_net_disp,
            ) = _classify_runs(pts, c0_arr, c1_arr, seg_dist, comp_obs_dur, comp_mean_acc)
            comp_directness = comp_net_disp / np.maximum(seg_dist, 1e-9)

            comp_peeled_sup_in = vert_peeled_sup_in[c0_arr]
            comp_peeled_sup_out = vert_peeled_sup_out[c1_arr]
            comp_peeled_adj_sup = comp_peeled_sup_in | comp_peeled_sup_out
            comp_sup_in = vert_any_sup_in[c0_arr]
            comp_sup_out = vert_any_sup_out[c1_arr]
            comp_any_adj_sup = comp_sup_in | comp_sup_out
            comp_outer_sup_in = (del_before[c0_arr] >= 15) & comp_sup_in
            comp_outer_sup_out = (del_after[c1_arr] >= 15) & comp_sup_out
            comp_med_sup_in = (del_before[c0_arr] >= 5) & comp_sup_in
            comp_med_sup_out = (del_after[c1_arr] >= 5) & comp_sup_out

            has_adj_super_arr = np.zeros(n_c, dtype=bool)
            for sc_i in range(n_c):
                if bool(comp_stat_lock_arr[sc_i]) or int(c_len_arr[sc_i]) <= 5:
                    k_s0 = int(c0_arr[sc_i])
                    k_s1 = int(c1_arr[sc_i])
                    if (
                        (k_s0 > g_start and bool(is_split[k_s0 - 1]))
                        or (k_s1 < g_end and bool(is_split[k_s1]))
                        or bool(comp_peeled_adj_sup[sc_i])
                    ):
                        has_adj_super_arr[sc_i] = True

            # Identify mid-group excursion caps and isolated long-dropout hairpins
            comp_mid_excursion = np.zeros(n_c, dtype=bool)
            for sc_i in range(1, n_c - 1):
                if bool(comp_stat_lock_arr[sc_i]):
                    d_prev = float(
                        math.hypot(
                            float(p0[sc_i, 0] - p1[sc_i - 1, 0]),
                            float(p0[sc_i, 1] - p1[sc_i - 1, 1]),
                        )
                    )
                    d_next = float(
                        math.hypot(
                            float(p0[sc_i + 1, 0] - p1[sc_i, 0]),
                            float(p0[sc_i + 1, 1] - p1[sc_i, 1]),
                        )
                    )
                    if d_prev > min_jump and d_next > min_jump and max(d_prev, d_next) > 800.0:
                        d_ac_c = float(
                            math.hypot(
                                float(p0[sc_i + 1, 0] - p1[sc_i - 1, 0]),
                                float(p0[sc_i + 1, 1] - p1[sc_i - 1, 1]),
                            )
                        )
                        det_c = d_ac_c / max(d_prev + d_next, 1e-9)
                        dt_prev_c = max(float(t0[sc_i] - t1[sc_i - 1]), 1e-6)
                        dt_next_c = max(float(t0[sc_i + 1] - t1[sc_i]), 1e-6)
                        long_comp_hairpin = (
                            int(c_len_arr[sc_i]) == 1
                            and int(c_len_arr[sc_i - 1]) >= 3
                            and int(c_len_arr[sc_i + 1]) >= 3
                            and min(d_prev, d_next) > 2500.0
                            and det_c < 0.15
                            and (d_prev / dt_prev_c) > max(4.0 * float(seg_v_arr[sc_i - 1]), 5.0)
                            and (d_next / dt_next_c) > max(4.0 * float(seg_v_arr[sc_i + 1]), 5.0)
                        )
                        if (
                            (bool(comp_any_adj_sup[sc_i]) or bool(has_adj_super_arr[sc_i]))
                            and det_c < 0.40
                        ) or long_comp_hairpin:
                            comp_mid_excursion[sc_i] = True

            def _eval_ordered_compat(
                u_idx: np.ndarray | int,
                w_idx: np.ndarray | int,
            ) -> np.ndarray:
                dt_uw = np.maximum(t0[w_idx] - t1[u_idx], 1e-6)
                d_uw = np.hypot(p0[w_idx, 0] - p1[u_idx, 0], p0[w_idx, 1] - p1[u_idx, 1])
                v_uw = d_uw / dt_uw
                orig_span_uw = orig0[w_idx] - orig1[u_idx]
                del_between_uw = orig_span_uw - (c0_arr[w_idx] - c1_arr[u_idx])
                span_sup_uw = orig_super_prefix[orig0[w_idx]] - orig_super_prefix[orig1[u_idx]]
                span_int_sup_uw = (
                    del_int_sup_prefix[orig0[w_idx]] - del_int_sup_prefix[orig1[u_idx]]
                )

                len_u = c_len_arr[u_idx]
                len_w = c_len_arr[w_idx]
                dist_u = seg_dist[u_idx]
                dist_w = seg_dist[w_idx]
                seg_v_u = seg_v_arr[u_idx]
                seg_v_w = seg_v_arr[w_idx]
                u_acc = comp_mean_acc[u_idx]
                w_acc = comp_mean_acc[w_idx]
                adj_sup_u = has_adj_super_arr[u_idx]
                adj_sup_w = has_adj_super_arr[w_idx]

                ok = (d_uw <= min_jump) | (v_uw <= MAX_PLAUSIBLE_TRANSIT_SPEED_MPS)
                big_jump = d_uw > min_jump

                u_tight5 = comp_tight5_arr[u_idx]
                w_tight5 = comp_tight5_arr[w_idx]
                u_lock = comp_stat_lock_arr[u_idx]
                w_lock = comp_stat_lock_arr[w_idx]
                w_stronger = (
                    (len_w > len_u)
                    | ((~w_lock) & u_lock)
                    | ((dist_w > min_jump) & (w_acc <= 20.0))
                )
                u_stronger = (
                    (len_u > len_w)
                    | ((~u_lock) & w_lock)
                    | ((dist_u > min_jump) & (u_acc <= 20.0))
                )

                u_sing_burst = (
                    u_lock
                    & (len_w >= 2)
                    & w_stronger
                    & (orig_span_uw >= 10)
                    & big_jump
                    & ((dt_uw > 60.0) | (d_uw > 800.0))
                )
                ok &= (~u_sing_burst) | (v_uw <= np.maximum(2.5 * seg_v_w, 3.0))
                w_sing_burst = (
                    w_lock
                    & (len_u >= 2)
                    & u_stronger
                    & (orig_span_uw >= 10)
                    & big_jump
                    & ((dt_uw > 60.0) | (d_uw > 800.0))
                )
                ok &= (~w_sing_burst) | (v_uw <= np.maximum(2.5 * seg_v_u, 3.0))

                inner_burst_uw = ((del_between_uw >= 2) & (span_int_sup_uw >= 1)) | (
                    (del_between_uw >= 15)
                    & ((span_sup_uw >= 1) | comp_sup_out[u_idx] | comp_sup_in[w_idx])
                )
                u_has_raw_burst = inner_burst_uw | vert_burst_in[c0_arr[u_idx]]
                w_has_raw_burst = inner_burst_uw | vert_burst_out[c1_arr[w_idx]]
                u_has_large_burst = (
                    ((orig_span_uw >= 15) & comp_sup_out[u_idx])
                    | comp_outer_sup_in[u_idx]
                )
                w_has_large_burst = (
                    ((orig_span_uw >= 15) & comp_sup_in[w_idx])
                    | comp_outer_sup_out[w_idx]
                )
                u_has_med_burst = (
                    ((orig_span_uw >= 6) & comp_sup_out[u_idx])
                    | comp_med_sup_in[u_idx]
                )
                w_has_med_burst = (
                    ((orig_span_uw >= 6) & comp_sup_in[w_idx])
                    | comp_med_sup_out[w_idx]
                )

                u_burst_jump = (
                    (d_uw > 800.0)
                    | (v_uw > np.maximum(2.5 * seg_v_w, 3.0))
                    | (u_acc > 15.0)
                )
                w_burst_jump = (
                    (d_uw > 800.0)
                    | (v_uw > np.maximum(2.5 * seg_v_u, 3.0))
                    | (w_acc > 15.0)
                )
                u_med_jump = (
                    ((d_uw > 800.0) & (v_uw > np.maximum(4.0 * seg_v_w, 35.0)))
                    | (v_uw > super_kinematic_mps)
                    | ((u_acc > 15.0) & u_burst_jump)
                )
                w_med_jump = (
                    ((d_uw > 800.0) & (v_uw > np.maximum(4.0 * seg_v_u, 35.0)))
                    | (v_uw > super_kinematic_mps)
                    | ((w_acc > 15.0) & w_burst_jump)
                )

                u_cap_sub15 = u_tight5 | (
                    u_lock & ((u_acc > 15.0) | (d_uw > 800.0) | (v_uw > 18.0))
                )
                w_cap_sub15 = w_tight5 | (
                    w_lock & ((w_acc > 15.0) | (d_uw > 800.0) | (v_uw > 18.0))
                )
                u_one_peeled = (
                    u_cap_sub15
                    & comp_peeled_adj_sup[u_idx]
                    & (len_w >= 3)
                    & w_stronger
                    & (
                        ((u_acc > 15.0) & u_burst_jump)
                        | (
                            (dt_uw <= 120.0)
                            & (d_uw > 800.0)
                            & (v_uw > np.maximum(2.5 * seg_v_w, 3.0))
                        )
                    )
                )
                w_one_peeled = (
                    w_cap_sub15
                    & comp_peeled_adj_sup[w_idx]
                    & (len_u >= 3)
                    & u_stronger
                    & (
                        ((w_acc > 15.0) & w_burst_jump)
                        | (
                            (dt_uw <= 120.0)
                            & (d_uw > 800.0)
                            & (v_uw > np.maximum(2.5 * seg_v_u, 3.0))
                        )
                    )
                )

                u_any_burst = u_has_large_burst | u_has_raw_burst | u_has_med_burst
                w_any_burst = w_has_large_burst | w_has_raw_burst | w_has_med_burst
                u_raw_burst = (
                    u_lock
                    & (
                        (u_has_large_burst & u_burst_jump)
                        | (u_cap_sub15 & u_has_raw_burst & u_burst_jump)
                        | (u_has_med_burst & u_med_jump)
                        | (
                            comp_any_adj_sup[u_idx]
                            & (u_acc > 15.0)
                            & (d_uw > 800.0)
                            & (v_uw > np.maximum(2.5 * seg_v_w, 3.0))
                        )
                        | u_one_peeled
                    )
                    & (((len_w >= 2) & w_stronger) | (~w_any_burst))
                    & big_jump
                )
                w_raw_burst = (
                    w_lock
                    & (
                        (w_has_large_burst & w_burst_jump)
                        | (w_cap_sub15 & w_has_raw_burst & w_burst_jump)
                        | (w_has_med_burst & w_med_jump)
                        | (
                            comp_any_adj_sup[w_idx]
                            & (w_acc > 15.0)
                            & (d_uw > 800.0)
                            & (v_uw > np.maximum(2.5 * seg_v_u, 3.0))
                        )
                        | w_one_peeled
                    )
                    & (((len_u >= 2) & u_stronger) | (~u_any_burst))
                    & big_jump
                )
                ok &= ~(u_raw_burst | w_raw_burst)

                ok &= ~(
                    (comp_mid_excursion[u_idx] | comp_mid_excursion[w_idx])
                    & big_jump
                    & (d_uw > 800.0)
                )

                tight5_pair = u_tight5 & w_tight5 & big_jump
                ok &= ~(tight5_pair & (orig_span_uw >= 5) & (v_uw > 3.0))
                lock_pair = u_lock & w_lock & big_jump
                ok &= ~(
                    lock_pair
                    & ((orig_span_uw >= 12) | (d_uw > 800.0) | (v_uw > 3.0))
                    & (
                        (
                            (orig_span_uw >= 12)
                            & (comp_any_adj_sup[u_idx] | comp_any_adj_sup[w_idx])
                        )
                        | (
                            u_has_raw_burst
                            & w_has_raw_burst
                            & (
                                (u_tight5 & w_tight5)
                                | (orig_span_uw >= 15)
                                | (d_uw > 800.0)
                                | (u_acc > 15.0)
                                | (w_acc > 15.0)
                            )
                        )
                    )
                )

                u_rail_station_ok = (
                    (~u_has_raw_burst)
                    & (~u_has_large_burst)
                    & (u_acc <= 15.0)
                    & (dt_uw > 120.0)
                    & (dt_uw <= max_spike_window_s)
                    & (v_uw <= 0.35 * dt_uw)
                )
                w_rail_station_ok = (
                    (~w_has_raw_burst)
                    & (~w_has_large_burst)
                    & (w_acc <= 15.0)
                    & (dt_uw > 120.0)
                    & (dt_uw <= max_spike_window_s)
                    & (v_uw <= 0.35 * dt_uw)
                )

                u_short_sup = (
                    (u_lock | (len_u <= 5))
                    & adj_sup_u
                    & big_jump
                    & (~u_rail_station_ok)
                )
                w_short_sup = (
                    (w_lock | (len_w <= 5))
                    & adj_sup_w
                    & big_jump
                    & (~w_rail_station_ok)
                )
                ok &= ~(u_short_sup & (len_w >= 5) & (v_uw > np.maximum(4.0 * seg_v_w, 35.0)))
                ok &= ~(w_short_sup & (len_u >= 5) & (v_uw > np.maximum(4.0 * seg_v_u, 35.0)))
                ok &= ~(
                    u_short_sup
                    & (len_w >= 3)
                    & (v_uw > np.maximum(4.0 * seg_v_w, super_kinematic_mps))
                )
                ok &= ~(
                    w_short_sup
                    & (len_u >= 3)
                    & (v_uw > np.maximum(4.0 * seg_v_u, super_kinematic_mps))
                )

                long_dt = dt_uw > max_spike_window_s
                ok &= ~(
                    (u_lock | (len_u <= 5))
                    & adj_sup_u
                    & big_jump
                    & long_dt
                    & (len_w >= 2)
                    & (v_uw > np.maximum(4.0 * seg_v_w, 25.0))
                )
                ok &= ~(
                    (w_lock | (len_w <= 5))
                    & adj_sup_w
                    & big_jump
                    & long_dt
                    & (len_u >= 2)
                    & (v_uw > np.maximum(4.0 * seg_v_u, 25.0))
                )

                return np.asarray(ok, dtype=bool)

            def _compat_mask_for(a_idx: int) -> np.ndarray:
                mask = np.zeros(n_c, dtype=bool)
                mask[a_idx] = True
                if a_idx > 0:
                    mask[:a_idx] = _eval_ordered_compat(np.arange(a_idx, dtype=np.int32), a_idx)
                if a_idx + 1 < n_c:
                    mask[a_idx + 1:] = _eval_ordered_compat(
                        a_idx,
                        np.arange(a_idx + 1, n_c, dtype=np.int32),
                    )
                return mask

            comp_has_inner_raw_burst = np.zeros(n_c, dtype=bool)
            for ci in range(n_c):
                if bool(vert_burst_in[int(c0_arr[ci])]) or bool(
                    vert_burst_out[int(c1_arr[ci])]
                ):
                    comp_has_inner_raw_burst[ci] = True
                elif (
                    ci + 1 < n_c
                    and int(orig0[ci + 1] - orig1[ci]) >= 15
                    and bool(comp_sup_out[ci])
                ) or (
                    ci > 0
                    and int(orig0[ci] - orig1[ci - 1]) >= 15
                    and bool(comp_sup_in[ci])
                ):
                    comp_has_inner_raw_burst[ci] = True

            comp_established_dwell = (
                ((c_len_arr >= 3) | ((c_len_arr >= 2) & (comp_mean_acc <= 20.0)))
                & (comp_obs_dur >= dwell_cap_s)
                & (comp_mean_acc <= 25.0)
                & (seg_v_arr <= 25.0)
                & (comp_coherent_walk | comp_is_jitter | (seg_dist <= min_jump * 1.5))
            )
            comp_established_arr = (~comp_stat_lock_arr) & (
                comp_coherent_walk
                | comp_established_dwell
                | (
                    (c_len_arr >= 6)
                    & (comp_directness >= 0.50)
                    & (comp_net_disp > np.maximum(min_jump, 3.0 * comp_mean_acc))
                )
            )

            comp_stats: list[tuple[np.ndarray, int, int, float, float, float, bool]] = []
            max_compat_fixes = 0
            any_corroborated_est = False
            for c_idx in range(n_c):
                cmask = _compat_mask_for(c_idx)
                c_fixes = int(np.sum(c_len_arr[cmask]))
                if c_fixes > max_compat_fixes:
                    max_compat_fixes = c_fixes
                c_count = int(np.sum(cmask))
                c_mean_acc = float(np.sum(comp_acc_sum[cmask])) / float(max(1, c_fixes))
                c_obs_dur = float(np.sum(comp_obs_dur[cmask]))
                compat_indices = np.where(cmask)[0]
                c_span = float(t1[compat_indices[-1]] - t0[compat_indices[0]])
                chain_est = bool(np.any(comp_established_arr[cmask]))
                if not chain_est and c_count >= 2 and c_fixes >= 3 and c_mean_acc <= 25.0:
                    c_net_disp = float(
                        np.hypot(
                            p1[compat_indices[-1], 0] - p0[compat_indices[0], 0],
                            p1[compat_indices[-1], 1] - p0[compat_indices[0], 1],
                        )
                    )
                    c_inter_d = (
                        float(
                            np.sum(
                                np.hypot(
                                    p0[compat_indices[1:], 0] - p1[compat_indices[:-1], 0],
                                    p0[compat_indices[1:], 1] - p1[compat_indices[:-1], 1],
                                )
                            )
                        )
                        + float(np.sum(seg_dist[compat_indices]))
                    )
                    if (
                        c_net_disp > max(25.0, 2.0 * c_mean_acc)
                        and (c_net_disp / max(c_inter_d, 1e-9)) >= 0.50
                    ) or (c_obs_dur >= dwell_cap_s):
                        chain_est = True
                if chain_est:
                    any_corroborated_est = True
                comp_stats.append(
                    (cmask, c_fixes, c_count, c_mean_acc, c_obs_dur, c_span, chain_est)
                )

            any_established_comp = bool(np.any(comp_established_arr)) or any_corroborated_est
            any_accurate_gnss_comp = bool(
                np.any((c_len_arr >= 2) & (comp_mean_acc <= 15.0))
            )
            sustained_gnss_mask = (comp_mean_acc <= 12.0) & (
                ((c_len_arr >= 3) & (comp_obs_dur >= 10.0)) | (c_len_arr >= 4)
            )
            has_sustained_gnss = bool(np.any(sustained_gnss_mask))
            min_gnss_acc = (
                float(np.min(comp_mean_acc[sustained_gnss_mask]))
                if has_sustained_gnss
                else math.inf
            )
            max_gnss_prec = (
                float(np.max(comp_prec_sum[sustained_gnss_mask]))
                if has_sustained_gnss
                else 0.0
            )

            ranks: list[tuple[int, float, float, float, int, int]] = []
            for c_idx in range(n_c):
                cmask, c_fixes, c_count, c_mean_acc, c_obs_dur, c_span, chain_est = (
                    comp_stats[c_idx]
                )
                compat_indices = np.where(cmask)[0]

                is_coarse_coalition_lock = False
                if (
                    any_accurate_gnss_comp
                    and c_fixes <= 16
                    and c_obs_dur < dwell_cap_s
                    and c_mean_acc >= 25.0
                    and not chain_est
                    and (
                        bool(np.any(comp_any_adj_sup[cmask]))
                        or bool(np.any(has_adj_super_arr[cmask]))
                    )
                ):
                    coal_pts = np.vstack(
                        [pts[int(c0_arr[ci_k]):int(c1_arr[ci_k]) + 1] for ci_k in compat_indices]
                    )
                    coal_diag = float(
                        math.hypot(
                            float(np.max(coal_pts[:, 0]) - np.min(coal_pts[:, 0])),
                            float(np.max(coal_pts[:, 1]) - np.min(coal_pts[:, 1])),
                        )
                    )
                    c_prec_sum = float(np.sum(comp_prec_sum[cmask]))
                    if coal_diag <= max(200.0, 5.0 * c_mean_acc) or (
                        has_sustained_gnss
                        and c_mean_acc >= max(25.0, 3.0 * min_gnss_acc)
                        and c_prec_sum < 0.5 * max_gnss_prec
                    ):
                        is_coarse_coalition_lock = True

                is_coarse_inferior_lock = (
                    has_sustained_gnss
                    and float(comp_mean_acc[c_idx]) >= max(25.0, 3.0 * min_gnss_acc)
                    and float(comp_prec_sum[c_idx]) < 0.5 * max_gnss_prec
                )
                is_iso_burst_cap = is_coarse_coalition_lock or (
                    c_count == 1
                    and not chain_est
                    and bool(comp_stat_lock_arr[c_idx])
                    and (
                        bool(comp_outer_sup_in[c_idx])
                        or bool(comp_outer_sup_out[c_idx])
                        or bool(comp_has_inner_raw_burst[c_idx])
                        or bool(comp_mid_excursion[c_idx])
                        or (
                            (any_established_comp or is_coarse_inferior_lock)
                            and (
                                bool(comp_any_adj_sup[c_idx])
                                or bool(has_adj_super_arr[c_idx])
                            )
                        )
                    )
                )
                eff_fixes = 1 if is_iso_burst_cap else c_fixes
                ranks.append(
                    (
                        eff_fixes,
                        -round(c_mean_acc, 3),
                        round(c_obs_dur, 3),
                        round(c_span, 3),
                        c_count,
                        int(c_len_arr[c_idx]),
                    )
                )

            total_group_fixes = int(np.sum(c_len_arr))
            orig_group_deleted = (
                (int(orig1[-1]) - int(orig0[0]) + 1) - total_group_fixes
                + int(del_before[int(c0_arr[0])])
                + int(del_after[int(c1_arr[-1])])
            )
            group_sess_sup = int(sess_raw_sup_count[int(orig_session_step[int(orig0[0])])])
            all_isolated_tight_caps = (
                n_c >= 2
                and orig_group_deleted >= 12
                and group_sess_sup >= 12
                and all(
                    ranks[ci][4] == 1
                    and bool(comp_stat_lock_arr[ci])
                    for ci in range(n_c)
                )
                and any(
                    bool(comp_any_adj_sup[ci]) or bool(has_adj_super_arr[ci])
                    for ci in range(n_c)
                )
            )
            if max_compat_fixes <= 1 or all_isolated_tight_caps:
                for k_loc in range(g_start, g_end + 1):
                    v_ref = float(v_legs[k_loc] if k_loc < g_end else v_legs[k_loc - 1])
                    sup_flagged[k_loc] = (
                        f"multipath_outlier:supersonic_burst(iter={sup_iter},v={v_ref:.1f}mps)"
                    )
                continue

            # Batch-peel unambiguous isolated singletons (compat_fixes == 1) in O(N)
            peeled_unambiguous_singletons = False
            for c_idx in range(n_c):
                if int(c_len_arr[c_idx]) == 1 and ranks[c_idx][0] == 1:
                    k_loc = int(c0_arr[c_idx])
                    if k_loc == g_start:
                        sup_flagged[k_loc] = (
                            f"multipath_outlier:supersonic_boundary(iter={sup_iter},"
                            f"v={float(v_legs[g_start]):.1f}mps,d={float(d_legs[g_start]):.1f}m)"
                        )
                    elif k_loc == g_end:
                        sup_flagged[k_loc] = (
                            f"multipath_outlier:supersonic_boundary(iter={sup_iter},"
                            f"v={float(v_legs[g_end - 1]):.1f}mps,d={float(d_legs[g_end - 1]):.1f}m)"
                        )
                    else:
                        v_max_loc = max(float(v_legs[k_loc - 1]), float(v_legs[k_loc]))
                        sup_flagged[k_loc] = (
                            f"multipath_outlier:supersonic_spike(iter={sup_iter},v_max={v_max_loc:.1f}mps)"
                        )
                    peeled_unambiguous_singletons = True

            if peeled_unambiguous_singletons:
                continue

            worst_idx = min(range(n_c), key=lambda idx: ranks[idx])
            c0, c1 = comps[worst_idx]
            v_jump = float(
                v_legs[c1] if c1 < g_end and bool(is_split[c1]) else v_legs[max(g_start, c0 - 1)]
            )
            for k_loc in range(c0, c1 + 1):
                sup_flagged[k_loc] = (
                    f"multipath_outlier:supersonic_jump(iter={sup_iter},v={v_jump:.1f}mps)"
                )

        if not sup_flagged:
            break

        for e_k in range(m_act - 1):
            if bool(is_super[e_k]) or (
                bool(is_split[e_k])
                and (
                    bool(vert_any_sup_out[e_k])
                    or bool(vert_any_sup_in[e_k + 1])
                )
            ):
                l_f = e_k in sup_flagged
                r_f = (e_k + 1) in sup_flagged
                if l_f and not r_f:
                    peeled_sup_left[int(active_idx[e_k + 1])] = True
                elif r_f and not l_f:
                    peeled_sup_right[int(active_idx[e_k])] = True

        for loc_idx, reason_str in sup_flagged.items():
            orig_i = int(active_idx[loc_idx])
            keep[orig_i] = False
            reasons[orig_i] = reason_str

    clean_positions: list[PositionRecord] = []
    flagged_outliers: list[PositionRecord] = []
    for i, rec in enumerate(positions):
        if keep[i]:
            clean_positions.append(_clone_position(rec, False, ""))
        else:
            flagged_outliers.append(_clone_position(rec, True, reasons[i]))

    return clean_positions, flagged_outliers, keep


def detect_stay_points(
    clean_positions: Sequence[PositionRecord],
    clean_en: np.ndarray,
    projector: MetricProjector,
    options: EngineOptions,
) -> tuple[np.ndarray, dict[int, DwellCluster]]:
    """Detect stationary stay-point hubs via sliding window + Huber IRLS M-estimator."""
    m_pos = len(clean_positions)
    cluster_ids = np.zeros(m_pos, dtype=int)
    clusters: dict[int, DwellCluster] = {}
    if m_pos < 2:
        return cluster_ids, clusters

    pts = np.asarray(clean_en, dtype=np.float64)
    ts = np.fromiter((float(p.timestamp) for p in clean_positions), dtype=np.float64, count=m_pos)
    sigmas = np.maximum(
        np.fromiter((float(p.accuracy_m) for p in clean_positions), dtype=np.float64, count=m_pos),
        1.0,
    )

    r_dwell = max(0.5, float(options.dwell_radius_m))
    t_dwell_min = max(0.0, float(options.dwell_min_seconds))
    max_dwell_gap = max(1.0, float(options.max_dwell_gap_seconds))

    idx = 0
    cid = 0
    while idx < m_pos:
        end = idx
        while end + 1 < m_pos:
            if ts[end + 1] - ts[end] > max_dwell_gap:
                break
            sub_pts = pts[idx:end + 2]
            sub_w = 1.0 / (sigmas[idx:end + 2] ** 2)
            w_mean = np.sum(sub_pts * sub_w[:, None], axis=0) / np.sum(sub_w)
            radii = np.hypot(sub_pts[:, 0] - w_mean[0], sub_pts[:, 1] - w_mean[1])
            if float(np.max(radii)) <= r_dwell:
                end += 1
            else:
                break

        duration_s = float(ts[end] - ts[idx])
        if end > idx and duration_s >= t_dwell_min:
            cid += 1
            sub_pts = pts[idx:end + 1]
            w0 = 1.0 / (sigmas[idx:end + 1] ** 2)
            center = np.sum(sub_pts * w0[:, None], axis=0) / np.sum(w0)

            if len(sub_pts) >= 3:
                for _ in range(10):
                    residuals = np.hypot(sub_pts[:, 0] - center[0], sub_pts[:, 1] - center[1])
                    scale = max(2.0, 1.4826 * float(np.median(residuals)))
                    delta = 1.345 * scale
                    psi = np.where(residuals <= delta, 1.0, delta / np.maximum(residuals, 1e-9))
                    w_eff = w0 * psi
                    new_center = np.sum(sub_pts * w_eff[:, None], axis=0) / np.sum(w_eff)
                    if float(np.hypot(*(new_center - center))) < 1e-4:
                        center = new_center
                        break
                    center = new_center

            residuals = np.hypot(sub_pts[:, 0] - center[0], sub_pts[:, 1] - center[1])
            med_e = float(np.median(residuals))
            mad_e = float(np.median(np.abs(residuals - med_e)))
            med_sig = float(np.median(sigmas[idx:end + 1]))
            sigma_dwell = max(
                med_e / 1.17741,
                1.4826 * mad_e,
                med_sig / math.sqrt(min(len(sub_pts), 16)),
                2.5,
            )
            c_lat, c_lon = projector.to_wgs84(float(center[0]), float(center[1]))
            cluster_ids[idx:end + 1] = cid
            clusters[cid] = DwellCluster(
                cluster_id=cid,
                start_idx=idx,
                end_idx=end,
                center_e=float(center[0]),
                center_n=float(center[1]),
                latitude=c_lat,
                longitude=c_lon,
                sigma_dwell_m=round(float(sigma_dwell), 4),
                duration_s=duration_s,
                n_fixes=int(end - idx + 1),
            )
            idx = end + 1
        else:
            idx += 1

    return cluster_ids, clusters


def is_dwell_interval(
    d_m: float,
    dt_s: float,
    same_cluster: bool,
    options: EngineOptions,
) -> bool:
    """Return True if interval (d_m, dt_s) represents a regular or extended stationary stay."""
    r_dwell = float(options.dwell_radius_m)
    t_dwell_min = float(options.dwell_min_seconds)
    max_dwell_gap = float(options.max_dwell_gap_seconds)
    if (same_cluster or (d_m <= r_dwell and dt_s >= t_dwell_min)) and dt_s <= max_dwell_gap:
        return True
    ext_max_s = float(getattr(options, "extended_dwell_max_gap_seconds", 0.0) or 0.0)
    ext_rad_m = float(getattr(options, "extended_dwell_radius_m", 85.0) or 85.0)
    if ext_max_s > 0.0 and dt_s >= t_dwell_min and dt_s <= ext_max_s and d_m <= max(r_dwell, ext_rad_m):
        return True
    return False


def is_transit_interval(
    d_m: float,
    dt_s: float,
    options: EngineOptions,
) -> tuple[bool, str]:
    """Return (is_valid_transit, movement_mode) for active movement intervals."""
    max_interp_gap = float(options.max_interpolation_gap_seconds)
    if dt_s <= 0.0 or dt_s > max_interp_gap:
        return False, "unknown"
    t_mode = classify_transit_speed(d_m / max(dt_s, 1e-6))
    if t_mode == "unknown":
        return False, "unknown"
    if dt_s > 2400.0 and d_m > 3500.0:
        return False, "unknown"
    return True, t_mode


def segment_sessions(
    clean_en: np.ndarray,
    clean_ts: np.ndarray,
    cluster_ids: np.ndarray,
    options: EngineOptions,
) -> np.ndarray:
    """Assign contiguous trajectory session IDs (>= 1) without UTC-midnight splitting."""
    m_pos = len(clean_ts)
    if m_pos == 0:
        return np.zeros(0, dtype=int)

    session_ids = np.ones(m_pos, dtype=int)
    cur_session = 1

    for k in range(m_pos - 1):
        dt_k = float(clean_ts[k + 1] - clean_ts[k])
        d_k = float(np.hypot(*(clean_en[k + 1] - clean_en[k])))
        same_cluster = bool(cluster_ids[k] > 0 and cluster_ids[k] == cluster_ids[k + 1])
        is_dwell_bridge = is_dwell_interval(d_k, dt_k, same_cluster, options)
        is_transit_bridge, _ = is_transit_interval(d_k, dt_k, options)
        if not (is_dwell_bridge or is_transit_bridge):
            cur_session += 1
        session_ids[k + 1] = cur_session

    return session_ids


def compute_local_anchor_modes(
    clean_positions: Sequence[PositionRecord],
    clean_en: np.ndarray,
    clean_ts: np.ndarray,
    cluster_ids: np.ndarray,
    session_ids: np.ndarray,
    options: EngineOptions,
) -> list[str]:
    """Infer local movement mode at each clean GNSS anchor for exact_match / boundary_hold."""
    m_pos = len(clean_positions)
    modes: list[str] = []
    for k in range(m_pos):
        if cluster_ids[k] > 0:
            modes.append("stationary")
            continue

        cand_speeds: list[float] = []
        if k + 1 < m_pos and session_ids[k + 1] == session_ids[k]:
            dt_next = max(float(clean_ts[k + 1] - clean_ts[k]), 1e-6)
            d_next = float(np.hypot(*(clean_en[k + 1] - clean_en[k])))
            if d_next <= options.dwell_radius_m and dt_next >= options.dwell_min_seconds:
                modes.append("stationary")
                continue
            cand_speeds.append(d_next / dt_next)
        if k - 1 >= 0 and session_ids[k - 1] == session_ids[k]:
            dt_prev = max(float(clean_ts[k] - clean_ts[k - 1]), 1e-6)
            d_prev = float(np.hypot(*(clean_en[k] - clean_en[k - 1])))
            if d_prev <= options.dwell_radius_m and dt_prev >= options.dwell_min_seconds:
                modes.append("stationary")
                continue
            cand_speeds.append(d_prev / dt_prev)

        if cand_speeds:
            mean_spd = sum(cand_speeds) / len(cand_speeds)
            mode = classify_transit_speed(mean_spd)
            modes.append(mode if mode != "unknown" else "walking")
        elif clean_positions[k].speed_mps is not None:
            spd_attr = float(clean_positions[k].speed_mps)  # type: ignore[arg-type]
            if spd_attr < 0.35:
                modes.append("stationary")
            else:
                mode = classify_transit_speed(spd_attr)
                modes.append(mode if mode != "unknown" else "walking")
        else:
            modes.append("stationary")
    return modes


def classify_measure_record(
    timestamp: float,
    clean_en: np.ndarray,
    clean_ts: np.ndarray,
    cluster_ids: np.ndarray,
    session_ids: np.ndarray,
    local_anchor_modes: Sequence[str],
    options: EngineOptions,
) -> MeasureClassification:
    """Classify a measurement timestamp into one of the 5 Space-Time Prism regimes."""
    m_pos = len(clean_ts)
    if m_pos == 0:
        return MeasureClassification(
            regime="unresolved_gap",
            movement_mode="unknown",
            prev_anchor_idx=None,
            next_anchor_idx=None,
            nearest_anchor_idx=None,
            gap_seconds=None,
            anchor_distance_m=None,
            session_id=1,
            dwell_cluster_id=None,
        )

    t = float(timestamp)
    ins_idx = int(np.searchsorted(clean_ts, t, side="left"))
    prev_k = (ins_idx - 1) if ins_idx > 0 else None
    next_k = ins_idx if ins_idx < m_pos else None

    # Check if next_k + 1 is strictly closer when t == clean_ts[next_k]
    dt_prev = (t - float(clean_ts[prev_k])) if prev_k is not None else math.inf
    dt_next = (float(clean_ts[next_k]) - t) if next_k is not None else math.inf
    if dt_prev <= dt_next:
        nearest_k = prev_k
        min_dt = dt_prev
    else:
        nearest_k = next_k
        min_dt = dt_next

    # Priority 1: exact_match
    if nearest_k is not None and min_dt <= float(options.exact_match_seconds):
        cid = int(cluster_ids[nearest_k]) if cluster_ids[nearest_k] > 0 else None
        mode = "stationary" if cid is not None else local_anchor_modes[nearest_k]
        return MeasureClassification(
            regime="exact_match",
            movement_mode=mode,
            prev_anchor_idx=prev_k,
            next_anchor_idx=next_k,
            nearest_anchor_idx=nearest_k,
            gap_seconds=round(float(min_dt), 4),
            anchor_distance_m=0.0,
            session_id=int(session_ids[nearest_k]),
            dwell_cluster_id=cid,
        )

    gap: Optional[float] = None
    d_ab: Optional[float] = None
    if prev_k is not None and next_k is not None:
        gap = float(clean_ts[next_k] - clean_ts[prev_k])
        d_ab = float(np.hypot(*(clean_en[next_k] - clean_en[prev_k])))

        # Priority 2: dwell_hold (including extended same-location stationary holds)
        same_cl = bool(cluster_ids[prev_k] > 0 and cluster_ids[prev_k] == cluster_ids[next_k])
        if is_dwell_interval(d_ab, gap, same_cl, options):
            eff_cid: Optional[int] = None
            if same_cl:
                eff_cid = int(cluster_ids[prev_k])
            elif int(cluster_ids[prev_k]) > 0:
                eff_cid = int(cluster_ids[prev_k])
            elif int(cluster_ids[next_k]) > 0:
                eff_cid = int(cluster_ids[next_k])
            return MeasureClassification(
                regime="dwell_hold",
                movement_mode="stationary",
                prev_anchor_idx=prev_k,
                next_anchor_idx=next_k,
                nearest_anchor_idx=nearest_k,
                gap_seconds=round(gap, 4),
                anchor_distance_m=round(d_ab, 3),
                session_id=int(session_ids[prev_k]),
                dwell_cluster_id=eff_cid,
            )

        # Priority 3: transit_interpolated
        ok_tr, t_mode = is_transit_interval(d_ab, gap, options)
        if ok_tr:
            return MeasureClassification(
                regime="transit_interpolated",
                movement_mode=t_mode,
                prev_anchor_idx=prev_k,
                next_anchor_idx=next_k,
                nearest_anchor_idx=nearest_k,
                gap_seconds=round(gap, 4),
                anchor_distance_m=round(d_ab, 3),
                session_id=int(session_ids[prev_k]),
                dwell_cluster_id=None,
            )

    # Priority 4: boundary_hold
    if nearest_k is not None and min_dt <= float(options.boundary_hold_seconds):
        cid = int(cluster_ids[nearest_k]) if cluster_ids[nearest_k] > 0 else None
        mode = "stationary" if cid is not None else local_anchor_modes[nearest_k]
        return MeasureClassification(
            regime="boundary_hold",
            movement_mode=mode,
            prev_anchor_idx=prev_k,
            next_anchor_idx=next_k,
            nearest_anchor_idx=nearest_k,
            gap_seconds=round(float(min_dt), 4),
            anchor_distance_m=round(float(d_ab), 3) if d_ab is not None else 0.0,
            session_id=int(session_ids[nearest_k]),
            dwell_cluster_id=cid,
        )

    # Priority 5: unresolved_gap
    fallback_sess = int(session_ids[prev_k]) if prev_k is not None else int(session_ids[0])
    out_gap = gap if gap is not None else (float(min_dt) if math.isfinite(min_dt) else None)
    return MeasureClassification(
        regime="unresolved_gap",
        movement_mode="unknown",
        prev_anchor_idx=prev_k,
        next_anchor_idx=next_k,
        nearest_anchor_idx=nearest_k,
        gap_seconds=round(out_gap, 4) if out_gap is not None else None,
        anchor_distance_m=round(d_ab, 3) if d_ab is not None else None,
        session_id=fallback_sess,
        dwell_cluster_id=None,
    )
