"""Tests for the project-wide Send to DCC browser (grouping core + dialog wired into the main window)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from obol.core.hub import ObolHub
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.send_browser_dialog import (
    COMPONENT_ROLE,
    KIND_ROLE,
    available_file_types,
    file_kind,
    group_sendable_assets,
)
from obol.plugins.reaper_bridge import ReaperSessionState
from obol.plugins.resolve_bridge import ResolveSessionState


def _row(comp: str, scope: str, key: str, ver: int, latest: int, fname: str, *, exists: bool = True, note: str = "") -> dict:
    return {
        "scope": scope,
        "component": comp,
        "asset_key": key,
        "name": key.split("/")[-1],
        "version": ver,
        "version_label": f"v{ver:03d}",
        "latest_version": latest,
        "is_latest": ver == latest,
        "file_path": Path("/proj") / comp / fname,
        "file_name": fname,
        "file_type": fname.rsplit(".", 1)[-1],
        "output_label": "",
        "note": note,
        "exists": exists,
    }


ROWS = [
    _row("music", "repo", "audio/snare", 1, 2, "snare_v1.wav"),
    _row("music", "repo", "audio/snare", 2, 2, "snare_v2.wav", note="tighter"),
    _row("music", "published", "main", 1, 1, "mix.wav"),
    _row("music", "published", "main", 1, 1, "mix.mp3"),
    _row("edit", "published", "picture", 3, 3, "cut.mov", exists=False),
    _row("audio/sfx", "repo", "whoosh", 1, 1, "whoosh.wav"),
]


class TestGroupSendableAssets(unittest.TestCase):
    def test_latest_only_and_ordering(self) -> None:
        groups = group_sendable_assets(ROWS, current_component="music")
        self.assertEqual([g.component for g in groups], ["music", "audio/sfx", "edit"])
        self.assertTrue(groups[0].is_current)
        music = groups[0]
        # Repo assets before published
        self.assertEqual([(a.scope, a.asset_key) for a in music.assets], [("repo", "audio/snare"), ("published", "main")])
        snare = music.assets[0]
        self.assertEqual([v.version for v in snare.versions], [2])
        self.assertEqual(len(music.latest_paths), 3)  # snare_v2 + mix.wav + mix.mp3

    def test_all_versions_newest_first(self) -> None:
        groups = group_sendable_assets(ROWS, latest_only=False, current_component="music")
        snare = groups[0].assets[0]
        self.assertEqual([v.version for v in snare.versions], [2, 1])
        self.assertEqual(snare.latest.files[0].file_name, "snare_v2.wav")

    def test_scope_type_and_query_filters(self) -> None:
        pub = group_sendable_assets(ROWS, scope="published")
        self.assertTrue(all(a.scope == "published" for g in pub for a in g.assets))
        mp3 = group_sendable_assets(ROWS, file_type="mp3")
        self.assertEqual([f.file_name for g in mp3 for a in g.assets for v in a.versions for f in v.files], ["mix.mp3"])
        q = group_sendable_assets(ROWS, latest_only=False, query="snare tighter")
        self.assertEqual([v.version for g in q for a in g.assets for v in a.versions], [2])
        self.assertEqual(group_sendable_assets(ROWS, query="nothing-matches"), [])

    def test_missing_files_flagged_not_sendable(self) -> None:
        edit = next(g for g in group_sendable_assets(ROWS) if g.component == "edit")
        ver = edit.assets[0].latest
        self.assertFalse(ver.files[0].exists)
        self.assertEqual(ver.sendable_paths, [])
        self.assertEqual(edit.latest_paths, [])

    def test_helpers(self) -> None:
        self.assertEqual(available_file_types(ROWS), ["mov", "mp3", "wav"])
        self.assertEqual(file_kind("WAV"), "audio")
        self.assertEqual(file_kind(".mov"), "video")
        self.assertEqual(file_kind("exr"), "image")
        self.assertEqual(file_kind("rpp"), "other")


class TestSendBrowserGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.ws = ObolWorkspace(self.hub)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _find(self, tree, pred):
        stack = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
        while stack:
            it = stack.pop(0)
            if pred(it):
                return it
            stack.extend(it.child(i) for i in range(it.childCount()))
        return None

    def test_browse_and_send_from_other_component(self) -> None:
        proj = self.ws.init_project("browse_proj", self.root / "browse_proj", custom_components=[])
        self.ws.create_component(proj, "audio", task_template="reaper_daw")
        self.ws.create_component(proj, "sfx", task_template="reaper_daw")

        snare = self.root / "snare.wav"
        snare.write_bytes(b"RIFF")
        self.ws.ingest_repo_asset(proj, "audio", snare, asset_path="audio/snare")

        boom_v1 = self.root / "boom.wav"
        boom_v1.write_bytes(b"BOOM1")
        self.ws.publish_version(proj, "sfx", source_files=[boom_v1], deliverable_name="main")
        boom_v1.write_bytes(b"BOOM2-longer")
        self.ws.publish_version(proj, "sfx", source_files=[boom_v1], deliverable_name="main")

        win = ObolMainWindow(hub=self.hub, initial_project="browse_proj", initial_component="audio")
        reaper_live = ReaperSessionState(connected=True, reaper_version="7.22", active_rpp="song.rpp")
        try:
            with (
                patch.object(win.reaper_bridge, "get_state", return_value=reaper_live),
                patch.object(win.reaper_bridge, "is_connected", return_value=True),
                patch.object(win.resolve_bridge, "get_state", return_value=ResolveSessionState(connected=False)),
                patch.object(win.filmcraft_bridge, "is_live_bridge_listening", return_value=False),
            ):
                # Working tab: the bar's Send button becomes "Browse & Send…" and Ctrl+D opens the browser
                win.triad_tabs.setCurrentIndex(0)
                win._refresh_dcc_target_ui()
                self.assertTrue(win.dcc_send_btn.isEnabled())
                self.assertIn("Browse", win.dcc_send_btn.text())
                win._action_send_selected_to_active_dcc()
                dlg = win._send_browser
                self.assertIsNotNone(dlg)

                # Both components listed without switching component; current one first
                tree = dlg.tree
                comps = [str(tree.topLevelItem(i).data(0, COMPONENT_ROLE)) for i in range(tree.topLevelItemCount())]
                self.assertEqual(comps, ["audio", "sfx"])
                self.assertTrue(tree.topLevelItem(0).text(0).endswith("(current)"))
                self.assertIn("REAPER", dlg.target_combo.itemText(0))

                # Select the published asset in the *non-active* component -> latest version only (1 file)
                asset_item = self._find(
                    tree, lambda it: it.data(0, KIND_ROLE) == "asset" and it.data(0, COMPONENT_ROLE) == "sfx"
                )
                self.assertIsNotNone(asset_item)
                asset_item.setSelected(True)
                paths = dlg.selected_paths()
                self.assertEqual(len(paths), 1)
                self.assertEqual(paths[0].read_bytes(), b"BOOM2-longer")
                self.assertEqual(dlg.send_btn.text(), "Send to REAPER")
                self.assertTrue(dlg.send_btn.isEnabled())

                with (
                    patch.object(win.reaper_bridge, "insert_media", return_value={"inserted": 1}) as mock_insert,
                    patch.object(win.send_registry, "send", wraps=win.send_registry.send) as spy_send,
                ):
                    dlg.send_btn.click()
                    mock_insert.assert_called_once()
                    ctx = spy_send.call_args.args[3]
                    self.assertEqual(ctx.component_path, "sfx")
                    self.assertEqual(ctx.component_software, "reaper")
                self.assertIn("✓", dlg.banner.text())
                self.assertEqual(win.active_component_path, "audio")  # never had to switch

                # Older versions appear when "Latest only" is off
                dlg.latest_only_check.setChecked(False)
                versions = []
                self._find(
                    tree,
                    lambda it: (versions.append(it) if it.data(0, KIND_ROLE) == "version" else None) and False,
                )
                sfx_versions = [v for v in versions if v.data(0, COMPONENT_ROLE) == "sfx"]
                self.assertEqual(len(sfx_versions), 2)  # boom v002 + v001
                self.assertEqual(len(versions), 3)  # + snare v001

                # Search filter narrows to the matching component
                dlg.search_edit.setText("snare")
                self.assertEqual(tree.topLevelItemCount(), 1)
                self.assertEqual(tree.topLevelItem(0).data(0, COMPONENT_ROLE), "audio")

                # Ctrl+Shift+D action reuses the same window
                win._action_open_dcc_send_browser()
                self.assertIs(win._send_browser, dlg)
                dlg.close()
        finally:
            win.close()
            win.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
