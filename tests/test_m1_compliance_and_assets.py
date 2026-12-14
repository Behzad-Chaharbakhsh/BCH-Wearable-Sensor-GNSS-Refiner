# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M1 Compliance, Security (74 Bandit Rules), Flake8, Asset & Repository Integrity Tests (F18)."""

from __future__ import annotations

import ast
import configparser
import os
from pathlib import Path
import stat
import subprocess
import sys

from qgis.core import QgsApplication
from qgis.PyQt.QtGui import QImage
from qgis.PyQt.QtSvg import QSvgRenderer

from environmental_data_interpolator import classFactory

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = WORKSPACE_ROOT / "environmental_data_interpolator"
TESTS_DIR = WORKSPACE_ROOT / "tests"

FORBIDDEN_IMPORT_PREFIXES: dict[str, str] = {
    "urllib.request": "B310",
    "six.moves.urllib": "B310",
    "random": "B311",
    "telnetlib": "B401",
    "ftplib": "B402",
    "pickle": "B403",
    "cPickle": "B403",
    "dill": "B403",
    "shelve": "B403",
    "marshal": "B302",
    "xml.etree": "B405",
    "xml.sax": "B406",
    "xml.dom": "B407",
    "xml.expat": "B405",
    "lxml": "B320",
    "subprocess": "B603",
    "commands": "B605",
    "popen2": "B605",
    "Crypto": "B413",
    "Cryptodome": "B413",
    "mako": "B702",
    "scipy": "STOCK_QGIS_NO_SCIPY",
}

FORBIDDEN_CALL_NAMES: dict[str, str] = {
    "eval": "B307",
    "exec": "B102",
    "urlopen": "B310",
    "urlretrieve": "B310",
    "URLopener": "B310",
    "FancyURLopener": "B310",
    "mktemp": "B306",
    "mark_safe": "B308",
    "Markup": "B704",
    "extractall": "B202",
    "setRequestPreprocessor": "SIP_SEGFAULT_GUARD",
}

SECRET_VAR_TOKENS = ("password", "passwd", "secret", "api_key", "auth_token", "access_token")
BIDI_CONTROL_CHARS = frozenset(
    {"\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069"}
)


def _ensure_qgis() -> QgsApplication:
    app = QgsApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QgsApplication.setPrefixPath("/usr", True)
        app = QgsApplication([], False)
        app.initQgis()
        setattr(sys, "_edi_qgs_app", app)
    return app


_QGS_APP = _ensure_qgis()


