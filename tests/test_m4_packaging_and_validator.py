# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""M4 Tests: Deterministic Packaging, 7-Stage Validator, 22 Mutated-ZIP Cases & Docs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from typing import Callable, Optional
import zipfile

import pytest

from scripts.package_plugin import (
    DEFAULT_OUTPUT_ZIP,
    PLUGIN_MAX_UPLOAD_SIZE,
    package_plugin,
)
from scripts.validate_qgis_repo_compliance import validate_plugin_zip

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "environmental_data_interpolator"
DOCS_DIR = REPO_ROOT / "docs"
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = REPO_ROOT / "tests"


def _mutate_zip(
    src_zip: Path,
    dst_zip: Path,
    rename_fn: Optional[Callable[[str], str]] = None,
    drop_pred: Optional[Callable[[str], bool]] = None,
    replace_map: Optional[dict[str, bytes]] = None,
    extra_entries: Optional[list[tuple[str, bytes, int]]] = None,
    mode_override: Optional[dict[str, int]] = None,
) -> Path:
    repl = replace_map or {}
    modes = mode_override or {}
    with zipfile.ZipFile(src_zip, "r") as zin, zipfile.ZipFile(
        dst_zip, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for info in zin.infolist():
            orig_name = info.filename
            if drop_pred is not None and drop_pred(orig_name):
                continue
            new_name = rename_fn(orig_name) if rename_fn is not None else orig_name
            payload = repl.get(orig_name, zin.read(orig_name))
            new_info = zipfile.ZipInfo(filename=new_name, date_time=info.date_time)
            new_info.create_system = 3
            new_info.external_attr = (
                (modes[orig_name] << 16) if orig_name in modes else info.external_attr
            )
            new_info.compress_type = info.compress_type
            zout.writestr(new_info, payload)
        for arc_name, raw_bytes, unix_mode in extra_entries or []:
            e_info = zipfile.ZipInfo(filename=arc_name, date_time=(2026, 1, 1, 0, 0, 0))
            e_info.create_system = 3
            e_info.external_attr = unix_mode << 16
            e_info.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(e_info, raw_bytes)
    return dst_zip


def test_deterministic_packaging_permissions_and_full_compliance(tmp_path: Path) -> None:
    first_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "first.zip")
    second_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "second.zip")

    assert first_zip.is_file()
    assert first_zip.stat().st_size <= PLUGIN_MAX_UPLOAD_SIZE
    h1 = hashlib.sha256(first_zip.read_bytes()).hexdigest()
    h2 = hashlib.sha256(second_zip.read_bytes()).hexdigest()
    assert h1 == h2, "package_plugin() must produce bit-for-bit deterministic SHA-256 archives"

    # Verify DEFAULT_OUTPUT_ZIP strictly read-only without mutating working-tree dist/*.zip
    assert DEFAULT_OUTPUT_ZIP.is_file()
    assert 0 < DEFAULT_OUTPUT_ZIP.stat().st_size <= PLUGIN_MAX_UPLOAD_SIZE
    dist_mtime_ns = DEFAULT_OUTPUT_ZIP.stat().st_mtime_ns
    with zipfile.ZipFile(DEFAULT_OUTPUT_ZIP, "r") as zf_dist, zipfile.ZipFile(
        first_zip, "r"
    ) as zf_first:
        assert zf_dist.testzip() is None
        m4_entries = [
            name
            for name in zf_first.namelist()
            if not name.endswith("/")
            and (
                name
                in {
                    "environmental_data_interpolator/__init__.py",
                    "environmental_data_interpolator/metadata.txt",
                    "environmental_data_interpolator/README.md",
                    "environmental_data_interpolator/plugin.py",
                    "environmental_data_interpolator/dock_widget.py",
                    "environmental_data_interpolator/core/tasks.py",
                }
                or name.startswith("environmental_data_interpolator/gui/")
            )
        ]
        assert len(m4_entries) >= 16
        for m4_entry in m4_entries:
            assert zf_dist.read(m4_entry) == zf_first.read(
                m4_entry
            ), f"Stale M4 entry in dist ZIP: {m4_entry}"

    upstream_modified_after_dist = any(
        p.is_file()
        and "__pycache__" not in p.parts
        and not str(p.relative_to(PKG_ROOT)).startswith("gui/")
        and str(p.relative_to(PKG_ROOT))
        not in {
            "__init__.py",
            "metadata.txt",
            "README.md",
            "plugin.py",
            "dock_widget.py",
            "core/tasks.py",
        }
        and p.stat().st_mtime_ns > dist_mtime_ns
        for p in PKG_ROOT.rglob("*")
    )
    if not upstream_modified_after_dist:
        h_dist = hashlib.sha256(DEFAULT_OUTPUT_ZIP.read_bytes()).hexdigest()
        assert (
            h_dist == h1
        ), "dist/environmental_data_interpolator.zip must match freshly packaged SHA-256"

    with zipfile.ZipFile(first_zip, "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        for req in (
            "environmental_data_interpolator/__init__.py",
            "environmental_data_interpolator/metadata.txt",
            "environmental_data_interpolator/LICENSE",
            "environmental_data_interpolator/README.md",
            "environmental_data_interpolator/plugin.py",
            "environmental_data_interpolator/dock_widget.py",
            "environmental_data_interpolator/core/tasks.py",
            "environmental_data_interpolator/gui/dock_widget.py",
            "environmental_data_interpolator/assets/icon.png",
        ):
            assert req in names

        for info in zf.infolist():
            assert "__pycache__" not in info.filename
            assert not info.filename.endswith(".pyc")
            assert "/tests/" not in info.filename
            assert "/e2e_tests/" not in info.filename
            unix_mode = info.external_attr >> 16
            if info.is_dir() or info.filename.endswith("/"):
                assert unix_mode == 0o040755
            else:
                assert unix_mode == 0o100644
                assert (unix_mode & 0o111) == 0

    res = validate_plugin_zip(
        first_zip, check_urls=False, run_smoke_test=True, run_external_linters=True
    )
    assert res.passed is True, f"Compliance errors: {res.errors}"
    assert res.errors == []

    cli = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPTS_DIR / "validate_qgis_repo_compliance.py"),
            str(first_zip),
            "--offline",
        ],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli.returncode == 0, f"CLI failed:\n{cli.stdout}\n{cli.stderr}"
    assert "PASSED:" in cli.stdout


