"""GUI integration tests for InspectorPreviewCard, QuickLookDialog, custom thumbnails, and inline list thumbnails."""

from __future__ import annotations

import math
import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent
from PySide6.QtWidgets import QApplication

from obol.core.hub import ObolHub
from obol.core.preview import PreviewKind
from obol.core.storage import load_component_snapshot
from obol.core.sync import SyncEngine
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.media_manager_dialog import DCCMediaManagerDialog
from obol.gui.reaper_dialogs import ReaperImportDialog
from obol.gui.send_browser_dialog import DCCSendBrowserDialog
from obol.plugins.media_registry import DCCMediaRegistry, LoadedMediaItem, MediaStatus, MediaVersionChoice, DCCMediaScanResult, DCCMediaSessionInfo
from obol.plugins.reaper_bridge import ReaperBridgeClient


def _make_png(path: Path, width: int = 80, height: int = 48, color: str = "#3b82f6") -> Path:
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    img.save(str(path), "PNG")
    return path


def _make_wav(path: Path, duration_sec: float = 0.25, rate: int = 8000) -> Path:
    n_frames = int(rate * duration_sec)
    frames = bytearray()
    for i in range(n_frames):
        val = int(26000 * math.sin(2.0 * math.pi * 440.0 * i / rate))
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    return path