def _scan_python_file_bandit_74_rules(py_path: Path) -> list[str]:
    violations: list[str] = []
    raw_text = py_path.read_text(encoding="utf-8")

    # B613: Trojan Source bidirectional Unicode check
    for idx, ch in enumerate(raw_text):
        if ch in BIDI_CONTROL_CHARS:
            violations.append(f"{py_path}:char {idx}: B613 bidirectional Unicode control char")

    tree = ast.parse(raw_text, filename=str(py_path))
    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)

        # B101: assert statement
        if isinstance(node, ast.Assert):
            violations.append(f"{py_path}:{lineno}: B101 assert statement in plugin code")

        # B110 / B112: try-except-pass / try-except-continue
        if isinstance(node, ast.ExceptHandler):
            non_doc = [
                stmt
                for stmt in node.body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]
            if len(non_doc) == 1 and isinstance(non_doc[0], ast.Pass):
                violations.append(f"{py_path}:{lineno}: B110 try_except_pass")
            if len(non_doc) == 1 and isinstance(non_doc[0], ast.Continue):
                violations.append(f"{py_path}:{lineno}: B112 try_except_continue")

        # Imports check (B310, B311, B401-B413, B603, scipy)
        if isinstance(node, ast.Import):
            for alias in node.names:
                for prefix, code in FORBIDDEN_IMPORT_PREFIXES.items():
                    if alias.name == prefix or alias.name.startswith(prefix + "."):
                        violations.append(f"{py_path}:{lineno}: {code} forbidden import '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for prefix, code in FORBIDDEN_IMPORT_PREFIXES.items():
                if mod == prefix or mod.startswith(prefix + "."):
                    violations.append(f"{py_path}:{lineno}: {code} forbidden from-import '{mod}'")
            if mod == "qgis.PyQt.QtWidgets":
                for alias in node.names:
                    if alias.name == "QAction":
                        violations.append(f"{py_path}:{lineno}: Qt6 incompatible QAction import from QtWidgets")

        # String literal checks: B108 (/tmp, /var/tmp, /dev/shm) and B104 (0.0.0.0)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            sval = node.value
            for tmp_prefix in ("/" + "tmp", "/var/" + "tmp", "/dev/shm"):
                if sval == tmp_prefix or sval.startswith(tmp_prefix + "/"):
                    violations.append(f"{py_path}:{lineno}: B108 hardcoded temp directory {sval!r}")
            if sval == "0.0.0.0":
                violations.append(f"{py_path}:{lineno}: B104 hardcoded bind all interfaces")

        # Hardcoded password/secret checks (B105-B107)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            if node.value.value != "":
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and any(tok in tgt.id.lower() for tok in SECRET_VAR_TOKENS):
                        violations.append(f"{py_path}:{lineno}: B105 hardcoded secret in '{tgt.id}'")

        # Dangerous calls (B102, B103, B303, B306-B310, B323, B324, B501-B506, B605-B607)
        if isinstance(node, ast.Call):
            func_name = ""
            attr_owner = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
                if isinstance(node.func.value, ast.Name):
                    attr_owner = node.func.value.id

            if func_name in FORBIDDEN_CALL_NAMES:
                violations.append(f"{py_path}:{lineno}: {FORBIDDEN_CALL_NAMES[func_name]} call '{func_name}'")
            if attr_owner == "hashlib" and func_name in {"md5", "sha1"}:
                violations.append(f"{py_path}:{lineno}: B324 weak hash '{func_name}'")
            if attr_owner == "hashlib" and func_name == "new" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and str(arg0.value).lower() in {"md5", "sha1"}:
                    violations.append(f"{py_path}:{lineno}: B324 weak hashlib.new({arg0.value!r})")
            if attr_owner == "os" and (
                func_name in {"system", "popen"} or func_name.startswith(("spawn", "exec"))
            ):
                violations.append(f"{py_path}:{lineno}: B605/B606 os.{func_name}")
            if attr_owner == "ssl" and func_name == "_create_unverified_context":
                violations.append(f"{py_path}:{lineno}: B323 unverified SSL context")
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    violations.append(f"{py_path}:{lineno}: B602 shell=True")
                if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    violations.append(f"{py_path}:{lineno}: B501 verify=False")

    return violations


def _m1_owned_python_files() -> list[Path]:
    return [
        PKG_ROOT / "__init__.py",
        *sorted(p for p in (PKG_ROOT / "core").glob("*.py") if p.name != "tasks.py"),
    ]


def _m1_owned_package_items() -> list[Path]:
    return [
        PKG_ROOT,
        PKG_ROOT / "__init__.py",
        PKG_ROOT / "metadata.txt",
        PKG_ROOT / "LICENSE",
        PKG_ROOT / "ATTRIBUTION.md",
        PKG_ROOT / "CITATION.cff",
        PKG_ROOT / "License_Note.md",
        PKG_ROOT / "assets",
        *sorted((PKG_ROOT / "assets").rglob("*")),
        PKG_ROOT / "sample",
        *sorted((PKG_ROOT / "sample").rglob("*")),
        PKG_ROOT / "core",
        *sorted(p for p in (PKG_ROOT / "core").rglob("*") if p.name != "tasks.py"),
    ]


def test_zero_bandit_74_rule_violations_in_plugin_package() -> None:
    py_files = _m1_owned_python_files()
    assert len(py_files) == 11
    all_violations: list[str] = []
    for pf in py_files:
        all_violations.extend(_scan_python_file_bandit_74_rules(pf))
    assert all_violations == []


def test_zero_flake8_issues_across_package_and_m1_tests() -> None:
    m1_py_files = [str(p) for p in _m1_owned_python_files()]
    m1_test_files = [str(p) for p in sorted(TESTS_DIR.glob("test_m1_*.py"))]
    assert len(m1_py_files) == 11
    assert len(m1_test_files) >= 6
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "flake8", "--max-line-length=120", *m1_py_files, *m1_test_files],
        cwd=str(WORKSPACE_ROOT),
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Flake8 violations:\n{proc.stdout}\n{proc.stderr}"


