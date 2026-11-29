"""Tests for GUI workflow improvements: folder drops, new-slot dialog, history, double-click and labels."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from obol.core.hub import ObolHub
from obol.core.storage import read_component_history
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.dialogs import NewSlotDialog
from obol.gui.drop_widgets import expand_dropped_paths


class TestGuiWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        self.proj_root = self.ws.init_project("wf_proj", self.root / "client" / "wf_proj", project_template="single_track")
        self.hub.set_last_active_project("wf_proj")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_expand_dropped_paths_walks_folders_and_skips_clutter(self) -> None:
        drop = self.root / "drop"
        (drop / "sub").mkdir(parents=True)
        (drop / "b.wav").write_bytes(b"1")
        (drop / "sub" / "a.wav").write_bytes(b"2")
        (drop / "Thumbs.db").write_bytes(b"x")
        (drop / ".hidden").mkdir()
        (drop / ".hidden" / "c.wav").write_bytes(b"3")
        loose = self.root / "loose.mid"
        loose.write_bytes(b"4")
        files = expand_dropped_paths([loose, drop, loose])
        self.assertEqual([f.name for f in files], ["loose.mid", "b.wav", "a.wav"])

    def test_new_slot_dialog_previews_and_blocks_duplicates(self) -> None:
        dlg = NewSlotDialog(None, title="t", prompt="p", root_label="repo", existing=["audio/lead_vocal"])
        self.assertFalse(dlg.create_btn.isEnabled())
        dlg.name_edit.setText("Audio/Lead Vocal")
        self.assertEqual(dlg.normalized_name(), "audio/lead_vocal")
        self.assertIn("already exists", dlg.preview_label.text())
        self.assertFalse(dlg.create_btn.isEnabled())
        dlg.name_edit.setText("audio/bass")
        self.assertIn("repo/audio/bass/", dlg.preview_label.text())
        self.assertTrue(dlg.create_btn.isEnabled())
        dlg.close()

    def test_history_lists_recent_events_newest_first(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        comp = win.active_component_path
        self.assertTrue(comp)
        self.ws.version_up_working(self.proj_root, comp, comment="second pass")
        events = read_component_history(self.proj_root, comp)
        self.assertTrue(events)
        self.assertEqual(events[0].event, "WORKING_VERSIONED")
        win.history_toggle_btn.setChecked(True)
        win._refresh_component_triad()
        first = win.history_list.item(0).text()
        self.assertIn("Working v", first)
        self.assertIn("second pass", first)
        win.close()

    def test_version_up_label_names_source_when_not_latest(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        comp = win.active_component_path
        self.ws.version_up_working(self.proj_root, comp)
        win._refresh_component_triad()
        if win.active_snapshot and win.active_snapshot.software == "resolve":
            self.skipTest("Resolve components use 'Snapshot .drp'")
        versions = [w.version for w in win.active_snapshot.working_versions]  # type: ignore[union-attr]
        self.assertGreaterEqual(len(versions), 2)
        for i in range(win.working_list.topLevelItemCount()):
            it = win.working_list.topLevelItem(i)
            if int(it.data(0, 256)) == min(versions):
                win.working_list.setCurrentItem(it)
        self.assertEqual(win.working_vup_btn.text(), f"Version Up from v{min(versions):03d}")
        for i in range(win.working_list.topLevelItemCount()):
            it = win.working_list.topLevelItem(i)
            if int(it.data(0, 256)) == max(versions):
                win.working_list.setCurrentItem(it)
        self.assertEqual(win.working_vup_btn.text(), "Version Up")
        win.close()

    def test_repo_asset_double_click_opens_latest_version(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        comp = win.active_component_path
        src = self.root / "kick.wav"
        src.write_bytes(b"v1")
        self.ws.ingest_repo_asset(project_root=self.proj_root, component_path=comp, source_file=src, asset_path="drums/kick")
        src.write_bytes(b"v2")
        self.ws.ingest_repo_asset(project_root=self.proj_root, component_path=comp, source_file=src, asset_path="drums/kick")
        win._refresh_component_triad()
        win.triad_tabs.setCurrentIndex(1)
        asset_item = None
        for it in win.repo_asset_tree.findItems("kick", __import__("PySide6.QtCore", fromlist=["Qt"]).Qt.MatchFlag.MatchRecursive):
            asset_item = it
        self.assertIsNotNone(asset_item)
        with mock.patch.object(win, "_launch_arbitrary_file") as launch:
            win._on_repo_asset_double_clicked(asset_item, 0)
        launch.assert_called_once()
        self.assertIn("v002", str(launch.call_args.args[0]))
        win.close()

    def test_folder_drop_on_published_expands_to_files(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        folder = self.root / "renders"
        folder.mkdir()
        (folder / "mix.wav").write_bytes(b"m")
        (folder / "stem.wav").write_bytes(b"s")
        with mock.patch.object(win, "_publish_flow") as flow:
            win._handle_published_deliverable_drop([folder], None)
        flow.assert_called_once()
        self.assertEqual(sorted(p.name for p in flow.call_args.args[0]), ["mix.wav", "stem.wav"])
        win.close()

    def test_switching_component_clears_tab_filters(self) -> None:
        self.ws.create_component(project_root=self.proj_root, component_path="extra", task_template="reaper_daw")
        win = ObolMainWindow(hub=self.hub)
        win.working_filter_edit.setText("zzz")
        current = win.active_component_path
        target = None
        it = win.component_tree.topLevelItem(0)
        stack = [win.component_tree.topLevelItem(i) for i in range(win.component_tree.topLevelItemCount())]
        while stack:
            it = stack.pop()
            if it.data(0, 257) == "component" and it.data(0, 256) != current:
                target = it
                break
            stack.extend(it.child(i) for i in range(it.childCount()))
        self.assertIsNotNone(target)
        win.component_tree.setCurrentItem(target)
        self.assertEqual(win.working_filter_edit.text(), "")
        win.close()


    def test_publish_version_stores_custom_fields(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        comp = win.active_component_path
        f = self.root / "mix.wav"
        f.write_bytes(b"m")
        bundle = self.ws.publish_version(
            self.proj_root, comp, source_files=[f], deliverable_name="main", custom={"client": "ACME", " ": "x"}
        )
        self.assertEqual(bundle.custom, {"client": "ACME"})
        win.close()

    def test_settings_dialogs_refresh_only_when_something_changed(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        with mock.patch("obol.gui.app.SoftwareSettingsDialog"), mock.patch.object(win, "refresh_all") as refresh:
            win.open_software_settings_dialog()
        refresh.assert_not_called()

        def _change(*_a, **_k):  # type: ignore[no-untyped-def]
            self.hub.config.author_name = "Someone Else"
            return 0

        with mock.patch("obol.gui.app.SoftwareSettingsDialog") as dlg_cls, mock.patch.object(win, "refresh_all") as refresh:
            dlg_cls.return_value.exec.side_effect = _change
            win.open_software_settings_dialog()
        refresh.assert_called_once()
        win.close()

    def test_fast_drop_drag_hint(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        self.hub.config.fast_drop = True
        win._on_external_drag_entered(2, "repo/")
        self.assertIn("Fast Drop ON", win.status_feedback_label.text())
        self.hub.config.fast_drop = False
        win._on_external_drag_entered(1, "repo/")
        self.assertIn("review names", win.status_feedback_label.text())
        win.close()


if __name__ == "__main__":
    unittest.main()
