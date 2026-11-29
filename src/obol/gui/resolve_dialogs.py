"""Focused PySide6 companion dialogs for DaVinci Resolve integration (Import/Update, Export/Publish, Setup)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from obol.core.hub import ObolHub
from obol.core.models import ResolveProjectLink, VersionBundle
from obol.core.storage import discover_project_components, load_component_snapshot
from obol.core.workspace import ObolWorkspace
from obol.gui.components import (
    DCCAssetBrowserWidget,
    DialogFooter,
    confirm_destructive_action,
    remember_dialog_fields,
    repolish,
    cached_importable_assets,
    run_with_busy_state,
)
from obol.gui.publish_target_form import ExistingFilesPicker, PublishTargetForm
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.media_manager_dialog import DCCMediaManagerWidget
from obol.plugins.media_registry import DCCMediaRegistry
from obol.plugins.resolve_bridge import (
    ResolveBridgeClient,
)


_repolish = repolish


def _write_result_json(result_file: Path, payload: dict[str, Any]) -> None:
    result_file.parent.mkdir(parents=True, exist_ok=True)
    result_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


class ResolveImportDialog(QDialog):
    """Load repo/ & published/ media into Resolve's Media Pool and update outdated Media Pool clips."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ResolveBridgeClient,
        context_data: Optional[dict[str, Any]] = None,
        result_file: Optional[Path] = None,
        default_project: str = "",
        default_component: str = "",
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.context_data = dict(context_data or {})
        self.result_file = result_file

        self.setWindowTitle("Obol — Load Media into DaVinci Resolve")
        self.resize(1060, 620)

        resolve_proj = str(self.context_data.get("project_name", "")) or self.bridge.get_state().project_name
        binding = (
            self.bridge.get_project_binding(
                resolve_proj,
                str(self.context_data.get("database_name") or ""),
                str(self.context_data.get("folder_path") or ""),
            )
            if resolve_proj
            else None
        )
        init_project = default_project or (binding["project_name"] if binding else "") or self.hub.config.last_active_project
        self._init_component = default_component or (binding["component_path"] if binding else "")

        layout = QVBoxLayout(self)

        hdr = QHBoxLayout()
        sess_txt = (
            f"Resolve Session: <b>{resolve_proj or '(Untitled)'}</b>"
            + (f"  •  Bin: <code>{self.context_data.get('current_bin')}</code>" if self.context_data.get("current_bin") else "")
        )
        hdr.addWidget(QLabel(sess_txt), 1)
        self.bridge_pill = QLabel()
        self._refresh_bridge_pill()
        hdr.addWidget(self.bridge_pill)
        layout.addLayout(hdr)

        self.tabs = QTabWidget()

        # Tab 1: Load Media into Media Pool
        tab_load = QWidget()
        tl_layout = QVBoxLayout(tab_load)

        self.browser = DCCAssetBrowserWidget(self, search_placeholder="Filter media, stems, renders…")
        self.project_combo = self.browser.project_combo
        for p in self.hub.list_projects():
            self.project_combo.addItem(p.name, p.local_path)
        self.scope_combo = self.browser.scope_combo
        self.search_edit = self.browser.search_edit
        self.asset_tree = self.browser.asset_tree
        self.asset_tree.setHeaderLabels(["File / Asset", "Kind", "Component", "Version", "Note"])
        tl_layout.addWidget(self.browser, 1)

        opts_form = QFormLayout()
        self.bin_combo = QComboBox()
        self.bin_combo.setEditable(True)
        self.bin_combo.addItem("(Current Media Pool Bin)", "")
        self.bin_combo.addItem("Root Bin (Master)", "root")
        self.bin_combo.addItem("Auto: Obol/<component>/<scope>", "__auto__")
        opts_form.addRow("Target Media Pool Bin:", self.bin_combo)
        tl_layout.addLayout(opts_form)

        bottom_load = QHBoxLayout()
        self.append_tl_chk = QCheckBox("Also append imported clip(s) to current timeline")
        bottom_load.addWidget(self.append_tl_chk)
        bottom_load.addStretch()
        self.import_btn = QPushButton("Load into Resolve Media Pool")
        self.import_btn.setObjectName("PrimaryButton")
        self.import_btn.clicked.connect(self._on_import_selected)
        bottom_load.addWidget(self.import_btn)
        tl_layout.addLayout(bottom_load)
        self.tabs.addTab(tab_load, "Load into Media Pool")

        # Tab 2: Media Pool version updates — the shared DCC Media Manager widget, locked to Resolve
        tab_upd = QWidget()
        tu_layout = QVBoxLayout(tab_upd)
        self.media_registry = DCCMediaRegistry(self.hub, resolve_bridge=self.bridge)
        self.media_widget = DCCMediaManagerWidget(
            tab_upd,
            self.hub,
            self.workspace,
            self.media_registry,
            dcc_key="resolve",
            project_name=init_project,
            component_path=self._init_component,
        )
        self.media_widget.changesApplied.connect(self._on_media_changes_applied)
        tu_layout.addWidget(self.media_widget)
        self.tabs.addTab(tab_upd, "Media Pool Version Updates")
        # Names kept for scripts/tests that drive the dialog directly
        self.updates_table = self.media_widget.media_table
        self.show_external_chk = self.media_widget.show_external_chk
        self.scan_btn = self.media_widget.scan_btn
        self.select_outdated_btn = self.media_widget.select_outdated_btn
        self.select_none_btn = self.media_widget.select_none_btn
        self.version_down_btn = self.media_widget.version_down_btn
        self.set_latest_btn = self.media_widget.set_latest_btn
        self.apply_updates_btn = self.media_widget.apply_btn

        layout.addWidget(self.tabs, 1)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=close_btn))

        if init_project:
            idx = self.project_combo.findText(init_project)
            if idx >= 0:
                self.project_combo.setCurrentIndex(idx)

        self.project_combo.currentIndexChanged.connect(self._populate_asset_tree)
        self.scope_combo.currentIndexChanged.connect(self._populate_asset_tree)
        self.search_edit.textChanged.connect(self._populate_asset_tree)
        self._populate_asset_tree()

        if "media_pool_clips" in self.context_data:
            self.scan_media_pool_updates()
        remember_dialog_fields(self, "resolve_import", {}, save_on_close=True)

    def _refresh_bridge_pill(self) -> None:
        if self.result_file is not None:
            self.bridge_pill.setText("Resolve Script Session")
            self.bridge_pill.setObjectName("StatusPillOnline")
        else:
            st = self.bridge.get_state()
            if st.connected:
                label = "Studio API" if st.mode == "studio_api" else "Lua Bridge"
                self.bridge_pill.setText(f"Resolve Connected ({label})")
                self.bridge_pill.setObjectName("StatusPillOnline")
            else:
                self.bridge_pill.setText("Resolve Offline")
                self.bridge_pill.setObjectName("StatusPillOffline")
        _repolish(self.bridge_pill)

    def _populate_asset_tree(self) -> None:
        self.asset_tree.clear()
        raw_root = self.project_combo.currentData()
        if not raw_root:
            return
        proot = Path(str(raw_root))
        if not proot.is_dir():
            return

        scope = str(self.scope_combo.currentData() or "all")
        needle = self.search_edit.text().strip().lower()
        items = cached_importable_assets(
            self, self.workspace, proot, (self._init_component if scope == "repo" else "")
        )
        for entry in items:
            if scope == "repo" and entry["scope"] != "repo":
                continue
            if scope == "published" and entry["scope"] != "published":
                continue
            if not entry["exists"]:
                continue
            hay = f"{entry['file_name']} {entry['asset_key']} {entry['component']} {entry['note']}".lower()
            if needle and needle not in hay:
                continue
            ver_txt = f"{entry['version_label']}{' ★' if entry['is_latest'] else ''}"
            row = QTreeWidgetItem(
                self.asset_tree,
                [
                    entry["file_name"],
                    entry["scope"],
                    entry["component"],
                    ver_txt,
                    entry["note"],
                ],
            )
            row.setData(0, Qt.ItemDataRole.UserRole, entry)
        self.browser.refresh_row_thumbnails(proot)

    def _resolved_bin_path(self, entries: list[dict[str, Any]]) -> str:
        data = self.bin_combo.currentData()
        txt = self.bin_combo.currentText().strip()
        if data is not None and txt in (
            "(Current Media Pool Bin)",
            "Root Bin (Master)",
            "Auto: Obol/<component>/<scope>",
        ):
            val = str(data)
        else:
            val = txt
        if val == "__auto__" and entries:
            first = entries[0]
            return f"Obol/{first['component']}/{first['scope']}"
        return val

    def _on_import_selected(self) -> None:
        selected = self.asset_tree.selectedItems()
        if not selected:
            QMessageBox.information(self, "Load into Resolve", "Select one or more files first.")
            return
        entries = [it.data(0, Qt.ItemDataRole.UserRole) for it in selected if it.data(0, Qt.ItemDataRole.UserRole)]
        paths = [Path(e["file_path"]) for e in entries]
        bin_path = self._resolved_bin_path(entries)
        append_tl = self.append_tl_chk.isChecked()
        meta = (
            {
                "scope": entries[0]["scope"],
                "component": entries[0]["component"],
                "asset_key": entries[0]["asset_key"],
                "version": entries[0]["version"],
            }
            if len(entries) == 1
            else {}
        )

        if self.result_file is not None:
            _write_result_json(
                self.result_file,
                {
                    "action": "import_media",
                    "params": {
                        "file_paths": [str(p.resolve()) for p in paths],
                        "bin_path": bin_path,
                        "append_to_timeline": append_tl,
                        "asset_meta": meta,
                    },
                },
            )
            self.accept()
            return

        if not self.bridge.is_connected():
            QMessageBox.warning(
                self,
                "Resolve Offline",
                "DaVinci Resolve is not connected. Open Resolve or run Workspace → Scripts → Obol - Load Media into Media Pool.",
            )
            return

        try:
            res = self.bridge.import_media(paths, bin_path=bin_path, append_to_timeline=append_tl, asset_meta=meta)
            QMessageBox.information(
                self,
                "Loaded into Resolve",
                f"Imported {res.get('imported', len(paths))} clip(s) into Media Pool bin '{res.get('bin', 'Current')}'.",
            )
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "Resolve Import Failed", str(exc))

    def _sync_media_context(self) -> None:
        raw_root = self.project_combo.currentData()
        opts: dict[str, Any] = {}
        if "media_pool_clips" in self.context_data:
            # Launched from a Resolve script: scan the clip list it sent instead of querying Resolve
            opts["context_clips"] = list(self.context_data.get("media_pool_clips") or [])
        if self.result_file is not None:
            # The script applies the changes itself: return a replacement plan instead of calling Resolve
            opts["return_plan_only"] = True
        self.media_widget.set_context(
            project_root=Path(str(raw_root)) if raw_root else None,
            project_name=self.project_combo.currentText(),
            component_path=self._init_component,
            extra_options=opts,
        )

    def scan_media_pool_updates(self) -> None:
        self._refresh_bridge_pill()
        self._sync_media_context()
        if "media_pool_clips" not in self.context_data and not self.bridge.is_connected():
            self.media_widget.feedback_banner.set_feedback(
                "Resolve is offline — open DaVinci Resolve (Studio, or run 'Obol - Start Bridge') to scan the Media Pool.",
                "warn",
            )
            return
        self.media_widget.scan(silent=True)

    def _on_apply_updates(self) -> None:
        self._sync_media_context()
        self.media_widget.apply_changes()

    def _on_media_changes_applied(self, res: Any) -> None:
        plan = (getattr(res, "details", None) or {}).get("plan")
        if self.result_file is not None and getattr(res, "ok", False) and plan:
            _write_result_json(self.result_file, plan)
            self.accept()

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self.browser.shutdown_preview()
        self.media_widget.shutdown_preview()
        super().closeEvent(event)  # type: ignore[arg-type]



