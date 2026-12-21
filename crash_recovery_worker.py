"""
Background worker thread for Gruhanaksha Layer Crash Recovery.
Owns all snapshot hashing, diffing, SQLite writes and maintenance so the
QGIS main/UI thread never blocks on disk I/O or VACUUM.
"""
import json
import time
from typing import Any, Dict, Optional

from qgis.PyQt.QtCore import QObject, QThread, QCoreApplication, pyqtSignal
from qgis.core import (
    QgsMessageLog, Qgis, QgsVectorLayer, QgsFeature, QgsGeometry,
    QgsVectorFileWriter
)

from .crash_recovery_db import CrashRecoveryDB

# Run retention pruning / size enforcement at most this often (seconds)
MAINTENANCE_INTERVAL_S = 300.0
# ...and at least this many snapshots between maintenance runs
MAINTENANCE_MIN_SNAPSHOTS = 20

_TAG = "Gruhanaksha Recovery"


def _log(msg: str, level=Qgis.MessageLevel.Info):
    try:
        QgsMessageLog.logMessage(msg, _TAG, level)
    except Exception:
        return


def geom_uri_for(geom_type: str) -> str:
    """Map a stored geometry type name to a memory-provider geometry keyword."""
    if "Line" in geom_type:
        return "LineString"
    if "Point" in geom_type:
        return "Point"
    return "Polygon"


def build_snapshot_layer(db, snapshot_id: int) -> Optional[QgsVectorLayer]:
    """
    Build a typed memory layer holding exactly this snapshot's features.
    Safe to call on the worker thread: the layer is used only by that thread
    until the caller moves it to the GUI thread.
    """
    snap_info = db.get_snapshot_info(snapshot_id)
    if not snap_info:
        return None
    layer_name = snap_info["layer_name"]
    fields_schema = json.loads(snap_info["fields_json"]) if snap_info["fields_json"] else []
    features_data = db.get_snapshot_features(snapshot_id)

    time_slug = snap_info["timestamp"][:19].replace(":", "-").replace("T", "_")
    recovered_name = f"[Recovered] {layer_name}_{time_slug}"
    uri = f"{geom_uri_for(snap_info['geom_type'] or '')}?crs={snap_info['crs_authid']}"
    for fld in fields_schema:
        uri += f"&field={fld['name']}:{fld['type']}"

    new_layer = QgsVectorLayer(uri, recovered_name, "memory")
    if not new_layer.isValid():
        return None
    fields = new_layer.fields()
    new_feats = []
    for _fid, wkb_bytes, attrs in features_data:
        feat = QgsFeature(fields)
        if wkb_bytes:
            geom = QgsGeometry()
            geom.fromWkb(wkb_bytes)
            feat.setGeometry(geom)
        for fld in fields_schema:
            feat.setAttribute(fld["name"], attrs.get(fld["name"], None))
        new_feats.append(feat)
    new_layer.dataProvider().addFeatures(new_feats)
    new_layer.updateExtents()
    return new_layer


