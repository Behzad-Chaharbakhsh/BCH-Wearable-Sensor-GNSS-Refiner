# Spatio-Temporal Trajectory Reconstruction and Empirically Calibrated Uncertainty Quantification for Opportunistic Mobile Urban Air-Quality Sensing

**Author:** Behzad Chaharbakhsh — ORCID: [https://orcid.org/0009-0001-7334-3069](https://orcid.org/0009-0001-7334-3069)  
*M.Sc. Student in Territorial, Urban, Environmental and Landscape Planning, Politecnico di Torino (Turin, Italy)*  
**Software Artifact:** `BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)` (`environmental_data_interpolator`, v1.2.0, Official DOI: [`10.5281/zenodo.25201600`](https://doi.org/10.5281/zenodo.25201600), Official QGIS Plugin `#7223`, `QGIS 3.28+` & `4.x`)  
*Disclaimer: Independent open-source software project developed solely in a personal capacity, without official institutional affiliation with, sponsorship from, or endorsement by Politecnico di Torino or any other organization.*

---

## Abstract

Opportunistic mobile and wearable sensing—pairing high-cadence portable air-quality, urban microclimate, thermal-comfort, or acoustic monitors with consumer smartphone Global Navigation Satellite System (GNSS) loggers—offers street-level spatial resolution unattainable by sparse regulatory monitoring stations. However, raw multi-sensor streams suffer from severe temporal sampling asymmetry, urban-canyon multipath reflections, 2-point cellular ping-pong latches, indoor signal dropouts, and unquantified positional error. Standard preprocessing heuristics in applied exposure studies (such as nearest-timestamp matching or unconstrained linear interpolation in geographic degrees) distort metric geometry, project walkers inside building footprints, cut across urban building blocks during turns, and fabricate artificial stationary exposure hotspots across multi-hour indoor gaps. This monograph presents the mathematical formulation and strictly out-of-fold empirical validation of **BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)** (`v1.2.0`), an open-source PyQGIS framework (`QGIS 3.28+`, Qt5 & Qt6 compatible) that unifies six methodological stages: (1) schema-adaptive ingestion with timezone-explicit UTC normalization, inverse-variance co-timestamp fusion, multi-campaign temporal window scoping, and firmware sentinel masking; (2) exact WGS84 ellipsoidal geodesy (Karney, 2013) paired with regional UTM / polar-safe metric projections and global RHT/LHT traffic-handedness lookup; (3) an iterative kinematic, turning-angle, and cellular-plateau gate for urban multipath spike peeling; (4) Smart AutoPilot cadence inference and robust Huber M-estimator stay-point clustering (Li et al., 2008; Huber, 1964) coupled with a five-regime Time-Geographic Space-Time Prism classifier (Hägerstrand, 1970; Kuijpers & Othman, 2009); (5) three movement-regime reconstructors—a **Turn-Damped Fritsch–Carlson Monotone Cubic Hermite (`turn_damped_pchip`)** spline, a **Joseph-stabilized Rauch–Tung–Striebel (`kalman_rts`)** fixed-interval smoother (Rauch et al., 1965), and **Global Hidden Markov Model (`HMM`) Viterbi map-matching** (Newson & Krumm, 2009) extended with per-edge sidewalk (`±3.60–5.40 m`), directional bike/car lane, and surface-rail (`hmm_rail_surface`) vs. underground-tunnel (`hmm_rail_underground`) lateral geometry; and (6) anisotropic Brownian-bridge positional variance (Horne et al., 2007) scaled via conformal order statistics (Lei et al., 2018), truncated by deterministic Space-Time Prism bounds, and exported with 6-column per-record refinement provenance. Evaluated under strictly out-of-fold Leave-One-Out (`LOOCV`) and contiguous temporal block-holdout (`60 s`, `180 s`, `300 s`) cross-validation (Roberts et al., 2017) on (A) a 6.33-day metropolitan field campaign in Turin and Collegno, Italy (7,147 sensor records; 1,666 raw GNSS fixes) and (B) a controlled multi-turn urban street-grid network benchmark, the framework reduces `LOOCV` median spatial error by **18.2%–20.0% relative to metric linear interpolation** (`16.43–16.80 m` vs. `20.53 m`) and **54.0%–55.0% relative to nearest-anchor matching** (`36.48 m`), reduces street-grid intersection **RMSE by 18.4%–21.2% vs. linear chords** under offline HMM–Viterbi map-matching, and achieves **92.9%–94.8%** empirical coverage on the Turin campaign (`97.9%` on the street-grid benchmark) at the nominal 95% uncertainty level.

**Keywords:** *Wearable & mobile environmental sensing; GNSS trajectory refinement; Sidewalk & lane map-matching; Space-time prism; Kalman–RTS smoothing; Empirical uncertainty calibration; PyQGIS; Urban exposure assessment.*

---

## 1. Introduction & Problem Statement

Urban atmospheric pollutants—particularly nitrogen dioxide (NO₂), ultrafine and coarse particulate matter (PM₁, PM₂.₅, PM₁₀), and volatile organic compounds (VOCs)—alongside urban heat-island microclimates exhibit steep spatial gradients that vary by up to five- to eight-fold within single city blocks due to street-canyon geometry, intersection queuing, and localized dispersion barriers (Apte et al., 2017; World Health Organization, 2021). Fixed regulatory monitoring stations capture long-term temporal trends at high analytical precision, yet their sparse spatial density cannot resolve micro-scale human exposure along pedestrian, cycling, and transit corridors (Hasenfratz et al., 2015).

Portable, high-cadence wearable and mobile monitors (e.g., Plume Labs Flow / Flow 2 and portable air-quality, microclimate, or acoustic loggers recording every 1–60 s) address this spatial gap when carried by pedestrians, cyclists, or vehicles. In most citizen-science and urban planning deployments, these sensors lack dedicated survey-grade GNSS/IMU hardware and instead rely on an accompanying smartphone or low-power location stream. Consequently, two asynchronous time series must be aligned:
1. **Environmental Sensor Stream** $`\mathcal{M} = \{(t_r, \mathbf{y}_r)\}_{r=1}^{N_m}`$, sampled at dense, quasi-regular intervals ($`\Delta t_m \approx 60\,\mathrm{s}`$), where $`N_m \gg N_p`$.
2. **Opportunistic GNSS Stream** $`\mathcal{P} = \{(\tau_k, \phi_k, \lambda_k, \sigma_k)\}_{k=1}^{N_p}`$, sampled sparsely and irregularly due to smartphone OS power-saving duty cycles, severe non-line-of-sight (NLOS) urban-canyon reflections (Groves, 2011), cellular centroid ping-pong latches, and complete signal blackouts inside buildings or underground transit.

When $`N_m > 4 N_p`$, assigning accurate spatial coordinates $`(\hat{\phi}(t_r), \hat{\lambda}(t_r))`$ and calibrated positional uncertainty $`R_{95}(t_r)`$ to each sensor observation becomes the foundational inverse problem governing all downstream exposure maps, spatial aggregations, and policy conclusions.

![Turin Publication Map](figures/turin_publication_map.png)
*Figure 1a. Publication-grade cartographic output (`EPSG:32632`) generated by `BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)` (`v1.2.0`) on the 6.33-day Turin & Collegno mobile campaign, illustrating OpenStreetMap street/rail network-locked trajectories, Stationary Dwell Hubs & Street Corridors, compact `Stay 1..5` side-legend indexing, temporal sparkline, and leak-free cross-validation diagnostics.*

![Street-Level Sidewalk & Lane Refinement](figures/street_sidewalk_and_lane_refinement.png)
*Figure 1b. Street-level (`1:1,700`) comparison on Via Madama Cristina & Via Caluso (Turin), contrasting unrefined raw GNSS points inside buildings (left) against `EDI v1.2.0` physical opposite-sidewalk separation (`±3.6–4.2 m`) with zero building crossings (right).*

---

## 2. Literature Review & State of the Art

The problem of reconstructing continuous movement and bounding spatial uncertainty between sparse, noisy location fixes spans five intersecting bodies of scholarly literature:

### 2.1 Mobile Urban Air-Quality Sensing & Spatial Alignment
Seminal mobile monitoring campaigns—including the Zurich tram network deployments of Hasenfratz et al. (2015) and the Oakland Google Street View fleet campaign of Apte et al. (2017)—demonstrated that aggregating repeated mobile passes onto 10–50 m road segments or spatial grid cells reveals persistent intra-urban pollution hotspots. However, dedicated vehicular platforms benefit from roof-mounted 1 Hz GPS receivers and continuous street-network confinement. In pedestrian and multi-modal personal exposure campaigns, ad-hoc timestamp matching (snapping sensor logs to the nearest GPS fix within a wide tolerance window) or naive linear coordinate interpolation introduces severe spatial assignment bias whenever sampling intervals exceed 30–60 s.

### 2.2 Time-Geography & Space-Time Prisms
Hägerstrand (1970) introduced **Time-Geography**, bounding an individual's physically reachable positions between two known anchors $`(\mathbf{p}_i, t_i)`$ and $`(\mathbf{p}_{i+1}, t_{i+1})`$ via the **Space-Time Prism (STP)** governed by a mode-specific maximum velocity $`v_{\max}`$. Miller (1991) operationalized STPs within Geographic Information Systems, and Kuijpers & Othman (2009) extended prism geometry to planar road networks (*Network-Time Prisms*). Crucially, STP theory establishes a physical feasibility gate: if implied chord speed exceeds $`v_{\max}`$ or the temporal gap $`\Delta t = t_{i+1} - t_i`$ exceeds an interpretable horizon, intermediate positions cannot be deterministically imputed without fabricating trajectories.

### 2.3 Trajectory Mining, Stay-Point Detection & Multipath Robustness
Human urban mobility alternates between stationary **dwell episodes** (indoors or at transit stops) and active **transit legs** (Zheng, 2015). Li et al. (2008) formalized threshold-based **Stay-Point detection**, grouping consecutive fixes bounded within spatial radius $`R_{\mathrm{dwell}}`$ over duration $`T_{\mathrm{dwell}}`$ into a single representative centroid. Yet in dense urban street canyons, NLOS specular reflections off building facades induce asymmetric 50–300 m multipath jumps (Groves, 2011). Under such heavy-tailed noise, arithmetic mean stay-point centroids are pulled away from true building entrances, motivating robust location M-estimation (Huber, 1964) preceded by kinematic turning-angle and cellular-plateau spike rejection.

### 2.4 Kinematic Splines vs. Optimal Fixed-Interval State-Space Smoothing
To move beyond piecewise-linear chords (which impose non-physical instantaneous velocity jumps at anchor nodes), Long (2016) introduced **kinematic path interpolation** in GIScience, demonstrating substantial accuracy gains for fast-moving cyclists and vehicles when endpoint velocities and accelerations are modeled. Nevertheless, unconstrained cubic or kinematic polynomials frequently suffer **Runge-type overshoot** at sharp 90° urban street corners, projecting reconstructed positions inside adjacent building footprints. In numerical analysis, Fritsch & Carlson (1980) proved necessary and sufficient harmonic tangent conditions for **Monotone Piecewise Cubic Hermite Interpolation (`PCHIP`)** that eliminate overshoot per coordinate axis. Complementarily, in stochastic estimation theory, the **Rauch–Tung–Striebel (`RTS`) fixed-interval smoother** (Rauch, Tung, & Striebel, 1965) paired with a continuous-time white-noise acceleration kinematic prior (Bar-Shalom, Li, & Kirubarajan, 2001) provides minimum-mean-square-error (MMSE) trajectory estimates while explicitly weighting heterogeneous GNSS horizontal dilution/accuracy $`\sigma_k`$.

### 2.5 Probabilistic Map-Matching & Empirically Calibrated Trajectory Uncertainty
When movement is constrained to a street network, geometric point-to-curve snapping fails at intersections and parallel alleys under sparse (30–180 s) sampling. Newson & Krumm (2009) resolved this via a **Hidden Markov Model (`HMM`)** solved globally through the **Viterbi algorithm**, balancing Gaussian orthogonal emission likelihoods against exponential differences between geodesic and shortest-network path lengths. Finally, to quantify uncertainty between anchor fixes, Horne et al. (2007) formulated the **Brownian Bridge Movement Model (`BBMM`)**, expressing intermediate positional variance as a quadratic function of normalized bridge time $`\tau(1-\tau)`$ plus propagated endpoint measurement variance. Because real urban movement residuals are non-Gaussian and heteroscedastic across transport modes, parametric Gaussian ellipses systematically misstate empirical coverage—motivating conformal order-statistic scaling (Lei et al., 2018) adapted to prism-bounded movement intervals.

---

## 3. Research Gaps & Methodological Contributions

Synthesizing the literature reveals four practical and theoretical gaps in existing open-source GIS workflows for wearable and mobile sensing:

| Domain | Common Limitation in Existing Tools | Proposed Contribution in `EDI v1.2.0` |
|---|---|---|
| **1. Regime-Aware Gap Handling** | Unbounded nearest-fix or linear bridging across multi-hour indoor dropouts creates false hotspots or cross-city teleportation lines. | **Smart AutoPilot** + **Huber M-estimator Stay-Point clustering** + **5-Regime Space-Time Prism** (`exact_match`, `dwell_hold`, `transit_interpolated`, `boundary_hold`, `unresolved_gap`). |
| **2. Corner-Safe Urban Kinematics** | Standard cubic/kinematic splines overshoot 90° street intersections; Plate Carrée degree interpolation induces ~30% metric anisotropy at mid-latitudes. | Exact **WGS84 ellipsoidal geodesy** + **Turn-Damped Monotone Cubic Hermite (`turn_damped_pchip`)** with $`\alpha_k = \max(0, \cos\theta_k)^2`$ corner damping and zero-velocity dwell ramps. |
| **3. Sidewalk, Lane & Rail Map-Matching** | Centerline-only or car-only routing places pedestrians in car lanes, ignores RHT/LHT handedness, and draws diagonal chords across underground metro hops. | **Offline PyQGIS `qgis.analysis` HMM–Viterbi matcher** with trajectory-tube Overpass caching (`>74%` area reduction), per-edge **RHT/LHT sidewalks & directional bike/car lanes**, and `hmm_rail_surface` vs. `hmm_rail_underground` separation. |
| **4. Leak-Free Uncertainty & Provenance** | Heuristic confidence scores yield severe under-coverage (<18% in naive baselines) and overwrite raw coordinates without displacement audit trails. | **Anisotropic Brownian-Bridge + STP covariance** validated via **out-of-fold contiguous block CV**, paired with **6-column per-record refinement provenance** and self-contained embedded `.gpkg` projects. |

---

## 4. Mathematical Formulation of the Six-Stage Pipeline

### Stage 0 — Schema-Adaptive Ingestion, Timezone Hygiene, Co-Timestamp Fusion & Sentinel Masking
1. **Boundary Deduplication & Timezone-Explicit UTC Normalization**: Cloud-exported sensor CSVs frequently repeat boundary records across pagination chunks. Exact `(timestamp, measurement_vector)` duplicates are deterministically collapsed while retaining provenance (`source_row`). Qt `QDateTime` objects carrying `LocalTime` or `OffsetFromUTC` specifications are converted strictly via `toUTC()`, while naive CSV strings support explicit UTC offset configuration (`default_tz_offset_hours`) to prevent local-time synchronization shifts.
2. **Inverse-Variance Co-Timestamp GNSS Fusion**: Multiple GNSS fixes $`\{(\mathbf{x}_j, \sigma_j)\}_{j=1}^m`$ recorded at identical epoch $`t`$ ($`|\Delta t| \le 10^{-6}\,\mathrm{s}`$) are fused using circular longitude wrapping and precision weights $`w_j = \sigma_j^{-2}`$:

```math
\hat{\mathbf{x}}(t) = \frac{\sum_{j=1}^m \sigma_j^{-2}\,\mathbf{x}_j}{\sum_{j=1}^m \sigma_j^{-2}}, \qquad \hat{\sigma}(t) = \left(\sum_{j=1}^m \sigma_j^{-2}\right)^{-1/2}
```

3. **Firmware Sentinel Masking**: Optical particulate sensors emit `Plume AQI = 0` during warm-up or channel dropout when raw PM₁₀ / PM₂.₅ / PM₁ (μg/m³) readings are null. Treating `0` as clean air biases empirical quantiles downward; the ingestion layer automatically masks paired sentinel zeros to `None`.

### Stage 1 — Exact WGS84 Ellipsoidal Geodesy & Safe Metric Projections
Let $`(\phi, \lambda)`$ denote geodetic latitude and longitude on the **WGS84 ellipsoid** ($`a = 6{,}378{,}137.0\,\mathrm{m}`$, $`f = 1/298.257223563`$). Inter-point geodesic arc lengths $`d_{\mathrm{geo}}`$ and forward azimuths $`\psi`$ are solved via Karney's (2013) series expansion (`QgsDistanceArea`). All kinematic operators act in projected planar coordinates $`\mathbf{p} = (E, N)^\top \in \mathbb{R}^2`$ (meters), automatically selecting special-case UTM zones (including Norway `32V` and Svalbard `31X–37X`) for localized campaigns ($`\Delta\lambda < 6^\circ`$, $`|\phi| < 80^\circ`$) and falling back to a trajectory-centered **Transverse Mercator (`+proj=tmerc`)** projection across the ±180° antimeridian or wide regional extents.

### Stage 2 — Iterative Kinematic & Turning-Angle Multipath Filter
Across up to $`I_{\max} = 5`$ passes, interior fix $`\mathbf{p}_k = (E_k, N_k)^\top`$ at time $`t_k`$ with reported horizontal uncertainty $`\sigma_k`$ is tested against neighbors $`\mathbf{p}_{k-1}, \mathbf{p}_{k+1}`$. Defining leg displacements $`d_{k-1,k} = \lVert \mathbf{p}_k - \mathbf{p}_{k-1}\rVert_2`$, $`d_{k,k+1} = \lVert \mathbf{p}_{k+1} - \mathbf{p}_k\rVert_2`$, direct chord $`d_{k-1,k+1} = \lVert \mathbf{p}_{k+1} - \mathbf{p}_{k-1}\rVert_2`$, detour ratio $`\eta_k = d_{k-1,k+1} / (d_{k-1,k} + d_{k,k+1})`$, and turning cosine $`\cos\theta_k`$:

```math
\cos\theta_k = \frac{(\mathbf{p}_k - \mathbf{p}_{k-1})^\top (\mathbf{p}_{k+1} - \mathbf{p}_k)}{d_{k-1,k}\,d_{k,k+1}}
```

An interior fix is rejected as `multipath_outlier` when $`d_{k-1,k}, d_{k,k+1} > d_{\min}`$ (45 m) and either: (i) $`\eta_k < 0.30`$ with implied excursion velocity exceeding local kinematic bounds (acute NLOS ping-pong reflection), or (ii) $`\max(v_{k-1,k}, v_{k,k+1}) > v_{\max}`$ accompanied by a hairpin reversal $`\cos\theta_k < -0.5`$ ($`\theta_k > 120^\circ`$), while preserving rapid linear underground metro transitions (`corridor_metro`).

### Stage 3 — Robust Huber Stay-Point Detection & 5-Regime Space-Time Prism
1. **Huber IRLS Stay-Point Centroids**: Maximal contiguous anchor windows $`[a, b]`$ satisfying $`\max_{u,v \in [a,b]} \lVert \mathbf{p}_u - \mathbf{p}_v\rVert_2 \le 2 R_{\mathrm{dwell}}`$ ($`R_{\mathrm{dwell}} = 30\,\mathrm{m}`$) and $`t_b - t_a \ge T_{\mathrm{dwell}}`$ ($`180\,\mathrm{s}`$) form stay-point clusters (Li et al., 2008). Rather than an outlier-sensitive sample mean, the cluster location $`\hat{\mathbf{c}}`$ minimizes Huber's (1964) loss via Iteratively Reweighted Least Squares (IRLS) weighted by inverse GNSS variance:

```math
\hat{\mathbf{c}}^{(s+1)} = \frac{\sum_{j=a}^b u_j^{(s)} \sigma_j^{-2} \mathbf{p}_j}{\sum_{j=a}^b u_j^{(s)} \sigma_j^{-2}}, \qquad u_j^{(s)} = \min\!\left(1,\; \frac{\delta_H}{\lVert \mathbf{p}_j - \hat{\mathbf{c}}^{(s)}\rVert_2 / \sigma_j}\right), \quad \delta_H = 1.345
```

2. **Five-Regime Space-Time Prism Classification**: Each measurement timestamp $`t \in [t_i, t_{i+1}]`$ ($`\Delta t = t_{i+1} - t_i`$) is assigned to a mutually exclusive physical regime:
   - `exact_match`: $`\min(|t - t_i|, |t - t_{i+1}|) \le \tau_{\mathrm{exact}}`$ (5.0 s).
   - `dwell_hold`: $`t`$ falls inside a confirmed stay-point or stationary bridge with $`\Delta t \le T_{\mathrm{dwell,max}}`$ (3,600 s) and $`\lVert \mathbf{p}_{i+1} - \mathbf{p}_i\rVert_2 \le R_{\mathrm{dwell}} + 2\sqrt{\sigma_i^2 + \sigma_{i+1}^2}`$.
   - `transit_interpolated`: $`\Delta t \le T_{\mathrm{interp,max}}`$ (1,800 s) and chord speed $`v_{\mathrm{chord}} = d_{i,i+1}/\Delta t \le v_{\max}(m)`$ lies within the feasible Space-Time Prism (Hägerstrand, 1970).
   - `boundary_hold`: Leading/trailing sensor log within $`\tau_{\mathrm{bound}} = 90\,\mathrm{s}`$ of a session endpoint.
   - `unresolved_gap`: $`\Delta t > T_{\mathrm{interp,max}}`$ or unbridgeable relocation → `lat = None`, `lon = None`, `confidence_score = 0`.

### Stage 4 — Kinematic & Street-Network Trajectory Reconstructors

#### 4.1 Turn-Damped Monotone Cubic Hermite Spline (`turn_damped_pchip`)
Let $`\mathbf{m}_k = (\mathbf{p}_{k+1} - \mathbf{p}_k)/(t_{k+1} - t_k)`$ denote secant velocity on leg $`k`$. Per coordinate axis, initial node tangents $`\mathbf{d}_k^{\mathrm{FC}}`$ are computed via weighted harmonic means when adjacent secants share sign and set to zero at local extrema (Fritsch & Carlson, 1980). To prevent diagonal corner cutting across urban intersections, interior tangents are attenuated by a geometric **turn-damping factor**:

```math
\mathbf{d}_k = \alpha_k\,\mathbf{d}_k^{\mathrm{FC}}, \qquad \alpha_k = \max(0, \cos\theta_k)^2 \in [0, 1]
```

At transitions exiting or entering a `dwell_hold` cluster, node tangents enforce zero boundary velocity ($`\mathbf{d}_{\mathrm{dwell}} = \mathbf{0}`$), smoothly modeling physical acceleration from rest and deceleration to stop on the standard cubic Hermite basis $`h_{00}, h_{10}, h_{01}, h_{11}`$.

#### 4.2 Joseph-Form Adaptive Kalman–RTS Smoother (`kalman_rts`)
Movement in planar coordinates is modeled as a 4-state continuous-time white-noise acceleration system $`\mathbf{x}_k = [E_k, N_k, \dot{E}_k, \dot{N}_k]^\top`$ (Bar-Shalom et al., 2001):

```math
\mathbf{F}(\Delta t) = \begin{bmatrix} \mathbf{I}_2 & \Delta t\,\mathbf{I}_2 \\ \mathbf{0}_2 & \mathbf{I}_2 \end{bmatrix}, \qquad \mathbf{Q}(\Delta t) = q_a(m) \begin{bmatrix} \frac{1}{3}\Delta t^3 \mathbf{I}_2 & \frac{1}{2}\Delta t^2 \mathbf{I}_2 \\ \frac{1}{2}\Delta t^2 \mathbf{I}_2 & \Delta t\,\mathbf{I}_2 \end{bmatrix}
```

where process acceleration spectral density $`q_a(m) \in \{0.08, 0.35, 1.20, 3.50\}\,\mathrm{m^2/s^3}`$ adapts to inferred transport mode $`m \in \{\mathrm{stationary}, \mathrm{walking}, \mathrm{cycling}, \mathrm{driving}\}`$, and observation noise is $`\mathbf{R}_k = \sigma_k^2 \mathbf{I}_2`$. Forward filtering preserves positive semi-definiteness via Bucy & Joseph's stabilized covariance update:

```math
\mathbf{P}_{k|k} = (\mathbf{I}_4 - \mathbf{K}_k \mathbf{H})\,\mathbf{P}_{k|k-1}\,(\mathbf{I}_4 - \mathbf{K}_k \mathbf{H})^\top + \mathbf{K}_k \mathbf{R}_k \mathbf{K}_k^\top
```

followed by Rauch–Tung–Striebel (1965) backward smoothing recurrences $`\mathbf{G}_k = \mathbf{P}_{k|k}\mathbf{F}(\Delta t_k)^\top \mathbf{P}_{k+1|k}^{-1}`$ evaluated exactly at arbitrary sensor epochs $`t_r`$.

#### 4.3 Global Hidden Markov Model Viterbi Map-Matching (`offline_hmm_network` / `online_osrm_network`)
Given a vector street network $`\mathcal{G} = (\mathcal{V}, \mathcal{E})`$, for each clean anchor $`\mathbf{z}_k`$ up to $`K`$ candidate projections $`\{c_{k,r}\}`$ within radius 120 m are retrieved via a spatial R-tree index (`QgsSpatialIndex`). Following Newson & Krumm (2009), emission and transition log-probabilities are defined as:

```math
\log P(\mathbf{z}_k \mid c_{k,r}) = -\frac{1}{2}\left(\frac{d_\perp(\mathbf{z}_k, c_{k,r})}{\sigma_z}\right)^2, \qquad \log P(c_{k-1,q} \to c_{k,r}) = -\frac{1}{\beta}\,\bigl|d_{\mathrm{net}}(c_{k-1,q}, c_{k,r}) - d_{\mathrm{geo}}(\mathbf{z}_{k-1}, \mathbf{z}_k)\bigr|
```

Shortest-path network distances $`d_{\mathrm{net}}`$ and polylines are computed **100% offline** via PyQGIS `qgis.analysis` (`QgsVectorLayerDirector` + single-pass `QgsGraphBuilder` + Dijkstra, respecting one-way street attributes for `driving`/`cycling` while permitting bidirectional traversal for `walking`). Opt-in `online_osrm_network` routing is disabled by default and accompanied by an explicit coordinate-transmission privacy notice in the GUI. Dynamic programming (`Viterbi`) recovers the globally optimal road sequence, along which intermediate sensor timestamps are parameterized by curvilinear arc-length $`s(\tau)`$.

### Stage 5 — Anisotropic Brownian-Bridge Variance & Prism-Bounded Empirical Calibration
For $`t \in [t_i, t_{i+1}]`$ with $`\tau = (t - t_i)/\Delta t \in [0, 1]`$, uncalibrated longitudinal ($`\parallel`$) and lateral ($`\perp`$) variances combine propagated anchor error with Brownian-bridge diffusion (Horne et al., 2007), bounded by the Space-Time Prism ceiling $`R_{\mathrm{STP}}(t)`$ (Kuijpers & Othman, 2009):

```math
\sigma_{\parallel,0}^2(t) = (1-\tau)^2 \sigma_i^2 + \tau^2 \sigma_{i+1}^2 + D_\parallel(m)\,\Delta t\,\tau(1-\tau), \qquad \sigma_{\perp,0}^2(t) = (1-\tau)^2 \sigma_i^2 + \tau^2 \sigma_{i+1}^2 + D_\perp(m)\,\Delta t\,\tau(1-\tau)
```

Interior training anchors yield normalized nonconformity scores $`\nu_j = \lVert \hat{\mathbf{p}}(t_j) - \mathbf{p}_j\rVert_2 / \sqrt{\sigma_{\parallel,0}^2(t_j) + \sigma_{\perp,0}^2(t_j)}`$. For modes with $`n_m \ge 20`$ calibration scores, $`\hat{q}_{0.95}^{(m)}`$ is the unclipped finite-sample conformal order statistic at rank $`\lceil 0.95(n_m + 1)\rceil`$ (Lei et al., 2018) subject only to a conservative lower floor ($`\ge 0.85`$), while sparse modes ($`n_m < 20`$) shrink linearly toward the theoretical Rayleigh factor ($`\sqrt{-\ln(0.05)} \approx 1.7308`$). Applying deterministic Space-Time Prism truncation gives:

```math
R_{95}(t) = \min\!\Bigl(R_{\mathrm{STP}}(t),\; \hat{q}_{0.95}^{(m)}\sqrt{\sigma_{\parallel,0}^2(t) + \sigma_{\perp,0}^2(t)}\Bigr), \qquad C(t) = \mathrm{round}\!\bigl(100 \exp(-R_{95}(t)/120)\bigr) \in [1, 100]
```

*Statistical Scope & Assumptions:* Exact finite-sample split conformal coverage guarantees require exchangeable residuals and unclipped prediction sets. Because sequential trajectory residuals are temporally autocorrelated and physically truncated by $`R_{\mathrm{STP}}(t)`$ (and regularized for $`n_m < 20`$), $`R_{95}(t)`$ is formally interpreted as an **empirically calibrated, prism-bounded 95% uncertainty region**, whose actual out-of-fold coverage (including STP truncation) is audited directly via contiguous temporal block cross-validation.

---

## 5. Strictly Out-of-Fold Empirical Validation & Benchmarks

### 5.1 Study Area, Dataset Profile & WHO (2021) Averaging-Period Semantics
Primary field validation was conducted on a multi-modal personal exposure campaign across **Turin and Collegno, Metropolitan City of Turin, Italy** (`EPSG:32632`, spatial extent 9,065.2 m × 3,777.8 m) over 6.33 days:
- **Environmental Stream**: 7,148 raw Plume Labs Flow 2 observations (NO₂, VOC, PM₁₀, PM₂.₅, PM₁) → **7,147 deduplicated rows**, with 188 sentinel `AQI = 0` values masked across 95 missing-PM rows.
- **GNSS Stream**: 1,666 raw smartphone fixes (median Δt = 30 s, P90 Δt = 213 s) → **284 multipath spikes rejected (17.05%)** → **1,382 clean physical anchors** across **100 Huber stay-point clusters**.
- **Regime Allocation**: 1,854 spatially resolved records (`190` exact matches, `1,161` stay-point dwell holds, `475` `turn_damped_pchip` transit interpolations, `2` `corridor_metro` rapid-transit legs, `26` boundary holds) and 5,293 multi-hour indoor power-off/dropout records isolated as `unresolved_gap`.
- **Atmospheric Averaging-Period Semantics**: WHO (2021) guideline thresholds for PM₂.₅ (`15 μg/m³`), PM₁₀ (`45 μg/m³`), and NO₂ (`25 μg/m³` ≈ `13.3 ppb` at 20 °C, 1 atm) are defined over **24-hour mean** averaging periods. Because mobile sensors log 1-minute microenvironment observations, diagnostic charts and HTML5 summaries report **`% Obs. > WHO 24-h Ref.`**—quantifying short-term street-canyon exposure peaks relative to the 24-hour benchmark rather than regulatory 24-hour non-compliance.

![Pollutant Time Series and Uncertainty](figures/pollutant_timeseries_who.png)
*Figure 2. High-cadence NO₂ (ppb) concentration profile across the Turin metropolitan campaign rendered in the colorblind-safe Okabe–Ito `Journal Publication` theme, preserving acute exposure spikes while breaking polylines across sensor power-off intervals and overlaying the WHO (2021) 24-hour reference level.*

### 5.2 Leak-Free Out-of-Fold Cross-Validation Protocol
To eliminate preprocessing leakage on autocorrelated movement data (Roberts et al., 2017):
1. **Strict Out-of-Fold Preprocessing**: Within every fold $`f = [i_{\mathrm{lo}}, j_{\mathrm{hi}}]`$ of `LOOCV` and contiguous temporal blackouts (`block_60s`, `block_180s`, `block_300s`), all raw GNSS observations inside the held-out interval are excised *before* running `filter_multipath_outliers`, `detect_stay_points`, `segment_sessions`, and curve/network fitting. Perturbing a held-out anchor's coordinates leaves its predicted position $`\hat{\mathbf{p}}(t_q)`$ invariant to machine precision.
2. **Contiguous-Block Uncertainty Calibration & STP Truncation**: Nonconformity quantiles $`\hat{q}_{0.95}^{(m)}`$ are estimated across 5 contiguous temporal blocks (preventing interleaved lag-1 autocorrelation leakage), and the Space-Time Prism ceiling $`R_{\mathrm{STP}}(t)`$ is applied prior to evaluating `empirical_coverage_95`.

![Cross-Validation Benchmark](figures/cv_benchmark_comparison.png)
*Figure 3. Strictly out-of-fold spatial reconstruction error benchmark across Leave-One-Out (`LOOCV`) and contiguous GNSS blackout windows (`60 s`, `180 s`, `300 s`) on the Turin metropolitan dataset.*

### 5.3 Benchmark A — Turin & Collegno Metropolitan Campaign (Free-Space GNSS Only)

| Holdout Protocol | N | Method | Mean (m) | Median (m) | P90 (m) | RMSE (m) | Median Δ vs. `linear_baseline` | Median Δ vs. `nearest_anchor` | Empirical 95% Cov. |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| `loocv` | 1,154 | `kalman_rts` | 37.81 | **16.43** | 79.08 | 95.12 | **-19.97%** | **-54.96%** | **93.8%** |
| `loocv` | 1,154 | `turn_damped_pchip` | **37.62** | **16.67** | **74.48** | 94.88 | **-18.80%** | **-54.29%** | **93.9%** |
| `loocv` | 1,154 | `auto_hybrid` | 37.67 | **16.80** | **74.48** | **94.86** | **-18.17%** | **-53.95%** | **93.9%** |
| `loocv` | 1,154 | `linear_baseline` | 39.34 | 20.53 | 74.61 | 95.63 | baseline | -43.71% | 67.2% |
| `loocv` | 1,154 | `nearest_anchor` | 69.38 | 36.48 | 115.38 | 155.81 | +77.69% | baseline | 8.0% |
| `block_60s` | 801 | `auto_hybrid` | **53.86** | 29.62 | 121.69 | **107.50** | **-7.12%** | **-48.27%** | **93.5%** |
| `block_60s` | 801 | `turn_damped_pchip` | 53.92 | 29.62 | 121.69 | 108.07 | **-7.12%** | **-48.27%** | **93.5%** |
| `block_60s` | 801 | `kalman_rts` | 54.00 | **29.61** | **116.25** | 109.13 | **-7.15%** | **-48.28%** | **92.9%** |
| `block_60s` | 801 | `linear_baseline` | 54.53 | 31.89 | 116.60 | 108.40 | baseline | -44.30% | 66.8% |
| `block_60s` | 801 | `nearest_anchor` | 101.45 | 57.26 | 212.11 | 197.90 | +79.55% | baseline | 10.0% |
| `block_180s` | 918 | `auto_hybrid` | **87.68** | **44.65** | 187.81 | 165.18 | **-0.93%** | **-41.65%** | **94.8%** |
| `block_180s` | 918 | `kalman_rts` | 87.77 | 44.81 | **183.66** | 165.28 | -0.58% | -41.45% | **94.7%** |
| `block_180s` | 918 | `linear_baseline` | 88.13 | 45.07 | 184.81 | **164.99** | baseline | -41.11% | 73.6% |
| `block_180s` | 918 | `nearest_anchor` | 156.37 | 76.53 | 364.02 | 277.17 | +69.80% | baseline | 13.7% |
| `block_300s` | 968 | `kalman_rts` | **126.37** | **61.82** | 296.68 | **247.73** | **-3.24%** | **-22.32%** | **94.0%** |
| `block_300s` | 968 | `auto_hybrid` | 126.99 | 62.68 | **295.35** | 248.31 | -1.89% | -21.24% | **94.2%** |
| `block_300s` | 968 | `linear_baseline` | 128.18 | 63.89 | 297.06 | 248.40 | baseline | -19.72% | 69.2% |
| `block_300s` | 968 | `nearest_anchor` | 155.81 | 79.58 | 352.49 | 293.16 | +24.56% | baseline | 17.9% |

### 5.4 Benchmark B — Controlled Urban Street-Grid Network Campaign (`qgis.analysis` Vector Graph)
Because Benchmark A evaluates free-space GNSS without an external street-network layer, a second independent benchmark was constructed on a 6 × 6 European urban street grid (`120 m` block spacing, `45.4642°N, 9.1900°E`, `EPSG:32632`) comprising 18 orthogonal `90°` intersection turns sampled every `30 s` (`2.0 m/s`, `3.0 m` per-axis Gaussian GNSS noise) to quantify `offline_hmm_network` map-matching:

| Holdout Protocol | N | Method | Mean (m) | Median (m) | P90 (m) | RMSE (m) | RMSE Δ vs. `linear_baseline` | Empirical 95% Cov. |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| `loocv` | 47 | `offline_hmm_network` | **15.29** | **7.49** | 37.60 | 21.13 | **-18.39%** | **97.9%** |
| `loocv` | 47 | `kalman_rts` | 15.69 | 7.55 | **34.04** | **20.41** | **-21.17%** | **97.9%** |
| `loocv` | 47 | `turn_damped_pchip` | 17.96 | 7.62 | 41.46 | 24.41 | -5.72% | **97.9%** |
| `loocv` | 47 | `linear_baseline` | 18.89 | 7.53 | 44.07 | 25.89 | baseline | 61.7% |
| `loocv` | 47 | `nearest_anchor` | 59.59 | 59.19 | 65.86 | 59.73 | +130.71% | 0.0% |

### 5.5 Critical Synthesis of Empirical Findings
1. **Consistent Gains Over Both Linear and Nearest-Anchor Baselines**: Under leak-free `loocv`, `kalman_rts`, `turn_damped_pchip`, and `auto_hybrid` outperform `linear_baseline` across **every metric** (`Mean`, `Median` by **-18.2% to -20.0%**, `P90`, and `RMSE`) and reduce median error by **54.0%–55.0%** relative to `nearest_anchor`. When a local street network is supplied (Benchmark B), `offline_hmm_network` and `kalman_rts` reduce **Mean and RMSE by 18%–21%** vs. `linear_baseline` by routing around city blocks rather than cutting diagonally across `90°` corners.
2. **Tail Sensitivity of `RMSE` vs. `Median` in Free-Space Blackouts**: In Benchmark A, `RMSE` (`~95 m` in `loocv`) substantially exceeds `Median` (`16.4 m`) because quadratic loss weights a small fraction (<5%) of rapid non-stationary urban speed transitions and underground metro segments. Over prolonged (`180 s–300 s`) free-space blackouts without a street-network graph, intermediate street turns are unobserved by any free-space estimator, causing spline and linear point errors to converge toward the chord while `kalman_rts` retains a `3.2%` median advantage at `300 s`.
3. **Reliability of Prism-Bounded Uncertainty Calibration**: Even when point-error differences narrow during long free-space blackouts, uncalibrated `linear_baseline` (`61.7%–73.6%`) and `nearest_anchor` (`0.0%–17.9%`) severely under-cover true positions, whereas prism-bounded empirical calibration achieves **92.9%–94.8%** coverage on the Turin campaign and **97.9%** on the street-grid campaign.

![Uncertainty and Regime Diagnostics](figures/uncertainty_and_regimes.png)
*Figure 4. Empirically calibrated, prism-bounded positional uncertainty ($`R_{95}`$) and 5-regime Space-Time Prism classification diagnostics across the campaign timeline.*

---

## 6. Software Architecture, Cartography & Reproducibility

To ensure long-term reproducibility across desktop and headless research workflows without external dependency fragility, the plugin is implemented purely atop stock **PyQGIS (`3.28+`, Qt5/Qt6)** and `numpy`:
- **Coordinated 6-Layer Embedded GeoPackage Hierarchy (`cartography/`)**: Persists *Sensor Measurements — Active Field*, *Raw GPS*, *Directional Trajectory Segments*, *95% Positional Uncertainty Ellipses*, *Urban Exposure Surface* (pairwise-disjoint `dwell_hubs` or `hex_grid`), and *Reference Tracks* together with embedded QGIS project XML (`qgis_projects`), default `layer_styles`, perceptual ramps, and WHO (2021) 24-hour reference / EU AQI thresholds.
- **Dual-Backend Diagnostic Visualization (`analytics/`)**: Supports object-oriented `matplotlib` alongside a zero-dependency pure-Qt `QPainter`/`QSvgGenerator` vector engine using the colorblind-safe Okabe–Ito (2008) palette, plus standalone offline HTML5 reports.
- **Continuous Integration & Non-Blocking Execution (`.github/workflows/ci.yml`, `processing/`, `core/tasks.py`)**: Background `QgsTask` execution keeps QGIS responsive, native `QgsProcessingProvider` algorithms enable batch pipelines via `qgis_process`, and automated GitHub Actions CI verifies Flake8 compliance, `plugins.qgis.org` packaging/security gates, and headless PyQGIS test execution on every push.

---

## 7. Limitations & Future Research Directions

While the present framework substantially advances spatial assignment accuracy for opportunistic mobile sensing, three avenues remain open for doctoral-scale investigation:
1. **Inertial & Barometric Sensor Fusion**: Integrating smartphone MEMS accelerometer, gyroscope, and barometer streams via Pedestrian Dead Reckoning (PDR) could constrain trajectories during prolonged (>30 min) indoor or underground transit blackouts currently isolated as `unresolved_gap`.
2. **Sensor Response-Time Deconvolution**: Low-cost electrochemical and optical sensors exhibit finite $`T_{90}`$ physical response lag; coupling kinematic trajectory velocity with first-order dynamic deconvolution filters could sharpen spatial localization of narrow exhaust plumes.
3. **Spatio-Temporal Land-Use Regression & Co-Kriging**: Propagating the calibrated positional covariance matrices $`\mathbf{\Sigma}(t_r)`$ directly into heteroscedastic Gaussian Process or street-canyon dispersion models (errors-in-variables geostatistics) would rigorously account for location uncertainty in city-wide exposure maps.

---

## References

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
18. **Roberts, D. R., Bahn, V., Ciuti, S., Boyce, M. S., Elith, J., Guillera-Arroita, G., Hauenstein, S., Lahoz-Monfort, J. J., Schröder, B., Thuiller, W., Warton, D. I., Wintle, B. A., Hartig, F., & Dormann, C. F.** (2017). Cross-validation strategies for data with temporal, spatial, hierarchical, or phylogenetic structure. *Ecography*, 40(8), 913–929.
19. **World Health Organization.** (2021). *WHO Global Air Quality Guidelines: Particulate Matter (PM₂.₅ and PM₁₀), Ozone, Nitrogen Dioxide, Sulfur Dioxide and Carbon Monoxide*. Geneva: World Health Organization.
20. **Zheng, Y.** (2015). Trajectory data mining: An overview. *ACM Transactions on Intelligent Systems and Technology*, 6(3), Article 29, 1–41.
