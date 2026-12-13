# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-numpy free-space kinematic reconstructors and conformal Brownian-Bridge uncertainty."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional, Sequence

import numpy as np

from .geodesy import CHI2_2D_95_SCALE, MetricProjector, safe_azimuth_deg
from .models import LonLat

RAYLEIGH_Q95_UNIT = math.sqrt(math.log(20.0))  # 1.7308183826022852

# mode -> (v_max_mps, D_along_m2ps, D_cross_m2ps, sigma_v_along_mps, sigma_v_cross_mps, kappa_along, kappa_cross)
MODE_UNCERTAINTY_PARAMS: dict[str, tuple[float, float, float, float, float, float, float]] = {
    "stationary": (1.5, 0.05, 0.05, 0.08, 0.08, 0.00, 0.00),
    "walking": (3.2, 0.80, 0.55, 0.55, 0.40, 0.12, 0.10),
    "cycling": (10.5, 2.80, 2.00, 1.60, 1.10, 0.14, 0.12),
    "driving": (38.0, 9.50, 6.00, 4.20, 2.80, 0.16, 0.12),
    "rapid_transit": (55.0, 16.0, 8.00, 6.50, 3.00, 0.15, 0.08),
    "unknown": (38.0, 9.50, 6.50, 4.50, 3.20, 0.18, 0.15),
}


@dataclass(frozen=True)
class FreeSpaceSample:
    """Evaluated kinematic state at an intermediate timestamp along a free-space curve."""

    latitude: float
    longitude: float
    east_m: float
    north_m: float
    ve_mps: float
    vn_mps: float
    speed_mps: float
    azimuth_deg: float
    location_method: str


