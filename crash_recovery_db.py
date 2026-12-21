"""
SQLite storage engine for Gruhanaksha Layer Crash Recovery & Restore Points.
High-durability WAL mode, fast binary WKB geometry serialization, and transaction safety.
"""
import os
import sqlite3
import json
import uuid
import datetime
import hashlib
import threading
import time
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple


# Long pure-Python loops on the worker thread hold the GIL; yield it this often
# so Python slots on the QGIS GUI thread (signal handlers, plugins) are not starved.
GIL_YIELD_EVERY = 2000


class CrashRecoveryDB:
    """Manages SQLite storage for layer snapshots, transactions, and session heartbeats."""

    GUI_BUSY_TIMEOUT_MS = 3000
    WORKER_BUSY_TIMEOUT_MS = 30000

    @staticmethod
    def make_project_id(project_path: str) -> str:
        """Deterministic project id (path hash) so callers can compute it without a DB write."""
        norm_path = os.path.normpath(project_path) if project_path else "Untitled"
        return hashlib.sha256(norm_path.encode('utf-8')).hexdigest()[:16]

    def __init__(self, db_path: Optional[str] = None, *, read_only: bool = False):
        self.read_only = read_only
        self._local = threading.local()
        if not db_path:
            user_dir = os.path.join(os.path.expanduser("~"), ".gruhanaksha")
            self.db_path = os.path.join(user_dir, "crash_recovery.db")
        else:
            self.db_path = os.path.abspath(db_path)

        if read_only:
            try:
                self._inspect_existing_database()
            finally:
                self.close_thread_connection()
        else:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            self._init_db()
            self._has_delta_chain = self._has_pins = True

    def _inspect_existing_database(self):
        """Validate the recovery schema and recognize older full-snapshot databases."""
        conn = self._get_connection()
        conn.execute("""
            SELECT rp.id, rp.session_id, rp.layer_id, rp.timestamp, rp.trigger_type,
                   rp.feature_count, rp.added_count, rp.deleted_count, rp.modified_count,
                   rp.summary, l.layer_name, l.geom_type, l.crs_authid, l.fields_json,
                   p.name, p.project_path, f.fid, f.geom_wkb, f.attributes_json
            FROM restore_points rp
            JOIN layers l ON l.layer_id = rp.layer_id
            LEFT JOIN sessions s ON s.session_id = rp.session_id
            LEFT JOIN projects p ON p.project_id = COALESCE(s.project_id, l.project_id)
            LEFT JOIN features_snapshot f ON f.snapshot_id = rp.id
            LIMIT 0
        """)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(restore_points)")}
        self._has_pins = "is_pinned" in columns
        self._has_delta_chain = "base_snapshot_id" in columns
        if self._has_delta_chain:
            conn.execute("""
                SELECT snapshot_id, fid, is_deleted, geom_wkb, attributes_json
                FROM features_delta LIMIT 0
            """)

    def _get_connection(self) -> sqlite3.Connection:
        """Get a persistent per-thread connection configured with WAL and busy timeout."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        # The GUI thread must never sit in a long busy-wait on a lock held by
        # the worker thread: that is what turns into "QGIS (Not Responding)".
        is_gui_thread = threading.current_thread() is threading.main_thread()
        busy_ms = self.GUI_BUSY_TIMEOUT_MS if is_gui_thread else self.WORKER_BUSY_TIMEOUT_MS

        if self.read_only:
            uri = Path(self.db_path).as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=busy_ms / 1000.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema = OFF;")
            self._local.conn = conn
            return conn

        conn = sqlite3.connect(self.db_path, timeout=busy_ms / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)};")
        conn.execute("PRAGMA journal_size_limit = 8388608;")  # truncate WAL back to <= 8 MB
        conn.execute("PRAGMA cache_size = -8000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA mmap_size = 268435456;")
        self._local.conn = conn
        return conn

    def close_thread_connection(self):
        """Close the calling thread's persistent connection (used at worker shutdown)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    def _init_db(self):
        """Create tables and indices if not present."""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            # Projects table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    project_path TEXT,
                    name TEXT,
                    last_updated TEXT
                )
            """)

            # Sessions table for crash tracking
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    project_id TEXT,
                    start_time TEXT,
                    last_heartbeat TEXT,
                    is_crashed INTEGER DEFAULT 1,
                    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE CASCADE
                )
            """)

            # Layers table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS layers (
                    layer_id TEXT PRIMARY KEY,
                    project_id TEXT,
                    layer_name TEXT,
                    geom_type TEXT,
                    crs_authid TEXT,
                    fields_json TEXT,
                    last_updated TEXT,
                    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE CASCADE
                )
            """)

            # Restore Points (Snapshots)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS restore_points (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    layer_id TEXT,
                    timestamp TEXT,
                    trigger_type TEXT,
                    feature_count INTEGER,
                    added_count INTEGER DEFAULT 0,
                    deleted_count INTEGER DEFAULT 0,
                    modified_count INTEGER DEFAULT 0,
                    summary TEXT,
                    layer_hash TEXT,
                    is_pinned INTEGER DEFAULT 0,
                    tag TEXT DEFAULT '',
                    base_snapshot_id INTEGER DEFAULT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE SET NULL,
                    FOREIGN KEY (layer_id) REFERENCES layers(layer_id) ON DELETE CASCADE
                )
            """)

            # Migrations for existing DBs
            try:
                cursor.execute("ALTER TABLE restore_points ADD COLUMN is_pinned INTEGER DEFAULT 0;")
            except sqlite3.OperationalError:
                pass

            try:
                cursor.execute("ALTER TABLE restore_points ADD COLUMN tag TEXT DEFAULT '';")
            except sqlite3.OperationalError:
                pass

            try:
                cursor.execute("ALTER TABLE restore_points ADD COLUMN base_snapshot_id INTEGER DEFAULT NULL;")
            except sqlite3.OperationalError:
                pass

            # Features binary & attribute storage (full keyframes)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS features_snapshot (
                    snapshot_id INTEGER,
                    fid INTEGER,
                    geom_wkb BLOB,
                    attributes_json TEXT,
                    PRIMARY KEY (snapshot_id, fid),
                    FOREIGN KEY (snapshot_id) REFERENCES restore_points(id) ON DELETE CASCADE
                )
            """)

            # Incremental delta storage (only changed/added/deleted FIDs)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS features_delta (
                    snapshot_id INTEGER,
                    fid INTEGER,
                    is_deleted INTEGER DEFAULT 0,
                    geom_wkb BLOB,
                    attributes_json TEXT,
                    PRIMARY KEY (snapshot_id, fid),
                    FOREIGN KEY (snapshot_id) REFERENCES restore_points(id) ON DELETE CASCADE
                )
            """)

            # Indices
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_rp_layer_id ON restore_points(layer_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_rp_timestamp ON restore_points(timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_rp_pinned ON restore_points(is_pinned);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_rp_base ON restore_points(base_snapshot_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id);")
            # Without these, check_unclean_sessions / project joins / session cascades
            # do full scans of restore_points and layers.
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_rp_session ON restore_points(session_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_layers_project ON layers(project_id);")
            cursor.execute("DROP INDEX IF EXISTS idx_feat_snapshot;")
            conn.commit()

    # --- Project & Session Tracking ---

    def register_project(self, project_path: str, name: str) -> str:
        """Register or update a project by path hash."""
        norm_path = os.path.normpath(project_path) if project_path else "Untitled"
        project_id = self.make_project_id(project_path)
        now = datetime.datetime.now().isoformat()

        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO projects (project_id, project_path, name, last_updated)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    project_path = excluded.project_path,
                    name = excluded.name,
                    last_updated = excluded.last_updated
            """, (project_id, norm_path, name, now))
            conn.commit()
        return project_id

    def start_session(self, project_id: str, session_id: Optional[str] = None) -> str:
        """Start a new session with is_crashed=1 until clean exit."""
        session_id = session_id or str(uuid.uuid4())
        now = datetime.datetime.now().isoformat()

        with self._get_connection() as conn:
            # Project row may not exist yet if registration was queued after a wipe
            conn.execute("""
                INSERT OR IGNORE INTO projects (project_id, project_path, name, last_updated)
                VALUES (?, ?, ?, ?)
            """, (project_id, "", "Active Project", now))
            conn.execute("""
                INSERT OR IGNORE INTO sessions (session_id, project_id, start_time, last_heartbeat, is_crashed)
                VALUES (?, ?, ?, ?, 1)
            """, (session_id, project_id, now, now))
            conn.commit()
        return session_id

    def heartbeat(self, session_id: str):
        """Update last heartbeat timestamp silently."""
        now = datetime.datetime.now().isoformat()
        try:
            with self._get_connection() as conn:
                conn.execute("""
                    UPDATE sessions SET last_heartbeat = ? WHERE session_id = ?
                """, (now, session_id))
                conn.commit()
        except sqlite3.Error:
            pass

    def move_session_to_project(self, session_id: str, project_id: str):
        """Associate snapshots taken before the first project save with the saved project."""
        with self._get_connection() as conn:
            conn.execute("UPDATE sessions SET project_id = ? WHERE session_id = ?",
                         (project_id, session_id))

    def close_session_cleanly(self, session_id: str):
        """Mark session as cleanly terminated."""
        now = datetime.datetime.now().isoformat()
        try:
            with self._get_connection() as conn:
                conn.execute("""
                    UPDATE sessions SET last_heartbeat = ?, is_crashed = 0 WHERE session_id = ?
                """, (now, session_id))
                conn.commit()
        except sqlite3.Error:
            pass

    def check_unclean_sessions(self, project_id: str) -> List[Dict[str, Any]]:
        """Find past sessions that crashed (is_crashed=1) for this project."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT s.session_id, s.start_time, s.last_heartbeat, COUNT(rp.id) as point_count
                FROM sessions s
                LEFT JOIN restore_points rp ON s.session_id = rp.session_id
                WHERE s.project_id = ? AND s.is_crashed = 1
                GROUP BY s.session_id
                HAVING point_count > 0
                ORDER BY s.last_heartbeat DESC
            """, (project_id,))
            return [dict(row) for row in cursor.fetchall()]

    # --- Layer & Snapshot Operations ---

    def register_layer(self, layer_id: str, project_id: str, layer_name: str,
                       geom_type: str, crs_authid: str, fields_schema: List[Dict[str, str]]):
        """Register or update layer metadata and schema."""
        now = datetime.datetime.now().isoformat()
        fields_json = json.dumps(fields_schema)

        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO layers (layer_id, project_id, layer_name, geom_type, crs_authid, fields_json, last_updated)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    layer_name = excluded.layer_name,
                    geom_type = excluded.geom_type,
                    crs_authid = excluded.crs_authid,
                    fields_json = excluded.fields_json,
                    last_updated = excluded.last_updated
            """, (layer_id, project_id, layer_name, geom_type, crs_authid, fields_json, now))
            conn.commit()

    def get_latest_layer_hash(self, layer_id: str) -> Optional[str]:
        """Fetch the most recent layer content hash to prevent duplicate identical snapshots."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT layer_hash FROM restore_points
                WHERE layer_id = ?
                ORDER BY id DESC LIMIT 1
            """, (layer_id,))
            row = cursor.fetchone()
            return row["layer_hash"] if row else None

    @staticmethod
    def compute_features_diff(
        prev_features: List[Tuple[int, Optional[bytes], Dict[str, Any]]],
        curr_features: List[Tuple[int, Optional[bytes], Dict[str, Any]]]
    ) -> Tuple[int, int, int, Dict[str, List[Tuple[int, Optional[bytes], Dict[str, Any]]]]]:
        """
        Computes added, deleted, and modified features between two snapshots.
        Handles positive FIDs, temporary negative edit FIDs, and geometry matching.
        """
        prev_by_fid = {f[0]: f for f in prev_features}
        curr_by_fid = {f[0]: f for f in curr_features}

        prev_by_wkb = {f[1]: f for f in prev_features if f[1]}
        curr_by_wkb = {f[1]: f for f in curr_features if f[1]}

        matched_prev_fids = set()
        matched_curr_fids = set()

        added = []
        deleted = []
        modified = []
        unchanged = []

        # 1. Match non-negative stable FIDs (including FID 0)
        for fid, curr_wkb, curr_attrs in curr_features:
            if fid >= 0 and fid in prev_by_fid:
                prev_fid, prev_wkb, prev_attrs = prev_by_fid[fid]
                matched_prev_fids.add(fid)
                matched_curr_fids.add(fid)
                if prev_wkb == curr_wkb and prev_attrs == curr_attrs:
                    unchanged.append((fid, curr_wkb, curr_attrs))
                else:
                    modified.append((fid, curr_wkb, curr_attrs))

        # 2. Match exact WKB geometries for remaining features (handles commit of negative FIDs to positive)
        for fid, curr_wkb, curr_attrs in curr_features:
            if fid not in matched_curr_fids and curr_wkb and curr_wkb in prev_by_wkb:
                prev_f = prev_by_wkb[curr_wkb]
                prev_fid = prev_f[0]
                if prev_fid not in matched_prev_fids:
                    matched_prev_fids.add(prev_fid)
                    matched_curr_fids.add(fid)
                    if curr_attrs == prev_f[2]:
                        unchanged.append((fid, curr_wkb, curr_attrs))
                    else:
                        modified.append((fid, curr_wkb, curr_attrs))

        # 3. Match negative FIDs by identical negative FID if not matched yet
        for fid, curr_wkb, curr_attrs in curr_features:
            if fid not in matched_curr_fids and fid < 0 and fid in prev_by_fid:
                prev_fid, prev_wkb, prev_attrs = prev_by_fid[fid]
                if prev_fid not in matched_prev_fids:
                    matched_prev_fids.add(prev_fid)
                    matched_curr_fids.add(fid)
                    if prev_wkb == curr_wkb and prev_attrs == curr_attrs:
                        unchanged.append((fid, curr_wkb, curr_attrs))
                    else:
                        modified.append((fid, curr_wkb, curr_attrs))

        # 4. Any remaining in curr_features is strictly ADDED
        for fid, curr_wkb, curr_attrs in curr_features:
            if fid not in matched_curr_fids:
                added.append((fid, curr_wkb, curr_attrs))

        # 5. Any remaining in prev_features is strictly DELETED
        for fid, prev_wkb, prev_attrs in prev_features:
            if fid not in matched_prev_fids:
                deleted.append((fid, prev_wkb, prev_attrs))

        return len(added), len(deleted), len(modified), {
            'added': added,
            'deleted': deleted,
            'modified': modified,
            'unchanged': unchanged
        }

    def compute_features_hash(self, features_data) -> str:
        """Compute robust content hash over full feature set."""
        hasher = hashlib.sha256()
        hasher.update(str(len(features_data)).encode('utf-8'))
        for i, (fid, wkb, attrs) in enumerate(features_data):
            if i and i % GIL_YIELD_EVERY == 0:
                time.sleep(0)  # let the QGIS GUI thread take the GIL
            hasher.update(str(fid).encode('utf-8'))
            if wkb:
                hasher.update(wkb)
            hasher.update(json.dumps(attrs, sort_keys=True).encode('utf-8'))
        return hasher.hexdigest()

    def _save_core(self, session_id: str, layer_id: str, project_id: str,
                   layer_name: str, geom_type: str, crs_authid: str,
                   fields_schema: List[Dict[str, str]],
                   features_data: List[Tuple[int, Optional[bytes], Dict[str, Any]]],
                   trigger_type: str, summary: str, max_keep: int,
                   skip_hash_check: bool = False,
                   prev_features: Optional[List[Tuple[int, Optional[bytes], Dict[str, Any]]]] = None
                   ) -> Optional[int]:
        """Write one atomic snapshot of the given full feature set."""
        now = datetime.datetime.now().isoformat()
        layer_hash = self.compute_features_hash(features_data)

        # Check if identical to last snapshot
        if not skip_hash_check:
            last_hash = self.get_latest_layer_hash(layer_id)
            if last_hash == layer_hash and trigger_type != "MANUAL":
                return None  # No changes, skip duplicate

        # Register layer metadata first (ensure project row exists if DB was wiped)
        with self._get_connection() as conn:
            if project_id:
                conn.execute("""
                    INSERT OR IGNORE INTO projects (project_id, project_path, name, last_updated)
                    VALUES (?, ?, ?, ?)
                """, (project_id, "", "Active Project", now))
            if session_id:
                row = conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    session_id = None
        self.register_layer(layer_id, project_id, layer_name, geom_type, crs_authid, fields_schema)

        # Calculate diff counts if previous snapshot exists
        added_count = 0
        deleted_count = 0
        modified_count = 0

        if prev_features is None:
            prev_snapshot = self.get_latest_snapshot_id(layer_id)
            if prev_snapshot:
                prev_features = self.get_snapshot_features(prev_snapshot)

        if prev_features is not None:
            added_count, deleted_count, modified_count, _ = self.compute_features_diff(
                prev_features, features_data
            )
        else:
            added_count = len(features_data)

        feature_count = len(features_data)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO restore_points (
                    session_id, layer_id, timestamp, trigger_type, feature_count,
                    added_count, deleted_count, modified_count, summary, layer_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                session_id, layer_id, now, trigger_type, feature_count,
                added_count, deleted_count, modified_count, summary, layer_hash
            ))
            snapshot_id = cursor.lastrowid

            # Insert all features in batch
            feature_rows = [
                (snapshot_id, fid, sqlite3.Binary(wkb) if wkb else None, json.dumps(attrs))
                for fid, wkb, attrs in features_data
            ]
            cursor.executemany("""
                INSERT INTO features_snapshot (snapshot_id, fid, geom_wkb, attributes_json)
                VALUES (?, ?, ?, ?)
            """, feature_rows)

            conn.commit()

        # Prune old snapshots exceeding limit
        self.prune_snapshots(layer_id, max_keep=max_keep)
        return snapshot_id

    def save_snapshot(self, session_id: str, layer_id: str, project_id: str,
                      layer_name: str, geom_type: str, crs_authid: str,
                      fields_schema: List[Dict[str, str]],
                      features_data: List[Tuple[int, bytes, Dict[str, Any]]],
                      trigger_type: str = "EDIT",
                      summary: str = "",
                      max_keep: int = 50) -> Optional[int]:
        """
        Save a full atomic snapshot of a layer in SQLite.
        features_data: List of (fid, wkb_bytes, attributes_dict)
        Computes delta counts compared to previous snapshot.
        """
        return self._save_core(
            session_id, layer_id, project_id, layer_name, geom_type, crs_authid,
            fields_schema, features_data, trigger_type, summary, max_keep
        )

    MAX_DELTA_CHAIN = 10

    def _get_chain(self, conn: sqlite3.Connection, snapshot_id: int) -> List[int]:
        """Return [keyframe_id, ..., snapshot_id] ordered from base keyframe to target."""
        if not self._has_delta_chain:
            row = conn.execute("SELECT 1 FROM restore_points WHERE id = ?", (snapshot_id,)).fetchone()
            return [snapshot_id] if row else []

        chain: List[int] = []
        seen = set()
        curr: Optional[int] = snapshot_id
        while curr is not None:
            if curr in seen:
                raise sqlite3.DatabaseError(f"Restore point #{snapshot_id} has a circular snapshot chain.")
            seen.add(curr)
            row = conn.execute(
                "SELECT base_snapshot_id FROM restore_points WHERE id = ?", (curr,)
            ).fetchone()
            if row is None:
                if chain:
                    raise sqlite3.DatabaseError(
                        f"Restore point #{snapshot_id} is missing base snapshot #{curr}.")
                break
            chain.append(curr)
            curr = row["base_snapshot_id"]
        chain.reverse()
        return chain

    def _fid_exists_in_chain(self, conn: sqlite3.Connection, chain: List[int], fid: int) -> bool:
        """Check whether fid exists at the end of the given snapshot chain."""
        if not chain:
            return False
        # Walk backwards from newest delta to keyframe; first hit determines state
        for sid in reversed(chain[1:]):
            row = conn.execute(
                "SELECT is_deleted FROM features_delta WHERE snapshot_id = ? AND fid = ?",
                (sid, fid),
            ).fetchone()
            if row is not None:
                return not bool(row["is_deleted"])
        row = conn.execute(
            "SELECT 1 FROM features_snapshot WHERE snapshot_id = ? AND fid = ?",
            (chain[0], fid),
        ).fetchone()
        return row is not None

    def _fids_existing_in_chain(self, conn: sqlite3.Connection, chain: List[int],
                                candidates: set) -> set:
        """
        Return which candidate fids exist at the end of the chain.
        One query per chain link instead of one per (fid, link): a 10k-feature
        patch used to issue ~100k queries on the worker thread.
        """
        if not chain or not candidates:
            return set()
        existing: set = set()
        unresolved = set(candidates)
        # Newest delta first; the first delta that mentions a fid decides its state
        for sid in reversed(chain[1:]):
            if not unresolved:
                break
            for row in conn.execute(
                    "SELECT fid, is_deleted FROM features_delta WHERE snapshot_id = ?", (sid,)):
                fid = row["fid"]
                if fid in unresolved:
                    unresolved.discard(fid)
                    if not row["is_deleted"]:
                        existing.add(fid)
        if unresolved:
            for row in conn.execute(
                    "SELECT fid FROM features_snapshot WHERE snapshot_id = ?", (chain[0],)):
                if row["fid"] in unresolved:
                    existing.add(row["fid"])
        return existing

    def _reconstruct_features(
        self, conn: sqlite3.Connection, snapshot_id: int
    ) -> List[Tuple[int, Optional[bytes], Dict[str, Any]]]:
        """Reconstruct full feature list for any snapshot (keyframe or delta)."""
        chain = self._get_chain(conn, snapshot_id)
        if not chain:
            return []

        base: Dict[int, Tuple[Optional[bytes], Dict[str, Any]]] = {}
        rows = conn.execute(
            "SELECT fid, geom_wkb, attributes_json FROM features_snapshot WHERE snapshot_id = ?",
            (chain[0],),
        ).fetchall()
        for i, row in enumerate(rows):
            if i and i % GIL_YIELD_EVERY == 0:
                time.sleep(0)  # let the QGIS GUI thread take the GIL
            geom_wkb = bytes(row["geom_wkb"]) if row["geom_wkb"] is not None else None
            attrs = json.loads(row["attributes_json"]) if row["attributes_json"] else {}
            base[row["fid"]] = (geom_wkb, attrs)

        for sid in chain[1:]:
            d_rows = conn.execute(
                "SELECT fid, is_deleted, geom_wkb, attributes_json FROM features_delta WHERE snapshot_id = ?",
                (sid,),
            ).fetchall()
            for row in d_rows:
                fid = row["fid"]
                if row["is_deleted"]:
                    base.pop(fid, None)
                else:
                    geom_wkb = bytes(row["geom_wkb"]) if row["geom_wkb"] is not None else None
                    attrs = json.loads(row["attributes_json"]) if row["attributes_json"] else {}
                    base[fid] = (geom_wkb, attrs)

        return [(fid, wkb, attrs) for fid, (wkb, attrs) in sorted(base.items())]

    def _materialize_snapshot(self, conn: sqlite3.Connection, snapshot_id: int):
        """Promote a delta snapshot to a standalone full keyframe."""
        row = conn.execute(
            "SELECT base_snapshot_id FROM restore_points WHERE id = ?", (snapshot_id,)
        ).fetchone()
        if not row or row["base_snapshot_id"] is None:
            return
        features = self._reconstruct_features(conn, snapshot_id)
        feature_rows = [
            (snapshot_id, fid, sqlite3.Binary(wkb) if wkb else None, json.dumps(attrs))
            for fid, wkb, attrs in features
        ]
        conn.executemany("""
            INSERT OR REPLACE INTO features_snapshot (snapshot_id, fid, geom_wkb, attributes_json)
            VALUES (?, ?, ?, ?)
        """, feature_rows)
        conn.execute("DELETE FROM features_delta WHERE snapshot_id = ?", (snapshot_id,))
        conn.execute("UPDATE restore_points SET base_snapshot_id = NULL WHERE id = ?", (snapshot_id,))

    def _delete_restore_points(self, conn: sqlite3.Connection, ids_to_delete: List[int]) -> int:
        """Delete restore points safely, materializing any remaining dependents first."""
        if not ids_to_delete:
            return 0
        # Parameterised per-id statements (no SQL built from strings; Bandit B608)
        del_set = set(ids_to_delete)
        dep_ids = set()
        for sid in del_set:
            for dep in conn.execute(
                    "SELECT id FROM restore_points WHERE base_snapshot_id = ?", (sid,)):
                dep_ids.add(dep["id"])
        for dep_id in sorted(dep_ids - del_set):
            self._materialize_snapshot(conn, dep_id)
        cursor = conn.executemany("DELETE FROM restore_points WHERE id = ?",
                                  [(sid,) for sid in del_set])
        return cursor.rowcount

    def apply_patch_save(self, session_id: str, layer_id: str, project_id: str,
                         layer_name: str, geom_type: str, crs_authid: str,
                         fields_schema: List[Dict[str, str]],
                         upserts: List[Tuple[int, Optional[bytes], Dict[str, Any]]],
                         deleted_fids: List[int],
                         trigger_type: str = "EDIT",
                         summary: str = "",
                         max_keep: int = 50) -> Optional[int]:
        """
        Store an incremental edit-buffer patch as a lightweight delta snapshot
        (or promote to a full keyframe every MAX_DELTA_CHAIN edits).
        """
        if not upserts and not deleted_fids:
            return None

        prev_snapshot = self.get_latest_snapshot_id(layer_id)
        if not prev_snapshot:
            return None  # No baseline yet; caller must schedule a full scan

        with self._get_connection() as conn:
            chain = self._get_chain(conn, prev_snapshot)
            if not chain:
                return None

            # Promote to full keyframe periodically to keep restore fast
            if len(chain) >= self.MAX_DELTA_CHAIN:
                prev_features = self._reconstruct_features(conn, prev_snapshot)
                base = {fid: (wkb, attrs) for fid, wkb, attrs in prev_features}
                for fid in deleted_fids:
                    base.pop(fid, None)
                for fid, wkb, attrs in upserts:
                    base[fid] = (wkb, attrs)
                merged = [(fid, wkb, attrs) for fid, (wkb, attrs) in sorted(base.items())]
                return self._save_core(
                    session_id, layer_id, project_id, layer_name, geom_type, crs_authid,
                    fields_schema, merged, trigger_type, summary, max_keep,
                    prev_features=prev_features,
                )

            prev_row = conn.execute(
                "SELECT feature_count, layer_hash FROM restore_points WHERE id = ?",
                (prev_snapshot,),
            ).fetchone()
            prev_count = int(prev_row["feature_count"] or 0) if prev_row else 0
            prev_hash = prev_row["layer_hash"] if prev_row else ""

            upsert_fids = {fid for fid, _, _ in upserts}
            existing = self._fids_existing_in_chain(
                conn, chain, upsert_fids | set(deleted_fids))
            modified_count = len(upsert_fids & existing)
            added_count = len(upsert_fids) - modified_count
            deleted_count = sum(1 for fid in set(deleted_fids) if fid in existing)

            feature_count = max(0, prev_count + added_count - deleted_count)
            hasher = hashlib.sha256()
            hasher.update((prev_hash or "").encode("utf-8"))
            for fid, wkb, attrs in sorted(upserts, key=lambda x: x[0]):
                hasher.update(str(fid).encode("utf-8"))
                if wkb:
                    hasher.update(wkb)
                hasher.update(json.dumps(attrs, sort_keys=True).encode("utf-8"))
            for fid in sorted(deleted_fids):
                hasher.update(f"del:{fid}".encode("utf-8"))
            layer_hash = hasher.hexdigest()

        now = datetime.datetime.now().isoformat()
        with self._get_connection() as conn:
            if project_id:
                conn.execute("""
                    INSERT OR IGNORE INTO projects (project_id, project_path, name, last_updated)
                    VALUES (?, ?, ?, ?)
                """, (project_id, "", "Active Project", now))
            if session_id:
                row = conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    session_id = None

        self.register_layer(layer_id, project_id, layer_name, geom_type, crs_authid, fields_schema)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO restore_points (
                    session_id, layer_id, timestamp, trigger_type, feature_count,
                    added_count, deleted_count, modified_count, summary, layer_hash,
                    base_snapshot_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                session_id, layer_id, now, trigger_type, feature_count,
                added_count, deleted_count, modified_count, summary, layer_hash,
                prev_snapshot,
            ))
            snapshot_id = cursor.lastrowid

            delta_rows = [
                (snapshot_id, fid, 0, sqlite3.Binary(wkb) if wkb else None, json.dumps(attrs))
                for fid, wkb, attrs in upserts
            ]
            for fid in deleted_fids:
                delta_rows.append((snapshot_id, fid, 1, None, None))

            cursor.executemany("""
                INSERT OR REPLACE INTO features_delta (
                    snapshot_id, fid, is_deleted, geom_wkb, attributes_json
                ) VALUES (?, ?, ?, ?, ?)
            """, delta_rows)
            conn.commit()

        self.prune_snapshots(layer_id, max_keep=max_keep)
        return snapshot_id

    def get_latest_snapshot_id(self, layer_id: str) -> Optional[int]:
        """Get latest snapshot ID for a layer."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id FROM restore_points WHERE layer_id = ? ORDER BY id DESC LIMIT 1
            """, (layer_id,))
            row = cursor.fetchone()
            return row["id"] if row else None

    def get_previous_snapshot_id(self, snapshot_id: int, layer_id: str) -> Optional[int]:
        """Get the snapshot ID that immediately preceded this one for the same layer."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id FROM restore_points
                WHERE layer_id = ? AND id < ?
                ORDER BY id DESC LIMIT 1
            """, (layer_id, snapshot_id))
            row = cursor.fetchone()
            return row["id"] if row else None

    def toggle_pin_snapshot(self, snapshot_id: int) -> bool:
        """Toggle is_pinned between 0 and 1. Returns new pinned state."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT is_pinned FROM restore_points WHERE id = ?", (snapshot_id,))
            row = cursor.fetchone()
            if not row:
                return False
            new_pinned = 0 if row["is_pinned"] else 1
            cursor.execute("UPDATE restore_points SET is_pinned = ? WHERE id = ?", (new_pinned, snapshot_id))
            conn.commit()
            return bool(new_pinned)

    def set_snapshot_tag(self, snapshot_id: int, tag: str):
        """Set custom label/name tag on a restore point."""
        with self._get_connection() as conn:
            conn.execute("UPDATE restore_points SET tag = ? WHERE id = ?", (tag, snapshot_id))
            conn.commit()

    def get_recovery_projects(self) -> List[Dict[str, Any]]:
        """List projects that have saved restore points."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT p.project_id, p.name, p.project_path
                FROM projects p
                WHERE EXISTS (
                    SELECT 1 FROM sessions s JOIN restore_points rp ON rp.session_id = s.session_id
                    WHERE s.project_id = p.project_id
                ) OR EXISTS (
                    SELECT 1 FROM layers l JOIN restore_points rp ON rp.layer_id = l.layer_id
                    LEFT JOIN sessions s ON s.session_id = rp.session_id
                    WHERE l.project_id = p.project_id AND s.project_id IS NULL
                )
                ORDER BY p.name COLLATE NOCASE, p.project_path
            """)
            return [dict(row) for row in rows]

    def get_recovery_layers(self, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List layers recorded in the selected recovery history."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT l.layer_id, l.layer_name FROM layers l
                WHERE EXISTS (
                    SELECT 1 FROM restore_points rp
                    LEFT JOIN sessions s ON s.session_id = rp.session_id
                    WHERE rp.layer_id = l.layer_id
                      AND (? IS NULL OR COALESCE(s.project_id, l.project_id) = ?)
                )
                ORDER BY l.layer_name COLLATE NOCASE, l.layer_id
            """, (project_id, project_id))
            return [dict(row) for row in rows]

    def get_restore_points(self, layer_id: Optional[str] = None,
                           project_id: Optional[str] = None,
                           limit: int = 150) -> List[Dict[str, Any]]:
        """Retrieve list of restore points sorted descending by timestamp."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT rp.*, l.layer_name, l.geom_type, l.crs_authid
                FROM restore_points rp
                JOIN layers l ON rp.layer_id = l.layer_id
                LEFT JOIN sessions s ON rp.session_id = s.session_id
                WHERE 1=1
            """
            params: List[Any] = []
            if layer_id:
                query += " AND rp.layer_id = ?"
                params.append(layer_id)
            if project_id:
                query += " AND COALESCE(s.project_id, l.project_id) = ?"
                params.append(project_id)

            query += " ORDER BY "
            if self._has_pins:
                query += "rp.is_pinned DESC, "
            query += "rp.id DESC LIMIT ?"
            params.append(limit)

            cursor.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]

    def get_snapshot_info(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        """Get detailed metadata for a specific snapshot."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT rp.*, l.layer_name, l.geom_type, l.crs_authid, l.fields_json
                FROM restore_points rp
                JOIN layers l ON rp.layer_id = l.layer_id
                WHERE rp.id = ?
            """, (snapshot_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_snapshot_features(self, snapshot_id: int) -> List[Tuple[int, Optional[bytes], Dict[str, Any]]]:
        """Fetch all features for a snapshot as list of (fid, wkb_bytes, attributes_dict)."""
        with self._get_connection() as conn:
            conn.execute("BEGIN")
            return self._reconstruct_features(conn, snapshot_id)

    def get_snapshot_features_dict(self, snapshot_id: int) -> Dict[int, Tuple[Optional[bytes], Dict[str, Any]]]:
        """Fetch features as dict keyed by fid: {fid: (wkb_bytes, attrs)}."""
        features = self.get_snapshot_features(snapshot_id)
        return {fid: (wkb, attrs) for fid, wkb, attrs in features}

    def prune_snapshots(self, layer_id: str, max_keep: int = 50):
        """Retain only the latest max_keep unpinned snapshots for a layer."""
        if max_keep <= 0:
            return
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT id FROM restore_points
                WHERE layer_id = ? AND is_pinned = 0 AND id NOT IN (
                    SELECT id FROM restore_points
                    WHERE layer_id = ?
                    ORDER BY id DESC LIMIT ?
                )
            """, (layer_id, layer_id, max_keep)).fetchall()
            self._delete_restore_points(conn, [r["id"] for r in rows])
            conn.commit()

    def delete_snapshot(self, snapshot_id: int):
        """Delete a single snapshot and its features."""
        with self._get_connection() as conn:
            self._delete_restore_points(conn, [snapshot_id])
            conn.commit()

    def clear_layer_history(self, layer_id: str):
        """Delete all snapshots and registration for one layer."""
        with self._get_connection() as conn:
            conn.execute("""
                DELETE FROM features_delta WHERE snapshot_id IN (
                    SELECT id FROM restore_points WHERE layer_id = ?
                )
            """, (layer_id,))
            conn.execute("""
                DELETE FROM features_snapshot WHERE snapshot_id IN (
                    SELECT id FROM restore_points WHERE layer_id = ?
                )
            """, (layer_id,))
            conn.execute("DELETE FROM restore_points WHERE layer_id = ?", (layer_id,))
            conn.execute("DELETE FROM layers WHERE layer_id = ?", (layer_id,))
            conn.commit()

    def get_database_size_bytes(self) -> int:
        """Get total size of SQLite DB file including WAL and SHM files."""
        total = 0
        for suffix in ["", "-wal", "-shm"]:
            path = self.db_path + suffix
            if os.path.exists(path):
                try:
                    total += os.path.getsize(path)
                except OSError:
                    pass
        return total

    def get_database_size_mb(self) -> float:
        """Get database size formatted in megabytes."""
        return round(self.get_database_size_bytes() / (1024 * 1024), 2)

    def cleanup_orphaned_features(self) -> int:
        """Delete orphaned feature/delta rows left behind before foreign_keys=ON."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                DELETE FROM features_snapshot
                WHERE NOT EXISTS (
                    SELECT 1 FROM restore_points rp
                    WHERE rp.id = features_snapshot.snapshot_id
                )
            """)
            deleted = cursor.rowcount
            cursor.execute("""
                DELETE FROM features_delta
                WHERE NOT EXISTS (
                    SELECT 1 FROM restore_points rp
                    WHERE rp.id = features_delta.snapshot_id
                )
            """)
            deleted += cursor.rowcount
            if deleted > 0:
                conn.commit()
                try:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                except sqlite3.Error:
                    pass
            return deleted

    def purge_old_snapshots(self, max_days: int = 14) -> int:
        """Delete unpinned snapshots older than max_days."""
        if max_days <= 0:
            return 0
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=max_days)).isoformat()
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id FROM restore_points WHERE timestamp < ? AND is_pinned = 0",
                (cutoff,),
            ).fetchall()
            deleted = self._delete_restore_points(conn, [r["id"] for r in rows])
            # Sessions table otherwise grows by one row per project open, forever
            conn.execute("""
                DELETE FROM sessions
                WHERE last_heartbeat < ?
                  AND NOT EXISTS (SELECT 1 FROM restore_points rp
                                  WHERE rp.session_id = sessions.session_id)
            """, (cutoff,))
            conn.commit()
            return deleted

    def enforce_max_database_size(self, max_size_mb: float = 100.0) -> bool:
        """
        Enforce max database file size. If exceeded, delete oldest unpinned snapshots until under limit.
        """
        max_bytes = max_size_mb * 1024 * 1024

        with self._get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("PRAGMA page_size;")
            page_size = cursor.fetchone()[0]

            def get_estimated_size():
                cursor.execute("PRAGMA page_count;")
                page_count = cursor.fetchone()[0]
                cursor.execute("PRAGMA freelist_count;")
                freelist_count = cursor.fetchone()[0]
                return (page_count - freelist_count) * page_size

            # If even the estimated vacuumed size is within budget, do nothing
            if get_estimated_size() <= max_bytes:
                return False

            # Delete oldest unpinned snapshots in chunks until estimated size is under limit
            deleted_any = False
            while get_estimated_size() > max_bytes:
                rows = cursor.execute("""
                    SELECT id FROM restore_points WHERE is_pinned = 0 ORDER BY id ASC LIMIT 5
                """).fetchall()
                if not rows:
                    break
                if self._delete_restore_points(conn, [r["id"] for r in rows]) == 0:
                    break
                conn.commit()
                deleted_any = True

        if deleted_any:
            # Freed pages are reused automatically by SQLite; avoid full VACUUM here
            # because VACUUM takes an exclusive lock that can block GUI readers.
            try:
                with self._get_connection() as conn:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            except sqlite3.Error:
                pass
            return True
        return False

    def clear_entire_database(self):
        """Wipe all tables, reset SQLite database completely, and vacuum."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM features_delta;")
            conn.execute("DELETE FROM features_snapshot;")
            conn.execute("DELETE FROM restore_points;")
            conn.execute("DELETE FROM layers;")
            conn.execute("DELETE FROM sessions;")
            conn.execute("DELETE FROM projects;")
            conn.commit()
        self.vacuum()

    def vacuum(self):
        """Reclaim space in SQLite database."""
        try:
            conn = self._get_connection()
            # VACUUM cannot run inside a transaction
            conn.commit()
            conn.execute("VACUUM;")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error:
            pass


