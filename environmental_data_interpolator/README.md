# BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)

**BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)** (`environmental_data_interpolator`, Version **1.2.0**, Official QGIS Plugin [`#7223`](https://plugins.qgis.org/plugins/environmental_data_interpolator/)) is a mathematically rigorous, smart, publication-grade QGIS plugin (`QGIS 3.28+`, Qt5 & Qt6 compatible) for scientifically refining noisy, sparse wearable and mobile sensor GPS/GNSS trajectories and aligning environmental exposure streams along real urban streets, sidewalks, traffic lanes, and surface railways.

It runs **100% out-of-the-box on stock QGIS installations** across Windows, macOS, and Linux with **zero external `pip` package dependencies**.

---

## Key Capabilities

- **Smart AutoPilot & Schema-Adaptive Ingestion**
  - Imports Plume Labs Flow / Flow 2 and generic wearable/mobile air-quality or microclimate CSVs alongside GNSS `.csv`, `.kml`/`.kmz`, `.gpx`, and `.geojson` tracks (parsed via GDAL/OGR).
  - Automatically infers sensor cadence, holds multi-hour stationary stays without manual parameter tuning, deduplicates cloud-pagination duplicate rows, fuses co-timestamped GNSS fixes via inverse-variance weighting, and masks sensor firmware sentinel `AQI = 0` values on missing-PM rows.
- **Global Sidewalk, Lane & Rail OpenStreetMap Map-Matching + Multipath Peeling**
  - Automatically detects and applies the regional metric CRS (e.g. `EPSG:32632` for Turin), downloads/caches local OpenStreetMap street and rail corridors with live sub-stage network progress, peels urban-canyon multipath building spikes, and snaps pedestrian, cycling, driving, and rail trajectories onto true sidewalks, RHT/LHT directional lanes, and surface tracks with zero building crossings.
- **5-Regime Space-Time Prism, Kinematic Reconstruction & Full Refinement Provenance**
  - Classifies every timestamp into `exact_match`, `dwell_hold` (Huber M-estimator stay-point clusters), `transit_interpolated`, `boundary_hold`, or `unresolved_gap`, reconstructing transit via **Turn-Damped Monotone Cubic Hermite (`PCHIP`)**, **Adaptive Rauch-Tung-Striebel (`RTS`) Kalman Smoothing**, or **Global Hidden Markov Model (`HMM`) Viterbi Map-Matching** (`Newson & Krumm 2009`).
  - Exports full scientific provenance columns (`raw_latitude`, `raw_longitude`, `raw_gps_accuracy_m`, `refinement_shift_m`, `refinement_status`, `scientific_method`) alongside calibrated `confidence_score` (`0..100`) and `uncertainty_radius_95_m`.
- **Self-Contained Embedded GeoPackage Projects & Publication Cartography**
  - Builds a coordinated **6-layer hierarchy** (*Sensor Measurements — Active Field*, *Raw GPS*, *Directional Trajectory Segments*, *95% Positional Uncertainty Ellipses*, *Urban Exposure Surface* — Stationary Dwell Hubs & Street Corridors / Spatial Hex Grid, and *Reference KML/GPX*) and embeds the complete QGIS project (`qgis_projects`) + default `layer_styles` inside `.gpkg` bundles.
  - Exports A4/A3 vector PDF, hard-clipped vector SVG, 300-DPI PNG, and complete Multi-Map ZIP archives (including temporal sparklines and *Raw GPS vs. Refined* diagnostic plates), **6 diagnostic chart types** (with 4-zone readable kinematics), and a **self-contained offline HTML5 scientific report**.
- **Non-Blocking UI & Native QGIS Processing Provider**
  - Cancellable background `QgsTask` execution keeps QGIS responsive, while native Processing Toolbox algorithms (`env_data_interpolator`) support Graphical Modeler workflows, Batch Processing, and headless `qgis_process` automation.

---

## Installation

### 1. Install Directly Inside QGIS — Official QGIS Plugin Repository (Recommended)
1. Open **QGIS Desktop** (`3.28` or newer) → **Plugins → Manage and Install Plugins… → All**.
2. Search for **`BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)`** (Official Plugin [`#7223`](https://plugins.qgis.org/plugins/environmental_data_interpolator/)) and click **Install Plugin**.

### 2. Install from Release ZIP (Offline / Preview Builds)
1. Download `environmental_data_interpolator.zip` from GitHub Releases (or build it via `python3 scripts/package_plugin.py`).
2. In **QGIS Desktop**, open **Plugins → Manage and Install Plugins… → Install from ZIP**, select `environmental_data_interpolator.zip`, and click **Install Plugin**.

---

## QGIS Processing Toolbox & Headless CLI (`qgis_process`)

- `env_data_interpolator:reconstruct_trajectory` — Reconstruct & Refine Wearable/Mobile Sensor Trajectory
- `env_data_interpolator:cross_validate_trajectory` — Cross-Validate GNSS Trajectory Refinement
- `env_data_interpolator:export_publication_outputs` — Export Publication Maps, Charts & Scientific HTML5 Report

---

## Citation

Citation is appreciated when the plugin contributes to a publication, thesis, technical report, or presentation:

> Chaharbakhsh, B. (2026). *BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)* (Version 1.2.0) [QGIS Plugin #7223]. Zenodo. https://doi.org/10.5281/zenodo.25201600 (ORCID: https://orcid.org/0009-0001-7334-3069)

Machine-readable citation metadata is available in `CITATION.cff` (plus one-click **Copy BibTeX** / **Copy APA** / **Copy DOI** buttons in the **Info** tab). Citation is a request and is not an additional condition of the GNU GPL.

---

## Developer

- **Developer:** Behzad Chaharbakhsh (`b.chaharbakhsh@studenti.polito.it`)
- **Official Software DOI (Zenodo):** https://doi.org/10.5281/zenodo.25201600 (`10.5281/zenodo.25201600`)
- **ORCID iD:** https://orcid.org/0009-0001-7334-3069
- **Academic Status:** M.Sc. Student in Territorial, Urban, Environmental and Landscape Planning, Politecnico di Torino (Turin, Italy)
- **GitHub:** https://github.com/Behzad-Chaharbakhsh

*Independent personal open-source project developed solely by Behzad Chaharbakhsh in a personal capacity, without official institutional affiliation, sponsorship, or endorsement by Politecnico di Torino or any other organization.*

---

## License

Copyright (C) 2026 Behzad Chaharbakhsh.

The software is licensed under the GNU General Public License, version 3 or later (`GPL-3.0-or-later`). See `LICENSE` for the complete license text.
