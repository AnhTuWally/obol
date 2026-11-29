"""Right-click context menus for the component tree and the Working / Repo / Published lists.

Mixed into `ObolMainWindow` (see app.py); methods rely on widgets and state created there."""

from __future__ import annotations


from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import (
    QApplication,
    QMenu,
)

from obol.core.derive import list_operations
from obol.core.storage import load_component_snapshot
from obol.gui.component_tree import (
    KIND_ROLE,
    PATH_ROLE,
)
from obol.gui.components import (
    open_folder_in_os,
)
from obol.gui.icons import get_icon
from obol.gui.software_icons import resolve_software_icon
from obol.gui.tokens import (
    ICON_SM,
    TEXT_SECONDARY,
)





class ContextMenusMixin:
    def _add_derive_submenu(self, menu: QMenu, file_path: Optional[Path]) -> dict[Any, str]:
        """Adds a 'Convert / Derive' submenu populated with ops compatible with file_path."""
        if file_path is None:
            return {}
        ops = list_operations(file_path.suffix)
        if not ops:
            return {}
        sub = menu.addMenu("Convert / Derive")
        sub.setIcon(get_icon("convert", TEXT_SECONDARY, ICON_SM))
        mapping: dict[Any, str] = {}
        for op in ops:
            act = sub.addAction(op.label)
            mapping[act] = op.id
        sub.addSeparator()
        act_cfg = sub.addAction("Configure…")
        mapping[act_cfg] = ""
        return mapping

    def _ctx_component_tree(self, pos: QPoint) -> None:
        item = self.component_tree.itemAt(pos)
        menu = QMenu(self)
        if item is None:
            act_add = menu.addAction("+ Add Component…")
            act_reset_order = menu.addAction("Reset Component Order (A–Z)")
            chosen = menu.exec(self.component_tree.viewport().mapToGlobal(pos))
            if chosen == act_add:
                self._prompt_add_component("")
            elif chosen == act_reset_order:
                self._reset_component_order()
            return

        kind = item.data(0, KIND_ROLE)
        raw_path = str(item.data(0, PATH_ROLE) or "")
        if kind == "group":
            act_add = menu.addAction(f"+ Add Component in '{raw_path}/'…")
            act_custom = menu.addAction("Customize Icon && Color…")
            act_custom.setIcon(get_icon("palette", TEXT_SECONDARY, ICON_SM))
            menu.addSeparator()
            act_up = menu.addAction("Move Up\tAlt+Up")
            act_up.setIcon(get_icon("arrow_up", TEXT_SECONDARY, ICON_SM))
            act_up.setEnabled(self.component_tree.can_move_item(item, -1))
            act_down = menu.addAction("Move Down\tAlt+Down")
            act_down.setIcon(get_icon("arrow_down", TEXT_SECONDARY, ICON_SM))
            act_down.setEnabled(self.component_tree.can_move_item(item, +1))
            menu.addSeparator()
            act_open = menu.addAction("Open Group Folder in Explorer")
            chosen = menu.exec(self.component_tree.viewport().mapToGlobal(pos))
            if chosen == act_add:
                self._prompt_add_component(raw_path)
            elif chosen == act_custom:
                self._customize_group_appearance(raw_path)
            elif chosen == act_up:
                self.component_tree.move_item_up(item)
            elif chosen == act_down:
                self.component_tree.move_item_down(item)
            elif chosen == act_open and self.active_project_root:
                open_folder_in_os(self.active_project_root / raw_path)
            return

        act_custom = menu.addAction("Customize Icon && Color…")
        act_custom.setIcon(get_icon("palette", TEXT_SECONDARY, ICON_SM))
        menu.addSeparator()
        act_up = menu.addAction("Move Up\tAlt+Up")
        act_up.setIcon(get_icon("arrow_up", TEXT_SECONDARY, ICON_SM))
        act_up.setEnabled(self.component_tree.can_move_item(item, -1))
        act_down = menu.addAction("Move Down\tAlt+Down")
        act_down.setIcon(get_icon("arrow_down", TEXT_SECONDARY, ICON_SM))
        act_down.setEnabled(self.component_tree.can_move_item(item, +1))
        menu.addSeparator()
        act_r_open = act_r_save = act_r_link = act_r_unlink = None
        r_snap = None
        if self.active_project_root:
            try:
                r_snap = load_component_snapshot(self.active_project_root, raw_path)
            except Exception:
                r_snap = None
        if r_snap is not None and r_snap.software == "resolve":
            r_linked = bool(r_snap.resolve_link and r_snap.resolve_link.project_name)
            act_r_open = menu.addAction("Open in Resolve")
            act_r_save = menu.addAction("Save Version")
            act_r_link = menu.addAction("Change Resolve Link…" if r_linked else "Link to Resolve Project…")
            act_r_unlink = menu.addAction("Unlink Resolve Project…") if r_linked else None
            menu.addSeparator()
        act_open = menu.addAction("Open Folder in Explorer")
        act_copy = menu.addAction("Copy Folder Path")
        act_cap = menu.addAction("Capture as Component Template…")
        menu.addSeparator()
        act_del = menu.addAction("Delete Component…")
        chosen = menu.exec(self.component_tree.viewport().mapToGlobal(pos))
        if chosen is not None and chosen in (act_r_open, act_r_save, act_r_link, act_r_unlink):
            if raw_path != self.active_component_path:
                self.component_tree.setCurrentItem(item)  # Resolve actions work on the active component
            if chosen == act_r_open:
                self._action_open_resolve_project()
            elif chosen == act_r_save:
                self._action_resolve_save_version()
            elif chosen == act_r_link:
                self._action_change_resolve_link()
            elif chosen == act_r_unlink:
                self._action_unlink_resolve_project()
            return
        if chosen == act_custom:
            self._customize_component_appearance(raw_path)
        elif chosen == act_up:
            self.component_tree.move_item_up(item)
        elif chosen == act_down:
            self.component_tree.move_item_down(item)
        elif chosen == act_open and self.active_project_root:
            open_folder_in_os(self.active_project_root / raw_path)
        elif chosen == act_copy and self.active_project_root:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(str(self.active_project_root / raw_path))
                self.show_status_message("✓ Copied component path")
        elif chosen == act_cap:
            self._capture_component_as_template(raw_path)
        elif chosen == act_del:
            self._action_delete_component()

    def _ctx_working_list(self, pos: QPoint) -> None:
        item = self.working_list.itemAt(pos)
        if item is None:
            return
        ver = int(item.data(0, Qt.ItemDataRole.UserRole))
        is_resolve = bool(self.active_snapshot and self.active_snapshot.software == "resolve")
        menu = QMenu(self)
        act_open = menu.addAction("Open in Resolve" if is_resolve else f"Open v{ver:03d}")
        act_ql = menu.addAction("Quick Preview\tSpace")
        act_ql.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        act_resolve_restore = menu.addAction(f"Restore v{ver:03d}…") if is_resolve else None
        r_linked = bool(is_resolve and self.active_snapshot and self.active_snapshot.resolve_link)
        act_resolve_link = (
            menu.addAction("Change Resolve Link…" if r_linked else "Link to Resolve Project…") if is_resolve else None
        )
        act_resolve_unlink = menu.addAction("Unlink Resolve Project…") if r_linked else None
        is_reaper = bool(self.active_snapshot and self.active_snapshot.software == "reaper")
        act_open_tab = menu.addAction(f"Open v{ver:03d} in New REAPER Tab") if is_reaper else None
        act_reaper_imp = menu.addAction("Import Assets into REAPER…") if is_reaper else None
        if self.active_snapshot and self.active_project_root and self.active_component_path:
            w_bundle = next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
            w_file = (
                self.active_project_root / self.active_component_path / w_bundle.primary_file
                if w_bundle and w_bundle.primary_file
                else None
            )
            app_icon = resolve_software_icon(self.hub.get_software_profile(self.active_snapshot.software), w_file)
            if app_icon is not None:
                act_open.setIcon(app_icon)
                if act_open_tab is not None:
                    act_open_tab.setIcon(app_icon)
        is_fc = bool(self.active_snapshot and self.active_snapshot.software == "filmcraft")
        act_fc_imp = menu.addAction("Import Media into FilmCraft…") if is_fc else None
        act_fc_pub = menu.addAction("Export && Publish from FilmCraft…") if is_fc else None
        act_vup = menu.addAction("Save Version" if is_resolve else f"Version Up from v{ver:03d}")
        act_pub = menu.addAction(f"Publish from v{ver:03d}…")
        act_seed = menu.addAction("Save as Working Seed Template…")
        menu.addSeparator()
        act_copy_meta = menu.addAction("Copy Metadata")
        act_paste_meta = menu.addAction("Paste Metadata")
        act_paste_meta.setEnabled(bool(self._read_copied_metadata_payload(check_clipboard=False)))
        act_set_thumb = menu.addAction("Set Custom Thumbnail…")
        has_w_thumb = bool(
            self.active_snapshot
            and any(v.version == ver and v.custom.get("thumbnail") for v in self.active_snapshot.working_versions)
        )
        act_clear_thumb = menu.addAction("Clear Custom Thumbnail") if has_w_thumb else None
        menu.addSeparator()
        act_exp = menu.addAction("Open Version Folder in Explorer")
        act_copy = menu.addAction("Copy Primary File Path")
        menu.addSeparator()
        act_del = menu.addAction(f"Delete working/v{ver:03d}…")
        chosen = menu.exec(self.working_list.viewport().mapToGlobal(pos))
        if chosen == act_open:
            self._action_launch_working(ver)
        elif chosen == act_ql:
            self._action_quick_look()
        elif act_resolve_restore is not None and chosen == act_resolve_restore:
            self._action_restore_resolve_snapshot(ver)
        elif act_resolve_link is not None and chosen == act_resolve_link:
            self._action_change_resolve_link()
        elif act_resolve_unlink is not None and chosen == act_resolve_unlink:
            self._action_unlink_resolve_project()
        elif act_open_tab is not None and chosen == act_open_tab:
            self._action_launch_working(ver, new_tab=True)
        elif act_reaper_imp is not None and chosen == act_reaper_imp:
            self._action_open_reaper_update_dialog(initial_tab=0)
        elif act_fc_imp is not None and chosen == act_fc_imp:
            self._action_import_dialog_filmcraft(version=ver)
        elif act_fc_pub is not None and chosen == act_fc_pub:
            self._action_export_from_filmcraft(version=ver)
        elif chosen == act_vup:
            self._action_version_up_working(source_version=ver)
        elif chosen == act_pub:
            default_deliv = (
                self.selected_deliverable_path
                if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__"
                else "main"
            )
            self._publish_flow([], default_deliverable=default_deliv, default_working_version=ver)
        elif chosen == act_seed:
            self._save_working_as_seed_template(ver)
        elif chosen == act_copy_meta:
            self._action_copy_metadata()
        elif chosen == act_paste_meta:
            self._action_paste_metadata(merge=False)
        elif chosen == act_set_thumb:
            self._action_set_custom_thumbnail()
        elif act_clear_thumb is not None and chosen == act_clear_thumb:
            self._action_clear_custom_thumbnail()
        elif chosen == act_exp:
            self._action_open_in_explorer()
        elif chosen == act_copy:
            self._action_copy_selected_path()
        elif chosen == act_del:
            self._action_delete_working_version()

    def _ctx_repo_asset_tree(self, pos: QPoint) -> None:
        item = self.repo_asset_tree.itemAt(pos)
        if item is None:
            return
        copied = self._read_copied_metadata_payload(check_clipboard=False)
        if item.data(0, Qt.ItemDataRole.UserRole + 1) == "repo_category":
            cat = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
            menu = QMenu(self)
            act_ing = menu.addAction(f"+ Ingest into '{cat}/'…")
            act_cat_paste = None
            if copied and self.active_snapshot:
                act_cat_paste = menu.addAction(f"Paste Metadata to All in '{cat}/'…")
            chosen = menu.exec(self.repo_asset_tree.viewport().mapToGlobal(pos))
            if chosen == act_ing:
                self._ingest_repo_flow(existing_asset_path=None, category_prefix=cat)
            elif act_cat_paste is not None and chosen == act_cat_paste and self.active_snapshot:
                prefix = f"{cat.strip('/')}/"
                targets = [ap for ap in sorted(self.active_snapshot.repo_assets.keys()) if ap.startswith(prefix)]
                cnt = self._paste_metadata_to_repo_assets(targets, merge=False)
                if cnt:
                    self._refresh_component_triad()
                    self.show_status_message(f"✓ Pasted metadata to {cnt} asset(s) in '{cat}/'")
            return
        menu = QMenu(self)
        selected_assets = self._selected_repo_asset_paths()
        act_open_latest = menu.addAction("Open Latest Version")
        act_new_v = menu.addAction("+ Ingest New Version…")
        latest_repo_file: Optional[Path] = None
        if len(selected_assets) <= 1 and self.active_snapshot and self.active_project_root and self.active_component_path:
            ap_key = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
            asset_obj = self.active_snapshot.repo_assets.get(ap_key)
            if asset_obj and asset_obj.versions:
                latest_b = max(asset_obj.versions, key=lambda v: v.version)
                if latest_b.primary_file:
                    latest_repo_file = self.active_project_root / self.active_component_path / latest_b.primary_file
        derive_actions = self._add_derive_submenu(menu, latest_repo_file)
        act_exp = menu.addAction("Open Asset Folder in Explorer")
        menu.addSeparator()
        act_copy_meta = menu.addAction("Copy Metadata")
        paste_lbl = (
            f"Paste Metadata to {len(selected_assets)} Assets"
            if len(selected_assets) > 1
            else "Paste Metadata"
        )
        act_paste_meta = menu.addAction(paste_lbl)
        act_paste_meta.setEnabled(bool(copied))
        act_merge_meta = menu.addAction("Merge Metadata (Fill Blank / Add Custom)")
        act_merge_meta.setEnabled(bool(copied))
        menu.addSeparator()
        act_del = menu.addAction("Delete Repo Asset…")
        chosen = menu.exec(self.repo_asset_tree.viewport().mapToGlobal(pos))
        if chosen in derive_actions:
            if self.repo_asset_tree.currentItem() is not item:
                self.repo_asset_tree.setCurrentItem(item)
            self._action_derive_selected(preselected_op_id=derive_actions[chosen])
        elif chosen == act_open_latest:
            self._on_repo_asset_double_clicked(item, 0)
        elif chosen == act_new_v:
            self._action_ingest_repo_version()
        elif chosen == act_exp:
            self._action_open_in_explorer()
        elif chosen == act_copy_meta:
            self._action_copy_metadata()
        elif chosen == act_paste_meta:
            self._action_paste_metadata(merge=False)
        elif chosen == act_merge_meta:
            self._action_paste_metadata(merge=True)
        elif chosen == act_del:
            self._action_delete_repo_asset()

    def _ctx_repo_version_list(self, pos: QPoint) -> None:
        item = self.repo_version_list.itemAt(pos)
        if item is None:
            return
        ver = int(item.data(0, Qt.ItemDataRole.UserRole))
        menu = QMenu(self)
        act_open = menu.addAction(f"Open v{ver:03d} File")
        act_ql = menu.addAction("Quick Preview\tSpace")
        act_ql.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        repo_ver_file: Optional[Path] = None
        if (
            self.active_snapshot
            and self.active_project_root
            and self.active_component_path
            and self.selected_repo_asset_path
        ):
            asset_obj = self.active_snapshot.repo_assets.get(self.selected_repo_asset_path)
            if asset_obj:
                rb = next((v for v in asset_obj.versions if v.version == ver), None)
                if rb and rb.primary_file:
                    repo_ver_file = self.active_project_root / self.active_component_path / rb.primary_file
        derive_actions = self._add_derive_submenu(menu, repo_ver_file)
        act_new_v = menu.addAction("+ Ingest New Version…")
        act_exp = menu.addAction("Open Version Folder in Explorer")
        act_copy = menu.addAction("Copy File Path")
        act_set_thumb = menu.addAction("Set Custom Thumbnail…")
        has_r_thumb = bool(
            self.active_snapshot
            and self.selected_repo_asset_path
            and (self.active_snapshot.repo_assets.get(self.selected_repo_asset_path) is not None)
            and self.active_snapshot.repo_assets[self.selected_repo_asset_path].custom.get("thumbnail")
        )
        act_clear_thumb = menu.addAction("Clear Custom Thumbnail") if has_r_thumb else None
        meta_sub = menu.addMenu("Metadata")
        act_copy_meta = meta_sub.addAction("Copy Metadata")
        has_copied = bool(self._read_copied_metadata_payload(check_clipboard=False))
        act_paste_meta = meta_sub.addAction("Paste Metadata")
        act_paste_meta.setEnabled(has_copied)
        act_merge_meta = meta_sub.addAction("Merge Metadata")
        act_merge_meta.setEnabled(has_copied)
        menu.addSeparator()
        act_del = menu.addAction(f"Delete Repo v{ver:03d}…")
        chosen = menu.exec(self.repo_version_list.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen in derive_actions:
            if self.repo_version_list.currentItem() is not item:
                self.repo_version_list.setCurrentItem(item)
            self._action_derive_selected(preselected_op_id=derive_actions[chosen])
        elif chosen == act_open:
            self._on_repo_version_double_clicked(item, 0)
        elif chosen == act_ql:
            self._action_quick_look()
        elif chosen == act_new_v:
            self._action_ingest_repo_version()
        elif chosen == act_exp:
            self._action_open_in_explorer()
        elif chosen == act_copy:
            self._action_copy_selected_path()
        elif chosen == act_set_thumb:
            self._action_set_custom_thumbnail()
        elif act_clear_thumb is not None and chosen == act_clear_thumb:
            self._action_clear_custom_thumbnail()
        elif chosen == act_copy_meta:
            self._action_copy_metadata()
        elif chosen == act_paste_meta:
            self._action_paste_metadata(merge=False)
        elif chosen == act_merge_meta:
            self._action_paste_metadata(merge=True)
        elif chosen == act_del:
            self._action_delete_repo_version()

    def _ctx_published_deliverable_tree(self, pos: QPoint) -> None:
        item = self.published_deliverable_tree.itemAt(pos)
        if item is None:
            return
        if item.data(0, Qt.ItemDataRole.UserRole + 1) == "deliv_category":
            cat = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
            cmenu = QMenu(self)
            act_cat_exp = cmenu.addAction(f"Open 'published/{cat}/' in Explorer")
            if cmenu.exec(self.published_deliverable_tree.viewport().mapToGlobal(pos)) == act_cat_exp:
                if self.active_project_root and self.active_component_path:
                    folder = self.active_project_root / self.active_component_path / "published" / cat
                    if not open_folder_in_os(folder):
                        self.show_status_message(f"⚠ Folder not found: {folder}", level="warning")
            return
        menu = QMenu(self)
        act_pub = menu.addAction("+ Publish New Release…")
        act_exp = menu.addAction("Open Deliverable Folder in Explorer")
        menu.addSeparator()
        act_del = menu.addAction("Delete Deliverable…")
        chosen = menu.exec(self.published_deliverable_tree.viewport().mapToGlobal(pos))
        if chosen == act_pub:
            self._action_publish_deliverable()
        elif chosen == act_exp:
            self._action_open_in_explorer()
        elif chosen == act_del:
            self._action_delete_published_deliverable()

    def _ctx_published_version_tree(self, pos: QPoint) -> None:
        item = self.published_version_tree.itemAt(pos)
        if item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        act_open = menu.addAction("Open File") if (isinstance(data, tuple) and data[0] == "file") else None
        act_ql = menu.addAction("Quick Preview\tSpace")
        act_ql.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        pub_file: Optional[Path] = None
        pb = None
        if self.active_snapshot and self.active_project_root and self.active_component_path and isinstance(data, tuple) and len(data) >= 3:
            pdpath, pver = str(data[1]), int(data[2])
            if pdpath == "__legacy__":
                pb = next((v for v in self.active_snapshot.published_versions if v.version == pver), None)
            else:
                pd = self.active_snapshot.published_deliverables.get(pdpath)
                pb = next((v for v in pd.versions if v.version == pver), None) if pd else None
            if data[0] == "file" and len(data) > 3 and data[3]:
                pub_file = self.active_project_root / self.active_component_path / str(data[3])
            elif pb is not None:
                chosen_rel = pb.primary_file or (pb.files[0].rel_path if pb.files else "")
                if chosen_rel:
                    pub_file = self.active_project_root / self.active_component_path / chosen_rel
        derive_actions = self._add_derive_submenu(menu, pub_file)
        act_add = menu.addAction("+ Attach More Files to Release…")
        act_exp = menu.addAction("Open Release Folder in Explorer")
        act_copy = menu.addAction("Copy Path")
        act_set_thumb = menu.addAction("Set Custom Thumbnail…")
        has_p_thumb = bool(pb and pb.custom.get("thumbnail"))
        act_clear_thumb = menu.addAction("Clear Custom Thumbnail") if has_p_thumb else None
        meta_sub = menu.addMenu("Metadata")
        act_copy_meta = meta_sub.addAction("Copy Metadata")
        has_copied = bool(self._read_copied_metadata_payload(check_clipboard=False))
        act_paste_meta = meta_sub.addAction("Paste Metadata")
        act_paste_meta.setEnabled(has_copied)
        act_merge_meta = meta_sub.addAction("Merge Metadata")
        act_merge_meta.setEnabled(has_copied)
        menu.addSeparator()
        act_del = menu.addAction("Delete Published Release…")
        chosen = menu.exec(self.published_version_tree.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen in derive_actions:
            if self.published_version_tree.currentItem() is not item:
                self.published_version_tree.setCurrentItem(item)
            self._action_derive_selected(preselected_op_id=derive_actions[chosen])
        elif act_open is not None and chosen == act_open:
            self._on_published_item_double_clicked(item, 0)
        elif chosen == act_ql:
            self._action_quick_look()
        elif chosen == act_add and isinstance(data, tuple) and len(data) >= 3 and data[1] != "__legacy__":
            self._publish_flow([], default_deliverable=str(data[1]), default_target_version=int(data[2]))
        elif chosen == act_exp:
            self._action_open_in_explorer()
        elif chosen == act_copy:
            self._action_copy_selected_path()
        elif chosen == act_set_thumb:
            self._action_set_custom_thumbnail()
        elif act_clear_thumb is not None and chosen == act_clear_thumb:
            self._action_clear_custom_thumbnail()
        elif chosen == act_copy_meta:
            self._action_copy_metadata()
        elif chosen == act_paste_meta:
            self._action_paste_metadata(merge=False)
        elif chosen == act_merge_meta:
            self._action_paste_metadata(merge=True)
        elif chosen == act_del:
            self._action_delete_published_version()
