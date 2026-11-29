"""Tests for GUI naming/consistency: single-source shortcuts, shared deliverable defaults, confirmed deletes."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton

from obol.core.hub import ObolHub
from obol.core.models import default_deliverables_for
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.dialogs import PublishDeliverableDialog, TemplateManagerDialog


class TestGuiConsistency(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_shortcuts_dialog_lists_every_registered_shortcut(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        table = win._shortcut_table()
        keys = {k for k, _d, _cb in table}
        self.assertIn("Ctrl+D", keys)
        self.assertIn("Ctrl+M", keys)
        with mock.patch("obol.gui.app.ShortcutsDialog") as dlg_cls:
            win.open_shortcuts_dialog()
        shown = dlg_cls.call_args.kwargs["shortcuts"]
        self.assertTrue(keys.issubset({k for k, _d in shown}))
        ctrl_d = next(d for k, d in shown if k == "Ctrl+D")
        self.assertIn("Send", ctrl_d)
        win.close()

    def test_default_deliverables_shared_and_used_by_publish_dialog(self) -> None:
        self.assertEqual(default_deliverables_for("reaper"), ["main", "stems", "midi"])
        self.assertEqual(default_deliverables_for("unknown_app"), ["main"])
        dlg = PublishDeliverableDialog(
            None,
            initial_files=[],
            component_leaf="mix",
            working_versions=[1],
            existing_deliverables={"zz_custom": [1]},
            software="reaper",
        )
        items = [dlg.deliverable_combo.itemText(i) for i in range(dlg.deliverable_combo.count())]
        self.assertEqual(items, ["main", "stems", "midi", "zz_custom"])
        dlg.close()

    def test_template_delete_buttons_ask_for_confirmation(self) -> None:
        """Regression: clicked(bool) used to be passed as confirm=False, skipping the confirmation."""
        dlg = TemplateManagerDialog(None, self.hub)
        delete_buttons = [b for b in dlg.findChildren(QPushButton) if b.text() == "Delete"]
        self.assertTrue(delete_buttons)
        for btn in delete_buttons:
            self.assertEqual(btn.objectName(), "DangerButton")
        dlg.pt_name_edit.setText("anything")
        with mock.patch("obol.gui.dialogs.confirm_destructive_action", return_value=False) as confirm, mock.patch.object(
            dlg.tm, "delete_project_template"
        ) as deleter:
            dlg._pt_del_btn.click()
        confirm.assert_called_once()
        deleter.assert_not_called()
        dlg.close()


if __name__ == "__main__":
    unittest.main()
