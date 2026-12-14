# BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)

### *Scientific Spatio-Temporal Trajectory Refinement, Global Sidewalk & Directional Lane Map-Matching, and Empirically Calibrated Uncertainty Quantification for Wearable & Mobile Sensors in QGIS*

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25201600.svg)](https://doi.org/10.5281/zenodo.25201600)
[![CI](https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/actions/workflows/ci.yml/badge.svg)](https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/actions/workflows/ci.yml)
[![QGIS Official Plugin #7223](https://img.shields.io/badge/QGIS%20Plugin%20Repo-%237223%20Official-589632?logo=qgis&logoColor=white)](https://plugins.qgis.org/plugins/environmental_data_interpolator/)
[![QGIS 3.28+ & 4.x](https://img.shields.io/badge/QGIS-3.28%2B%20%26%204.x%20%7C%20Qt5%20%26%20Qt6-589632?logo=qgis&logoColor=white)](https://qgis.org)
[![License: GPL v3+](https://img.shields.io/badge/License-GPLv3%2B-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Release-v1.2.0-0A66C2.svg)](environmental_data_interpolator/metadata.txt)
[![ORCID](https://img.shields.io/badge/ORCID-0009--0001--7334--3069-A6CE39?logo=orcid&logoColor=white)](https://orcid.org/0009-0001-7334-3069)
[![Zero External Pip Dependencies](https://img.shields.io/badge/Dependencies-Stock%20PyQGIS%20Only-0f766e.svg)](#5-installation--quick-start)

> **Author:** **Behzad Chaharbakhsh** — [ORCID `0009-0001-7334-3069`](https://orcid.org/0009-0001-7334-3069) · *M.Sc. Student in Territorial, Urban, Environmental and Landscape Planning, Politecnico di Torino* (`b.chaharbakhsh@studenti.polito.it` · [LinkedIn](https://www.linkedin.com/in/behzad-chaharbakhsh))  
> **Official DOI (Zenodo):** [`10.5281/zenodo.25201600`](https://doi.org/10.5281/zenodo.25201600) · **Official QGIS Plugin Page:** [`plugins.qgis.org/plugins/environmental_data_interpolator`](https://plugins.qgis.org/plugins/environmental_data_interpolator/) · **Full Mathematical Monograph:** [`docs/METHODOLOGY.md`](docs/METHODOLOGY.md) · **Release ZIP:** [`dist/environmental_data_interpolator.zip`](dist/environmental_data_interpolator.zip)

---

## Abstract

Field campaigns deploying **wearable, portable, and citizen-science mobile sensors**—across **urban air quality** (NO₂, VOC, PM₁₀, PM₂.₅, PM₁, black carbon, CO₂), **urban microclimate & thermal comfort** (air temperature, relative humidity, radiant heat), **environmental acoustics**, and **personal exposure monitoring**—capture micro-scale spatial gradients that sparse fixed monitoring stations cannot resolve (Hasenfratz et al., 2015; Apte et al., 2017). Yet because most wearable and pocket sensors either lack survey-grade GNSS/IMU hardware or rely on duty-cycled smartphone location streams, high-cadence sensor measurements routinely outnumber valid GNSS fixes by 4×–10× while raw coordinates suffer from severe urban-canyon non-line-of-sight (NLOS) multipath reflections (Groves, 2011), 2-point cellular tower ping-pong latches, and prolonged indoor or underground dropouts. Naive preprocessing heuristics—wide-window nearest-timestamp snapping or unconstrained linear interpolation—project moving pedestrians inside building footprints, place walkers down the middle of vehicular traffic lanes, cut diagonally across city blocks during turns or metro blackouts, and fabricate multi-hour stationary exposure hotspots.

**BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)** (formerly *Environmental Data Interpolator by BCH*; package slug `environmental_data_interpolator`, **v1.2.0**, Official QGIS Plugin `#7223`) is an open-source, sensor-agnostic, zero-dependency **PyQGIS scientific framework** (`QGIS 3.28+`, Qt5 & Qt6 compatible) that formulates mobile sensor localization as a coupled spatio-temporal state-estimation, multi-modal street/sidewalk/lane/rail map-matching, and empirically calibrated uncertainty-quantification problem. Evaluated under **strictly out-of-fold** Leave-One-Out (`LOOCV`) and contiguous temporal block-holdout (`60 s`, `180 s`, `300 s`) cross-validation (Roberts et al., 2017) on (A) a 6.33-day metropolitan field campaign in **Turin and Collegno, Italy** (7,147 sensor records; 1,666 raw GNSS fixes) and (B) a controlled multi-turn urban street-grid network benchmark with known ground truth, the framework **reduces `LOOCV` median spatial error by 18.2%–20.0% relative to metric linear interpolation** (`16.43–16.80 m` vs. `20.53 m`) and **by 54.0%–55.0% relative to nearest-anchor matching** (`36.48 m`), cuts street-grid intersection **RMSE by 18.4%–21.2% vs. linear chords** under offline `qgis.analysis` HMM–Viterbi map-matching, and achieves **92.9%–94.8% out-of-fold empirical coverage** (`97.9%` on the street-grid benchmark) using prism-bounded empirically calibrated 95% uncertainty regions.

<p align="center">
  <img src="docs/figures/turin_publication_map.png" alt="Official v1.2.0 Publication Cartographic Output on the Turin and Collegno Mobile Sensing Campaign" width="96%"/>
  <br/>
  <em><b>Figure 1.</b> Automated publication layout (<code>QgsPrintLayout</code>, <code>EPSG:32632</code> UTM Zone 32N) generated by <b>EDI v1.2.0</b> on the 6.33-day Turin &amp; Collegno campaign, showing OpenStreetMap street/rail network-locked trajectories with bearing-rotated directional arrows, pairwise-disjoint <i>Stationary Dwell Hubs &amp; Street Corridors</i>, compact <code>Stay 1..5</code> badges indexed in the side-legend <code>STAY-HUB INDEX</code>, temporal sparkline, and leak-free cross-validation diagnostics.</em>
</p>

<p align="center">
  <img src="docs/figures/street_sidewalk_and_lane_refinement.png" alt="Street-Level 1:1,700 Comparison: Raw Unrefined GPS in Buildings vs. v1.2.0 Physical Sidewalk Separation" width="96%"/>
  <br/>
  <em><b>Figure 2.</b> True-scale street-level macro comparison (<code>1:1,700</code>, Via Madama Cristina &amp; Via Caluso, Turin). <b>Left:</b> Unrefined raw GNSS fixes and unconstrained chords scatter across building footprints and straddle vehicular asphalt. <b>Right:</b> <b>EDI v1.2.0</b> peels multipath spikes and locks outbound and return pedestrian legs onto physical opposite sidewalks (<code>±3.6–4.2 m</code>) with zero building crossings.</em>
</p>

<p align="center">
  <img src="docs/figures/qgis_dock_workspace.png" alt="Interactive v1.2.0 6-Tab QGIS DockWidget Workspace" width="96%"/>
  <br/>
  <em><b>Figure 3.</b> Modular <b>v1.2.0</b> 6-tab QGIS DockWidget workspace in Night Mapping theme: <b>Merge</b> tab (left) with Smart AutoPilot, Auto OpenStreetMap Streets, live dual-stage progress bars, top-positioned Cross-Validation Accuracy Card, and <code>[Run #1]</code> active-method provenance tables; <b>Charts</b> tab (right) displaying the interactive 4-Zone Kinematics Speed &amp; Multipath Spike Audit.</em>
</p>

---

## 1. Literature Review & Theoretical Foundations

The mathematical architecture of **EDI v1.2.0** synthesizes and extends five intersecting bodies of GIScience, navigation, and mobile sensing literature:

1. **Opportunistic Mobile Environmental Sensing & Localization Bias**: High-resolution mobile campaigns on public transit (Hasenfratz et al., 2015), street-view fleets (Apte et al., 2017), and personal wearable cohorts demonstrated that urban pollutant and microclimate fields vary by up to 5×–8× within a single city block. Unlike roof-mounted 1 Hz survey GNSS receivers, wearable and smartphone-paired loggers produce asynchronous streams ($`N_m \gg N_p`$) where naive nearest-fix snapping misallocates transient micro-plumes onto stale street corners or indoor building centroids.
2. **Time-Geography & Space-Time Prisms (STP)**: Hägerstrand (1970) formalized the physical reachability envelope between consecutive anchors $`(\mathbf{p}_i, t_i)`$ and $`(\mathbf{p}_{i+1}, t_{i+1})`$ under mode-specific maximum velocity $`v_{\max}`$. Operationalized in GIS by Miller (1991) and extended to road networks by Kuijpers & Othman (2009), Space-Time Prisms separate physically bridgeable movement intervals from unbridgeable multi-hour indoor or underground GNSS blackouts.
3. **Stay-Point Detection, Urban NLOS Multipath & Cellular Latch Peeling**: Human mobility alternates between stationary *stay hubs* and active *transit legs* (Li et al., 2008; Zheng, 2015). In dense street canyons, specular NLOS reflections off building facades (Groves, 2011) and OS cellular/Wi-Fi fallback induce 50–400 m single-point spikes, 2-fix cellular ping-pong plateaus, and repeated cell-tower centroid latches—motivating multi-pass kinematic spike peeling prior to variance-weighted **Huber (1964) M-estimator** IRLS stay-hub clustering.
4. **Corner-Damped Monotone Splines & Fixed-Interval Kalman–RTS Smoothing**: Kinematic interpolation (Long, 2016) models continuous velocities across sparse anchors, yet standard cubic splines suffer Runge-type corner overshoot into corner buildings at 90° turns. Coupling **Fritsch & Carlson's (1980) Monotone Piecewise Cubic Hermite (`PCHIP`)** tangents with squared cosine turn damping eliminates overshoot, while **Rauch–Tung–Striebel (`RTS`) fixed-interval Kalman smoothing** (Rauch et al., 1965; Bar-Shalom et al., 2001) yields minimum-mean-square-error state trajectories weighted by heterogeneous GNSS horizontal accuracy $`\sigma_k`$.
5. **Multi-Modal Sidewalk/Lane/Rail HMM Map-Matching & Calibrated Uncertainty**: Under noisy, sparse (30–180 s) GNSS fixes, geometric point-to-line snapping fails at intersections; **Newson & Krumm (2009)** resolved topological ambiguity via global **Hidden Markov Model (`HMM`) Viterbi** decoding. **EDI v1.2.0** extends HMM map-matching from road centerlines to **mode- and jurisdiction-specific physical micro-corridors** (right/left-hand sidewalks, legal cycling lanes, directional vehicular lanes, surface tram/rail tracks, and underground subway tunnels), while bounding mid-gap diffusion via **Brownian Bridge Movement Models** (Horne et al., 2007) scaled by empirical order statistics (Lei et al., 2018).

---

## 2. Methodological Architecture & Six-Stage Scientific Pipeline

Full derivations are documented in [`docs/METHODOLOGY.md`](docs/METHODOLOGY.md). Table 1 summarizes the end-to-end `v1.2.0` pipeline:

| Stage | Literature Foundation | Scientific Advancement in `v1.2.0` |
|---|---|---|
| **Stage 0: Schema-Adaptive Hygiene & Scoping** | Precision-weighted sensor fusion | Sensor-agnostic CSV + GPX/KML/KMZ/GeoJSON ingestion, pagination deduplication, UTC normalization, circular inverse-variance co-timestamp GNSS fusion ($`\hat{\sigma} = (\sum_j \sigma_j^{-2})^{-1/2}`$), multi-campaign temporal window scoping, and firmware sentinel (`AQI = 0` on missing-PM) masking. |
| **Stage 1: Ellipsoidal Geodesy & Traffic Handedness** | Karney (2013) WGS84 geodesics | Exact WGS84 ellipsoidal distances/bearings (`QgsDistanceArea`), automatic regional UTM / Norway-Svalbard / polar-safe Transverse Mercator (`+proj=tmerc`) metric projection $`(E, N)`$, and global Right-Hand / Left-Hand Traffic (`RHT` / `LHT`) jurisdiction detection (`detect_traffic_hand`). |
| **Stage 2: Multi-Pass Multipath & Cellular Gate** | Groves (2011) urban NLOS analysis | Iterative kinematic detour-ratio ($`\eta_k < 0.30`$), hairpin turning-angle ($`\cos\theta_k < -0.5`$), 2-fix cellular ping-pong plateau, and repeated cell-tower latch peeling while preserving high-speed surface rail legs. |
| **Stage 3: Smart AutoPilot & 5-Regime Prism** | Hägerstrand (1970); Li et al. (2008); Huber (1964) | Cadence-adaptive **Smart AutoPilot** + inverse-variance **Huber IRLS stay-hub clustering** ($`\delta_H = 1.345`$) feeding a 5-regime Space-Time Prism (`exact_match`, `dwell_hold`, `transit_interpolated`, `boundary_hold`, `unresolved_gap`). |
| **Stage 4: Multi-Modal Sidewalk/Lane/Rail Reconstructors** | Fritsch & Carlson (1980); Rauch et al. (1965); Newson & Krumm (2009) | **(a)** `turn_damped_pchip` ($`\alpha_k = \max(0, \cos\theta_k)^2`$) with zero-velocity stay-hub ramps; **(b)** Joseph-stabilized 4-state `kalman_rts` smoother; **(c)** **PyQGIS `qgis.analysis` HMM–Viterbi** matcher with trajectory-tube Overpass corridor downloading (`>74%` area reduction), per-edge sidewalk/lane lateral offsets, `hmm_rail_surface` vs. `hmm_rail_underground` separation, indoor mall-corridor exclusion, and unrouted underground blackout suppression. |
| **Stage 5: Calibrated Uncertainty & 6-Column Provenance** | Horne et al. (2007); Kuijpers & Othman (2009); Lei et al. (2018) | Anisotropic along-/cross-track Brownian-bridge covariance scaled by mode-stratified order statistics ($`\lceil 0.95(n_m+1)\rceil / n_m`$, Rayleigh shrinkage for $`n_m < 20`$), truncated by $`R_{\mathrm{STP}}(t)`$, regime-calibrated exponential `confidence_score` (`0..100`), and 6-column per-record refinement provenance. |

### Key Governing Equations

**1. Turn-Damped Monotone Cubic Hermite Tangent Attenuation (`turn_damped_pchip`):**

```math
\mathbf{d}_k = \max(0, \cos\theta_k)^2 \,\mathbf{d}_k^{\mathrm{FC}}, \qquad \cos\theta_k = \frac{(\mathbf{p}_k - \mathbf{p}_{k-1})^\top (\mathbf{p}_{k+1} - \mathbf{p}_k)}{\lVert \mathbf{p}_k - \mathbf{p}_{k-1}\rVert_2\,\lVert \mathbf{p}_{k+1} - \mathbf{p}_k\rVert_2}
```

**2. Global HMM–Viterbi Map-Matching Emission & Transition Log-Likelihoods (`offline_hmm_network`):**

```math
\log P(\mathbf{z}_k \mid c_{k,r}) = -\frac{1}{2}\left(\frac{d_\perp(\mathbf{z}_k, c_{k,r})}{\sigma_z}\right)^2, \qquad \log P(c_{k-1,q} \to c_{k,r}) = -\frac{1}{\beta}\,\bigl|d_{\mathrm{net}}(c_{k-1,q}, c_{k,r}) - d_{\mathrm{geo}}(\mathbf{z}_{k-1}, \mathbf{z}_k)\bigr|
```

**3. Per-Edge Sidewalk & Jurisdiction-Aware Directional Lane Lateral Offset (`v1.2.0`):**

```math
\mathbf{p}_{\perp}(s) = \mathbf{p}_{\mathrm{center}}(s) + \Delta_{\perp}(e, m, h)\,\mathbf{n}_{\mathrm{left}}(s), \qquad \Delta_{\perp}(e, m, h) = s_{\mathrm{dir}}(e, m, h)\cdot w_{\perp}\bigl(\mathrm{class}(e), m\bigr)
```

where $`h \in \{\mathrm{RHT}, \mathrm{LHT}\}`$ is the local traffic handedness ($`s_{\mathrm{legal}} = -1`$ for `RHT`, $`+1`$ for `LHT` in GEOS left-normal coordinates), $`w_{\perp}`$ maps OSM highway hierarchy and travel mode $`m \in \{\text{walking}, \text{cycling}, \text{driving}, \text{rail}\}`$ to physical corridor half-widths (e.g., `±3.60–5.40 m` sidewalks, `±2.35–3.70 m` bike lanes, `±1.65–2.00 m` vehicular lanes, `0.0 m` rail tracks), and $`s_{\mathrm{dir}}(e, m, h)`$ honors explicit per-edge OpenStreetMap `sidewalk=left|right|both|no`, `oneway`, and contraflow `oneway:bicycle=no` tags without averaging opposite signs across multi-edge legs.

**4. Anisotropic Brownian-Bridge Variance & Prism-Bounded Empirically Calibrated $`R_{95}`$:**

```math
\sigma_{\parallel,0}^2(t) = (1-\tau)^2\sigma_i^2 + \tau^2\sigma_{i+1}^2 + D_\parallel(m)\,\Delta t\,\tau(1-\tau), \qquad R_{95}(t) = \min\!\Bigl(R_{\mathrm{STP}}(t),\; \hat{q}_{0.95}^{(m)}\sqrt{\sigma_{\parallel,0}^2(t) + \sigma_{\perp,0}^2(t)}\Bigr)
```

> **Statistical Note on Autocorrelation & Prism Truncation:** Standard distribution-free split conformal coverage theorems (Lei et al., 2018) assume exchangeable residuals without post-hoc truncation. Because sequential GNSS residuals exhibit temporal autocorrelation and $`R_{95}(t)`$ is physically bounded above by $`R_{\mathrm{STP}}(t)`$, the resulting ellipses represent **empirically calibrated, prism-bounded 95% uncertainty regions**, verified out-of-fold below.

### Scientific Refinement Provenance Schema (`v1.2.0` CSV & GeoPackage Exports)

To guarantee full auditability for peer-reviewed publications, **EDI v1.2.0** preserves both the original unrefined GNSS observation and the refined mathematical state on every exported sensor record:

| Exported Provenance Column | Scientific Meaning |
|---|---|
| `raw_latitude`, `raw_longitude` | Original nearest unrefined GNSS fix coordinates prior to multipath peeling, stay-hub IRLS, or sidewalk/lane map-matching. |
| `raw_gps_accuracy_m` | Reported horizontal dilution / accuracy radius $`\sigma_k`$ (`m`) of the raw GNSS observation. |
| `refinement_shift_m` | Exact WGS84 ellipsoidal displacement (`m`) between the raw GNSS coordinate and the scientifically refined sensor location. |
| `refinement_status` | Canonical spatial refinement state (`Sidewalk_Network_Locked`, `Cycle_Lane_Network_Locked`, `Traffic_Lane_Network_Locked`, `Surface_Rail_Corridor_Locked`, `Stay_Hub_Centroid`, `Direct_GNSS_Street_Refined`, `Kinematic_Trajectory_Interpolated`, `Suppressed_Underground_Tunnel`, `Unresolved_Long_Gap`). |
| `scientific_method` | Human-readable mathematical reconstructor (`Viterbi HMM + Dijkstra Street/Sidewalk Map-Matching`, `Viterbi HMM Surface Rail/Tram Corridor Matching`, `Huber M-Estimator Robust Stay-Hub Centroid`, `Constant-Velocity Kalman Filter + RTS Smoother`, `Turn-Damped C1 Geodesic Hermite (PCHIP)`, etc.). |

---

## 3. Leak-Free Empirical Validation & Dual-Baseline Benchmarks

To prevent preprocessing leakage on autocorrelated trajectories (Roberts et al., 2017), **every stage of `CrossValidator.evaluate`**—multipath outlier peeling, Huber IRLS stay-point clustering, session segmentation, curve/network fitting, and contiguous-block quantile calibration—executes **strictly out-of-fold on training anchors only** ($`\mathcal{P}_{\mathrm{train}} = \mathcal{P} \setminus \mathcal{P}_{\mathrm{holdout}}`$). Performance is reported side-by-side against **both** metric `linear_baseline` and `nearest_anchor` across two complementary benchmarks:

<p align="center">
  <img src="docs/figures/cv_benchmark_comparison.png" alt="Spatial Cross-Validation Benchmark Across LOOCV and Contiguous GNSS Blackouts" width="94%"/>
  <br/>
  <em><b>Figure 4.</b> Strictly out-of-fold spatial cross-validation benchmark on the Turin &amp; Collegno metropolitan campaign across point holdouts (<code>loocv</code>) and contiguous urban GNSS blackouts (<code>60 s</code>, <code>180 s</code>, <code>300 s</code>), comparing proposed kinematic and state-space reconstructors against both <code>linear_baseline</code> and <code>nearest_anchor</code>.</em>
</p>

### Benchmark A — Real-World Metropolitan Field Campaign (Turin & Collegno, Italy; Free-Space GNSS Only)
*Dataset:* `EPSG:32632`; 7,147 deduplicated Plume Labs Flow 2 records; 1,666 raw smartphone GNSS fixes (no external road-network layer supplied, isolating pure free-space kinematic & stay-point performance).

| Holdout Protocol | N | Method | Mean (m) | Median (m) | P90 (m) | RMSE (m) | Median Δ vs. `linear_baseline` | Median Δ vs. `nearest_anchor` | Empirical 95% Cov. |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| **Leave-One-Out (`loocv`)** | 1,154 | `kalman_rts` | 37.81 | **16.43** | 79.08 | 95.12 | **-19.97%** | **-54.96%** | **93.8%** |
| **Leave-One-Out (`loocv`)** | 1,154 | `turn_damped_pchip` | **37.62** | **16.67** | **74.48** | 94.88 | **-18.80%** | **-54.29%** | **93.9%** |
| **Leave-One-Out (`loocv`)** | 1,154 | `auto_hybrid` | 37.67 | **16.80** | **74.48** | **94.86** | **-18.17%** | **-53.95%** | **93.9%** |
| **Leave-One-Out (`loocv`)** | 1,154 | `linear_baseline` | 39.34 | 20.53 | 74.61 | 95.63 | baseline | -43.71% | 67.2% |
| **Leave-One-Out (`loocv`)** | 1,154 | `nearest_anchor` | 69.38 | 36.48 | 115.38 | 155.81 | +77.69% | baseline | 8.0% |
| **Contiguous `60 s` Blackout** | 801 | `auto_hybrid` | **53.86** | 29.62 | 121.69 | **107.50** | **-7.12%** | **-48.27%** | **93.5%** |
| **Contiguous `60 s` Blackout** | 801 | `kalman_rts` | 54.00 | **29.61** | **116.25** | 109.13 | **-7.15%** | **-48.28%** | **92.9%** |
| **Contiguous `60 s` Blackout** | 801 | `linear_baseline` | 54.53 | 31.89 | 116.60 | 108.40 | baseline | -44.30% | 66.8% |
| **Contiguous `60 s` Blackout** | 801 | `nearest_anchor` | 101.45 | 57.26 | 212.11 | 197.90 | +79.55% | baseline | 10.0% |
| **Contiguous `180 s` Blackout** | 918 | `auto_hybrid` | **87.68** | **44.65** | 187.81 | 165.18 | **-0.93%** | **-41.65%** | **94.8%** |
| **Contiguous `180 s` Blackout** | 918 | `linear_baseline` | 88.13 | 45.07 | 184.81 | **164.99** | baseline | -41.11% | 73.6% |
| **Contiguous `180 s` Blackout** | 918 | `nearest_anchor` | 156.37 | 76.53 | 364.02 | 277.17 | +69.80% | baseline | 13.7% |
| **Contiguous `300 s` Blackout** | 968 | `kalman_rts` | **126.37** | **61.82** | 296.68 | **247.73** | **-3.24%** | **-22.32%** | **94.0%** |
| **Contiguous `300 s` Blackout** | 968 | `linear_baseline` | 128.18 | 63.89 | 297.06 | 248.40 | baseline | -19.72% | 69.2% |
| **Contiguous `300 s` Blackout** | 968 | `nearest_anchor` | 155.81 | 79.58 | 352.49 | 293.16 | +24.56% | baseline | 17.9% |

### Benchmark B — Controlled Multi-Turn Urban Street-Grid Campaign (`qgis.analysis` Road Network Supplied)
*Dataset:* 120 m European urban street grid (`45.4642°N, 9.1900°E`, `EPSG:32632`), 18 intersection turns (`90°`), `30 s` GNSS sampling (`3.0 m` per-axis Gaussian noise, `4.5 m` reported accuracy), evaluating offline HMM–Viterbi map-matching (`offline_hmm_network`) when local street geometry is available:

| Holdout Protocol | N | Method | Mean (m) | Median (m) | P90 (m) | RMSE (m) | RMSE Δ vs. `linear_baseline` | Empirical 95% Cov. |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| **Street-Grid `loocv`** | 47 | `offline_hmm_network` | **15.29** | **7.49** | 37.60 | 21.13 | **-18.39%** | **97.9%** |
| **Street-Grid `loocv`** | 47 | `kalman_rts` | 15.69 | 7.55 | **34.04** | **20.41** | **-21.17%** | **97.9%** |
| **Street-Grid `loocv`** | 47 | `turn_damped_pchip` | 17.96 | 7.62 | 41.46 | 24.41 | -5.72% | **97.9%** |
| **Street-Grid `loocv`** | 47 | `linear_baseline` | 18.89 | 7.53 | 44.07 | 25.89 | baseline | 61.7% |
| **Street-Grid `loocv`** | 47 | `nearest_anchor` | 59.59 | 59.19 | 65.86 | 59.73 | +130.71% | 0.0% |

**Critical Interpretation of Accuracy & Tail Behavior:**
1. **Where Kinematic & Street-Network Models Excel vs. Linear Chords**: Under `loocv` and `60 s` blackouts, `kalman_rts`, `turn_damped_pchip`, and `auto_hybrid` reduce median error by **18.2%–20.0%** (`loocv`) and **7.1%** (`block_60s`) over metric `linear_baseline` through inverse-variance Huber dwell-cluster locking and smooth acceleration/turn modeling. When street-network geometry is supplied (Benchmark B, or automatically fetched via **EDI v1.2.0**'s trajectory-tube Overpass downloader), `offline_hmm_network` cuts **Mean and RMSE by 18%–21%** vs. `linear_baseline` while locking trajectories onto physical sidewalks, legal lanes, and surface tracks (`P90 = 34.0–37.6 m` vs. `44.1 m`).
2. **Why Free-Space `RMSE` Exceeds `Median` on Multi-Minute Blackouts**: In Benchmark A (`RMSE ≈ 95 m` vs. `Median = 16.4 m` in `loocv`), `RMSE` is dominated by squared errors on a small tail (<5%) of abrupt non-stationary urban accelerations and underground metro transitions where no road network constrains the trajectory. Over `180 s–300 s` free-space blackouts without street-network topology, unobserved intermediate turns render any purely kinematic bridge close to the geodesic chord in point error—making **calibrated uncertainty quantification essential**: uncalibrated `linear_baseline` under-covers true positions (`66.8%–73.6%`), whereas prism-bounded calibration sustains **92.9%–94.8%** empirical coverage.

<p align="center">
  <img src="docs/figures/pollutant_timeseries_who.png" alt="High-Cadence NO2 Concentration Profile with WHO 2021 24-h Reference" width="96%"/>
  <br/>
  <img src="docs/figures/kinematics_4zone_profile.png" alt="4-Zone Readable Trajectory Kinematics and Peeled Multipath Audit" width="48%"/>
  <img src="docs/figures/uncertainty_and_regimes.png" alt="Empirically Calibrated 95% Positional Uncertainty and Confidence Diagnostics" width="48%"/>
  <br/>
  <em><b>Figure 5.</b> Diagnostic analytics suite in <b>EDI v1.2.0</b>: <b>Top:</b> Spike-preserving NO<sub>2</sub> (ppb) temporal exposure profile with gap-aware continuity breaks, 5-regime strip, and WHO (2021) 24-hour reference threshold (<code>13.3 ppb</code>). <b>Bottom-Left:</b> 4-Zone Trajectory Kinematics &amp; Multipath Audit separating <i>Walk / Stay</i>, <i>Cycling</i>, <i>Urban Driving</i>, and <i>Rail / Rapid Transit</i> regimes alongside peeled NLOS/cellular spikes. <b>Bottom-Right:</b> Empirically calibrated, prism-bounded <i>R</i><sub>95</sub> uncertainty radius and regime-calibrated positional confidence score.</em>
</p>

---

## 4. Cartographic Visualization, Embedded GeoPackage Persistence & Privacy Posture

- **Coordinated 6-Layer Hierarchy & Self-Contained Embedded `.gpkg` Projects (`cartography/layers.py`, `symbology.py`)**: Automatically constructs and styles *Sensor Measurements — Active Field*, *Raw GPS* (unchecked by default so unrefined building-bounce points remain hidden unless inspected), *Directional Trajectory Segments* (bearing-rotated movement arrows), *95% Positional Uncertainty Ellipses* (strictly disjoint core/extended confidence tiers), *Urban Exposure Surface* (pairwise-disjoint *Stationary Dwell Hubs & Street Corridors* `dwell_hubs` or *Spatial Hex Grid* `hex_grid`), and *Reference Tracks*, embedding the complete QGIS project XML (`qgis_projects`) + default `layer_styles` directly inside `.gpkg` bundles for single-file scientific sharing.
- **Privacy-Aware Routing & Trajectory-Tube Overpass Caching (`core/routing.py`, `core/osm_fetcher.py`, `gui/tabs/merge_tab.py`)**: All core processing and `offline_hmm_network` map-matching run **100% locally** inside QGIS (`qgis.analysis`). Automatic OpenStreetMap corridor downloading queries only coarse trajectory-tube bounding boxes (`>74%` smaller than full-trip bounding boxes) via `QgsNetworkAccessManager` with local disk caching and offline fallback, while opt-in `online_osrm_network` routing is disabled by default behind an explicit coordinate-privacy disclosure.
- **Policy-Compliant Basemap Engine (`cartography/basemaps.py`)**: 9 verified presets including street-level OpenStreetMap *Positron Light* & *Dark Matter* rendered via native QGIS raster filter pipelines (`QgsHueSaturationFilter` / `QgsBrightnessContrastFilter`, zero API keys or watermarks), Esri Canvas/Topo/Imagery, OpenTopoMap, and a 100% offline coordinate graticule.
- **GEOS-Clipped Vector Print Composer & Multi-Map Diagnostic ZIP (`cartography/print_layout.py`)**: Exports publication-ready **A4 / A3** vector PDF, dual GEOS- + `<clipPath>`-clipped vector SVG (zero out-of-frame polyline bleed across Qt, Inkscape, Illustrator, and web renderers), 300-DPI PNG, and complete Multi-Map `.zip` suites (including temporal sparklines on every plate, compact `Stay N` side-legend indices, and 4 diagnostic plates: *Raw GPS vs. Refined Confidence*, *Sampling Regime*, *Travel Mobility Mode*, and *Reconstruction Method*).
- **Dual-Backend Scientific Charts & HTML5 Report (`analytics/`)**: 6 diagnostic chart types (including 4-zone readable kinematics and physical `1:1` vector branding) across 6 themes (including colorblind-safe Okabe–Ito *Journal Publication*) backed by object-oriented `matplotlib` + a zero-dependency pure-Qt `QPainter`/`QSvgGenerator` engine, plus standalone zero-external-URL offline HTML5 scientific reports with GNSS refinement shift KPIs and Stay-Hub schedules.
- **Native QGIS Processing Toolbox & Qt5/Qt6 Compatibility (`processing/`, `cartography/compat.py`)**: Exposes `reconstruct_trajectory`, `cross_validate_trajectory`, and `export_publication_outputs` for Graphical Modeler, Batch Processing, and headless `qgis_process` workflows across both **Qt5 (`QGIS 3.28+`)** and **Qt6** builds.

```text
BCH-Wearable-Sensor-GNSS-Refiner/
├── .github/workflows/ci.yml           # Automated Ubuntu 24.04 PyQGIS CI (Flake8, plugins.qgis.org QA & pytest)
├── environmental_data_interpolator/   # Official PEP-8 QGIS plugin package (v1.2.0, #7223)
│   ├── core/                          # WGS84 geodesy, multipath/cellular peeling, IRLS stay-hubs, PCHIP, Kalman-RTS, global sidewalk/lane/rail HMM, OOF CV
│   ├── cartography/                   # 6-layer embedded GeoPackage projects, WHO/AQI symbology, basemaps, GEOS-clipped A4/A3 vector composer
│   ├── analytics/                     # Dual-backend 4-zone scientific chart engine & standalone HTML5 report generator
│   ├── processing/                    # Native QGIS Processing Toolbox provider & 3 headless/batch algorithms
│   ├── gui/                           # Modular 6-tab QDockWidget, dual-stage progress & one-click BibTeX/APA citation tools
│   ├── assets/                        # Vector SVG & 128x128 raster icons
│   └── sample/                        # Real-world Turin & Collegno mobile sensing campaign dataset (CSV & KML)
├── dist/                              # Deterministic plugins.qgis.org-compliant release archive (.zip)
├── docs/                              # Full mathematical monograph (METHODOLOGY.md) & v1.2.0 empirical figures
├── scripts/                           # Reproducible packager & 7-stage plugins.qgis.org security/QA validator
├── tests/                             # 171-test M1-M6 PyQGIS unit, cartography, processing, GUI & 74-rule Bandit security suite
└── e2e_tests/                         # 4-tier headless PyQGIS black-box acceptance suite
```

---

## 5. Installation & Quick Start

### Option 1 — Install Directly Inside QGIS (Official QGIS Plugin Repository — Recommended)
1. Open **QGIS Desktop** (`3.28` or newer) → **Plugins → Manage and Install Plugins… → All**.
2. Search for **`BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)`** or **`Environmental Data Interpolator`** (Official Plugin [`#7223`](https://plugins.qgis.org/plugins/environmental_data_interpolator/)) and click **Install Plugin**.
3. Launch via **Vector → BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)** (or the main toolbar icon), click **Load Sample Data** in the **Input** tab, and click **Run Merge** / **Run Cross-Validation** in the **Merge** tab.

### Option 2 — Install from GitHub Release ZIP (Offline / Latest Release Builds)
1. Download [`dist/environmental_data_interpolator.zip`](dist/environmental_data_interpolator.zip) from this repository (or the latest **`v1.2.0`** GitHub Release).
2. Open **QGIS Desktop** (`3.28` or newer) → **Plugins → Manage and Install Plugins… → Install from ZIP**, select `environmental_data_interpolator.zip`, and click **Install Plugin**.

### Option 3 — Development / Profile Installation from Source
Copy the [`environmental_data_interpolator/`](environmental_data_interpolator) package folder into your active QGIS profile plugins directory (`<QGIS_profile>/python/plugins/environmental_data_interpolator`), restart QGIS, and enable the plugin under **Plugins → Manage and Install Plugins… → Installed**.

### Reproducible Packaging & Automated Test Suite
```bash
# Build deterministic plugin archive & run the 7-stage plugins.qgis.org compliance validator
python3 -B scripts/package_plugin.py --output dist/environmental_data_interpolator.zip
xvfb-run -a python3 -B scripts/validate_qgis_repo_compliance.py dist/environmental_data_interpolator.zip --offline

# Execute headless PyQGIS M1-M6 unit & integration test suites (171 tests)
xvfb-run -a python3 -B -m pytest tests --basetemp="$HOME/.cache/edi_pytest" -q
```

---

## 6. Citation

If this software or methodology contributes to an academic publication, thesis, technical report, or lecture, please cite:

> Chaharbakhsh, B. (2026). *BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)* (Version 1.2.0) [QGIS Plugin #7223]. ORCID: https://orcid.org/0009-0001-7334-3069. Official QGIS Plugin Repository & GitHub: https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner

```bibtex
@software{chaharbakhsh_2026_bch_gnss_refiner,
  author    = {Chaharbakhsh, Behzad},
  title     = {{BCH Wearable \& Mobile Sensor GPS/GNSS Scientific Refiner (EDI)}},
  version   = {1.2.0},
  year      = {2026},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.25201600},
  url       = {https://doi.org/10.5281/zenodo.25201600},
  note      = {Official QGIS Plugin \#7223; ORCID: 0009-0001-7334-3069; https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner}
}
```

Machine-readable citation metadata is available in [`CITATION.cff`](CITATION.cff) (supported natively via GitHub's *Cite this repository* button and via one-click **Copy BibTeX** / **Copy APA** buttons in the plugin's **Info** tab).

---

## 7. References

1. **Apte, J. S., Messier, K. P., Gani, S., Brauer, M., Kirchstetter, T. W., Lunden, M. M., Marshall, J. D., Portier, C. J., Vermeulen, R. C. H., & Hamburg, S. P.** (2017). High-resolution air pollution mapping with Google Street View cars: Exploiting big data. *Environmental Science & Technology*, 51(12), 6999–7008. https://pubmed.ncbi.nlm.nih.gov/28578585/
2. **Bar-Shalom, Y., Li, X. R., & Kirubarajan, T.** (2001). *Estimation with Applications to Tracking and Navigation: Theory, Algorithms, and Software*. John Wiley & Sons.
3. **Fritsch, F. N., & Carlson, R. E.** (1980). Monotone piecewise cubic interpolation. *SIAM Journal on Numerical Analysis*, 17(2), 238–246. https://doi.org/10.1137/0717021
4. **Groves, P. D.** (2011). Shadow matching: A new GNSS positioning technique for urban canyons. *The Journal of Navigation*, 64(3), 417–430.
5. **Hägerstrand, T.** (1970). What about people in regional science? *Papers of the Regional Science Association*, 24(1), 7–21.
6. **Hasenfratz, D., Saukh, O., Walser, C., Hueglin, C., Fierz, M., Arn, T., Beutel, J., & Thiele, L.** (2015). Deriving high-resolution urban air pollution maps using mobile sensor nodes. *Pervasive and Mobile Computing*, 16(Part B), 268–285.
7. **Horne, J. S., Garton, E. O., Krone, S. M., & Lewis, J. S.** (2007). Analyzing animal movements using Brownian bridges. *Ecology*, 88(9), 2354–2363. https://doi.org/10.1890/06-0957.1
8. **Huber, P. J.** (1964). Robust estimation of a location parameter. *The Annals of Mathematical Statistics*, 35(1), 73–101.
9. **Karney, C. F. F.** (2013). Algorithms for geodesics. *Journal of Geodesy*, 87(1), 43–55. https://doi.org/10.1007/s00190-012-0578-z
10. **Kuijpers, B., & Othman, W.** (2009). Modeling uncertainty of moving objects on road networks via space–time prisms. *International Journal of Geographical Information Science*, 23(9), 1095–1117. https://doi.org/10.1080/13658810802097485
11. **Lei, J., G'Sell, M., Rinaldo, A., Tibshirani, R. J., & Wasserman, L.** (2018). Distribution-free predictive inference for regression. *Journal of the American Statistical Association*, 113(523), 1094–1111. https://doi.org/10.1080/01621459.2017.1307116
12. **Li, Q., Zheng, Y., Xie, X., Chen, Y., Liu, W., & Ma, W.-Y.** (2008). Mining user similarity based on location history. In *Proceedings of the 16th ACM SIGSPATIAL International Conference on Advances in Geographic Information Systems (GIS '08)* (Article 34, pp. 1–10). ACM. https://doi.org/10.1145/1463434.1463477
13. **Long, J. A.** (2016). Kinematic interpolation of movement data. *International Journal of Geographical Information Science*, 30(5), 854–868. https://doi.org/10.1080/13658816.2015.1081909
14. **Miller, H. J.** (1991). Modelling accessibility using space-time prism concepts within geographical information systems. *International Journal of Geographical Information Systems*, 5(3), 287–301.
15. **Newson, P., & Krumm, J.** (2009). Hidden Markov map matching through noise and sparseness. In *Proceedings of the 17th ACM SIGSPATIAL International Conference on Advances in Geographic Information Systems (GIS '09)* (pp. 336–343). ACM.
16. **Okabe, M., & Ito, K.** (2008). *Color Universal Design (CUD): How to make figures and presentations that are friendly to colorblind people*. J*Fly Data Depository.
17. **Rauch, H. E., Tung, F., & Striebel, C. T.** (1965). Maximum likelihood estimates of linear dynamic systems. *AIAA Journal*, 3(8), 1445–1450.
18. **Roberts, D. R., Bahn, V., Ciuti, S., Boyce, M. S., Elith, J., Guillera-Arroita, G., ... & Dormann, C. F.** (2017). Cross-validation strategies for data with temporal, spatial, hierarchical, or phylogenetic structure. *Ecography*, 40(8), 913–929.
19. **World Health Organization.** (2021). *WHO Global Air Quality Guidelines: Particulate Matter (PM₂.₅ and PM₁₀), Ozone, Nitrogen Dioxide, Sulfur Dioxide and Carbon Monoxide*. Geneva: World Health Organization.
20. **Zheng, Y.** (2015). Trajectory data mining: An overview. *ACM Transactions on Intelligent Systems and Technology*, 6(3), Article 29, 1–41.

---

## Developer & License

- **Developer:** **Behzad Chaharbakhsh** — [ORCID `0009-0001-7334-3069`](https://orcid.org/0009-0001-7334-3069) · *M.Sc. Student in Territorial, Urban, Environmental and Landscape Planning, Politecnico di Torino (Turin, Italy)* (`b.chaharbakhsh@studenti.polito.it` · [GitHub](https://github.com/Behzad-Chaharbakhsh) · [LinkedIn](https://www.linkedin.com/in/behzad-chaharbakhsh))
- **License:** Copyright (C) 2026 Behzad Chaharbakhsh. Released under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [`LICENSE`](LICENSE) for full terms. *Disclaimer: This is an independent open-source software project developed solely by Behzad Chaharbakhsh in a personal capacity, without official institutional affiliation with, sponsorship from, or endorsement by Politecnico di Torino or any other organization.*