def test_22_adversarial_mutated_zips_rejected_by_validator(tmp_path: Path) -> None:
    base_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "base.zip")

    with zipfile.ZipFile(base_zip, "r") as zf:
        orig_meta = zf.read("environmental_data_interpolator/metadata.txt").decode("utf-8")
        orig_plugin_py = zf.read("environmental_data_interpolator/plugin.py").decode("utf-8")

    # Cases 1-21 (fast structural, metadata, Bandit-74, secrets, Qt6/ToS & Flake8 checks)
    cases: list[tuple[str, Callable[[Path], Path], str]] = [
        (
            "01_hyphenated_root",
            lambda p: _mutate_zip(
                base_zip,
                p,
                rename_fn=lambda n: n.replace(
                    "environmental_data_interpolator/", "env-data-interpolator/", 1
                ),
            ),
            "INVALID_PACKAGE_NAME",
        ),
        (
            "02_multiple_roots",
            lambda p: _mutate_zip(
                base_zip, p, extra_entries=[("extra_pkg/mod.py", b"x = 1\n", 0o100644)]
            ),
            "MULTIPLE_OR_MISSING_ROOT_DIR",
        ),
        (
            "03_path_traversal",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    ("environmental_data_interpolator/../evil.py", b"x = 1\n", 0o100644)
                ],
            ),
            "PATH_TRAVERSAL",
        ),
        (
            "04_backslash_path",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    ("environmental_data_interpolator\\bad.py", b"x = 1\n", 0o100644)
                ],
            ),
            "PATH_BACKSLASH",
        ),
        (
            "05_drive_letter",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    ("C:environmental_data_interpolator/bad.py", b"x = 1\n", 0o100644)
                ],
            ),
            "PATH_DRIVE_LETTER",
        ),
        (
            "06_bytecode_pyc",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/__pycache__/mod.cpython-312.pyc",
                        b"\x00\x01",
                        0o100644,
                    )
                ],
            ),
            "BYTECODE_ARTIFACT",
        ),
        (
            "07_hidden_dotfiles",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    ("environmental_data_interpolator/.gitignore", b"*.pyc\n", 0o100644)
                ],
            ),
            "FILE_HIDDEN",
        ),
        (
            "08_bundled_tests_dir",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    ("environmental_data_interpolator/tests/test_x.py", b"x = 1\n", 0o100644)
                ],
            ),
            "FORBIDDEN_SEGMENT",
        ),
        (
            "09_suspicious_binary_and_shell",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    ("environmental_data_interpolator/helper.sh", b"#!/bin/sh\n", 0o100644),
                    ("environmental_data_interpolator/native.so", b"\x7fELF", 0o100644),
                ],
            ),
            "FILE_SUSPICIOUS",
        ),
        (
            "10_executable_regular_file",
            lambda p: _mutate_zip(
                base_zip,
                p,
                mode_override={"environmental_data_interpolator/plugin.py": 0o100755},
            ),
            "FILE_EXECUTABLE",
        ),
        (
            "11_missing_license_and_classfactory",
            lambda p: _mutate_zip(
                base_zip,
                p,
                drop_pred=lambda n: n == "environmental_data_interpolator/LICENSE",
                replace_map={"environmental_data_interpolator/__init__.py": b"X = 1\n"},
            ),
            "MISSING_LICENSE",
        ),
        (
            "12_svg_icon_in_metadata",
            lambda p: _mutate_zip(
                base_zip,
                p,
                replace_map={
                    "environmental_data_interpolator/metadata.txt": orig_meta.replace(
                        "icon=assets/icon.png", "icon=assets/bch_icon.svg"
                    ).encode("utf-8")
                },
            ),
            "ICON_SVG_FORBIDDEN",
        ),
        (
            "13_deprecated_supports_qt6",
            lambda p: _mutate_zip(
                base_zip,
                p,
                replace_map={
                    "environmental_data_interpolator/metadata.txt": (
                        orig_meta + "\nsupportsQt6=True\n"
                    ).encode("utf-8")
                },
            ),
            "DEPRECATED_SUPPORTS_QT6",
        ),
        (
            "14_experimental_true_and_no_provider_flag",
            lambda p: _mutate_zip(
                base_zip,
                p,
                replace_map={
                    "environmental_data_interpolator/metadata.txt": orig_meta.replace(
                        "experimental=False", "experimental=True"
                    )
                    .replace("hasProcessingProvider=True", "hasProcessingProvider=False")
                    .encode("utf-8")
                },
            ),
            "METADATA_EXPERIMENTAL",
        ),
        (
            "15_invalid_metadata_fields",
            lambda p: _mutate_zip(
                base_zip,
                p,
                replace_map={
                    "environmental_data_interpolator/metadata.txt": orig_meta.replace(
                        "name=BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)",
                        "name=My Awesome QGIS Plugin",
                    )
                    .replace("author=Behzad Chaharbakhsh", "author=Behzad/Chaharbakhsh")
                    .replace(
                        "tracker=https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/issues",
                        "tracker=http://bugs",
                    )
                    .encode("utf-8")
                },
            ),
            "METADATA_NAME_PLUGIN_WORD",
        ),
        (
            "16_bandit_b101_assert_and_b108_tmp",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/core/bad_b101.py",
                        ("TMP_P = '/" + "tmp/out.png'\nassert TMP_P\n").encode("utf-8"),
                        0o100644,
                    )
                ],
            ),
            "B101",
        ),
        (
            "17_bandit_b110_pass_and_b112_continue",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/core/bad_b110.py",
                        (
                            "def f():\n"
                            "    for _ in range(2):\n"
                            "        try:\n"
                            "            int('x')\n"
                            "        except Exception:\n"
                            "            continue\n"
                            "    try:\n"
                            "        int('y')\n"
                            "    except Exception:\n"
                            "        pass\n"
                        ).encode("utf-8"),
                        0o100644,
                    )
                ],
            ),
            "B110",
        ),
        (
            "18_bandit_b310_urlopen",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/core/bad_url.py",
                        b"import urllib.request\nurllib.request.urlopen('https://example.com')\n",
                        0o100644,
                    )
                ],
            ),
            "B310",
        ),
        (
            "19_bandit_random_xml_pickle_subprocess",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/core/bad_imports.py",
                        (
                            "import random\nimport xml.etree.ElementTree\n"
                            "import pickle\nimport subprocess\n"
                        ).encode("utf-8"),
                        0o100644,
                    )
                ],
            ),
            "B405",
        ),
        (
            "20_hardcoded_secret_tokens",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/core/leaked_tok.py",
                        ("TOK = '" + "ghp_" + ("A" * 38) + "'\n").encode("utf-8"),
                        0o100644,
                    )
                ],
            ),
            "SECRET_DETECTED",
        ),
        (
            "21_pyqt5_qtchart_qtwidgets_qaction_google_scipy_flake8",
            lambda p: _mutate_zip(
                base_zip,
                p,
                extra_entries=[
                    (
                        "environmental_data_interpolator/core/bad_qt.py",
                        (
                            "from PyQt5.QtWidgets import QLabel\n"
                            "from qgis.PyQt.QtWidgets import QAction\n"
                            "from qgis.PyQt.QtChart import QChart\n"
                            "import scipy\n"
                            "TILE = 'https://mt1.google.com/vt/lyrs=s'\n"
                            + ("LONG_VAR = '" + ("x" * 135) + "'\n")
                        ).encode("utf-8"),
                        0o100644,
                    )
                ],
            ),
            "QT_DIRECT_PYQT5_IMPORT",
        ),
    ]

    for case_name, builder, expected_code in cases:
        mut_path = builder(tmp_path / f"{case_name}.zip")
        need_linters = case_name.startswith("21_")
        res = validate_plugin_zip(
            mut_path,
            check_urls=False,
            run_smoke_test=False,
            run_external_linters=need_linters,
        )
        assert res.passed is False, f"Expected failure on {case_name}"
        joined = "\n".join(res.errors)
        assert expected_code in joined, (
            f"Expected {expected_code!r} in {case_name} errors, got:\n{joined}"
        )

    # Case 21b: Dedicated Flake8 line-length violation caught by Stage 6 external Flake8
    flake8_zip = _mutate_zip(
        base_zip,
        tmp_path / "21b_pure_flake8_long_line.zip",
        extra_entries=[
            (
                "environmental_data_interpolator/core/too_long.py",
                ("# SPDX-License-Identifier: GPL-3.0-or-later\nX = '" + ("a" * 130) + "'\n").encode(
                    "utf-8"
                ),
                0o100644,
            )
        ],
    )
    res_f8 = validate_plugin_zip(
        flake8_zip, check_urls=False, run_smoke_test=False, run_external_linters=True
    )
    assert res_f8.passed is False
    assert any("FLAKE8:" in err for err in res_f8.errors), res_f8.errors

    # Case 22: Live Stock-QGIS subprocess blocker test (unguarded top-level matplotlib import)
    injected_plugin_py = orig_plugin_py + "\n\nimport matplotlib  # noqa: E402\n\n_ = matplotlib\n"
    case22_zip = _mutate_zip(
        base_zip,
        tmp_path / "22_unguarded_matplotlib_top_import.zip",
        replace_map={
            "environmental_data_interpolator/plugin.py": injected_plugin_py.encode("utf-8")
        },
    )
    res22 = validate_plugin_zip(
        case22_zip, check_urls=False, run_smoke_test=True, run_external_linters=True
    )
    assert res22.passed is False
    assert any("STOCK_QGIS_SMOKE_FAILED" in err for err in res22.errors), res22.errors


