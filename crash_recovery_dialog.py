"""
Clean, modern Crash Recovery & Layer Time-Travel Dialog for Gruhanaksha.
Includes interactive Map Canvas visual diff preview, attribute inspector,
in-place rollback, new layer creation, and export tools.
"""
import os
import json
import time
import datetime
import sqlite3
from threading import Event
from typing import Dict, List, Optional, Tuple, Any

from qgis.PyQt.QtCore import Qt, QSize, QTimer
from qgis.PyQt.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QSplitter, QTabWidget,
    QComboBox, QLineEdit, QGroupBox, QSpinBox, QCheckBox, QMessageBox,
    QFileDialog, QFrame, QToolButton, QAbstractItemView, QSlider, QInputDialog,
    QApplication, QScrollArea, QSizePolicy, QFormLayout,
    QStackedWidget, QMenu, QButtonGroup
)
from qgis.PyQt.QtGui import QColor, QFont, QIcon, QPalette, QCursor
from qgis.core import (
    QgsProject, QgsVectorLayer, QgsFeature, QgsGeometry, QgsField,
    QgsFields, QgsCoordinateReferenceSystem, QgsWkbTypes,
    QgsRuleBasedRenderer, QgsFillSymbol, QgsLineSymbol, QgsMarkerSymbol,
    QgsVectorFileWriter, QgsCoordinateTransformContext, Qgis, QgsMessageLog,
    QgsApplication
)
from qgis.gui import QgsMapCanvas, QgsMapToolPan, QgsMapToolZoom
from qgis.utils import iface

from .qt_compat import QtCompat
from .crash_recovery_db import CrashRecoveryDB
from .crash_recovery_daemon import CrashRecoveryDaemon, MAX_FULL_SCAN_FEATURES

# Max rows built in the attribute inspector. Every row creates (fields + 3)
# QTableWidgetItems on the GUI thread; thousands of rows freeze QGIS.
MAX_INSPECTOR_ROWS = 1000
# Coalesce bursts of background snapshots / selection changes
EXTERNAL_REFRESH_DELAY_MS = 1500
PREVIEW_RENDER_DELAY_MS = 200
# Map preview cap: changed features come first, unchanged ones are dropped past this
MAX_PREVIEW_MAP_FEATURES = 30000
# GUI-thread budget per preview build tick before yielding to the event loop
PREVIEW_BUILD_TICK_SECONDS = 0.015


def _debug_log(msg: str):
    """Non-fatal UI hiccups go to the QGIS log instead of being swallowed."""
    try:
        QgsMessageLog.logMessage(msg, "Gruhanaksha Recovery", Qgis.MessageLevel.Info)
    except RuntimeError:
        return


def _ignored_width_policy() -> QSizePolicy:
    """Horizontal 'Ignored' policy: long label text must not set the panel's min width."""
    ignored = QtCompat._get_attr(QSizePolicy, 'Ignored', 'Policy.Ignored')
    preferred = QtCompat._get_attr(QSizePolicy, 'Preferred', 'Policy.Preferred')
    return QSizePolicy(ignored, preferred)


def get_icon(name: str) -> QIcon:
    """Load icon from images folder or return empty."""
    plugin_dir = os.path.dirname(__file__)
    icon_path = os.path.join(plugin_dir, "images", name)
    return QIcon(icon_path) if os.path.exists(icon_path) else QIcon()