class ResolveExportPublishDialog(QDialog):
    """Export and publish renders, Quick Exports, stills, or existing bounces from DaVinci Resolve."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ResolveBridgeClient,
        context_data: Optional[dict[str, Any]] = None,
        result_file: Optional[Path] = None,
        default_project: str = "",
        default_component: str = "",
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.context_data = dict(context_data or {})
        self.result_file = result_file
        self.published_bundle: Optional[VersionBundle] = None
        self.saved_version_bundle: Optional[VersionBundle] = None

        st = self.bridge.get_state() if not self.context_data else None
        self.resolve_project = str(
            self.context_data.get("project_name", "") or (st.project_name if st else "")
        )
        self.resolve_timeline = str(
            self.context_data.get("timeline_name", "") or (st.timeline_name if st else "")
        )
        render_presets = list(
            self.context_data.get("render_presets") or (st.render_presets if st else []) or []
        )
        qe_presets = list(
            self.context_data.get("quick_export_presets") or (st.quick_export_presets if st else []) or []
        )

        self.resolve_database = str(self.context_data.get("database_name", "") or (st.database_name if st else ""))
        self.resolve_folder = str(self.context_data.get("folder_path", "") or (st.folder_path if st else ""))
        binding = (
            self.bridge.get_project_binding(self.resolve_project, self.resolve_database, self.resolve_folder)
            if self.resolve_project
            else None
        )
        init_proj = default_project or (binding["project_name"] if binding else "") or self.hub.config.last_active_project
        init_comp = default_component or (binding["component_path"] if binding else "")

        self.setWindowTitle("Obol — Export && Publish from DaVinci Resolve")
        self.resize(670, 620)

        layout = QVBoxLayout(self)

        banner = QFrame()
        banner.setObjectName("PanelCard")
        b_layout = QVBoxLayout(banner)
        b_lbl = QLabel(
            f"Resolve Project: <b>{self.resolve_project or '(Untitled)'}</b>  •  "
            f"Timeline: <b>{self.resolve_timeline or '(None)'}</b>"
        )
        b_layout.addWidget(b_lbl)

        self.target_form = PublishTargetForm(
            self,
            self.hub,
            self.workspace,
            software="resolve",
            note_placeholder="Release notes (e.g., Rough cut v2, Final grade ProRes)",
        )
        self.project_combo = self.target_form.project_combo
        self.component_combo = self.target_form.component_combo
        self.working_ver_combo = self.target_form.working_ver_combo
        self.deliverable_combo = self.target_form.deliverable_combo
        self.target_ver_combo = self.target_form.target_ver_combo
        self.note_edit = self.target_form.note_edit
        self.tags_edit = self.target_form.tags_edit
        b_layout.addWidget(self.target_form.context_widget)
        layout.addWidget(banner)
        layout.addWidget(self.target_form.release_widget)

        method_row = QHBoxLayout()
        method_row.addWidget(QLabel("Export Method:"))
        self.method_combo = QComboBox()
        self.method_combo.addItem("Deliver Queue Render (Add Job & Render Now)", "deliver")
        self.method_combo.addItem("Quick Export (Current Timeline)", "quick_export")
        self.method_combo.addItem("Stage Deliver Page (Pre-Fill TargetDir)", "stage_deliver")
        self.method_combo.addItem("Export Current Frame Still", "still")
        self.method_combo.addItem("Publish Existing Rendered File(s)...", "existing")
        method_row.addWidget(self.method_combo, 1)
        layout.addLayout(method_row)

        self.method_stack = QStackedWidget()

        # Page 0: Deliver Queue Render
        page_deliver = QFrame()
        page_deliver.setObjectName("PanelCard")
        pd_form = QFormLayout(page_deliver)
        self.render_preset_combo = QComboBox()
        self.render_preset_combo.addItem("(Current Deliver Settings)", "")
        for pr in render_presets:
            self.render_preset_combo.addItem(pr, pr)
        self.bounds_combo = QComboBox()
        self.bounds_combo.addItem("Entire Timeline", True)
        self.bounds_combo.addItem("Timeline In/Out Range", False)
        self.deliver_name_edit = QLineEdit()
        pd_form.addRow("Render Preset:", self.render_preset_combo)
        pd_form.addRow("Range:", self.bounds_combo)
        pd_form.addRow("Output Filename:", self.deliver_name_edit)
        self.method_stack.addWidget(page_deliver)

        # Page 1: Quick Export
        page_qe = QFrame()
        page_qe.setObjectName("PanelCard")
        pq_form = QFormLayout(page_qe)
        self.qe_preset_combo = QComboBox()
        self.qe_preset_combo.setEditable(True)
        for qp in qe_presets:
            self.qe_preset_combo.addItem(qp, qp)
        if not qe_presets:
            self.qe_preset_combo.addItems(["H.264 Master", "H.265 Master", "ProRes 422"])
        self.qe_name_edit = QLineEdit()
        pq_form.addRow("Quick Export Preset:", self.qe_preset_combo)
        pq_form.addRow("Output Filename:", self.qe_name_edit)
        self.method_stack.addWidget(page_qe)

        # Page 2: Stage Deliver Page
        page_stage = QFrame()
        page_stage.setObjectName("PanelCard")
        ps_layout = QVBoxLayout(page_stage)
        ps_info = QLabel(
            "Pre-creates <code>published/&lt;deliverable&gt;/vNNN/</code>, switches Resolve to the "
            "<b>Deliver</b> page, and sets <code>TargetDir</code> + <code>CustomName</code> so you can "
            "fine-tune codecs before rendering. Use <b>Manual Export → 2. Sync Rendered Exports</b> in Obol afterward."
        )
        ps_info.setWordWrap(True)
        ps_layout.addWidget(ps_info)
        ps_form = QFormLayout()
        self.stage_preset_combo = QComboBox()
        self.stage_preset_combo.addItem("(Keep Current Settings)", "")
        for pr in render_presets:
            self.stage_preset_combo.addItem(pr, pr)
        self.stage_name_edit = QLineEdit()
        self.stage_add_job_chk = QCheckBox("Also add job to Render Queue")
        ps_form.addRow("Render Preset:", self.stage_preset_combo)
        ps_form.addRow("Output Filename:", self.stage_name_edit)
        ps_form.addRow("", self.stage_add_job_chk)
        ps_layout.addLayout(ps_form)
        ps_layout.addStretch()
        self.method_stack.addWidget(page_stage)

        # Page 3: Current Frame Still
        page_still = QFrame()
        page_still.setObjectName("PanelCard")
        pst_form = QFormLayout(page_still)
        self.still_fmt_combo = QComboBox()
        self.still_fmt_combo.addItems(["png", "jpg", "tif", "exr", "dpx"])
        pst_form.addRow("Still Format:", self.still_fmt_combo)
        self.method_stack.addWidget(page_still)

        # Page 4: Existing Files
        page_existing = QFrame()
        page_existing.setObjectName("PanelCard")
        pe_layout = QVBoxLayout(page_existing)
        self.existing_picker = ExistingFilesPicker(page_existing)
        self.existing_files_list = self.existing_picker.list_widget
        pe_layout.addWidget(self.existing_picker, 1)
        pe_btns = QHBoxLayout()
        browse_btn = QPushButton("Browse Files...")
        browse_btn.clicked.connect(self._browse_existing_files)
        rem_btn = QPushButton("Remove Selected")
        rem_btn.clicked.connect(self._remove_existing_file)
        pe_btns.addWidget(browse_btn)
        pe_btns.addWidget(rem_btn)
        pe_btns.addStretch()
        pe_layout.addLayout(pe_btns)
        self.method_stack.addWidget(page_existing)

        layout.addWidget(self.method_stack, 1)

        self.drp_snapshot_chk = QCheckBox("Save Version first (.drp into working/vNNN/, recorded as this publish's source)")
        self.drp_snapshot_chk.setToolTip(
            "Exports the Resolve project as the next saved version before rendering, so the published video "
            "records exactly which working version it was rendered from."
        )
        self.drp_snapshot_chk.setChecked(True)
        layout.addWidget(self.drp_snapshot_chk)

        self.export_btn = QPushButton("Export && Publish")
        self.export_btn.setObjectName("PrimaryButton")
        self.export_btn.clicked.connect(self._on_execute)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=cancel_btn, primary_button=self.export_btn))

        self.method_combo.currentIndexChanged.connect(self.method_stack.setCurrentIndex)
        self.method_combo.currentIndexChanged.connect(self._on_method_changed)
        self.target_form.targetVersionsReloaded.connect(self._on_default_name_changed)

        self.target_form.select(init_proj, init_comp)
        remember_dialog_fields(self, "resolve_export", {"method": self.method_combo})
        self._on_method_changed()

    def _on_method_changed(self, _idx: int = 0) -> None:
        # Already-rendered files predate any version saved now, so "Save Version first" doesn't apply to them.
        existing = str(self.method_combo.currentData() or "") == "existing"
        was_enabled = self.drp_snapshot_chk.isEnabled()
        if existing and was_enabled:
            self._drp_checked_before = self.drp_snapshot_chk.isChecked()
            self.drp_snapshot_chk.setChecked(False)
        elif not existing and not was_enabled:
            self.drp_snapshot_chk.setChecked(getattr(self, "_drp_checked_before", True))
        self.drp_snapshot_chk.setEnabled(not existing)

    def _current_target(self) -> tuple[str, Optional[Path], str, int]:
        pname = self.project_combo.currentText()
        raw_root = self.project_combo.currentData()
        proot = Path(str(raw_root)) if raw_root else None
        comp = str(self.component_combo.currentData() or self.component_combo.currentText())
        w_ver = int(self.working_ver_combo.currentData() or 1)
        return pname, proot, comp, w_ver

    # Thin wrappers kept for callers/tests; the logic lives in PublishTargetForm
    def _reload_components(self, _idx: int = 0, preselect_comp: str = "") -> None:
        self.target_form.reload_components(preselect_comp=preselect_comp)

    def _reload_component_details(self) -> None:
        self.target_form.reload_component_details()

    def _reload_target_versions(self) -> None:
        self.target_form.reload_target_versions()

    def _browse_existing_files(self) -> None:
        self.existing_picker.browse()

    def _remove_existing_file(self) -> None:
        self.existing_picker.remove_selected()

    def _on_default_name_changed(self, default_name: str) -> None:
        for edit in (self.deliver_name_edit, self.qe_name_edit, self.stage_name_edit):
            edit.setPlaceholderText(f"Default: {default_name}")

    def _on_execute(self) -> None:
        pname, proot, comp, work_ver = self._current_target()
        if not pname or not proot or not comp:
            QMessageBox.warning(self, "Export & Publish", "Select a valid target Obol project and component.")
            return

        if self.resolve_project:
            self.bridge.set_project_binding(
                self.resolve_project,
                pname,
                comp,
                database_name=self.resolve_database,
                folder_path=self.resolve_folder,
            )

        method = str(self.method_combo.currentData() or "deliver")
        deliv_name = self.workspace.normalize_deliverable_name(self.deliverable_combo.currentText())
        target_ver = self.target_ver_combo.currentData()
        comment = self.note_edit.text().strip()
        tags = [t.strip() for t in self.tags_edit.text().split(",") if t.strip()]
        want_drp = self.drp_snapshot_chk.isChecked() and self.drp_snapshot_chk.isEnabled()

        # Mode: existing files
        if method == "existing":
            files = [Path(self.existing_files_list.item(i).text()) for i in range(self.existing_files_list.count())]
            if not files:
                QMessageBox.warning(self, "Publish Files", "Add at least one file to publish.")
                return
            try:
                bundle = self.workspace.publish_version(
                    project_root=proot,
                    component_path=comp,
                    source_files=files,
                    source_working_version=work_ver,
                    comment=comment,
                    tags=tags,
                    deliverable_name=deliv_name,
                    target_version=target_ver,
                )
                self.published_bundle = bundle
                if self.result_file is not None:
                    plan: dict[str, Any] = {"action": "noop", "params": {}}
                    _write_result_json(self.result_file, plan)
                    self.accept()
                    return
                QMessageBox.information(
                    self,
                    "Published Deliverable",
                    f"Published {comp}/published/{deliv_name}/{bundle.version_label} ({len(bundle.files)} file(s))!",
                )
                self.accept()
            except Exception as exc:
                QMessageBox.warning(self, "Publish Failed", str(exc))
            return

        deliv_path, ver_num, export_dir = self.workspace.prepare_publish_export_folder(
            proot, comp, deliverable_name=deliv_name, target_version=target_ver
        )
        default_cname = f"{deliv_path}_v{ver_num:03d}"

        if method == "deliver":
            action = "render_deliver_job"
            params: dict[str, Any] = {
                "output_dir": str(export_dir.resolve()),
                "custom_name": self.deliver_name_edit.text().strip() or default_cname,
                "preset_name": str(self.render_preset_combo.currentData() or ""),
                "select_all_frames": bool(self.bounds_combo.currentData()),
            }
            need_sync = True
        elif method == "quick_export":
            action = "render_quick_export"
            params = {
                "output_dir": str(export_dir.resolve()),
                "preset_name": str(self.qe_preset_combo.currentText() or "").strip(),
                "custom_name": self.qe_name_edit.text().strip() or default_cname,
            }
            need_sync = True
        elif method == "stage_deliver":
            action = "stage_deliver_page"
            params = {
                "output_dir": str(export_dir.resolve()),
                "preset_name": str(self.stage_preset_combo.currentData() or ""),
                "custom_name": self.stage_name_edit.text().strip() or default_cname,
                "add_job": self.stage_add_job_chk.isChecked(),
            }
            need_sync = False
        else:  # still
            fmt = self.still_fmt_combo.currentText().strip().lstrip(".") or "png"
            action = "export_current_still"
            params = {
                "output_file": str((export_dir / f"{default_cname}.{fmt}").resolve()),
            }
            need_sync = True

        # Launched from Resolve Lua menu script -> hand execution plan back to Lua
        if self.result_file is not None:
            plan = {"action": action, "params": params}
            if need_sync:
                plan["sync_args"] = {
                    "project_name": pname,
                    "component_path": comp,
                    "deliverable_name": deliv_path,
                    "version": ver_num,
                    "source_working_version": work_ver,
                    "comment": comment,
                    "tags": tags,
                }
            if want_drp:
                plan["drp_snapshot"] = {
                    "project_name": pname,
                    "component_path": comp,
                    "comment": f"Save Version before publishing {deliv_path}/v{ver_num:03d}",
                }
            _write_result_json(self.result_file, plan)
            self.accept()
            return

        # Launched from Obol GUI -> execute via live bridge
        if not self.bridge.is_connected():
            if export_dir.is_dir() and not any(export_dir.iterdir()):
                export_dir.rmdir()
            QMessageBox.warning(
                self,
                "Resolve Offline",
                "DaVinci Resolve is not connected. Run Workspace → Scripts → Obol - Export and Publish inside Resolve, "
                "or start Workspace → Scripts → Obol - Start Bridge.",
            )
            return

        def _work() -> Optional[VersionBundle]:
            cur_work_ver = work_ver
            if want_drp:
                from obol.plugins.resolve_snapshot import save_resolve_version

                # The render uses whatever is open in Resolve, so save that project ("current").
                w_bundle = save_resolve_version(
                    self.workspace,
                    self.bridge,
                    proot,
                    comp,
                    comment=f"Save Version before publishing {deliv_path}/v{ver_num:03d}",
                    on_mismatch="current",
                )
                cur_work_ver = w_bundle.version
                self.saved_version_bundle = w_bundle

            self.bridge.send_command(action, params, timeout_s=1800.0)
            if not need_sync:
                return None

            bundle = self.workspace.sync_published_folder(
                project_root=proot,
                component_path=comp,
                deliverable_name=deliv_path,
                version=ver_num,
                source_working_version=cur_work_ver,
                comment=comment,
            )
            if bundle is None:
                if export_dir.is_dir() and not any(export_dir.iterdir()):
                    export_dir.rmdir()
                raise RuntimeError("No rendered files were produced in the export folder.")
            if tags:
                self.workspace.update_published_metadata(
                    project_root=proot,
                    component_path=comp,
                    deliverable_name=deliv_path,
                    version=bundle.version,
                    tags=list(dict.fromkeys(list(bundle.tags) + tags)),
                )
            return bundle

        def _on_success(bundle: Optional[VersionBundle]) -> None:
            if not need_sync:
                QMessageBox.information(
                    self,
                    "Deliver Page Staged",
                    f"Resolve Deliver page pointed to:\n{export_dir}\n\nClick 'Manual Export → 2. Sync Rendered Exports' in Obol after rendering.",
                )
                self.accept()
                return
            self.published_bundle = bundle
            assert bundle is not None
            QMessageBox.information(
                self,
                "Published Deliverable",
                f"Published {comp}/published/{deliv_path}/{bundle.version_label} ({len(bundle.files)} file(s))!",
            )
            self.accept()

        def _on_error(exc: Exception) -> None:
            title = "Export Empty" if "No rendered files" in str(exc) else "Export & Publish Failed"
            QMessageBox.warning(self, title, str(exc))

        run_with_busy_state(
            self,
            _work,
            on_success=_on_success,
            on_error=_on_error,
            disable_widgets=[self.export_btn],
        )


def confirm_resolve_unlink(parent: Optional[QWidget], link: Optional[ResolveProjectLink]) -> bool:
    """Shared Unlink confirmation (component menu, banner ⋯ menu, Link dialog)."""
    if link is None:
        return False
    loc = " / ".join(p for p in (link.database_name, link.folder_path) if p) or "current Project Library folder"
    return confirm_destructive_action(
        parent,
        "Unlink Resolve Project",
        f"Unlink this component from the Resolve project '{link.project_name}' ({loc})?",
        confirm_label="Unlink",
        informative_text=(
            "This only removes the link in Obol. The Resolve project and all saved versions in working/ are kept."
        ),
    )


class _Collapsible(QWidget):
    """A '<title> ▸' toggle with a hidden body (used for 'Other options' and 'Advanced')."""

    def __init__(self, title: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._title = title
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.toggle = QToolButton()
        self.toggle.setCheckable(True)
        self.toggle.setObjectName("SubtleToolButton")
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.toggle.toggled.connect(self._on_toggled)
        lay.addWidget(self.toggle)
        self.body = QFrame()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(12, 0, 0, 0)
        lay.addWidget(self.body)
        self._on_toggled(False)

    def _on_toggled(self, checked: bool) -> None:
        self.toggle.setText(f"{self._title} {'▾' if checked else '▸'}")
        self.body.setVisible(checked)

    def set_expanded(self, expanded: bool) -> None:
        self.toggle.setChecked(expanded)


class ResolveProjectLinkDialog(QDialog):
    """Guided linking of an Obol component to a DaVinci Resolve project (Phase 2 of the Resolve workflow).

    One sensible default is pre-selected — "Use the open project" when the Obol Bridge is up and the open project
    isn't linked yet, otherwise "Create new project <default name>" — and everything else sits under
    "Other options ▸" / "Advanced ▸". The dialog only decides and saves the link; it returns `open_plan`
    ({create_if_missing, seed_drp}) and the main window opens the project (live, or launch-and-wait offline).
    """

    OPT_OPEN = "open"
    OPT_CREATE = "create"
    OPT_LIBRARY = "library"
    OPT_DRP = "drp"

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ResolveBridgeClient,
        project_root: Path,
        component_path: str,
        poll_ms: int = 2000,
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.project_root = project_root
        self.component_path = component_path
        self.saved_link: Optional[ResolveProjectLink] = None
        self.unlinked = False
        self.open_after_save = True
        self.open_plan: Optional[dict[str, Any]] = None
        self.imported_bundle: Optional[VersionBundle] = None
        self._bridge_online: Optional[bool] = None
        self._active_resolve_state: dict[str, str] = {}
        self._library_location: dict[str, str] = {}

        self.setWindowTitle("Link to a DaVinci Resolve Project")
        self.resize(600, 460)

        snap = load_component_snapshot(project_root, component_path)
        self.current_link = snap.resolve_link if (snap.resolve_link and snap.resolve_link.project_name) else None
        pconf = self.workspace.load_project_config(project_root)
        code = (pconf.code or pconf.name or "obol").strip()
        self.default_folder = f"Obol/{code}"
        self.default_name = self.workspace.default_resolve_project_name(project_root, component_path)

        layout = QVBoxLayout(self)
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel(f"Obol component: <b>{component_path}</b>"), 1)
        self.status_pill = QLabel()
        hdr.addWidget(self.status_pill)
        layout.addLayout(hdr)

        # Existing link (Change link / Unlink)
        self.unlink_btn = QPushButton("Unlink")
        self.unlink_btn.setObjectName("DangerButton")
        self.unlink_btn.clicked.connect(lambda: self._on_unlink())
        self.unlink_btn.setVisible(self.current_link is not None)
        if self.current_link is not None:
            cur_box = QFrame()
            cur_box.setObjectName("PanelCard")
            cb = QHBoxLayout(cur_box)
            loc = " / ".join(p for p in (self.current_link.database_name, self.current_link.folder_path) if p)
            cb.addWidget(
                QLabel(
                    f"Currently linked to <b>{self.current_link.project_name}</b>"
                    + (f" <span style='color:#9ca3af'>({loc})</span>" if loc else "")
                    + ". Pick a new project below to change the link."
                ),
                1,
            )
            cb.addWidget(self.unlink_btn)
            layout.addWidget(cur_box)

        info = QLabel(
            "A Resolve project lives in Resolve's Project Library, not in a file. The <b>link</b> tells Obol which "
            "project belongs to this component, so <b>Open in Resolve</b>, <b>Save Version</b> and <b>Restore</b> "
            "always use the same one."
        )
        info.setObjectName("MutedText")
        info.setWordWrap(True)
        layout.addWidget(info)

        self.option_group = QButtonGroup(self)
        self.radios: dict[str, QRadioButton] = {}
        self.option_rows: dict[str, QWidget] = {}

        # Option: use the open project
        row_open = QWidget()
        ro = QVBoxLayout(row_open)
        ro.setContentsMargins(0, 0, 0, 0)
        self.radios[self.OPT_OPEN] = QRadioButton("Use the open project")
        ro.addWidget(self.radios[self.OPT_OPEN])
        self.option_rows[self.OPT_OPEN] = row_open

        # Option: create new project
        row_create = QWidget()
        rc = QVBoxLayout(row_create)
        rc.setContentsMargins(0, 0, 0, 0)
        self.radios[self.OPT_CREATE] = QRadioButton("Create new project")
        rc.addWidget(self.radios[self.OPT_CREATE])
        name_row = QHBoxLayout()
        name_row.setContentsMargins(22, 0, 0, 0)
        self.project_name_edit = QLineEdit(self.default_name)
        self.project_name_edit.setPlaceholderText("Resolve project name")
        self.project_name_edit.textChanged.connect(self._update_option_labels)
        name_row.addWidget(self.project_name_edit, 1)
        rc.addLayout(name_row)
        self.option_rows[self.OPT_CREATE] = row_create

        # Option: pick from the Resolve library
        row_lib = QWidget()
        rl = QVBoxLayout(row_lib)
        rl.setContentsMargins(0, 0, 0, 0)
        self.radios[self.OPT_LIBRARY] = QRadioButton("Pick from Resolve library")
        rl.addWidget(self.radios[self.OPT_LIBRARY])
        self.library_list = QListWidget()
        self.library_list.setMaximumHeight(120)
        self.library_list.itemClicked.connect(lambda _it: self.radios[self.OPT_LIBRARY].setChecked(True))
        self.library_list.itemDoubleClicked.connect(self._on_library_item_double_clicked)
        rl.addWidget(self.library_list)
        self.option_rows[self.OPT_LIBRARY] = row_lib

        # Option: import a .drp file
        row_drp = QWidget()
        rd = QVBoxLayout(row_drp)
        rd.setContentsMargins(0, 0, 0, 0)
        self.radios[self.OPT_DRP] = QRadioButton("Import a .drp file (also stored as the next saved version)")
        rd.addWidget(self.radios[self.OPT_DRP])
        drp_row = QHBoxLayout()
        drp_row.setContentsMargins(22, 0, 0, 0)
        self.drp_edit = QLineEdit()
        self.drp_edit.setPlaceholderText("Path to a .drp file")
        drp_browse = QPushButton("Browse…")
        drp_browse.clicked.connect(self._browse_drp)
        drp_row.addWidget(self.drp_edit, 1)
        drp_row.addWidget(drp_browse)
        rd.addLayout(drp_row)
        self.option_rows[self.OPT_DRP] = row_drp

        for key, rb in self.radios.items():
            self.option_group.addButton(rb)

        # Offline helper: these options need the Obol Bridge
        self.offline_row = QWidget()
        orow = QHBoxLayout(self.offline_row)
        orow.setContentsMargins(0, 0, 0, 0)
        self.offline_label = QLabel("Resolve isn't running — the open project and the library need the Obol Bridge.")
        self.offline_label.setObjectName("MutedText")
        self.offline_label.setWordWrap(True)
        self.start_resolve_btn = QPushButton("Start Resolve")
        self.start_resolve_btn.clicked.connect(self._on_start_resolve)
        orow.addWidget(self.offline_label, 1)
        orow.addWidget(self.start_resolve_btn)

        # Decide the default (needs the bridge state)
        st = self.bridge.get_state()
        self._apply_state(st)
        default_opt = self.OPT_CREATE
        if st.connected and st.project_name:
            bound = self.bridge.get_project_binding(st.project_name, st.database_name, st.folder_path)
            if bound is None:
                default_opt = self.OPT_OPEN
        self.default_option = default_opt

        self.primary_box = QFrame()
        self.primary_box.setObjectName("PanelCard")
        pb = QVBoxLayout(self.primary_box)
        pb.addWidget(self.option_rows[default_opt])
        layout.addWidget(self.primary_box)

        self.other_section = _Collapsible("Other options", self)
        others = [self.OPT_OPEN if default_opt == self.OPT_CREATE else self.OPT_CREATE, self.OPT_LIBRARY, self.OPT_DRP]
        self.other_section.body_layout.addWidget(self.offline_row)
        for key in others:
            self.other_section.body_layout.addWidget(self.option_rows[key])
        layout.addWidget(self.other_section)

        # Advanced: database + folder + seed
        self.advanced_section = _Collapsible("Advanced", self)
        adv_form = QFormLayout()
        self.database_edit = QLineEdit(self.current_link.database_name if self.current_link else "")
        self.database_edit.setPlaceholderText("(current Project Library)")
        self.database_type_combo = QComboBox()
        self.database_type_combo.addItem("(Auto)", "")
        self.database_type_combo.addItem("Disk (Local)", "Disk")
        self.database_type_combo.addItem("PostgreSQL (Network)", "PostgreSQL")
        if self.current_link and self.current_link.database_type:
            idx = self.database_type_combo.findData(self.current_link.database_type)
            if idx >= 0:
                self.database_type_combo.setCurrentIndex(idx)
        self.folder_edit = QLineEdit(
            self.current_link.folder_path if (self.current_link and self.current_link.folder_path) else self.default_folder
        )
        self.folder_edit.setPlaceholderText("Project Manager folder (blank = root)")
        self.seed_combo = QComboBox()
        self.seed_combo.addItem("(Empty new Resolve project)", "")
        try:
            for stream in self.hub.template_manager.list_seed_streams(software="resolve", project_root=project_root):
                ver = stream.resolve_version()
                if ver and ver.primary_file and Path(ver.primary_file).suffix.lower() == ".drp":
                    self.seed_combo.addItem(f"Seed: {stream.name} ({ver.version_label})", str(ver.primary_file))
        except Exception:
            pass
        adv_form.addRow("Project Library (DB):", self.database_edit)
        adv_form.addRow("Library type:", self.database_type_combo)
        adv_form.addRow("Project Manager folder:", self.folder_edit)
        adv_form.addRow("New project from seed:", self.seed_combo)
        self.advanced_section.body_layout.addLayout(adv_form)
        layout.addWidget(self.advanced_section)
        layout.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("Link && Open")
        self.save_btn.setObjectName("PrimaryButton")
        self.save_btn.clicked.connect(self._on_save)
        layout.addWidget(DialogFooter(self, cancel_button=cancel_btn, primary_button=self.save_btn))

        self.radios[default_opt].setChecked(True)
        self._update_option_labels()
        if st.connected:
            self._refresh_resolve_library()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(max(250, poll_ms))
        self._poll_timer.timeout.connect(self._poll_bridge)
        self._poll_timer.start()

    # ---- bridge state -------------------------------------------------------------------------------------
    def _apply_state(self, st: Any) -> None:
        online = bool(st.connected)
        self._active_resolve_state = (
            {
                "project_name": st.project_name,
                "database_name": st.database_name,
                "database_type": st.database_type,
                "folder_path": st.folder_path,
            }
            if online
            else {}
        )
        if online:
            mode_lbl = "Studio API" if st.mode == "studio_api" else "Obol Bridge"
            self.status_pill.setText(f"Resolve connected ({mode_lbl})")
            self.status_pill.setObjectName("StatusPillOnline")
        else:
            self.status_pill.setText("Resolve offline")
            self.status_pill.setObjectName("StatusPillOffline")
        _repolish(self.status_pill)
        self.radios[self.OPT_OPEN].setEnabled(online and bool(st.project_name))
        self.radios[self.OPT_LIBRARY].setEnabled(online)
        self.library_list.setEnabled(online)
        self.offline_row.setVisible(not online)
        if not online and (self.radios[self.OPT_OPEN].isChecked() or self.radios[self.OPT_LIBRARY].isChecked()):
            self.radios[self.OPT_CREATE].setChecked(True)
        self._bridge_online = online
        if hasattr(self, "save_btn"):
            self._update_option_labels()

    def _poll_bridge(self) -> None:
        was_online = self._bridge_online
        st = self.bridge.get_state()
        if bool(st.connected) == was_online and st.project_name == self._active_resolve_state.get("project_name", ""):
            return
        self._apply_state(st)
        if st.connected and not was_online:
            self._refresh_resolve_library()

    def _update_option_labels(self) -> None:
        open_name = self._active_resolve_state.get("project_name", "")
        self.radios[self.OPT_OPEN].setText(
            f"Use the open project '{open_name}'" if open_name else "Use the open project (needs the Obol Bridge)"
        )
        self.radios[self.OPT_CREATE].setText(
            f"Create new project '{self.project_name_edit.text().strip() or self.default_name}'"
        )

    def _refresh_resolve_library(self) -> None:
        self.library_list.clear()
        if not self._bridge_online:
            self.library_list.addItem("(Start Resolve and the Obol Bridge to list projects)")
            return
        try:
            listing = self.bridge.list_projects(
                database_name=self.database_edit.text().strip(),
                database_type=str(self.database_type_combo.currentData() or ""),
                folder_path=self.folder_edit.text().strip(),
            )
        except Exception:
            try:
                listing = self.bridge.list_projects()
            except Exception as exc:
                self.library_list.addItem(f"(Could not list Resolve projects: {exc})")
                return
        self._library_location = {
            "database_name": str(listing.get("database_name") or ""),
            "database_type": str(listing.get("database_type") or ""),
            "folder_path": str(listing.get("folder_path") or ""),
        }
        for pname in sorted(listing.get("projects") or []):
            it = QListWidgetItem(f"{pname}  (open)" if pname == listing.get("current_project") else pname)
            it.setData(Qt.ItemDataRole.UserRole, pname)
            self.library_list.addItem(it)
        if self.library_list.count() == 0:
            self.library_list.addItem("(No projects in this Resolve folder)")

    def _on_start_resolve(self) -> None:
        try:
            exe = self.bridge.launch_resolve_app()
        except Exception as exc:
            QMessageBox.warning(self, "Start Resolve", str(exc))
            return
        prefix = "Starting Resolve… " if exe else "Resolve is already running. "
        self.offline_label.setText(prefix + "Then run Workspace → Scripts → Obol - Start Bridge; these options unlock by themselves.")

    # ---- option helpers kept for callers/tests ---------------------------------------------------------
    def selected_option(self) -> str:
        for key, rb in self.radios.items():
            if rb.isChecked():
                return key
        return self.OPT_CREATE

    def _on_use_active_project(self) -> None:
        if self.radios[self.OPT_OPEN].isEnabled():
            self.radios[self.OPT_OPEN].setChecked(True)

    def _on_library_item_double_clicked(self, item: Any) -> None:
        if item.data(Qt.ItemDataRole.UserRole):
            self.radios[self.OPT_LIBRARY].setChecked(True)
            self._on_save()

    def _browse_drp(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import a Resolve .drp", self.drp_edit.text(), "Resolve Project (*.drp)")
        if path:
            self.drp_edit.setText(path)
            self.radios[self.OPT_DRP].setChecked(True)

    def _confirm_link_existing(self, name: str) -> bool:
        ans = QMessageBox.question(
            self,
            "Project Already Exists",
            f"'{name}' already exists in Resolve. Link to the existing '{name}' instead?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _project_exists(self, name: str, db: str, db_type: str, folder: str) -> bool:
        if not self._bridge_online:
            return False
        try:
            listing = self.bridge.list_projects(database_name=db, database_type=db_type, folder_path=folder)
        except Exception:
            return False
        return name in {str(p) for p in (listing.get("projects") or [])}

    # ---- actions -------------------------------------------------------------------------------------------
    def _on_unlink(self, confirm: bool = True) -> None:
        if confirm and not confirm_resolve_unlink(self, self.current_link):
            return
        self.workspace.set_resolve_link(self.project_root, self.component_path, None)
        self.saved_link = None
        self.unlinked = True
        self.accept()

    def _on_save(self) -> None:
        opt = self.selected_option()
        db = self.database_edit.text().strip()
        db_type = str(self.database_type_combo.currentData() or "")
        folder = self.folder_edit.text().strip()
        plan: dict[str, Any] = {"create_if_missing": False, "seed_drp": None}

        if opt == self.OPT_OPEN:
            st = self._active_resolve_state
            name = st.get("project_name", "")
            if not name:
                QMessageBox.warning(self, "Link", "No project is open in Resolve.")
                return
            db = st.get("database_name") or db
            db_type = st.get("database_type") or db_type
            folder = st.get("folder_path", "")
        elif opt == self.OPT_LIBRARY:
            it = self.library_list.currentItem()
            name = str(it.data(Qt.ItemDataRole.UserRole) or "") if it is not None else ""
            if not name:
                QMessageBox.warning(self, "Link", "Select a project in the Resolve library list.")
                return
            db = self._library_location.get("database_name") or db
            db_type = self._library_location.get("database_type") or db_type
            folder = self._library_location.get("folder_path", folder)
        else:
            name = self.project_name_edit.text().strip()
            if not name:
                QMessageBox.warning(self, "Link", "Enter a name for the Resolve project.")
                return
            exists = self._project_exists(name, db, db_type, folder)
            if opt == self.OPT_CREATE:
                if exists:
                    if not self._confirm_link_existing(name):
                        return
                else:
                    # Offline this is staged: the bridge opens an existing project of that name, or creates it.
                    plan["create_if_missing"] = True
                    seed_str = str(self.seed_combo.currentData() or "").strip()
                    plan["seed_drp"] = Path(seed_str) if seed_str else None
            else:  # OPT_DRP
                drp = Path(self.drp_edit.text().strip()) if self.drp_edit.text().strip() else None
                if drp is None or not drp.is_file() or drp.suffix.lower() != ".drp":
                    QMessageBox.warning(self, "Import .drp", "Choose an existing .drp file.")
                    return
                if exists:
                    QMessageBox.warning(
                        self,
                        "Import .drp",
                        f"A Resolve project named '{name}' already exists. Enter a different name above.",
                    )
                    return
                from obol.plugins.resolve_snapshot import save_resolve_version

                bundle = save_resolve_version(
                    self.workspace,
                    None,
                    self.project_root,
                    self.component_path,
                    comment=f"Imported {drp.name}",
                    drp_path=drp,
                    context={"project_name": name, "database_name": db, "database_type": db_type, "folder_path": folder},
                    copy_mode="copy",
                    auto_link=False,
                )
                self.imported_bundle = bundle
                plan["create_if_missing"] = True
                plan["seed_drp"] = (self.project_root / self.component_path / bundle.primary_file).resolve()

        link = ResolveProjectLink(project_name=name, database_name=db, database_type=db_type, folder_path=folder)
        self.workspace.set_resolve_link(self.project_root, self.component_path, link)
        self.saved_link = link
        self.open_plan = plan
        self.accept()

    def done(self, r: int) -> None:  # stop polling when the dialog closes
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        super().done(r)


class ResolveRestoreSnapshotDialog(QDialog):
    """Restore an older saved version (W7): open a copy to look at, or roll back to it."""

    def __init__(
        self,
        parent: Optional[QWidget],
        workspace: ObolWorkspace,
        bridge: ResolveBridgeClient,
        project_root: Path,
        component_path: str,
        version: int,
        drp_path: Path,
    ) -> None:
        super().__init__(parent)
        self.workspace = workspace
        self.bridge = bridge
        self.project_root = project_root
        self.component_path = component_path
        self.version = version
        self.drp_path = drp_path
        self.restored_project_name = ""
        self.relinked = False
        self.new_version_label = ""

        snap = load_component_snapshot(project_root, component_path)
        link = snap.resolve_link
        base_name = (
            link.project_name
            if link and link.project_name
            else self.workspace.default_resolve_project_name(project_root, component_path)
        )
        self._copy_default = f"{base_name}_v{version:03d}"
        self._rollback_default = f"{base_name}_rollback_v{version:03d}"
        next_ver = self.workspace.next_working_version_number(snap, project_root / component_path)

        self.setWindowTitle(f"Restore v{version:03d}")
        self.resize(540, 320)

        layout = QVBoxLayout(self)
        info = QLabel(f"Bring back <code>{drp_path.name}</code> (working/v{version:03d}). Your current Resolve project is never overwritten.")
        info.setWordWrap(True)
        layout.addWidget(info)

        self.copy_radio = QRadioButton("Open a copy to look at")
        self.copy_hint = QLabel(f"Imports it as a separate project. Nothing changes in Obol; the link stays on '{base_name}'.")
        self.rollback_radio = QRadioButton(f"Roll back to v{version:03d}")
        self.rollback_hint = QLabel(
            f"Imports it as a new project, links this component to it and saves it as v{next_ver:03d} "
            f"(\"Rolled back from v{version:03d}\"). The current project stays in Resolve, untouched."
        )
        for hint in (self.copy_hint, self.rollback_hint):
            hint.setObjectName("MutedText")
            hint.setWordWrap(True)
            hint.setContentsMargins(22, 0, 0, 0)
        grp = QButtonGroup(self)
        grp.addButton(self.copy_radio)
        grp.addButton(self.rollback_radio)
        self.copy_radio.setChecked(True)
        for w in (self.copy_radio, self.copy_hint, self.rollback_radio, self.rollback_hint):
            layout.addWidget(w)

        form = QFormLayout()
        self.target_name_edit = QLineEdit(self._copy_default)
        self.folder_edit = QLineEdit(link.folder_path if link else "")
        self.folder_edit.setPlaceholderText("(current Resolve folder)")
        form.addRow("Resolve project name:", self.target_name_edit)
        form.addRow("Resolve folder:", self.folder_edit)
        layout.addLayout(form)

        self.open_after_chk = QCheckBox("Open it in Resolve")
        self.open_after_chk.setChecked(True)
        layout.addWidget(self.open_after_chk)
        # Kept for older callers: ticking it is the same as choosing "Roll back".
        self.relink_chk = QCheckBox()
        self.relink_chk.setVisible(False)
        self.relink_chk.toggled.connect(lambda on: self.rollback_radio.setChecked(True) if on else None)

        self.copy_radio.toggled.connect(self._on_mode_changed)

        self.import_btn = QPushButton("Restore")
        self.import_btn.setObjectName("PrimaryButton")
        self.import_btn.clicked.connect(self._on_import)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=cancel_btn, primary_button=self.import_btn))

    def _on_mode_changed(self) -> None:
        rollback = self.rollback_radio.isChecked()
        cur = self.target_name_edit.text().strip()
        if rollback and cur in ("", self._copy_default):
            self.target_name_edit.setText(self._rollback_default)
        elif not rollback and cur in ("", self._rollback_default):
            self.target_name_edit.setText(self._copy_default)
        self.open_after_chk.setEnabled(not rollback)
        self.import_btn.setText(f"Roll Back to v{self.version:03d}" if rollback else "Open Copy")

    def _on_import(self) -> None:
        from obol.plugins.resolve_snapshot import restore_resolve_version

        target_name = self.target_name_edit.text().strip()
        if not target_name:
            QMessageBox.warning(self, "Restore", "Enter a Resolve project name.")
            return
        if not self.bridge.is_connected():
            QMessageBox.warning(
                self,
                "Resolve Offline",
                "Resolve isn't running. Open Resolve and run Workspace → Scripts → Obol - Start Bridge, then try again.",
            )
            return
        rollback = self.rollback_radio.isChecked()
        try:
            res = restore_resolve_version(
                self.workspace,
                self.bridge,
                self.project_root,
                self.component_path,
                self.version,
                mode="rollback" if rollback else "copy",
                target_name="" if (rollback and target_name == self._rollback_default) else target_name,
                folder_path=self.folder_edit.text().strip(),
                open_after=self.open_after_chk.isChecked(),
            )
        except Exception as exc:
            QMessageBox.warning(self, "Restore Failed", str(exc))
            return
        self.restored_project_name = str(res["project_name"])
        self.relinked = rollback
        self.new_version_label = str(res.get("version_label") or "")
        self.accept()


class ResolveLinkThisProjectDialog(QDialog):
    """In-Resolve picker (`obol resolve ui --mode link`): link the open Resolve project to ANY Obol component.

    Resolve components are listed first. When the open project is already linked it shows
    "Linked to <component>" with [Change] and [Unlink].
    """

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ResolveBridgeClient,
        context_data: Optional[dict[str, Any]] = None,
        result_file: Optional[Path] = None,
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.context_data = dict(context_data or {})
        self.result_file = result_file
        self.linked_to: Optional[tuple[str, str]] = None
        self.unlinked = False

        if not self.context_data.get("project_name"):
            st = self.bridge.get_state()
            self.context_data.update({
                "project_name": st.project_name,
                "database_name": st.database_name,
                "database_type": st.database_type,
                "folder_path": st.folder_path,
            })
        self.resolve_project = str(self.context_data.get("project_name") or "")
        self.current_binding = self.bridge.get_project_binding(
            self.resolve_project,
            str(self.context_data.get("database_name") or ""),
            str(self.context_data.get("folder_path") or ""),
        )

        self.setWindowTitle("Obol — Link This Resolve Project")
        self.resize(680, 460)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Resolve project: <b>{self.resolve_project or '(none open)'}</b>"))

        self.current_box = QFrame()
        self.current_box.setObjectName("PanelCard")
        cb = QHBoxLayout(self.current_box)
        cur_txt = (
            f"Linked to <b>{self.current_binding['project_name']} / {self.current_binding['component_path']}</b>"
            if self.current_binding
            else ""
        )
        cb.addWidget(QLabel(cur_txt), 1)
        self.change_btn = QPushButton("Change")
        self.change_btn.clicked.connect(self._on_change)
        self.unlink_btn = QPushButton("Unlink")
        self.unlink_btn.setObjectName("DangerButton")
        self.unlink_btn.clicked.connect(lambda: self._on_unlink())
        cb.addWidget(self.change_btn)
        cb.addWidget(self.unlink_btn)
        self.current_box.setVisible(self.current_binding is not None)
        layout.addWidget(self.current_box)

        self.picker = QWidget()
        pk = QVBoxLayout(self.picker)
        pk.setContentsMargins(0, 0, 0, 0)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search components…")
        self.search_edit.textChanged.connect(self._apply_filter)
        pk.addWidget(self.search_edit)
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(["Obol Project", "Component", "Software", "Linked To"])
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tree.itemDoubleClicked.connect(lambda _it, _c: self._on_link())
        pk.addWidget(self.tree, 1)
        layout.addWidget(self.picker, 1)
        self.picker.setVisible(self.current_binding is None)
        self._populate()

        self.link_btn = QPushButton("Link")
        self.link_btn.setObjectName("PrimaryButton")
        self.link_btn.clicked.connect(self._on_link)
        self.link_btn.setVisible(self.current_binding is None)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=close_btn, primary_button=self.link_btn))

    def _populate(self) -> None:
        rows: list[tuple[int, str, str, str, str, str]] = []
        for proj in self.hub.list_projects():
            proot = Path(proj.local_path)
            if not proot.is_dir():
                continue
            for comp in discover_project_components(proot):
                try:
                    snap = load_component_snapshot(proot, comp)
                except Exception:
                    continue
                linked = snap.resolve_link.project_name if snap.resolve_link else ""
                rows.append((0 if snap.software == "resolve" else 1, proj.name, comp, snap.software, linked, str(proot)))
        rows.sort(key=lambda r: (r[0], r[1].lower(), r[2].lower()))
        self.tree.clear()
        for _, pname, comp, sw, linked, proot in rows:
            it = QTreeWidgetItem(self.tree, [pname, comp, sw, linked])
            it.setData(0, Qt.ItemDataRole.UserRole, {"project_name": pname, "component_path": comp, "project_root": proot})
        if self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            hay = " ".join(it.text(c) for c in range(4)).lower()
            it.setHidden(bool(needle) and needle not in hay)

    def _on_change(self) -> None:
        self.current_box.setVisible(False)
        self.picker.setVisible(True)
        self.link_btn.setVisible(True)

    def _project_root_for(self, obol_project: str) -> Optional[Path]:
        for proj in self.hub.list_projects():
            if proj.name == obol_project:
                return Path(proj.local_path)
        return None

    def _write_result(self, payload: dict[str, Any]) -> None:
        if self.result_file is not None:
            _write_result_json(self.result_file, payload)

    def _clear_current(self) -> None:
        """Removes the existing link (component side + reverse binding) for the open Resolve project."""
        if not self.current_binding:
            return
        proot = self._project_root_for(self.current_binding["project_name"])
        comp = self.current_binding["component_path"]
        if proot is not None and proot.is_dir():
            try:
                snap = load_component_snapshot(proot, comp)
                if snap.resolve_link and snap.resolve_link.project_name == self.resolve_project:
                    self.workspace.set_resolve_link(proot, comp, None)
            except Exception:
                pass
        self.bridge.remove_project_binding(
            self.resolve_project,
            database_name=str(self.context_data.get("database_name") or ""),
            folder_path=str(self.context_data.get("folder_path") or ""),
        )

    def _on_unlink(self, confirm: bool = True) -> None:
        if confirm and not confirm_destructive_action(
            self,
            "Unlink Resolve Project",
            f"Unlink '{self.resolve_project}' from its Obol component?",
            confirm_label="Unlink",
            informative_text="This only removes the link in Obol. The Resolve project and all saved versions in working/ are kept.",
        ):
            return
        self._clear_current()
        self.unlinked = True
        self._write_result({"unlinked": True, "resolve_project": self.resolve_project})
        self.accept()

    def _on_link(self) -> None:
        if not self.resolve_project:
            QMessageBox.warning(self, "Link", "Open a project in Resolve first.")
            return
        it = self.tree.currentItem()
        entry = it.data(0, Qt.ItemDataRole.UserRole) if it is not None else None
        if not isinstance(entry, dict):
            QMessageBox.information(self, "Link", "Select an Obol component first.")
            return
        if self.current_binding and (
            self.current_binding["project_name"],
            self.current_binding["component_path"],
        ) != (entry["project_name"], entry["component_path"]):
            self._clear_current()
        link = ResolveProjectLink(
            project_name=self.resolve_project,
            database_name=str(self.context_data.get("database_name") or ""),
            database_type=str(self.context_data.get("database_type") or ""),
            folder_path=str(self.context_data.get("folder_path") or ""),
        )
        self.workspace.set_resolve_link(Path(entry["project_root"]), entry["component_path"], link)
        self.linked_to = (entry["project_name"], entry["component_path"])
        self._write_result({
            "linked": {"project_name": entry["project_name"], "component_path": entry["component_path"]},
            "resolve_project": self.resolve_project,
        })
        self.accept()


class ResolveLinkedProjectsPickerDialog(QDialog):
    """In-Resolve picker (mode='projects') to switch to any Obol-linked Resolve project."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ResolveBridgeClient,
        context_data: Optional[dict[str, Any]] = None,
        result_file: Optional[Path] = None,
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.context_data = dict(context_data or {})
        self.result_file = result_file

        self.setWindowTitle("Obol — Open Linked DaVinci Resolve Project")
        self.resize(640, 420)

        layout = QVBoxLayout(self)
        cur_proj = str(self.context_data.get("project_name", "") or "")
        layout.addWidget(QLabel(f"Active Resolve Project: <b>{cur_proj or '(None)'}</b>"))

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(["Obol Project", "Component", "Resolve Project", "Folder / DB"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemDoubleClicked.connect(lambda _it, _c: self._on_open())
        layout.addWidget(self.tree, 1)

        for entry in self.workspace.list_resolve_linked_components():
            loc = " / ".join(p for p in (entry.get("database_name"), entry.get("folder_path")) if p) or "Default"
            it = QTreeWidgetItem(
                self.tree,
                [entry["obol_project"], entry["component_path"], entry["resolve_project"], loc],
            )
            it.setData(0, Qt.ItemDataRole.UserRole, entry)

        self.open_btn = QPushButton("Open in Resolve")
        self.open_btn.setObjectName("PrimaryButton")
        self.open_btn.clicked.connect(self._on_open)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=close_btn, primary_button=self.open_btn))

    def _on_open(self) -> None:
        it = self.tree.currentItem()
        if it is None:
            QMessageBox.information(self, "Open Linked Project", "Select a linked Obol component first.")
            return
        entry = it.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(entry, dict):
            return
        params = {
            "project_name": entry["resolve_project"],
            "database_name": entry.get("database_name", ""),
            "database_type": entry.get("database_type", ""),
            "folder_path": entry.get("folder_path", ""),
            "create_if_missing": True,
            "seed_drp": entry.get("latest_drp", ""),
        }
        if self.result_file is not None:
            _write_result_json(self.result_file, {"action": "open_project", "params": params})
            self.accept()
            return
        try:
            self.bridge.open_project(
                entry["resolve_project"],
                database_name=entry.get("database_name", ""),
                database_type=entry.get("database_type", ""),
                folder_path=entry.get("folder_path", ""),
                create_if_missing=True,
                seed_drp=Path(entry["latest_drp"]) if entry.get("latest_drp") else None,
            )
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "Open Failed", str(exc))