def test_concurrent_packaging_same_target_no_part_race(tmp_path: Path) -> None:
    shared_out = tmp_path / "concurrent_out" / "environmental_data_interpolator.zip"

    def _worker(_idx: int) -> str:
        built = package_plugin(source_dir=PKG_ROOT, output_zip=shared_out)
        return hashlib.sha256(built.read_bytes()).hexdigest()

    with ThreadPoolExecutor(max_workers=6) as pool:
        digests = list(pool.map(_worker, range(12)))

    expected_sha = hashlib.sha256(shared_out.read_bytes()).hexdigest()
    assert all(d == expected_sha for d in digests)
    leftover_parts = list(shared_out.parent.glob("*.part"))
    assert leftover_parts == []


def test_validator_corrupt_crc_and_bitflipped_deflate_no_traceback_and_json_cli(
    tmp_path: Path,
) -> None:
    base_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "clean.zip")
    orig_bytes = base_zip.read_bytes()

    with zipfile.ZipFile(base_zip, "r") as zf:
        info = zf.getinfo("environmental_data_interpolator/LICENSE")
        fn_len = len(info.filename.encode("utf-8"))
        extra_len = len(info.extra)
        local_crc_offset = info.header_offset + 14
        stream_offset = info.header_offset + 30 + fn_len + extra_len + 10

    # 1. Corrupt local-header CRC-32 on LICENSE
    local_crc_raw = bytearray(orig_bytes)
    bad_crc_val = (info.CRC ^ 0xFFFFFFFF) & 0xFFFFFFFF
    struct.pack_into("<I", local_crc_raw, local_crc_offset, bad_crc_val)
    bad_local_crc_zip = tmp_path / "bad_local_crc.zip"
    bad_local_crc_zip.write_bytes(bytes(local_crc_raw))

    # 2. Corrupt both local and central-directory CRC-32 so ZipFile.testzip() returns bad_crc
    orig_crc_bytes = struct.pack("<I", info.CRC)
    bad_crc_bytes = struct.pack("<I", bad_crc_val)
    bad_cd_crc_zip = tmp_path / "bad_cd_crc.zip"
    bad_cd_crc_zip.write_bytes(orig_bytes.replace(orig_crc_bytes, bad_crc_bytes))

    # 3. Flip deflate compressed payload byte so ZipFile.testzip() triggers zlib.error
    flip_raw = bytearray(orig_bytes)
    flip_raw[stream_offset] ^= 0xFF
    flipped_zip = tmp_path / "flipped_huffman.zip"
    flipped_zip.write_bytes(bytes(flip_raw))

    for corrupt_zip in (bad_local_crc_zip, bad_cd_crc_zip, flipped_zip):
        res = validate_plugin_zip(
            corrupt_zip, check_urls=False, run_smoke_test=False, run_external_linters=False
        )
        assert res.passed is False
        assert any("CRC / decompression check failed" in e for e in res.errors), res.errors

        cli = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "validate_qgis_repo_compliance.py"),
                str(corrupt_zip),
                "--offline",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert cli.returncode == 1
        assert "Traceback" not in cli.stderr
        payload = json.loads(cli.stdout)
        assert payload["passed"] is False
        assert any("CRC / decompression check failed" in e for e in payload["errors"])


