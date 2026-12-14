# SPDX-FileCopyrightText: 2026 Behzad Chaharbakhsh
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cancellable QgsTask wrappers isolating background workers from QWidget, iface, and QgsProject."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Callable, Optional, Sequence

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsFeatureRequest,
    QgsFeedback,
    QgsMessageLog,
    QgsTask,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QEventLoop, QObject, QTimer, pyqtSignal

from ..analytics.charts import ChartEngine
from ..analytics.html_report import generate_html_report
from ..cartography.compat import LOG_TAG, is_layer_alive
from .io_handlers import (
    load_measures_csv,
    load_positions_file,
    write_merged_csv,
    write_merged_geojson,
)
from .merge_engine import MergeEngine
from .models import (
    EngineOptions,
    MeasureRecord,
    MergeResult,
    PositionRecord,
    ValidationReport,
)
from .validation import CrossValidator

_ACTIVE_TASKS: set[QgsTask] = set()


def _resolve_can_cancel_flag() -> object:
    """Resolve QgsTask CanCancel flag safely across QGIS 3.28-3.36 (PyQt5) and 3.38+/4.x (PyQt6)."""
    flag_ns = getattr(QgsTask, "Flag", None)
    if flag_ns is not None and hasattr(flag_ns, "CanCancel"):
        return getattr(flag_ns, "CanCancel")
    return QgsTask.CanCancel


def _resolve_done_task_statuses() -> tuple[object, ...]:
    """Resolve QgsTask Complete/Terminated status enums across PyQt5 and PyQt6."""
    status_ns = getattr(QgsTask, "TaskStatus", None)
    if (
        status_ns is not None
        and hasattr(status_ns, "Complete")
        and hasattr(status_ns, "Terminated")
    ):
        return (getattr(status_ns, "Complete"), getattr(status_ns, "Terminated"))
    return (QgsTask.Complete, QgsTask.Terminated)


TASK_CAN_CANCEL = _resolve_can_cancel_flag()
DONE_TASK_STATUSES = _resolve_done_task_statuses()


def is_task_finished(task: Optional[QgsTask]) -> bool:
    """Return True when task is None, C++-deleted, or already Complete/Terminated."""
    if task is None or sip.isdeleted(task):
        return True
    try:
        return task.status() in DONE_TASK_STATUSES
    except RuntimeError:
        return True


def _is_task_tracked_by_manager(task: QgsTask) -> bool:
    """Return True while task is queued or actively executing in QgsTaskManager."""
    if sip.isdeleted(task):
        return False
    if getattr(task, "_managed_by_task_manager", False) and not is_task_finished(task):
        return True
    if QgsApplication.instance() is None:
        return False
    manager = QgsApplication.taskManager()
    if manager is None or sip.isdeleted(manager):
        return False
    try:
        return task in manager.activeTasks()
    except RuntimeError:
        return False


def _is_path_inside_plugin_dir(target_path: Path, plugin_dir: Path) -> bool:
    """Return True iff target_path resolves inside plugin_dir (lexical abspath or symlink-resolved)."""
    p_abs = Path(os.path.abspath(plugin_dir.expanduser()))
    p_res = plugin_dir.expanduser().resolve(strict=False)
    t_abs = Path(os.path.abspath(target_path.expanduser()))
    t_res = target_path.expanduser().resolve(strict=False)
    return t_abs.is_relative_to(p_abs) or t_res.is_relative_to(p_res)


def _validate_export_path_outside_plugin(
    raw_path: Optional[str | Path],
    plugin_dir: Path,
    label: str,
) -> Optional[Path]:
    """Validate an optional export path and raise ValueError if it points inside plugin_dir."""
    if raw_path is None or isinstance(raw_path, bool):
        return None
    text = str(raw_path).strip()
    if not text:
        return None
    candidate = Path(text).expanduser()
    if _is_path_inside_plugin_dir(candidate, plugin_dir):
        raise ValueError(
            f"Refusing to write {label} inside plugin directory {plugin_dir}: {candidate}"
        )
    return candidate


def guard_gui_export_path(
    dock: object,
    target_path: Path,
    label: str,
    explicit: bool,
) -> Optional[Path]:
    """Enforce plugin_dir write protection for GUI exports; notify error and raise if explicit."""
    plugin_dir = Path(str(getattr(dock, "plugin_dir", ""))).expanduser()
    try:
        return _validate_export_path_outside_plugin(target_path, plugin_dir, label)
    except ValueError as exc:
        notify_err = getattr(dock, "_notify_error", None)
        if callable(notify_err):
            notify_err(str(exc))
        if explicit:
            raise
        return None