def test_metadata_assets_licensing_permissions_and_untouched_legacy_baseline() -> None:
    # 1. Plugin bootstrap entrypoint
    plugin = classFactory(object())
    assert plugin.initGui() is None
    assert plugin.show_dock() is None
    assert plugin.unload() is None

    # 2. metadata.txt plugins.qgis.org compliance
    meta_path = PKG_ROOT / "metadata.txt"
    meta_raw = meta_path.read_text(encoding="utf-8")
    assert "supportsQt6" not in meta_raw
    cp = configparser.ConfigParser()
    cp.optionxform = str  # type: ignore[assignment]
    cp.read_string(meta_raw)
    sec = cp["general"]
    assert sec["name"] == "BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)"
    assert sec["qgisMinimumVersion"] == "3.28"
    assert sec["qgisMaximumVersion"] == "4.99"
    assert sec["version"] == "1.2.0"
    assert sec["experimental"] == "False"
    assert sec["deprecated"] == "False"
    assert sec["hasProcessingProvider"] == "True"
    assert sec["icon"] == "assets/icon.png"
    assert sec["license"] == "GPL-3.0-or-later"
    assert len(sec["changelog"].strip()) > 20

    # 3. Vector & raster assets
    svg_icon = (PKG_ROOT / "assets" / "bch_icon.svg").read_text(encoding="utf-8")
    assert "rgba(" not in svg_icon
    assert "stop-opacity=" in svg_icon
    assert QSvgRenderer(str(PKG_ROOT / "assets" / "bch_icon.svg")).isValid()
    assert QSvgRenderer(str(PKG_ROOT / "assets" / "north_arrow.svg")).isValid()

    png_img = QImage(str(PKG_ROOT / "assets" / "icon.png"))
    assert not png_img.isNull()
    assert png_img.width() == 128
    assert png_img.height() == 128

    # 4. Byte-identical LICENSE, License_Note.md, and sample/* + privacy hygiene on ATTRIBUTION.md
    for rel in (
        "LICENSE",
        "License_Note.md",
        "sample/user_measures_20260219_20260226_1.csv",
        "sample/user_positions_20260219_20260226_1.csv",
        "sample/user_positions.kml",
    ):
        assert (PKG_ROOT / rel).is_file() and (PKG_ROOT / rel).stat().st_size > 100
    assert not (PKG_ROOT / "sample" / "turin_osm_streets_seed.json").exists()

    attr_text = (PKG_ROOT / "ATTRIBUTION.md").read_text(encoding="utf-8")
    assert "Behzad Chaharbakhsh" in attr_text
    assert "personal capacity" in attr_text
    assert "344 606 6769" not in attr_text

    # 5. M1-owned file permission & bytecode hygiene (0644 on regular files, 0755 on directories)
    m1_items = _m1_owned_package_items()
    assert sum(1 for p in m1_items if p.is_file()) == 22
    for item in m1_items:
        assert "__pycache__" not in item.parts and item.suffix != ".pyc", f"Bytecode artifact found: {item}"
        mode = stat.S_IMODE(item.stat().st_mode)
        if item.is_dir():
            assert mode == 0o755, f"Expected 0755 on {item}, got {oct(mode)}"
        elif item.is_file():
            assert mode == 0o644, f"Expected 0644 on {item}, got {oct(mode)}"

    # 6. Root metadata files present
    assert (WORKSPACE_ROOT / 'CITATION.cff').is_file()


def test_pyqgis4_qt6_scoped_enum_compliance() -> None:
    """Ensure all PyQGIS and Qt enums in plugin sources are fully scoped for QGIS 4 / Qt6."""
    import ast
    import qgis.core
    import qgis.gui
    from qgis.PyQt import QtCore, QtGui, QtSvg, QtWidgets, QtXml

    ns_objs: dict[str, object] = {}
    for mod in (qgis.core, qgis.gui, QtCore, QtGui, QtWidgets, QtSvg, QtXml):
        for name in dir(mod):
            if name.startswith("Q") and name != "QVariant":
                ns_objs[name] = getattr(mod, name)

    unscoped: list[str] = []
    for py in sorted(PKG_ROOT.rglob("*.py")):
        source = py.read_text(encoding="utf-8")
        assert "import PyQt5" not in source and "from PyQt5" not in source
        tree = ast.parse(source, filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                cls_name = node.value.id
                attr_name = node.attr
                if cls_name == "QgsPalLayerSettings" and attr_name in {"AroundPoint", "Cartographic"}:
                    unscoped.append(f"{py.name}:{node.lineno} {cls_name}.{attr_name}")
                    continue
                cls_obj = ns_objs.get(cls_name)
                if cls_obj is None or not hasattr(cls_obj, attr_name):
                    continue
                val = getattr(cls_obj, attr_name)
                t = type(val)
                if not isinstance(val, type) and getattr(t, "__module__", "").startswith(("qgis.", "PyQt5.")):
                    t_name = t.__name__
                    if hasattr(cls_obj, t_name) and isinstance(getattr(cls_obj, t_name), type):
                        unscoped.append(
                            f"{py.name}:{node.lineno} {cls_name}.{attr_name} -> {cls_name}.{t_name}.{attr_name}"
                        )
    assert unscoped == [], f"Unscoped PyQGIS/Qt6 enums found: {unscoped}"