def test_validator_blocks_importfrom_submodule_and_qtwidgets_qaction_bypasses(
    tmp_path: Path,
) -> None:
    base_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "base_bypass.zip")
    with zipfile.ZipFile(base_zip, "r") as zf:
        orig_plugin_py = zf.read("environmental_data_interpolator/plugin.py").decode("utf-8")

    bypass_snippets: list[tuple[str, str, str]] = [
        (
            "bypass_A_from_qgis_pyqt_import_qtchart",
            "\n\ndef _h() -> object:\n    from qgis.PyQt import QtChart\n\n    return QtChart\n",
            "QT_BROKEN_QTCHART_IMPORT",
        ),
        (
            "bypass_B_from_xml_import_etree",
            "\n\ndef _h() -> object:\n    from xml import etree\n\n    return etree\n",
            "B405",
        ),
        (
            "bypass_C_from_urllib_import_request",
            "\n\ndef _h(u: str) -> object:\n    from urllib import request\n\n"
            "    return request.Request(u)\n",
            "B310",
        ),
        (
            "bypass_D_qtwidgets_dot_qaction",
            "\n\ndef _h() -> object:\n    from qgis.PyQt import QtWidgets\n\n"
            "    return QtWidgets.QAction\n",
            "QT6_INCOMPATIBLE",
        ),
        (
            "bypass_E_aliased_qtwidgets_and_xml_attr",
            "\n\ndef _h() -> tuple[object, object]:\n"
            "    from qgis.PyQt import QtWidgets as qw\n"
            "    import xml\n\n"
            "    return (qw.QAction, xml.etree)\n",
            "QT6_INCOMPATIBLE",
        ),
    ]

    for name, snippet, expected_code in bypass_snippets:
        zpath = _mutate_zip(
            base_zip,
            tmp_path / f"{name}.zip",
            replace_map={
                "environmental_data_interpolator/plugin.py": (orig_plugin_py + snippet).encode(
                    "utf-8"
                )
            },
        )
        res = validate_plugin_zip(
            zpath, check_urls=False, run_smoke_test=False, run_external_linters=False
        )
        assert res.passed is False, f"Bypass {name} unexpectedly passed!"
        joined = "\n".join(res.errors)
        assert expected_code in joined, f"Expected {expected_code} in {name}, got:\n{joined}"


