# Security Policy

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `1.2.x` | :white_check_mark: Supported (Active) |
| `1.1.x` | :white_check_mark: Security fixes via latest `1.x` upgrade |
| `1.0.x` | :white_check_mark: Security fixes via latest `1.x` upgrade |

## Security & Privacy Architecture

- **Zero Arbitrary Code Execution:** No `eval`, `exec`, `pickle`, unsafe `yaml.load`, or shell `subprocess` calls exist anywhere in the runtime plugin (`environmental_data_interpolator/`), enforced continuously by AST compliance tests.
- **Archive & XML Hardening:** `.kmz` archives are validated against path-traversal (`ZipSlip`) and decompression-bomb ratios prior to extraction, and XML/SVG parsers disable external entity resolution.
- **Coordinate Privacy:** Offline reconstruction modes operate 100% locally. Optional OpenStreetMap street fetching queries only coarse study-area bounding boxes, and optional OSRM routing is disabled unless explicitly enabled by the user.

## Reporting a Vulnerability

Please report suspected security or coordinate-privacy vulnerabilities privately via GitHub's **Report a vulnerability** advisory tab (or directly to `b.chaharbakhsh@studenti.polito.it`) rather than opening a public issue. Reports will receive an initial response within 72 hours.