class CrashRecoveryDialog(QDialog):
    """Modern interactive Crash Recovery & Layer Time-Travel manager."""

    def __init__(self, parent=None, db_path: Optional[str] = None):
        super().__init__(parent or (iface.mainWindow() if iface else None))
        self.daemon = CrashRecoveryDaemon.instance(db_path=db_path)
        # Share the daemon's DB object: avoids re-running schema init/ALTERs
        # (write transactions) on the GUI thread every time the dialog opens.
        self.db = self.daemon.db

        self.setWindowTitle("Layer Data Recovery - Gruhanaksha")
        self.resize(1080, 680)
        self.setMinimumSize(850, 500)
        self.setWindowIcon(get_icon("recovery_shield.svg"))

        # State
        self._follow_current_project = True
        self._request_owner = object()
        self.selected_snapshot_id: Optional[int] = None
        self.preview_layer: Optional[QgsVectorLayer] = None
        self._rendered_snapshot_id: Optional[int] = None

        # Debounce timers (keep heavy work off rapid-fire signals)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(EXTERNAL_REFRESH_DELAY_MS)
        self._refresh_timer.timeout.connect(self.load_restore_points)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(PREVIEW_RENDER_DELAY_MS)
        self._render_timer.timeout.connect(self._render_selected_snapshot)

        # Chunked preview build (keeps the GUI responsive for large snapshots)
        self._preview_req = 0
        self._preview_cancel = Event()
        self._build_state: Optional[Dict[str, Any]] = None
        self.current_inspector_features: List[Tuple[Any, ...]] = []
        self._build_timer = QTimer(self)
        self._build_timer.setSingleShot(True)
        self._build_timer.timeout.connect(self._pump_preview_build)

        # Background tasks (restore load, new layer, export, delete): request id -> callback
        self._task_req = 0
        self._task_callbacks: Dict[int, Any] = {}

        self._setup_ui()

        # Connect daemon/worker signals before the first load requests a preview
        self.daemon.snapshotCreated.connect(self._on_snapshot_created_externally)
        self.daemon.worker.vacuumFinished.connect(self._on_vacuum_finished)
        self.daemon.worker.previewReady.connect(self._on_preview_ready)
        self.daemon.worker.taskFinished.connect(self._on_task_finished)

        self.load_restore_points()

    def _setup_ui(self):
        """Construct a clean, responsive layout using native QGIS styles."""
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(10)

        # Header Bar
        header_layout = QHBoxLayout()
        self.title_label = QLabel("🛡️ Layer Crash Recovery & Time Travel")
        title_font = QFont()
        title_font.setPointSize(11)
        title_font.setBold(True)
        self.title_label.setFont(title_font)
        header_layout.addWidget(self.title_label)

        header_layout.addStretch()

        self.btn_instant_snapshot = QPushButton("📸 Create Snapshot Now")
        self.btn_instant_snapshot.setToolTip("Immediately capture a manual restore point for selected layer")
        self.btn_instant_snapshot.clicked.connect(self._create_manual_snapshot)
        header_layout.addWidget(self.btn_instant_snapshot)

        self.btn_refresh = QPushButton("🔄 Refresh")
        self.btn_refresh.clicked.connect(self.load_restore_points)
        header_layout.addWidget(self.btn_refresh)

        main_layout.addLayout(header_layout)

        database_layout = QHBoxLayout()
        self.lbl_database = QLabel()
        self.lbl_database.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_database.setSizePolicy(_ignored_width_policy())
        database_layout.addWidget(self.lbl_database, 1)

        self.btn_open_database = QPushButton("Load Database…")
        self.btn_open_database.clicked.connect(self._open_database)
        database_layout.addWidget(self.btn_open_database)
        self.btn_live_database = QPushButton("Use Live Database")
        self.btn_live_database.clicked.connect(self.show_live_database)
        database_layout.addWidget(self.btn_live_database)
        main_layout.addLayout(database_layout)

        # Main Splitter (Left: Timeline Table | Right: Interactive Preview & Diff)
        splitter = QSplitter(QtCompat.horizontal())
        main_layout.addWidget(splitter, 1)

        # --- LEFT PANEL: Layer Selector & Timeline ---
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        # Filter & Selector Bar
        project_layout = QHBoxLayout()
        project_layout.addWidget(QLabel("Project:"))
        self.project_combo = QComboBox()
        self.project_combo.setSizePolicy(_ignored_width_policy())
        self.project_combo.currentIndexChanged.connect(self._on_project_filter_changed)
        project_layout.addWidget(self.project_combo, 1)
        left_layout.addLayout(project_layout)

        selector_layout = QHBoxLayout()
        selector_layout.addWidget(QLabel("Layer:"))
        self.layer_combo = QComboBox()
        self.layer_combo.currentIndexChanged.connect(self.load_restore_points)
        selector_layout.addWidget(self.layer_combo, 1)

        left_layout.addLayout(selector_layout)

        # Search / filter box
        search_layout = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("🔍 Filter restore points...")
        self.search_edit.textChanged.connect(self._filter_table)
        search_layout.addWidget(self.search_edit)
        left_layout.addLayout(search_layout)

        # Restore Points Table (With Pin & Tag columns)
        self.table = QTableWidget()
        self.table.setColumnCount(8)
        self.table.setHorizontalHeaderLabels(
            ["📌", "ID", "Layer", "Tag / Name", "Time", "Trigger", "Features", "Changes"])
        self.table.horizontalHeader().setSectionResizeMode(
            0, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(
            1, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(
            2, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(
            3, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(
            4, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(
            5, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(
            6, QtCompat.resize_to_contents())
        self.table.horizontalHeader().setSectionResizeMode(7, QtCompat.stretch())
        self.table.setSelectionBehavior(QtCompat.select_rows())
        self.table.setSelectionMode(QtCompat.single_selection())
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(
            self._on_table_selection_changed)
        self.table.cellDoubleClicked.connect(self._on_table_double_clicked)
        left_layout.addWidget(self.table)

        # Table quick action buttons (Pin & Tag)
        table_btn_layout = QHBoxLayout()
        self.btn_pin = QPushButton("📌 Pin / Unpin")
        self.btn_pin.setToolTip(
            "Pin snapshot so it is never deleted by auto-prune or size limits")
        self.btn_pin.clicked.connect(self._toggle_pin)
        table_btn_layout.addWidget(self.btn_pin)

        self.btn_tag = QPushButton("🏷️ Name Tag...")
        self.btn_tag.setToolTip(
            "Assign a custom bookmark name (e.g., 'Before Splitting')")
        self.btn_tag.clicked.connect(self._set_tag)
        table_btn_layout.addWidget(self.btn_tag)

        table_btn_layout.addStretch()
        left_layout.addLayout(table_btn_layout)

        # Bottom stats under table
        self.lbl_table_stats = QLabel("0 restore points found")
        self.lbl_table_stats.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_table_stats.setWordWrap(True)
        stats_font = QFont()
        stats_font.setPointSize(9)
        self.lbl_table_stats.setFont(stats_font)
        left_layout.addWidget(self.lbl_table_stats)

        splitter.addWidget(left_widget)

        # --- RIGHT PANEL: Visual Map Diff & Attribute Inspector ---
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)

        self.tabs = QTabWidget()
        right_layout.addWidget(self.tabs, 1)

        # Tab 1: Visual Map Canvas Preview
        tab_preview = QWidget()
        preview_layout = QVBoxLayout(tab_preview)
        preview_layout.setContentsMargins(4, 4, 4, 4)

        # Map Canvas toolbar
        map_tools_bar = QHBoxLayout()
        self.lbl_preview_info = QLabel("Select a restore point to preview changes")
        preview_font = QFont()
        preview_font.setBold(True)
        self.lbl_preview_info.setFont(preview_font)
        map_tools_bar.addWidget(self.lbl_preview_info)
        map_tools_bar.addStretch()

        self.btn_zoom_extent = QToolButton()
        self.btn_zoom_extent.setText("🔍 Fit Extent")
        self.btn_zoom_extent.setToolTip("Zoom to layer extent")
        self.btn_zoom_extent.clicked.connect(self._zoom_preview_extent)
        map_tools_bar.addWidget(self.btn_zoom_extent)

        self.btn_pan = QToolButton()
        self.btn_pan.setText("✋ Pan")
        self.btn_pan.setCheckable(True)
        self.btn_pan.clicked.connect(self._activate_pan_tool)
        map_tools_bar.addWidget(self.btn_pan)

        preview_layout.addLayout(map_tools_bar)

        # Color legend bar
        legend_layout = QHBoxLayout()
        legend_layout.setSpacing(12)
        legend_layout.addWidget(QLabel("🟢 Added"))
        legend_layout.addWidget(QLabel("🔴 Deleted"))
        legend_layout.addWidget(QLabel("🟠 Modified"))
        legend_layout.addWidget(QLabel("🔵 Unchanged"))
        legend_layout.addStretch()
        preview_layout.addLayout(legend_layout)

        # Map Canvas Widget
        self.canvas = QgsMapCanvas(self)
        self.canvas.enableAntiAliasing(True)
        self.map_tool_pan = QgsMapToolPan(self.canvas)
        self.map_tool_zoom = QgsMapToolZoom(self.canvas, False)
        self.canvas.setMapTool(self.map_tool_pan)
        preview_layout.addWidget(self.canvas, 1)

        # Time-Travel History Scrubber Slider
        scrubber_layout = QHBoxLayout()
        scrubber_layout.addWidget(QLabel("⏪ History Scrubber:"))
        self.slider_time = QSlider(QtCompat.horizontal())
        self.slider_time.setMinimum(0)
        self.slider_time.setMaximum(0)
        self.slider_time.valueChanged.connect(self._on_slider_scrubbed)
        # Preview renders once the handle is released, not on every step
        self.slider_time.sliderReleased.connect(self._render_timer.start)
        scrubber_layout.addWidget(self.slider_time, 1)

        self.lbl_slider_time = QLabel("Step: 0/0")
        slider_time_font = QFont()
        slider_time_font.setBold(True)
        self.lbl_slider_time.setFont(slider_time_font)
        scrubber_layout.addWidget(self.lbl_slider_time)
        preview_layout.addLayout(scrubber_layout)

        self.tabs.addTab(tab_preview, "🗺️ Visual Map Diff")

        # Tab 2: Feature & Attribute Inspector (With Selective Restore)
        tab_attrs = QWidget()
        attrs_layout = QVBoxLayout(tab_attrs)
        attrs_layout.setContentsMargins(4, 4, 4, 4)

        # Selective restore action bar
        selective_bar = QHBoxLayout()
        self.btn_select_all = QPushButton("Select All")
        self.btn_select_all.clicked.connect(self._select_all_features)
        selective_bar.addWidget(self.btn_select_all)

        self.btn_select_none = QPushButton("Select None")
        self.btn_select_none.clicked.connect(self._select_no_features)
        selective_bar.addWidget(self.btn_select_none)

        selective_bar.addStretch()

        self.btn_selective_restore = QPushButton(
            "🎯 Restore Checked Features to Layer")
        self.btn_selective_restore.setToolTip(
            "Restore ONLY the checked features without altering the rest of layer")
        self.btn_selective_restore.clicked.connect(
            self._restore_selected_features)
        selective_bar.addWidget(self.btn_selective_restore)

        self.btn_undo_checked = QPushButton("⏪ Undo Checked Changes")
        self.btn_undo_checked.setToolTip(
            "Revert ONLY the checked features to their state BEFORE this restore point "
            "(undo the edits recorded in it)")
        self.btn_undo_checked.clicked.connect(self._revert_checked_to_previous)
        selective_bar.addWidget(self.btn_undo_checked)

        attrs_layout.addLayout(selective_bar)

        self.attr_table = QTableWidget()
        self.attr_table.setAlternatingRowColors(True)
        self.attr_table.setSelectionBehavior(QtCompat.select_rows())
        self.attr_table.cellClicked.connect(self._on_inspector_row_clicked)
        attrs_layout.addWidget(self.attr_table)

        self.lbl_inspector_diff = QLabel("Click a feature row to locate it on the map")
        self.lbl_inspector_diff.setWordWrap(True)
        attrs_layout.addWidget(self.lbl_inspector_diff)

        self.tabs.addTab(tab_attrs, "📋 Selective Attribute Inspector")

        # Tab 3: Settings & Auto-Save Options
        tab_settings = QWidget()
        self._setup_settings_tab(tab_settings)
        self.tabs.addTab(tab_settings, "⚙️ Settings")

        splitter.addWidget(right_widget)
        splitter.setSizes([430, 650])

        # --- BOTTOM ACTION BAR ---
        action_bar = QHBoxLayout()
        action_bar.setSpacing(8)

        self.btn_delete = QPushButton("🗑️ Delete Snapshot")
        self.btn_delete.clicked.connect(self._delete_selected_snapshot)
        action_bar.addWidget(self.btn_delete)

        self.btn_clear_history = QPushButton("Clear Layer History")
        self.btn_clear_history.clicked.connect(self._clear_layer_history)
        action_bar.addWidget(self.btn_clear_history)

        action_bar.addStretch()

        self.btn_export = QPushButton("💾 Export to File...")
        self.btn_export.setToolTip(
            "Export selected restore point to GeoPackage/Shapefile/GeoJSON")
        self.btn_export.clicked.connect(self._export_snapshot)
        action_bar.addWidget(self.btn_export)

        self.btn_restore_as_new = QPushButton("➕ Restore as New Layer")
        self.btn_restore_as_new.setToolTip(
            "Add recovered state as a new layer in current project")
        self.btn_restore_as_new.clicked.connect(self._restore_as_new_layer)
        action_bar.addWidget(self.btn_restore_as_new)

        self.btn_restore_inplace = QPushButton("🔄 Restore Active Layer")
        self.btn_restore_inplace.setToolTip(
            "Roll back current layer to this restore point state")
        self.btn_restore_inplace.clicked.connect(self._restore_inplace)
        action_bar.addWidget(self.btn_restore_inplace)

        main_layout.addLayout(action_bar)

    def _create_legend_badge(self, text: str, color_hex: str) -> QWidget:
        """Helper to create a small color badge for visual diff legend."""
        badge = QLabel(text)
        badge.setStyleSheet(f"""
            QLabel {{
                background-color: {color_hex};
                color: #FFFFFF;
                font-weight: bold;
                font-size: 11px;
                padding: 2px 6px;
                border-radius: 3px;
            }}
        """)
        return badge

    def _setup_settings_tab(self, parent_widget: QWidget):
        """Construct the settings tab."""
        layout = QVBoxLayout(parent_widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(12)

        grp = QGroupBox("Silent Background Recovery Settings")
        grp_layout = QVBoxLayout(grp)

        self.chk_auto_enable = QCheckBox(
            "Enable silent background auto-logging")
        self.chk_auto_enable.setChecked(self.daemon.auto_enabled)
        grp_layout.addWidget(self.chk_auto_enable)

        # Interval
        h1 = QHBoxLayout()
        h1.addWidget(QLabel("Time-Slot Interval:"))
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(1, 120)
        self.spin_interval.setValue(self.daemon.interval_minutes)
        self.spin_interval.setSuffix(" minutes")
        h1.addWidget(self.spin_interval)
        h1.addStretch()
        grp_layout.addLayout(h1)

        # Debounce
        h2 = QHBoxLayout()
        h2.addWidget(QLabel("Edit Checkpoint Delay:"))
        self.spin_debounce = QSpinBox()
        self.spin_debounce.setRange(500, 10000)
        self.spin_debounce.setSingleStep(500)
        self.spin_debounce.setValue(self.daemon.debounce_delay_ms)
        self.spin_debounce.setSuffix(" ms")
        h2.addWidget(self.spin_debounce)
        h2.addStretch()
        grp_layout.addLayout(h2)

        # Retention snapshot count
        h3 = QHBoxLayout()
        h3.addWidget(QLabel("Max Snapshots per Layer:"))
        self.spin_max_snapshots = QSpinBox()
        self.spin_max_snapshots.setRange(5, 500)
        self.spin_max_snapshots.setValue(self.daemon.max_snapshots_per_layer)
        h3.addWidget(self.spin_max_snapshots)
        h3.addStretch()
        grp_layout.addLayout(h3)

        # Retention days
        h_days = QHBoxLayout()
        h_days.addWidget(QLabel("Snapshot Retention Period:"))
        self.spin_retention_days = QSpinBox()
        self.spin_retention_days.setRange(1, 90)
        self.spin_retention_days.setValue(self.daemon.retention_days)
        self.spin_retention_days.setSuffix(" days")
        h_days.addWidget(self.spin_retention_days)
        h_days.addStretch()
        grp_layout.addLayout(h_days)

        # Max Database Size Cap
        h_size = QHBoxLayout()
        h_size.addWidget(QLabel("Max SQLite Database Size:"))
        self.spin_max_db_size = QSpinBox()
        self.spin_max_db_size.setRange(10, 5000)
        self.spin_max_db_size.setValue(int(self.daemon.max_db_size_mb))
        self.spin_max_db_size.setSuffix(" MB")
        h_size.addWidget(self.spin_max_db_size)
        h_size.addStretch()
        grp_layout.addLayout(h_size)

        # DB Current Size & Path info
        self.lbl_db_size = QLabel(
            f"📦 Current Database Size: {self.db.get_database_size_mb()} MB")
        db_size_font = QFont()
        db_size_font.setBold(True)
        self.lbl_db_size.setFont(db_size_font)
        grp_layout.addWidget(self.lbl_db_size)

        h4 = QHBoxLayout()
        h4.addWidget(QLabel(f"Live database path: {self.daemon.db.db_path}"))
        grp_layout.addLayout(h4)

        btn_box = QHBoxLayout()
        btn_save_settings = QPushButton("💾 Save Settings")
        btn_save_settings.clicked.connect(self._save_settings)
        btn_box.addWidget(btn_save_settings)

        btn_vacuum = QPushButton("🧹 Vacuum & Optimize DB")
        btn_vacuum.setToolTip(
            "Reclaim deleted space and shrink database file size")
        btn_vacuum.clicked.connect(self._vacuum_db)
        btn_box.addWidget(btn_vacuum)

        btn_wipe = QPushButton("🧨 Wipe Entire Database")
        btn_wipe.setToolTip(
            "Completely delete all snapshots and reset SQLite database")
        btn_wipe.clicked.connect(self._wipe_entire_database)
        btn_box.addWidget(btn_wipe)

        btn_box.addStretch()
        grp_layout.addLayout(btn_box)

        layout.addWidget(grp)
        layout.addStretch()

    def _vacuum_db(self):
        """Clean and vacuum the SQLite database on the worker thread (VACUUM can take long)."""
        self.lbl_db_size.setText("Optimizing database in background…")
        self.daemon._submit_job({"kind": "vacuum",
                                 "retention_days": self.spin_retention_days.value()})

    def _on_vacuum_finished(self, size_mb: float):
        """Worker finished vacuum/wipe (queued to GUI thread)."""
        self.lbl_db_size.setText(f"📦 Current Database Size: {size_mb:.2f} MB")
        self._rendered_snapshot_id = None
        if self.isVisible() and not self.db.read_only:
            self.load_restore_points()

    def _wipe_entire_database(self):
        """Confirm and wipe entire recovery database."""
        reply = QMessageBox.question(
            self, "Wipe Entire Database",
            "⚠️ WARNING: This will permanently delete ALL snapshots, recovery logs, and history for ALL layers and projects.\n\nAre you sure you want to completely empty the database?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            # Wipe + VACUUM on worker; session re-registration is queued right after it
            self.daemon._submit_job({"kind": "wipe"})
            self.daemon.reset_session()
            self._reset_preview()
            self.table.setRowCount(0)
            self.lbl_preview_info.setText(
                "Database wiped. Select a restore point to preview.")
            self.lbl_db_size.setText("Wiping database in background…")
            QMessageBox.information(
                self, "Database Wiped", "Entire crash recovery database is being emptied in the background.")

    def _save_settings(self):
        """Save settings back to daemon."""
        self.daemon.set_settings(
            auto_enabled=self.chk_auto_enable.isChecked(),
            debounce_delay_ms=self.spin_debounce.value(),
            interval_minutes=self.spin_interval.value(),
            max_snapshots=self.spin_max_snapshots.value(),
            max_db_size_mb=float(self.spin_max_db_size.value()),
            retention_days=self.spin_retention_days.value()
        )
        self.lbl_db_size.setText(
            f"📦 Current Database Size: {self.daemon.db.get_database_size_mb()} MB")
        QMessageBox.information(
            self, "Settings Saved", "Crash recovery rate limiting and size settings updated successfully.")

    # --- Data Loading & UI Sync ---

    def _open_database(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Recovery Database", os.path.dirname(self.db.db_path),
            "SQLite recovery databases (*.db *.sqlite *.sqlite3);;All files (*)")
        if path:
            self._run_task({"task": "open_database", "path": path},
                           self._on_database_opened, "Opening recovery database…")

    def _on_database_opened(self, result: Dict[str, Any]):
        if result.get("ok"):
            self._set_database(result["db"])
        else:
            QMessageBox.warning(self, "Could Not Load Recovery Database",
                                f"Select a Gruhanaksha recovery database.\n\n{result['error']}")

    def show_live_database(self):
        if self._task_callbacks:
            return
        self._set_database(self.daemon.db)

    def _set_database(self, db: CrashRecoveryDB):
        if self.db.read_only:
            self.db.close_thread_connection()
        self.db = db
        self._follow_current_project = True
        self._reset_preview()
        self.layer_combo.blockSignals(True)
        self.layer_combo.clear()
        self.layer_combo.blockSignals(False)
        self.load_restore_points()

    def _on_project_filter_changed(self):
        self._follow_current_project = False
        self.layer_combo.blockSignals(True)
        self.layer_combo.setCurrentIndex(0)
        self.layer_combo.blockSignals(False)
        self.load_restore_points()

    def _populate_history_filters(self):
        previous_project = self.project_combo.currentData()
        selected_project = previous_project
        if self._follow_current_project:
            selected_project = None if self.db.read_only else self.daemon.current_project_id
        projects = self.db.get_recovery_projects()
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem("All Saved Projects", None)
        for project in projects:
            self.project_combo.addItem(project["name"] or "Untitled", project["project_id"])
            self.project_combo.setItemData(self.project_combo.count() - 1,
                                           project["project_path"], Qt.ItemDataRole.ToolTipRole)
        self.project_combo.setCurrentIndex(max(0, self.project_combo.findData(selected_project)))
        self.project_combo.blockSignals(False)

        project_id = self.project_combo.currentData()
        selected_layer = self.layer_combo.currentData() if project_id == previous_project else None
        layers = {row["layer_id"]: row["layer_name"] for row in self.db.get_recovery_layers(project_id)}
        if not self.db.read_only and project_id in (None, self.daemon.current_project_id):
            for layer in QgsProject.instance().mapLayers().values():
                if isinstance(layer, QgsVectorLayer) and layer.isValid():
                    layers[layer.id()] = layer.name()
        self.layer_combo.blockSignals(True)
        self.layer_combo.clear()
        self.layer_combo.addItem("All Layers", None)
        for layer_id, name in sorted(layers.items(), key=lambda item: (item[1] or "").casefold()):
            self.layer_combo.addItem(name or "Unnamed Layer", layer_id)
        self.layer_combo.setCurrentIndex(max(0, self.layer_combo.findData(selected_layer)))
        self.layer_combo.blockSignals(False)

    def load_restore_points(self):
        """Load restore points from SQLite into the table."""
        self._refresh_timer.stop()
        if self.daemon.sync_busy or self._task_callbacks:
            # Re-entered from processEvents() during a manual snapshot; retry later
            self._refresh_timer.start()
            return
        previous_selection = self.selected_snapshot_id
        database_label = "Read-only database" if self.db.read_only else "Live database"
        self.lbl_database.setText(f"{database_label} · {self.db.db_path}")
        self.lbl_database.setToolTip(self.db.db_path)
        try:
            self._populate_history_filters()
            records = self.db.get_restore_points(
                layer_id=self.layer_combo.currentData(),
                project_id=self.project_combo.currentData(),
                limit=150,
            )
            load_error = None
        except sqlite3.Error as exc:
            records = []
            load_error = str(exc)
        self._update_action_availability(False)

        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        try:
            self._records = list(records)
            self.table.setRowCount(len(records))
            self.slider_time.blockSignals(True)
            self.slider_time.setRange(0, max(0, len(records) - 1))
            self.slider_time.blockSignals(False)

            for row, r in enumerate(records):
                # Pin Star
                is_pinned = bool(r.get("is_pinned", 0))
                pin_item = QTableWidgetItem("⭐" if is_pinned else "")
                pin_item.setTextAlignment(QtCompat.align_center())

                # ID
                id_item = QTableWidgetItem(str(r["id"]))
                id_item.setData(QtCompat.user_role(), r["id"])

                # Layer name
                layer_item = QTableWidgetItem(f"🗺️ {r.get('layer_name', '')}")

                # Custom Tag / Bookmark Name
                tag_text = r.get("tag", "") or ""
                tag_item = QTableWidgetItem(tag_text)
                if tag_text:
                    font = tag_item.font()
                    font.setBold(True)
                    tag_item.setFont(font)

                # Time formatted
                try:
                    dt = datetime.datetime.fromisoformat(r["timestamp"])
                    time_str = dt.strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    time_str = r["timestamp"]
                time_item = QTableWidgetItem(time_str)

                # Trigger badge
                trigger_icons = {
                    "EDIT": "✏️ Edit",
                    "TIMER": "⏱️ Timer",
                    "COMMIT": "💾 Commit",
                    "SAVE": "📁 Save",
                    "MANUAL": "📌 Manual",
                    "INIT": "⚡ Init",
                    "PRE_ROLLBACK": "⏪ Pre-Rollback"
                }
                trigger_text = trigger_icons.get(
                    r["trigger_type"], r["trigger_type"])
                trigger_item = QTableWidgetItem(trigger_text)

                # Feature count
                feat_item = QTableWidgetItem(str(r["feature_count"]))

                # Changes summary (+Added, -Deleted, ~Modified)
                diff_parts = []
                if r["added_count"] > 0:
                    diff_parts.append(f"+{r['added_count']}")
                if r["deleted_count"] > 0:
                    diff_parts.append(f"-{r['deleted_count']}")
                if r["modified_count"] > 0:
                    diff_parts.append(f"~{r['modified_count']}")

                diff_str = " ".join(diff_parts) if diff_parts else "No change"
                if r["summary"]:
                    diff_str += f" ({r['summary']})"
                diff_item = QTableWidgetItem(diff_str)

                self.table.setItem(row, 0, pin_item)
                self.table.setItem(row, 1, id_item)
                self.table.setItem(row, 2, layer_item)
                self.table.setItem(row, 3, tag_item)
                self.table.setItem(row, 4, time_item)
                self.table.setItem(row, 5, trigger_item)
                self.table.setItem(row, 6, feat_item)
                self.table.setItem(row, 7, diff_item)
        finally:
            self.table.setUpdatesEnabled(True)
            self.table.blockSignals(False)

        self._filter_table(self.search_edit.text())
        self.lbl_table_stats.setText(f"Could not read database · {load_error}" if load_error
                                     else f"{len(records)} restore points recorded")

        # Keep the current selection if it still exists (no re-render needed);
        # otherwise select the newest row.
        if len(records) > 0:
            target_row = 0
            if previous_selection is not None:
                for i, r in enumerate(records):
                    if r["id"] == previous_selection:
                        target_row = i
                        break
            self.table.selectRow(target_row)
            self._on_table_selection_changed()
        else:
            self._reset_preview()
            self.lbl_slider_time.setText("Step: 0/0")

    def _toggle_pin(self):
        """Toggle pinned status for selected snapshot."""
        if self.db.read_only or not self.selected_snapshot_id:
            return
        self.db.toggle_pin_snapshot(self.selected_snapshot_id)
        self.load_restore_points()

    def _set_tag(self):
        """Set a bookmark name/tag on the selected snapshot."""
        if self.db.read_only or not self.selected_snapshot_id:
            return
        snap_info = self.db.get_snapshot_info(self.selected_snapshot_id)
        current_tag = snap_info.get("tag", "") if snap_info else ""
        text, ok = QInputDialog.getText(
            self, "Bookmark Snapshot",
            "Enter bookmark name / tag for this restore point:",
            QtCompat.echo_normal(), current_tag
        )
        if ok:
            self.db.set_snapshot_tag(self.selected_snapshot_id, text.strip())
            self.load_restore_points()

    def _on_table_double_clicked(self, row: int, col: int):
        """Double click to toggle pin or edit tag."""
        if col == 0:
            self._toggle_pin()
        elif col == 3:
            self._set_tag()

    def _on_slider_scrubbed(self, value: int):
        """Sync table selection when user moves timeline slider."""
        if 0 <= value < self.table.rowCount():
            self.table.selectRow(value)

    def _filter_table(self, query: str):
        """Filter table rows based on search text."""
        query = query.strip().lower()
        for row in range(self.table.rowCount()):
            match = False
            for col in range(self.table.columnCount()):
                item = self.table.item(row, col)
                if item and (query in item.text().lower()
                             or query in (item.toolTip() or "").lower()):
                    match = True
                    break
            self.table.setRowHidden(row, not match)

    def _on_snapshot_created_externally(self, snapshot_id: int, layer_id: str, trigger_type: str):
        """Live update when background daemon records a snapshot (debounced)."""
        if self.isVisible() and not self.db.read_only:
            self._refresh_timer.start()  # restarts; bursts collapse into one reload

    # --- Interactive Map Canvas Preview & Diff Engine ---

    def _on_table_selection_changed(self):
        """Triggered when user clicks a restore point in the table."""
        selected_rows = self.table.selectedItems()
        if not selected_rows:
            self.selected_snapshot_id = None
            return

        row = self.table.currentRow()
        id_item = self.table.item(row, 1)
        if not id_item:
            return

        snapshot_id = int(id_item.text())
        if snapshot_id != self.selected_snapshot_id:
            self._reset_preview()
        self.selected_snapshot_id = snapshot_id

        self.slider_time.blockSignals(True)
        self.slider_time.setValue(row)
        self.slider_time.blockSignals(False)
        self.lbl_slider_time.setText(
            f"Step: {row + 1}/{self.table.rowCount()}")

        # Debounced: slider scrubbing / table refreshes must not rebuild the preview each step.
        # While the slider handle is held, wait for sliderReleased instead.
        if snapshot_id != self._rendered_snapshot_id and not self.slider_time.isSliderDown():
            self._render_timer.start()

    def _render_selected_snapshot(self):
        """Ask the worker thread to reconstruct + diff the selected snapshot."""
        sid = self.selected_snapshot_id
        if sid is None or sid == self._rendered_snapshot_id:
            return
        if self.daemon.sync_busy or self.slider_time.isSliderDown():
            self._render_timer.start()  # try again once the UI is free
            return
        self._request_preview(sid)

    def _request_preview(self, snapshot_id: int):
        self._cancel_preview_build()
        self._preview_cancel.set()
        self._preview_cancel = Event()
        self._preview_req += 1
        self._rendered_snapshot_id = snapshot_id
        self.lbl_preview_info.setText(f"Loading restore point #{snapshot_id}…")
        self.daemon._submit_job({"kind": "preview",
                                 "db": self.db,
                                 "owner": self._request_owner,
                                 "cancel": self._preview_cancel,
                                 "request_id": self._preview_req,
                                 "snapshot_id": snapshot_id})

    def _reset_preview(self):
        self._preview_cancel.set()
        self._render_timer.stop()
        self._cancel_preview_build()
        self.selected_snapshot_id = None
        self._rendered_snapshot_id = None
        self.canvas.setLayers([])
        self.preview_layer = None
        self.canvas.refresh()
        self.current_inspector_features = []
        self.attr_table.setRowCount(0)
        self.lbl_preview_info.setText("Select a restore point to preview.")

    def _cancel_preview_build(self):
        """Stop an in-progress chunked preview build (selection changed)."""
        self._build_timer.stop()
        self._build_state = None

    def _on_preview_ready(self, result: Dict[str, Any]):
        """Worker finished reconstructing (queued to GUI thread)."""
        if (result.get("owner") is not self._request_owner
                or result.get("request_id") != self._preview_req
                or result.get("snapshot_id") != self.selected_snapshot_id
                or self._preview_cancel.is_set()):
            return  # stale: user moved on to another snapshot
        if not result.get("ok"):
            self._rendered_snapshot_id = None
            err = result.get("error")
            self.lbl_preview_info.setText(
                f"Preview failed: {err}" if err else "Restore point no longer exists")
            return
        self._start_preview_build(result)

    def _start_preview_build(self, result: Dict[str, Any]):
        """Create the preview memory layer and fill it in small chunks."""
        snap_info = result["info"]
        diff_data = result["diff"]

        layer_name = snap_info["layer_name"]
        geom_type = snap_info["geom_type"] or ""
        crs_authid = snap_info["crs_authid"]
        fields_schema = json.loads(
            snap_info["fields_json"]) if snap_info["fields_json"] else []

        geom_uri = self._geom_uri(geom_type)
        uri = f"{geom_uri}?crs={crs_authid}&field=_diff_status:string"
        for fld in fields_schema:
            uri += f"&field={fld['name']}:string"

        mem_layer = QgsVectorLayer(uri, f"Preview_{layer_name}", "memory")
        if not mem_layer.isValid():
            self._rendered_snapshot_id = None
            self.lbl_preview_info.setText("Preview failed: could not create memory layer")
            return

        # Changed categories first, so caps drop unchanged features first.
        categories = [("added", diff_data['added']),
                      ("modified", diff_data['modified']),
                      ("deleted", diff_data['deleted']),
                      ("unchanged", diff_data['unchanged'])]
        total_items = sum(len(items) for _, items in categories)
        table_rows = min(total_items, MAX_INSPECTOR_ROWS)
        map_items = min(total_items, MAX_PREVIEW_MAP_FEATURES)

        def _iter_items():
            for status_name, items in categories:
                for fid, wkb_bytes, attrs in items:
                    yield fid, wkb_bytes, attrs, status_name

        self.attr_table.blockSignals(True)
        self.attr_table.setUpdatesEnabled(False)
        try:
            self.attr_table.clear()
            self.attr_table.setColumnCount(len(fields_schema) + 3)
            headers = ["Restore", "FID", "Diff Status"] + [f["name"] for f in fields_schema]
            self.attr_table.setHorizontalHeaderLabels(headers)
            self.attr_table.setRowCount(table_rows)
        finally:
            self.attr_table.setUpdatesEnabled(True)
            self.attr_table.blockSignals(False)
        self.current_inspector_features = []

        info_text = (f"Preview: {layer_name} ({result.get('feature_count', 0)} features) "
                     f"@ {snap_info['timestamp'][:19]}")
        notes = []
        if total_items > table_rows:
            notes.append(f"inspector lists first {table_rows} of {total_items}")
        if total_items > map_items:
            notes.append(f"map shows first {map_items} (changes first)")
        if notes:
            info_text += "  —  " + "; ".join(notes)

        self._build_state = {
            "iter": _iter_items(),
            "layer": mem_layer,
            "fields_schema": fields_schema,
            "row_idx": 0,
            "map_count": 0,
            "table_rows": table_rows,
            "map_items": map_items,
            "geom_uri": geom_uri,
            "crs_authid": crs_authid,
            "info_text": info_text,
        }
        self.lbl_preview_info.setText(f"Building preview… 0 / {map_items}")
        self._build_timer.start(0)

    def _pump_preview_build(self):
        """Timer tick: add one time-boxed chunk of features, then yield to the UI."""
        state = self._build_state
        if state is None:
            return
        mem_layer = state["layer"]
        fields_schema = state["fields_schema"]
        table_rows = state["table_rows"]
        map_items = state["map_items"]
        feat_fields = mem_layer.fields()
        new_feats = []
        done = False
        deadline = time.perf_counter() + PREVIEW_BUILD_TICK_SECONDS

        self.attr_table.setUpdatesEnabled(False)
        try:
            while True:
                if state["row_idx"] >= table_rows and state["map_count"] >= map_items:
                    done = True
                    break
                try:
                    fid, wkb_bytes, attrs, status_name = next(state["iter"])
                except StopIteration:
                    done = True
                    break

                if state["map_count"] < map_items:
                    feat = QgsFeature(feat_fields)
                    if wkb_bytes:
                        geom = QgsGeometry()
                        geom.fromWkb(wkb_bytes)
                        feat.setGeometry(geom)
                    feat.setAttribute("_diff_status", status_name)
                    for fld in fields_schema:
                        feat.setAttribute(fld["name"], str(attrs.get(fld["name"], "")))
                    new_feats.append(feat)
                    state["map_count"] += 1

                row_idx = state["row_idx"]
                if row_idx < table_rows:
                    self.current_inspector_features.append(
                        (fid, wkb_bytes, attrs, status_name))
                    chk_item = QTableWidgetItem()
                    chk_item.setFlags(QtCompat.item_is_user_checkable()
                                      | QtCompat.item_is_enabled()
                                      | QtCompat.item_is_selectable())
                    chk_item.setCheckState(
                        QtCompat.checked() if status_name in ('added', 'modified')
                        else QtCompat.unchecked())
                    status_item = QTableWidgetItem(status_name.upper())
                    font = status_item.font()
                    font.setBold(True)
                    status_item.setFont(font)
                    self.attr_table.setItem(row_idx, 0, chk_item)
                    self.attr_table.setItem(row_idx, 1, QTableWidgetItem(str(fid)))
                    self.attr_table.setItem(row_idx, 2, status_item)
                    for col_idx, fld in enumerate(fields_schema):
                        self.attr_table.setItem(
                            row_idx, col_idx + 3,
                            QTableWidgetItem(str(attrs.get(fld["name"], ""))))
                    state["row_idx"] += 1

                if time.perf_counter() >= deadline:
                    break
        finally:
            self.attr_table.setUpdatesEnabled(True)

        if new_feats:
            mem_layer.dataProvider().addFeatures(new_feats)

        if not done:
            self.lbl_preview_info.setText(
                f"Building preview… {state['map_count']} / {map_items}")
            self._build_timer.start(0)
            return

        self._build_state = None
        mem_layer.updateExtents()
        self._apply_diff_styling(mem_layer, state["geom_uri"])
        crs = QgsCoordinateReferenceSystem(state["crs_authid"])
        if crs.isValid():
            self.canvas.setDestinationCrs(crs)
        # Hand the new layer to the canvas before dropping the old reference
        self.canvas.setLayers([mem_layer])
        self.preview_layer = mem_layer
        self.canvas.setExtent(mem_layer.extent())
        self.canvas.refresh()
        self.lbl_preview_info.setText(state["info_text"])

    @staticmethod
    def _geom_uri(geom_type: str) -> str:
        if "Line" in geom_type:
            return "LineString"
        if "Point" in geom_type:
            return "Point"
        return "Polygon"

    def _apply_diff_styling(self, layer: QgsVectorLayer, geom_type: str):
        """Apply rule-based color rendering for diff states."""
        root_rule = QgsRuleBasedRenderer.Rule(None)

        diff_colors = {
            # Green
            "added": ("\"_diff_status\" = 'added'", QColor(46, 125, 50, 180), "#2E7D32"),
            # Orange
            "modified": ("\"_diff_status\" = 'modified'", QColor(239, 108, 0, 180), "#EF6C00"),
            # Red
            "deleted": ("\"_diff_status\" = 'deleted'", QColor(198, 40, 40, 180), "#C62828"),
            # Blue
            "unchanged": ("\"_diff_status\" = 'unchanged'", QColor(33, 150, 243, 120), "#1976D2")
        }

        for status, (filter_expr, fill_color, stroke_hex) in diff_colors.items():
            fill_rgba_str = f"{fill_color.red()},{fill_color.green()},{fill_color.blue()},{fill_color.alpha()}"
            if "Polygon" in geom_type:
                symbol = QgsFillSymbol.createSimple({
                    'color': fill_rgba_str,
                    'color_border': stroke_hex,
                    'width_border': '1.2'
                })
            elif "Line" in geom_type:
                symbol = QgsLineSymbol.createSimple({
                    'color': stroke_hex,
                    'width': '2.0'
                })
            else:  # Point
                symbol = QgsMarkerSymbol.createSimple({
                    'color': fill_rgba_str,
                    'color_border': stroke_hex,
                    'size': '4.0',
                    'width_border': '1.0'
                })

            rule = QgsRuleBasedRenderer.Rule(symbol)
            rule.setFilterExpression(filter_expr)
            rule.setLabel(status.capitalize())
            root_rule.appendChild(rule)

        renderer = QgsRuleBasedRenderer(root_rule)
        layer.setRenderer(renderer)
        layer.triggerRepaint()

    def _on_inspector_row_clicked(self, row: int, col: int):
        """Highlight and zoom to the selected feature on both preview and main QGIS canvas."""
        features = getattr(self, "current_inspector_features", [])
        if row < 0 or row >= len(features):
            return

        fid, wkb_bytes, attrs, status_name = features[row]
        geom = QgsGeometry()
        if wkb_bytes:
            geom.fromWkb(wkb_bytes)

        # Describe what changed / what will happen on restore
        if status_name == "modified":
            action_msg = ("Modified in this snapshot. 'Undo Checked Changes' puts back the values "
                          "from before this edit; 'Restore Checked' keeps this snapshot's values.")
        elif status_name == "added":
            action_msg = ("Added in this snapshot. 'Undo Checked Changes' removes it; "
                          "'Restore Checked' keeps/re-adds it.")
        elif status_name == "deleted":
            action_msg = "Deleted in this snapshot. Either button re-adds it from the previous state."
        else:
            action_msg = "Restore will revert this feature to its state in this snapshot (if currently different)."

        self.lbl_inspector_diff.setText(
            f"FID {fid} [{status_name.upper()}] — {action_msg}"
        )

        # Highlight & zoom on embedded preview canvas
        if self.preview_layer and self.preview_layer.isValid():
            try:
                self.preview_layer.selectByIds([row + 1])
            except RuntimeError as e:
                _debug_log(f"Preview highlight failed: {e}")
            if not geom.isEmpty():
                bbox = geom.boundingBox()
                bbox.scale(1.5)
                if bbox.width() == 0 or bbox.height() == 0:
                    bbox.grow(10.0)
                self.canvas.setExtent(bbox)
                self.canvas.refresh()

        # Also highlight/flash & pan on main QGIS map canvas
        if iface and hasattr(iface, "mapCanvas") and iface.mapCanvas():
            main_canvas = iface.mapCanvas()
            snap_info = self.db.get_snapshot_info(self.selected_snapshot_id) if self.selected_snapshot_id else None
            target_layer = QgsProject.instance().mapLayer(snap_info["layer_id"]) if snap_info else None
            if not geom.isEmpty():
                try:
                    bbox = geom.boundingBox()
                    if self.preview_layer and self.preview_layer.crs().isValid():
                        from qgis.core import QgsCoordinateTransform
                        dest_crs = main_canvas.mapSettings().destinationCrs()
                        if dest_crs.isValid() and dest_crs != self.preview_layer.crs():
                            xform = QgsCoordinateTransform(
                                self.preview_layer.crs(), dest_crs, QgsProject.instance()
                            )
                            bbox = xform.transformBoundingBox(bbox)
                    bbox.scale(1.5)
                    if bbox.width() == 0 or bbox.height() == 0:
                        bbox.grow(10.0)
                    main_canvas.setExtent(bbox)
                    main_canvas.refresh()
                except Exception as e:
                    _debug_log(f"Main canvas zoom failed: {e}")
            if isinstance(target_layer, QgsVectorLayer) and target_layer.isValid():
                try:
                    main_canvas.flashFeatureIds(target_layer, [fid])
                except Exception as e:
                    _debug_log(f"Feature flash failed: {e}")

    def _zoom_preview_extent(self):
        """Fit preview canvas to layer extent."""
        if self.preview_layer:
            self.canvas.setExtent(self.preview_layer.extent())
            self.canvas.refresh()

    def _activate_pan_tool(self):
        """Toggle pan tool on canvas."""
        self.canvas.setMapTool(self.map_tool_pan)

    def _select_all_features(self):
        """Check all feature rows in inspector table."""
        for r in range(self.attr_table.rowCount()):
            item = self.attr_table.item(r, 0)
            if item:
                item.setCheckState(QtCompat.checked())

    def _select_no_features(self):
        """Uncheck all feature rows in inspector table."""
        for r in range(self.attr_table.rowCount()):
            item = self.attr_table.item(r, 0)
            if item:
                item.setCheckState(QtCompat.unchecked())

    def _checked_inspector_items(self) -> List[Tuple[Any, ...]]:
        """Inspector rows whose Restore checkbox is ticked."""
        items = []
        features = getattr(self, "current_inspector_features", [])
        for r in range(self.attr_table.rowCount()):
            item = self.attr_table.item(r, 0)
            if item and item.checkState() == QtCompat.checked() and r < len(features):
                items.append(features[r])
        return items

    def _revert_checked_to_previous(self):
        """Undo the edits recorded in the selected snapshot, for checked features only."""
        if not self.selected_snapshot_id:
            QMessageBox.warning(self, "No Selection", "Please select a restore point first.")
            return

        snap_info = self.db.get_snapshot_info(self.selected_snapshot_id)
        if not snap_info:
            return
        layer_id = snap_info["layer_id"]
        layer_name = snap_info["layer_name"]

        target_layer = QgsProject.instance().mapLayer(layer_id)
        if not isinstance(target_layer, QgsVectorLayer) or not target_layer.isValid():
            QMessageBox.critical(
                self, "Layer Not Found", f"Layer '{layer_name}' is not currently loaded in project.")
            return

        checked_items = self._checked_inspector_items()
        if not checked_items:
            QMessageBox.information(
                self, "No Features Checked", "Please check at least one feature in the table to undo.")
            return
        if any(s == "unchanged" for _, _, _, s in checked_items):
            # Unchanged rows have nothing to undo; skip them silently
            checked_items = [it for it in checked_items if it[3] != "unchanged"]
            if not checked_items:
                QMessageBox.information(
                    self, "Nothing to Undo", "The checked features were not changed in this restore point.")
                return

        reply = QMessageBox.question(
            self, "Undo Checked Changes",
            f"Revert {len(checked_items)} checked feature(s) in '{layer_name}' to their state "
            f"before this restore point?",
            QtCompat.btn_yes() | QtCompat.btn_no(), QtCompat.btn_yes()
        )
        if reply != QtCompat.btn_yes():
            return

        # Previous snapshot is loaded and matched on the worker thread
        self._run_task({"task": "revert_plan", "snapshot_id": self.selected_snapshot_id,
                        "items": checked_items},
                       lambda res: self._apply_revert_plan(res, layer_id, layer_name),
                       "Loading previous state in background…")

    def _apply_revert_plan(self, result: Dict[str, Any], layer_id: str, layer_name: str):
        """GUI-thread part of undo: apply previous-state values to the layer."""
        if not result.get("ok"):
            if result.get("error") == "no_previous":
                QMessageBox.information(
                    self, "No Previous Snapshot",
                    "This is the earliest restore point for this layer, so there is no "
                    "previous state to undo to.")
            else:
                QMessageBox.critical(self, "Undo Error",
                                     f"Error loading previous state: {result.get('error', 'unknown error')}")
            return

        target_layer = QgsProject.instance().mapLayer(layer_id)
        if not isinstance(target_layer, QgsVectorLayer) or not target_layer.isValid():
            QMessageBox.critical(self, "Undo Error", f"Layer '{layer_name}' was removed from the project.")
            return

        plan = result["plan"]
        was_editing = target_layer.isEditable()
        if not was_editing:
            target_layer.startEditing()

        self.daemon._suppressed_layers.add(layer_id)
        target_layer.beginEditCommand("Undo Checked Changes")
        try:
            from qgis.core import QgsFeatureRequest
            fields = target_layer.fields()
            field_idx_by_name = {f.name(): idx for idx, f in enumerate(fields)}

            # Current state only for the FIDs we touch
            candidate_fids = [fid for fid, _, _ in plan]
            existing_by_fid = {}
            if candidate_fids:
                req = QgsFeatureRequest().setFilterFids(candidate_fids)
                for f in target_layer.getFeatures(req):
                    existing_by_fid[f.id()] = f

            def _make_feature(wkb_bytes, attrs):
                new_f = QgsFeature(fields)
                if wkb_bytes:
                    geom = QgsGeometry()
                    geom.fromWkb(wkb_bytes)
                    new_f.setGeometry(geom)
                for fld_name, val in attrs.items():
                    idx = field_idx_by_name.get(fld_name)
                    if idx is not None:
                        new_f.setAttribute(idx, val)
                return new_f

            reverted_count = 0
            to_delete = []
            new_features = []

            for fid, status, prev in plan:
                curr_feat = existing_by_fid.get(fid)
                if status == "deleted":
                    if curr_feat is None and prev is not None:
                        new_features.append(_make_feature(prev[1], prev[2]))
                        reverted_count += 1
                    continue
                if prev is None:
                    # Did not exist before this snapshot: undo = remove it
                    if curr_feat is not None:
                        to_delete.append(fid)
                        reverted_count += 1
                    continue

                _prev_fid, wkb_bytes, attrs = prev
                if curr_feat is None:
                    new_features.append(_make_feature(wkb_bytes, attrs))
                    reverted_count += 1
                    continue

                changed = False
                curr_geom = curr_feat.geometry()
                curr_wkb = bytes(curr_geom.asWkb()) if curr_geom and not curr_geom.isEmpty() else b""
                target_wkb = wkb_bytes or b""
                if curr_wkb != target_wkb:
                    geom = QgsGeometry()
                    if target_wkb:
                        geom.fromWkb(target_wkb)
                    target_layer.changeGeometry(fid, geom)
                    changed = True

                attr_changes = {}
                for fld_name, val in attrs.items():
                    idx = field_idx_by_name.get(fld_name)
                    if idx is None:
                        continue
                    curr_val = curr_feat.attribute(idx)
                    if curr_val is None or str(curr_val) == "NULL":
                        curr_val = None
                    elif not isinstance(curr_val, (int, float, str, bool)):
                        curr_val = str(curr_val)
                    if curr_val != val:
                        attr_changes[idx] = val
                if attr_changes:
                    target_layer.changeAttributeValues(fid, attr_changes)
                    changed = True
                if changed:
                    reverted_count += 1

            if to_delete:
                target_layer.deleteFeatures(to_delete)
            if new_features:
                target_layer.addFeatures(new_features)

            target_layer.endEditCommand()
            if not was_editing:
                target_layer.commitChanges()

            target_layer.updateExtents()
            target_layer.triggerRepaint()

            if iface and iface.messageBar():
                iface.messageBar().pushMessage(
                    "Data Recovery",
                    f"Reverted {reverted_count} feature(s) in '{layer_name}' to the state before "
                    f"restore point #{result.get('prev_id')}.",
                    Qgis.MessageLevel.Success,
                    3
                )
            QMessageBox.information(
                self, "Undo Completed",
                f"Reverted {reverted_count} feature(s) in '{layer_name}'."
                + ("" if reverted_count else "\n(They already match the previous state.)")
            )
        except Exception as e:
            target_layer.destroyEditCommand()
            if not was_editing:
                target_layer.rollBack()
            QMessageBox.critical(self, "Undo Error", f"Error reverting features: {e}")
        finally:
            self.daemon._suppressed_layers.discard(layer_id)

    def _restore_selected_features(self):
        """Restore only the checked features into the active QGIS layer without altering the rest of layer."""
        if not self.selected_snapshot_id:
            QMessageBox.warning(self, "No Selection",
                                "Please select a restore point first.")
            return

        snap_info = self.db.get_snapshot_info(self.selected_snapshot_id)
        if not snap_info:
            return

        layer_id = snap_info["layer_id"]
        layer_name = snap_info["layer_name"]
        target_layer = QgsProject.instance().mapLayer(layer_id)
        if not target_layer or not isinstance(target_layer, QgsVectorLayer) or not target_layer.isValid():
            QMessageBox.critical(
                self, "Layer Not Found", f"Layer '{layer_name}' is not currently loaded in project.")
            return

        # Collect checked rows
        selected_items = []
        for r in range(self.attr_table.rowCount()):
            item = self.attr_table.item(r, 0)
            if item and item.checkState() == QtCompat.checked():
                if r < len(getattr(self, 'current_inspector_features', [])):
                    selected_items.append(self.current_inspector_features[r])

        if not selected_items:
            QMessageBox.information(
                self, "No Features Checked", "Please check at least one feature in the table to restore.")
            return

        reply = QMessageBox.question(
            self, "Restore Selected Features",
            f"Restore {len(selected_items)} selected feature(s) into active layer '{layer_name}'?",
            QtCompat.btn_yes() | QtCompat.btn_no(), QtCompat.btn_yes()
        )
        if reply != QtCompat.btn_yes():
            return

        was_editing = target_layer.isEditable()
        if not was_editing:
            target_layer.startEditing()

        self.daemon._suppressed_layers.add(layer_id)
        target_layer.beginEditCommand("Restore Checked Features")
        try:
            from qgis.core import QgsFeatureRequest
            fields = target_layer.fields()
            field_idx_by_name = {f.name(): idx for idx, f in enumerate(fields)}

            # Fetch current state only for the checked FIDs
            candidate_fids = [fid for fid, _, _, _ in selected_items]
            existing_by_fid = {}
            if candidate_fids:
                req = QgsFeatureRequest().setFilterFids(candidate_fids)
                for f in target_layer.getFeatures(req):
                    existing_by_fid[f.id()] = f

            restored_count = 0
            new_features = []

            for fid, wkb_bytes, attrs, status_name in selected_items:
                curr_feat = existing_by_fid.get(fid)

                if curr_feat is not None:
                    changed = False
                    curr_geom = curr_feat.geometry()
                    curr_wkb = bytes(curr_geom.asWkb()) if curr_geom and not curr_geom.isEmpty() else b""
                    target_wkb = wkb_bytes or b""
                    if curr_wkb != target_wkb:
                        geom = QgsGeometry()
                        if target_wkb:
                            geom.fromWkb(target_wkb)
                        target_layer.changeGeometry(fid, geom)
                        changed = True

                    attr_changes = {}
                    for fld_name, val in attrs.items():
                        idx = field_idx_by_name.get(fld_name)
                        if idx is None:
                            continue
                        curr_val = curr_feat.attribute(idx)
                        if curr_val is None or str(curr_val) == "NULL":
                            curr_val = None
                        elif not isinstance(curr_val, (int, float, str, bool)):
                            curr_val = str(curr_val)
                        if curr_val != val:
                            attr_changes[idx] = val
                    if attr_changes:
                        target_layer.changeAttributeValues(fid, attr_changes)
                        changed = True

                    if changed:
                        restored_count += 1
                else:
                    geom = QgsGeometry()
                    if wkb_bytes:
                        geom.fromWkb(wkb_bytes)
                    new_f = QgsFeature(fields)
                    if not geom.isEmpty():
                        new_f.setGeometry(geom)
                    for fld_name, val in attrs.items():
                        idx = field_idx_by_name.get(fld_name)
                        if idx is not None:
                            new_f.setAttribute(idx, val)
                    new_features.append(new_f)
                    restored_count += 1

            if new_features:
                target_layer.addFeatures(new_features)

            target_layer.endEditCommand()

            if not was_editing:
                target_layer.commitChanges()

            target_layer.updateExtents()
            target_layer.triggerRepaint()

            if iface and iface.messageBar():
                iface.messageBar().pushMessage(
                    "Data Recovery",
                    f"Restored {restored_count} feature(s) into '{layer_name}'.",
                    Qgis.MessageLevel.Success,
                    3
                )
            QMessageBox.information(
                self, "Restore Completed", f"Successfully restored {restored_count} feature(s) to '{layer_name}'.")

        except Exception as e:
            target_layer.destroyEditCommand()
            if not was_editing:
                target_layer.rollBack()
            QMessageBox.critical(self, "Restore Error",
                                 f"Error selectively restoring features: {e}")
        finally:
            self.daemon._suppressed_layers.discard(layer_id)

    # --- Background task plumbing (heavy work runs on the worker thread) ---

    def _run_task(self, job: Dict[str, Any], on_done, busy_text: str) -> bool:
        """Queue a heavy job on the worker thread; on_done(result) runs on the GUI thread."""
        if self._task_callbacks:
            QMessageBox.information(
                self, "Please Wait", "Another recovery task is still running in the background.")
            return False
        self._task_req += 1
        job = dict(job, kind="task", request_id=self._task_req,
                   db=self.db, owner=self._request_owner)
        self._task_callbacks[self._task_req] = on_done
        self._set_actions_busy(True)
        self.lbl_table_stats.setText(busy_text)
        self.daemon._submit_job(job)
        return True

    def _on_task_finished(self, result: Dict[str, Any]):
        """Worker finished a task (queued to GUI thread)."""
        if result.get("owner") is not self._request_owner:
            return
        callback = self._task_callbacks.pop(result.get("request_id"), None)
        if callback is None:
            return  # not ours (another dialog instance) or already handled
        self._set_actions_busy(False)
        self.lbl_table_stats.setText(f"{self.table.rowCount()} restore points recorded")
        try:
            callback(result)
        except Exception as e:
            QMessageBox.critical(self, "Recovery Error", f"Unexpected error: {e}")

    def _set_actions_busy(self, busy: bool):
        """Disable actions that would race a running background task."""
        self._update_action_availability(busy)
        if busy:
            QApplication.setOverrideCursor(QCursor(Qt.CursorShape.BusyCursor))
        else:
            QApplication.restoreOverrideCursor()

    def _update_action_availability(self, busy: bool):
        for btn in (self.btn_export, self.btn_restore_as_new, self.btn_restore_inplace,
                    self.btn_selective_restore, self.btn_undo_checked, self.btn_open_database):
            btn.setEnabled(not busy)
        for btn in (self.btn_delete, self.btn_clear_history, self.btn_pin,
                    self.btn_tag):
            btn.setEnabled(not busy and not self.db.read_only)
        project_id = self.project_combo.currentData()
        layer_id = self.layer_combo.currentData()
        self.btn_instant_snapshot.setEnabled(
            not busy and not self.db.read_only
            and project_id in (None, self.daemon.current_project_id)
            and (layer_id is None or QgsProject.instance().mapLayer(layer_id) is not None))
        self.btn_live_database.setEnabled(not busy and self.db.read_only)

    # --- Restoration & Export Handlers ---

    def _restore_inplace(self):
        """Rollback active layer in-place to the selected restore point state."""
        if not self.selected_snapshot_id:
            QMessageBox.warning(self, "No Selection", "Please select a restore point to restore.")
            return

        snap_info = self.db.get_snapshot_info(self.selected_snapshot_id)
        if not snap_info:
            return

        layer_id = snap_info["layer_id"]
        layer_name = snap_info["layer_name"]
        proj = QgsProject.instance()
        target_layer = proj.mapLayer(layer_id)

        if not isinstance(target_layer, QgsVectorLayer) or not target_layer.isValid():
            reply = QMessageBox.question(
                self, "Layer Not Found in Project",
                f"Layer '{layer_name}' is not currently loaded in project.\nDo you want to restore it as a new layer?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._restore_as_new_layer()
            return

        confirm = QMessageBox.question(
            self, "Confirm In-Place Restore",
            f"Are you sure you want to restore layer '{layer_name}' to state at {snap_info['timestamp'][:19]}?\n"
            f"Current edits will be replaced.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        # Snapshot current state right before rollback just in case
        backup = self.daemon.create_snapshot_silent(
            target_layer, trigger_type="PRE_ROLLBACK", summary="Before Restore")
        if not backup and target_layer.featureCount() > MAX_FULL_SCAN_FEATURES:
            go_on = QMessageBox.question(
                self, "No Safety Snapshot",
                f"'{layer_name}' is too large ({target_layer.featureCount()} features) for an "
                f"automatic pre-restore snapshot.\nContinue restoring without one?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if go_on != QMessageBox.StandardButton.Yes:
                return

        # Snapshot rows are read on the worker thread; only the layer edit runs here.
        self._run_task({"task": "load_features", "snapshot_id": self.selected_snapshot_id},
                       lambda res: self._apply_inplace_restore(res, layer_id, layer_name),
                       "Loading restore point in background…")

    def _apply_inplace_restore(self, result: Dict[str, Any], layer_id: str, layer_name: str):
        """GUI-thread part of in-place restore: apply loaded features to the layer."""
        if not result.get("ok"):
            QMessageBox.critical(self, "Restore Failed",
                                 f"Error loading restore point: {result.get('error', 'unknown error')}")
            return
        snap_info = result["info"]
        features_data = result["features"]
        target_layer = QgsProject.instance().mapLayer(layer_id)
        if not isinstance(target_layer, QgsVectorLayer) or not target_layer.isValid():
            QMessageBox.critical(self, "Restore Failed",
                                 f"Layer '{layer_name}' was removed from the project.")
            return

        # Perform diff-based atomic feature update inside a single undo command
        was_editing = target_layer.isEditable()
        if not was_editing:
            target_layer.startEditing()

        self.daemon._suppressed_layers.add(layer_id)
        target_layer.beginEditCommand("Restore Snapshot")
        QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))
        try:
            fields = target_layer.fields()
            field_indices = [(idx, f.name()) for idx, f in enumerate(fields)]
            snap_by_fid = {fid: (wkb, attrs) for fid, wkb, attrs in features_data}

            existing_by_fid = {}
            for feat in target_layer.getFeatures():
                existing_by_fid[feat.id()] = feat

            # 1. Delete only features not present in target snapshot
            to_delete = [fid for fid in existing_by_fid.keys() if fid not in snap_by_fid]
            if to_delete:
                target_layer.deleteFeatures(to_delete)

            # 2. Update only features that actually differ
            for fid, (wkb_bytes, attrs) in snap_by_fid.items():
                curr_feat = existing_by_fid.get(fid)
                if curr_feat is None:
                    continue
                curr_geom = curr_feat.geometry()
                curr_wkb = bytes(curr_geom.asWkb()) if curr_geom and not curr_geom.isEmpty() else b""
                target_wkb = wkb_bytes or b""
                if curr_wkb != target_wkb:
                    geom = QgsGeometry()
                    if target_wkb:
                        geom.fromWkb(target_wkb)
                    target_layer.changeGeometry(fid, geom)

                attr_changes = {}
                for idx, fname in field_indices:
                    if fname in attrs:
                        curr_val = curr_feat.attribute(idx)
                        if curr_val is None or str(curr_val) == "NULL":
                            curr_val = None
                        elif not isinstance(curr_val, (int, float, str, bool)):
                            curr_val = str(curr_val)
                        if curr_val != attrs[fname]:
                            attr_changes[idx] = attrs[fname]
                if attr_changes:
                    target_layer.changeAttributeValues(fid, attr_changes)

            # 3. Add only features missing from current layer
            new_features = []
            for fid, (wkb_bytes, attrs) in snap_by_fid.items():
                if fid in existing_by_fid:
                    continue
                feat = QgsFeature(fields)
                if wkb_bytes:
                    geom = QgsGeometry()
                    geom.fromWkb(wkb_bytes)
                    feat.setGeometry(geom)
                for idx, fname in field_indices:
                    if fname in attrs:
                        feat.setAttribute(idx, attrs[fname])
                new_features.append(feat)

            if new_features:
                target_layer.addFeatures(new_features)

            target_layer.endEditCommand()

            if not was_editing:
                target_layer.commitChanges()

            target_layer.updateExtents()
            target_layer.triggerRepaint()
            QApplication.restoreOverrideCursor()

            if iface and iface.messageBar():
                iface.messageBar().pushMessage(
                    "Crash Recovery",
                    f"Successfully restored '{layer_name}' to {snap_info['timestamp'][:19]} ({len(features_data)} features)",
                    Qgis.MessageLevel.Success,
                    4
                )

            QMessageBox.information(
                self, "Restore Completed",
                f"Layer '{layer_name}' restored successfully ({len(features_data)} features)."
            )

        except Exception as e:
            QApplication.restoreOverrideCursor()
            target_layer.destroyEditCommand()
            if not was_editing:
                target_layer.rollBack()
            QMessageBox.critical(self, "Restore Failed", f"Error restoring layer: {e}")
        finally:
            self.daemon._suppressed_layers.discard(layer_id)

    def _restore_as_new_layer(self):
        """Restore snapshot as a new memory layer (built on the worker thread)."""
        if not self.selected_snapshot_id:
            QMessageBox.warning(self, "No Selection", "Please select a restore point.")
            return
        self._run_task({"task": "new_layer", "snapshot_id": self.selected_snapshot_id},
                       self._on_new_layer_ready,
                       "Building recovered layer in background…")

    def _on_new_layer_ready(self, result: Dict[str, Any]):
        new_layer = result.get("layer")
        if not result.get("ok") or new_layer is None:
            QMessageBox.critical(self, "Error",
                                 f"Could not create recovered memory layer: {result.get('error', '')}")
            return
        recovered_name = new_layer.name()
        QgsProject.instance().addMapLayer(new_layer)

        if iface and iface.messageBar():
            iface.messageBar().pushMessage(
                "Crash Recovery",
                f"Added '{recovered_name}' to project.",
                Qgis.MessageLevel.Success,
                3
            )

    def _export_snapshot(self):
        """Export snapshot features to GeoPackage/Shapefile/GeoJSON (written on the worker thread)."""
        if not self.selected_snapshot_id:
            QMessageBox.warning(self, "No Selection", "Please select a restore point to export.")
            return

        snap_info = self.db.get_snapshot_info(self.selected_snapshot_id)
        if not snap_info:
            return

        file_path, _ = QFileDialog.getSaveFileName(
            self, "Export Restore Point Layer",
            f"{snap_info['layer_name']}_recovery.gpkg",
            "GeoPackage (*.gpkg);;ESRI Shapefile (*.shp);;GeoJSON (*.geojson)"
        )
        if not file_path:
            return

        driver = "GPKG"
        if file_path.endswith(".shp"):
            driver = "ESRI Shapefile"
        elif file_path.endswith(".geojson"):
            driver = "GeoJSON"

        # Always export the selected snapshot itself (with real field types). The
        # preview layer is capped and carries an extra _diff_status column.
        self._run_task({"task": "export", "snapshot_id": self.selected_snapshot_id,
                        "path": file_path, "driver": driver,
                        "transform_context": QgsProject.instance().transformContext()},
                       self._on_export_done,
                       "Exporting restore point in background…")

    def _on_export_done(self, result: Dict[str, Any]):
        if result.get("ok"):
            QMessageBox.information(self, "Export Success",
                                    f"Layer exported to:\n{result.get('path', '')}")
        else:
            QMessageBox.critical(self, "Export Failed",
                                 f"Export failed: {result.get('error', 'unknown error')}")

    def _create_manual_snapshot(self):
        """Capture an instant manual checkpoint for selected layer or all layers."""
        layer_id = self.layer_combo.currentData()
        proj = QgsProject.instance()

        if layer_id:
            layer = proj.mapLayer(layer_id)
            if isinstance(layer, QgsVectorLayer) and layer.isValid():
                if layer.featureCount() > MAX_FULL_SCAN_FEATURES:
                    QMessageBox.warning(
                        self, "Layer Too Large",
                        f"'{layer.name()}' has {layer.featureCount()} features. Manual snapshots are "
                        f"limited to {MAX_FULL_SCAN_FEATURES} features to keep QGIS responsive.\n"
                        f"Edits made while the layer is in edit mode are still protected automatically.")
                    return
                snap_id = self.daemon.create_snapshot_silent(layer, trigger_type="MANUAL", summary="Manual Snapshot")
                if snap_id:
                    self.load_restore_points()
                    QMessageBox.information(self, "Snapshot Queued", f"Manual snapshot queued for '{layer.name()}'.")
        else:
            count = 0
            skipped = []
            for lyr in proj.mapLayers().values():
                if isinstance(lyr, QgsVectorLayer) and lyr.isValid():
                    if lyr.featureCount() > MAX_FULL_SCAN_FEATURES:
                        skipped.append(lyr.name())
                        continue
                    if self.daemon.create_snapshot_silent(lyr, trigger_type="MANUAL", summary="Manual Snapshot"):
                        count += 1
            self.load_restore_points()
            msg = f"Manual snapshots queued for {count} layers."
            if skipped:
                msg += (f"\n\nSkipped {len(skipped)} layer(s) over {MAX_FULL_SCAN_FEATURES} features: "
                        + ", ".join(skipped[:10]) + ("…" if len(skipped) > 10 else ""))
            QMessageBox.information(self, "Snapshots Queued", msg)

    def _delete_selected_snapshot(self):
        """Delete selected restore point (on the worker thread)."""
        if not self.selected_snapshot_id:
            return
        reply = QMessageBox.question(
            self, "Delete Restore Point",
            "Are you sure you want to delete this restore point?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._run_task({"task": "delete_snapshot", "snapshot_id": self.selected_snapshot_id},
                           self._on_history_changed,
                           "Deleting restore point in background…")

    def _clear_layer_history(self):
        """Clear all history for the selected layer (on the worker thread)."""
        layer_id = self.layer_combo.currentData()
        if not layer_id:
            QMessageBox.warning(self, "Select Layer", "Please select a specific layer from dropdown first.")
            return

        reply = QMessageBox.question(
            self, "Clear Layer History",
            "Are you sure you want to clear all recovery history for this layer?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._run_task({"task": "clear_layer", "layer_id": layer_id},
                           self._on_history_changed,
                           "Clearing layer history in background…")

    def _on_history_changed(self, result: Dict[str, Any]):
        if not result.get("ok"):
            QMessageBox.critical(self, "Recovery Error",
                                 f"Operation failed: {result.get('error', 'unknown error')}")
        if result.get("task") == "clear_layer" and result.get("layer_id"):
            self.daemon.invalidate_layer(result["layer_id"])
        self._rendered_snapshot_id = None
        self.load_restore_points()
