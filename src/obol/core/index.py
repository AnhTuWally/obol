"""Disposable local-only SQLite query cache (index.db) rebuilt from component snapshots."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from obol.core.models import ComponentSnapshot
from obol.core.storage import discover_project_components, load_component_snapshot

INDEX_SCHEMA_VERSION = 2


class ProjectIndex:
    """Manages <project_root>/.obol/index.db as a fast, disposable read cache."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.db_path = project_root / ".obol" / "index.db"

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        ver_row = conn.execute("PRAGMA user_version;").fetchone()
        user_ver = int(ver_row[0]) if ver_row else 0
        if user_ver < INDEX_SCHEMA_VERSION:
            conn.executescript(
                """
                DROP TABLE IF EXISTS components;
                DROP TABLE IF EXISTS versions;
                DROP TABLE IF EXISTS repo_assets;
                """
            )
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS components (
                component_path TEXT PRIMARY KEY,
                task_template TEXT,
                software TEXT,
                latest_working_ver INTEGER,
                latest_published_ver INTEGER,
                repo_asset_count INTEGER,
                latest_working_at TEXT,
                latest_published_at TEXT,
                latest_published_source_working INTEGER
            );
            CREATE TABLE IF NOT EXISTS versions (
                component_path TEXT,
                triad_type TEXT,
                asset_path TEXT,
                version INTEGER,
                folder_rel TEXT,
                primary_file TEXT,
                created_at TEXT,
                comment TEXT,
                source_working_version INTEGER,
                tags_json TEXT,
                custom_json TEXT,
                PRIMARY KEY (component_path, triad_type, asset_path, version)
            );
            CREATE TABLE IF NOT EXISTS repo_assets (
                component_path TEXT,
                asset_path TEXT,
                name TEXT,
                category TEXT,
                author TEXT,
                source TEXT,
                url TEXT,
                license TEXT,
                tags_json TEXT,
                custom_json TEXT,
                latest_version INTEGER,
                used_by_json TEXT,
                PRIMARY KEY (component_path, asset_path)
            );
            PRAGMA user_version = {INDEX_SCHEMA_VERSION};
            """
        )

    def ensure_ready(self) -> None:
        """Ensures index.db exists and matches INDEX_SCHEMA_VERSION, rebuilding automatically if stale or corrupt."""
        if not self.db_path.exists():
            self.rebuild_all()
            return
        needs_rebuild = False
        try:
            with contextlib.closing(self._connect()) as conn:
                ver_row = conn.execute("PRAGMA user_version;").fetchone()
                user_ver = int(ver_row[0]) if ver_row else 0
                if user_ver < INDEX_SCHEMA_VERSION:
                    needs_rebuild = True
        except sqlite3.DatabaseError:
            needs_rebuild = True
        if needs_rebuild:
            self.rebuild_all()

    def index_component(self, snapshot: ComponentSnapshot) -> None:
        if self.db_path.exists():
            self.ensure_ready()
        try:
            with contextlib.closing(self._connect()) as conn:
                with conn:
                    self._init_schema(conn)
                    self._write_component(conn, snapshot)
        except sqlite3.DatabaseError:
            self.rebuild_all()

    def _write_component(self, conn: sqlite3.Connection, snapshot: ComponentSnapshot) -> None:
        cpath = snapshot.component_path
        conn.execute("DELETE FROM components WHERE component_path = ?", (cpath,))
        conn.execute("DELETE FROM versions WHERE component_path = ?", (cpath,))
        conn.execute("DELETE FROM repo_assets WHERE component_path = ?", (cpath,))

        latest_w = snapshot.working_versions[-1].version if snapshot.working_versions else 0
        latest_w_at = snapshot.working_versions[-1].created_at if snapshot.working_versions else ""

        all_pub_bundles = list(snapshot.published_versions)
        for deliv in snapshot.published_deliverables.values():
            all_pub_bundles.extend(deliv.versions)
        latest_p = max((pv.version for pv in all_pub_bundles), default=0)
        latest_pub_at = ""
        latest_pub_src_w = 0
        if all_pub_bundles:
            most_recent_pub = max(all_pub_bundles, key=lambda pv: (pv.created_at or "", pv.version))
            latest_pub_at = most_recent_pub.created_at or ""
            latest_pub_src_w = int(most_recent_pub.source_working_version or 0)

        conn.execute(
            """
            INSERT INTO components (
                component_path, task_template, software, latest_working_ver, latest_published_ver,
                repo_asset_count, latest_working_at, latest_published_at, latest_published_source_working
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cpath,
                snapshot.task_template,
                snapshot.software,
                latest_w,
                latest_p,
                len(snapshot.repo_assets),
                latest_w_at,
                latest_pub_at,
                latest_pub_src_w,
            ),
        )

        for w in snapshot.working_versions:
            conn.execute(
                """
                INSERT INTO versions (
                    component_path, triad_type, asset_path, version, folder_rel, primary_file,
                    created_at, comment, source_working_version, tags_json, custom_json
                ) VALUES (?, 'working', '', ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    cpath,
                    w.version,
                    w.folder_rel,
                    w.primary_file,
                    w.created_at,
                    w.comment,
                    json.dumps(w.tags),
                    json.dumps(w.custom),
                ),
            )

        for p in snapshot.published_versions:
            conn.execute(
                """
                INSERT INTO versions (
                    component_path, triad_type, asset_path, version, folder_rel, primary_file,
                    created_at, comment, source_working_version, tags_json, custom_json
                ) VALUES (?, 'published', '', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cpath,
                    p.version,
                    p.folder_rel,
                    p.primary_file,
                    p.created_at,
                    p.comment,
                    p.source_working_version,
                    json.dumps(p.tags),
                    json.dumps(p.custom),
                ),
            )

        for dpath, deliv in snapshot.published_deliverables.items():
            for pv in deliv.versions:
                conn.execute(
                    """
                    INSERT INTO versions (
                        component_path, triad_type, asset_path, version, folder_rel, primary_file,
                        created_at, comment, source_working_version, tags_json, custom_json
                    ) VALUES (?, 'published', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cpath,
                        dpath,
                        pv.version,
                        pv.folder_rel,
                        pv.primary_file,
                        pv.created_at,
                        pv.comment,
                        pv.source_working_version,
                        json.dumps(pv.tags),
                        json.dumps(pv.custom),
                    ),
                )

        for apath, asset in snapshot.repo_assets.items():
            conn.execute(
                """
                INSERT INTO repo_assets (
                    component_path, asset_path, name, category, author, source, url, license, tags_json, custom_json, latest_version, used_by_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cpath,
                    apath,
                    asset.name,
                    asset.category,
                    asset.author,
                    asset.source,
                    asset.url,
                    asset.license,
                    json.dumps(asset.tags),
                    json.dumps(asset.custom),
                    asset.latest_version,
                    json.dumps(asset.used_by_working_versions),
                ),
            )
            for rv in asset.versions:
                conn.execute(
                    """
                    INSERT INTO versions (
                        component_path, triad_type, asset_path, version, folder_rel, primary_file,
                        created_at, comment, source_working_version, tags_json, custom_json
                    ) VALUES (?, 'repo', ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        cpath,
                        apath,
                        rv.version,
                        rv.folder_rel,
                        rv.primary_file,
                        rv.created_at,
                        rv.comment,
                        json.dumps(rv.tags),
                        json.dumps(rv.custom),
                    ),
                )

    def rebuild_all(self) -> int:
        """Deletes and reconstructs index.db from all component snapshots and disk folders."""
        if self.db_path.exists():
            try:
                self.db_path.unlink()
            except OSError:
                pass
        for suffix in ("-wal", "-shm"):
            wal = self.db_path.with_name(self.db_path.name + suffix)
            if wal.exists():
                try:
                    wal.unlink()
                except OSError:
                    pass

        components = discover_project_components(self.project_root)
        with contextlib.closing(self._connect()) as conn:
            with conn:
                self._init_schema(conn)
                for comp in components:
                    snap = load_component_snapshot(self.project_root, comp)
                    self._write_component(conn, snap)
        return len(components)

    def _query_rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.ensure_ready()
        try:
            with contextlib.closing(self._connect()) as conn:
                rows = conn.execute(sql, params).fetchall()
                return [dict(r) for r in rows]
        except sqlite3.DatabaseError:
            self.rebuild_all()
            with contextlib.closing(self._connect()) as conn:
                rows = conn.execute(sql, params).fetchall()
                return [dict(r) for r in rows]

    def list_components(self) -> list[dict[str, Any]]:
        """Returns all indexed component rows ordered by component_path."""
        return self._query_rows("SELECT * FROM components ORDER BY component_path")

    def list_versions(self, triad_type: str = "") -> list[dict[str, Any]]:
        """Returns indexed version rows, optionally filtered by triad_type ('working', 'repo', 'published')."""
        if triad_type:
            return self._query_rows(
                "SELECT * FROM versions WHERE triad_type = ? ORDER BY component_path, asset_path, version",
                (triad_type,),
            )
        return self._query_rows("SELECT * FROM versions ORDER BY component_path, triad_type, asset_path, version")

    def list_repo_assets(self) -> list[dict[str, Any]]:
        """Returns all indexed repo asset rows ordered by component_path, asset_path."""
        return self._query_rows("SELECT * FROM repo_assets ORDER BY component_path, asset_path")

    def search_repo_assets(self, query: str = "", author: str = "", license_filter: str = "") -> list[dict[str, Any]]:
        """Queries the SQLite index for repo assets across all components, healing if DB is missing."""
        sql = "SELECT * FROM repo_assets WHERE 1=1"
        params: list[Any] = []
        if query:
            sql += " AND (name LIKE ? OR asset_path LIKE ? OR tags_json LIKE ? OR source LIKE ? OR url LIKE ? OR custom_json LIKE ?)"
            q = f"%{query}%"
            params.extend([q, q, q, q, q, q])
        if author:
            sql += " AND author LIKE ?"
            params.append(f"%{author}%")
        if license_filter:
            sql += " AND license LIKE ?"
            params.append(f"%{license_filter}%")
        sql += " ORDER BY component_path, asset_path"
        return self._query_rows(sql, tuple(params))
