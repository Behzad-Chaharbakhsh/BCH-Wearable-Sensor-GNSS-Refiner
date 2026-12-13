# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""QGIS plugin package root for BCH Wearable & Mobile Sensor GPS/GNSS Scientific Refiner (EDI)."""

from __future__ import annotations

__version__ = "1.2.0"


def classFactory(iface: object) -> object:  # noqa: N802
    """Instantiate the QGIS plugin entrypoint required by plugins.qgis.org."""
    from .plugin import EnvDataInterpolatorPlugin

    return EnvDataInterpolatorPlugin(iface)


__all__ = ["__version__", "classFactory"]