def safe_qsettings_str(val: object, default: str = "") -> str:
    """Coerce a QSettings value to str safely without turning None into 'None'."""
    if val is None:
        return default
    return str(val)


def safe_qsettings_bool(val: object, default: bool = False) -> bool:
    """Coerce a QSettings value to bool safely, falling back to default on invalid values."""
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    text = str(val).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


_INT32_MIN = -2_147_483_648
_INT32_MAX = 2_147_483_647


def safe_disconnect(signal: object, slot: object = None) -> bool:
    """Disconnect a PyQt signal slot safely without raising on disconnected/deleted QObjects."""
    if signal is None:
        return False
    try:
        signal.disconnect() if slot is None else signal.disconnect(slot)  # type: ignore[union-attr]
    except (RuntimeError, TypeError):
        return False
    return True


def wait_for_qgstask(
    task: Optional[QgsTask],
    parent: Optional[QObject],
    owned_timers: list[QTimer],
    is_still_active: Callable[[], bool],
    timeout_ms: int = 120000,
) -> None:
    """Pump an ExcludeUserInputEvents QEventLoop until task completes, terminates, or times out."""
    if task is None or sip.isdeleted(task):
        return
    loop = QEventLoop()
    timer = QTimer(parent)
    timer.setSingleShot(True)
    owned_timers.append(timer)
    task.taskCompleted.connect(loop.quit)
    task.taskTerminated.connect(loop.quit)
    timer.timeout.connect(loop.quit)
    try:
        unfinished = bool(is_still_active() and not sip.isdeleted(task) and not is_task_finished(task))
        if unfinished or (is_still_active() and not sip.isdeleted(task)):
            timer.start(max(50, int(timeout_ms)) if unfinished else 15)
            getattr(loop, "exec" if hasattr(loop, "exec") else "exec_")(
                QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
            )
    finally:
        if not sip.isdeleted(timer):
            timer.stop()
            safe_disconnect(timer.timeout, loop.quit)
        if not sip.isdeleted(task):
            safe_disconnect(task.taskCompleted, loop.quit)
            safe_disconnect(task.taskTerminated, loop.quit)
        if timer in owned_timers:
            owned_timers.remove(timer)


def safe_qsettings_float(
    val: object,
    default: float,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
) -> float:
    """Coerce a QSettings value to a finite float, clamping to optional [min_val, max_val]."""
    if val is None or isinstance(val, bool) or (isinstance(val, str) and not val.strip()):
        res = float(default)
    else:
        try:
            parsed = float(val)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            res = float(default)
        else:
            res = parsed if math.isfinite(parsed) else float(default)
    if min_val is not None and res < min_val:
        res = float(min_val)
    if max_val is not None and res > max_val:
        res = float(max_val)
    return res


