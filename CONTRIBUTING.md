# Contributing to BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)

Thank you for your interest in contributing to **BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)** (`environmental_data_interpolator`, Official QGIS Plugin `#7223`)! Bug reports, scientific validation datasets, feature proposals, and pull requests are welcome.

---

## Development Setup

The plugin runs on stock **QGIS 3.28+** (`Qt5` & `Qt6`) with **zero external `pip` dependencies** inside the runtime package (`environmental_data_interpolator/`).

1. Clone the repository:
   ```bash
   git clone https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner.git
   cd BCH-Wearable-Sensor-GNSS-Refiner
   ```
2. Symlink or copy `environmental_data_interpolator/` into your QGIS profile plugins directory (`<QGIS_profile>/python/plugins/environmental_data_interpolator`) to test interactively inside QGIS Desktop.

---

## Quality & Compliance Checks Before Submitting a Pull Request

Every pull request is automatically verified by GitHub Actions on Ubuntu 24.04 with headless PyQGIS. Before opening a PR, please run:

```bash
# 1. Static analysis (zero warnings/errors, max line length 120, zero __pycache__ inside package)
find environmental_data_interpolator -name "__pycache__" -exec rm -rf {} +
python3 -B -m flake8 --max-line-length=120 environmental_data_interpolator tests scripts

# 2. Deterministic release archive build & 7-stage plugins.qgis.org compliance validator
python3 -B scripts/package_plugin.py --output dist/environmental_data_interpolator.zip
xvfb-run -a python3 -B scripts/validate_qgis_repo_compliance.py dist/environmental_data_interpolator.zip --offline

# 3. Headless PyQGIS unit, cartography, GUI, and Processing test suites
xvfb-run -a python3 -B -m pytest tests --basetemp="$HOME/.cache/edi_pytest" -q
```

---

## Architectural Guidelines

- **Zero External Runtime Dependencies:** Only Python standard library modules and stock QGIS/PyQGIS bundles (`qgis.*`, `osgeo`, `numpy`, optional `matplotlib` with pure-Qt fallback) may be imported inside `environmental_data_interpolator/`.
- **Qt5 & Qt6 Compatibility:** Route all Qt enums through `qgis.PyQt` / `cartography/compat.py` (never hardcode `PyQt5` or `PyQt6` imports).
- **Network Hygiene:** All network requests must use `QgsNetworkAccessManager` (`QgsBlockingNetworkRequest`) with explicit user control and offline fallbacks.
- **License:** Contributions are licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)** (`SPDX-License-Identifier: GPL-3.0-or-later`).
