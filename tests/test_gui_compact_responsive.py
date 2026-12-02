"""Tests for compact window sizing, responsive pane auto-collapse/stacking, 3-verb DCC bar, and DCCHubDialog."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QBoxLayout

from obol.core.hub import ObolHub
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.dcc_hub_dialog import DCCHubDialog
from obol.plugins.reaper_bridge import ReaperSessionState
from obol.plugins.resolve_bridge import ResolveSessionState


class TestGuiCompactResponsive(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        proj = self.ws.init_project("compact_proj", self.root / "client" / "compact_proj", custom_components=[])
        self.ws.create_component(proj, "audio", task_template="reaper_daw")
        wav = self.root / "snare.wav"
        wav.write_bytes(b"RIFF")
        self.ws.ingest_repo_asset(proj, "audio", wav, asset_path="audio/snare")
        self.hub.set_last_active_project("compact_proj")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_compact_size_and_responsive_breakpoints(self) -> None:
        win = ObolMainWindow(hub=self.hub, initial_project="compact_proj", initial_component="audio")
        try:
            self.assertLessEqual(win.width(), 980)
            self.assertLessEqual(win.height(), 660)
            win.show()
            self.app.processEvents()

            # Wide (>= 900): both side panes visible, horizontal splitters, 1-row DCC bar
            win.resize(1000, 640)
            self.app.processEvents()
            self.assertFalse(win._pane1.isHidden())
            self.assertFalse(win._pane3.isHidden())
            self.assertEqual(win.r_splitter.orientation(), Qt.Orientation.Horizontal)
            self.assertEqual(win.p_splitter.orientation(), Qt.Orientation.Horizontal)
            self.assertEqual(win._dcc_bar_layout.direction(), QBoxLayout.Direction.LeftToRight)
            self.assertFalse(win.brand_label.isHidden())

            # Medium (680..899): Inspector auto-hidden, vertical stacking
            win.resize(800, 640)
            self.app.processEvents()
            self.assertFalse(win._pane1.isHidden())
            self.assertTrue(win._pane3.isHidden())
            self.assertEqual(win.r_splitter.orientation(), Qt.Orientation.Vertical)
            self.assertEqual(win.p_splitter.orientation(), Qt.Orientation.Vertical)

            # Manual toggle overrides auto-collapse in medium mode
            win.toggle_inspector_btn.click()
            self.app.processEvents()
            self.assertFalse(win._pane3.isHidden())
            self.assertTrue(win.toggle_inspector_btn.isChecked())

            # Compact (< 680): both side panes auto-hidden, 2-row DCC bar, compact top bar
            win.resize(600, 640)
            self.app.processEvents()
            self.assertTrue(win._pane1.isHidden())
            self.assertTrue(win._pane3.isHidden())
            self.assertEqual(win._dcc_bar_layout.direction(), QBoxLayout.Direction.TopToBottom)
            self.assertTrue(win.brand_label.isHidden())

            # Manual toggle can peek Components in compact mode
            win.toggle_components_btn.click()
            self.app.processEvents()
            self.assertFalse(win._pane1.isHidden())

            # Widening back >= 900 restores 3-pane horizontal layout
            win.resize(1000, 640)
            self.app.processEvents()
            self.assertFalse(win._pane1.isHidden())
            self.assertFalse(win._pane3.isHidden())
            self.assertEqual(win.r_splitter.orientation(), Qt.Orientation.Horizontal)
            self.assertEqual(win._dcc_bar_layout.direction(), QBoxLayout.Direction.LeftToRight)
            self.assertFalse(win.brand_label.isHidden())
        finally:
            win.close()
            win.deleteLater()
            self.app.processEvents()

    def test_three_verb_dcc_bar_and_unified_hub_tabs(self) -> None:
        win = ObolMainWindow(hub=self.hub, initial_project="compact_proj", initial_component="audio")
        try:
            # Duplicate Browse button removed
            self.assertFalse(hasattr(win, "dcc_browse_btn"))

            # Working tab hides Mode dropdown; Repo Assets tab shows it
            win.triad_tabs.setCurrentIndex(0)
            win._refresh_dcc_target_ui()
            self.assertTrue(win.dcc_mode_combo.isHidden())

            win.triad_tabs.setCurrentIndex(1)
            win._refresh_dcc_target_ui()
            self.assertFalse(win.dcc_mode_combo.isHidden())

            with (
                patch.object(win.reaper_bridge, "get_state", return_value=ReaperSessionState(connected=False)),
                patch.object(win.resolve_bridge, "get_state", return_value=ResolveSessionState(connected=False)),
                patch.object(win.filmcraft_bridge, "is_live_bridge_listening", return_value=False),
            ):
                # Browse & Send opens DCCHubDialog on Tab 0
                win._action_open_dcc_send_browser()
                self.app.processEvents()
                hub_dlg = win._dcc_hub
                self.assertIsInstance(hub_dlg, DCCHubDialog)
                self.assertIs(win._send_browser, hub_dlg)
                self.assertEqual(hub_dlg.tabs.currentIndex(), 0)
                self.assertFalse(hub_dlg.isHidden())

                # Loaded Media opens the same DCCHubDialog on Tab 1
                win._action_open_dcc_media_manager()
                self.app.processEvents()
                self.assertIs(win._dcc_hub, hub_dlg)
                self.assertEqual(hub_dlg.tabs.currentIndex(), 1)
                hub_dlg.close()
        finally:
            win.close()
            win.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