def launch_resolve_dialog(
    hub: ObolHub,
    mode: str,
    context_file: str = "",
    result_file: str = "",
    project: str = "",
    component: str = "",
) -> int:
    """Standalone PySide6 entrypoint for DaVinci Resolve Lua scripts (`obol resolve ui --mode ...`)."""
    app = QApplication.instance() or QApplication(sys.argv)
    icon_path = Path(__file__).parent / "assets" / "obol_icon.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    apply_studio_dark_theme(app)

    ctx_data: dict[str, Any] = {}
    if context_file and Path(context_file).is_file():
        try:
            loaded = json.loads(Path(context_file).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                ctx_data = loaded
        except (OSError, json.JSONDecodeError):
            ctx_data = {}

    res_path = Path(result_file) if result_file else None
    workspace = ObolWorkspace(hub)
    bridge = ResolveBridgeClient(hub, allow_studio_api=(QApplication.platformName() != "offscreen"))

    if mode == "import":
        dlg: QDialog = ResolveImportDialog(
            None,
            hub,
            workspace,
            bridge,
            context_data=ctx_data,
            result_file=res_path,
            default_project=project,
            default_component=component,
        )
    elif mode == "publish":
        dlg = ResolveExportPublishDialog(
            None,
            hub,
            workspace,
            bridge,
            context_data=ctx_data,
            result_file=res_path,
            default_project=project,
            default_component=component,
        )
    elif mode == "link":
        dlg = ResolveLinkThisProjectDialog(
            None,
            hub,
            workspace,
            bridge,
            context_data=ctx_data,
            result_file=res_path,
        )
    elif mode == "projects":
        dlg = ResolveLinkedProjectsPickerDialog(
            None,
            hub,
            workspace,
            bridge,
            context_data=ctx_data,
            result_file=res_path,
        )
    else:
        from obol.gui.integrations_dialog import IntegrationsManagerDialog

        dlg = IntegrationsManagerDialog(None, hub, initial_dcc="resolve")

    dlg.exec()
    return 0