class SnapshotWorker(QObject):
    """Processes snapshot jobs queued from the GUI thread."""

    # snapshot_id, layer_id, trigger_type
    snapshotCreated = pyqtSignal(int, str, str)
    # layer_id — fired for every processed job, written or not
    snapshotProcessed = pyqtSignal(str)
    # db size in MB — fired after a user-requested vacuum finishes
    vacuumFinished = pyqtSignal(float)
    # preview payload dict (request_id, snapshot_id, ok, info, diff, ...)
    previewReady = pyqtSignal(object)
    # dialog task payload dict (request_id, task, ok, error, ...)
    taskFinished = pyqtSignal(object)

    def __init__(self, db):
        super().__init__()
        self.db = db
        self._last_maintenance_ts = 0.0
        self._snapshots_since_maintenance = 0
        self._stopping = False
        self._latest_full_seq: Dict[str, int] = {}

    def request_stop(self):
        """Signal worker to skip pending snapshot jobs during shutdown."""
        self._stopping = True

    def process(self, job: Dict[str, Any]):
        """Slot: runs on worker thread via queued connection."""
        kind = job.get("kind")
        try:
            if kind == "shutdown":
                # Quit from inside the loop so every job queued before shutdown
                # (e.g. close_session) is processed; QThread.quit() from the GUI
                # thread would drop them.
                QThread.currentThread().quit()
                return
            # Session bookkeeping runs even while stopping so a clean exit is recorded
            if kind == "register_project":
                self.db.register_project(job["project_path"], job["project_name"])
                return
            if kind == "start_session":
                self.db.start_session(job["project_id"], session_id=job["session_id"])
                return
            if kind == "move_session":
                self.db.move_session_to_project(job["session_id"], job["project_id"])
                return
            if kind == "close_session":
                self.db.close_session_cleanly(job["session_id"])
                return
            if self._stopping:
                return
            if kind == "preview":
                self._do_preview(job)
                return
            if kind == "task":
                self._do_task(job)
                return
            if kind == "wipe":
                self._latest_full_seq.clear()
                self.db.clear_entire_database()  # includes VACUUM
                self.vacuumFinished.emit(float(self.db.get_database_size_mb()))
                return
            if kind == "vacuum":
                self.db.purge_old_snapshots(job.get("retention_days", 14))
                self.db.vacuum()
                self.vacuumFinished.emit(float(self.db.get_database_size_mb()))
                return
            if kind == "snapshot_full":
                layer_id = job.get("layer_id")
                seq = job.get("seq", 0)
                if layer_id and seq and seq < self._latest_full_seq.get(layer_id, 0):
                    return  # Superseded by a newer full scan for this layer
                self._do_full(job)
            elif kind == "snapshot_patch":
                self._do_patch(job)
            elif kind == "heartbeat":
                self.db.heartbeat(job["session_id"])
            elif kind == "cleanup_orphans":
                removed = self.db.cleanup_orphaned_features()
                if removed > 0:
                    _log(f"Cleaned up {removed} orphaned feature row(s) from recovery DB")
            elif kind == "maintenance":
                self._run_maintenance(job.get("retention_days", 14),
                                      job.get("max_db_mb", 100.0))
        except Exception as e:
            _log(f"Worker error ({kind}): {e}", Qgis.MessageLevel.Critical)
        finally:
            # Qt enters Python separately for each queued slot. Release the
            # SQLite handle here while this slot still owns the connection.
            self.db.close_thread_connection()

    def _emit(self, snapshot_id: Optional[int], job: Dict[str, Any]):
        layer_id = job["layer_id"]
        if snapshot_id:
            self.snapshotCreated.emit(int(snapshot_id), layer_id, job["trigger_type"])
            _log(f"Snapshot #{snapshot_id} written for layer {layer_id} "
                 f"({job['trigger_type']})")
            self._snapshots_since_maintenance += 1
            now = time.time()
            if (now - self._last_maintenance_ts > MAINTENANCE_INTERVAL_S
                    and self._snapshots_since_maintenance >= MAINTENANCE_MIN_SNAPSHOTS):
                self._run_maintenance(job.get("retention_days", 14),
                                      job.get("max_db_mb", 100.0))
        else:
            _log(f"No new snapshot needed for layer {layer_id} "
                 f"(unchanged or skipped)", Qgis.MessageLevel.Info)
        self.snapshotProcessed.emit(layer_id)

    def _do_full(self, job: Dict[str, Any]):
        snapshot_id = self.db.save_snapshot(
            session_id=job["session_id"],
            layer_id=job["layer_id"],
            project_id=job["project_id"],
            layer_name=job["layer_name"],
            geom_type=job["geom_type"],
            crs_authid=job["crs_authid"],
            fields_schema=job["fields_schema"],
            features_data=job["features_data"],
            trigger_type=job["trigger_type"],
            summary=job["summary"],
            max_keep=job["max_keep"],
        )
        self._emit(snapshot_id, job)

    def _do_patch(self, job: Dict[str, Any]):
        snapshot_id = self.db.apply_patch_save(
            session_id=job["session_id"],
            layer_id=job["layer_id"],
            project_id=job["project_id"],
            layer_name=job["layer_name"],
            geom_type=job["geom_type"],
            crs_authid=job["crs_authid"],
            fields_schema=job["fields_schema"],
            upserts=job["upserts"],
            deleted_fids=job["deleted_fids"],
            trigger_type=job["trigger_type"],
            summary=job["summary"],
            max_keep=job["max_keep"],
        )
        self._emit(snapshot_id, job)

    def _do_preview(self, job: Dict[str, Any]):
        """
        Reconstruct a snapshot and diff it against the previous one, off the
        GUI thread. The dialog only turns the result into QGIS features.
        """
        snapshot_id = job.get("snapshot_id")
        result: Dict[str, Any] = {"request_id": job["request_id"], "owner": job["owner"],
                                  "snapshot_id": snapshot_id, "ok": False}
        if job["cancel"].is_set():
            return
        db = job["db"]
        try:
            info = db.get_snapshot_info(snapshot_id)
            if info:
                features = db.get_snapshot_features(snapshot_id)
                prev_id = db.get_previous_snapshot_id(snapshot_id, info["layer_id"])
                if prev_id:
                    prev_features = db.get_snapshot_features(prev_id)
                    _, _, _, diff = db.compute_features_diff(prev_features, features)
                else:
                    diff = {"added": features, "deleted": [],
                            "modified": [], "unchanged": []}
                result.update(ok=True, info=info,
                              feature_count=len(features), diff=diff)
        except Exception as e:
            result["error"] = str(e)
        finally:
            if db.read_only:
                db.close_thread_connection()
        if not job["cancel"].is_set():
            self.previewReady.emit(result)

    def _do_task(self, job: Dict[str, Any]):
        """
        Heavy dialog actions (load / build / export / delete) run here so the
        GUI thread only does the final QGIS edit or project insert.
        """
        task = job.get("task")
        sid = job.get("snapshot_id")
        db = job["db"]
        result: Dict[str, Any] = {"request_id": job["request_id"], "owner": job["owner"],
                                  "task": task, "ok": False}
        try:
            if task == "open_database":
                archive = CrashRecoveryDB(job["path"], read_only=True)
                result.update(ok=True, db=archive)
            elif task == "load_features":
                info = db.get_snapshot_info(sid)
                if info:
                    result.update(ok=True, info=info,
                                  features=db.get_snapshot_features(sid))
                else:
                    result["error"] = "Restore point no longer exists"
            elif task in ("new_layer", "export"):
                layer = build_snapshot_layer(db, sid)
                if layer is None:
                    result["error"] = "Could not build layer from restore point"
                elif task == "export":
                    options = QgsVectorFileWriter.SaveVectorOptions()
                    options.driverName = job["driver"]
                    res = QgsVectorFileWriter.writeAsVectorFormatV3(
                        layer, job["path"], job["transform_context"], options)
                    error, msg = res[0], res[1]
                    result["path"] = job["path"]
                    if error == QgsVectorFileWriter.WriterError.NoError:
                        result["ok"] = True
                    else:
                        result["error"] = msg
                else:
                    # Hand the finished layer over to the GUI thread
                    layer.moveToThread(QCoreApplication.instance().thread())
                    result.update(ok=True, layer=layer)
            elif task == "revert_plan":
                # For each checked inspector row find its state in the previous
                # snapshot (match by FID, then by identical geometry, like the diff).
                info = db.get_snapshot_info(sid)
                prev_id = db.get_previous_snapshot_id(sid, info["layer_id"]) if info else None
                if not prev_id:
                    result["error"] = "no_previous"
                else:
                    prev_features = db.get_snapshot_features(prev_id)
                    prev_by_fid = {f[0]: f for f in prev_features}
                    prev_by_wkb = {f[1]: f for f in prev_features if f[1]}
                    plan = []
                    for fid, wkb_bytes, attrs, status in job["items"]:
                        if status == "deleted":
                            # Row already carries the pre-delete state
                            plan.append((fid, status, (fid, wkb_bytes, attrs)))
                            continue
                        prev = prev_by_fid.get(fid) if fid >= 0 else None
                        if prev is None and wkb_bytes:
                            prev = prev_by_wkb.get(wkb_bytes)
                        plan.append((fid, status, prev))
                    result.update(ok=True, prev_id=prev_id, plan=plan)
            elif task == "delete_snapshot":
                db.delete_snapshot(sid)
                result["ok"] = True
            elif task == "clear_layer":
                db.clear_layer_history(job["layer_id"])
                result.update(ok=True, layer_id=job["layer_id"])
            else:
                result["error"] = f"Unknown task: {task}"
        except Exception as e:
            result["error"] = str(e)
        finally:
            if db.read_only:
                db.close_thread_connection()
        self.taskFinished.emit(result)

    def _run_maintenance(self, retention_days: int, max_db_mb: float):
        try:
            self.db.cleanup_orphaned_features()
            self.db.purge_old_snapshots(retention_days)
            self.db.enforce_max_database_size(max_db_mb)  # off UI thread now
            self._last_maintenance_ts = time.time()
            self._snapshots_since_maintenance = 0
        except Exception as e:
            _log(f"Maintenance error: {e}", Qgis.MessageLevel.Warning)
