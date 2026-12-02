"""Tests for Feature #5: ProjectIndex v2 migration, Cross-Project Search, Asset Crate, and Ctrl+K Palette GUI."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from obol.core.hub import ObolHub
from obol.core.index import INDEX_SCHEMA_VERSION, ProjectIndex
from obol.core.models import ProjectRegistryEntry
from obol.core.search import (
    CrossProjectSearchEngine,
    SearchHit,
    SearchHitKind,
    parse_search_query,
    pull_asset_into_component,
)
from obol.core.storage import compute_file_sha256, load_component_snapshot, save_component_snapshot
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.command_palette import CommandPaletteDialog
from obol.gui.components import ShortcutsDialog


class TestSearchAndAssetCrate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.client_root = self.root / "client"
        self.hub.set_client_root(self.client_root)
        self.ws = ObolWorkspace(self.hub)

    def tearDown(self) -> None:
        self.app.processEvents()
        self.tmp.cleanup()

    def _create_sample_projects(self) -> tuple[Path, Path, Path]:
        proj_a = self.ws.init_project("alpha_album", self.client_root / "alpha_album", custom_components=[])
        self.ws.create_component(proj_a, "audio/drums", task_template="reaper_daw")
        self.ws.create_component(proj_a, "video/teaser", task_template="resolve_video")

        snare = self.root / "punchy_snare.wav"
        snare.write_bytes(b"RIFFSNARE123456")
        self.ws.ingest_repo_asset(
            proj_a,
            "audio/drums",
            snare,
            asset_path="audio/punchy_snare",
            author="Jane Doe",
            source_info="Freesound #991",
            url="https://freesound.org/s/991/",
            license_info="CC-BY-4.0",
            tags=["drums", "snare", "foley"],
            comment="Crisp top snare",
            custom={"bpm": "124", "thumbnail": "repo/audio/punchy_snare/v001/thumb.png"},
        )

        # Publish audio/drums v001 from working v001, then version up working to v002 (so it becomes unpublished)
        mix_out = self.root / "drums_master.wav"
        mix_out.write_bytes(b"WAVMASTER999")
        self.ws.publish_version(
            proj_a,
            "audio/drums",
            source_files=[mix_out],
            deliverable_name="stems",
            source_working_version=1,
            comment="Initial stem bounce",
            tags=["master"],
        )
        self.ws.version_up_working(proj_a, "audio/drums", comment="Tweaked room mic")

        proj_b = self.ws.init_project("beta_film", self.client_root / "beta_film", custom_components=[])
        self.ws.create_component(proj_b, "sound/sfx", task_template="reaper_daw", seed_initial_working=False)

        proj_arch = self.ws.init_project("legacy_ep", self.client_root / "legacy_ep", custom_components=[])
        self.ws.create_component(proj_arch, "mix", task_template="reaper_daw")
        kick = self.root / "old_kick.wav"
        kick.write_bytes(b"OLDKICK")
        self.ws.ingest_repo_asset(
            proj_arch,
            "mix",
            kick,
            asset_path="audio/old_kick",
            author="Arch Author",
            license_info="CC0-1.0",
            tags=["kick"],
        )
        self.hub.archive_project("legacy_ep")

        # Remote-only / un-checked-out project entry should be skipped cleanly without failing
        self.hub._projects["remote_only"] = ProjectRegistryEntry(
            name="remote_only",
            code="rem",
            local_path=str(self.client_root / "missing_local_proj"),
        )
        self.hub.save_projects()

        return proj_a, proj_b, proj_arch

    def test_index_v2_schema_migration_and_queries(self) -> None:
        proj_a, _proj_b, _proj_arch = self._create_sample_projects()
        idx = ProjectIndex(proj_a)
        # Simulate a legacy v1 index.db with user_version = 0 and missing v2 columns
        if idx.db_path.exists():
            idx.db_path.unlink()
        with contextlib.closing(sqlite3.connect(str(idx.db_path))) as conn:
            conn.executescript(
                """
                CREATE TABLE components (
                    component_path TEXT PRIMARY KEY,
                    task_template TEXT,
                    software TEXT,
                    latest_working_ver INTEGER,
                    latest_published_ver INTEGER,
                    repo_asset_count INTEGER
                );
                CREATE TABLE versions (
                    component_path TEXT,
                    triad_type TEXT,
                    asset_path TEXT,
                    version INTEGER,
                    folder_rel TEXT,
                    primary_file TEXT,
                    created_at TEXT,
                    comment TEXT,
                    source_working_version INTEGER,
                    PRIMARY KEY (component_path, triad_type, asset_path, version)
                );
                CREATE TABLE repo_assets (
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
                PRAGMA user_version = 0;
                """
            )

        idx.ensure_ready()
        with contextlib.closing(idx._connect()) as conn:
            uv = conn.execute("PRAGMA user_version;").fetchone()[0]
            self.assertEqual(uv, INDEX_SCHEMA_VERSION)

        comps = {c["component_path"]: c for c in idx.list_components()}
        self.assertIn("audio/drums", comps)
        self.assertEqual(comps["audio/drums"]["latest_working_ver"], 2)
        self.assertEqual(comps["audio/drums"]["latest_published_source_working"], 1)
        self.assertTrue(comps["audio/drums"]["latest_working_at"])
        self.assertTrue(comps["audio/drums"]["latest_published_at"])

        pub_vers = idx.list_versions("published")
        self.assertEqual(len(pub_vers), 1)
        self.assertIn("master", pub_vers[0]["tags_json"])

    def test_parse_search_query_tokens(self) -> None:
        p1 = parse_search_query(">  publish deliv")
        self.assertTrue(p1.actions_only)
        self.assertEqual(p1.terms, ["publish", "deliv"])

        p2 = parse_search_query(
            "project:alpha kind:repo #snare tag:foley lic:CC-BY author:Jane sw:reaper days:7 is:unpublished is:recent is:attributed is:missing_license snare"
        )
        self.assertFalse(p2.actions_only)
        self.assertEqual(p2.project_filters, ["alpha"])
        self.assertEqual(p2.kind_filters, [SearchHitKind.REPO_ASSET])
        self.assertEqual(p2.tag_filters, ["snare", "foley"])
        self.assertEqual(p2.license_filters, ["cc-by"])
        self.assertEqual(p2.author_filters, ["jane"])
        self.assertEqual(p2.software_filters, ["reaper"])
        self.assertEqual(p2.days_filter, 7)
        self.assertEqual(p2.flags, {"unpublished", "recent", "attributed", "missing_license"})
        self.assertEqual(p2.terms, ["snare"])

    def test_cross_project_search_presets_archived_and_ranking(self) -> None:
        proj_a, proj_b, _proj_arch = self._create_sample_projects()
        # Make video/teaser working v001 older than 10 days so preset='recent' distinguishes dates
        drp = self.root / "teaser.drp"
        drp.write_bytes(b"DRP")
        self.ws.ingest_working_files(proj_a, "video/teaser", [drp], comment="Old cut")
        snap_v = load_component_snapshot(proj_a, "video/teaser")
        old_ts = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
        snap_v.working_versions[0].created_at = old_ts
        save_component_snapshot(proj_a, snap_v)
        ProjectIndex(proj_a).rebuild_all()

        engine = CrossProjectSearchEngine(self.hub)
        actions = [
            SearchHit(
                kind=SearchHitKind.ACTION,
                title="Publish Deliverable",
                subtitle="Shortcut (Ctrl+P)",
                badge="Action",
                action_id="pub",
                shortcut="Ctrl+P",
            )
        ]

        # Archived excluded by default, remote_only skipped safely
        hits = engine.collect_hits(active_project="beta_film", include_archived=False)
        self.assertFalse(any(h.project_name == "legacy_ep" for h in hits))
        self.assertFalse(any(h.project_name == "remote_only" for h in hits))

        # Archived included when requested
        hits_arch = engine.collect_hits(active_project="beta_film", include_archived=True)
        self.assertTrue(any(h.project_name == "legacy_ep" and h.kind == SearchHitKind.REPO_ASSET for h in hits_arch))

        # Presets
        unpub = engine.filter_and_rank(hits, "", preset="unpublished")
        unpub_comps = {h.component_path for h in unpub}
        self.assertIn("audio/drums", unpub_comps)
        self.assertIn("video/teaser", unpub_comps)
        self.assertNotIn("sound/sfx", unpub_comps)  # only seeded? Wait: sound/sfx has v001 seeded & no publish

        lic = engine.filter_and_rank(hits, "", preset="licensed")
        self.assertEqual([h.asset_path for h in lic], ["audio/punchy_snare"])

        recent_res = engine.filter_and_rank(hits, "", preset="recent")
        self.assertTrue(any(h.component_path == "audio/drums" for h in recent_res))
        self.assertFalse(
            any(h.component_path == "video/teaser" and h.kind == SearchHitKind.WORKING for h in recent_res)
        )

        # '>' actions mode
        act_hits = engine.filter_and_rank(hits, "> pub", preset="all", actions=actions)
        self.assertEqual(len(act_hits), 1)
        self.assertEqual(act_hits[0].kind, SearchHitKind.ACTION)

        # Exact/active project ranking boost
        self.ws.create_component(proj_b, "exact_hit", task_template="generic_media")
        hits2 = engine.collect_hits(active_project="beta_film")
        ranked = engine.filter_and_rank(hits2, "punchy_snare", active_project="beta_film")
        self.assertEqual(ranked[0].kind, SearchHitKind.REPO_ASSET)
        self.assertEqual(ranked[0].asset_path, "audio/punchy_snare")

    def test_pull_asset_into_component_preserves_provenance_and_credits(self) -> None:
        proj_a, proj_b, _proj_arch = self._create_sample_projects()

        # Pull repo asset from alpha_album -> beta_film/sound/sfx
        res_repo = pull_asset_into_component(
            self.ws,
            source_project_name="alpha_album",
            source_project_root=proj_a,
            source_component_path="audio/drums",
            source_triad_type="repo",
            source_asset_path="audio/punchy_snare",
            source_version=1,
            target_project_root=proj_b,
            target_component_path="sound/sfx",
        )
        self.assertEqual(res_repo.asset.author, "Jane Doe")
        self.assertEqual(res_repo.asset.license, "CC-BY-4.0")
        self.assertEqual(res_repo.asset.url, "https://freesound.org/s/991/")
        self.assertEqual(res_repo.asset.source, "Freesound #991")
        self.assertEqual(res_repo.asset.tags, ["drums", "snare", "foley"])
        self.assertNotIn("thumbnail", res_repo.asset.custom)
        self.assertEqual(res_repo.asset.custom.get("bpm"), "124")
        self.assertEqual(res_repo.asset.custom.get("crate_source_project"), "alpha_album")
        self.assertEqual(res_repo.asset.custom.get("crate_source_version"), 1)

        copied_abs = proj_b / "sound/sfx" / res_repo.bundle.primary_file
        self.assertTrue(copied_abs.is_file())
        self.assertEqual(compute_file_sha256(copied_abs), compute_file_sha256(self.root / "punchy_snare.wav"))

        credits = self.ws.generate_credits_report(proj_b)
        self.assertEqual(len(credits), 1)
        self.assertEqual(credits[0]["author"], "Jane Doe")
        self.assertEqual(credits[0]["license"], "CC-BY-4.0")

        # Pull published deliverable from alpha_album -> beta_film/sound/sfx
        res_pub = pull_asset_into_component(
            self.ws,
            source_project_name="alpha_album",
            source_project_root=proj_a,
            source_component_path="audio/drums",
            source_triad_type="published",
            source_asset_path="stems",
            source_version=1,
            target_project_root=proj_b,
            target_component_path="sound/sfx",
        )
        pub_copied = proj_b / "sound/sfx" / res_pub.bundle.primary_file
        self.assertTrue(pub_copied.is_file())
        self.assertEqual(compute_file_sha256(pub_copied), compute_file_sha256(self.root / "drums_master.wav"))

        # Missing source file raises FileNotFoundError
        (proj_a / "audio/drums" / "repo/audio/punchy_snare/v001/punchy_snare_v001.wav").unlink()
        with self.assertRaises(FileNotFoundError):
            pull_asset_into_component(
                self.ws,
                source_project_name="alpha_album",
                source_project_root=proj_a,
                source_component_path="audio/drums",
                source_triad_type="repo",
                source_asset_path="audio/punchy_snare",
                source_version=1,
                target_project_root=proj_b,
                target_component_path="sound/sfx",
            )

    def test_command_palette_gui_navigation_and_crate_pull(self) -> None:
        proj_a, proj_b, _proj_arch = self._create_sample_projects()
        self.hub.set_last_active_project("beta_film")

        win = ObolMainWindow(hub=self.hub, initial_project="beta_film", initial_component="sound/sfx")
        try:
            # Shortcuts registered & visible in ShortcutsDialog
            sc_keys = {k for k, _d, _cb in win._shortcut_table()}
            self.assertIn("Ctrl+K", sc_keys)
            self.assertIn("Ctrl+Shift+K", sc_keys)
            self.assertIn("Ctrl+K", {k for k, _d in ShortcutsDialog.SHORTCUTS})

            # Open Asset Crate directly from MainWindow
            win.open_asset_crate()
            dlg: CommandPaletteDialog = win._command_palette_dlg
            self.assertIsNotNone(dlg)
            self.assertTrue(dlg.isVisible())
            self.assertEqual(dlg.scope_combo.currentData(), "other")
            self.assertEqual(dlg._active_preset, "repo")

            # Filter for punchy_snare and verify crate box appears
            dlg.search_edit.setText("punchy_snare")
            self.app.processEvents()
            self.assertGreaterEqual(dlg.results_tree.topLevelItemCount(), 1)
            hit = dlg._selected_hit()
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.asset_path, "audio/punchy_snare")
            self.assertFalse(dlg.crate_box.isHidden())
            self.assertTrue(dlg.pull_btn.isEnabled())

            # Click Pull to Repo: copies without closing dialog and refreshes MainWindow Repo tab
            dlg.pull_btn.click()
            self.app.processEvents()
            self.assertTrue(dlg.isVisible())
            self.assertEqual(dlg.banner.objectName(), "FeedbackSuccess")
            self.assertIn("audio/punchy_snare", dlg.banner.text())

            snap_b = load_component_snapshot(proj_b, "sound/sfx")
            self.assertIn("audio/punchy_snare", snap_b.repo_assets)
            self.assertEqual(snap_b.repo_assets["audio/punchy_snare"].license, "CC-BY-4.0")

            # Test '>' action mode and keyboard Down/Up navigation
            dlg.search_edit.setText(">")
            self.app.processEvents()
            self.assertGreaterEqual(dlg.results_tree.topLevelItemCount(), 2)
            first_item = dlg.results_tree.currentItem()
            down_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(dlg.search_edit, down_ev)
            self.app.processEvents()
            self.assertIsNot(dlg.results_tree.currentItem(), first_item)

            dlg.search_edit.setText("> credits")
            self.app.processEvents()
            self.assertGreaterEqual(dlg.results_tree.topLevelItemCount(), 1)
            act_hit = dlg._selected_hit()
            self.assertIsNotNone(act_hit)
            assert act_hit is not None
            self.assertEqual(act_hit.kind, SearchHitKind.ACTION)

            # Test Enter jumping across projects to alpha_album -> audio/drums -> repo -> punchy_snare
            dlg.scope_combo.setCurrentIndex(0)  # All Projects
            dlg._set_preset("repo")
            dlg.search_edit.setText("punchy_snare project:alpha_album")
            self.app.processEvents()
            enter_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(dlg.search_edit, enter_ev)
            self.app.processEvents()

            self.assertFalse(dlg.isVisible())
            self.assertEqual(win.active_project_name, "alpha_album")
            self.assertEqual(win.active_component_path, "audio/drums")
            self.assertEqual(win.triad_tabs.currentIndex(), 1)
            self.assertEqual(win.selected_repo_asset_path, "audio/punchy_snare")

            # Also verify cross-project navigation to Published deliverable
            pub_hit = SearchHit(
                kind=SearchHitKind.PUBLISHED,
                title="drums / stems",
                subtitle="",
                badge="Pub v001",
                project_name="alpha_album",
                project_root=proj_a,
                component_path="audio/drums",
                triad_type="published",
                asset_path="stems",
                version=1,
            )
            self.assertTrue(win.navigate_to_search_hit(pub_hit))
            self.assertEqual(win.triad_tabs.currentIndex(), 2)
            self.assertEqual(win.selected_deliverable_path, "stems")
        finally:
            win.close()
            win.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
