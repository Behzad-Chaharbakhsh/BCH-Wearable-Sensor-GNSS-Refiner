# Changelog

All notable changes to **BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)** (`environmental_data_interpolator`, Official QGIS Plugin [`#7223`](https://plugins.qgis.org/plugins/environmental_data_interpolator/)) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.2.0] — 2026-12-13

### Added
- **Global Sidewalk, Directional RHT/LHT Traffic-Lane & Railway HMM Map-Matching (`core/routing.py`, `core/geodesy.py`):**
  - Country-agnostic Right-Hand / Left-Hand Traffic detection (`detect_traffic_hand`) across global jurisdictions.
  - Physical lateral placement of matched pedestrian trajectories onto sidewalks (`±3.60 m`, honoring OpenStreetMap `sidewalk=left|right|both|no` tags), cyclists into legal bike lanes (`±2.35 m`, enforcing strict `oneway` and `oneway:bicycle=no` contraflow rules), and vehicles into directional lanes (`±1.65 m`) with zero building-footprint crossings.
  - Dedicated surface railway/tram (`hmm_rail_surface`) vs. underground subway (`hmm_rail_underground`) matching, plus automatic suppression of unrouted underground GNSS blackout chords (`underground_or_unrouted_rapid_gap`).
- **Trajectory-Tube Overpass Corridor Extractor & Multi-Campaign Scoping (`core/osm_fetcher.py`, `core/merge_engine.py`):**
  - Hierarchical minimum-added-area trajectory-tube bounding boxes (`compute_corridor_bboxes`) reduce Overpass download area by `>74%` on diagonal urban transects with 4-quadrant cache completeness checks, indoor pedestrian corridor filtering, and automatic scoping of multi-month GNSS tracks to the active measurement window.
- **Cellular Ping-Pong Plateau & Cell-Tower Latch Multipath Peeling (`core/filters.py`):**
  - Iterative kinematic peeling of 2-point cellular ping-pong plateaus and repeated cell-tower centroid latches during indoor/canyon GNSS dropouts.
- **6-Column Scientific Refinement Provenance Schema (`core/models.py`, `core/io_handlers.py`):**
  - Appends `raw_latitude`, `raw_longitude`, `raw_gps_accuracy_m`, `refinement_shift_m`, `refinement_status`, and `scientific_method` to refined CSV exports alongside calibrated `confidence_score` (`0..100`).
- **Self-Contained Embedded GeoPackage Projects (`cartography/layers.py`, `gui/tabs/layers_tab.py`):**
  - Embeds the complete QGIS project XML (`qgis_projects` table) and default `layer_styles` directly inside exported `.gpkg` bundles so opening a single `.gpkg` restores full layer ordering, regional metric CRS, and publication symbology.
- **GEOS-Clipped Vector SVG Print Composer & Complete Multi-Map Diagnostic ZIP (`cartography/print_layout.py`):**
  - Enforces dual GEOS geometric `<path>` clipping (`QgsGeometry.clipped(QgsRectangle)`) and SVG 1.1 `<clipPath id="edi_map_frame_clip">` across zoomed vector SVG map exports, preventing out-of-frame polyline bleed in all SVG renderers.
  - Adds temporal sparklines to every environmental map in **Export All Field Maps (.zip)** plus 4 diagnostic plates (*Raw GPS vs. Refined Confidence*, *Sampling Regime*, *Travel Mobility Mode*, and *Reconstruction Method*).
- **4-Zone Kinematics Charts, 1:1 Vector Branding & Academic Citation Tools (`analytics/`, `gui/tabs/info_tab.py`):**
  - Readable 4-zone kinematic speed chart (*Walk / Stay*, *Cycling*, *Urban Driving*, *Rail / Rapid Transit*), physical `1:1` square BCH vector crest, GNSS refinement shift KPIs in the offline HTML5 report, live dual-stage progress telemetry, `[Run #N]` active-method tracking, and one-click **Copy BibTeX** / **Copy APA** buttons with author ORCID (`https://orcid.org/0009-0001-7334-3069`).

### Changed
- **Scientific Display Identity:** Updated display title to **`BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)`** while preserving Official QGIS Plugin `#7223` package slug `environmental_data_interpolator` and Processing provider `env_data_interpolator`.
- **Clean Exposure Surface & Raw GPS Layer Hierarchy:** Standardized exposure surfaces onto pairwise-disjoint **Stationary Dwell Hubs & Street Corridors** (`dwell_hubs`) and **Spatial Hex Grid** (`hex_grid`), renamed unrefined location anchors to **`Raw GPS`** (unchecked by default), rotated directional route arrows along true bearing, and replaced bulky map callouts with compact `Stay N` badges indexed in the side legend.

---

## [1.1.0] — 2026-12-02

### Added
- **Smart AutoPilot Mode (`Merge` Tab & `MergeEngine`):** Automatically infers environmental sensor cadence, holds multi-hour/multi-day indoor or desk stays when smartphone GNSS sleeps, and simplifies configuration by hiding manual threshold spinboxes unless unchecked.
- **Automatic OpenStreetMap Street Routing (`core/osm_fetcher.py`):** Downloads and locally caches walkable/drivable OpenStreetMap street ways for the campaign bounding box via `QgsNetworkAccessManager` (with automatic offline fallback), preventing reconstructed outdoor trajectories from cutting across building blocks.
- **Automatic Regional Metric CRS Configuration:** Detects and applies the appropriate metric projection (e.g., `EPSG:32632` for Turin) immediately on input ingestion and prior to first-click layer creation so maps never appear tilted or distorted in `EPSG:4326`.
- **Stationary Dwell Hub Cartography:** Summarizes stacked stationary readings into proportional bullseye markers with high-contrast callout badges displaying stay duration, reading count, and pollutant mean/maximum with explicit units, plus rich HTML Map Tips across point, route, and anchor layers.
- **Top-Positioned Cross-Validation Accuracy Card:** Displays spatial holdout benchmark metrics (`Typical Error`, `95% Zone Coverage`, and improvement vs. basic nearest-timestamp matching) with plain-language explanations at the top of the `Merge` results panel.
- **Aspect-Preserving HiDPI Interactive Chart Preview:** Renders all 6 diagnostic chart types cleanly across narrow and wide QGIS docks without font clipping or footer collisions, preserving live cursor `(UTC / Value)` inspection.

### Changed
- **Default Map Target Attribute & Exposure Surface:** Automatically selects the primary environmental pollutant (`PM2.5`, `NO2`, `PM10`, `VOC`) instead of diagnostic `confidence_score`, defaults Exposure Surface to **Stationary Dwell Hubs & Street Corridors** at `38%` translucent opacity so basemap streets remain legible, and keeps **95% Positional Uncertainty Ellipses** generated in the layer tree/GeoPackage while unchecked (`OFF`) by default.
- **Indoor GNSS Drift Clutter Suppression:** Hides short indoor Wi-Fi/GNSS bounce chords confined within major stationary hubs and automatically unchecks duplicate auxiliary `Reference KML/GPX` layers when primary position CSVs are loaded.
- **Theme-Adaptive High-DPI Dock UI:** Dynamically adapts all HTML summary tables, layer status cards, and helper hints to QGIS Light, Gray, and Night Mapping (Dark) `QPalette` themes with width-clamped vertical scrolling.
- **Official QGIS Plugin Repository Installation:** Updated `README.md` and `Info` tab to feature direct installation via the **Official QGIS Plugin Manager (`#7223`)** (`https://plugins.qgis.org/plugins/environmental_data_interpolator/`).

---

## [1.0.0] — 2026-12-01

### Added
- Initial public release of **Environmental Data Interpolator by BCH** (`QGIS 3.28+`, Qt5 & Qt6 compatible, zero external `pip` dependencies), approved on the Official QGIS Plugin Repository as Plugin `#7223`.
- Six-stage spatio-temporal pipeline: schema-adaptive CSV/GPX/KML/KMZ/GeoJSON ingestion, Karney (2013) WGS84 ellipsoidal geodesy, 5-pass multipath spike filtering, Huber IRLS stay-point clustering, 5-regime Space-Time Prism classification, Turn-Damped PCHIP / Joseph-stabilized Kalman–RTS / offline `qgis.analysis` HMM–Viterbi reconstruction, and empirically calibrated 95% uncertainty quantification with leak-free block cross-validation.
- Coordinated 6-layer GeoPackage/memory cartography, 9 policy-compliant basemap presets, A4/A3 vector PDF/SVG/300-DPI PNG print layout composer, dual-backend scientific charts, standalone HTML5 report generator, and native QGIS Processing Toolbox provider (`env_data_interpolator`).

[1.2.0]: https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/releases/tag/v1.0.0
