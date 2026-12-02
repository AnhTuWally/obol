"""Tests for Feature #6: Project Health, Activity Timeline & Storage Analyzer."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from obol.core.analytics import build_project_overview, describe_ledger_event, infer_event_target
from obol.core.hub import ObolHub
from obol.core.storage import load_component_snapshot, save_component_snapshot
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.components import ShortcutsDialog


class TestProjectOverview(unittest.TestCase):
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

    def _build_rich_project(self) -> Path:
        proj = self.ws.init_project("overview_proj", self.client_root / "overview_proj", custom_components=[])

        # 1. audio/drums: ready (published v001 from working v001), plus 1 repo asset with CC-BY, 1 missing license
        self.ws.create_component(proj, "audio/drums", task_template="reaper_daw")
        snare = self.root / "snare.wav"
        snare.write_bytes(b"S" * 4096)
        self.ws.ingest_repo_asset(
            proj,
            "audio/drums",
            snare,
            asset_path="audio/snare",
            author="Jane",
            license_info="CC-BY-4.0",
        )
        kick = self.root / "kick.wav"
        kick.write_bytes(b"K" * 1024)
        self.ws.ingest_repo_asset(
            proj,
            "audio/drums",
            kick,
            asset_path="audio/kick",
            license_info="Unspecified",
        )
        pub_wav = self.root / "drums_mix.wav"
        pub_wav.write_bytes(b"M" * 8192)
        self.ws.publish_version(
            proj,
            "audio/drums",
            source_files=[pub_wav],
            deliverable_name="main",
            source_working_version=1,
            comment="Final drum bus",
        )

        # 2. audio/vocals: unpublished_work (published from v001, then versioned up to v002)
        self.ws.create_component(proj, "audio/vocals", task_template="reaper_daw")
        vox_pub = self.root / "vox_v1.wav"
        vox_pub.write_bytes(b"V" * 2048)
        self.ws.publish_version(
            proj,
            "audio/vocals",
            source_files=[vox_pub],
            deliverable_name="main",
            source_working_version=1,
        )
        self.ws.version_up_working(proj, "audio/vocals", comment="New comp take")

        # 3. video/edit: no_publish (has working v001, no publish) + missing local file
        self.ws.create_component(proj, "video/edit", task_template="resolve_video", seed_initial_working=False)
        drp = self.root / "edit.drp"
        drp.write_bytes(b"D" * 1500)
        self.ws.ingest_working_files(proj, "video/edit", [drp], comment="First cut")
        snap_edit = load_component_snapshot(proj, "video/edit")
        (proj / "video/edit" / snap_edit.working_versions[0].primary_file).unlink()

        # 4. art/cover: empty
        self.ws.create_component(proj, "art/cover", task_template="krita_art", seed_initial_working=False)

        # Shared/other file outside components
        (proj / "notes.txt").write_bytes(b"N" * 500)
        return proj

    def test_build_project_overview_health_activity_and_storage(self) -> None:
        proj = self._build_rich_project()
        report = build_project_overview(proj, project_name="overview_proj")

        self.assertEqual(report.component_count, 4)
        self.assertEqual(report.ready_component_count, 1)
        self.assertEqual(report.unpublished_component_count, 2)  # audio/vocals + video/edit
        self.assertEqual(report.missing_license_count, 1)  # audio/kick
        self.assertEqual(report.missing_local_files_count, 1)  # deleted edit.drp

        by_comp = {r.component_path: r for r in report.health_rows}
        self.assertEqual(by_comp["audio/drums"].status, "ready")
        self.assertEqual(by_comp["audio/vocals"].status, "unpublished_work")
        self.assertEqual(by_comp["video/edit"].status, "no_publish")
        self.assertEqual(by_comp["video/edit"].missing_local_files_count, 1)
        self.assertEqual(by_comp["art/cover"].status, "empty")

        # Unpublished/no_publish sorted before empty/ready
        statuses = [r.status for r in report.health_rows]
        self.assertEqual(statuses, ["unpublished_work", "no_publish", "empty", "ready"])

        # Activity timeline newest-first
        self.assertGreater(len(report.activity), 0)
        ts_list = [e.ts for e in report.activity]
        self.assertEqual(ts_list, sorted(ts_list, reverse=True))
        self.assertTrue(report.last_active_component)

        # Storage analyzer breakdown & largest items
        self.assertGreater(report.working_bytes, 0)
        self.assertEqual(report.repo_bytes, 4096 + 1024)
        self.assertEqual(report.published_bytes, 8192 + 2048)
        self.assertGreater(report.meta_bytes, 0)
        self.assertGreaterEqual(report.other_bytes, 500)
        self.assertEqual(
            report.total_bytes,
            report.working_bytes + report.repo_bytes + report.published_bytes + report.meta_bytes + report.other_bytes,
        )
        storage_totals = [s.total_bytes for s in report.storage_rows]
        self.assertEqual(storage_totals, sorted(storage_totals, reverse=True))
        largest_sizes = [l.size_bytes for l in report.largest_items]
        self.assertEqual(largest_sizes, sorted(largest_sizes, reverse=True))
        self.assertEqual(report.largest_items[0].size_bytes, 8192)  # drums_mix.wav

        # Event target inference
        self.assertEqual(infer_event_target("REPO_INGESTED", {"asset_path": "audio/snare", "version": 1}), ("repo", "audio/snare", 1))
        self.assertEqual(infer_event_target("FILE_PUBLISHED", {"deliverable_path": "main", "version": 2}), ("published", "main", 2))
        self.assertEqual(infer_event_target("WORKING_VERSIONED", {"version": 3}), ("working", "", 3))
        self.assertIn("v002", describe_ledger_event("FILE_PUBLISHED", {"deliverable_path": "main", "version": 2}))

    def test_empty_project_overview_and_gui_flows(self) -> None:
        empty_proj = self.ws.init_project("empty_proj", self.client_root / "empty_proj", custom_components=[])
        empty_report = build_project_overview(empty_proj, project_name="empty_proj")
        self.assertEqual(empty_report.component_count, 0)
        self.assertEqual(empty_report.total_bytes, empty_report.meta_bytes + empty_report.other_bytes)

        # MainWindow lands on Project Overview for empty project (workspace_stack index 2)
        self.hub.set_last_active_project("empty_proj")
        win_empty = ObolMainWindow(hub=self.hub, initial_project="empty_proj")
        try:
            self.assertEqual(win_empty.workspace_stack.currentIndex(), 2)
            self.assertTrue(win_empty.project_overview_nav_btn.isChecked())
            self.assertEqual(win_empty.project_overview_widget.kpi_components_val.text(), "0")
            # Paint stacked bar headlessly with 0 bytes
            win_empty.project_overview_widget.storage_bar.resize(300, 14)
            win_empty.project_overview_widget.storage_bar.grab()
        finally:
            win_empty.close()
            win_empty.deleteLater()
            self.app.processEvents()

        # Rich project GUI tests
        self._build_rich_project()
        self.hub.set_last_active_project("overview_proj")
        win = ObolMainWindow(hub=self.hub, initial_project="overview_proj", initial_component="audio/drums")
        try:
            win.show()
            self.app.processEvents()
            # Ctrl+0 registered & in ShortcutsDialog
            self.assertIn("Ctrl+0", {k for k, _d, _cb in win._shortcut_table()})
            self.assertIn("Ctrl+0", {k for k, _d in ShortcutsDialog.SHORTCUTS})

            # Open Project Overview
            win.open_project_overview()
            self.app.processEvents()
            self.assertEqual(win.workspace_stack.currentIndex(), 2)
            self.assertTrue(win.project_overview_nav_btn.isChecked())
            ov = win.project_overview_widget
            self.assertEqual(ov.kpi_components_val.text(), "4")
            self.assertEqual(ov.health_tree.topLevelItemCount(), 4)
            self.assertGreater(ov.activity_tree.topLevelItemCount(), 0)
            self.assertEqual(ov.storage_comp_tree.topLevelItemCount(), 4)
            self.assertGreater(ov.largest_items_tree.topLevelItemCount(), 0)

            # Paint storage bar with non-zero segments
            ov.storage_bar.resize(320, 14)
            ov.storage_bar.grab()

            # Health filter narrows to missing_license (1 component: audio/drums)
            idx_lic = ov.health_filter_combo.findData("missing_license")
            ov.health_filter_combo.setCurrentIndex(idx_lic)
            self.app.processEvents()
            self.assertEqual(ov.health_tree.topLevelItemCount(), 1)
            self.assertEqual(ov.health_tree.topLevelItem(0).text(0), "audio/drums")

            # Double-clicking Health row even for the ALREADY-selected component switches back to Triad (index 0)
            ov.health_tree.itemDoubleClicked.emit(ov.health_tree.topLevelItem(0), 0)
            self.app.processEvents()
            self.assertEqual(win.workspace_stack.currentIndex(), 0)
            self.assertEqual(win.active_component_path, "audio/drums")
            self.assertFalse(win.project_overview_nav_btn.isChecked())

            # Open Project Overview -> Activity tab -> filter & double-click Published event
            win.open_project_overview(initial_tab=1)
            self.app.processEvents()
            self.assertEqual(win.workspace_stack.currentIndex(), 2)
            pub_scope_idx = ov.activity_scope_combo.findData("published")
            ov.activity_scope_combo.setCurrentIndex(pub_scope_idx)
            self.app.processEvents()
            self.assertGreaterEqual(ov.activity_tree.topLevelItemCount(), 1)
            ov.activity_tree.itemDoubleClicked.emit(ov.activity_tree.topLevelItem(0), 0)
            self.app.processEvents()
            self.assertEqual(win.workspace_stack.currentIndex(), 0)
            self.assertEqual(win.triad_tabs.currentIndex(), 2)

            # Clicking an already-current component in component_tree while on Overview returns to Triad
            win.open_project_overview()
            self.app.processEvents()
            self.assertEqual(win.workspace_stack.currentIndex(), 2)
            cur_comp_item = win.component_tree.currentItem()
            self.assertIsNotNone(cur_comp_item)
            win.component_tree.itemClicked.emit(cur_comp_item, 0)
            self.app.processEvents()
            self.assertEqual(win.workspace_stack.currentIndex(), 0)

            # Compact mode hides Overview button text
            win.resize(600, 640)
            self.app.processEvents()
            self.assertEqual(win.overview_btn.text(), "")
            win.resize(1000, 640)
            self.app.processEvents()
            self.assertEqual(win.overview_btn.text(), "Overview")
        finally:
            win.close()
            win.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