def run_kalman_rts_smoother(
    en_coords: np.ndarray,
    timestamps: np.ndarray,
    sigmas: np.ndarray,
    smooth_corridor: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Pure-numpy 4-state White-Noise-Acceleration Joseph-form Kalman-RTS smoother.

    Returns (smoothed_pos [K, 2], smoothed_vel [K, 2], smoothed_pos_cov [K, 2, 2]).
    """
    pts = np.asarray(en_coords, dtype=np.float64)
    ts = np.asarray(timestamps, dtype=np.float64)
    sigs = np.maximum(np.asarray(sigmas, dtype=np.float64), 1.0)
    n_knots = len(pts)

    if n_knots == 0:
        return (
            np.zeros((0, 2), dtype=np.float64),
            np.zeros((0, 2), dtype=np.float64),
            np.zeros((0, 2, 2), dtype=np.float64),
        )
    if n_knots == 1:
        cov1 = np.zeros((1, 2, 2), dtype=np.float64)
        cov1[0, 0, 0] = sigs[0] ** 2
        cov1[0, 1, 1] = sigs[0] ** 2
        return pts.copy(), np.zeros((1, 2), dtype=np.float64), cov1

    dt = np.maximum(np.diff(ts), 1e-6)
    chords = (pts[1:] - pts[:-1]) / dt[:, None]
    speeds = np.hypot(chords[:, 0], chords[:, 1])

    q_a = np.where(
        speeds <= 2.2,
        0.25,
        np.where(speeds <= 8.0, 0.90, np.where(speeds <= 18.0, 2.50, 1.20)),
    )
    if n_knots >= 3 and not smooth_corridor:
        dv = np.hypot(chords[1:, 0] - chords[:-1, 0], chords[1:, 1] - chords[:-1, 1])
        mean_dt = np.maximum(0.5 * (dt[:-1] + dt[1:]), 1.0)
        q_man = (dv ** 2) / mean_dt
        q_a[:-1] = np.maximum(q_a[:-1], 0.5 * q_man)
        q_a[1:] = np.maximum(q_a[1:], q_man)

    x_filt = np.zeros((n_knots, 4), dtype=np.float64)
    p_filt = np.zeros((n_knots, 4, 4), dtype=np.float64)
    x_pred = np.zeros((n_knots, 4), dtype=np.float64)
    p_pred = np.zeros((n_knots, 4, 4), dtype=np.float64)

    x_filt[0] = np.array([pts[0, 0], pts[0, 1], chords[0, 0], chords[0, 1]], dtype=np.float64)
    p_filt[0] = np.diag([sigs[0] ** 2, sigs[0] ** 2, 25.0, 25.0])

    eye4 = np.eye(4, dtype=np.float64)
    h_mat = np.array([[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]], dtype=np.float64)

    for k in range(n_knots - 1):
        h = float(dt[k])
        q = float(q_a[k])
        f_mat = np.array(
            [
                [1.0, 0.0, h, 0.0],
                [0.0, 1.0, 0.0, h],
                [0.0, 0.0, 1.0, 0.0],
                [0.0, 0.0, 0.0, 1.0],
            ],
            dtype=np.float64,
        )
        h2 = h * h
        h3 = h2 * h
        q_mat = q * np.array(
            [
                [h3 / 3.0, 0.0, 0.5 * h2, 0.0],
                [0.0, h3 / 3.0, 0.0, 0.5 * h2],
                [0.5 * h2, 0.0, h, 0.0],
                [0.0, 0.5 * h2, 0.0, h],
            ],
            dtype=np.float64,
        ) + 1e-6 * eye4

        xp = f_mat @ x_filt[k]
        pp = f_mat @ p_filt[k] @ f_mat.T + q_mat
        x_pred[k + 1] = xp
        p_pred[k + 1] = pp

        r_var = float(sigs[k + 1] ** 2)
        s00 = pp[0, 0] + r_var
        s01 = pp[0, 1]
        s10 = pp[1, 0]
        s11 = pp[1, 1] + r_var
        det_s = s00 * s11 - s01 * s10
        if abs(det_s) <= 1e-18:
            s_inv = np.diag([1.0 / max(s00, 1e-9), 1.0 / max(s11, 1e-9)])
        else:
            inv_det = 1.0 / det_s
            s_inv = np.array([[s11 * inv_det, -s01 * inv_det], [-s10 * inv_det, s00 * inv_det]], dtype=np.float64)

        k_gain = pp[:, :2] @ s_inv
        innov = pts[k + 1] - xp[:2]
        x_filt[k + 1] = xp + k_gain @ innov

        i_kh = eye4 - k_gain @ h_mat
        r_mat = np.array([[r_var, 0.0], [0.0, r_var]], dtype=np.float64)
        p_upd = i_kh @ pp @ i_kh.T + k_gain @ r_mat @ k_gain.T
        p_filt[k + 1] = 0.5 * (p_upd + p_upd.T)

    x_smooth = x_filt.copy()
    p_smooth = p_filt.copy()

    for k in range(n_knots - 2, -1, -1):
        h = float(dt[k])
        f_mat = np.array(
            [
                [1.0, 0.0, h, 0.0],
                [0.0, 1.0, 0.0, h],
                [0.0, 0.0, 1.0, 0.0],
                [0.0, 0.0, 0.0, 1.0],
            ],
            dtype=np.float64,
        )
        rhs = f_mat @ p_filt[k].T
        try:
            c_mat_t = np.linalg.solve(p_pred[k + 1], rhs)
        except np.linalg.LinAlgError:
            c_mat_t, _, _, _ = np.linalg.lstsq(p_pred[k + 1], rhs, rcond=None)
        c_mat = c_mat_t.T

        x_smooth[k] = x_filt[k] + c_mat @ (x_smooth[k + 1] - x_pred[k + 1])
        p_next = p_filt[k] + c_mat @ (p_smooth[k + 1] - p_pred[k + 1]) @ c_mat.T
        p_smooth[k] = 0.5 * (p_next + p_next.T)

    return x_smooth[:, :2].copy(), x_smooth[:, 2:4].copy(), p_smooth[:, :2, :2].copy()


def _clamp_fritsch_carlson_pair(
    s_vec: np.ndarray,
    m_plus: np.ndarray,
    m_minus: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Enforce Fritsch-Carlson monotonicity disk (a^2 + b^2 <= 9) per axis."""
    out_plus = np.zeros(2, dtype=np.float64)
    out_minus = np.zeros(2, dtype=np.float64)
    for axis in (0, 1):
        sc = float(s_vec[axis])
        if abs(sc) < 1e-9:
            out_plus[axis] = 0.0
            out_minus[axis] = 0.0
            continue
        a_val = max(0.0, float(m_plus[axis]) / sc)
        b_val = max(0.0, float(m_minus[axis]) / sc)
        tau = a_val * a_val + b_val * b_val
        if tau > 9.0:
            scale = 3.0 / math.sqrt(tau)
            a_val *= scale
            b_val *= scale
        out_plus[axis] = a_val * sc
        out_minus[axis] = b_val * sc
    return out_plus, out_minus


class HermiteSessionCurve:
    """Continuous-time piecewise Cubic Hermite trajectory curve for one contiguous session."""

    def __init__(
        self,
        en_coords: np.ndarray,
        timestamps: np.ndarray,
        sigmas: np.ndarray,
        cluster_ids: np.ndarray,
        projector: Optional[MetricProjector],
        method: str = "auto_hybrid",
    ) -> None:
        self.raw_en = np.asarray(en_coords, dtype=np.float64)
        self.timestamps = np.asarray(timestamps, dtype=np.float64)
        self.sigmas = np.maximum(np.asarray(sigmas, dtype=np.float64), 1.0)
        self.cluster_ids = np.asarray(cluster_ids, dtype=int)
        self.projector = projector
        self.method = method.strip().lower()
        self.n_knots = len(self.raw_en)

        self.knot_en = self.raw_en.copy()
        self.m_plus = np.zeros((max(0, self.n_knots - 1), 2), dtype=np.float64)
        self.m_minus = np.zeros((max(0, self.n_knots - 1), 2), dtype=np.float64)
        self.chords = np.zeros((max(0, self.n_knots - 1), 2), dtype=np.float64)
        self.dt = np.ones(max(0, self.n_knots - 1), dtype=np.float64)
        self.interval_methods: list[str] = []

        if self.n_knots >= 2:
            self._build_coefficients()

    def _build_coefficients(self) -> None:
        k_cnt = self.n_knots
        raw_dt = np.maximum(np.diff(self.timestamps), 1e-6)

        if self.method == "kalman_rts":
            sm_pos, sm_vel, _ = run_kalman_rts_smoother(self.raw_en, self.timestamps, self.sigmas)
            self.knot_en = sm_pos
            self.dt = raw_dt
            self.chords = (self.knot_en[1:] - self.knot_en[:-1]) / self.dt[:, None]
            for k in range(k_cnt - 1):
                gamma_k = 1.0 / (1.0 + (float(self.dt[k]) / 60.0) ** 2)
                s_k = self.chords[k]
                mp = (1.0 - gamma_k) * s_k + gamma_k * sm_vel[k]
                mm = (1.0 - gamma_k) * s_k + gamma_k * sm_vel[k + 1]
                mp, mm = _clamp_fritsch_carlson_pair(s_k, mp, mm)
                self.m_plus[k] = mp
                self.m_minus[k] = mm
                self.interval_methods.append("kalman_rts")
            return

        if self.method == "linear_baseline":
            self.dt = raw_dt
            self.chords = (self.knot_en[1:] - self.knot_en[:-1]) / self.dt[:, None]
            self.m_plus[:] = self.chords
            self.m_minus[:] = self.chords
            self.interval_methods = ["linear_baseline"] * (k_cnt - 1)
            return

        # Pre-denoise dense non-dwell bursts (dt <= 15s) in auto_hybrid mode via RTS blend
        if self.method == "auto_hybrid" and k_cnt >= 3:
            dense_interior = np.zeros(k_cnt, dtype=bool)
            for j in range(1, k_cnt - 1):
                if self.cluster_ids[j] == 0 and max(float(raw_dt[j - 1]), float(raw_dt[j])) <= 15.0:
                    dense_interior[j] = True
            if np.any(dense_interior):
                sm_pos, _, _ = run_kalman_rts_smoother(self.raw_en, self.timestamps, self.sigmas)
                self.knot_en[dense_interior] = 0.5 * self.raw_en[dense_interior] + 0.5 * sm_pos[dense_interior]

        self.dt = raw_dt
        self.chords = (self.knot_en[1:] - self.knot_en[:-1]) / self.dt[:, None]
        speeds = np.hypot(self.chords[:, 0], self.chords[:, 1])

        alphas = np.zeros(k_cnt, dtype=np.float64)
        v_fc = np.zeros((k_cnt, 2), dtype=np.float64)
        v_cr = np.zeros((k_cnt, 2), dtype=np.float64)

        for j in range(1, k_cnt - 1):
            s_prev = self.chords[j - 1]
            s_curr = self.chords[j]
            n_prev = float(speeds[j - 1])
            n_curr = float(speeds[j])
            cos_th = float(np.clip(np.dot(s_prev, s_curr) / max(n_prev * n_curr, 1e-9), -1.0, 1.0))
            alphas[j] = max(0.0, cos_th) ** 2

            dt_prev = float(self.dt[j - 1])
            dt_curr = float(self.dt[j])
            w1 = 2.0 * dt_curr + dt_prev
            w2 = dt_curr + 2.0 * dt_prev
            for axis in (0, 1):
                sp = float(s_prev[axis])
                sc = float(s_curr[axis])
                if sp * sc > 0.0:
                    v_fc[j, axis] = ((w1 + w2) * sp * sc) / (w1 * sc + w2 * sp)
                else:
                    v_fc[j, axis] = 0.0
            v_cr[j] = (dt_curr * s_prev + dt_prev * s_curr) / (dt_prev + dt_curr)

        for k in range(k_cnt - 1):
            s_k = self.chords[k]
            spd_k = float(speeds[k])
            gamma_k = 1.0 / (1.0 + (float(self.dt[k]) / 60.0) ** 2)
            use_metro = (self.method == "corridor_metro") or (self.method == "auto_hybrid" and spd_k > 18.0)

            if use_metro:
                w_l = 0.65 * gamma_k * math.sqrt(float(alphas[k]))
                w_r = 0.65 * gamma_k * math.sqrt(float(alphas[k + 1]))
                mp = (1.0 - w_l) * s_k + w_l * v_cr[k]
                mm = (1.0 - w_r) * s_k + w_r * v_cr[k + 1]
                loc_m = "corridor_metro"
            else:
                w_l = 0.75 * gamma_k * float(alphas[k])
                w_r = 0.75 * gamma_k * float(alphas[k + 1])
                mp = (1.0 - w_l) * s_k + w_l * v_fc[k]
                mm = (1.0 - w_r) * s_k + w_r * v_fc[k + 1]
                loc_m = "turn_damped_pchip"

            # Dwell-boundary C1 velocity ease-out / ease-in ramp
            departing_dwell = (
                self.cluster_ids[k] > 0
                and spd_k > 0.35
                and (k == 0 or self.cluster_ids[k - 1] > 0 or float(speeds[k - 1]) <= 0.35)
            )
            if departing_dwell:
                mp = (1.0 - gamma_k) * s_k

            next_cl = self.cluster_ids[min(k + 2, k_cnt - 1)]
            next_spd = float(speeds[min(k + 1, k_cnt - 2)])
            arriving_dwell = (
                self.cluster_ids[k + 1] > 0
                and spd_k > 0.35
                and (k + 1 == k_cnt - 1 or self.cluster_ids[k + 1] == next_cl or next_spd <= 0.35)
            )
            if arriving_dwell:
                mm = (1.0 - gamma_k) * s_k

            mp, mm = _clamp_fritsch_carlson_pair(s_k, mp, mm)
            self.m_plus[k] = mp
            self.m_minus[k] = mm
            self.interval_methods.append(loc_m)

    def evaluate_metric_interval(self, k: int, timestamp: float) -> tuple[float, float, float, float, str]:
        """Evaluate (east_m, north_m, ve_mps, vn_mps, location_method) on interval [k, k+1]."""
        if self.n_knots == 0:
            raise ValueError("Cannot evaluate an empty HermiteSessionCurve.")
        if self.n_knots == 1:
            return float(self.knot_en[0, 0]), float(self.knot_en[0, 1]), 0.0, 0.0, self.method

        idx = max(0, min(self.n_knots - 2, int(k)))
        dt_k = float(self.dt[idx])
        u = max(0.0, min(1.0, (float(timestamp) - float(self.timestamps[idx])) / dt_k))
        u2 = u * u
        u3 = u2 * u

        p0 = self.knot_en[idx]
        p1 = self.knot_en[idx + 1]
        mp = self.m_plus[idx]
        mm = self.m_minus[idx]
        s_k = self.chords[idx]

        pos = (
            (2.0 * u3 - 3.0 * u2 + 1.0) * p0
            + (u3 - 2.0 * u2 + u) * dt_k * mp
            + (-2.0 * u3 + 3.0 * u2) * p1
            + (u3 - u2) * dt_k * mm
        )
        vel = 6.0 * u * (1.0 - u) * s_k + (3.0 * u2 - 4.0 * u + 1.0) * mp + (3.0 * u2 - 2.0 * u) * mm
        if float(np.hypot(vel[0], vel[1])) <= 1e-9:
            vel = s_k
        return float(pos[0]), float(pos[1]), float(vel[0]), float(vel[1]), self.interval_methods[idx]

    def evaluate_interval(self, k: int, timestamp: float) -> FreeSpaceSample:
        """Evaluate full WGS84 + kinematic sample on interval [k, k+1]."""
        east_m, north_m, ve, vn, loc_m = self.evaluate_metric_interval(k, timestamp)
        if self.projector is not None:
            lat, lon = self.projector.to_wgs84(east_m, north_m)
        else:
            lat, lon = 0.0, 0.0
        spd = math.hypot(ve, vn)
        az = safe_azimuth_deg(ve, vn)
        return FreeSpaceSample(
            latitude=lat,
            longitude=lon,
            east_m=east_m,
            north_m=north_m,
            ve_mps=ve,
            vn_mps=vn,
            speed_mps=spd,
            azimuth_deg=az,
            location_method=loc_m,
        )

    def sample_segment_wgs84(self, k: int, max_step_m: float = 12.0) -> list[LonLat]:
        """Sample curved trajectory interval [k, k+1] into >= 2 WGS84 LonLat vertices."""
        if self.projector is None or self.n_knots < 2:
            return []
        idx = max(0, min(self.n_knots - 2, int(k)))
        chord_m = float(np.hypot(*(self.knot_en[idx + 1] - self.knot_en[idx])))
        n_samples = max(2, min(25, int(math.ceil(chord_m / max(1.0, max_step_m))) + 1))
        t_grid = np.linspace(float(self.timestamps[idx]), float(self.timestamps[idx + 1]), n_samples)

        e_arr = np.zeros(n_samples, dtype=np.float64)
        n_arr = np.zeros(n_samples, dtype=np.float64)
        for j, t_val in enumerate(t_grid):
            e_val, n_val, _, _, _ = self.evaluate_metric_interval(idx, float(t_val))
            e_arr[j] = e_val
            n_arr[j] = n_val

        lats, lons = self.projector.inverse_many(e_arr, n_arr)
        return [LonLat(lon=float(lons[j]), lat=float(lats[j])) for j in range(n_samples)]


def compute_unnormalized_sigmas(
    regime: str,
    movement_mode: str,
    location_method: str,
    timestamp: float,
    t_a: Optional[float] = None,
    t_b: Optional[float] = None,
    sigma_a_m: float = 8.0,
    sigma_b_m: float = 8.0,
    chord_dist_m: float = 0.0,
    sigma_dwell_m: float = 4.0,
    nearest_dt_s: float = 0.0,
    local_speed_mps: float = 0.0,
    is_stationary_cluster: bool = False,
) -> tuple[float, float, Optional[float]]:
    """Compute unnormalized (sigma_along_0, sigma_cross_0, stp_cap_95_m) in meters."""
    params = MODE_UNCERTAINTY_PARAMS.get(movement_mode, MODE_UNCERTAINTY_PARAMS["unknown"])
    v_max, d_par, d_perp, sv_par, sv_perp, kap_par, kap_perp = params

    if regime == "exact_match":
        sig_a = max(2.0, float(sigma_a_m))
        v_loc = max(0.5, float(local_speed_mps))
        dt_n = max(0.0, float(nearest_dt_s))
        sig_par = math.hypot(sig_a, v_loc * dt_n)
        sig_perp = math.hypot(sig_a, 0.5 * v_loc * dt_n)
        return sig_par, min(sig_perp, sig_par), None

    if regime == "dwell_hold":
        sig_dw = max(2.5, float(sigma_dwell_m))
        if t_a is None or t_b is None or t_b <= t_a:
            return sig_dw, sig_dw, None
        dt = max(1e-6, float(t_b - t_a))
        u = max(0.0, min(1.0, (float(timestamp) - float(t_a)) / dt))
        bridge = u * (1.0 - u)
        dt_eff = min(dt, 600.0)
        diff_var = sig_dw * sig_dw + d_par * dt_eff * bridge + (sv_par * dt_eff * bridge) ** 2
        prism_lim = max(sig_dw, min(35.0, v_max * dt_eff * math.sqrt(max(0.0, bridge))))
        sig_0 = min(math.sqrt(diff_var), prism_lim)
        dwell_cap_95 = max(CHI2_2D_95_SCALE * sig_dw, 55.0)
        return sig_0, sig_0, dwell_cap_95

    if regime == "transit_interpolated":
        dt = max(1e-6, float((t_b or 1.0) - (t_a or 0.0)))
        u = max(0.0, min(1.0, (float(timestamp) - float(t_a or 0.0)) / dt))
        bridge = u * (1.0 - u)
        floor_sig = 20.0 if location_method == "corridor_metro" else 2.0
        sa = max(floor_sig, float(sigma_a_m))
        sb = max(floor_sig, float(sigma_b_m))
        sig_end_sq = ((1.0 - u) ** 2) * (sa * sa) + (u * u) * (sb * sb)

        d_m = max(0.0, float(chord_dist_m))
        v_prism = max(v_max, 1.25 * (d_m / dt))
        a_stp_sq = sig_end_sq + (v_prism * dt * bridge) ** 2
        b_stp_sq = sig_end_sq + max(0.0, (v_prism * dt) ** 2 - d_m * d_m) * bridge

        par_var = (
            sig_end_sq
            + d_par * dt * bridge
            + (sv_par * dt * bridge) ** 2
            + (kap_par * d_m * bridge) ** 2
        )
        sig_par = min(math.sqrt(par_var), math.sqrt(a_stp_sq))

        if location_method in {
            "hmm_local_network",
            "hmm_osrm_network",
            "osrm_network",
            "hmm_rail_surface",
        }:
            perp_var = (
                3.6 ** 2
                + ((1.0 - u) ** 2) * (min(sa, 5.5) ** 2)
                + (u * u) * (min(sb, 5.5) ** 2)
                + 0.12 * d_perp * dt * bridge
            )
            sig_perp = min(math.sqrt(perp_var), sig_par)
        else:
            perp_var = (
                sig_end_sq
                + d_perp * dt * bridge
                + (sv_perp * dt * bridge) ** 2
                + (kap_perp * d_m * bridge) ** 2
            )
            sig_perp = min(math.sqrt(perp_var), math.sqrt(b_stp_sq), sig_par)

        stp_cap_95 = max(CHI2_2D_95_SCALE * math.sqrt(sig_end_sq), math.sqrt(a_stp_sq + b_stp_sq))
        if dt > 1800.0:
            corridor_cap_95 = max(
                120.0,
                1.6 * d_m + CHI2_2D_95_SCALE * math.sqrt(sig_end_sq),
            )
            stp_cap_95 = min(stp_cap_95, corridor_cap_95)
            max_sig0 = corridor_cap_95 / CHI2_2D_95_SCALE
            sig_par = min(sig_par, max_sig0)
            sig_perp = min(sig_perp, sig_par)
        return sig_par, sig_perp, stp_cap_95

    # boundary_hold (including opt-in coarse_long_gap_hold)
    sig_a = max(2.5, float(sigma_a_m))
    v_drift = 0.5 if is_stationary_cluster else max(1.5, min(15.0, float(local_speed_mps)))
    sig_bh = math.hypot(sig_a, v_drift * max(0.0, float(nearest_dt_s)))
    return sig_bh, sig_bh, None


def conformal_quantile_95(
    scores: Sequence[float] | np.ndarray,
    fallback: float = RAYLEIGH_Q95_UNIT,
) -> float:
    """Finite-sample 95% split conformal order statistic (with small-sample n < 20 prior regularization)."""
    arr = np.asarray(scores, dtype=np.float64)
    arr = arr[np.isfinite(arr)]
    n_sc = len(arr)
    if n_sc == 0:
        return float(fallback)

    sorted_sc = np.sort(arr)
    rank = min(n_sc, int(math.ceil(0.95 * (n_sc + 1))))
    q_emp = float(sorted_sc[max(0, rank - 1)])
    if n_sc >= 20:
        return float(max(0.85, q_emp))
    weight = n_sc / 20.0
    blended = weight * q_emp + (1.0 - weight) * float(fallback)
    return float(max(0.85, blended))


def calibrate_conformal_q95_by_mode(
    clean_en: np.ndarray,
    clean_ts: np.ndarray,
    clean_sigmas: np.ndarray,
    cluster_ids: np.ndarray,
    session_ids: np.ndarray,
    method: str,
    max_interpolation_gap_s: float,
    enable_calibration: bool = True,
) -> dict[str, float]:
    """Compute mode-stratified finite-sample LOOCV conformal q95 multipliers."""
    default_map = {mode: round(RAYLEIGH_Q95_UNIT, 4) for mode in MODE_UNCERTAINTY_PARAMS}
    m_pos = len(clean_en)
    if not enable_calibration or m_pos < 5:
        return default_map

    eval_method = method.strip().lower()
    if eval_method in {"offline_hmm_network", "online_osrm_network", "auto_osm_network"}:
        eval_method = "auto_hybrid"

    all_scores: list[float] = []
    by_mode: dict[str, list[float]] = {mode: [] for mode in MODE_UNCERTAINTY_PARAMS}

    for i in range(1, m_pos - 1):
        if session_ids[i - 1] != session_ids[i + 1]:
            continue
        dt_ac = float(clean_ts[i + 1] - clean_ts[i - 1])
        if dt_ac <= 1e-6 or dt_ac > max_interpolation_gap_s:
            continue
        d_ac = float(np.hypot(*(clean_en[i + 1] - clean_en[i - 1])))
        spd_ac = d_ac / dt_ac
        if spd_ac > 90.0:
            continue

        same_cl = bool(cluster_ids[i - 1] > 0 and cluster_ids[i - 1] == cluster_ids[i + 1])
        if same_cl:
            mode = "stationary"
            pred_pos = 0.5 * (clean_en[i - 1] + clean_en[i + 1])
            sig_p, sig_c, _ = compute_unnormalized_sigmas(
                regime="dwell_hold",
                movement_mode="stationary",
                location_method="dwell_cluster",
                timestamp=float(clean_ts[i]),
                t_a=float(clean_ts[i - 1]),
                t_b=float(clean_ts[i + 1]),
                sigma_dwell_m=max(2.5, 0.5 * float(clean_sigmas[i - 1] + clean_sigmas[i + 1])),
            )
        else:
            if spd_ac <= 2.2:
                mode = "walking"
            elif spd_ac <= 8.0:
                mode = "cycling"
            elif spd_ac <= 18.0:
                mode = "driving"
            else:
                mode = "rapid_transit"

            win_lo = max(0, i - 3)
            win_hi = min(m_pos - 1, i + 3)
            win_indices = [
                idx_w
                for idx_w in range(win_lo, win_hi + 1)
                if idx_w != i and session_ids[idx_w] == session_ids[i - 1]
            ]
            if len(win_indices) < 2:
                continue
            local_k = win_indices.index(i - 1)
            curve = HermiteSessionCurve(
                en_coords=clean_en[win_indices],
                timestamps=clean_ts[win_indices],
                sigmas=clean_sigmas[win_indices],
                cluster_ids=cluster_ids[win_indices],
                projector=None,
                method=eval_method,
            )
            e_hat, n_hat, _, _, loc_m = curve.evaluate_metric_interval(local_k, float(clean_ts[i]))
            pred_pos = np.array([e_hat, n_hat], dtype=np.float64)
            sig_p, sig_c, _ = compute_unnormalized_sigmas(
                regime="transit_interpolated",
                movement_mode=mode,
                location_method=loc_m,
                timestamp=float(clean_ts[i]),
                t_a=float(clean_ts[i - 1]),
                t_b=float(clean_ts[i + 1]),
                sigma_a_m=float(clean_sigmas[i - 1]),
                sigma_b_m=float(clean_sigmas[i + 1]),
                chord_dist_m=d_ac,
            )

        denom = max(1e-3, math.hypot(sig_p, sig_c))
        err_m = float(np.hypot(*(pred_pos - clean_en[i])))
        score = err_m / denom
        if math.isfinite(score):
            all_scores.append(score)
            by_mode[mode].append(score)

    if not all_scores:
        return default_map

    q_global = conformal_quantile_95(all_scores, fallback=RAYLEIGH_Q95_UNIT)
    calibrated: dict[str, float] = {}
    for mode in MODE_UNCERTAINTY_PARAMS:
        calibrated[mode] = round(conformal_quantile_95(by_mode.get(mode, []), fallback=q_global), 4)
    return calibrated


def scale_uncertainty_to_95(
    sig_par_0: float,
    sig_perp_0: float,
    q95_mode: float,
    stp_cap_95_m: Optional[float] = None,
    *,
    regime: str = "",
    location_method: str = "",
    cluster_point_count: int = 0,
    gap_seconds: Optional[float] = None,
) -> tuple[float, float, float, int]:
    """Scale unnormalized sigmas by conformal multiplier into (sigma_along, sigma_cross, R95, confidence)."""
    q_val = max(0.5, float(q95_mode))
    is_net_locked = location_method in {
        "hmm_local_network",
        "hmm_osrm_network",
        "osrm_network",
        "hmm_rail_surface",
    }
    # Network-locked routes constrain perpendicular street error independently of free-space q95 corner-cutting
    rho_par = q_val / RAYLEIGH_Q95_UNIT
    rho_perp = min(rho_par, 1.35) if is_net_locked else rho_par

    sig_along = max(0.1, rho_par * float(sig_par_0))
    sig_cross = max(0.1, min(sig_along, rho_perp * float(sig_perp_0)))
    r95 = q_val * math.hypot(float(sig_par_0), float(sig_perp_0))

    if stp_cap_95_m is not None and math.isfinite(float(stp_cap_95_m)):
        r95 = min(r95, float(stp_cap_95_m))
        if sig_along > (r95 / CHI2_2D_95_SCALE) * 1.25:
            sig_along = max(sig_cross, (r95 / CHI2_2D_95_SCALE) * 1.15)
    r95 = max(0.1, r95)

    if not regime and not location_method:
        conf = int(max(1, min(100, round(100.0 * math.exp(-r95 / 120.0)))))
    elif regime == "exact_match":
        r_eff = min(r95, CHI2_2D_95_SCALE * sig_cross + 1.5)
        conf = int(max(35, min(99, round(100.0 * math.exp(-r_eff / 175.0)))))
    elif regime == "dwell_hold":
        support_bonus = min(5.0, 1.8 * math.log10(max(1, int(cluster_point_count))))
        r_hub = min(r95, CHI2_2D_95_SCALE * sig_cross)
        raw_c = 100.0 * math.exp(-r_hub / 185.0) + support_bonus
        if gap_seconds is not None and float(gap_seconds) > 3600.0:
            raw_c -= min(8.0, (float(gap_seconds) - 3600.0) / 3600.0)
        conf = int(max(45, min(98, round(raw_c))))
    elif is_net_locked:
        r_cross_95 = CHI2_2D_95_SCALE * sig_cross
        gap_pen = min(14.0, max(0.0, float(gap_seconds or 0.0)) / 90.0)
        r_eff = 0.70 * r_cross_95 + 0.30 * min(r95, 85.0)
        raw_c = 100.0 * math.exp(-r_eff / 170.0) - 0.5 * gap_pen
        conf = int(max(40, min(95, round(raw_c))))
    elif regime == "transit_interpolated":
        conf = int(max(15, min(88, round(100.0 * math.exp(-r95 / 140.0)))))
    else:
        conf = int(max(1, min(100, round(100.0 * math.exp(-r95 / 120.0)))))

    return round(sig_along, 3), round(sig_cross, 3), round(r95, 3), conf
