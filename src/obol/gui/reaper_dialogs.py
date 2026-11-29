"""Focused PySide6 companion dialogs for REAPER DAW integration (Open, Import/Update, Hybrid Export/Publish, Setup)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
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
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from obol.core.models import default_deliverables_for
from obol.core.hub import ObolHub
from obol.core.models import VersionBundle
from obol.core.storage import discover_project_components, load_component_snapshot
from obol.core.workspace import ObolWorkspace, WorkingFileContext
from obol.gui.components import (
    DCCAssetBrowserWidget,
    DialogFooter,
    remember_dialog_fields,
    repolish,
    cached_importable_assets,
    run_with_busy_state,
)
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.media_manager_dialog import DCCMediaManagerWidget
from obol.plugins.media_registry import DCCMediaRegistry
from obol.plugins.base import launch_file_with_profile
from obol.plugins.reaper_bridge import (
    ReaperBridgeClient,
    detect_reaper_resource_dir,
    parse_reaper_render_presets,
)


_repolish = repolish


class ReaperOpenDialog(QDialog):
    """Browse Obol projects/components/versions and open directly in REAPER."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ReaperBridgeClient,
        active_rpp: str = "",
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.opened_path: Optional[Path] = None

        self.setWindowTitle("Obol — Open Working .rpp in REAPER")
        self.resize(780, 500)

        ctx = self.workspace.resolve_working_file_context(Path(active_rpp)) if active_rpp else None

        layout = QVBoxLayout(self)
        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("Project:"))
        self.project_combo = QComboBox()
        for p in self.hub.list_projects():
            self.project_combo.addItem(p.name, p.local_path)
        top_row.addWidget(self.project_combo, 1)

        self.bridge_pill = QLabel()
        self._update_bridge_pill()
        top_row.addWidget(self.bridge_pill)
        layout.addLayout(top_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.comp_tree = QTreeWidget()
        self.comp_tree.setHeaderLabels(["Component", "Software"])
        self.comp_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.comp_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        splitter.addWidget(self.comp_tree)

        self.ver_tree = QTreeWidget()
        self.ver_tree.setRootIsDecorated(False)
        self.ver_tree.setAlternatingRowColors(True)
        self.ver_tree.setHeaderLabels(["Version", "File", "Created", "Note"])
        self.ver_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.ver_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.ver_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.ver_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.ver_tree.setColumnWidth(1, 180)
        splitter.addWidget(self.ver_tree)
        splitter.setSizes([250, 510])
        layout.addWidget(splitter, 1)

        opts_row = QHBoxLayout()
        self.new_tab_chk = QCheckBox("Open in new REAPER project tab")
        opts_row.addWidget(self.new_tab_chk)
        opts_row.addStretch()
        layout.addLayout(opts_row)

        self.open_btn = QPushButton("Open in REAPER")
        self.open_btn.setObjectName("PrimaryButton")
        self.open_btn.clicked.connect(self._on_open_selected)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(
            DialogFooter(
                self,
                cancel_button=cancel_btn,
                primary_button=self.open_btn,
            )
        )

        self.project_combo.currentIndexChanged.connect(self._reload_components)
        self.comp_tree.currentItemChanged.connect(self._reload_versions)
        self.ver_tree.itemDoubleClicked.connect(lambda _it, _c: self._on_open_selected())

        # Pre-select context or last active project
        target_proj = ctx.project_name if ctx else self.hub.config.last_active_project
        if target_proj:
            idx = self.project_combo.findText(target_proj)
            if idx >= 0:
                self.project_combo.setCurrentIndex(idx)
        self._reload_components(preselect_comp=(ctx.component_path if ctx else ""), preselect_ver=(ctx.working_version if ctx else None))
        remember_dialog_fields(self, "reaper_open", {"new_tab": self.new_tab_chk})

    def _update_bridge_pill(self) -> None:
        st = self.bridge.get_state()
        if st.connected:
            self.bridge_pill.setText(f"REAPER Connected ({st.reaper_version or 'live'})")
            self.bridge_pill.setObjectName("StatusPillOnline")
        else:
            self.bridge_pill.setText("REAPER Bridge Offline (OS launch fallback)")
            self.bridge_pill.setObjectName("StatusPillLocal")
        _repolish(self.bridge_pill)

    def _current_project_root(self) -> Optional[Path]:
        raw = self.project_combo.currentData()
        return Path(str(raw)) if raw else None

    def _reload_components(self, _idx: int = 0, preselect_comp: str = "", preselect_ver: Optional[int] = None) -> None:
        self.comp_tree.clear()
        self.ver_tree.clear()
        proot = self._current_project_root()
        if not proot or not proot.is_dir():
            return
        first_item: Optional[QTreeWidgetItem] = None
        target_item: Optional[QTreeWidgetItem] = None
        for comp in discover_project_components(proot):
            snap = load_component_snapshot(proot, comp)
            it = QTreeWidgetItem(self.comp_tree, [comp, snap.software])
            it.setData(0, Qt.ItemDataRole.UserRole, comp)
            if first_item is None:
                first_item = it
            if preselect_comp and comp == preselect_comp:
                target_item = it
        chosen = target_item or first_item
        if chosen is not None:
            self.comp_tree.setCurrentItem(chosen)
            self._reload_versions(chosen, None, preselect_ver=preselect_ver)

    def _reload_versions(
        self,
        current: Optional[QTreeWidgetItem],
        _prev: Optional[QTreeWidgetItem] = None,
        preselect_ver: Optional[int] = None,
    ) -> None:
        self.ver_tree.clear()
        proot = self._current_project_root()
        if not proot or current is None:
            return
        comp = str(current.data(0, Qt.ItemDataRole.UserRole) or "")
        if not comp:
            return
        snap = load_component_snapshot(proot, comp)
        target_item: Optional[QTreeWidgetItem] = None
        for w in reversed(snap.working_versions):
            it = QTreeWidgetItem(
                self.ver_tree,
                [
                    w.version_label,
                    Path(w.primary_file).name if w.primary_file else "—",
                    w.created_at.replace("T", " ")[:16] if w.created_at else "—",
                    w.comment,
                ],
            )
            it.setData(0, Qt.ItemDataRole.UserRole, w.version)
            it.setData(1, Qt.ItemDataRole.UserRole, str((proot / comp / w.primary_file).resolve()) if w.primary_file else "")
            if target_item is None or (preselect_ver is not None and w.version == preselect_ver):
                target_item = it
        if target_item is not None:
            self.ver_tree.setCurrentItem(target_item)

    def _open_rpp_target(self, target_file: Path) -> None:
        if not target_file.is_file():
            QMessageBox.warning(self, "Open in REAPER", f"Working file does not exist on disk:\n{target_file}")
            return
        if self.bridge.is_connected():
            try:
                self.bridge.open_project(target_file, new_tab=self.new_tab_chk.isChecked())
                self.opened_path = target_file
                self.accept()
                return
            except Exception as exc:
                QMessageBox.warning(self, "REAPER Bridge Error", str(exc))
                return
        prof = self.hub.get_software_profile("reaper")
        launch_file_with_profile(target_file, prof)
        self.opened_path = target_file
        self.accept()

    def _on_open_selected(self) -> None:
        curr = self.ver_tree.currentItem()
        if curr is None:
            return
        raw_path = str(curr.data(1, Qt.ItemDataRole.UserRole) or "")
        if raw_path:
            self._open_rpp_target(Path(raw_path))


class ReaperImportDialog(QDialog):
    """Browse repo/ & published/ deliverables to import into REAPER, and update outdated MIDI/media takes in the active session."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ReaperBridgeClient,
        active_rpp: str = "",
        initial_tab: int = 0,
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.active_rpp = active_rpp
        self._offline_rpp_mode = False
        self._ctx: Optional[WorkingFileContext] = (
            self.workspace.resolve_working_file_context(Path(active_rpp)) if active_rpp else None
        )

        self.setWindowTitle("Obol — Import && Update MIDI / Media in REAPER")
        self.resize(940, 590)

        layout = QVBoxLayout(self)

        hdr = QHBoxLayout()
        ctx_text = (
            f"Active Session: <b>{self._ctx.project_name} / {self._ctx.component_path}</b> (working/v{self._ctx.working_version:03d})"
            if self._ctx
            else "Active Session: Outside an Obol working folder"
        )
        self.ctx_label = QLabel(ctx_text)
        hdr.addWidget(self.ctx_label, 1)
        self.bridge_pill = QLabel()
        self._refresh_bridge_pill()
        hdr.addWidget(self.bridge_pill)
        layout.addLayout(hdr)

        self.tabs = QTabWidget()

        # Tab 1: Browse & Import
        tab_browse = QWidget()
        tb_layout = QVBoxLayout(tab_browse)

        self.browser = DCCAssetBrowserWidget(self, search_placeholder="Filter assets or filenames…")
        self.project_combo = self.browser.project_combo
        for p in self.hub.list_projects():
            self.project_combo.addItem(p.name, p.local_path)
        self.scope_combo = self.browser.scope_combo
        self.search_edit = self.browser.search_edit
        self.asset_tree = self.browser.asset_tree
        self.asset_tree.setHeaderLabels(["File / Asset", "Kind", "Component", "Version", "Note"])
        tb_layout.addWidget(self.browser, 1)

        import_row = QHBoxLayout()
        import_row.addWidget(QLabel("Insert Mode:"))
        self.insert_mode_combo = QComboBox()
        self.insert_mode_combo.addItem("New Track(s)", "new_track")
        self.insert_mode_combo.addItem("Selected Track at Edit Cursor", "cursor_track")
        self.insert_mode_combo.addItem("New Take on Selected Item", "new_take")
        import_row.addWidget(self.insert_mode_combo)
        import_row.addStretch()
        self.import_btn = QPushButton("Import Selected into REAPER")
        self.import_btn.setObjectName("PrimaryButton")
        self.import_btn.clicked.connect(self._on_import_selected)
        import_row.addWidget(self.import_btn)
        tb_layout.addLayout(import_row)
        self.tabs.addTab(tab_browse, "Browse && Import")

        # Tab 2: Session asset updates — the shared DCC Media Manager widget, locked to REAPER
        tab_updates = QWidget()
        tu_layout = QVBoxLayout(tab_updates)
        self.media_registry = DCCMediaRegistry(self.hub, reaper_bridge=self.bridge)
        self.media_widget = DCCMediaManagerWidget(
            tab_updates,
            self.hub,
            self.workspace,
            self.media_registry,
            dcc_key="reaper",
            project_name=self._ctx.project_name if self._ctx else "",
            component_path=self._ctx.component_path if self._ctx else "",
        )
        tu_layout.addWidget(self.media_widget)
        self.tabs.addTab(tab_updates, "Session Asset Updates")
        # Names kept for scripts/tests that drive the dialog directly
        self.updates_table = self.media_widget.media_table
        self.show_external_chk = self.media_widget.show_external_chk
        self.scan_btn = self.media_widget.scan_btn
        self.select_outdated_btn = self.media_widget.select_outdated_btn
        self.select_none_btn = self.media_widget.select_none_btn
        self.version_down_btn = self.media_widget.version_down_btn
        self.set_latest_btn = self.media_widget.set_latest_btn
        self.apply_updates_btn = self.media_widget.apply_btn
        self.update_mode_combo = self.media_widget.update_mode_combo
        self.midi_mode_combo = self.media_widget.midi_mode_combo
        self.match_length_chk = self.media_widget.match_length_chk

        layout.addWidget(self.tabs, 1)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=close_btn))

        if self._ctx:
            idx = self.project_combo.findText(self._ctx.project_name)
            if idx >= 0:
                self.project_combo.setCurrentIndex(idx)
        elif self.hub.config.last_active_project:
            idx = self.project_combo.findText(self.hub.config.last_active_project)
            if idx >= 0:
                self.project_combo.setCurrentIndex(idx)

        self.project_combo.currentIndexChanged.connect(self._populate_asset_tree)
        self.scope_combo.currentIndexChanged.connect(self._populate_asset_tree)
        self.search_edit.textChanged.connect(self._populate_asset_tree)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self._populate_asset_tree()

        if 0 <= initial_tab < self.tabs.count():
            self.tabs.setCurrentIndex(initial_tab)
        if initial_tab == 1:
            self.scan_session_updates(silent_if_offline=True)
        remember_dialog_fields(self, "reaper_import", {"insert_mode": self.insert_mode_combo, "update_mode": self.update_mode_combo, "midi_mode": self.midi_mode_combo, "match_length": self.match_length_chk, "show_external": self.show_external_chk}, save_on_close=True)

    def _refresh_bridge_pill(self) -> None:
        st = self.bridge.get_state()
        if st.connected:
            self.bridge_pill.setText(f"REAPER Connected ({st.reaper_version or 'live'})")
            self.bridge_pill.setObjectName("StatusPillOnline")
        else:
            self.bridge_pill.setText("REAPER Bridge Offline")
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
        curr_comp = self._ctx.component_path if (self._ctx and self._ctx.project_root.resolve() == proot.resolve()) else ""
        # When scope is 'repo' and we know curr_comp, restrict repo assets to curr_comp; otherwise list all
        items = cached_importable_assets(
            self, self.workspace, proot, (curr_comp if scope == "repo" else "")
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

    def _on_import_selected(self) -> None:
        selected = self.asset_tree.selectedItems()
        if not selected:
            QMessageBox.information(self, "Import into REAPER", "Select one or more files first.")
            return
        if not self.bridge.is_connected():
            QMessageBox.warning(
                self,
                "REAPER Bridge Offline",
                "REAPER Bridge is not running. Start REAPER (with Obol Bridge enabled) first.",
            )
            return

        entries = [it.data(0, Qt.ItemDataRole.UserRole) for it in selected if it.data(0, Qt.ItemDataRole.UserRole)]
        paths = [Path(e["file_path"]) for e in entries]
        mode = str(self.insert_mode_combo.currentData() or "new_track")
        raw_root = self.project_combo.currentData()
        proj_root_str = str(Path(str(raw_root)).resolve()) if raw_root else ""
        metas = [
            {
                "project_root": proj_root_str,
                "scope": e["scope"],
                "component": e["component"],
                "asset_key": e["asset_key"],
                "version": e["version"],
                "file_path": str(Path(e["file_path"]).resolve()),
                "file_name": e["file_name"],
                "media_kind": "midi" if Path(str(e["file_path"])).suffix.lower() in (".mid", ".midi") else "media",
            }
            for e in entries
        ]
        meta = metas[0] if len(metas) == 1 else {}
        try:
            res = self.bridge.insert_media(paths, mode=mode, asset_meta=meta, asset_metas=metas)
            QMessageBox.information(
                self,
                "Imported into REAPER",
                f"Inserted {res.get('inserted', len(paths))} file(s) into REAPER ({mode}).",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))

    def _on_tab_changed(self, idx: int) -> None:
        if idx == 1:
            self.scan_session_updates(silent_if_offline=True)

    def _sync_media_context(self) -> None:
        raw_root = self.project_combo.currentData()
        proot = self._ctx.project_root if self._ctx else (Path(str(raw_root)) if raw_root else None)
        rpp = Path(self.active_rpp) if self.active_rpp else None
        # Live session when the bridge is up; otherwise relink the working .rpp on disk
        use_file = bool(rpp and rpp.is_file() and rpp.suffix.lower() == ".rpp" and not self.bridge.is_connected())
        self.media_widget.set_context(
            project_root=proot,
            project_name=self._ctx.project_name if self._ctx else self.project_combo.currentText(),
            target_file=rpp if use_file else None,
            clear_target_file=not use_file,
        )

    def scan_session_updates(self, silent_if_offline: bool = False) -> None:
        self._refresh_bridge_pill()
        self._sync_media_context()
        if self.media_widget.target_file is None and not self.bridge.is_connected():
            msg = "REAPER Bridge offline — start REAPER (with Obol Bridge) or open a working .rpp to scan."
            self.media_widget.feedback_banner.set_feedback(msg, "warn")
            if not silent_if_offline:
                QMessageBox.warning(self, "REAPER Bridge Offline", "Open REAPER with Obol Bridge active to scan the session.")
            return
        self.media_widget.scan(silent=silent_if_offline)

    def _on_apply_updates(self) -> None:
        self._sync_media_context()
        self.media_widget.apply_changes()



class ReaperExportPublishDialog(QDialog):
    """Hybrid REAPER Export & Publish dialog (One-Click Direct Render, Pre-Filled Native Dialog, or Existing Files)."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        bridge: ReaperBridgeClient,
        active_rpp: str = "",
        default_project: str = "",
        default_component: str = "",
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.bridge = bridge
        self.published_bundle: Optional[VersionBundle] = None

        st = self.bridge.get_state()
        resolved_rpp = active_rpp or st.active_rpp
        self.active_rpp = resolved_rpp
        self._ctx: Optional[WorkingFileContext] = (
            self.workspace.resolve_working_file_context(Path(resolved_rpp)) if resolved_rpp else None
        )

        self.setWindowTitle("Obol — Export && Publish from REAPER")
        self.resize(650, 580)

        layout = QVBoxLayout(self)

        # Context Banner + Manual Fallback
        banner = QFrame()
        banner.setObjectName("PanelCard")
        b_layout = QVBoxLayout(banner)
        if self._ctx:
            b_lbl = QLabel(
                f"Resolved Obol Context: <b>{self._ctx.project_name} / {self._ctx.component_path}</b> "
                f"← <code>working/v{self._ctx.working_version:03d}</code>"
            )
            b_layout.addWidget(b_lbl)
        else:
            b_lbl = QLabel("Active .rpp is outside an Obol working folder — choose target Project & Component:")
            b_lbl.setObjectName("WarningText")
            b_layout.addWidget(b_lbl)

        ctx_form = QFormLayout()
        self.project_combo = QComboBox()
        for p in self.hub.list_projects():
            self.project_combo.addItem(p.name, p.local_path)
        self.component_combo = QComboBox()
        self.working_ver_combo = QComboBox()
        ctx_form.addRow("Project:", self.project_combo)
        ctx_form.addRow("Component:", self.component_combo)
        ctx_form.addRow("Source Working:", self.working_ver_combo)
        b_layout.addLayout(ctx_form)
        if self._ctx:
            self.project_combo.setVisible(False)
            self.component_combo.setVisible(False)
            self.working_ver_combo.setVisible(False)
            for row_idx in range(ctx_form.rowCount()):
                lbl = ctx_form.itemAt(row_idx, QFormLayout.ItemRole.LabelRole)
                if lbl and lbl.widget():
                    lbl.widget().setVisible(False)
        layout.addWidget(banner)

        # Deliverable Metadata
        deliv_form = QFormLayout()
        self.deliverable_combo = QComboBox()
        self.deliverable_combo.setEditable(True)
        self.target_ver_combo = QComboBox()
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Release notes (e.g., Rough mix v2, Mastered 24-bit WAV)")
        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("comma-separated tags")
        deliv_form.addRow("Deliverable Name:", self.deliverable_combo)
        deliv_form.addRow("Target Version:", self.target_ver_combo)
        deliv_form.addRow("Note:", self.note_edit)
        deliv_form.addRow("Tags:", self.tags_edit)
        layout.addLayout(deliv_form)

        # Hybrid Render Method
        method_row = QHBoxLayout()
        method_row.addWidget(QLabel("Export Method:"))
        self.method_combo = QComboBox()
        self.method_combo.addItem("One-Click Direct Render (Headless REAPER Render)", "direct")
        self.method_combo.addItem("REAPER Native Render Dialog (Pre-Filled Path)", "native_dialog")
        self.method_combo.addItem("Publish Existing Rendered File(s)...", "existing")
        method_row.addWidget(self.method_combo, 1)
        layout.addLayout(method_row)

        self.method_stack = QStackedWidget()

        # Page 0: One-Click Direct Render
        page_direct = QFrame()
        page_direct.setObjectName("PanelCard")
        pd_form = QFormLayout(page_direct)
        self.render_source_combo = QComboBox()
        self.render_source_combo.addItem("Master Mix (Current Render Settings)", "master")
        self.render_source_combo.addItem("Selected Tracks (Stems)", "stems_selected")
        self.render_source_combo.addItem("Master Mix + Stems", "master_and_stems")
        self.render_source_combo.addItem("Region Render Matrix", "regions")

        self.render_bounds_combo = QComboBox()
        self.render_bounds_combo.addItem("Entire Project", "entire")
        self.render_bounds_combo.addItem("Time Selection", "time_selection")
        self.render_bounds_combo.addItem("All Project Regions", "regions")

        self.preset_combo = QComboBox()
        self.preset_combo.addItem("(Current Project Render Format)", "")
        presets = st.render_presets or parse_reaper_render_presets(detect_reaper_resource_dir())
        for pr in presets:
            self.preset_combo.addItem(pr, pr)

        self.direct_pattern_edit = QLineEdit()
        self.direct_pattern_edit.setPlaceholderText("Leave blank for default or use $track / $project")
        pd_form.addRow("Render Source:", self.render_source_combo)
        pd_form.addRow("Render Bounds:", self.render_bounds_combo)
        pd_form.addRow("Render Preset:", self.preset_combo)
        pd_form.addRow("Filename Pattern:", self.direct_pattern_edit)
        self.method_stack.addWidget(page_direct)

        # Page 1: Native REAPER Render Dialog
        page_native = QFrame()
        page_native.setObjectName("PanelCard")
        pn_layout = QVBoxLayout(page_native)
        pn_info = QLabel(
            "Prepares <code>published/&lt;deliverable&gt;/vNNN/</code>, points REAPER's Render Output Directory "
            "directly to it, opens REAPER's native <b>Render to File</b> dialog so you can adjust any format/wildcards, "
            "and automatically registers all rendered outputs when the dialog closes."
        )
        pn_info.setWordWrap(True)
        pn_layout.addWidget(pn_info)
        pn_form = QFormLayout()
        self.native_pattern_edit = QLineEdit()
        self.native_pattern_edit.setPlaceholderText("Optional pre-filled filename/wildcard pattern (e.g., $project)")
        pn_form.addRow("Initial Pattern:", self.native_pattern_edit)
        pn_layout.addLayout(pn_form)
        pn_layout.addStretch()
        self.method_stack.addWidget(page_native)

        # Page 2: Existing Files
        page_existing = QFrame()
        page_existing.setObjectName("PanelCard")
        pe_layout = QVBoxLayout(page_existing)
        self.existing_files_list = QListWidget()
        pe_layout.addWidget(self.existing_files_list, 1)
        pe_btns = QHBoxLayout()
        add_files_btn = QPushButton("Browse Files...")
        add_files_btn.clicked.connect(self._browse_existing_files)
        rem_file_btn = QPushButton("Remove Selected")
        rem_file_btn.clicked.connect(self._remove_existing_file)
        pe_btns.addWidget(add_files_btn)
        pe_btns.addWidget(rem_file_btn)
        pe_btns.addStretch()
        pe_layout.addLayout(pe_btns)
        self.method_stack.addWidget(page_existing)

        layout.addWidget(self.method_stack, 1)

        # Pipeline Options
        self.save_before_chk = QCheckBox("Save active .rpp before rendering")
        self.save_before_chk.setChecked(True)
        self.collect_before_chk = QCheckBox("Scan && collect external media into repo/ before publishing")
        self.vup_after_chk = QCheckBox("Version Up working .rpp after publish")
        layout.addWidget(self.save_before_chk)
        layout.addWidget(self.collect_before_chk)
        layout.addWidget(self.vup_after_chk)

        self.export_btn = QPushButton("Export && Publish")
        self.export_btn.setObjectName("PrimaryButton")
        self.export_btn.clicked.connect(self._on_execute)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(DialogFooter(self, cancel_button=cancel_btn, primary_button=self.export_btn))

        self.method_combo.currentIndexChanged.connect(self.method_stack.setCurrentIndex)
        self.project_combo.currentIndexChanged.connect(self._reload_components)
        self.component_combo.currentIndexChanged.connect(self._reload_component_details)
        self.deliverable_combo.currentTextChanged.connect(self._reload_target_versions)

        init_proj = self._ctx.project_name if self._ctx else (default_project or self.hub.config.last_active_project)
        if init_proj:
            idx = self.project_combo.findText(init_proj)
            if idx >= 0:
                self.project_combo.setCurrentIndex(idx)
        self._reload_components(preselect_comp=(self._ctx.component_path if self._ctx else default_component))
        remember_dialog_fields(self, "reaper_export", {"method": self.method_combo, "render_source": self.render_source_combo, "render_bounds": self.render_bounds_combo, "preset": self.preset_combo, "save_before": self.save_before_chk, "collect_before": self.collect_before_chk, "vup_after": self.vup_after_chk})

    def _current_target(self) -> tuple[Optional[Path], str, int]:
        if self._ctx:
            return self._ctx.project_root, self._ctx.component_path, self._ctx.working_version
        raw_root = self.project_combo.currentData()
        proot = Path(str(raw_root)) if raw_root else None
        comp = str(self.component_combo.currentData() or self.component_combo.currentText())
        w_ver = int(self.working_ver_combo.currentData() or 1)
        return proot, comp, w_ver

    def _reload_components(self, _idx: int = 0, preselect_comp: str = "") -> None:
        self.component_combo.blockSignals(True)
        self.component_combo.clear()
        raw_root = self.project_combo.currentData()
        if raw_root and Path(str(raw_root)).is_dir():
            for comp in discover_project_components(Path(str(raw_root))):
                self.component_combo.addItem(comp, comp)
        if preselect_comp:
            idx = self.component_combo.findData(preselect_comp)
            if idx >= 0:
                self.component_combo.setCurrentIndex(idx)
        self.component_combo.blockSignals(False)
        self._reload_component_details()

    def _reload_component_details(self) -> None:
        proot, comp, _ = self._current_target()
        self.working_ver_combo.clear()
        self.deliverable_combo.blockSignals(True)
        curr_deliv = self.deliverable_combo.currentText().strip() or "main"
        self.deliverable_combo.clear()
        defaults = default_deliverables_for("reaper")
        if proot and comp and proot.is_dir():
            snap = load_component_snapshot(proot, comp)
            for w in reversed(snap.working_versions):
                self.working_ver_combo.addItem(w.version_label, w.version)
            existing = list(snap.published_deliverables.keys())
            for d in list(dict.fromkeys(existing + defaults)):
                self.deliverable_combo.addItem(d)
        else:
            for d in defaults:
                self.deliverable_combo.addItem(d)
        self.deliverable_combo.setCurrentText(curr_deliv)
        self.deliverable_combo.blockSignals(False)
        self._reload_target_versions()

    def _reload_target_versions(self) -> None:
        proot, comp, _ = self._current_target()
        self.target_ver_combo.clear()
        next_v = 1
        existing_vers: list[int] = []
        if proot and comp and proot.is_dir():
            snap = load_component_snapshot(proot, comp)
            deliv_key = self.workspace.normalize_deliverable_name(self.deliverable_combo.currentText())
            deliv = snap.published_deliverables.get(deliv_key)
            if deliv and deliv.versions:
                existing_vers = sorted((v.version for v in deliv.versions), reverse=True)
                next_v = max(existing_vers) + 1
        self.target_ver_combo.addItem(f"New Release (v{next_v:03d})", None)
        for ev in existing_vers:
            self.target_ver_combo.addItem(f"Add to existing v{ev:03d}/", ev)
        if not self.direct_pattern_edit.text().strip():
            dname = self.workspace.normalize_deliverable_name(self.deliverable_combo.currentText())
            self.direct_pattern_edit.setPlaceholderText(f"Default: {dname}_v{next_v:03d} (or $track for stems)")

    def _browse_existing_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Select Rendered Deliverable Files")
        for f in files:
            self.existing_files_list.addItem(f)

    def _remove_existing_file(self) -> None:
        for it in self.existing_files_list.selectedItems():
            self.existing_files_list.takeItem(self.existing_files_list.row(it))

    def _on_execute(self) -> None:
        proot, comp, work_ver = self._current_target()
        if not proot or not comp:
            QMessageBox.warning(self, "Export & Publish", "Please select a valid Obol project and component.")
            return

        method = str(self.method_combo.currentData() or "direct")
        deliv_name = self.workspace.normalize_deliverable_name(self.deliverable_combo.currentText())
        target_ver = self.target_ver_combo.currentData()
        comment = self.note_edit.text().strip()
        tags = [t.strip() for t in self.tags_edit.text().split(",") if t.strip()]

        if method in ("direct", "native_dialog") and not self.bridge.is_connected():
            QMessageBox.warning(
                self,
                "REAPER Bridge Offline",
                "REAPER Bridge is not running. Start REAPER (with Obol Bridge) or choose 'Publish Existing Rendered File(s)'.",
            )
            return

        if method == "existing":
            files = [Path(self.existing_files_list.item(i).text()) for i in range(self.existing_files_list.count())]
            if not files:
                QMessageBox.warning(self, "Publish Files", "Add at least one file to publish.")
                return
        else:
            files = []

        save_before = self.save_before_chk.isChecked()
        collect_before = self.collect_before_chk.isChecked()
        vup_after = self.vup_after_chk.isChecked()
        direct_pattern = self.direct_pattern_edit.text().strip()
        render_mode = str(self.render_source_combo.currentData() or "master")
        bounds = str(self.render_bounds_combo.currentData() or "entire")
        preset_name = str(self.preset_combo.currentData() or "")
        native_pattern = self.native_pattern_edit.text().strip()

        def _work() -> Optional[VersionBundle]:
            if self.bridge.is_connected() and save_before and method in ("direct", "native_dialog"):
                self.bridge.save_project()

            if collect_before and self._ctx:
                collected = self.workspace.collect_external_dependencies(
                    proot, comp, working_version=work_ver
                )
                if collected and self.bridge.is_connected() and self.active_rpp:
                    self.bridge.reload_project(Path(self.active_rpp))

            if method == "existing":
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
            else:
                deliv_path, ver_num, export_dir = self.workspace.prepare_publish_export_folder(
                    proot, comp, deliverable_name=deliv_name, target_version=target_ver
                )
                if method == "direct":
                    pattern = direct_pattern or ("$track" if render_mode == "stems_selected" else f"{deliv_path}_v{ver_num:03d}")
                    self.bridge.render_direct(
                        output_dir=export_dir,
                        pattern=pattern,
                        render_mode=render_mode,
                        bounds=bounds,
                        preset_name=preset_name,
                    )
                else:
                    self.bridge.open_render_dialog(
                        output_dir=export_dir,
                        pattern=native_pattern,
                        restore_after=True,
                    )

                bundle = self.workspace.sync_published_folder(
                    project_root=proot,
                    component_path=comp,
                    deliverable_name=deliv_path,
                    version=ver_num,
                    source_working_version=work_ver,
                    comment=comment,
                )
                if bundle is None:
                    if export_dir.is_dir() and not any(export_dir.iterdir()):
                        export_dir.rmdir()
                    return None
                if tags:
                    self.workspace.update_published_metadata(
                        project_root=proot,
                        component_path=comp,
                        deliverable_name=deliv_path,
                        version=bundle.version,
                        tags=list(dict.fromkeys(list(bundle.tags) + tags)),
                    )

            if vup_after:
                next_bundle = self.workspace.version_up_working(
                    proot,
                    comp,
                    comment=f"Post-publish version up after {deliv_name}/{bundle.version_label}",
                    source_version=work_ver,
                )
                if self.bridge.is_connected():
                    self.bridge.open_project((proot / comp / next_bundle.primary_file).resolve(), noprompt=True)

            return bundle

        def _on_success(bundle: Optional[VersionBundle]) -> None:
            if bundle is None:
                QMessageBox.information(
                    self,
                    "Export Cancelled",
                    "No rendered files were found in the export folder.",
                )
                return
            self.published_bundle = bundle
            QMessageBox.information(
                self,
                "Published Deliverable",
                f"Published {comp}/published/{deliv_name}/{bundle.version_label} ({len(bundle.files)} file(s))!",
            )
            self.accept()

        def _on_error(exc: Exception) -> None:
            QMessageBox.warning(self, "Export & Publish Failed", str(exc))

        run_with_busy_state(
            self,
            _work,
            on_success=_on_success,
            on_error=_on_error,
            disable_widgets=[self.export_btn],
        )


def launch_reaper_dialog(
    hub: ObolHub,
    mode: str,
    active_rpp: str = "",
    project: str = "",
    component: str = "",
) -> int:
    """Standalone PySide6 entrypoint for REAPER action scripts (`obol reaper ui --mode ...`)."""
    app = QApplication.instance() or QApplication(sys.argv)
    icon_path = Path(__file__).parent / "assets" / "obol_icon.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    apply_studio_dark_theme(app)

    workspace = ObolWorkspace(hub)
    bridge = ReaperBridgeClient(hub)

    if mode == "open":
        dlg: QDialog = ReaperOpenDialog(None, hub, workspace, bridge, active_rpp=active_rpp)
    elif mode == "import":
        dlg = ReaperImportDialog(None, hub, workspace, bridge, active_rpp=active_rpp, initial_tab=0)
    elif mode == "update":
        dlg = ReaperImportDialog(None, hub, workspace, bridge, active_rpp=active_rpp, initial_tab=1)
    elif mode == "publish":
        dlg = ReaperExportPublishDialog(
            None,
            hub,
            workspace,
            bridge,
            active_rpp=active_rpp,
            default_project=project,
            default_component=component,
        )
    else:
        from obol.gui.integrations_dialog import IntegrationsManagerDialog

        dlg = IntegrationsManagerDialog(None, hub, initial_dcc="reaper")

    dlg.exec()
    return 0
