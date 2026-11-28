"""Unit and headless GUI tests for component tree re-ordering, icons, and colour accents."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QAbstractItemView, QApplication

from obol.core.hub import ObolHub
from obol.core.storage import Reconciler, load_component_snapshot, order_tree_paths
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.component_tree import (
    COLOR_ROLE,
    ICON_ROLE,
    KIND_ROLE,
    PATH_ROLE,
    ComponentAppearanceDialog,
    ComponentTreeWidget,
)
from obol.gui.icons import APP_ICON_SENTINEL, resolve_component_icon


class TestComponentTreeCustomization(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.ws = ObolWorkspace(self.hub)
        self.proj_root = self.ws.init_project(
            "custom_proj",
            self.root / "custom_proj",
            project_template="simple_media",
            custom_components=["audio", "song_1/mixing", "song_1/vocals", "video"],
            seed_initial_working=False,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_order_tree_paths_helper(self) -> None:
        items = ["audio", "video", "song_1", "zeta"]
        preferred = ["video", "song_1"]
        self.assertEqual(order_tree_paths(items, preferred), ["video", "song_1", "audio", "zeta"])

    def test_component_and_group_appearance_persistence_and_reconcile(self) -> None:
        snap = self.ws.set_component_appearance(
            self.proj_root,
            "song_1/vocals",
            icon="mic",
            color="#ef4444",
        )
        self.assertEqual(snap.icon, "mic")
        self.assertEqual(snap.color, "#ef4444")

        reloaded = load_component_snapshot(self.proj_root, "song_1/vocals")
        self.assertEqual(reloaded.icon, "mic")
        self.assertEqual(reloaded.color, "#ef4444")

        # Delete snapshot.toml and verify Reconciler replays COMPONENT_APPEARANCE_UPDATED from events.jsonl
        snap_file = self.proj_root / ".obol" / "tasks" / "song_1__vocals" / "snapshot.toml"
        snap_file.unlink()
        snap_bak = snap_file.with_suffix(".toml.bak")
        if snap_bak.exists():
            snap_bak.unlink()
        healed = Reconciler.reconcile_component(self.proj_root, "song_1/vocals")
        self.assertEqual(healed.icon, "mic")
        self.assertEqual(healed.color, "#ef4444")

        # Group appearance in project.toml
        style = self.ws.set_group_appearance(self.proj_root, "song_1", icon="music", color="#3b82f6")
        self.assertEqual(style, {"icon": "music", "color": "#3b82f6"})
        cfg = self.ws.load_project_config(self.proj_root)
        self.assertEqual(cfg.group_styles.get("song_1"), {"icon": "music", "color": "#3b82f6"})

        # Clearing group appearance removes the entry
        cleared = self.ws.set_group_appearance(self.proj_root, "song_1", icon="", color="")
        self.assertEqual(cleared, {})
        cfg2 = self.ws.load_project_config(self.proj_root)
        self.assertNotIn("song_1", cfg2.group_styles)

    def test_delete_component_prunes_order_and_orphaned_group_styles(self) -> None:
        self.ws.set_component_order(
            self.proj_root,
            ["video", "song_1", "song_1/vocals", "song_1/mixing", "audio"],
        )
        self.ws.set_group_appearance(self.proj_root, "song_1", icon="music", color="#10b981")

        # Deleting one child keeps song_1 group style
        self.ws.delete_component(self.proj_root, "song_1/vocals")
        cfg = self.ws.load_project_config(self.proj_root)
        self.assertNotIn("song_1/vocals", cfg.component_order)
        self.assertIn("song_1", cfg.group_styles)

        # Deleting the last child under song_1 prunes song_1 from both order and group_styles
        self.ws.delete_component(self.proj_root, "song_1/mixing")
        cfg2 = self.ws.load_project_config(self.proj_root)
        self.assertNotIn("song_1", cfg2.component_order)
        self.assertNotIn("song_1", cfg2.group_styles)

    def test_resolve_component_icon_variants(self) -> None:
        # Built-in SVG icon
        ic_builtin = resolve_component_icon("music", "#ef4444")
        self.assertFalse(ic_builtin.isNull())

        # Colour-only dot for component
        ic_dot = resolve_component_icon("", "#22c55e", is_group=False)
        self.assertFalse(ic_dot.isNull())

        # Default component with no icon or colour
        ic_empty = resolve_component_icon("", "", is_group=False)
        self.assertTrue(ic_empty.isNull())

        # Default group has folder icon
        ic_group = resolve_component_icon("", "", is_group=True)
        self.assertFalse(ic_group.isNull())

        # @app sentinel falls back cleanly even when no exe configured
        prof = self.hub.get_software_profile("reaper")
        ic_app = resolve_component_icon(APP_ICON_SENTINEL, "#3b82f6", software_profile=prof)
        self.assertFalse(ic_app.isNull())

        # Custom PNG image file (project-relative)
        img_path = self.proj_root / "custom_badge.png"
        img = QImage(16, 16, QImage.Format.Format_ARGB32)
        img.fill(QColor("#f59e0b"))
        self.assertTrue(img.save(str(img_path)))
        ic_custom = resolve_component_icon("custom_badge.png", "", project_root=self.proj_root)
        self.assertFalse(ic_custom.isNull())

    def test_appearance_dialog_headless(self) -> None:
        dlg = ComponentAppearanceDialog(
            None,
            display_name="vocals",
            initial_icon="mic",
            initial_color="#ef4444",
            is_group=False,
            software_label="reaper",
            software_profile=self.hub.get_software_profile("reaper"),
            project_root=self.proj_root,
        )
        self.assertEqual(dlg.get_values(), ("mic", "#ef4444"))
        dlg._select_color("#3b82f6")
        dlg._select_icon("music")
        self.assertEqual(dlg.get_values(), ("music", "#3b82f6"))
        dlg._reset_defaults()
        self.assertEqual(dlg.get_values(), ("", ""))

    def test_main_window_tree_reordering_and_appearance_persist(self) -> None:
        win = ObolMainWindow(hub=self.hub, initial_project="custom_proj")
        self.assertIsInstance(win.component_tree, ComponentTreeWidget)

        # Initial alphabetical top-level order: audio, song_1, video
        top_paths = [
            win.component_tree.topLevelItem(i).data(0, PATH_ROLE)
            for i in range(win.component_tree.topLevelItemCount())
        ]
        self.assertEqual(top_paths, ["audio", "song_1", "video"])

        # Move 'video' up twice -> ['video', 'audio', 'song_1']
        video_item = win._find_component_tree_item("video")
        self.assertIsNotNone(video_item)
        self.assertTrue(win.component_tree.move_item_up(video_item))
        self.assertTrue(win.component_tree.move_item_up(video_item))
        self.assertFalse(win.component_tree.can_move_item(video_item, -1))

        # Reorder nested siblings under song_1: move 'song_1/vocals' up before 'song_1/mixing'
        vocals_item = win._find_component_tree_item("song_1/vocals")
        self.assertIsNotNone(vocals_item)
        self.assertTrue(win.component_tree.move_item_up(vocals_item))

        # Guardrail: cross-parent drop is rejected; OnItem drop is rejected
        audio_item = win._find_component_tree_item("audio")
        self.assertIsNone(
            win.component_tree._compute_sibling_insert_index(
                vocals_item,
                audio_item,
                QAbstractItemView.DropIndicatorPosition.AboveItem,
            )
        )
        self.assertIsNone(
            win.component_tree._compute_sibling_insert_index(
                video_item,
                audio_item,
                QAbstractItemView.DropIndicatorPosition.OnItem,
            )
        )

        # Guardrail: cannot reorder while filter is active
        win.comp_filter_edit.setText("vid")
        self.assertFalse(win.component_tree.can_move_item(video_item, +1))
        win.comp_filter_edit.clear()

        # Apply icon & colour to component and group
        self.ws.set_component_appearance(self.proj_root, "video", icon="film", color="#f97316")
        self.ws.set_group_appearance(self.proj_root, "song_1", icon="music", color="#8b5cf6")

        # Reload project in a fresh window and verify order + appearance persisted
        win2 = ObolMainWindow(hub=self.hub, initial_project="custom_proj")
        reloaded_top = [
            win2.component_tree.topLevelItem(i).data(0, PATH_ROLE)
            for i in range(win2.component_tree.topLevelItemCount())
        ]
        self.assertEqual(reloaded_top, ["video", "audio", "song_1"])

        song1_item = win2._find_group_tree_item("song_1")
        self.assertIsNotNone(song1_item)
        self.assertEqual(song1_item.data(0, KIND_ROLE), "group")
        self.assertEqual(song1_item.data(0, COLOR_ROLE), "#8b5cf6")
        self.assertEqual(song1_item.data(0, ICON_ROLE), "music")
        self.assertFalse(song1_item.icon(0).isNull())
        nested_paths = [
            song1_item.child(i).data(0, PATH_ROLE)
            for i in range(song1_item.childCount())
        ]
        self.assertEqual(nested_paths, ["song_1/vocals", "song_1/mixing"])

        video_reloaded = win2._find_component_tree_item("video")
        self.assertIsNotNone(video_reloaded)
        self.assertEqual(video_reloaded.data(0, COLOR_ROLE), "#f97316")
        self.assertEqual(video_reloaded.data(0, ICON_ROLE), "film")
        self.assertFalse(video_reloaded.icon(0).isNull())

        # Reset order restores alphabetical order
        win2._reset_component_order()
        reset_top = [
            win2.component_tree.topLevelItem(i).data(0, PATH_ROLE)
            for i in range(win2.component_tree.topLevelItemCount())
        ]
        self.assertEqual(reset_top, ["audio", "song_1", "video"])

    def test_drag_drop_reorder_does_not_delete_moved_item(self) -> None:
        from PySide6.QtCore import QMimeData, QPointF, Qt
        from PySide6.QtGui import QDropEvent

        win = ObolMainWindow(hub=self.hub, initial_project="custom_proj")
        tree = win.component_tree
        tree.resize(260, 400)
        tree.show()
        self.app.processEvents()

        # Initial top-level order: audio, song_1, video
        video_item = win._find_component_tree_item("video")
        audio_item = win._find_component_tree_item("audio")
        self.assertIsNotNone(video_item)
        self.assertIsNotNone(audio_item)

        tree.setCurrentItem(video_item)
        tree._dragged_item = video_item
        audio_rect = tree.visualItemRect(audio_item)
        drop_pt = QPointF(audio_rect.center().x(), float(audio_rect.top() + 1))

        # Simulate drop above 'audio'
        orig_indicator = tree.dropIndicatorPosition
        tree.dropIndicatorPosition = lambda: QAbstractItemView.DropIndicatorPosition.AboveItem  # type: ignore[method-assign]
        try:
            evt = QDropEvent(
                drop_pt,
                Qt.DropAction.MoveAction,
                QMimeData(),
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            # Patch source() to simulate internal drag from tree
            evt.source = lambda: tree  # type: ignore[method-assign]
            tree.dropEvent(evt)
            self.assertTrue(evt.isAccepted())
            self.assertEqual(evt.dropAction(), Qt.DropAction.IgnoreAction)
        finally:
            tree.dropIndicatorPosition = orig_indicator  # type: ignore[method-assign]
            tree._dragged_item = None

        after_top = [
            tree.topLevelItem(i).data(0, PATH_ROLE)
            for i in range(tree.topLevelItemCount())
        ]
        self.assertEqual(after_top, ["video", "audio", "song_1"])
        self.assertEqual(tree.topLevelItemCount(), 3)


if __name__ == "__main__":
    unittest.main()
