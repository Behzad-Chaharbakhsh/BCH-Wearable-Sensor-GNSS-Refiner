"""Tier 1 Happy-Path Opaque-Box E2E Tests for Features F6..F10 (25 standalone tests)."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import numpy as np
import pytest

from e2e_tests.conftest import (
    ensure_qgis_app,
    invoke_cross_validator,
    invoke_merge,
    resolve_cartography_api,
    resolve_core_io,
    resolve_engine_options_cls,
)
from e2e_tests.helpers.artifact_verifiers import verify_gpkg
from e2e_tests.helpers.local_osrm_server import LocalOsrmServer
from e2e_tests.helpers.synthetic_urban import (
    GroundTruthPoint,
    build_collinear_walk,
    build_controviali_avenue_layer,
    build_curved_arterial,
    build_dwell_transit_dwell,
    build_noisy_burst,
    build_orthogonal_corner_turn,
    build_two_speed_arterial_layer,
    build_urban_grid_layer,
    enu_to_wgs84,
    epoch_to_utc_str,
    geodesic_distance_m,
    min_distance_to_layer_m,
    wgs84_to_enu,
    write_plume_measures_csv,
    write_plume_positions_csv,
)

pytestmark = pytest.mark.tier1


# ===========================================================================
# Feature F6 — Turn-Damped Monotone Hermite (PCHIP) & Kalman-RTS (5 tests)
# ===========================================================================
@pytest.mark.tier1
def test_t1_f06_orthogonal_90deg_street_corner_zero_overshoot(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    camp = build_orthogonal_corner_turn(
        leg_seconds=120, speed_mps=2.0, turn_deg=90.0, fix_step_s=30, measure_step_s=5
    )
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(interpolation_method="turn_damped_pchip", prefer_network=False),
    )
    assert len(result.records) == 49
    transit_methods = {r.location_method for r in result.records if r.regime == "transit_interpolated"}
    assert "turn_damped_pchip" in transit_methods
    for rec in result.records:
        e_m, n_m = wgs84_to_enu(rec.longitude, rec.latitude)
        assert e_m <= 240.40, f"Corner Easting overshoot: {e_m} > 240.0 m"
        assert n_m >= -0.40, f"Corner Northing undershoot: {n_m} < 0.0 m"


@pytest.mark.tier1
def test_t1_f06_curved_arterial_pchip_beats_chord_linear(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    camp = build_curved_arterial(
        duration_s=240, radius_m=450.0, speed_mps=4.5, fix_step_s=30, measure_step_s=5
    )
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(interpolation_method="turn_damped_pchip", prefer_network=False),
    )
    errors = []
    chord_linear_errors = []
    for rec in result.records:
        if rec.regime == "transit_interpolated":
            gt = camp.truth_1hz[int(round(rec.timestamp))]
            errors.append(geodesic_distance_m(rec.longitude, rec.latitude, gt.lon, gt.lat))
            fa = max(f for f in camp.sparse_fixes if f.timestamp <= rec.timestamp)
            fb = min(f for f in camp.sparse_fixes if f.timestamp >= rec.timestamp)
            u = (
                0.0
                if fb.timestamp == fa.timestamp
                else (rec.timestamp - fa.timestamp) / (fb.timestamp - fa.timestamp)
            )
            lin_lon, lin_lat = enu_to_wgs84(
                (1.0 - u) * fa.east_m + u * fb.east_m,
                (1.0 - u) * fa.north_m + u * fb.north_m,
            )
            chord_linear_errors.append(geodesic_distance_m(lin_lon, lin_lat, gt.lon, gt.lat))
    assert len(errors) >= 20
    assert float(np.median(errors)) < 3.0
    assert float(np.median(errors)) < float(np.median(chord_linear_errors))


@pytest.mark.tier1
def test_t1_f06_noisy_burst_kalman_rts_denoises_cross_track_jitter(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    camp = build_noisy_burst(duration_s=180, speed_mps=3.0, fix_step_s=5, noise_sigma_m=9.0, seed=7)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    raw_cross_rmse = float(np.sqrt(np.mean([f.north_m**2 for f in camp.sparse_fixes])))
    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(
            interpolation_method="kalman_rts",
            exact_match_seconds=1.0,
            enable_spike_filter=False,
            prefer_network=False,
        ),
    )
    methods = {r.location_method for r in result.records if r.regime == "transit_interpolated"}
    assert "kalman_rts" in methods
    smoothed_n = [wgs84_to_enu(r.longitude, r.latitude)[1] for r in result.records]
    rts_cross_rmse = float(np.sqrt(np.mean(np.square(smoothed_n))))
    assert rts_cross_rmse <= 0.75 * raw_cross_rmse


@pytest.mark.tier1
def test_t1_f06_dwell_to_transit_smooth_velocity_ramp(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    t0 = 1771518000.0
    fixes: list[GroundTruthPoint] = []
    for s in range(0, 301, 30):
        lon, lat = enu_to_wgs84(0.0, 0.0)
        fixes.append(GroundTruthPoint(t0 + s, epoch_to_utc_str(t0 + s), lon, lat, 0.0, 0.0, 0.0, 0.0))
    for s, e_m in ((360, 90.0), (420, 180.0), (480, 270.0), (540, 360.0)):
        lon, lat = enu_to_wgs84(e_m, 0.0)
        fixes.append(GroundTruthPoint(t0 + s, epoch_to_utc_str(t0 + s), lon, lat, e_m, 0.0, 1.5, 90.0))

    depart_epochs = [t0 + 306.0, t0 + 310.0, t0 + 330.0, t0 + 354.0]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", depart_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(
            interpolation_method="turn_damped_pchip",
            exact_match_seconds=2.0,
            prefer_network=False,
        ),
    )
    eastings = [wgs84_to_enu(r.longitude, r.latitude)[0] for r in result.records]
    assert all(eastings[i] < eastings[i + 1] for i in range(len(eastings) - 1))
    # Ease-in from zero velocity at t0+300s keeps t0+310s strictly below chord linear 15.0 m
    assert 0.0 < eastings[1] < 14.8


@pytest.mark.tier1
def test_t1_f06_auto_hybrid_turin_subset_beats_legacy_nearest_error(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    camp = build_curved_arterial(
        duration_s=360, radius_m=450.0, speed_mps=4.5, fix_step_s=15, measure_step_s=15
    )
    # Keep even fixes (dt=30s) as anchors, evaluate odd fixes as held-out ground truth
    train_fixes = camp.sparse_fixes[::2]
    eval_truth = camp.sparse_fixes[1::2]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", [g.timestamp for g in eval_truth])
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", train_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(interpolation_method="auto_hybrid", prefer_network=False),
    )
    hybrid_errs = []
    nearest_errs = []
    for rec, gt in zip(result.records, eval_truth):
        hybrid_errs.append(geodesic_distance_m(rec.longitude, rec.latitude, gt.lon, gt.lat))
        nearest_fix = min(train_fixes, key=lambda f: abs(f.timestamp - gt.timestamp))
        nearest_errs.append(geodesic_distance_m(nearest_fix.lon, nearest_fix.lat, gt.lon, gt.lat))

    med_hybrid = float(np.median(hybrid_errs))
    med_nearest = float(np.median(nearest_errs))
    assert med_hybrid < 10.0
    assert med_hybrid < 0.45 * med_nearest


# ===========================================================================
# Feature F7 — Offline qgis.analysis & Multi-Profile OSRM HMM Viterbi (5 tests)
# ===========================================================================
@pytest.mark.tier1
def test_t1_f07_offline_road_layer_multi_block_l_turn_snap(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()
    grid_layer = build_urban_grid_layer(n_blocks_x=3, n_blocks_y=3, block_size_m=120.0)

    t0 = 1771518000.0
    lon1, lat1 = enu_to_wgs84(10.0, 5.0)
    lon2, lat2 = enu_to_wgs84(125.0, 110.0)
    fixes = [
        GroundTruthPoint(t0, epoch_to_utc_str(t0), lon1, lat1, 10.0, 5.0, 1.4, 90.0),
        GroundTruthPoint(
            t0 + 160.0, epoch_to_utc_str(t0 + 160.0), lon2, lat2, 125.0, 110.0, 1.4, 0.0
        ),
    ]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", [t0 + 80.0])
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(interpolation_method="offline_hmm_network", prefer_network=True),
        road_layer=grid_layer,
    )
    mid = result.records[0]
    assert mid.location_method == "hmm_local_network"
    assert min_distance_to_layer_m(mid.longitude, mid.latitude, grid_layer) <= 3.0


@pytest.mark.tier1
def test_t1_f07_parallel_controviali_hmm_viterbi_continuity(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()
    avenue = build_controviali_avenue_layer(length_m=600.0, separation_m=22.0)

    t0 = 1771518000.0
    # Fix #2 at E=300m has +13.5m multipath bias (closer to +22m controviale than N=0 corso)
    spec = [(0, 50.0, 1.0), (20, 175.0, -1.0), (40, 300.0, 13.5), (60, 425.0, 0.5), (80, 550.0, -0.5)]
    fixes = []
    for dt_s, e_m, n_m in spec:
        lon, lat = enu_to_wgs84(e_m, n_m)
        fixes.append(
            GroundTruthPoint(t0 + dt_s, epoch_to_utc_str(t0 + dt_s), lon, lat, e_m, n_m, 6.25, 90.0)
        )
    m_epochs = [t0 + 10.0, t0 + 30.0, t0 + 50.0, t0 + 70.0]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", m_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(
            interpolation_method="offline_hmm_network",
            prefer_network=True,
            enable_spike_filter=False,
        ),
        road_layer=avenue,
    )
    transit_recs = [r for r in result.records if r.regime == "transit_interpolated"]
    assert len(transit_recs) == 4
    for rec in transit_recs:
        _, n_m = wgs84_to_enu(rec.longitude, rec.latitude)
        assert abs(n_m) <= 3.0, f"Trajectory jumped across median to controviale: N={n_m:.2f} m"


@pytest.mark.tier1
def test_t1_f07_duration_weighted_arc_length_across_variable_speed_edges(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()
    two_speed = build_two_speed_arterial_layer()

    t0 = 1771518000.0
    lon0, lat0 = enu_to_wgs84(0.0, 0.0)
    lon1, lat1 = enu_to_wgs84(400.0, 0.0)
    fixes = [
        GroundTruthPoint(t0, epoch_to_utc_str(t0), lon0, lat0, 0.0, 0.0, 5.0, 90.0),
        GroundTruthPoint(t0 + 50.0, epoch_to_utc_str(t0 + 50.0), lon1, lat1, 400.0, 0.0, 20.0, 90.0),
    ]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", [t0 + 40.0])
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(interpolation_method="offline_hmm_network", prefer_network=True),
        road_layer=two_speed,
    )
    e_m, _ = wgs84_to_enu(result.records[0].longitude, result.records[0].latitude)
    assert 170.0 <= e_m <= 285.0, (
        f"Expected duration-weighted junction < 285 m (not uniform 320 m), got E={e_m:.2f} m"
    )


@pytest.mark.tier1
def test_t1_f07_local_osrm_server_multi_profile_routing(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    t0 = 1771518000.0
    lon1, lat1 = enu_to_wgs84(0.0, 0.0)
    lon2_w, lat2_w = enu_to_wgs84(100.0, 100.0)
    lon2_d, lat2_d = enu_to_wgs84(350.0, 350.0)

    walk_fixes = [
        GroundTruthPoint(t0, epoch_to_utc_str(t0), lon1, lat1, 0.0, 0.0, 1.4, 45.0),
        GroundTruthPoint(
            t0 + 140.0, epoch_to_utc_str(t0 + 140.0), lon2_w, lat2_w, 100.0, 100.0, 1.4, 45.0
        ),
    ]
    drive_fixes = [
        GroundTruthPoint(t0, epoch_to_utc_str(t0), lon1, lat1, 0.0, 0.0, 13.0, 45.0),
        GroundTruthPoint(
            t0 + 50.0, epoch_to_utc_str(t0 + 50.0), lon2_d, lat2_d, 350.0, 350.0, 13.0, 45.0
        ),
    ]

    with LocalOsrmServer() as srv:
        opts = EngineOptions(
            interpolation_method="online_osrm_network",
            prefer_network=True,
            osrm_base_url=srv.base_url,
        )
        mw_csv = write_plume_measures_csv(tmp_path / "mw.csv", [t0 + 70.0])
        pw_csv = write_plume_positions_csv(tmp_path / "pw.csv", walk_fixes)
        m_w, f_w, _ = load_measures_csv(mw_csv)
        res_w = invoke_merge(m_w, load_positions_file(pw_csv), f_w, options=opts)

        md_csv = write_plume_measures_csv(tmp_path / "md.csv", [t0 + 25.0])
        pd_csv = write_plume_positions_csv(tmp_path / "pd.csv", drive_fixes)
        m_d, f_d, _ = load_measures_csv(md_csv)
        res_d = invoke_merge(m_d, load_positions_file(pd_csv), f_d, options=opts)

        assert res_w.records[0].location_method == "hmm_osrm_network"
        assert res_d.records[0].location_method == "hmm_osrm_network"
        assert len(srv.requests) >= 2
        profiles_seen = {
            (r.profile_prefix or r.osrm_profile) for r in srv.requests
        }
        assert len(profiles_seen) >= 2
        for req in srv.requests:
            assert "python-urllib" not in req.user_agent.lower()


@pytest.mark.tier1
def test_t1_f07_osrm_persistent_cache_eliminates_duplicate_http_calls(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    t0 = 1771518000.0
    lon1, lat1 = enu_to_wgs84(20.0, 10.0)
    lon2, lat2 = enu_to_wgs84(160.0, 130.0)
    fixes = [
        GroundTruthPoint(t0, epoch_to_utc_str(t0), lon1, lat1, 20.0, 10.0, 1.5, 45.0),
        GroundTruthPoint(
            t0 + 160.0, epoch_to_utc_str(t0 + 160.0), lon2, lat2, 160.0, 130.0, 1.5, 45.0
        ),
    ]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", [t0 + 40.0, t0 + 80.0, t0 + 120.0])
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    with LocalOsrmServer() as srv:
        opts = EngineOptions(
            interpolation_method="online_osrm_network",
            prefer_network=True,
            osrm_base_url=srv.base_url,
        )
        res1 = invoke_merge(measures, positions, fields, options=opts)
        n_first = len(srv.requests)
        assert n_first >= 1

        res2 = invoke_merge(measures, positions, fields, options=opts)
        assert len(srv.requests) == n_first
        for r1, r2 in zip(res1.records, res2.records):
            assert abs(r1.latitude - r2.latitude) <= 1e-7
            assert abs(r1.longitude - r2.longitude) <= 1e-7


# ===========================================================================
# Feature F8 — Brownian-Bridge + Space-Time Prism Uncertainty & Conformal (5 tests)
# ===========================================================================
@pytest.mark.tier1
def test_t1_f08_brownian_bridge_parabolic_midpoint_peak(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    t0 = 1771518000.0
    camp = build_collinear_walk(t0=t0, duration_s=180, speed_mps=1.5, fix_step_s=180, measure_step_s=15)
    m_epochs = [t0 + s for s in (0, 15, 45, 90, 135, 165, 180)]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", m_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(measures, positions, fields)
    r = [rec.uncertainty_radius_95_m for rec in result.records]
    assert r[0] < r[1] < r[2] < r[3]
    assert abs(r[2] - r[4]) <= 1.5


@pytest.mark.tier1
def test_t1_f08_anisotropic_along_exceeds_cross_on_map_matched_road(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()
    grid = build_urban_grid_layer(n_blocks_x=3, n_blocks_y=2, block_size_m=150.0)

    t0 = 1771518000.0
    camp = build_collinear_walk(t0=t0, duration_s=180, speed_mps=1.5, fix_step_s=180, measure_step_s=90)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", [t0 + 90.0])
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(interpolation_method="offline_hmm_network", prefer_network=True),
        road_layer=grid,
    )
    mid = result.records[0]
    assert mid.sigma_along_m is not None and mid.sigma_cross_m is not None
    assert mid.sigma_along_m > 1.3 * mid.sigma_cross_m
    assert mid.sigma_cross_m <= 16.0


@pytest.mark.tier1
def test_t1_f08_space_time_prism_physical_upper_bound(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    t0 = 1771518000.0
    camp = build_collinear_walk(t0=t0, duration_s=120, speed_mps=3.5, fix_step_s=120, measure_step_s=60)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", [t0 + 60.0])
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures, positions, fields, options=EngineOptions(conformal_calibrate=False)
    )
    mid = result.records[0]
    assert mid.sigma_along_m > 0.0 and math.isfinite(mid.sigma_along_m)
    assert mid.sigma_cross_m > 0.0 and math.isfinite(mid.sigma_cross_m)
    assert mid.uncertainty_radius_95_m < 0.6 * 45.0 * 120.0


@pytest.mark.tier1
def test_t1_f08_mode_stratified_conformal_quantiles_populated(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    rng = np.random.default_rng(12)
    t0 = 1771518000.0
    fixes: list[GroundTruthPoint] = []
    cur_e = 0.0
    for i in range(40):
        ts = t0 + i * 20.0
        spd = 1.5 if i < 20 else 9.0
        cur_e += spd * 20.0 if i > 0 else 0.0
        jn = float(rng.normal(0.0, 3.5 if i < 20 else 7.0))
        lon, lat = enu_to_wgs84(cur_e, jn)
        fixes.append(GroundTruthPoint(ts, epoch_to_utc_str(ts), lon, lat, cur_e, jn, spd, 90.0))

    m_epochs = [t0 + i * 20.0 + 10.0 for i in range(39)]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", m_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(conformal_calibrate=True, enable_spike_filter=False),
    )
    q_map = result.diagnostics.conformal_q95_by_mode
    assert len(q_map) >= 1
    assert all(q > 0.0 and math.isfinite(q) for q in q_map.values())
    assert all(r.uncertainty_radius_95_m > 0.0 for r in result.records)


@pytest.mark.tier1
def test_t1_f08_confidence_score_physical_exponential_formula(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()

    t0 = 1771518000.0
    fixes = [
        GroundTruthPoint(t0, epoch_to_utc_str(t0), *enu_to_wgs84(0.0, 0.0), 0.0, 0.0, 1.5, 90.0),
        GroundTruthPoint(
            t0 + 60.0, epoch_to_utc_str(t0 + 60.0), *enu_to_wgs84(90.0, 0.0), 90.0, 0.0, 1.5, 90.0
        ),
        GroundTruthPoint(
            t0 + 960.0,
            epoch_to_utc_str(t0 + 960.0),
            *enu_to_wgs84(1440.0, 0.0),
            1440.0,
            0.0,
            1.5,
            90.0,
        ),
        GroundTruthPoint(
            t0 + 9000.0,
            epoch_to_utc_str(t0 + 9000.0),
            *enu_to_wgs84(6000.0, 0.0),
            6000.0,
            0.0,
            1.5,
            90.0,
        ),
    ]
    m_epochs = [t0, t0 + 30.0, t0 + 510.0, t0 + 5000.0]
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", m_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)

    result = invoke_merge(
        measures,
        positions,
        fields,
        options=EngineOptions(allow_coarse_long_gap_hold=False),
    )
    for rec in result.records:
        assert 0 <= rec.confidence_score <= 100
        if rec.regime == "unresolved_gap":
            assert rec.confidence_score == 0
        else:
            r95 = float(rec.uncertainty_radius_95_m)
            lo_conf = int(max(1, min(100, round(100.0 * math.exp(-r95 / 120.0)))) - 8)
            hi_conf = int(max(1, min(99, round(100.0 * math.exp(-min(r95, 25.0) / 185.0)) + 6)))
            assert lo_conf <= rec.confidence_score <= hi_conf


# ===========================================================================
# Feature F9 — Quantitative Spatial Cross-Validation Engine (5 tests)
# ===========================================================================
@pytest.mark.tier1
def test_t1_f09_loocv_evaluation_metrics_complete(tmp_path: Path) -> None:
    _, load_positions_file, _, _ = resolve_core_io()
    camp = build_curved_arterial(duration_s=240, fix_step_s=10, measure_step_s=10)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    positions = load_positions_file(p_csv)

    report = invoke_cross_validator(positions, holdout_modes=["loocv"])
    loocv_metrics = [m for m in report.metrics if m.holdout_mode == "loocv"]
    assert len(loocv_metrics) >= 1
    for m in loocv_metrics:
        assert m.n_evaluated >= 15
        assert 0.0 <= m.median_error_m <= m.p90_error_m <= m.max_error_m + 1e-6
        assert m.rmse_m >= m.mean_error_m - 1e-6
    assert len(report.summary_text.strip()) > 0


@pytest.mark.tier1
def test_t1_f09_stratified_block_holdout_60_180_300s_modes(tmp_path: Path) -> None:
    _, load_positions_file, _, _ = resolve_core_io()
    camp = build_curved_arterial(
        duration_s=1300, radius_m=600.0, speed_mps=2.5, fix_step_s=20, measure_step_s=20
    )
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    positions = load_positions_file(p_csv)

    report = invoke_cross_validator(
        positions, holdout_modes=["block_60s", "block_180s", "block_300s"]
    )
    modes_present = {m.holdout_mode for m in report.metrics}
    assert {"block_60s", "block_180s", "block_300s"}.issubset(modes_present)
    for m in report.metrics:
        assert m.n_evaluated > 0
    m60 = min(m.median_error_m for m in report.metrics if m.holdout_mode == "block_60s")
    m300 = min(m.median_error_m for m in report.metrics if m.holdout_mode == "block_300s")
    assert m60 <= m300 + 2.5


@pytest.mark.tier1
def test_t1_f09_multi_method_comparison_selects_best_method(tmp_path: Path) -> None:
    _, load_positions_file, _, _ = resolve_core_io()
    grid = build_urban_grid_layer(n_blocks_x=4, n_blocks_y=2, block_size_m=120.0)
    rng = np.random.default_rng(19)
    t0 = 1771518000.0
    fixes = []
    for i in range(20):
        ts = t0 + i * 20.0
        e_m = i * 24.0
        n_m = float(rng.normal(0.0, 6.0))
        lon, lat = enu_to_wgs84(e_m, n_m)
        fixes.append(GroundTruthPoint(ts, epoch_to_utc_str(ts), lon, lat, e_m, n_m, 1.2, 90.0))

    p_csv = write_plume_positions_csv(tmp_path / "p.csv", fixes)
    positions = load_positions_file(p_csv)
    req_methods = ["turn_damped_pchip", "kalman_rts", "offline_hmm_network"]

    report = invoke_cross_validator(
        positions, road_layer=grid, methods=req_methods, holdout_modes=["loocv"]
    )
    evaluated_methods = {m.method for m in report.metrics}
    assert set(req_methods).issubset(evaluated_methods)
    assert report.best_method in set(req_methods)
    assert report.best_median_error_m == pytest.approx(
        min(m.median_error_m for m in report.metrics), abs=1e-4
    )


@pytest.mark.tier1
def test_t1_f09_improvement_vs_legacy_baseline_positive_on_moving_track(tmp_path: Path) -> None:
    _, load_positions_file, _, _ = resolve_core_io()
    camp = build_curved_arterial(
        duration_s=870, radius_m=500.0, speed_mps=3.0, fix_step_s=30, measure_step_s=30
    )
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    positions = load_positions_file(p_csv)

    report = invoke_cross_validator(positions, holdout_modes=["loocv", "block_60s"])
    assert report.legacy_median_error_m > report.best_median_error_m
    assert report.legacy_rmse_m > report.best_rmse_m
    assert max(m.improvement_vs_legacy_pct for m in report.metrics) > 40.0


@pytest.mark.tier1
def test_t1_f09_validation_report_to_dict_and_empirical_coverage(tmp_path: Path) -> None:
    _, load_positions_file, _, _ = resolve_core_io()
    EngineOptions = resolve_engine_options_cls()
    camp = build_noisy_burst(duration_s=390, speed_mps=2.0, fix_step_s=10, noise_sigma_m=4.0, seed=5)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    positions = load_positions_file(p_csv)

    report = invoke_cross_validator(
        positions, options=EngineOptions(conformal_calibrate=True), holdout_modes=["loocv"]
    )
    as_dict = report.to_dict()
    serialized = json.dumps(as_dict)
    assert len(serialized) > 50
    for key in ("best_method", "best_median_error_m", "metrics", "per_point_errors"):
        assert key in as_dict
    best_m = [m for m in report.metrics if m.method == report.best_method][0]
    assert 0.75 <= best_m.empirical_coverage_95 <= 1.0


# ===========================================================================
# Feature F10 — Typed Multi-Format Data Export (5 tests)
# ===========================================================================
@pytest.mark.tier1
def test_t1_f10_write_merged_csv_utf8_roundtrip(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, write_merged_csv, _ = resolve_core_io()
    camp = build_dwell_transit_dwell(
        dwell1_s=180, transit_s=180, dwell2_s=120, fix_step_s=30, measure_step_s=20
    )
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)
    result = invoke_merge(measures, positions, fields)

    out_csv = tmp_path / "merged_out.csv"
    written = write_merged_csv(out_csv, result)
    assert written == len(result.records)
    with out_csv.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == len(result.records)
    required_cols = {
        "NO2 (ppb)",
        "latitude",
        "longitude",
        "regime",
        "location_method",
        "movement_mode",
        "confidence_score",
        "uncertainty_radius_95_m",
        "sigma_along_m",
        "sigma_cross_m",
        "azimuth_deg",
        "session_id",
    }
    assert required_cols.issubset(set(rows[0].keys()))


@pytest.mark.tier1
def test_t1_f10_write_points_geojson_rfc7946_numeric_properties(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, write_merged_geojson = resolve_core_io()
    camp = build_collinear_walk(duration_s=240, fix_step_s=60, measure_step_s=10)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)
    result = invoke_merge(measures, positions, fields)

    pts_geojson = tmp_path / "points.geojson"
    count = write_merged_geojson(pts_geojson, result, layer_kind="points")
    assert count == 25
    fc = json.loads(pts_geojson.read_text(encoding="utf-8"))
    assert fc["type"] == "FeatureCollection"
    assert len(fc["features"]) == 25
    feat0 = fc["features"][0]
    assert feat0["geometry"]["type"] == "Point"
    lon, lat = feat0["geometry"]["coordinates"][:2]
    assert 7.0 <= lon <= 8.0 and 45.0 <= lat <= 46.0
    no2_val = feat0["properties"]["NO2 (ppb)"]
    assert isinstance(no2_val, (int, float)) and not isinstance(no2_val, bool)


@pytest.mark.tier1
def test_t1_f10_write_routes_geojson_linestring_segments(tmp_path: Path) -> None:
    load_measures_csv, load_positions_file, _, write_merged_geojson = resolve_core_io()
    camp = build_orthogonal_corner_turn(leg_seconds=120, fix_step_s=30, measure_step_s=10)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)
    result = invoke_merge(measures, positions, fields)

    routes_geojson = tmp_path / "routes.geojson"
    count = write_merged_geojson(routes_geojson, result, layer_kind="routes")
    assert count >= 1
    fc = json.loads(routes_geojson.read_text(encoding="utf-8"))
    assert len(fc["features"]) >= 1
    for feat in fc["features"]:
        assert feat["geometry"]["type"] == "LineString"
        assert len(feat["geometry"]["coordinates"]) >= 2
        props = feat["properties"]
        assert float(props["length_m"]) > 0.0
        assert float(props["duration_s"]) > 0.0
        assert "location_method" in props and "movement_mode" in props


@pytest.mark.tier1
def test_t1_f10_write_uncertainty_geojson_polygons(tmp_path: Path) -> None:
    ensure_qgis_app()
    from qgis.core import QgsVectorLayer

    load_measures_csv, load_positions_file, _, write_merged_geojson = resolve_core_io()
    camp = build_collinear_walk(duration_s=240, fix_step_s=60, measure_step_s=10)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)
    result = invoke_merge(measures, positions, fields)

    unc_geojson = tmp_path / "uncertainty.geojson"
    count = write_merged_geojson(unc_geojson, result, layer_kind="uncertainty")
    assert count > 0
    fc = json.loads(unc_geojson.read_text(encoding="utf-8"))
    assert len(fc["features"]) == count
    ring0 = fc["features"][0]["geometry"]["coordinates"][0]
    assert ring0[0] == ring0[-1]
    assert len(ring0) >= 16
    vl = QgsVectorLayer(str(unc_geojson), "unc", "ogr")
    assert vl.isValid() is True


@pytest.mark.tier1
def test_t1_f10_multilayer_geopackage_export_and_ogr_reload(tmp_path: Path, qgis_project) -> None:
    load_measures_csv, load_positions_file, _, _ = resolve_core_io()
    build_trajectory_layers, _ = resolve_cartography_api()

    camp = build_collinear_walk(duration_s=240, fix_step_s=60, measure_step_s=10)
    m_csv = write_plume_measures_csv(tmp_path / "m.csv", camp.measure_epochs)
    p_csv = write_plume_positions_csv(tmp_path / "p.csv", camp.sparse_fixes)
    measures, fields, _ = load_measures_csv(m_csv)
    positions = load_positions_file(p_csv)
    result = invoke_merge(measures, positions, fields)

    out_gpkg = tmp_path / "campaign.gpkg"
    build_trajectory_layers(
        result, qgis_project, gpkg_path=out_gpkg, target_field="NO2 (ppb)"
    )
    info = verify_gpkg(out_gpkg, expected_min_layers=5, require_embedded_styles=True)
    assert info["total_features"] >= 25