class TestGuiPreviewSystem(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.vault = self.root / "vault"
        self.hub.connect_vault(self.vault)

        self.ws = ObolWorkspace(self.hub)
        self.proj_root = self.root / "client" / "prev_proj"
        self.ws.init_project("prev_proj", self.proj_root, project_template="simple_media")
        self.hub.set_last_active_project("prev_proj")

        # Component with working, repo (image + wav), and published (multi-file)
        self.ws.create_component(self.proj_root, "sfx/main", task_template="reaper_daw", software_override="reaper")
        src_dir = self.root / "src_media"
        src_dir.mkdir(parents=True, exist_ok=True)
        self.png1 = _make_png(src_dir / "cover.png", 120, 80, "#22c55e")
        self.png2 = _make_png(src_dir / "custom_cover.png", 160, 90, "#ef4444")
        self.wav1 = _make_wav(src_dir / "stem.wav", 0.3, 8000)
        self.txt1 = src_dir / "notes.txt"
        self.txt1.write_text("Verse 1\nChorus\nBridge\n", encoding="utf-8")

        self.ws.ingest_repo_asset(self.proj_root, "sfx/main", self.png1, asset_path="references/cover")
        self.ws.ingest_repo_asset(self.proj_root, "sfx/main", self.wav1, asset_path="audio/stem")
        self.ws.publish_version(
            self.proj_root,
            "sfx/main",
            source_files=[self.png1, self.txt1],
            deliverable_name="main",
            comment="Release 1",
        )

    def tearDown(self) -> None:
        self.app.processEvents()
        self.tmp.cleanup()

    def test_inspector_preview_card_across_tabs_and_inline_thumbs_default_on(self) -> None:
        win = ObolMainWindow(hub=self.hub, initial_component="sfx/main")
        self.assertTrue(win.hub.config.show_inline_thumbnails)
        self.assertTrue(win.inline_thumbs_btn.isChecked())

        # Tab 0: Working (.rpp) — no custom thumb -> no inline thumbnail icon on col 1
        win.triad_tabs.setCurrentIndex(0)
        self.app.processEvents()
        self.assertFalse(win.inspector_preview_card.isHidden())
        path, meta, _pix, _title = win.inspector_preview_card.current_state()
        self.assertIsNotNone(path)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta.kind, PreviewKind.DCC)
        self.assertTrue(win.working_list.topLevelItem(0).icon(1).isNull())

        # Tab 1: Repo Assets (switch between wav and png)
        win.triad_tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.assertTrue(win.repo_version_list.topLevelItemCount() >= 1)
        # First repo asset alphabetically is audio/stem
        path_r, meta_r, pix_r, _ = win.inspector_preview_card.current_state()
        self.assertIsNotNone(path_r)
        self.assertIsNotNone(meta_r)
        assert meta_r is not None
        self.assertEqual(meta_r.kind, PreviewKind.AUDIO)
        self.assertIsNotNone(pix_r)
        # Inline row thumbnail populated on col 1
        rv_item = win.repo_version_list.topLevelItem(0)
        self.assertFalse(rv_item.icon(1).isNull())

        # Toggle inline thumbnails off and back on
        win.inline_thumbs_btn.setChecked(False)
        self.app.processEvents()
        self.assertFalse(win.hub.config.show_inline_thumbnails)
        self.assertTrue(win.repo_version_list.topLevelItem(0).icon(1).isNull())
        win.inline_thumbs_btn.setChecked(True)
        self.app.processEvents()
        self.assertTrue(win.hub.config.show_inline_thumbnails)
        self.assertFalse(win.repo_version_list.topLevelItem(0).icon(1).isNull())

        # Tab 2: Published (release has 2 files -> +1 files badge; png child has thumb, txt child has none)
        win.triad_tabs.setCurrentIndex(2)
        self.app.processEvents()
        self.assertFalse(win.inspector_preview_card.isHidden())
        self.assertIn("+1 files", win.inspector_preview_card.canvas._badge_label.text())
        pv_item = win.published_version_tree.topLevelItem(0)
        self.assertFalse(pv_item.icon(0).isNull())
        self.assertFalse(pv_item.child(0).icon(0).isNull())  # cover.png
        self.assertTrue(pv_item.child(1).icon(0).isNull())   # notes.txt has no thumbnail

        # Group selection hides preview card
        group_item = win.component_tree.topLevelItem(0)
        win.component_tree.setCurrentItem(group_item)
        self.app.processEvents()
        self.assertTrue(win.inspector_preview_card.isHidden())

        win.close()

    def test_custom_thumbnail_stored_in_obol_hidden_in_editor_and_synced(self) -> None:
        win = ObolMainWindow(hub=self.hub, initial_component="sfx/main")
        win.triad_tabs.setCurrentIndex(0)
        self.app.processEvents()

        # Set custom thumbnail via Path (e.g. drop or picker)
        win._action_set_custom_thumbnail(self.png2)
        self.app.processEvents()

        snap = load_component_snapshot(self.proj_root, "sfx/main")
        w1 = snap.working_versions[0]
        thumb_rel = str(w1.custom.get("thumbnail") or "")
        self.assertTrue(thumb_rel.startswith("thumbs/"))
        local_thumb = self.proj_root / ".obol" / "tasks" / "sfx__main" / thumb_rel
        self.assertTrue(local_thumb.is_file())

        # Hidden from user custom metadata table, preserved in full dict
        self.assertNotIn("thumbnail", win.insp_custom_meta.get_data(include_hidden=False))
        self.assertEqual(win.insp_custom_meta.get_data(include_hidden=True).get("thumbnail"), thumb_rel)

        # Preview card now has pixmap + Custom badge
        _p, meta, pix, _t = win.inspector_preview_card.current_state()
        self.assertIsNotNone(pix)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertTrue(meta.is_custom_thumb)
        self.assertIn("Custom", win.inspector_preview_card.canvas._badge_label.text())

        # Sync to Server Vault copies the custom thumbnail inside .obol/
        SyncEngine(self.hub).sync_metadata("prev_proj")
        vault_thumb = self.vault / "projects" / "prev_proj" / ".obol" / "tasks" / "sfx__main" / thumb_rel
        self.assertTrue(vault_thumb.is_file())

        # Clear custom thumbnail
        win._action_clear_custom_thumbnail()
        self.app.processEvents()
        snap_after = load_component_snapshot(self.proj_root, "sfx/main")
        self.assertNotIn("thumbnail", snap_after.working_versions[0].custom)
        self.assertFalse(local_thumb.exists())
        win.close()

    def test_quick_look_dialog_and_send_browser_integration(self) -> None:
        win = ObolMainWindow(hub=self.hub, initial_component="sfx/main")
        win.triad_tabs.setCurrentIndex(2)
        self.app.processEvents()

        # Expand and select child text file in published_version_tree
        ver_item = win.published_version_tree.topLevelItem(0)
        self.assertEqual(ver_item.childCount(), 2)
        win.published_version_tree.setCurrentItem(ver_item.child(0))
        self.app.processEvents()

        win._action_quick_look()
        self.app.processEvents()
        ql = win._quick_look_dlg
        self.assertIsNotNone(ql)
        assert ql is not None
        self.assertTrue(ql.isVisible())
        self.assertEqual(ql.stack.currentIndex(), 0)  # image page

        # Step down via Down arrow -> moves to child(1) (notes.txt -> text page)
        ql.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
        self.app.processEvents()
        self.assertEqual(ql.stack.currentIndex(), 3)  # text viewer page
        self.assertIn("Verse 1", ql.text_edit.toPlainText())

        # Space closes QuickLookDialog
        ql.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
        self.app.processEvents()
        self.assertFalse(ql.isVisible())

        # DCCSendBrowserDialog has inline thumbnails and preview pane enabled
        browser = DCCSendBrowserDialog(win)
        browser.reload(refresh_targets=False)
        self.app.processEvents()
        self.assertTrue(browser.thumbs_check.isChecked())
        self.assertTrue(browser.preview_pane_check.isChecked())
        self.assertGreater(browser.tree.topLevelItemCount(), 0)
        browser.close()
        win.close()

    def test_send_browser_preview_pane_inline_thumbs_custom_thumb_and_quick_look(self) -> None:
        # Attach a vault-synced custom thumbnail & author metadata on repo asset audio/stem
        self.ws.update_repo_metadata(
            self.proj_root,
            "sfx/main",
            "audio/stem",
            author="Jane Doe",
            license_info="CC-BY-4.0",
            tags=["fx", "boom"],
        )
        win = ObolMainWindow(hub=self.hub, initial_component="sfx/main")
        win.triad_tabs.setCurrentIndex(1)  # Repo Assets (first is audio/stem)
        self.app.processEvents()
        win._action_set_custom_thumbnail(self.png2)
        self.app.processEvents()

        browser = DCCSendBrowserDialog(win)
        browser.reload(refresh_targets=False)
        self.app.processEvents()

        self.assertTrue(browser.preview_pane_check.isChecked())
        self.assertFalse(browser.preview_pane.isHidden())
        self.assertIsNotNone(browser.preview_card)
        assert browser.preview_card is not None

        comp_item = browser.tree.topLevelItem(0)
        self.assertIsNotNone(comp_item)
        # Collapsed asset rows: cover, stem, main
        asset_items = [comp_item.child(i) for i in range(comp_item.childCount())]
        self.assertGreaterEqual(len(asset_items), 3)

        stem_item = next(it for it in asset_items if it.text(0) == "stem")
        main_item = next(it for it in asset_items if it.text(0) == "main")
        # Collapsed asset row has an inline thumbnail icon populated
        self.assertFalse(stem_item.icon(0).isNull())

        # Selecting collapsed stem asset updates preview_card with custom thumbnail & metadata details
        browser.tree.setCurrentItem(stem_item)
        self.app.processEvents()
        self.assertFalse(browser.preview_card.isHidden())
        _p, meta_s, pix_s, _t = browser.preview_card.current_state()
        self.assertIsNotNone(pix_s)
        self.assertIsNotNone(meta_s)
        assert meta_s is not None
        self.assertTrue(meta_s.is_custom_thumb)
        self.assertIn("Custom", browser.preview_card.canvas._badge_label.text())
        self.assertIn("Jane Doe", browser.preview_details_label.text())
        self.assertIn("fx, boom", browser.preview_details_label.text())

        # Selecting collapsed multi-file published deliverable shows +1 files badge
        browser.tree.setCurrentItem(main_item)
        self.app.processEvents()
        self.assertIn("+1 files", browser.preview_card.canvas._badge_label.text())

        # Expanding main and opening Quick Look on image, then stepping down to notes.txt
        main_item.setExpanded(True)
        self.assertEqual(main_item.childCount(), 2)
        browser.tree.setCurrentItem(main_item.child(0))
        self.app.processEvents()

        browser._action_quick_look()
        self.app.processEvents()
        ql = browser._quick_look_dlg
        self.assertIsNotNone(ql)
        assert ql is not None
        self.assertTrue(ql.isVisible())
        self.assertEqual(ql.stack.currentIndex(), 0)  # image page

        ql.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
        self.app.processEvents()
        self.assertEqual(ql.stack.currentIndex(), 3)  # text viewer page
        self.assertIn("Verse 1", ql.text_edit.toPlainText())
        ql.close()

        # Toggling Preview off hides preview pane cleanly
        browser.preview_pane_check.setChecked(False)
        self.app.processEvents()
        self.assertTrue(browser.preview_pane.isHidden())

        browser.close()
        win.close()

    def test_dcc_media_manager_and_import_browsers_preview_and_selective_thumbs(self) -> None:
        # Ingest v2 of stem.wav so Media Manager has 2 versions to switch between
        wav2 = _make_wav(self.root / "src_media" / "stem_v2.wav", 0.4, 8000)
        self.ws.ingest_repo_asset(self.proj_root, "sfx/main", wav2, asset_path="audio/stem", comment="Take 2")

        win = ObolMainWindow(hub=self.hub, initial_component="sfx/main")
        win.triad_tabs.setCurrentIndex(1)
        self.app.processEvents()
        win._action_set_custom_thumbnail(self.png2)
        self.app.processEvents()

        # 1) ReaperImportDialog (uses shared DCCAssetBrowserWidget)
        imp_dlg = ReaperImportDialog(
            win,
            self.hub,
            self.ws,
            ReaperBridgeClient(self.hub),
        )
        self.app.processEvents()
        self.assertTrue(imp_dlg.browser.thumbs_check.isChecked())
        self.assertTrue(imp_dlg.browser.preview_pane_check.isChecked())

        rows_by_name = {
            imp_dlg.asset_tree.topLevelItem(i).text(0): imp_dlg.asset_tree.topLevelItem(i)
            for i in range(imp_dlg.asset_tree.topLevelItemCount())
        }
        self.assertIn("cover_v001.png", rows_by_name)
        self.assertIn("main_v001.txt", rows_by_name)
        self.assertFalse(rows_by_name["cover_v001.png"].icon(0).isNull())
        self.assertTrue(rows_by_name["main_v001.txt"].icon(0).isNull())  # no thumbnail on .txt

        # Select stem wav (which has a custom thumbnail) -> preview card shows Custom badge
        stem_rows = [it for name, it in rows_by_name.items() if name.startswith("stem")]
        self.assertTrue(stem_rows)
        imp_dlg.asset_tree.setCurrentItem(stem_rows[0])
        self.app.processEvents()
        self.assertIsNotNone(imp_dlg.browser.preview_card)
        assert imp_dlg.browser.preview_card is not None
        _p, meta_imp, pix_imp, _t = imp_dlg.browser.preview_card.current_state()
        self.assertIsNotNone(pix_imp)
        self.assertIsNotNone(meta_imp)
        assert meta_imp is not None
        self.assertTrue(meta_imp.is_custom_thumb)

        # Quick Look opens from DCCAssetBrowserWidget
        imp_dlg.browser._action_quick_look()
        self.app.processEvents()
        self.assertIsNotNone(imp_dlg.browser._quick_look_dlg)
        assert imp_dlg.browser._quick_look_dlg is not None
        self.assertTrue(imp_dlg.browser._quick_look_dlg.isVisible())
        imp_dlg.browser._quick_look_dlg.close()
        imp_dlg.close()

        # 2) DCCMediaManagerDialog (Media Manager)
        snap = load_component_snapshot(self.proj_root, "sfx/main")
        stem_asset = snap.repo_assets["audio/stem"]
        v1_path = (self.proj_root / "sfx/main" / stem_asset.versions[0].primary_file).resolve()
        v2_path = (self.proj_root / "sfx/main" / stem_asset.versions[1].primary_file).resolve()
        choices = [
            MediaVersionChoice(version=1, version_label="v001", file_path=v1_path, file_name=v1_path.name, is_latest=False, comment="Take 1"),
            MediaVersionChoice(version=2, version_label="v002", file_path=v2_path, file_name=v2_path.name, is_latest=True, comment="Take 2"),
        ]
        scan_res = DCCMediaScanResult(
            session=DCCMediaSessionInfo(dcc_key="reaper", display_name="REAPER", mode="live", session_label="live.rpp"),
            items=[
                LoadedMediaItem(
                    dcc_key="reaper",
                    item_id="1",
                    display_name="stem_v001.wav",
                    location="Track 1",
                    media_type="audio",
                    file_path=v1_path,
                    tracked=True,
                    status=MediaStatus.UPDATE_AVAILABLE,
                    project_name="prev_proj",
                    project_root=self.proj_root,
                    component="sfx/main",
                    scope="repo",
                    asset_key="audio/stem",
                    current_version=1,
                    latest_version=2,
                    latest_file=v2_path,
                    available_versions=choices,
                    can_switch_version=True,
                ),
                LoadedMediaItem(
                    dcc_key="reaper",
                    item_id="2",
                    display_name="notes.txt",
                    location="External",
                    media_type="text",
                    file_path=self.txt1,
                    tracked=False,
                    status=MediaStatus.EXTERNAL,
                ),
            ],
        )
        reg = DCCMediaRegistry(self.hub)
        mm_dlg = DCCMediaManagerDialog(
            win,
            self.hub,
            self.ws,
            reg,
            initial_dcc="reaper",
            project_root=self.proj_root,
            project_name="prev_proj",
            component_path="sfx/main",
            auto_scan=False,
        )
        mm_dlg.manager_widget._populate_table(scan_res)
        self.app.processEvents()

        tbl = mm_dlg.manager_widget.media_table
        self.assertEqual(tbl.rowCount(), 2)
        self.assertFalse(tbl.item(0, 2).icon().isNull())  # audio/stem has thumbnail
        self.assertTrue(tbl.item(1, 2).icon().isNull())   # notes.txt has no thumbnail

        tbl.selectRow(0)
        tbl.setCurrentCell(0, 2)
        self.app.processEvents()
        p_mm, m_mm, pix_mm, _t = mm_dlg.manager_widget.preview_card.current_state()
        self.assertEqual(p_mm, v2_path)  # Target Version defaults to latest (v002)
        self.assertIsNotNone(pix_mm)
        self.assertIsNotNone(m_mm)
        assert m_mm is not None
        self.assertTrue(m_mm.is_custom_thumb)

        # Switching Target Version combo back to v001 updates preview target to v1_path
        mm_dlg.manager_widget._set_row_target_version(0, 1)
        self.app.processEvents()
        p_mm1, _, _, _ = mm_dlg.manager_widget.preview_card.current_state()
        self.assertEqual(p_mm1, v1_path)

        # Quick Look from Media Manager
        mm_dlg.manager_widget._action_quick_look()
        self.app.processEvents()
        self.assertIsNotNone(mm_dlg.manager_widget._quick_look_dlg)
        assert mm_dlg.manager_widget._quick_look_dlg is not None
        self.assertTrue(mm_dlg.manager_widget._quick_look_dlg.isVisible())
        mm_dlg.manager_widget._quick_look_dlg.close()

        mm_dlg.close()
        win.close()


if __name__ == "__main__":
    unittest.main()