@pytest.mark.parametrize(
    "doc_path,required_tokens",
    [
        (
            DOCS_DIR / "METHODOLOGY.md",
            (
                "7,147",
                "1,666",
                "16.43",
                "EPSG:32632",
                "kalman_rts",
                "turn_damped_pchip",
            ),
        ),
        (
            PKG_ROOT / "README.md",
            (
                "Version 1.2.0",
                "env_data_interpolator:reconstruct_trajectory",
                "Citation is a request and is not an additional condition of the GNU GPL.",
                "GPL-3.0-or-later",
            ),
        ),
    ],
)
def test_documentation_deliverables_complete(
    doc_path: Path, required_tokens: tuple[str, ...]
) -> None:
    assert doc_path.is_file()
    content = doc_path.read_text(encoding="utf-8")
    for token in required_tokens:
        assert token in content, f"Missing {token!r} in {doc_path}"


def test_validator_rejects_bzip2_lzma_and_corrupt_lzma_without_traceback(
    tmp_path: Path,
) -> None:
    base_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "base_comp.zip")

    def _repack_with_compression(dst: Path, comp_method: int) -> Path:
        with zipfile.ZipFile(base_zip, "r") as zin, zipfile.ZipFile(
            dst, "w", compression=comp_method
        ) as zout:
            for info in zin.infolist():
                payload = zin.read(info.filename)
                n_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                n_info.create_system = 3
                n_info.external_attr = info.external_attr
                n_info.compress_type = comp_method
                zout.writestr(n_info, payload)
        return dst

    bzip2_zip = _repack_with_compression(tmp_path / "bzip2_plugin.zip", zipfile.ZIP_BZIP2)
    lzma_zip = _repack_with_compression(tmp_path / "lzma_plugin.zip", zipfile.ZIP_LZMA)

    # Bit-flip payload byte inside LZMA stream to confirm zero _lzma.LZMAError tracebacks
    lzma_raw = bytearray(lzma_zip.read_bytes())
    with zipfile.ZipFile(lzma_zip, "r") as zf_lz:
        lic_info = zf_lz.getinfo("environmental_data_interpolator/LICENSE")
        fn_len = len(lic_info.filename.encode("utf-8"))
        ex_len = len(lic_info.extra)
        payload_off = lic_info.header_offset + 30 + fn_len + ex_len + 8
    lzma_raw[payload_off] ^= 0xFF
    corrupt_lzma_zip = tmp_path / "corrupt_lzma_plugin.zip"
    corrupt_lzma_zip.write_bytes(bytes(lzma_raw))

    for target_zip in (bzip2_zip, lzma_zip, corrupt_lzma_zip):
        res = validate_plugin_zip(
            target_zip, check_urls=False, run_smoke_test=False, run_external_linters=False
        )
        assert res.passed is False
        assert any("UNSUPPORTED_COMPRESSION" in err for err in res.errors), res.errors

        cli = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "validate_qgis_repo_compliance.py"),
                str(target_zip),
                "--offline",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert cli.returncode == 1
        assert "Traceback" not in cli.stderr
        parsed = json.loads(cli.stdout)
        assert parsed["passed"] is False
        assert any("UNSUPPORTED_COMPRESSION" in err for err in parsed["errors"])


