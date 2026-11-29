"""Tests for the shared PublishTargetForm / ExistingFilesPicker used by the DCC export dialogs."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from obol.core.hub import ObolHub
from obol.core.storage import discover_project_components
from obol.core.workspace import ObolWorkspace
from obol.gui.filmcraft_dialogs import FilmCraftExportPublishDialog
from obol.gui.publish_target_form import ExistingFilesPicker, PublishTargetForm
from obol.plugins.filmcraft_bridge import FilmCraftBridgeClient


class TestPublishTargetForm(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        self.proj = self.ws.init_project("ptf", self.root / "client" / "ptf", project_template="single_track")
        self.comp = discover_project_components(self.proj)[0]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_reload_chain_and_values(self) -> None:
        f = self.root / "mix.wav"
        f.write_bytes(b"m")
        self.ws.publish_version(self.proj, self.comp, source_files=[f], deliverable_name="stems")
        form = PublishTargetForm(None, self.hub, self.ws, software="reaper", empty_working_item=None)
        names: list[str] = []
        form.targetVersionsReloaded.connect(names.append)
        form.select("ptf", self.comp)
        self.assertEqual(form.project_name(), "ptf")
        self.assertEqual(form.component_path(), self.comp)
        delivs = [form.deliverable_combo.itemText(i) for i in range(form.deliverable_combo.count())]
        self.assertEqual(delivs[0], "stems")  # existing deliverables first, then suggestions
        self.assertIn("midi", delivs)
        form.deliverable_combo.setCurrentText("Stems")
        targets = [form.target_ver_combo.itemText(i) for i in range(form.target_ver_combo.count())]
        self.assertEqual(targets, ["New Release (v002)", "Add to existing v001/"])
        self.assertEqual(names[-1], "stems_v002")
        form.tags_edit.setText("a, b,,")
        self.assertEqual(form.tags(), ["a", "b"])
        form.set_context_rows_visible(False)
        self.assertTrue(form.project_combo.isHidden())

    def test_existing_files_picker_dedupes(self) -> None:
        picker = ExistingFilesPicker()
        a = self.root / "a.wav"
        picker.add_files([a, a])
        self.assertEqual(picker.files(), [a])
        picker.list_widget.selectAll()
        picker.remove_selected()
        self.assertEqual(picker.files(), [])

    def test_filmcraft_publish_existing_files_without_filmcraft(self) -> None:
        bridge = FilmCraftBridgeClient(self.hub)
        with (
            mock.patch.object(bridge, "resolve_cli_executable", return_value=None),
            mock.patch.object(bridge, "is_live_bridge_listening", return_value=False),
        ):
            dlg = FilmCraftExportPublishDialog(None, self.hub, self.ws, bridge, default_project="ptf", default_component=self.comp)
            dlg.method_combo.setCurrentIndex(dlg.method_combo.findData("existing"))
            render = self.root / "review.mp4"
            render.write_bytes(b"mp4")
            dlg.existing_picker.add_files([render])
            dlg.deliverable_combo.setCurrentText("review")
            with mock.patch("obol.gui.filmcraft_dialogs.QMessageBox.information"):
                dlg._on_execute()
            self.assertIsNotNone(dlg.published_bundle)
            self.assertTrue(any("review" in tf.rel_path for tf in dlg.published_bundle.files))  # type: ignore[union-attr]
            dlg.close()


if __name__ == "__main__":
    unittest.main()
