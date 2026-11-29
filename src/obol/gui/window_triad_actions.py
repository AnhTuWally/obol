"""Triad workflow actions: components, version up, ingest, slots, publish, launch, open/delete.

Mixed into `ObolMainWindow` (see app.py); methods rely on widgets and state created there."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QMessageBox,
    QTreeWidgetItem,
)

from obol.core.derive import (
    DeriveSource,
    execute_derive,
    list_operations,
    resolve_source_from_snapshot,
)
from obol.gui.components import (
    confirm_destructive_action,
    open_folder_in_os,
    run_with_busy_state,
)
from obol.gui.derive_dialog import DeriveRepresentationDialog
from obol.gui.dialogs import (
    AddComponentDialog,
    IngestWorkingDialog,
    NewSlotDialog,
    PublishDeliverableDialog,
    SaveSeedTemplateDialog,
    SmartIngestDialog,
)
from obol.gui.drop_widgets import expand_dropped_paths



_open_folder_in_os = open_folder_in_os


class TriadActionsMixin:
    def _prompt_add_component(self, prefix_override: Optional[str] = None) -> None:
        if not self.active_project_root:
            return
        initial_prefix = prefix_override if prefix_override is not None else self._selected_group_prefix
        dlg = AddComponentDialog(
            self,
            self.hub,
            initial_prefix=initial_prefix,
            project_root=self.active_project_root,
        )
        if dlg.exec() == AddComponentDialog.DialogCode.Accepted:
            vals = dlg.get_values()
            cpath = str(vals["component_path"])
            seed_override = vals.get("seed_override")
            project_root = self.active_project_root

            def _work() -> None:
                self.workspace.create_component(
                    project_root=project_root,
                    component_path=cpath,
                    task_template=str(vals["task_template"]),
                    software_override=str(vals["software_override"]),
                    seed_initial_working=bool(vals["seed_initial_working"]),
                    seed_override=str(seed_override) if seed_override else None,
                    icon=str(vals.get("icon") or ""),
                    color=str(vals.get("color") or ""),
                )

            def _done(_res: Any) -> None:
                self.active_component_path = cpath
                self._load_active_project()
                self.show_status_message(f"✓ Created component '{cpath}'")
                if self.active_snapshot is not None and self.active_snapshot.software == "resolve":
                    self._offer_open_in_resolve(cpath)

            self._run_long_op(_work, _done, busy=f"Creating component '{cpath}'…", error_title="Create Component Failed")

    def _offer_open_in_resolve(self, cpath: str) -> None:
        """A new Resolve component offers "Open in Resolve now" (W2: links, launches and opens in one go)."""
        if QApplication.platformName() == "offscreen":
            return  # headless runs never block on a question box
        ans = QMessageBox.question(
            self,
            "Open in Resolve",
            f"Created '{cpath}'. Open in Resolve now?\n\n"
            "Obol creates the Resolve project, launches Resolve and opens it.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._action_open_resolve_project()

    def _action_version_up_working(self, source_version: Optional[int] = None) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        if self.active_snapshot and self.active_snapshot.software == "resolve":
            self._action_resolve_save_version()
            return
        self._flush_pending_metadata_if_autosave()
        src_v = source_version if source_version is not None else self._selected_working_version()
        project_root, comp = self.active_project_root, self.active_component_path

        def _work() -> Any:
            return self.workspace.version_up_working(project_root, comp, comment="", source_version=src_v)

        def _done(bundle: Any) -> None:
            self._refresh_component_triad()
            for i in range(self.working_list.topLevelItemCount()):
                it = self.working_list.topLevelItem(i)
                if it.data(0, Qt.ItemDataRole.UserRole) == bundle.version:
                    self.working_list.setCurrentItem(it)
                    break
            self.show_status_message(f"✓ Created working/{bundle.version_label}")

        self._run_long_op(_work, _done, busy="Creating next working version…", error_title="Version Up Failed")

    def _action_attach_to_selected_release(self) -> None:
        target = self._selected_published_target()
        if target is not None and target[1] != "__legacy__":
            self._publish_flow([], default_deliverable=target[1], default_target_version=target[2])
        else:
            self._action_publish_deliverable()

    def _resolve_selected_derive_source(self) -> Optional[DeriveSource]:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return None
        if self._selected_group_prefix or self._selected_repo_category or self._selected_deliv_category:
            return None
        tab_idx = self.triad_tabs.currentIndex()
        if tab_idx == 1:
            if not self.selected_repo_asset_path:
                return None
            ver = self._selected_repo_version()
            try:
                return resolve_source_from_snapshot(
                    self.active_project_root,
                    self.active_component_path,
                    self.active_snapshot,
                    kind="repo",
                    asset_path=self.selected_repo_asset_path,
                    version=ver,
                )
            except Exception:
                return None
        if tab_idx == 2:
            target = self._selected_published_target()
            if target is None:
                return None
            kind, dpath, ver, rel_path = target
            try:
                return resolve_source_from_snapshot(
                    self.active_project_root,
                    self.active_component_path,
                    self.active_snapshot,
                    kind="published",
                    deliverable_path=dpath,
                    version=ver,
                    rel_path=rel_path if kind == "file" else "",
                )
            except Exception:
                return None
        return None

    def _action_derive_selected(self, preselected_op_id: str = "") -> None:
        source = self._resolve_selected_derive_source()
        if source is None:
            self.show_status_message("Select a Repo Asset or Published file to convert/derive", level="warning")
            return
        ops = list_operations(source.abs_path.suffix)
        if not ops:
            ext_label = source.abs_path.suffix or "this file type"
            self.show_status_message(f"No built-in conversions available for {ext_label}", level="warning")
            return
        dlg = DeriveRepresentationDialog(
            self,
            self.hub,
            self.workspace,
            source,
            preselected_op_id=preselected_op_id,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        op = dlg.selected_operation()
        opts = dlg.selected_options()
        dest = dlg.build_destination()

        def _work(progress: Callable[[str], None]) -> Any:
            return execute_derive(
                self.workspace,
                source,
                op,
                dest,
                options=opts,
                progress_cb=progress,
            )

        def _done(result: Any) -> None:
            self.thumbnail_service.invalidate_path(result.output_abs_path)
            if result.destination.component_path == self.active_component_path:
                if result.destination.mode == "repo" and result.asset_path:
                    self.selected_repo_asset_path = result.asset_path
                    self.triad_tabs.setCurrentIndex(1)
                elif result.deliverable_path:
                    self.selected_deliverable_path = result.deliverable_path
                    self.triad_tabs.setCurrentIndex(2)
            self._refresh_component_triad()
            self.show_status_message(f"✓ Derived {result.destination.component_path}/{result.output_rel_path}")

        self._run_long_op(
            _work,
            _done,
            busy=f"Running {op.label}…",
            error_title="Convert / Derive Failed",
            with_progress=True,
        )

    def _action_context_ingest(self) -> None:
        idx = self.triad_tabs.currentIndex()
        if idx == 0:
            self._action_ingest_working_file()
        elif idx == 1:
            self._action_ingest_repo_file()
        else:
            self._action_publish_deliverable()

    def _action_ingest_working_file(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        files, _ = QFileDialog.getOpenFileNames(self, "Select Working File(s) to Ingest into working/")
        if not files:
            return
        self._ingest_working_flow([Path(f) for f in files], allow_fast_drop=False)

    def _handle_working_drop(self, paths: list[Path], _target_item: object) -> None:
        self._ingest_working_flow(paths, allow_fast_drop=True)

    def _ingest_working_flow(self, source_paths: list[Path], allow_fast_drop: bool = False) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        if not source_paths:
            return
        project_root, comp = self.active_project_root, self.active_component_path

        def _done(bundle: Any) -> None:
            self._refresh_component_triad()
            self.show_status_message(f"✓ Ingested working/{bundle.version_label}")

        if allow_fast_drop and self.hub.config.fast_drop:
            self._run_long_op(
                lambda: self.workspace.ingest_working_files(
                    project_root=project_root, component_path=comp, source_paths=source_paths
                ),
                _done,
                busy=f"Ingesting {len(source_paths)} item(s) into working/…",
                error_title="Ingest Failed",
            )
            return

        next_v = max((v.version for v in self.active_snapshot.working_versions), default=0) + 1
        comp_leaf = self.active_component_path.split("/")[-1]
        dlg = IngestWorkingDialog(self, source_paths=source_paths, component_leaf=comp_leaf, next_version_num=next_v)
        if dlg.exec() == IngestWorkingDialog.DialogCode.Accepted:
            vals = dlg.get_values()
            self._run_long_op(
                lambda: self.workspace.ingest_working_files(
                    project_root=project_root,
                    component_path=comp,
                    source_paths=source_paths,
                    comment=str(vals["comment"]),
                    tags=list(vals["tags"]),  # type: ignore[arg-type]
                    copy_mode=str(vals["copy_mode"]),
                    rename_to_convention=bool(vals["rename_to_convention"]),
                    custom=dict(vals.get("custom") or {}),  # type: ignore[arg-type]
                ),
                _done,
                busy=f"Ingesting {len(source_paths)} item(s) into working/…",
                error_title="Ingest Failed",
            )

    def _action_new_repo_asset(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        dlg = NewSlotDialog(
            self,
            title="New Repo Asset",
            prompt="Asset name, optionally with a category (e.g. 'lead_vocal' or 'audio/lead_vocal'):",
            root_label="repo",
            existing=list(self.active_snapshot.repo_assets.keys()) if self.active_snapshot else [],
            placeholder="audio/lead_vocal",
        )
        if dlg.exec() == NewSlotDialog.DialogCode.Accepted:
            asset = self.workspace.create_repo_asset(
                self.active_project_root,
                self.active_component_path,
                asset_path=dlg.normalized_name(),
            )
            self.selected_repo_asset_path = asset.asset_path
            self._refresh_component_triad()
            self.show_status_message(f"✓ Created repo/{asset.asset_path}/")

    def _action_new_deliverable(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        dlg = NewSlotDialog(
            self,
            title="New Deliverable",
            prompt="Deliverable name (e.g. 'main', 'stems', 'midi_pack'):",
            root_label="published",
            existing=list(self.active_snapshot.published_deliverables.keys()) if self.active_snapshot else [],
            placeholder="stems",
        )
        if dlg.exec() == NewSlotDialog.DialogCode.Accepted:
            deliv = self.workspace.create_published_deliverable(
                self.active_project_root,
                self.active_component_path,
                deliverable_name=dlg.normalized_name(),
            )
            self.selected_deliverable_path = deliv.deliverable_path
            self._refresh_component_triad()
            self.show_status_message(f"✓ Created deliverable published/{deliv.deliverable_path}/")

    def _action_ingest_repo_file(self) -> None:
        self._ingest_repo_flow(existing_asset_path=None, allow_fast_drop=False)

    def _action_ingest_repo_version(self) -> None:
        if not self.selected_repo_asset_path:
            self._ingest_repo_flow(existing_asset_path=None, allow_fast_drop=False)
        else:
            self._ingest_repo_flow(existing_asset_path=self.selected_repo_asset_path, allow_fast_drop=False)

    def _handle_repo_tree_drop(self, paths: list[Path], target_item: object) -> None:
        target_asset: Optional[str] = None
        category_prefix: Optional[str] = None
        if isinstance(target_item, QTreeWidgetItem):
            kind = target_item.data(0, Qt.ItemDataRole.UserRole + 1)
            raw = target_item.data(0, Qt.ItemDataRole.UserRole)
            if kind == "repo_category" and raw:
                category_prefix = str(raw)
            elif raw:
                target_asset = str(raw)
        self._ingest_repo_flow(
            existing_asset_path=target_asset,
            source_paths=paths,
            category_prefix=category_prefix,
            allow_fast_drop=True,
        )

    def _handle_repo_version_drop(self, paths: list[Path], _target_item: object) -> None:
        target_asset = self.selected_repo_asset_path or None
        self._ingest_repo_flow(existing_asset_path=target_asset, source_paths=paths, allow_fast_drop=True)

    def _ingest_repo_flow(
        self,
        existing_asset_path: Optional[str],
        source_paths: Optional[list[Path]] = None,
        category_prefix: Optional[str] = None,
        allow_fast_drop: bool = False,
    ) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        if source_paths is None:
            title = (
                f"Select File(s) for a New Version of '{existing_asset_path}'"
                if existing_asset_path
                else "Select File(s) to Ingest into repo/"
            )
            files, _ = QFileDialog.getOpenFileNames(self, title)
            if not files:
                return
            resolved_paths = [Path(f) for f in files]
        else:
            resolved_paths = expand_dropped_paths(source_paths)
            if not resolved_paths:
                self.show_status_message("⚠ Nothing to ingest — no files found in the dropped item(s)", level="warning")
                return

        def _suggest_for_file(sf: Path) -> str:
            auto_path, _, slug = self.workspace._auto_route_repo_asset_path(
                self.active_snapshot, sf, explicit_asset_path=existing_asset_path
            )
            if not existing_asset_path and category_prefix:
                return f"{category_prefix.strip('/')}/{slug}"
            return auto_path

        project_root, comp = self.active_project_root, self.active_component_path

        def _repo_done(result: tuple[int, str]) -> None:
            count, last_asset = result
            if last_asset:
                self.selected_repo_asset_path = last_asset
            self._refresh_component_triad()
            if count:
                self.show_status_message(f"✓ Ingested {count} file(s) into repo/")

        if allow_fast_drop and self.hub.config.fast_drop:
            jobs = [(src_path, _suggest_for_file(src_path)) for src_path in resolved_paths]

            def _fast_work(progress: Callable[[str], None]) -> tuple[int, str]:
                last = ""
                for i, (src_path, suggested_path) in enumerate(jobs, 1):
                    progress(f"Ingesting {i}/{len(jobs)}: {src_path.name}…")
                    asset, _ = self.workspace.ingest_repo_asset(
                        project_root=project_root,
                        component_path=comp,
                        source_file=src_path,
                        asset_path=suggested_path,
                    )
                    last = asset.asset_path
                return len(jobs), last

            self._run_long_op(
                _fast_work, _repo_done, busy="Ingesting into repo/…", error_title="Repo Ingest Failed", with_progress=True
            )
            return

        suggested_list = [_suggest_for_file(p) for p in resolved_paths]
        suggested_path = (
            suggested_list[0]
            if suggested_list
            else (existing_asset_path or (f"{category_prefix}/" if category_prefix else ""))
        )
        existing_asset = self.active_snapshot.repo_assets.get(suggested_path)
        next_v = f"v{(existing_asset.latest_version + 1) if existing_asset else 1:03d}"
        categories = sorted(
            set(self.active_snapshot.repo_routes.keys())
            | {a.category for a in self.active_snapshot.repo_assets.values() if a.category}
        )
        existing_map = {k: v.latest_version for k, v in self.active_snapshot.repo_assets.items()}

        dlg = SmartIngestDialog(
            self,
            source_file=resolved_paths[0] if resolved_paths else None,
            suggested_asset_path=suggested_path,
            target_version_label=next_v,
            default_author=existing_asset.author if existing_asset else self.hub.config.author_name,
            source_files=resolved_paths or None,
            categories=categories,
            existing_assets=existing_map,
            lock_asset_name=bool(existing_asset_path),
            suggested_paths=suggested_list or None,
            default_url=existing_asset.url if existing_asset else "",
            default_custom=dict(existing_asset.custom) if existing_asset else None,
            copied_metadata=self._read_copied_metadata_payload(check_clipboard=False),
            suggested_custom_keys=self._collect_project_custom_keys(),
        )
        if dlg.exec() == SmartIngestDialog.DialogCode.Accepted:
            entries = [e for e in dlg.get_batch_entries() if e.get("source_file")]

            def _work(progress: Callable[[str], None]) -> tuple[int, str]:
                last = ""
                for i, entry in enumerate(entries, 1):
                    src = Path(entry["source_file"])  # type: ignore[arg-type]
                    progress(f"Ingesting {i}/{len(entries)}: {src.name}…")
                    asset, _ = self.workspace.ingest_repo_asset(
                        project_root=project_root,
                        component_path=comp,
                        source_file=src,
                        asset_path=str(entry["asset_path"]),
                        author=str(entry["author"]),
                        source_info=str(entry["source_info"]),
                        url=str(entry.get("url", "")),
                        license_info=str(entry["license_info"]),
                        tags=list(entry["tags"]),  # type: ignore[arg-type]
                        comment=str(entry["comment"]),
                        custom=dict(entry.get("custom") or {}),  # type: ignore[arg-type]
                    )
                    last = asset.asset_path
                return len(entries), last

            self._run_long_op(_work, _repo_done, busy="Ingesting into repo/…", error_title="Repo Ingest Failed", with_progress=True)

    def _action_publish_deliverable(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        default_deliv = self.selected_deliverable_path if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__" else "main"
        files, _ = QFileDialog.getOpenFileNames(self, f"Select File(s) to Publish to {default_deliv}/")
        if not files:
            return
        self._publish_flow([Path(f) for f in files], default_deliverable=default_deliv, allow_fast_drop=False)

    def _action_publish_from_selected_working(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        selected_w = self._selected_working_version()
        default_deliv = self.selected_deliverable_path if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__" else "main"
        self._publish_flow(
            [],
            default_deliverable=default_deliv,
            default_working_version=selected_w,
            allow_fast_drop=False,
        )

    def _handle_published_deliverable_drop(self, paths: list[Path], target_item: object) -> None:
        default_deliv = "main"
        if isinstance(target_item, QTreeWidgetItem):
            if target_item.data(0, Qt.ItemDataRole.UserRole + 1) != "deliv_category":
                raw = str(target_item.data(0, Qt.ItemDataRole.UserRole) or "")
                if raw and raw != "__legacy__":
                    default_deliv = raw
        files = expand_dropped_paths(paths)
        if not files:
            self.show_status_message("⚠ Nothing to publish — no files found in the dropped item(s)", level="warning")
            return
        self._publish_flow(files, default_deliverable=default_deliv, allow_fast_drop=True)

    def _handle_published_version_drop(self, paths: list[Path], target_item: object) -> None:
        default_deliv = (
            self.selected_deliverable_path
            if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__"
            else "main"
        )
        target_ver: Optional[int] = None
        if isinstance(target_item, QTreeWidgetItem):
            data = target_item.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(data, tuple) and len(data) >= 3 and data[1] != "__legacy__":
                default_deliv = str(data[1])
                target_ver = int(data[2])
        files = expand_dropped_paths(paths)
        if not files:
            self.show_status_message("⚠ Nothing to publish — no files found in the dropped item(s)", level="warning")
            return
        self._publish_flow(
            files,
            default_deliverable=default_deliv,
            default_target_version=target_ver,
            allow_fast_drop=True,
        )

    def _publish_flow(
        self,
        source_files: list[Path],
        default_deliverable: str = "main",
        default_working_version: Optional[int] = None,
        default_target_version: Optional[int] = None,
        allow_fast_drop: bool = False,
    ) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return

        if allow_fast_drop and self.hub.config.fast_drop:
            if not source_files:
                return
            deliv_path = self.workspace.normalize_deliverable_name(default_deliverable)
            project_root, comp = self.active_project_root, self.active_component_path

            def _fast_done(bundle: Any) -> None:
                self.selected_deliverable_path = deliv_path
                self._refresh_component_triad()
                self.show_status_message(f"✓ Published {deliv_path}/{bundle.version_label}")

            self._run_long_op(
                lambda: self.workspace.publish_version(
                    project_root=project_root,
                    component_path=comp,
                    source_files=source_files,
                    source_working_version=default_working_version,
                    deliverable_name=deliv_path,
                    target_version=default_target_version,
                ),
                _fast_done,
                busy=f"Publishing {len(source_files)} file(s) to {deliv_path}/…",
                error_title="Publish Failed",
            )
            return

        working_vers = [w.version for w in self.active_snapshot.working_versions]
        existing_delivs = {
            k: [v.version for v in d.versions]
            for k, d in self.active_snapshot.published_deliverables.items()
        }
        tt = self.hub.template_manager.get_task_template(self.active_snapshot.task_template)
        comp_leaf = self.active_component_path.split("/")[-1]
        dlg = PublishDeliverableDialog(
            self,
            initial_files=source_files,
            component_leaf=comp_leaf,
            working_versions=working_vers,
            existing_deliverables=existing_delivs,
            publish_formats=tt.publish_formats,
            default_deliverable=default_deliverable,
            default_working_version=default_working_version,
            default_target_version=default_target_version,
            software=self.active_snapshot.software,
        )
        if dlg.exec() == PublishDeliverableDialog.DialogCode.Accepted:
            vals = dlg.get_values()
            deliv_name = str(vals["deliverable_name"])
            project_root, comp = self.active_project_root, self.active_component_path

            def _done(bundle: Any) -> None:
                self.selected_deliverable_path = deliv_name
                self._refresh_component_triad()
                self.show_status_message(f"✓ Published {deliv_name}/{bundle.version_label}")

            self._run_long_op(
                lambda: self.workspace.publish_version(
                    project_root=project_root,
                    component_path=comp,
                    source_working_version=int(vals["source_working_version"]),
                    comment=str(vals["comment"]),
                    tags=list(vals["tags"]),  # type: ignore[arg-type]
                    deliverable_name=deliv_name,
                    publish_items=list(vals["publish_items"]),  # type: ignore[arg-type]
                    target_version=vals["target_version"],  # type: ignore[arg-type]
                    keep_original_names=bool(vals["keep_original_names"]),
                    custom=dict(vals.get("custom") or {}),  # type: ignore[arg-type]
                ),
                _done,
                busy=f"Publishing to {deliv_name}/…",
                error_title="Publish Failed",
            )

    def _action_open_publish_export_folder(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        deliv = (
            self.selected_deliverable_path
            if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__"
            else "main"
        )
        deliv_path, ver_num, export_dir = self.workspace.prepare_publish_export_folder(
            self.active_project_root,
            self.active_component_path,
            deliverable_name=deliv,
        )
        self.selected_deliverable_path = deliv_path
        if open_folder_in_os(export_dir):
            self.show_status_message(
                f"Opened export folder {deliv_path}/v{ver_num:03d}/ — click '② Register Exports' after rendering"
            )
        else:
            QMessageBox.information(
                self,
                "Export Folder Ready",
                f"Export multiple file types into:\n{export_dir}\n\nThen click '② Register Exports' to register published/{deliv_path}/v{ver_num:03d}/.",
            )

    def _action_sync_published_folder(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        deliv = (
            self.selected_deliverable_path
            if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__"
            else "main"
        )
        bundle = self.workspace.sync_published_folder(
            self.active_project_root,
            self.active_component_path,
            deliverable_name=deliv,
        )
        if bundle is None:
            self.show_status_message(f"⚠ No new exported files found in published/{deliv}/", level="warning")
            return
        self._refresh_component_triad()
        self.show_status_message(f"✓ Synced published/{deliv}/{bundle.version_label}/")

    def _action_primary_open(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        tab_idx = self.triad_tabs.currentIndex()
        if tab_idx == 1:
            asset = self.active_snapshot.repo_assets.get(self.selected_repo_asset_path)
            ver = self._selected_repo_version()
            if asset and ver is not None:
                bundle = next((v for v in asset.versions if v.version == ver), None)
                if bundle and bundle.primary_file:
                    self._launch_arbitrary_file(self.active_project_root / self.active_component_path / bundle.primary_file)
                    return
        elif tab_idx == 2:
            target = self._selected_published_target()
            if target is not None:
                kind, dpath, ver, rel_path = target
                if kind == "file" and rel_path:
                    self._launch_arbitrary_file(self.active_project_root / self.active_component_path / rel_path)
                    return
                deliv = self.active_snapshot.published_deliverables.get(dpath)
                versions = self.active_snapshot.published_versions if dpath == "__legacy__" else (deliv.versions if deliv else [])
                bundle = next((v for v in versions if v.version == ver), None)
                if bundle and bundle.primary_file:
                    self._launch_arbitrary_file(self.active_project_root / self.active_component_path / bundle.primary_file)
                    return
        self._action_launch_working(self._selected_working_version())

    def _launch_arbitrary_file(self, target: Path) -> None:
        if not target.is_file():
            QMessageBox.warning(self, "Open File", f"File not found on disk:\n{target}")
            return
        from obol.plugins.base import launch_file_with_profile

        prof = self.hub.detect_software_for_extension(target.suffix)
        launch_file_with_profile(target, prof)

    def _action_launch_working(self, version: Optional[int] = None, new_tab: bool = False) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        if self.active_snapshot and self.active_snapshot.software == "resolve":
            self._action_open_resolve_project()
            return
        ver = version if version is not None else self._selected_working_version()
        if (
            self.active_snapshot
            and self.active_snapshot.software == "filmcraft"
        ):
            bundle = (
                next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
                if ver is not None
                else (self.active_snapshot.working_versions[-1] if self.active_snapshot.working_versions else None)
            )
            if bundle and bundle.primary_file:
                target = self.active_project_root / self.active_component_path / bundle.primary_file
                if target.is_file():
                    try:
                        res = self.filmcraft_bridge.open_project(target)
                        mode_msg = "in running FilmCraft" if res.get("mode") == "live_bridge" else "in FilmCraft (--control)"
                        self.show_status_message(f"✓ Opened {bundle.version_label} {mode_msg}")
                        return
                    except Exception:
                        pass
        if (
            self.active_snapshot
            and self.active_snapshot.software == "reaper"
            and self.reaper_bridge.is_connected()
        ):
            bundle = (
                next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
                if ver is not None
                else (self.active_snapshot.working_versions[-1] if self.active_snapshot.working_versions else None)
            )
            if bundle and bundle.primary_file:
                target = self.active_project_root / self.active_component_path / bundle.primary_file
                if target.is_file():
                    try:
                        self.reaper_bridge.open_project(target, new_tab=new_tab)
                        tab_msg = " in new REAPER tab" if new_tab else " in running REAPER"
                        self.show_status_message(f"✓ Opened {bundle.version_label}{tab_msg}")
                        return
                    except Exception:
                        pass
        try:
            self.workspace.launch_working_version(
                self.active_project_root,
                self.active_component_path,
                version=ver,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Launch", str(exc))

    def _drag_path_for_working_item(self, item: QTreeWidgetItem) -> Optional[Path]:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return None
        raw = item.data(0, Qt.ItemDataRole.UserRole)
        if raw is None:
            return None
        ver = int(raw)
        bundle = next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
        if bundle and bundle.primary_file:
            return self.active_project_root / self.active_component_path / bundle.primary_file
        return None

    def _drag_path_for_repo_item(self, item: QTreeWidgetItem) -> Optional[Path]:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return None
        raw = item.data(0, Qt.ItemDataRole.UserRole)
        if raw is None or not self.selected_repo_asset_path:
            return None
        asset = self.active_snapshot.repo_assets.get(self.selected_repo_asset_path)
        if not asset:
            return None
        bundle = next((v for v in asset.versions if v.version == int(raw)), None)
        if bundle and bundle.primary_file:
            return self.active_project_root / self.active_component_path / bundle.primary_file
        return None

    def _drag_path_for_published_item(self, item: QTreeWidgetItem) -> Optional[Path]:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return None
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) < 3:
            return None
        kind, dpath, ver = str(data[0]), str(data[1]), int(data[2])
        if kind == "file" and len(data) > 3 and data[3]:
            return self.active_project_root / self.active_component_path / str(data[3])
        deliv = self.active_snapshot.published_deliverables.get(dpath)
        versions = self.active_snapshot.published_versions if dpath == "__legacy__" else (deliv.versions if deliv else [])
        bundle = next((v for v in versions if v.version == ver), None)
        if bundle and bundle.primary_file:
            return self.active_project_root / self.active_component_path / bundle.primary_file
        return None

    # ---------------- Unified Active Target & Smart DCC Send ----------------

    def _on_working_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        raw = item.data(0, Qt.ItemDataRole.UserRole)
        if raw is None:
            return
        ver = int(raw)
        if self.active_snapshot and self.active_snapshot.software == "resolve":
            # Double-click always opens the linked Resolve project; restoring an older .drp snapshot
            # is an explicit context-menu action so it can't happen by accident.
            self._action_open_resolve_project()
            return
        self._action_launch_working(ver)

    def _on_repo_version_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        raw = item.data(0, Qt.ItemDataRole.UserRole)
        if raw is None:
            return
        ver = int(raw)
        asset = self.active_snapshot.repo_assets.get(self.selected_repo_asset_path)
        if not asset:
            return
        bundle = next((v for v in asset.versions if v.version == ver), None)
        if bundle and bundle.primary_file:
            self._launch_arbitrary_file(self.active_project_root / self.active_component_path / bundle.primary_file)

    def _on_published_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and data[0] == "file":
            target = self.active_project_root / self.active_component_path / str(data[3])
            self._launch_arbitrary_file(target)
        else:
            # Release (vNNN) row: open its folder
            self._open_selected_item_folder_quiet()

    def _on_repo_asset_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        """Double-clicking an asset opens its latest version (categories just expand/collapse)."""
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        if item.data(0, Qt.ItemDataRole.UserRole + 1) != "repo_asset":
            return
        asset = self.active_snapshot.repo_assets.get(str(item.data(0, Qt.ItemDataRole.UserRole) or ""))
        if not asset or not asset.versions:
            return
        latest = max(asset.versions, key=lambda v: v.version)
        if latest.primary_file:
            self._launch_arbitrary_file(self.active_project_root / self.active_component_path / latest.primary_file)

    def _on_published_deliverable_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        """Double-clicking a deliverable opens its published/<name>/ folder."""
        if not self.active_project_root or not self.active_component_path:
            return
        if item.data(0, Qt.ItemDataRole.UserRole + 1) != "deliverable":
            return
        dpath = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
        folder = self.active_project_root / self.active_component_path / "published"
        if dpath and dpath != "__legacy__":
            folder = folder / dpath
        if not open_folder_in_os(folder):
            self.show_status_message(f"⚠ Folder not found: {folder}", level="warning")

    def _open_selected_item_folder_quiet(self) -> None:
        folder = self._selected_item_folder()
        if folder is None or not open_folder_in_os(folder):
            self.show_status_message("⚠ Folder not found on disk", level="warning")

    def _selected_item_folder(self) -> Optional[Path]:
        if not self.active_project_root or not self.active_component_path:
            return self.active_project_root
        comp_dir = self.active_project_root / self.active_component_path
        snap = self.active_snapshot
        if snap is None:
            return comp_dir
        tab_idx = self.triad_tabs.currentIndex()
        if tab_idx == 0:
            ver = self._selected_working_version()
            bundle = next((v for v in snap.working_versions if v.version == ver), None) if ver is not None else None
            if bundle:
                candidate = comp_dir / bundle.folder_rel
                if candidate.is_dir():
                    return candidate
        elif tab_idx == 1 and self.selected_repo_asset_path:
            ver = self._selected_repo_version()
            asset = snap.repo_assets.get(self.selected_repo_asset_path)
            if asset and ver is not None:
                bundle = next((v for v in asset.versions if v.version == ver), None)
                if bundle and (comp_dir / bundle.folder_rel).is_dir():
                    return comp_dir / bundle.folder_rel
            asset_dir = comp_dir / "repo" / self.selected_repo_asset_path
            if asset_dir.is_dir():
                return asset_dir
        elif tab_idx == 2:
            target = self._selected_published_target()
            if target is not None:
                _, dpath, ver, _ = target
                deliv = snap.published_deliverables.get(dpath)
                versions = snap.published_versions if dpath == "__legacy__" else (deliv.versions if deliv else [])
                bundle = next((v for v in versions if v.version == ver), None)
                if bundle and (comp_dir / bundle.folder_rel).is_dir():
                    return comp_dir / bundle.folder_rel
            if self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__":
                ddir = comp_dir / "published" / self.selected_deliverable_path
                if ddir.is_dir():
                    return ddir
        return comp_dir

    def _selected_item_path(self) -> Optional[Path]:
        if not self.active_project_root or not self.active_component_path:
            return self.active_project_root
        comp_dir = self.active_project_root / self.active_component_path
        snap = self.active_snapshot
        if snap is not None:
            tab_idx = self.triad_tabs.currentIndex()
            if tab_idx == 0:
                ver = self._selected_working_version()
                bundle = next((v for v in snap.working_versions if v.version == ver), None) if ver is not None else None
                if bundle and bundle.primary_file:
                    return comp_dir / bundle.primary_file
            elif tab_idx == 1 and self.selected_repo_asset_path:
                ver = self._selected_repo_version()
                asset = snap.repo_assets.get(self.selected_repo_asset_path)
                bundle = next((v for v in asset.versions if v.version == ver), None) if (asset and ver is not None) else None
                if bundle and bundle.primary_file:
                    return comp_dir / bundle.primary_file
            elif tab_idx == 2:
                target = self._selected_published_target()
                if target is not None and target[0] == "file" and target[3]:
                    return comp_dir / target[3]
        return self._selected_item_folder()

    def _action_open_in_explorer(self) -> None:
        folder = self._selected_item_folder()
        if folder is not None:
            _open_folder_in_os(folder)

    def _action_copy_selected_path(self) -> None:
        path = self._selected_item_path()
        if path is None:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(str(path))
            self.show_status_message(f"✓ Copied path: {path.name}")

    def _selected_vault_glob(self) -> str:
        folder = self._selected_item_folder()
        if self.active_project_root and folder is not None:
            try:
                rel = folder.resolve().relative_to(self.active_project_root.resolve()).as_posix()
                if rel and rel != ".":
                    return f"{rel}/**"
            except ValueError:
                pass
        return f"{self.active_component_path}/**"

    def _action_checkout_selected(self) -> None:
        if not self.active_project_name or not self.active_component_path:
            return
        proj_name = self.active_project_name
        glob_pat = self._selected_vault_glob()

        def _work() -> None:
            self.sync.pull_paths(proj_name, [glob_pat])

        def _done(_res: object) -> None:
            self._refresh_component_triad()
            self.show_status_message(f"✓ Checked out {glob_pat}")

        run_with_busy_state(
            self,
            _work,
            on_success=_done,
            disable_widgets=[self.vault_actions_box],
            busy_message=f"Checking out {glob_pat}…",
            status_callback=self.show_status_message,
        )

    def _action_offload_selected(self) -> None:
        if not self.active_project_name or not self.active_component_path:
            return
        proj_name = self.active_project_name
        glob_pat = self._selected_vault_glob()

        def _work() -> None:
            self.sync.push_paths(proj_name, [glob_pat], evict_local=True)

        def _done(_res: object) -> None:
            self._refresh_component_triad()
            self.show_status_message(f"✓ Offloaded {glob_pat}")

        run_with_busy_state(
            self,
            _work,
            on_success=_done,
            disable_widgets=[self.vault_actions_box],
            busy_message=f"Offloading {glob_pat}…",
            status_callback=self.show_status_message,
        )

    def _save_working_as_seed_template(self, ver: int) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        bundle = next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
        if not bundle or not bundle.primary_file:
            return
        src_abs = self.active_project_root / self.active_component_path / bundle.primary_file
        if not src_abs.is_file():
            return
        dlg = SaveSeedTemplateDialog(
            self,
            self.hub,
            source_file=src_abs,
            software_key=self.active_snapshot.software,
            project_root=self.active_project_root,
            client_root=self.hub.get_client_root(),
            default_comment=f"Captured from {self.active_component_path} v{ver:03d}",
        )
        if dlg.exec() == SaveSeedTemplateDialog.DialogCode.Accepted and dlg.saved_stream and dlg.saved_version:
            self.show_status_message(
                f"✓ Saved seed '{dlg.saved_stream.name}' {dlg.saved_version.version_label} ({dlg.saved_scope.value})"
            )

    def _capture_component_as_template(self, comp_path: str) -> None:
        if not self.active_project_root:
            return
        default_name = f"{comp_path.split('/')[-1]}_task"
        tpl_name, ok = QInputDialog.getText(
            self,
            "Capture Component Template",
            "Save component configuration as Task Template named:",
            text=default_name,
        )
        if ok and tpl_name.strip():
            self.hub.template_manager.capture_template(
                "task",
                self.active_project_root / comp_path,
                tpl_name.strip(),
            )
            self.show_status_message(f"✓ Captured template '{tpl_name.strip()}'")

    # ---------------- Delete Handlers & Rich Context Menus ----------------

    def _action_delete_focused_widget(self) -> None:
        focus = self.focusWidget()
        if focus is self.component_tree:
            self._action_delete_component()
        elif focus is self.working_list:
            self._action_delete_working_version()
        elif focus is self.repo_asset_tree:
            self._action_delete_repo_asset()
        elif focus is self.repo_version_list:
            self._action_delete_repo_version()
        elif focus is self.published_deliverable_tree:
            self._action_delete_published_deliverable()
        elif focus is self.published_version_tree:
            self._action_delete_published_version()

    def _action_delete_active_selection(self) -> None:
        tab_idx = self.triad_tabs.currentIndex()
        if tab_idx == 0:
            if self._selected_working_version() is not None:
                self._action_delete_working_version()
            else:
                self._action_delete_component()
        elif tab_idx == 1:
            if self._selected_repo_version() is not None:
                self._action_delete_repo_version()
            elif self.selected_repo_asset_path:
                self._action_delete_repo_asset()
        else:
            if self._selected_published_target() is not None:
                self._action_delete_published_version()
            elif self.selected_deliverable_path and self.selected_deliverable_path != "__legacy__":
                self._action_delete_published_deliverable()

    def _action_delete_component(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        comp = self.active_component_path
        if confirm_destructive_action(
            self,
            "Delete Component",
            f"Delete component '{comp}' and all its working, repo, and published files on disk?",
            confirm_label="Delete Component",
            informative_text="This cannot be undone.",
        ):
            self.workspace.delete_component(self.active_project_root, comp, delete_files=True)
            self.active_component_path = ""
            self._load_active_project()
            self.show_status_message(f"Deleted component '{comp}'")

    def _action_delete_working_version(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        ver = self._selected_working_version()
        if ver is None:
            return
        if confirm_destructive_action(
            self,
            "Delete Working Version",
            f"Delete working/v{ver:03d}/ from '{self.active_component_path}'?",
            confirm_label=f"Delete v{ver:03d}",
            informative_text="This cannot be undone.",
        ):
            self.workspace.delete_working_version(self.active_project_root, self.active_component_path, ver)
            self._refresh_component_triad()
            self.show_status_message(f"Deleted working/v{ver:03d}")

    def _action_delete_repo_asset(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.selected_repo_asset_path:
            return
        apath = self.selected_repo_asset_path
        if confirm_destructive_action(
            self,
            "Delete Repo Asset",
            f"Delete named Repo Asset 'repo/{apath}/' and all its versions?",
            confirm_label="Delete Asset",
            informative_text="This cannot be undone.",
        ):
            self.workspace.delete_repo_asset(self.active_project_root, self.active_component_path, apath)
            self.selected_repo_asset_path = ""
            self._refresh_component_triad()
            self.show_status_message(f"Deleted repo/{apath}")

    def _action_delete_repo_version(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.selected_repo_asset_path:
            return
        ver = self._selected_repo_version()
        if ver is None:
            return
        apath = self.selected_repo_asset_path
        if confirm_destructive_action(
            self,
            "Delete Repo Version",
            f"Delete repo/{apath}/v{ver:03d}/?",
            confirm_label=f"Delete v{ver:03d}",
            informative_text="This cannot be undone.",
        ):
            self.workspace.delete_repo_version(self.active_project_root, self.active_component_path, apath, ver)
            self._refresh_component_triad()
            self.show_status_message(f"Deleted repo/{apath}/v{ver:03d}")

    def _action_delete_published_deliverable(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.selected_deliverable_path:
            return
        dpath = self.selected_deliverable_path
        if dpath == "__legacy__":
            return
        if confirm_destructive_action(
            self,
            "Delete Published Deliverable",
            f"Delete deliverable 'published/{dpath}/' and all its releases?",
            confirm_label="Delete Deliverable",
            informative_text="This cannot be undone.",
        ):
            self.workspace.delete_published_deliverable(self.active_project_root, self.active_component_path, dpath)
            self.selected_deliverable_path = ""
            self._refresh_component_triad()
            self.show_status_message(f"Deleted published/{dpath}")

    def _action_delete_published_version(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        target = self._selected_published_target()
        if target is None:
            return
        _, dpath, ver, _ = target
        if confirm_destructive_action(
            self,
            "Delete Published Version",
            f"Delete published/{dpath}/v{ver:03d}/?",
            confirm_label=f"Delete v{ver:03d}",
            informative_text="This cannot be undone.",
        ):
            self.workspace.delete_published_version(self.active_project_root, self.active_component_path, dpath, ver)
            self._refresh_component_triad()
            self.show_status_message(f"Deleted published/{dpath}/v{ver:03d}")