def test_validator_rejects_malformed_ipv6_and_invalid_ports_in_metadata_urls(
    tmp_path: Path,
) -> None:
    from scripts.validate_qgis_repo_compliance import _probe_url_live

    base_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "base_url.zip")
    with zipfile.ZipFile(base_zip, "r") as zf:
        orig_meta = zf.read("environmental_data_interpolator/metadata.txt").decode("utf-8")

    bad_urls = [
        ("bad_ipv6", "https://[::1/issues"),
        ("alpha_port", "https://github.com:abc/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/issues"),
        ("high_port", "https://github.com:99999/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/issues"),
    ]
    for label, bad_tracker in bad_urls:
        probe_err = _probe_url_live("tracker", bad_tracker)
        assert probe_err is not None and "metadata.txt" in probe_err

        mut_meta = (
            orig_meta.replace(
                "tracker=https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner/issues",
                f"tracker={bad_tracker}",
            )
            .replace(
                "repository=https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner",
                f"repository={bad_tracker}",
            )
            .replace(
                "homepage=https://github.com/Behzad-Chaharbakhsh/BCH-Wearable-Sensor-GNSS-Refiner",
                f"homepage={bad_tracker}",
            )
            .encode("utf-8")
        )
        zpath = _mutate_zip(
            base_zip,
            tmp_path / f"{label}.zip",
            replace_map={"environmental_data_interpolator/metadata.txt": mut_meta},
        )
        for check_live in (False, True):
            res = validate_plugin_zip(
                zpath, check_urls=check_live, run_smoke_test=False, run_external_linters=False
            )
            assert res.passed is False
            assert any("METADATA_INVALID_URL" in e for e in res.errors), res.errors

        for mode_flag in ("--offline", "--check-urls"):
            cli = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "validate_qgis_repo_compliance.py"),
                    str(zpath),
                    mode_flag,
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
                check=False,
            )
            assert cli.returncode == 1
            assert "Traceback" not in cli.stderr
            data = json.loads(cli.stdout)
            assert data["passed"] is False
            assert any("METADATA_INVALID_URL" in e for e in data["errors"])


