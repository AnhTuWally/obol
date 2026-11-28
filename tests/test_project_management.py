"""Tests for Project Management lifecycle: archive/un-archive, delete (local + vault), CLI, and PySide6 GUI."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from obol.cli.main import run_cli
from obol.core.hub import ObolHub
from obol.core.models import ProjectConfig
from obol.core.storage import load_toml_with_fallback
from obol.core.sync import SyncEngine
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.dialogs import ProjectAndVaultManagerDialog


class TestProjectManagementCoreAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.client_root = self.root / "client_root"
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.client_root)
        self.ws = ObolWorkspace(self.hub)
        self.p1 = self.ws.init_project("alpha_proj", self.client_root / "alpha_proj", project_template="simple_media")
        self.p2 = self.ws.init_project("beta_proj", self.client_root / "beta_proj", project_template="single_track")
        self.hub.set_last_active_project("alpha_proj")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_archive_and_unarchive_persists_and_survives_rediscovery(self) -> None:
        archived = self.hub.archive_project("alpha_proj")
        self.assertTrue(archived.archived)
        self.assertTrue(bool(archived.archived_at))
        self.assertEqual(self.hub.config.last_active_project, "beta_proj")

        # Verify project.toml persisted archived=True
        raw = load_toml_with_fallback(self.p1 / ".obol" / "project.toml")
        self.assertIsNotNone(raw)
        pcfg = ProjectConfig.from_dict(raw or {})
        self.assertTrue(pcfg.archived)
        self.assertTrue(bool(pcfg.archived_at))

        # Re-open fresh hub instance & re-discover client root -> archived state must survive
        hub2 = ObolHub(hub_dir=self.root / "hub")
        active = hub2.list_active_projects()
        archived_list = hub2.list_archived_projects()
        self.assertEqual([p.name for p in active], ["beta_proj"])
        self.assertEqual([p.name for p in archived_list], ["alpha_proj"])
        self.assertTrue(self.p1.is_dir())  # local files kept intact

        # Un-archive restores project to active list and clears archived_at
        restored = hub2.unarchive_project("alpha_proj")
        self.assertFalse(restored.archived)
        self.assertEqual(restored.archived_at, "")
        self.assertEqual([p.name for p in hub2.list_active_projects()], ["alpha_proj", "beta_proj"])
        raw2 = load_toml_with_fallback(self.p1 / ".obol" / "project.toml")
        self.assertFalse(ProjectConfig.from_dict(raw2 or {}).archived)

    def test_delete_project_unregister_local_and_vault(self) -> None:
        vault_dir = self.root / "vault"
        self.hub.connect_vault(vault_dir)
        sync = SyncEngine(self.hub)
        sync.push_paths("alpha_proj", ["**"], evict_local=False)
        vault_proj = vault_dir / "projects" / "alpha_proj"
        self.assertTrue(vault_proj.is_dir())

        # Delete local + vault files -> must not be re-discovered from vault
        ok = self.hub.delete_project("alpha_proj", delete_files=True, delete_vault_files=True)
        self.assertTrue(ok)
        self.assertFalse(self.p1.exists())
        self.assertFalse(vault_proj.exists())
        self.assertEqual([p.name for p in self.hub.list_projects()], ["beta_proj"])

        # Unregister beta_proj without deleting files
        ok2 = self.hub.delete_project("beta_proj", delete_files=False)
        self.assertTrue(ok2)
        self.assertTrue(self.p2.is_dir())

    def test_cli_archive_unarchive_list_and_delete(self) -> None:
        self.assertEqual(run_cli(["project", "archive", "alpha_proj"], hub=self.hub), 0)
        self.assertTrue(self.hub.get_project("alpha_proj").archived)  # type: ignore[union-attr]

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(run_cli(["project", "list"], hub=self.hub), 0)
        out_active = buf.getvalue()
        self.assertIn("beta_proj", out_active)
        self.assertNotIn("alpha_proj", out_active)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            self.assertEqual(run_cli(["project", "list", "--archived"], hub=self.hub), 0)
        out_arch = buf2.getvalue()
        self.assertIn("alpha_proj", out_arch)
        self.assertIn("[archived]", out_arch)
        self.assertNotIn("beta_proj", out_arch)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            self.assertEqual(run_cli(["project", "list", "--all"], hub=self.hub), 0)
        out_all = buf3.getvalue()
        self.assertIn("alpha_proj", out_all)
        self.assertIn("beta_proj", out_all)

        self.assertEqual(run_cli(["project", "unarchive", "alpha_proj"], hub=self.hub), 0)
        self.assertFalse(self.hub.get_project("alpha_proj").archived)  # type: ignore[union-attr]


class TestProjectManagementGUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.client_root = self.root / "client_root"
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.client_root)
        self.ws = ObolWorkspace(self.hub)
        self.sync = SyncEngine(self.hub)
        self.ws.init_project("alpha_proj", self.client_root / "alpha_proj", project_template="simple_media")
        self.ws.init_project("beta_proj", self.client_root / "beta_proj", project_template="single_track")
        self.hub.set_last_active_project("alpha_proj")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_project_manager_dialog_filters_archive_and_unarchive(self) -> None:
        dlg = ProjectAndVaultManagerDialog(None, self.hub, self.sync)
        self.assertEqual(dlg.table.rowCount(), 2)
        self.assertIn("Active (2)", dlg.filter_active_btn.text())
        self.assertIn("Archived (0)", dlg.filter_archived_btn.text())
        self.assertIn("All (2)", dlg.filter_all_btn.text())

        # Search filters rows
        dlg.search_edit.setText("beta")
        dlg._search_timer.timeout.emit()  # flush the debounce
        self.assertEqual(dlg.table.rowCount(), 1)
        self.assertEqual(dlg._selected_project_name_in_table(), "beta_proj")
        dlg.search_edit.clear()
        dlg._search_timer.timeout.emit()
        self.assertEqual(dlg.table.rowCount(), 2)

        # Archive alpha_proj via selection toggle
        dlg.table.selectRow(0)
        self.assertEqual(dlg._selected_project_name_in_table(), "alpha_proj")
        self.assertEqual(dlg.archive_toggle_btn.text(), "Archive")
        dlg._toggle_archive_selected()

        self.assertIn("Active (1)", dlg.filter_active_btn.text())
        self.assertIn("Archived (1)", dlg.filter_archived_btn.text())
        self.assertEqual(dlg.table.rowCount(), 1)
        self.assertEqual(dlg._selected_project_name_in_table(), "beta_proj")

        # Switch to Archived tab and un-archive alpha_proj
        dlg.set_filter_mode("archived")
        self.assertEqual(dlg.table.rowCount(), 1)
        self.assertEqual(dlg._selected_project_name_in_table(), "alpha_proj")
        self.assertEqual(dlg.archive_toggle_btn.text(), "Un-archive")
        dlg._toggle_archive_selected()

        self.assertIn("Active (2)", dlg.filter_active_btn.text())
        self.assertIn("Archived (0)", dlg.filter_archived_btn.text())
        dlg.close()

    def test_main_window_hides_archived_in_combo_and_shows_banner_when_opened(self) -> None:
        self.hub.archive_project("alpha_proj")
        win = ObolMainWindow(hub=self.hub)
        combo_items = [win.project_combo.itemText(i) for i in range(win.project_combo.count())]
        self.assertEqual(combo_items, ["beta_proj"])
        self.assertTrue(win.archived_banner.isHidden())

        # Explicitly open archived project -> banner becomes visible, 1-click un-archive restores it
        win.active_project_name = "alpha_proj"
        win.refresh_all()
        self.assertFalse(win.archived_banner.isHidden())
        self.assertIn("alpha_proj", win.archived_banner_label.text())

        win._unarchive_active_project()
        self.assertTrue(win.archived_banner.isHidden())
        combo_items_after = [win.project_combo.itemText(i) for i in range(win.project_combo.count())]
        self.assertEqual(combo_items_after, ["alpha_proj", "beta_proj"])

        # Archive all projects -> Welcome screen displays archived projects hint
        self.hub.archive_project("alpha_proj")
        self.hub.archive_project("beta_proj")
        win.active_project_name = ""
        win.refresh_all()
        self.assertEqual(win.central_stack.currentIndex(), 0)
        self.assertFalse(win.welcome_archived_hint.isHidden())
        self.assertIn("2 archived projects", win.welcome_archived_hint.text())
        win.close()

    def test_closing_project_manager_keeps_explicitly_opened_archived_project(self) -> None:
        from unittest import mock

        self.hub.archive_project("alpha_proj")
        win = ObolMainWindow(hub=self.hub)
        win.active_project_name = "alpha_proj"
        win.refresh_all()
        with mock.patch("obol.gui.app.ProjectAndVaultManagerDialog") as dlg_cls:
            dlg_cls.return_value.selected_project_name = ""
            win.open_projects_and_vault_dialog()
        self.assertEqual(win.active_project_name, "alpha_proj")

        # A project archived *during* the dialog session is still closed.
        win.active_project_name = "beta_proj"
        win.refresh_all()

        def _archive_on_exec() -> int:
            self.hub.archive_project("beta_proj")
            return 0

        with mock.patch("obol.gui.app.ProjectAndVaultManagerDialog") as dlg_cls:
            dlg_cls.return_value.selected_project_name = ""
            dlg_cls.return_value.exec.side_effect = _archive_on_exec
            win.open_projects_and_vault_dialog()
        self.assertEqual(win.active_project_name, "")
        win.close()


if __name__ == "__main__":
    unittest.main()
