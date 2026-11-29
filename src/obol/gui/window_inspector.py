"""Inspector pane: selection helpers, context-aware actions, metadata editing, copy/paste.

Mixed into `ObolMainWindow` (see app.py); methods rely on widgets and state created there."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImage
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMessageBox,
    QTreeWidget,
    QTreeWidgetItem,
)

from obol.core.derive import list_operations
from obol.core.models import VaultStatus
from obol.core.preview import delete_custom_thumbnail_file, resolve_custom_thumbnail
from obol.core.storage import (
    load_component_snapshot,
    save_component_snapshot,
)
from obol.gui.components import (
    repolish,
)
from obol.gui.icons import APP_ICON_SENTINEL, get_icon
from obol.gui.software_icons import resolve_software_icon
from obol.gui.tokens import (
    TEXT_WHITE,
)


from obol.gui.formatting import _format_timestamp

_repolish = repolish


class InspectorMixin:
    @staticmethod
    def _format_derived_lineage(custom: dict[str, Any]) -> str:
        src = str(custom.get("derived_from") or "").strip()
        if not src:
            return ""
        op_lbl = str(custom.get("derived_op_label") or custom.get("derived_op") or "").strip()
        return f"Derived from {src} ({op_lbl})" if op_lbl else f"Derived from {src}"

    def _selected_working_version(self) -> Optional[int]:
        curr = self.working_list.currentItem()
        if curr is None:
            return None
        raw = curr.data(0, Qt.ItemDataRole.UserRole)
        return int(raw) if raw is not None else None

    def _selected_repo_version(self) -> Optional[int]:
        curr = self.repo_version_list.currentItem()
        if curr is None:
            return None
        raw = curr.data(0, Qt.ItemDataRole.UserRole)
        return int(raw) if raw is not None else None

    def _selected_published_target(self) -> Optional[tuple[str, str, int, str]]:
        curr = self.published_version_tree.currentItem()
        if curr is None:
            return None
        data = curr.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) < 3:
            return None
        kind = str(data[0])
        dpath = str(data[1])
        ver = int(data[2])
        rel_path = str(data[3]) if len(data) > 3 else ""
        return kind, dpath, ver, rel_path

    def _set_repo_fields_visible(self, visible: bool) -> None:
        for widget in (self.insp_author_edit, self.insp_source_edit, self.insp_url_container, self.insp_license_combo):
            self.meta_form.setRowVisible(widget, visible)

    def _collect_project_custom_keys(self) -> list[str]:
        keys: set[str] = set()
        snap = self.active_snapshot
        if snap is not None:
            for asset in snap.repo_assets.values():
                keys.update(str(k) for k in asset.custom.keys())
            for w in snap.working_versions:
                keys.update(str(k) for k in w.custom.keys())
            for deliv in snap.published_deliverables.values():
                for pv in deliv.versions:
                    keys.update(str(k) for k in pv.custom.keys())
        return sorted(keys)

    def _open_insp_url(self) -> None:
        url_txt = self.insp_url_edit.text().strip()
        if url_txt:
            QDesktopServices.openUrl(QUrl.fromUserInput(url_txt))

    def _clear_inspector_metadata_fields(self, suggested_keys: list[str]) -> None:
        self.insp_author_edit.clear()
        self.insp_source_edit.clear()
        self.insp_url_edit.clear()
        self.insp_license_combo.setCurrentText("")
        self.insp_tags_edit.clear()
        self.insp_comment_edit.clear()
        self.insp_custom_meta.set_data({}, suggested_keys=suggested_keys)
        self.insp_custom_meta.set_enabled_editing(False)
        self.save_meta_btn.setEnabled(False)
        self.meta_state_label.setText("")

    def _sync_inspector_to_active_tab(self) -> None:
        tab_idx = self.triad_tabs.currentIndex()
        snap = self.active_snapshot
        suggested_keys = self._collect_project_custom_keys()

        self._meta_loading = True
        self._meta_dirty = False
        self._meta_autosave_timer.stop()
        try:
            if self._selected_group_prefix:
                self._insp_target_ctx = None
                self._set_repo_fields_visible(False)
                child_count = self.group_children_list.count()
                self.insp_context_badge.setText("Group")
                self.selected_item_label.setText(f"{self._selected_group_prefix}/")
                self.insp_lineage_label.setText(f"{child_count} component(s) in group")
                self._clear_inspector_metadata_fields(suggested_keys)
                self.launch_btn.setEnabled(False)
                self.launch_btn.setText("Select a component to open")
                self.working_actions_box.setVisible(False)
                self.repo_actions_box.setVisible(False)
                self.published_actions_box.setVisible(False)
                self.repo_derive_btn.setEnabled(False)
                self.pub_derive_btn.setEnabled(False)
                self.reaper_inc_save_btn.setVisible(False)
                self.reaper_inc_save_btn.setEnabled(False)
                self.pub_from_working_btn.setEnabled(False)
                self.open_explorer_btn.setEnabled(False)
                self.copy_path_btn.setEnabled(False)
                self.delete_selected_btn.setEnabled(False)
                self.delete_selected_btn.setText("Delete Selected…")
                self.collect_media_btn.setVisible(False)
                self.reaper_update_media_btn.setVisible(False)
                self._update_metadata_save_ui()
                self._sync_inspector_preview_card()
                self._refresh_dcc_target_ui(refresh_bridges=False)
                return

            if snap is None or not self.active_project_root or not self.active_component_path:
                self._insp_target_ctx = None
                self._set_repo_fields_visible(False)
                self.insp_context_badge.setText("Idle")
                self.selected_item_label.setText("No component selected")
                self.insp_lineage_label.setText("")
                self._clear_inspector_metadata_fields(suggested_keys)
                self.launch_btn.setEnabled(False)
                self.working_actions_box.setVisible(False)
                self.repo_actions_box.setVisible(False)
                self.published_actions_box.setVisible(False)
                self.repo_derive_btn.setEnabled(False)
                self.pub_derive_btn.setEnabled(False)
                self.reaper_inc_save_btn.setVisible(False)
                self.reaper_inc_save_btn.setEnabled(False)
                self.pub_from_working_btn.setEnabled(False)
                self.open_explorer_btn.setEnabled(False)
                self.copy_path_btn.setEnabled(False)
                self.delete_selected_btn.setEnabled(False)
                self.delete_selected_btn.setText("Delete Selected…")
                self.collect_media_btn.setVisible(False)
                self.reaper_update_media_btn.setVisible(False)
                self._update_metadata_save_ui()
                self._sync_inspector_preview_card()
                self._refresh_dcc_target_ui(refresh_bridges=False)
                return

            prof = self.hub.get_software_profile(snap.software)
            latest_w = max((w.version for w in snap.working_versions), default=0)
            self.reaper_inc_save_btn.setEnabled(snap.software == "reaper")
            self.reaper_inc_save_btn.setText(f"Increment Save (→ v{latest_w + 1:03d})")
            self.open_explorer_btn.setEnabled(True)
            self.copy_path_btn.setEnabled(True)
            self._sync_software_action_visibility(snap.software)

            self.working_actions_box.setVisible(tab_idx == 0)
            self.repo_actions_box.setVisible(tab_idx == 1)
            self.published_actions_box.setVisible(tab_idx == 2)

            if tab_idx == 0:
                # Working Tab
                self._set_repo_fields_visible(False)
                self.insp_context_badge.setText("Working Version")
                self.insp_comment_label.setText("Note")
                ver = self._selected_working_version()
                bundle = next((v for v in snap.working_versions if v.version == ver), None) if ver is not None else None
                if bundle is None:
                    self._insp_target_ctx = None
                    if snap.software == "resolve":
                        rlink = snap.resolve_link
                        if rlink and rlink.project_name:
                            self.selected_item_label.setText(f"Resolve Project: {rlink.project_name}")
                            self.insp_lineage_label.setText("Live Resolve Project Library entry • No .drp snapshots yet")
                            self.launch_btn.setText("Open in Resolve")
                        else:
                            self.selected_item_label.setText("No Resolve project linked")
                            self.insp_lineage_label.setText("Link or create a Resolve project to open it consistently from Obol")
                            self.launch_btn.setText("Link & Open in Resolve")
                        self.launch_btn.setEnabled(True)
                    else:
                        self.selected_item_label.setText("No working version selected")
                        self.insp_lineage_label.setText("Click 'Version Up' or drop files to create working/v001/")
                        self.launch_btn.setEnabled(False)
                    self._clear_inspector_metadata_fields(suggested_keys)
                    self.pub_from_working_btn.setEnabled(False)
                    self.save_seed_btn.setEnabled(False)
                    self.delete_selected_btn.setEnabled(bool(self.active_component_path))
                    self.delete_selected_btn.setText("Delete Component…")
                else:
                    self._insp_target_ctx = (0, self.active_project_root, self.active_component_path, bundle.version)
                    self.selected_item_label.setText(f"{bundle.version_label}  •  {Path(bundle.primary_file).name}")
                    parent_txt = f"Branched from v{bundle.parent_version:03d}" if bundle.parent_version else "Initial version"
                    self.insp_lineage_label.setText(f"{parent_txt}  •  {_format_timestamp(bundle.created_at)}")
                    self.insp_tags_edit.setText(", ".join(bundle.tags))
                    self.insp_comment_edit.setText(bundle.comment)
                    self.insp_custom_meta.set_data(bundle.custom, suggested_keys=suggested_keys)
                    self.insp_custom_meta.set_enabled_editing(True)
                    self.save_meta_btn.setEnabled(True)
                    self.launch_btn.setEnabled(True)
                    if snap.software == "resolve":
                        self.launch_btn.setText("Open in Resolve")
                    else:
                        self.launch_btn.setText(f"Open {bundle.version_label} in {prof.display_name}")
                    self.pub_from_working_btn.setEnabled(True)
                    self.pub_from_working_btn.setText(f"Publish from {bundle.version_label}…")
                    self.save_seed_btn.setEnabled(True)
                    self.delete_selected_btn.setEnabled(True)
                    self.delete_selected_btn.setText(f"Delete {bundle.version_label}…")
                    self.meta_state_label.setText("✓ Saved" if self.hub.config.auto_save_metadata else "")

            elif tab_idx == 1:
                # Repo Assets Tab
                if self._selected_repo_category:
                    self._insp_target_ctx = None
                    self._set_repo_fields_visible(False)
                    cat = self._selected_repo_category.strip("/")
                    prefix = f"{cat}/"
                    cat_count = sum(1 for ap in snap.repo_assets if ap.startswith(prefix))
                    self.insp_context_badge.setText("Category")
                    self.selected_item_label.setText(f"repo/{cat}/")
                    self.insp_lineage_label.setText(f"{cat_count} asset(s) in category")
                    self._clear_inspector_metadata_fields(suggested_keys)
                    self.repo_new_ver_btn.setEnabled(False)
                    self.repo_derive_btn.setEnabled(False)
                    self.launch_btn.setEnabled(False)
                    self.launch_btn.setText("Select an asset version")
                    self.delete_selected_btn.setEnabled(False)
                    self.delete_selected_btn.setText("Delete Selected…")
                    self._update_metadata_save_ui()
                    self._sync_inspector_preview_card()
                    self._refresh_dcc_target_ui(refresh_bridges=False)
                    return

                self._set_repo_fields_visible(True)
                self.insp_context_badge.setText("Repo Asset")
                self.insp_comment_label.setText("Note")
                asset = snap.repo_assets.get(self.selected_repo_asset_path) if self.selected_repo_asset_path else None
                if asset is None:
                    self._insp_target_ctx = None
                    self.selected_item_label.setText("No repo asset selected")
                    self.insp_lineage_label.setText("Select or drop an asset to inspect provenance & credits")
                    self._clear_inspector_metadata_fields(suggested_keys)
                    self.repo_new_ver_btn.setEnabled(False)
                    self.repo_derive_btn.setEnabled(False)
                    self.launch_btn.setEnabled(bool(latest_w))
                    self.launch_btn.setText(f"Open Latest Working (v{latest_w:03d})" if latest_w else "Launch Working File")
                    self.delete_selected_btn.setEnabled(False)
                    self.delete_selected_btn.setText("Delete Selected…")
                else:
                    ver = self._selected_repo_version()
                    bundle = next((v for v in asset.versions if v.version == ver), None) if ver is not None else None
                    self._insp_target_ctx = (1, self.active_project_root, self.active_component_path, asset.asset_path, ver)
                    used_txt = (
                        ", ".join(f"v{u:03d}" for u in asset.used_by_working_versions)
                        if asset.used_by_working_versions
                        else "Not linked to a working version yet"
                    )
                    self.insp_author_edit.setText(asset.author)
                    self.insp_source_edit.setText(asset.source)
                    self.insp_url_edit.setText(asset.url)
                    self.insp_license_combo.setCurrentText(asset.license)
                    self.insp_tags_edit.setText(", ".join(asset.tags))
                    self.insp_custom_meta.set_data(asset.custom, suggested_keys=suggested_keys)
                    self.insp_custom_meta.set_enabled_editing(True)
                    self.repo_new_ver_btn.setEnabled(True)
                    if bundle is not None:
                        self.selected_item_label.setText(f"repo/{asset.asset_path}/{bundle.version_label}/")
                        derived_txt = self._format_derived_lineage(bundle.custom) or self._format_derived_lineage(asset.custom)
                        lineage_parts = [f"Used in working: {used_txt}"]
                        if derived_txt:
                            lineage_parts.append(derived_txt)
                        self.insp_lineage_label.setText("  •  ".join(lineage_parts))
                        self.insp_comment_edit.setText(bundle.comment)
                        self.launch_btn.setEnabled(True)
                        self.launch_btn.setText(f"Open {bundle.version_label} File")
                        can_derive = bool(bundle.primary_file and list_operations(Path(bundle.primary_file).suffix))
                        self.repo_derive_btn.setEnabled(can_derive)
                        self.repo_derive_btn.setToolTip(
                            "Convert or extract a new representation from the selected file (Ctrl+Shift+T)"
                            if can_derive
                            else "No built-in conversion operations available for this file type"
                        )
                        self.delete_selected_btn.setEnabled(True)
                        self.delete_selected_btn.setText(f"Delete {asset.name} {bundle.version_label}…")
                    else:
                        self.selected_item_label.setText(f"repo/{asset.asset_path}/ (Empty slot)")
                        self.insp_lineage_label.setText("Drop a file into the version list to populate v001")
                        self.insp_comment_edit.clear()
                        self.launch_btn.setEnabled(bool(latest_w))
                        self.launch_btn.setText(f"Open Latest Working (v{latest_w:03d})" if latest_w else "Launch Working File")
                        self.repo_derive_btn.setEnabled(False)
                        self.repo_derive_btn.setToolTip("Select a repo asset version to convert/derive")
                        self.delete_selected_btn.setEnabled(True)
                        self.delete_selected_btn.setText(f"Delete Asset '{asset.name}'…")
                    self.save_meta_btn.setEnabled(True)
                    self.meta_state_label.setText("✓ Saved" if self.hub.config.auto_save_metadata else "")

            else:
                # Published Tab
                if self._selected_deliv_category:
                    self._insp_target_ctx = None
                    self._set_repo_fields_visible(False)
                    cat = self._selected_deliv_category.strip("/")
                    prefix = f"{cat}/"
                    cat_count = sum(1 for dp in snap.published_deliverables if dp.startswith(prefix))
                    self.insp_context_badge.setText("Category")
                    self.selected_item_label.setText(f"published/{cat}/")
                    self.insp_lineage_label.setText(f"{cat_count} deliverable(s) in category")
                    self._clear_inspector_metadata_fields(suggested_keys)
                    self.pub_attach_btn.setEnabled(False)
                    self.pub_derive_btn.setEnabled(False)
                    self.launch_btn.setEnabled(False)
                    self.launch_btn.setText("Select a release to open")
                    self.delete_selected_btn.setEnabled(False)
                    self.delete_selected_btn.setText("Delete Selected…")
                    self._update_metadata_save_ui()
                    self._sync_inspector_preview_card()
                    self._refresh_dcc_target_ui(refresh_bridges=False)
                    return

                self._set_repo_fields_visible(False)
                self.insp_context_badge.setText("Published")
                self.insp_comment_label.setText("Note")
                target = self._selected_published_target()
                if target is None:
                    self._insp_target_ctx = None
                    if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__":
                        self.selected_item_label.setText(f"published/{self.selected_deliverable_path}/")
                        self.insp_lineage_label.setText("Click 'Publish…' or drop exports to create the next release")
                        self.delete_selected_btn.setEnabled(True)
                        self.delete_selected_btn.setText(f"Delete '{self.selected_deliverable_path}'…")
                    else:
                        self.selected_item_label.setText("No published release selected")
                        self.insp_lineage_label.setText("")
                        self.delete_selected_btn.setEnabled(False)
                        self.delete_selected_btn.setText("Delete Selected…")
                    self._clear_inspector_metadata_fields(suggested_keys)
                    self.pub_attach_btn.setEnabled(False)
                    self.pub_derive_btn.setEnabled(False)
                    self.launch_btn.setEnabled(bool(latest_w))
                    self.launch_btn.setText(f"Open Latest Working (v{latest_w:03d})" if latest_w else "Launch Working File")
                else:
                    kind, dpath, ver, rel_path = target
                    if dpath == "__legacy__":
                        bundle = next((v for v in snap.published_versions if v.version == ver), None)
                    else:
                        deliv = snap.published_deliverables.get(dpath)
                        bundle = next((v for v in deliv.versions if v.version == ver), None) if deliv else None

                    if bundle is None:
                        self._insp_target_ctx = None
                        self._clear_inspector_metadata_fields(suggested_keys)
                        self.pub_attach_btn.setEnabled(False)
                        self.pub_derive_btn.setEnabled(False)
                        self.delete_selected_btn.setEnabled(False)
                    else:
                        self._insp_target_ctx = (2, self.active_project_root, self.active_component_path, dpath, ver)
                        src_w = f"Source: working/v{bundle.source_working_version:03d}" if bundle.source_working_version else "Source: unspecified"
                        derived_txt = self._format_derived_lineage(bundle.custom)
                        if kind == "file" and rel_path:
                            tf = next((f for f in bundle.files if f.rel_path == rel_path), None)
                            sha_short = tf.sha256[:12] if tf and tf.sha256 else "n/a"
                            self.selected_item_label.setText(f"{rel_path}")
                            lineage_parts = [src_w, f"sha256:{sha_short}…"]
                            if derived_txt:
                                lineage_parts.append(derived_txt)
                            self.insp_lineage_label.setText("  •  ".join(lineage_parts))
                            self.launch_btn.setEnabled(True)
                            self.launch_btn.setText("Open Published File")
                        else:
                            self.selected_item_label.setText(f"{bundle.folder_rel}/ ({len(bundle.files)} files)")
                            lineage_parts = [src_w, _format_timestamp(bundle.created_at)]
                            if derived_txt:
                                lineage_parts.append(derived_txt)
                            self.insp_lineage_label.setText("  •  ".join(lineage_parts))
                            self.launch_btn.setEnabled(bool(bundle.files))
                            self.launch_btn.setText(f"Open {bundle.version_label} Primary File")
                        chosen_rel = rel_path if (kind == "file" and rel_path) else (bundle.primary_file or (bundle.files[0].rel_path if bundle.files else ""))
                        can_derive = bool(chosen_rel and list_operations(Path(chosen_rel).suffix))
                        self.pub_derive_btn.setEnabled(can_derive)
                        self.pub_derive_btn.setToolTip(
                            "Convert or extract a new representation from the selected file (Ctrl+Shift+T)"
                            if can_derive
                            else "No built-in conversion operations available for this file type"
                        )
                        self.insp_tags_edit.setText(", ".join(bundle.tags))
                        self.insp_comment_edit.setText(bundle.comment)
                        self.insp_custom_meta.set_data(bundle.custom, suggested_keys=suggested_keys)
                        self.insp_custom_meta.set_enabled_editing(True)
                        self.save_meta_btn.setEnabled(True)
                        self.pub_attach_btn.setEnabled(dpath != "__legacy__")
                        self.delete_selected_btn.setEnabled(True)
                        self.delete_selected_btn.setText(f"Delete {dpath} {bundle.version_label}…")
                        self.meta_state_label.setText("✓ Saved" if self.hub.config.auto_save_metadata else "")
        finally:
            self._meta_loading = False
            self._update_metadata_save_ui()
            self._refresh_launch_btn_icon()

        self._sync_inspector_preview_card()
        self._refresh_dcc_target_ui(refresh_bridges=False)

    def _is_vault_remote_only(self, abs_path: Path) -> bool:
        return (not abs_path.is_file()) and self.hub.get_vault_status() != VaultStatus.DISABLED

    def _preview_target_for_inspector(self) -> Optional[dict[str, Any]]:
        """Resolves preview info for the currently selected Working / Repo / Published item."""
        if self._selected_group_prefix or self._selected_repo_category or self._selected_deliv_category:
            return None
        snap = self.active_snapshot
        if snap is None or not self.active_project_root or not self.active_component_path:
            return None
        comp_dir = self.active_project_root / self.active_component_path
        tab_idx = self.triad_tabs.currentIndex()

        if tab_idx == 0:
            ver = self._selected_working_version()
            bundle = next((v for v in snap.working_versions if v.version == ver), None) if ver is not None else None
            if bundle is None or not bundle.primary_file:
                return None
            abs_path = comp_dir / bundle.primary_file
            thumb_rel = str(bundle.custom.get("thumbnail") or "")
            custom_thumb = resolve_custom_thumbnail(self.active_project_root, self.active_component_path, thumb_rel)
            extra = ""
            if snap.software == "resolve":
                rproj = str(bundle.custom.get("resolve_project") or "")
                rtimeline = str(bundle.custom.get("resolve_timeline") or "")
                extra = " · ".join(p for p in (rproj, rtimeline) if p)
            return {
                "path": abs_path,
                "custom_thumb": custom_thumb,
                "title": f"{bundle.version_label} · {abs_path.name}",
                "file_count": max(1, len(bundle.files)),
                "is_remote": self._is_vault_remote_only(abs_path),
                "extra_summary": extra,
                "can_customize": True,
                "note": bundle.comment,
                "kind_tag": "working",
                "thumb_id": f"w_v{bundle.version:03d}",
                "custom_dict": dict(bundle.custom),
                "target_key": bundle.version,
            }

        if tab_idx == 1:
            asset = snap.repo_assets.get(self.selected_repo_asset_path) if self.selected_repo_asset_path else None
            ver = self._selected_repo_version()
            if asset is None or ver is None:
                return None
            bundle = next((v for v in asset.versions if v.version == ver), None)
            if bundle is None or not bundle.primary_file:
                return None
            abs_path = comp_dir / bundle.primary_file
            thumb_rel = str(asset.custom.get("thumbnail") or "")
            custom_thumb = resolve_custom_thumbnail(self.active_project_root, self.active_component_path, thumb_rel)
            return {
                "path": abs_path,
                "custom_thumb": custom_thumb,
                "title": f"{asset.name} {bundle.version_label} · {abs_path.name}",
                "file_count": max(1, len(bundle.files)),
                "is_remote": self._is_vault_remote_only(abs_path),
                "extra_summary": "",
                "can_customize": True,
                "note": bundle.comment,
                "kind_tag": "repo",
                "thumb_id": f"r_{asset.asset_path.replace('/', '_')}",
                "custom_dict": dict(asset.custom),
                "target_key": asset.asset_path,
            }

        target = self._selected_published_target()
        if target is None:
            return None
        kind, dpath, ver, rel_path = target
        if dpath == "__legacy__":
            bundle = next((v for v in snap.published_versions if v.version == ver), None)
        else:
            deliv = snap.published_deliverables.get(dpath)
            bundle = next((v for v in deliv.versions if v.version == ver), None) if deliv else None
        if bundle is None:
            return None
        chosen_rel = rel_path if (kind == "file" and rel_path) else (bundle.primary_file or (bundle.files[0].rel_path if bundle.files else ""))
        if not chosen_rel:
            return None
        abs_path = comp_dir / chosen_rel
        thumb_rel = str(bundle.custom.get("thumbnail") or "")
        custom_thumb = resolve_custom_thumbnail(self.active_project_root, self.active_component_path, thumb_rel)
        dslug = dpath.replace("/", "_")
        return {
            "path": abs_path,
            "custom_thumb": custom_thumb,
            "title": f"{dpath} {bundle.version_label} · {abs_path.name}",
            "file_count": 1 if kind == "file" else max(1, len(bundle.files)),
            "is_remote": self._is_vault_remote_only(abs_path),
            "extra_summary": "",
            "can_customize": True,
            "note": bundle.comment,
            "kind_tag": "published",
            "thumb_id": f"p_{dslug}_v{bundle.version:03d}",
            "custom_dict": dict(bundle.custom),
            "target_key": (dpath, bundle.version),
        }

    def _sync_inspector_preview_card(self) -> None:
        if not hasattr(self, "inspector_preview_card"):
            return
        info = self._preview_target_for_inspector()
        if info is None:
            self.inspector_preview_card.set_target(None)
            return
        self.inspector_preview_card.set_target(
            info["path"],
            custom_thumb_path=info["custom_thumb"],
            title=info["title"],
            file_count=info["file_count"],
            is_remote_only=info["is_remote"],
            extra_summary=info["extra_summary"],
            can_customize=info["can_customize"],
        )

    def _action_set_custom_thumbnail(self, source: object = None) -> None:
        info = self._preview_target_for_inspector()
        if info is None or not self.active_project_root or not self.active_component_path:
            return
        src: object = source
        if src is None:
            chosen, _ = QFileDialog.getOpenFileName(
                self,
                "Choose Custom Thumbnail Image",
                str(self.active_project_root),
                "Images (*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff);;All Files (*)",
            )
            if not chosen:
                return
            src = Path(chosen)
        if not isinstance(src, (Path, QImage)):
            return
        rel_thumb = self.thumbnail_service.save_custom_thumbnail_image(
            self.active_project_root,
            self.active_component_path,
            info["thumb_id"],
            src,
        )
        if not rel_thumb:
            self.show_status_message("⚠ Could not load image for custom thumbnail", level="warning")
            return
        self._persist_custom_thumbnail_rel(info, rel_thumb)
        self.thumbnail_service.invalidate_path(info["path"])
        self.active_snapshot = load_component_snapshot(self.active_project_root, self.active_component_path)
        self._sync_inspector_preview_card()
        if hasattr(self, "_refresh_inline_thumbnails_for_active_component"):
            self._refresh_inline_thumbnails_for_active_component()
        self.show_status_message("✓ Saved custom thumbnail (synced inside .obol/)")

    def _action_clear_custom_thumbnail(self) -> None:
        info = self._preview_target_for_inspector()
        if info is None or not self.active_project_root or not self.active_component_path:
            return
        old_rel = str(info["custom_dict"].get("thumbnail") or "")
        if not old_rel:
            return
        delete_custom_thumbnail_file(self.active_project_root, self.active_component_path, old_rel)
        self._persist_custom_thumbnail_rel(info, "")
        self.thumbnail_service.invalidate_path(info["path"])
        self.active_snapshot = load_component_snapshot(self.active_project_root, self.active_component_path)
        self._sync_inspector_preview_card()
        if hasattr(self, "_refresh_inline_thumbnails_for_active_component"):
            self._refresh_inline_thumbnails_for_active_component()
        self.show_status_message("✓ Cleared custom thumbnail")

    def _persist_custom_thumbnail_rel(self, info: dict[str, Any], rel_thumb: str) -> None:
        assert self.active_project_root is not None
        custom_out = dict(info["custom_dict"])
        if rel_thumb:
            custom_out["thumbnail"] = rel_thumb
        else:
            custom_out.pop("thumbnail", None)
        kind_tag = info["kind_tag"]
        if kind_tag == "working":
            self.workspace.update_working_metadata(
                project_root=self.active_project_root,
                component_path=self.active_component_path,
                version=int(info["target_key"]),
                custom=custom_out,
                replace_custom=True,
            )
        elif kind_tag == "repo":
            self.workspace.update_repo_metadata(
                project_root=self.active_project_root,
                component_path=self.active_component_path,
                asset_path=str(info["target_key"]),
                custom=custom_out,
                replace_custom=True,
            )
        else:
            dpath, ver = info["target_key"]
            self.workspace.update_published_metadata(
                project_root=self.active_project_root,
                component_path=self.active_component_path,
                deliverable_name=str(dpath),
                version=int(ver),
                custom=custom_out,
                replace_custom=True,
            )

    def _active_triad_tree_widget(self) -> Optional[QTreeWidget]:
        tab_idx = self.triad_tabs.currentIndex()
        if tab_idx == 0:
            return self.working_list
        if tab_idx == 1:
            fw = self.focusWidget()
            if fw is self.repo_asset_tree:
                return self.repo_asset_tree
            return self.repo_version_list
        fw = self.focusWidget()
        if fw is self.published_deliverable_tree:
            return self.published_deliverable_tree
        return self.published_version_tree

    def _action_quick_look(self) -> None:
        info = self._preview_target_for_inspector()
        if info is None:
            return
        from obol.gui.preview_widgets import QuickLookDialog

        dlg = getattr(self, "_quick_look_dlg", None)
        if dlg is None:
            dlg = QuickLookDialog(self.thumbnail_service, parent=self)
            dlg.stepRequested.connect(self._step_quick_look)
            self._quick_look_dlg = dlg
        dlg.show_target(
            info["path"],
            custom_thumb_path=info["custom_thumb"],
            title=info["title"],
            is_remote_only=info["is_remote"],
            note=info["note"],
        )
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _step_quick_look(self, delta: int) -> None:
        tree = self._active_triad_tree_widget()
        if tree is None:
            return
        curr = tree.currentItem()
        if curr is None:
            return
        nxt = tree.itemBelow(curr) if delta > 0 else tree.itemAbove(curr)
        while nxt is not None and nxt.isHidden():
            nxt = tree.itemBelow(nxt) if delta > 0 else tree.itemAbove(nxt)
        if nxt is not None:
            tree.setCurrentItem(nxt)
            info = self._preview_target_for_inspector()
            dlg = getattr(self, "_quick_look_dlg", None)
            if info is not None and dlg is not None and dlg.isVisible():
                dlg.show_target(
                    info["path"],
                    custom_thumb_path=info["custom_thumb"],
                    title=info["title"],
                    is_remote_only=info["is_remote"],
                    note=info["note"],
                )

    def _launch_target_for_inspector(self) -> tuple[Optional[Any], Optional[Path]]:
        """Mirrors _action_primary_open: returns (SoftwareProfile, file) the Launch button would open."""
        snap = self.active_snapshot
        if snap is None or not self.active_project_root or not self.active_component_path:
            return None, None
        comp_dir = self.active_project_root / self.active_component_path
        tab_idx = self.triad_tabs.currentIndex()
        rel: Optional[str] = None
        if tab_idx == 1:
            asset = snap.repo_assets.get(self.selected_repo_asset_path) if self.selected_repo_asset_path else None
            ver = self._selected_repo_version()
            if asset and ver is not None:
                bundle = next((v for v in asset.versions if v.version == ver), None)
                rel = bundle.primary_file if bundle and bundle.primary_file else None
        elif tab_idx == 2:
            target = self._selected_published_target()
            if target is not None:
                kind, dpath, ver, rel_path = target
                if kind == "file" and rel_path:
                    rel = rel_path
                else:
                    deliv = snap.published_deliverables.get(dpath)
                    versions = snap.published_versions if dpath == "__legacy__" else (deliv.versions if deliv else [])
                    bundle = next((v for v in versions if v.version == ver), None)
                    rel = bundle.primary_file if bundle and bundle.primary_file else None
        if rel:
            target_file = comp_dir / rel
            return self.hub.detect_software_for_extension(target_file.suffix), target_file

        ver = self._selected_working_version()
        if ver is not None:
            w_bundle = next((v for v in snap.working_versions if v.version == ver), None)
        else:
            w_bundle = max(snap.working_versions, key=lambda v: v.version, default=None)
        w_file = comp_dir / w_bundle.primary_file if w_bundle and w_bundle.primary_file else None
        return self.hub.get_software_profile(snap.software), w_file

    def _refresh_launch_btn_icon(self) -> None:
        """Shows the target application's real icon on the Launch button (falls back to the play glyph)."""
        icon = None
        prof = None
        if self.launch_btn.isEnabled():
            try:
                prof, target = self._launch_target_for_inspector()
                icon = resolve_software_icon(prof, target) if prof is not None else None
            except Exception:
                icon = None
        if icon is not None:
            self.launch_btn.setIcon(icon)
            self.launch_btn.setIconSize(QSize(18, 18))
            self.launch_btn.setToolTip(f"Launches in {prof.display_name}" if prof else "")
        else:
            self.launch_btn.setIcon(get_icon("play", TEXT_WHITE))
            self.launch_btn.setIconSize(QSize(13, 13))
            self.launch_btn.setToolTip("")

    def _update_software_exe_hint(self, sw_key: str) -> None:
        prof = self.hub.get_software_profile(sw_key)
        if prof.executable:
            exe_p = Path(prof.executable).expanduser()
            if exe_p.is_file():
                self.sw_exe_hint_label.setText("Ready")
                self.sw_exe_hint_label.setObjectName("SuccessText")
                self.sw_exe_hint_label.setToolTip(f"Executable ready: {exe_p}")
            else:
                self.sw_exe_hint_label.setText("Missing Exe")
                self.sw_exe_hint_label.setObjectName("WarningText")
                self.sw_exe_hint_label.setToolTip(f"Missing executable: {prof.executable}")
        else:
            self.sw_exe_hint_label.setText("OS Default")
            self.sw_exe_hint_label.setObjectName("MutedText")
            self.sw_exe_hint_label.setToolTip("Uses OS default app (configure executable in Settings → Software Profiles)")
        repolish(self.sw_exe_hint_label)

    def _sync_software_action_visibility(self, sw_key: str) -> None:
        self.collect_media_btn.setVisible(sw_key in ("reaper", "filmcraft"))
        if sw_key == "filmcraft":
            self.collect_media_btn.setText("Scan && Collect External .fcproj Media")
        else:
            self.collect_media_btn.setText("Scan && Collect External .rpp Media")
        self.reaper_inc_save_btn.setVisible(sw_key == "reaper")
        self.reaper_update_media_btn.setVisible(sw_key == "reaper")

    def _on_component_software_changed(self, _idx: int) -> None:
        if not self.active_project_root or not self.active_snapshot:
            return
        sw_key = str(self.insp_software_combo.currentData() or self.insp_software_combo.currentText())
        if not sw_key or sw_key == self.active_snapshot.software:
            return
        old_key = self.active_snapshot.software
        if self.active_snapshot.working_versions:
            ans = QMessageBox.question(
                self,
                "Change Component App",
                f"Change '{self.active_component_path}' from {old_key or '(none)'} to {sw_key}?\n\n"
                "Launching, Version Up and DCC actions for this component will use the new app.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self.insp_software_combo.blockSignals(True)
                idx = self.insp_software_combo.findData(old_key)
                if idx >= 0:
                    self.insp_software_combo.setCurrentIndex(idx)
                self.insp_software_combo.blockSignals(False)
                return
        self.active_snapshot.software = sw_key
        save_component_snapshot(self.active_project_root, self.active_snapshot)
        self._update_software_exe_hint(sw_key)
        self._sync_software_action_visibility(sw_key)
        self._refresh_launch_btn_icon()

        # Update software badge (and @app icon if used) in component_tree immediately
        def _update_tree_item(item: QTreeWidgetItem) -> bool:
            if item.data(0, Qt.ItemDataRole.UserRole + 1) == "component" and item.data(0, Qt.ItemDataRole.UserRole) == self.active_component_path:
                item.setText(1, sw_key)
                if self.active_snapshot and self.active_snapshot.icon == APP_ICON_SENTINEL:
                    item.setIcon(0, self._resolve_component_tree_icon(self.active_component_path, self.active_snapshot))
                return True
            for i in range(item.childCount()):
                if _update_tree_item(item.child(i)):
                    return True
            return False

        for i in range(self.component_tree.topLevelItemCount()):
            if _update_tree_item(self.component_tree.topLevelItem(i)):
                break
        if self.active_snapshot and self.active_snapshot.icon == APP_ICON_SENTINEL:
            self._update_breadcrumb_icon(self.active_snapshot)

        self._sync_inspector_to_active_tab()
        self.show_status_message(f"✓ Bound '{self.active_component_path}' to {sw_key}")

    def _update_copy_paste_buttons(self) -> None:
        has_target = self._insp_target_ctx is not None
        self.copy_meta_btn.setEnabled(has_target)
        payload = self._read_copied_metadata_payload(check_clipboard=False)
        can_paste = bool(payload) and (
            has_target or (self.triad_tabs.currentIndex() == 1 and bool(self._selected_repo_asset_paths()))
        )
        self.paste_meta_btn.setEnabled(can_paste)
        if payload:
            src_lbl = str(payload.get("source_label") or payload.get("source_kind") or "copied item")
            self.paste_meta_btn.setToolTip(f"Paste metadata from {src_lbl} (Ctrl+Shift+V)")
        else:
            self.paste_meta_btn.setToolTip("Paste copied metadata to selected item(s) (Ctrl+Shift+V)")

    def _update_metadata_save_ui(self) -> None:
        auto_on = self.hub.config.auto_save_metadata
        has_target = self._insp_target_ctx is not None
        self._update_copy_paste_buttons()
        if not has_target:
            self.meta_state_label.setText("")
            self.save_meta_btn.setVisible(not auto_on)
            self.save_meta_btn.setEnabled(False)
            self.save_meta_btn.setObjectName("")
            _repolish(self.save_meta_btn)
            return

        if self._meta_dirty:
            self.meta_state_label.setText("● Unsaved")
            self.meta_state_label.setObjectName("MetaDirtyBadge")
            self.save_meta_btn.setText("● Save Metadata (Ctrl+S)")
            self.save_meta_btn.setObjectName("PrimaryButton" if not auto_on else "")
            self.save_meta_btn.setVisible(True)
            self.save_meta_btn.setEnabled(True)
        else:
            self.meta_state_label.setText("✓ Saved" if auto_on else "")
            self.meta_state_label.setObjectName("MetaSavedBadge")
            self.save_meta_btn.setText("Save Metadata (Ctrl+S)")
            self.save_meta_btn.setObjectName("")
            self.save_meta_btn.setVisible(not auto_on)
            self.save_meta_btn.setEnabled(True)
        _repolish(self.meta_state_label)
        _repolish(self.save_meta_btn)

    def _on_metadata_field_edited(self, *_args: object) -> None:
        if self._meta_loading or self._insp_target_ctx is None:
            return
        self._meta_dirty = True
        self._update_metadata_save_ui()
        if self.hub.config.auto_save_metadata:
            self._meta_autosave_timer.start()

    def _on_metadata_editing_finished(self) -> None:
        if self._meta_loading or not self._meta_dirty:
            return
        if self.hub.config.auto_save_metadata:
            self._meta_autosave_timer.stop()
            self._save_inspector_metadata(silent_refresh=True)

    def _on_license_activated(self, _idx: int) -> None:
        if self._meta_loading or self._insp_target_ctx is None:
            return
        self._meta_dirty = True
        self._update_metadata_save_ui()
        if self.hub.config.auto_save_metadata:
            self._meta_autosave_timer.stop()
            self._save_inspector_metadata(silent_refresh=True)

    def _on_autosave_timer_fired(self) -> None:
        if self._meta_dirty and self.hub.config.auto_save_metadata:
            self._save_inspector_metadata(silent_refresh=True)

    def _flush_pending_metadata_if_autosave(self) -> None:
        if self._meta_dirty and self.hub.config.auto_save_metadata and self._insp_target_ctx is not None:
            self._meta_autosave_timer.stop()
            self._save_inspector_metadata(silent_refresh=True, target_ctx=self._insp_target_ctx)

    def _update_active_note_in_place(self, tab_idx: int, comment: str, tags: list[str]) -> None:
        """Updates tree item note text in-place during autosave so active QLineEdit focus is preserved."""
        if tab_idx == 0:
            curr = self.working_list.currentItem()
            if curr is not None:
                note_txt = f"{comment}  [{', '.join(tags)}]" if (comment and tags) else (f"[{', '.join(tags)}]" if tags else comment)
                curr.setText(3, note_txt)
        elif tab_idx == 1:
            curr = self.repo_version_list.currentItem()
            if curr is not None:
                curr.setText(3, comment)
        elif tab_idx == 2:
            curr = self.published_version_tree.currentItem()
            if curr is not None:
                data = curr.data(0, Qt.ItemDataRole.UserRole)
                target_item = curr.parent() if (isinstance(data, tuple) and data[0] == "file" and curr.parent() is not None) else curr
                if target_item is not None:
                    target_item.setText(3, comment)

    def _save_inspector_metadata(
        self,
        silent_refresh: bool = False,
        target_ctx: Optional[tuple[Any, ...]] = None,
    ) -> None:
        ctx = target_ctx or self._insp_target_ctx
        tags = [t.strip() for t in self.insp_tags_edit.text().split(",") if t.strip()]
        comment = self.insp_comment_edit.text().strip()
        custom_data = self.insp_custom_meta.get_data(include_hidden=True)

        if ctx is None:
            if not self.active_project_root or not self.active_component_path:
                return
            tab_idx = self.triad_tabs.currentIndex()
            proot = self.active_project_root
            comp_path = self.active_component_path
        else:
            tab_idx = int(ctx[0])
            proot = ctx[1]
            comp_path = str(ctx[2])

        if not proot or not comp_path:
            return

        if tab_idx == 0:
            ver = int(ctx[3]) if (ctx is not None and len(ctx) > 3) else self._selected_working_version()
            if ver is None:
                return
            self.workspace.update_working_metadata(
                project_root=proot,
                component_path=comp_path,
                version=ver,
                comment=comment,
                tags=tags,
                custom=custom_data,
                replace_custom=True,
            )
            self._meta_dirty = False
            if silent_refresh:
                self._update_active_note_in_place(0, comment, tags)
                self._update_metadata_save_ui()
            else:
                self._refresh_component_triad()
                self.show_status_message(f"✓ Saved metadata for working/v{ver:03d}")
            return

        if tab_idx == 1:
            asset_path = str(ctx[3]) if (ctx is not None and len(ctx) > 3) else self.selected_repo_asset_path
            if not asset_path:
                return
            ver = ctx[4] if (ctx is not None and len(ctx) > 4) else self._selected_repo_version()
            self.workspace.update_repo_metadata(
                project_root=proot,
                component_path=comp_path,
                asset_path=asset_path,
                author=self.insp_author_edit.text().strip(),
                source_info=self.insp_source_edit.text().strip(),
                url=self.insp_url_edit.text().strip(),
                license_info=self.insp_license_combo.currentText().strip(),
                tags=tags,
                comment=comment,
                version=ver,
                custom=custom_data,
                replace_custom=True,
            )
            self._meta_dirty = False
            if silent_refresh:
                self._update_active_note_in_place(1, comment, tags)
                self._update_metadata_save_ui()
            else:
                self._refresh_component_triad()
                self.show_status_message(f"✓ Saved metadata for repo/{asset_path}")
            return

        if ctx is not None and len(ctx) >= 5:
            dpath = str(ctx[3])
            ver = int(ctx[4])
        else:
            target = self._selected_published_target()
            if target is None:
                return
            _, dpath, ver, _ = target
        self.workspace.update_published_metadata(
            project_root=proot,
            component_path=comp_path,
            deliverable_name=dpath,
            version=ver,
            comment=comment,
            tags=tags,
            custom=custom_data,
            replace_custom=True,
        )
        self._meta_dirty = False
        if silent_refresh:
            self._update_active_note_in_place(2, comment, tags)
            self._update_metadata_save_ui()
        else:
            self._refresh_component_triad()
            self.show_status_message(f"✓ Saved metadata for published/{dpath}/v{ver:03d}")

    def _selected_repo_asset_paths(self) -> list[str]:
        out: list[str] = []
        for it in self.repo_asset_tree.selectedItems():
            if it.data(0, Qt.ItemDataRole.UserRole + 1) == "repo_asset":
                ap = str(it.data(0, Qt.ItemDataRole.UserRole) or "")
                if ap and ap not in out:
                    out.append(ap)
        if not out and self.selected_repo_asset_path:
            out.append(self.selected_repo_asset_path)
        return out

    def _build_current_metadata_payload(self) -> Optional[dict[str, Any]]:
        if self._insp_target_ctx is None:
            return None
        tab_idx = int(self._insp_target_ctx[0])
        tags = [t.strip() for t in self.insp_tags_edit.text().split(",") if t.strip()]
        comment = self.insp_comment_edit.text().strip()
        custom_visible = self.insp_custom_meta.get_data(include_hidden=False)
        if tab_idx == 1:
            asset_path = str(self._insp_target_ctx[3])
            return {
                "obol_metadata_v1": True,
                "source_kind": "repo",
                "source_label": f"repo/{asset_path}",
                "author": self.insp_author_edit.text().strip(),
                "source": self.insp_source_edit.text().strip(),
                "url": self.insp_url_edit.text().strip(),
                "license": self.insp_license_combo.currentText().strip(),
                "tags": tags,
                "comment": comment,
                "custom": custom_visible,
            }
        if tab_idx == 0:
            ver = int(self._insp_target_ctx[3])
            return {
                "obol_metadata_v1": True,
                "source_kind": "working",
                "source_label": f"working/v{ver:03d}",
                "tags": tags,
                "comment": comment,
                "custom": custom_visible,
            }
        dpath = str(self._insp_target_ctx[3])
        ver = int(self._insp_target_ctx[4])
        return {
            "obol_metadata_v1": True,
            "source_kind": "published",
            "source_label": f"published/{dpath}/v{ver:03d}",
            "tags": tags,
            "comment": comment,
            "custom": custom_visible,
        }

    def _read_copied_metadata_payload(self, check_clipboard: bool = True) -> Optional[dict[str, Any]]:
        if self._copied_metadata is not None:
            return self._copied_metadata
        if not check_clipboard:
            return None
        cb = QApplication.clipboard()
        if cb is None:
            return None
        raw = cb.text().strip()
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("obol_metadata_v1"):
                    return parsed
            except Exception:
                return None
        return None

    def _action_copy_metadata(self) -> None:
        payload = self._build_current_metadata_payload()
        if payload is None:
            return
        self._copied_metadata = payload
        cb = QApplication.clipboard()
        if cb is not None and QApplication.platformName() != "offscreen":
            cb.setText(json.dumps(payload, ensure_ascii=False))
        self._update_copy_paste_buttons()
        self.show_status_message(f"✓ Copied metadata from {payload['source_label']}")

    def _paste_metadata_to_repo_assets(self, asset_paths: list[str], merge: bool = False) -> int:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return 0
        payload = self._read_copied_metadata_payload()
        if not payload:
            return 0
        count = 0
        for apath in asset_paths:
            asset = self.active_snapshot.repo_assets.get(apath)
            if asset is None:
                continue
            author_val: Optional[str] = None
            source_val: Optional[str] = None
            url_val: Optional[str] = None
            license_val: Optional[str] = None
            if "author" in payload:
                cand = str(payload.get("author") or "")
                if not merge or not asset.author:
                    author_val = cand
            if "source" in payload:
                cand = str(payload.get("source") or "")
                if not merge or not asset.source:
                    source_val = cand
            if "url" in payload:
                cand = str(payload.get("url") or "")
                if not merge or not asset.url:
                    url_val = cand
            if "license" in payload:
                cand = str(payload.get("license") or "")
                if not merge or not asset.license or asset.license == "Unspecified":
                    license_val = cand

            new_tags = list(asset.tags)
            if isinstance(payload.get("tags"), list):
                p_tags = [str(t).strip() for t in payload["tags"] if str(t).strip()]
                if merge:
                    for t in p_tags:
                        if t not in new_tags:
                            new_tags.append(t)
                else:
                    new_tags = p_tags

            p_custom = {str(k): v for k, v in dict(payload.get("custom") or {}).items() if str(k).strip()}
            if merge:
                merged_custom = dict(asset.custom)
                merged_custom.update(p_custom)
                custom_val = merged_custom
                replace_custom = False
            else:
                custom_val = dict(p_custom)
                for preserved_key in ("thumbnail", "derived_from_sha256", "derived_op_label"):
                    if preserved_key in asset.custom:
                        custom_val[preserved_key] = asset.custom[preserved_key]
                replace_custom = True

            self.workspace.update_repo_metadata(
                project_root=self.active_project_root,
                component_path=self.active_component_path,
                asset_path=apath,
                author=author_val,
                source_info=source_val,
                url=url_val,
                license_info=license_val,
                tags=new_tags,
                custom=custom_val,
                replace_custom=replace_custom,
            )
            count += 1
        return count

    def _action_paste_metadata(self, merge: bool = False) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        payload = self._read_copied_metadata_payload()
        if not payload:
            self.show_status_message("Copy metadata from an item first (Ctrl+Shift+C)")
            return

        tab_idx = self.triad_tabs.currentIndex()
        if tab_idx == 1:
            selected_assets = self._selected_repo_asset_paths()
            if len(selected_assets) > 1 or (len(selected_assets) == 1 and self._insp_target_ctx is None):
                cnt = self._paste_metadata_to_repo_assets(selected_assets, merge=merge)
                if cnt:
                    self._refresh_component_triad()
                    self.show_status_message(f"✓ Pasted metadata to {cnt} repo asset(s)")
                return

        if self._insp_target_ctx is None:
            return

        if tab_idx == 1:
            cnt = self._paste_metadata_to_repo_assets([str(self._insp_target_ctx[3])], merge=merge)
            if cnt:
                self._refresh_component_triad()
                self.show_status_message(f"✓ Pasted metadata from {payload.get('source_label', 'clipboard')}")
            return

        # Working (tab 0) or Published (tab 2)
        p_tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
        p_comment = str(payload.get("comment") or "").strip()
        p_custom = {str(k): v for k, v in dict(payload.get("custom") or {}).items() if str(k).strip()}

        if tab_idx == 0:
            ver = int(self._insp_target_ctx[3])
            bundle = next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
            if bundle is None:
                return
            tags = list(bundle.tags) if merge else p_tags
            if merge:
                for t in p_tags:
                    if t not in tags:
                        tags.append(t)
            custom_out = dict(bundle.custom) if merge else {}
            for preserved_key in ("seed_template", "thumbnail"):
                if preserved_key in bundle.custom:
                    custom_out[preserved_key] = bundle.custom[preserved_key]
            custom_out.update(p_custom)
            comment_out = bundle.comment if (merge and bundle.comment) else (p_comment or bundle.comment)
            self.workspace.update_working_metadata(
                project_root=self.active_project_root,
                component_path=self.active_component_path,
                version=ver,
                comment=comment_out,
                tags=tags,
                custom=custom_out,
                replace_custom=True,
            )
            self._refresh_component_triad()
            self.show_status_message(f"✓ Pasted metadata to working/v{ver:03d}")
            return

        dpath = str(self._insp_target_ctx[3])
        ver = int(self._insp_target_ctx[4])
        if dpath == "__legacy__":
            bundle = next((v for v in self.active_snapshot.published_versions if v.version == ver), None)
        else:
            deliv = self.active_snapshot.published_deliverables.get(dpath)
            bundle = next((v for v in deliv.versions if v.version == ver), None) if deliv else None
        if bundle is None:
            return
        tags = list(bundle.tags) if merge else p_tags
        if merge:
            for t in p_tags:
                if t not in tags:
                    tags.append(t)
        custom_out = dict(bundle.custom) if merge else {}
        for preserved_key in ("thumbnail", "derived_from_sha256", "derived_op_label"):
            if preserved_key in bundle.custom:
                custom_out[preserved_key] = bundle.custom[preserved_key]
        custom_out.update(p_custom)
        comment_out = bundle.comment if (merge and bundle.comment) else (p_comment or bundle.comment)
        self.workspace.update_published_metadata(
            project_root=self.active_project_root,
            component_path=self.active_component_path,
            deliverable_name=dpath,
            version=ver,
            comment=comment_out,
            tags=tags,
            custom=custom_out,
            replace_custom=True,
        )
        self._refresh_component_triad()
        self.show_status_message(f"✓ Pasted metadata to published/{dpath}/v{ver:03d}")