def test_validator_blocks_shadowed_aliases_chained_owners_and_dynamic_imports(
    tmp_path: Path,
) -> None:
    base_zip = package_plugin(source_dir=PKG_ROOT, output_zip=tmp_path / "base_ast.zip")
    with zipfile.ZipFile(base_zip, "r") as zf:
        orig_plugin_py = zf.read("environmental_data_interpolator/plugin.py").decode("utf-8")

    evasion_cases: list[tuple[str, str, str]] = [
        (
            "shadow_qtwidgets_qaction",
            "\n\ndef _f1() -> object:\n    from qgis.PyQt import QtWidgets as w\n\n"
            "    return w.QAction\n\n\ndef _f2() -> object:\n"
            "    from qgis.PyQt import QtGui as w\n\n    return w.QIcon\n",
            "QT6_INCOMPATIBLE",
        ),
        (
            "shadow_urllib_request",
            "\n\ndef _f1(url: str) -> object:\n    import urllib as u\n\n"
            "    return u.request.Request(url)\n\n\ndef _f2() -> str:\n"
            "    import os as u\n\n    return u.getcwd()\n",
            "B310",
        ),
        (
            "shadow_xml_etree",
            "\n\ndef _f1() -> object:\n    import xml as x\n\n    return x.etree\n\n\n"
            "def _f2() -> float:\n    import math as x\n\n    return x.sqrt(4.0)\n",
            "B405",
        ),
        (
            "chained_os_path_os_system",
            "\n\ndef _f1() -> int:\n    import os\n\n    return os.path.os.system('id')\n",
            "B605/B606",
        ),
        (
            "dunder_import_xml_etree",
            "\n\ndef _f1() -> object:\n    return __import__('xml.etree.ElementTree')\n",
            "B405",
        ),
        (
            "importlib_urllib_request",
            "\n\ndef _f1() -> object:\n    import importlib\n\n"
            "    return importlib.import_module('urllib.request')\n",
            "B310",
        ),
        (
            "aliased_importlib_concat_scipy",
            "\n\ndef _f1() -> object:\n    from importlib import import_module as im\n\n"
            "    return im('sci' + 'py')\n",
            "STOCK_QGIS_NO_SCIPY",
        ),
    ]

    for case_id, snippet, expected_token in evasion_cases:
        zpath = _mutate_zip(
            base_zip,
            tmp_path / f"{case_id}.zip",
            replace_map={
                "environmental_data_interpolator/plugin.py": (orig_plugin_py + snippet).encode(
                    "utf-8"
                )
            },
        )
        res = validate_plugin_zip(
            zpath, check_urls=False, run_smoke_test=False, run_external_linters=False
        )
        assert res.passed is False, f"Evasion {case_id} unexpectedly passed!"
        joined = "\n".join(res.errors)
        assert expected_token in joined, (
            f"Expected {expected_token!r} in {case_id} errors, got:\n{joined}"
        )


def test_zero_flake8_issues_across_package_scripts_and_m4_tests() -> None:
    m4_tests = [str(p) for p in sorted(TESTS_DIR.glob("test_m4_*.py"))]
    assert len(m4_tests) == 3
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "flake8",
            "--max-line-length=120",
            str(PKG_ROOT),
            str(SCRIPTS_DIR),
            *m4_tests,
        ],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Flake8 issues:\n{proc.stdout}\n{proc.stderr}"