def safe_qsettings_int(
    val: object,
    default: int,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    """Coerce a QSettings value to a 32-bit signed int, clamping to optional [min_val, max_val]."""
    if val is None or isinstance(val, bool) or (isinstance(val, str) and not val.strip()):
        res = int(default)
    else:
        try:
            parsed = float(val)  # type: ignore[arg-type]
            if not math.isfinite(parsed):
                res = int(default)
            else:
                rounded = int(round(parsed))
                res = rounded if (_INT32_MIN <= rounded <= _INT32_MAX) else int(default)
        except (TypeError, ValueError, OverflowError):
            res = int(default)
    if min_val is not None and res < min_val:
        res = int(min_val)
    if max_val is not None and res > max_val:
        res = int(max_val)
    return max(_INT32_MIN, min(_INT32_MAX, res))


def clone_road_layer_for_worker(road_layer: Optional[QgsVectorLayer]) -> Optional[QgsVectorLayer]:
    """Materialize a live Line QgsVectorLayer on the main thread into a detached memory layer."""
    if not is_layer_alive(road_layer) or not isinstance(road_layer, QgsVectorLayer):
        return None
    try:
        geom_type = QgsWkbTypes.geometryType(road_layer.wkbType())
        if geom_type != Qgis.GeometryType.Line:
            return None
        if road_layer.featureCount() <= 0:
            return None
        cloned = road_layer.materialize(QgsFeatureRequest())
    except RuntimeError as exc:
        QgsMessageLog.logMessage(
            f"Road layer snapshot skipped due to deleted C++ wrapper: {exc}",
            LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        return None
    return cloned if is_layer_alive(cloned) else None


clone_road_layer_for_task = clone_road_layer_for_worker


class _TaskFeedbackBridge(QgsFeedback):
    """Bi-directional bridge mapping QgsFeedback progress/cancellation onto a QgsTask."""

    def __init__(
        self,
        task: "_BasePluginTask",
        min_pct: float = 0.0,
        max_pct: float = 100.0,
        stage_label: str = "",
    ) -> None:
        super().__init__()
        self._task = task
        self._min_pct = float(min_pct)
        self._max_pct = float(max_pct)
        self._stage_label = stage_label

    def set_range(self, min_pct: float, max_pct: float, stage_label: str = "") -> None:
        """Update target task percentage window for subsequent sub-operations."""
        self._min_pct = float(min_pct)
        self._max_pct = float(max_pct)
        if stage_label:
            self._stage_label = stage_label

    def isCanceled(self) -> bool:  # noqa: N802
        """Poll both QgsFeedback state and parent QgsTask cancellation."""
        if super().isCanceled():
            return True
        if self._task is not None and not sip.isdeleted(self._task):
            try:
                if self._task.isCanceled():
                    super().cancel()
                    return True
            except RuntimeError as exc:
                QgsMessageLog.logMessage(
                    f"Task cancellation poll note: {exc}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
                super().cancel()
                return True
        return False

    def setProgress(self, progress: float) -> None:  # noqa: N802
        """Forward sub-stage progress onto QgsTask.setProgress and statusChanged signal."""
        super().setProgress(progress)
        if self.isCanceled():
            return
        clamped = max(0.0, min(100.0, float(progress)))
        span = max(0.0, self._max_pct - self._min_pct)
        mapped = self._min_pct + (clamped / 100.0) * span
        self._task._report_progress(self._stage_label, mapped)


class _BasePluginTask(QgsTask):
    """Base cancellable QgsTask storing exceptions safely without touching GUI widgets in run()."""

    statusChanged = pyqtSignal(str, int)
    subStatusChanged = pyqtSignal(str, int)

    def __init__(
        self,
        description: str,
        on_finished: Optional[Callable[..., None]] = None,
    ) -> None:
        super().__init__(description, TASK_CAN_CANCEL)  # type: ignore[arg-type]
        self._description = description
        self._on_finished = on_finished
        self._callbacks_detached: bool = False
        self._managed_by_task_manager: bool = False
        self._feedback = _TaskFeedbackBridge(self, 0.0, 100.0, description)
        self.exception: Optional[Exception] = None
        self.error_message: str = ""
        self.was_canceled: bool = False
        self.last_progress_pct: float = 0.0
        self.last_sub_progress_pct: int = 0

    def detach_callbacks(self) -> None:
        """Detach UI callbacks prior to dock/plugin unload so finished() never touches dead widgets."""
        self._callbacks_detached = True
        self._on_finished = None

    def cancel(self) -> None:
        """Cancel both internal QgsFeedback and C++ QgsTask wrapper."""
        self.was_canceled = True
        self._feedback.cancel()
        if not sip.isdeleted(self):
            try:
                super().cancel()
            except RuntimeError as exc:
                QgsMessageLog.logMessage(
                    f"QgsTask cancel note: {exc}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )

    def _check_canceled(self) -> bool:
        """Return True and mark was_canceled if cancellation was requested."""
        if self.was_canceled or self._feedback.isCanceled():
            self.was_canceled = True
            return True
        if not sip.isdeleted(self):
            try:
                if self.isCanceled():
                    self.was_canceled = True
                    self._feedback.cancel()
                    return True
            except RuntimeError as exc:
                QgsMessageLog.logMessage(
                    f"QgsTask state check note: {exc}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
                self.was_canceled = True
                return True
        return False

    def _report_sub_progress(self, message: str, sub_pct: float) -> None:
        """Emit non-monotonic 0..100% sub-stage progress for the secondary sub-step bar."""
        if self._check_canceled():
            return
        clamped = int(round(max(0.0, min(100.0, float(sub_pct)))))
        self.last_sub_progress_pct = clamped
        try:
            self.subStatusChanged.emit(str(message or ""), clamped)
        except RuntimeError as exc:
            QgsMessageLog.logMessage(
                f"QgsTask subStatusChanged emit note: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )

    def _report_progress(self, message: str, pct: float) -> None:
        """Safely clamp monotonic progress, update QgsTask, and emit queued statusChanged."""
        if self._check_canceled():
            return
        bounded = max(self.last_progress_pct, max(0.0, min(100.0, float(pct))))
        self.last_progress_pct = bounded
        if not sip.isdeleted(self):
            try:
                self.setProgress(bounded)
            except RuntimeError as exc:
                QgsMessageLog.logMessage(
                    f"QgsTask setProgress note: {exc}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
        try:
            self.statusChanged.emit(str(message or self._description), int(round(bounded)))
        except RuntimeError as exc:
            QgsMessageLog.logMessage(
                f"QgsTask statusChanged emit note: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )

    def finished(self, result: bool) -> None:
        """Main-thread completion hook invoked by QgsTaskManager."""
        _ACTIVE_TASKS.discard(self)
        if hasattr(self, "_road_layer_clone"):
            setattr(self, "_road_layer_clone", None)
        if self.exception is not None:
            QgsMessageLog.logMessage(
                f"{self._description} failed: {self.error_message}",
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
        elif self.was_canceled or not result:
            QgsMessageLog.logMessage(
                f"{self._description} canceled or incomplete.",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )
        else:
            QgsMessageLog.logMessage(
                f"{self._description} finished successfully.",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )

        if not self._callbacks_detached and self._on_finished is not None:
            callback = self._on_finished
            callback(self, bool(result))


def submit_task(task: QgsTask) -> int:
    """Pin Python QgsTask wrapper in _ACTIVE_TASKS and submit to QgsApplication.taskManager()."""
    _ACTIVE_TASKS.add(task)

    def _unpin() -> None:
        if hasattr(task, "_road_layer_clone"):
            setattr(task, "_road_layer_clone", None)
        _ACTIVE_TASKS.discard(task)

    task.taskCompleted.connect(_unpin)
    task.taskTerminated.connect(_unpin)
    manager = QgsApplication.taskManager()
    if manager is None or sip.isdeleted(manager):
        _ACTIVE_TASKS.discard(task)
        raise RuntimeError("QgsApplication.taskManager() is unavailable.")
    if hasattr(task, "_managed_by_task_manager"):
        setattr(task, "_managed_by_task_manager", True)
    return int(manager.addTask(task))


def cancel_task_safely(task: Optional[QgsTask], detach: bool = True) -> None:
    """Safely detach callbacks and cancel an active QgsTask without premature unpinning."""
    if task is None:
        return
    if detach and hasattr(task, "detach_callbacks"):
        try:
            task.detach_callbacks()  # type: ignore[attr-defined]
        except RuntimeError as exc:
            QgsMessageLog.logMessage(
                f"Task callback detach note: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )
    if not sip.isdeleted(task):
        try:
            task.cancel()
        except RuntimeError as exc:
            QgsMessageLog.logMessage(
                f"Task cancel note: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )
    if not _is_task_tracked_by_manager(task):
        if hasattr(task, "_road_layer_clone"):
            setattr(task, "_road_layer_clone", None)
        _ACTIVE_TASKS.discard(task)


class TrajectoryMergeTask(_BasePluginTask):
    """Background worker reconstructing environmental trajectories and optional CV metrics."""

    def __init__(
        self,
        measures: Optional[Sequence[MeasureRecord]] = None,
        positions: Optional[Sequence[PositionRecord]] = None,
        measure_fields: Optional[Sequence[str]] = None,
        measures_path: Optional[str | Path] = None,
        positions_path: Optional[str | Path] = None,
        aux_kml_path: Optional[str | Path] = None,
        options: Optional[EngineOptions] = None,
        road_layer: Optional[QgsVectorLayer] = None,
        run_cross_validation: bool = False,
        cv_methods: Optional[Sequence[str]] = None,
        cv_holdout_modes: Optional[Sequence[str]] = None,
        on_finished: Optional[Callable[["TrajectoryMergeTask", bool], None]] = None,
        description: str = "Reconstructing Environmental Trajectory",
    ) -> None:
        super().__init__(description=description, on_finished=on_finished)
        self.measures: list[MeasureRecord] = list(measures) if measures is not None else []
        self.positions: list[PositionRecord] = list(positions) if positions is not None else []
        self.measure_fields: list[str] = list(measure_fields) if measure_fields is not None else []
        self.measures_path: str = str(measures_path).strip() if measures_path else ""
        self.positions_path: str = str(positions_path).strip() if positions_path else ""
        self.aux_kml_path: str = str(aux_kml_path).strip() if aux_kml_path else ""
        self.options: EngineOptions = options if options is not None else EngineOptions()
        self.run_cross_validation: bool = bool(run_cross_validation)
        self.cv_methods: Optional[list[str]] = list(cv_methods) if cv_methods is not None else None
        self.cv_holdout_modes: Optional[list[str]] = (
            list(cv_holdout_modes) if cv_holdout_modes is not None else None
        )
        self._road_layer_clone: Optional[QgsVectorLayer] = clone_road_layer_for_worker(road_layer)
        self.ingest_stats: dict[str, int] = {}
        self.result: Optional[MergeResult] = None
        self.cv_report: Optional[ValidationReport] = None

    def _emit_merge_progress(self, message: str, percent: int) -> None:
        """Map MergeEngine progress callback into the task's overall percentage window."""
        upper = 82.0 if self.run_cross_validation else 98.0
        scaled = 8.0 + (max(0.0, min(100.0, float(percent))) / 100.0) * (upper - 8.0)
        self._report_progress(message, scaled)

    def run(self) -> bool:
        """Execute ingestion, trajectory reconstruction, and optional CV off the main thread."""
        try:
            if self._check_canceled():
                return False

            self._report_progress("Preparing sensor & position inputs...", 2.0)
            self._report_sub_progress("Validating loaded sensor & GNSS streams...", 25)

            if not self.measures and self.measures_path:
                self._report_sub_progress("Parsing environmental sensor CSV...", 45)
                loaded_m, loaded_fields, stats = load_measures_csv(
                    self.measures_path,
                    mask_sentinel_zeros=self.options.mask_sentinel_zeros,
                    deduplicate=self.options.deduplicate_measures,
                )
                self.measures = loaded_m
                self.measure_fields = loaded_fields
                self.ingest_stats = dict(stats)

            if self._check_canceled():
                return False

            if not self.positions and (self.positions_path or self.aux_kml_path):
                self._report_sub_progress("Parsing GNSS track positions...", 75)
                primary: list[PositionRecord] = []
                aux: list[PositionRecord] = []
                if self.positions_path:
                    primary = load_positions_file(self.positions_path)
                if self.aux_kml_path:
                    aux = load_positions_file(self.aux_kml_path)
                combined = primary + aux
                timestamped = [
                    pos for pos in combined if pos.raw.get("_untimestamped") != "true"
                ]
                self.positions = timestamped if timestamped else (primary if primary else aux)

            if not self.measures:
                raise ValueError("No valid environmental measurement records available to merge.")
            if not self.positions:
                raise ValueError("No valid position records available for trajectory reconstruction.")

            if not self.measure_fields:
                seen_fields: list[str] = []
                for rec in self.measures:
                    for key in rec.values.keys():
                        if key not in seen_fields:
                            seen_fields.append(key)
                self.measure_fields = seen_fields

            if self._check_canceled():
                return False

            merge_upper = 82.0 if self.run_cross_validation else 98.0
            self._feedback.set_range(8.0, merge_upper, "Reconstructing trajectory...")
            self.result = MergeEngine.merge(
                measures=self.measures,
                positions=self.positions,
                measure_fields=self.measure_fields,
                options=self.options,
                road_layer=self._road_layer_clone,
                feedback=self._feedback,
                progress_callback=self._emit_merge_progress,
                sub_progress_callback=self._report_sub_progress,
            )

            if self._check_canceled():
                return False

            if self.run_cross_validation:
                ts_positions = [
                    pos for pos in self.positions if pos.raw.get("_untimestamped") != "true"
                ]
                if len(ts_positions) >= 3:
                    self._feedback.set_range(84.0, 99.0, "Evaluating spatial cross-validation...")
                    self._report_progress("Evaluating spatial cross-validation...", 84.0)
                    self._report_sub_progress("Running LOOCV & 5-min block holdout benchmarks...", 35)
                    self.cv_report = CrossValidator.evaluate(
                        positions=ts_positions,
                        options=self.options,
                        road_layer=self._road_layer_clone,
                        methods=self.cv_methods,
                        holdout_modes=self.cv_holdout_modes,
                        feedback=self._feedback,
                    )

            if self._check_canceled():
                return False

            self._report_sub_progress("Completed all trajectory refinement stages.", 100)
            self._report_progress("Trajectory reconstruction complete.", 100.0)
            return True
        except Exception as exc:
            self.exception = exc
            self.error_message = str(exc)
            QgsMessageLog.logMessage(
                f"TrajectoryMergeTask worker error: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
            return False
        finally:
            if not self._managed_by_task_manager:
                self._road_layer_clone = None


class CrossValidationTask(_BasePluginTask):
    """Background worker running LOOCV and Stratified Block-Holdout accuracy benchmarks."""

    def __init__(
        self,
        positions: Optional[Sequence[PositionRecord]] = None,
        positions_path: Optional[str | Path] = None,
        options: Optional[EngineOptions] = None,
        road_layer: Optional[QgsVectorLayer] = None,
        methods: Optional[Sequence[str]] = None,
        holdout_modes: Optional[Sequence[str]] = None,
        on_finished: Optional[Callable[["CrossValidationTask", bool], None]] = None,
        description: str = "Cross-Validating Trajectory Accuracy",
    ) -> None:
        super().__init__(description=description, on_finished=on_finished)
        self.positions: list[PositionRecord] = list(positions) if positions is not None else []
        self.positions_path: str = str(positions_path).strip() if positions_path else ""
        self.options: EngineOptions = options if options is not None else EngineOptions()
        self.methods: Optional[list[str]] = list(methods) if methods is not None else None
        self.holdout_modes: Optional[list[str]] = (
            list(holdout_modes) if holdout_modes is not None else None
        )
        self._road_layer_clone: Optional[QgsVectorLayer] = clone_road_layer_for_worker(road_layer)
        self.report: Optional[ValidationReport] = None

    def run(self) -> bool:
        """Run CrossValidator.evaluate on clean worker structures off the main thread."""
        try:
            if self._check_canceled():
                return False

            self._report_progress("Loading position anchors for cross-validation...", 5.0)
            if not self.positions and self.positions_path:
                self.positions = load_positions_file(self.positions_path)

            ts_positions = [
                pos for pos in self.positions if pos.raw.get("_untimestamped") != "true"
            ]
            eval_positions = ts_positions if ts_positions else self.positions
            if len(eval_positions) < 3:
                raise ValueError(
                    "At least 3 timestamped position fixes are required for cross-validation."
                )

            if self._check_canceled():
                return False

            self._feedback.set_range(10.0, 98.0, "Running holdout cross-validation...")
            self.report = CrossValidator.evaluate(
                positions=eval_positions,
                options=self.options,
                road_layer=self._road_layer_clone,
                methods=self.methods,
                holdout_modes=self.holdout_modes,
                feedback=self._feedback,
            )

            if self._check_canceled():
                return False

            self._report_progress("Cross-validation complete.", 100.0)
            return True
        except Exception as exc:
            self.exception = exc
            self.error_message = str(exc)
            QgsMessageLog.logMessage(
                f"CrossValidationTask worker error: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
            return False
        finally:
            if not self._managed_by_task_manager:
                self._road_layer_clone = None


class BatchExportTask(_BasePluginTask):
    """Background worker exporting CSV, GeoJSON, charts, and HTML5 reports safely outside plugin_dir."""

    def __init__(
        self,
        result: Optional[MergeResult] = None,
        csv_path: Optional[str | Path] = None,
        points_geojson_path: Optional[str | Path] = None,
        routes_geojson_path: Optional[str | Path] = None,
        uncertainty_geojson_path: Optional[str | Path] = None,
        charts_zip_path: Optional[str | Path] = None,
        chart_exports: Sequence[dict[str, object]] = (),
        html_report_path: Optional[str | Path] = None,
        cv_json_path: Optional[str | Path] = None,
        cv_report: Optional[ValidationReport] = None,
        chart_theme: str = "Scientific",
        target_field: str = "",
        watermark_text: str = "",
        include_logo: bool = True,
        extra_worker_jobs: Sequence[tuple[str, Callable[[QgsFeedback], object]]] = (),
        main_thread_finalize: Optional[Callable[[], dict[str, object]]] = None,
        plugin_dir: Optional[str | Path] = None,
        on_finished: Optional[Callable[["BatchExportTask", bool], None]] = None,
        description: str = "Exporting Publication Outputs",
    ) -> None:
        super().__init__(description=description, on_finished=on_finished)
        resolved_plugin_dir = (
            Path(plugin_dir).expanduser().resolve(strict=False)
            if plugin_dir is not None
            else Path(__file__).resolve().parent.parent
        )
        self._plugin_dir = resolved_plugin_dir
        self.result = result
        self.cv_report = cv_report
        self.chart_theme = chart_theme
        self.target_field = str(target_field or "").strip()
        self.watermark_text = watermark_text
        self.include_logo = bool(include_logo)
        self._extra_worker_jobs = list(extra_worker_jobs)
        self._main_thread_finalize = main_thread_finalize
        self.outputs: dict[str, object] = {}

        self.csv_path = _validate_export_path_outside_plugin(csv_path, resolved_plugin_dir, "CSV")
        self.points_geojson_path = _validate_export_path_outside_plugin(
            points_geojson_path, resolved_plugin_dir, "Points GeoJSON"
        )
        self.routes_geojson_path = _validate_export_path_outside_plugin(
            routes_geojson_path, resolved_plugin_dir, "Routes GeoJSON"
        )
        self.uncertainty_geojson_path = _validate_export_path_outside_plugin(
            uncertainty_geojson_path, resolved_plugin_dir, "Uncertainty GeoJSON"
        )
        self.charts_zip_path = _validate_export_path_outside_plugin(
            charts_zip_path, resolved_plugin_dir, "Charts ZIP"
        )
        self.html_report_path = _validate_export_path_outside_plugin(
            html_report_path, resolved_plugin_dir, "HTML5 Report"
        )
        self.cv_json_path = _validate_export_path_outside_plugin(
            cv_json_path, resolved_plugin_dir, "Cross-Validation JSON"
        )

        validated_charts: list[dict[str, object]] = []
        for idx, spec in enumerate(chart_exports):
            raw_out = spec.get("output_path")
            out_p = _validate_export_path_outside_plugin(
                raw_out,  # type: ignore[arg-type]
                resolved_plugin_dir,
                f"Chart export #{idx + 1}",
            )
            if out_p is not None:
                entry = dict(spec)
                entry["output_path"] = out_p
                validated_charts.append(entry)
        self.chart_exports = validated_charts

    def _revalidate_export_paths(self) -> None:
        """Re-verify all configured export paths against _plugin_dir right before writing."""
        for label, path_val in (
            ("CSV", self.csv_path),
            ("Points GeoJSON", self.points_geojson_path),
            ("Routes GeoJSON", self.routes_geojson_path),
            ("Uncertainty GeoJSON", self.uncertainty_geojson_path),
            ("Charts ZIP", self.charts_zip_path),
            ("HTML5 Report", self.html_report_path),
            ("Cross-Validation JSON", self.cv_json_path),
        ):
            _validate_export_path_outside_plugin(path_val, self._plugin_dir, label)
        for idx, spec in enumerate(self.chart_exports):
            _validate_export_path_outside_plugin(
                spec.get("output_path"),  # type: ignore[arg-type]
                self._plugin_dir,
                f"Chart export #{idx + 1}",
            )

    def run(self) -> bool:
        """Run thread-safe file, chart, and HTML5 exports without touching QgsProject/QgsPrintLayout."""
        try:
            if self._check_canceled():
                return False

            self._revalidate_export_paths()
            steps: list[tuple[str, Callable[[], object]]] = []

            if self.csv_path is not None:
                if self.result is None:
                    raise ValueError("MergeResult is required to export CSV.")
                csv_target = self.csv_path
                merge_res = self.result
                steps.append(("csv_rows", lambda p=csv_target, r=merge_res: write_merged_csv(p, r)))

            if self.points_geojson_path is not None:
                if self.result is None:
                    raise ValueError("MergeResult is required to export Points GeoJSON.")
                pts_target = self.points_geojson_path
                merge_res = self.result
                steps.append(
                    (
                        "points_geojson_count",
                        lambda p=pts_target, r=merge_res: write_merged_geojson(
                            p, r, layer_kind="points"
                        ),
                    )
                )

            if self.routes_geojson_path is not None:
                if self.result is None:
                    raise ValueError("MergeResult is required to export Routes GeoJSON.")
                rts_target = self.routes_geojson_path
                merge_res = self.result
                steps.append(
                    (
                        "routes_geojson_count",
                        lambda p=rts_target, r=merge_res: write_merged_geojson(
                            p, r, layer_kind="routes"
                        ),
                    )
                )

            if self.uncertainty_geojson_path is not None:
                if self.result is None:
                    raise ValueError("MergeResult is required to export Uncertainty GeoJSON.")
                unc_target = self.uncertainty_geojson_path
                merge_res = self.result
                steps.append(
                    (
                        "uncertainty_geojson_count",
                        lambda p=unc_target, r=merge_res: write_merged_geojson(
                            p, r, layer_kind="uncertainty"
                        ),
                    )
                )

            for idx, spec in enumerate(self.chart_exports):
                if self.result is None:
                    raise ValueError("MergeResult is required to export charts.")
                merge_res = self.result

                def _run_chart_job(
                    entry: dict[str, object] = spec,
                    res_obj: MergeResult = merge_res,
                ) -> Path:
                    return ChartEngine.export_chart(
                        result=res_obj,
                        output_path=entry["output_path"],  # type: ignore[arg-type]
                        kind=str(entry.get("kind", "timeseries")),
                        field_name=str(entry.get("field_name", "")),
                        theme=str(entry.get("theme", self.chart_theme)),
                        fmt=str(entry.get("fmt", "png")),
                        dpi=int(entry.get("dpi", 300)),  # type: ignore[arg-type]
                        cv_report=self.cv_report,
                        watermark_text=str(entry.get("watermark_text", self.watermark_text)),
                        include_logo=bool(entry.get("include_logo", self.include_logo)),
                    )

                steps.append((f"chart_{idx + 1}", _run_chart_job))

            if self.charts_zip_path is not None:
                if self.result is None:
                    raise ValueError("MergeResult is required to export Charts ZIP.")
                zip_target = self.charts_zip_path
                merge_res = self.result
                steps.append(
                    (
                        "charts_zip_count",
                        lambda p=zip_target, r=merge_res: ChartEngine.export_all_charts_zip(
                            result=r,
                            zip_path=p,
                            theme=self.chart_theme,
                            cv_report=self.cv_report,
                            watermark_text=self.watermark_text,
                            include_logo=self.include_logo,
                            target_field=self.target_field,
                        ),
                    )
                )

            if self.html_report_path is not None:
                if self.result is None:
                    raise ValueError("MergeResult is required to export HTML5 Report.")
                html_target = self.html_report_path
                merge_res = self.result
                steps.append(
                    (
                        "html_report_path",
                        lambda p=html_target, r=merge_res: generate_html_report(
                            result=r,
                            output_path=p,
                            cv_report=self.cv_report,
                            theme=self.chart_theme,
                            target_field=self.target_field,
                        ),
                    )
                )

            if self.cv_json_path is not None:
                if self.cv_report is None:
                    raise ValueError("ValidationReport is required to export CV JSON.")
                json_target = self.cv_json_path
                cv_rep = self.cv_report

                def _write_cv_json(p: Path = json_target, rep: ValidationReport = cv_rep) -> Path:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(json.dumps(rep.to_dict(), indent=2), encoding="utf-8")
                    return p

                steps.append(("cv_json_path", _write_cv_json))

            for job_key, job_fn in self._extra_worker_jobs:
                steps.append((job_key, lambda fn=job_fn: fn(self._feedback)))

            total = max(1, len(steps))
            for idx, (key, step_fn) in enumerate(steps):
                if self._check_canceled():
                    return False
                pct_start = (idx / float(total)) * 95.0
                self._report_progress(f"Exporting {key}...", pct_start)
                out_val = step_fn()
                self.outputs[key] = out_val
                pct_done = ((idx + 1) / float(total)) * 95.0
                self._report_progress(f"Completed {key}.", pct_done)

            if self._check_canceled():
                return False

            self._report_progress("Worker batch exports complete.", 100.0)
            return True
        except Exception as exc:
            self.exception = exc
            self.error_message = str(exc)
            QgsMessageLog.logMessage(
                f"BatchExportTask worker error: {exc}",
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
            return False

    def finished(self, result: bool) -> None:
        """Execute optional main-thread QgsPrintLayout finalizer before notifying listeners."""
        effective_result = bool(result)
        if (
            effective_result
            and not self.was_canceled
            and not self._callbacks_detached
            and self._main_thread_finalize is not None
        ):
            try:
                extra = self._main_thread_finalize()
                if isinstance(extra, dict):
                    self.outputs.update(extra)
            except Exception as exc:
                self.exception = exc
                self.error_message = str(exc)
                effective_result = False
        super().finished(effective_result)


__all__ = [
    "BatchExportTask",
    "CrossValidationTask",
    "DONE_TASK_STATUSES",
    "TASK_CAN_CANCEL",
    "TrajectoryMergeTask",
    "cancel_task_safely",
    "clone_road_layer_for_task",
    "clone_road_layer_for_worker",
    "guard_gui_export_path",
    "is_task_finished",
    "safe_qsettings_bool",
    "safe_qsettings_float",
    "safe_qsettings_int",
    "safe_qsettings_str",
    "submit_task",
]
