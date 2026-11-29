"""Compact pre-filled dialog for converting/deriving a new representation from a Repo or Published file."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from obol.core.derive import (
    DeriveDestination,
    DeriveOperation,
    DeriveSource,
    find_ffmpeg,
    list_operations,
    preview_destination_path,
    suggest_destination,
    suggest_repo_asset_path,
)
from obol.core.hub import ObolHub
from obol.core.models import default_deliverables_for
from obol.core.storage import discover_project_components, load_component_snapshot
from obol.core.workspace import ObolWorkspace
from obol.gui.components import (
    DialogFooter,
    InlineStatusBanner,
    install_no_wheel_guard,
    show_inline_validation,
)
from obol.gui.icons import get_icon
from obol.gui.tokens import ICON_SM, TEXT_WHITE


class DeriveRepresentationDialog(QDialog):
    """Pre-filled dialog to run an operation on a repo/ or published/ file and register the output."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        source: DeriveSource,
        *,
        preselected_op_id: str = "",
        ffmpeg_available: Optional[bool] = None,
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.source = source
        self._operations = list_operations(source.abs_path.suffix)
        self._option_widgets: dict[str, QWidget] = {}
        self._updating_ui = False

        self.setWindowTitle("Convert / Derive Representation")
        self.setMinimumWidth(560)
        self.resize(600, 520)

        mono_font = QFont("Consolas")
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        mono_font.setPointSize(max(9, self.font().pointSize() - 1))

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # ---------------- Source Header ----------------
        src_row = QHBoxLayout()
        src_row.setSpacing(8)
        src_badge = QLabel("Published" if source.kind == "published" else "Repo Asset")
        src_badge.setObjectName("ContextBadge")
        src_path_lbl = QLabel(f"{source.component_path}/{source.rel_path}")
        src_path_lbl.setFont(mono_font)
        src_path_lbl.setWordWrap(True)
        src_row.addWidget(src_badge)
        src_row.addWidget(src_path_lbl, 1)
        layout.addLayout(src_row)

        # ---------------- FFmpeg Availability Warning ----------------
        has_ffmpeg = bool(find_ffmpeg()) if ffmpeg_available is None else bool(ffmpeg_available)
        self.ffmpeg_banner = InlineStatusBanner(self)
        if not has_ffmpeg:
            self.ffmpeg_banner.set_feedback(
                "FFmpeg was not found on PATH. Install FFmpeg to run media conversions.",
                "warn",
            )
        layout.addWidget(self.ffmpeg_banner)

        # ---------------- Operation & Dynamic Options ----------------
        op_form = QFormLayout()
        op_form.setSpacing(6)
        self.op_combo = QComboBox()
        for op in self._operations:
            self.op_combo.addItem(f"{op.label}  [{op.output_extension}]", op.id)
        install_no_wheel_guard(self.op_combo)
        if preselected_op_id:
            idx = self.op_combo.findData(preselected_op_id)
            if idx >= 0:
                self.op_combo.setCurrentIndex(idx)
        op_form.addRow("Operation:", self.op_combo)

        self.op_desc_label = QLabel("")
        self.op_desc_label.setObjectName("MutedText")
        self.op_desc_label.setWordWrap(True)
        op_form.addRow("", self.op_desc_label)
        layout.addLayout(op_form)

        self.options_container = QWidget()
        self.options_form = QFormLayout(self.options_container)
        self.options_form.setContentsMargins(0, 0, 0, 0)
        self.options_form.setSpacing(6)
        layout.addWidget(self.options_container)

        # ---------------- Destination Mode ----------------
        dest_hdr = QLabel("Destination")
        dest_hdr.setObjectName("SectionHeader")
        layout.addWidget(dest_hdr)

        self.dest_group = QButtonGroup(self)

        # 1) Same Published Release
        self.can_same_release = (
            source.kind == "published"
            and bool(source.deliverable_path)
            and source.deliverable_path != "__legacy__"
        )
        self.same_release_box = QWidget()
        sr_layout = QVBoxLayout(self.same_release_box)
        sr_layout.setContentsMargins(0, 0, 0, 0)
        sr_layout.setSpacing(4)
        self.radio_same_release = QRadioButton(
            f"Attach to this release (published/{source.deliverable_path}/v{source.version:03d}/)"
            if self.can_same_release
            else "Attach to this release"
        )
        self.dest_group.addButton(self.radio_same_release)
        sr_layout.addWidget(self.radio_same_release)

        self.same_sub_widget = QWidget()
        sr_sub_form = QFormLayout(self.same_sub_widget)
        sr_sub_form.setContentsMargins(22, 0, 0, 0)
        sr_sub_form.setSpacing(4)
        self.same_label_edit = QLineEdit()
        self.same_label_edit.setPlaceholderText("optional output label, e.g. proxy (blank = automatic)")
        sr_sub_form.addRow("Output Label:", self.same_label_edit)
        sr_layout.addWidget(self.same_sub_widget)
        self.same_release_box.setVisible(self.can_same_release)
        self.radio_same_release.setEnabled(self.can_same_release)
        layout.addWidget(self.same_release_box)

        # 2) Publish to Deliverable
        self.radio_published = QRadioButton("Publish to Deliverable")
        self.dest_group.addButton(self.radio_published)
        layout.addWidget(self.radio_published)

        self.pub_sub_widget = QWidget()
        pub_form = QFormLayout(self.pub_sub_widget)
        pub_form.setContentsMargins(22, 0, 0, 0)
        pub_form.setSpacing(5)
        self.pub_comp_combo = QComboBox()
        self.pub_deliv_combo = QComboBox()
        self.pub_deliv_combo.setEditable(True)
        self.pub_ver_combo = QComboBox()
        self.pub_label_edit = QLineEdit()
        self.pub_label_edit.setPlaceholderText("optional output label")
        install_no_wheel_guard(self.pub_comp_combo, self.pub_deliv_combo, self.pub_ver_combo)
        pub_form.addRow("Component:", self.pub_comp_combo)
        pub_form.addRow("Deliverable:", self.pub_deliv_combo)
        pub_form.addRow("Target Version:", self.pub_ver_combo)
        pub_form.addRow("Output Label:", self.pub_label_edit)
        layout.addWidget(self.pub_sub_widget)

        # 3) Save as Repo Asset
        self.radio_repo = QRadioButton("Save as Repo Asset")
        self.dest_group.addButton(self.radio_repo)
        layout.addWidget(self.radio_repo)

        self.repo_sub_widget = QWidget()
        repo_form = QFormLayout(self.repo_sub_widget)
        repo_form.setContentsMargins(22, 0, 0, 0)
        repo_form.setSpacing(5)
        self.repo_comp_combo = QComboBox()
        self.repo_asset_combo = QComboBox()
        self.repo_asset_combo.setEditable(True)
        install_no_wheel_guard(self.repo_comp_combo, self.repo_asset_combo)
        repo_form.addRow("Component:", self.repo_comp_combo)
        repo_form.addRow("Asset Path:", self.repo_asset_combo)
        layout.addWidget(self.repo_sub_widget)

        # ---------------- Live Output Preview ----------------
        preview_card = QFrame()
        preview_card.setObjectName("PanelCard")
        pv_layout = QVBoxLayout(preview_card)
        pv_layout.setContentsMargins(10, 8, 10, 8)
        pv_layout.setSpacing(2)
        pv_hdr = QLabel("Output File Preview")
        pv_hdr.setObjectName("MutedText")
        self.preview_path_label = QLabel("")
        self.preview_path_label.setFont(mono_font)
        self.preview_path_label.setWordWrap(True)
        pv_layout.addWidget(pv_hdr)
        pv_layout.addWidget(self.preview_path_label)
        layout.addWidget(preview_card)

        # ---------------- Note & Tags ----------------
        meta_form = QFormLayout()
        meta_form.setSpacing(6)
        self.note_edit = QLineEdit()
        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("comma-separated tags")
        meta_form.addRow("Note:", self.note_edit)
        meta_form.addRow("Tags:", self.tags_edit)
        layout.addLayout(meta_form)

        # ---------------- Footer ----------------
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        self.run_btn = QPushButton("Run & Register")
        self.run_btn.setObjectName("PrimaryButton")
        self.run_btn.setIcon(get_icon("convert", TEXT_WHITE, ICON_SM))
        self.run_btn.setDefault(True)
        self.run_btn.setEnabled(has_ffmpeg and bool(self._operations))
        self.run_btn.clicked.connect(self._on_accept)
        layout.addWidget(DialogFooter(self, cancel_button=cancel_btn, primary_button=self.run_btn))

        # Populate components & wire signals
        self._populate_component_combos()

        self.op_combo.currentIndexChanged.connect(self._on_operation_changed)
        self.dest_group.buttonToggled.connect(lambda _btn, _chk: self._on_destination_mode_changed())
        self.same_label_edit.textChanged.connect(lambda _t: self._refresh_preview())

        self.pub_comp_combo.currentIndexChanged.connect(lambda _i: self._reload_publish_deliverables())
        self.pub_deliv_combo.currentTextChanged.connect(lambda _t: self._reload_publish_versions())
        self.pub_ver_combo.currentIndexChanged.connect(lambda _i: self._refresh_preview())
        self.pub_label_edit.textChanged.connect(lambda _t: self._refresh_preview())

        self.repo_comp_combo.currentIndexChanged.connect(lambda _i: self._reload_repo_assets())
        self.repo_asset_combo.currentTextChanged.connect(lambda _t: self._refresh_preview())

        # Initialize controls for initial operation & smart defaults
        self._apply_operation_defaults(initial=True)

    # ---------------- Population & Sync ----------------

    def _populate_component_combos(self) -> None:
        comps = discover_project_components(self.source.project_root)
        if self.source.component_path not in comps:
            comps = [self.source.component_path, *comps]
        for combo in (self.pub_comp_combo, self.repo_comp_combo):
            combo.blockSignals(True)
            combo.clear()
            for comp in comps:
                combo.addItem(comp, comp)
            idx = combo.findData(self.source.component_path)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.blockSignals(False)

    def _on_operation_changed(self) -> None:
        self._apply_operation_defaults(initial=False)

    def _apply_operation_defaults(self, *, initial: bool) -> None:
        if not self._operations:
            self._sync_destination_subpanels()
            self._refresh_preview()
            return
        op = self.selected_operation()
        self.op_desc_label.setText(op.description)
        self._rebuild_option_widgets(op)

        self._updating_ui = True
        try:
            default_dest = suggest_destination(self.workspace, self.source, op)
            if initial:
                if default_dest.mode == "same_release" and self.can_same_release:
                    self.radio_same_release.setChecked(True)
                elif default_dest.mode == "published":
                    self.radio_published.setChecked(True)
                else:
                    self.radio_repo.setChecked(True)

            self.same_label_edit.setText(default_dest.output_label if self.can_same_release else "")
            self.pub_label_edit.setText(op.default_label_suffix if op.output_extension.lower() == self.source.abs_path.suffix.lower() else "")
            self._reload_publish_deliverables()
            self._reload_repo_assets()
        finally:
            self._updating_ui = False

        self._sync_destination_subpanels()
        self._refresh_preview()

    def _rebuild_option_widgets(self, op: DeriveOperation) -> None:
        while self.options_form.rowCount() > 0:
            self.options_form.removeRow(0)
        self._option_widgets.clear()

        self.options_container.setVisible(bool(op.options))
        for opt in op.options:
            if opt.kind == "choice":
                combo = QComboBox()
                for val, lbl in opt.choices:
                    combo.addItem(lbl, val)
                idx = combo.findData(opt.default)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                install_no_wheel_guard(combo)
                self.options_form.addRow(f"{opt.label}:", combo)
                self._option_widgets[opt.key] = combo
            else:
                edit = QLineEdit(opt.default)
                if opt.placeholder:
                    edit.setPlaceholderText(opt.placeholder)
                self.options_form.addRow(f"{opt.label}:", edit)
                self._option_widgets[opt.key] = edit

    def _reload_publish_deliverables(self) -> None:
        comp = str(self.pub_comp_combo.currentData() or self.source.component_path)
        snap = load_component_snapshot(self.source.project_root, comp)
        curr_text = self.pub_deliv_combo.currentText().strip()
        defaults = default_deliverables_for(snap.software)
        names = list(dict.fromkeys([*snap.published_deliverables.keys(), *defaults]))

        self.pub_deliv_combo.blockSignals(True)
        self.pub_deliv_combo.clear()
        for name in names:
            self.pub_deliv_combo.addItem(name)
        if curr_text:
            self.pub_deliv_combo.setCurrentText(curr_text)
        elif names:
            self.pub_deliv_combo.setCurrentText(names[0])
        self.pub_deliv_combo.blockSignals(False)
        self._reload_publish_versions()

    def _reload_publish_versions(self) -> None:
        comp = str(self.pub_comp_combo.currentData() or self.source.component_path)
        snap = load_component_snapshot(self.source.project_root, comp)
        dname = self.workspace.normalize_deliverable_name(self.pub_deliv_combo.currentText() or "main")
        deliv = snap.published_deliverables.get(dname)
        existing_vers = sorted((v.version for v in deliv.versions), reverse=True) if deliv else []
        next_v = (max(existing_vers) + 1) if existing_vers else 1

        self.pub_ver_combo.blockSignals(True)
        self.pub_ver_combo.clear()
        self.pub_ver_combo.addItem(f"New Release (v{next_v:03d})", None)
        for ev in existing_vers:
            self.pub_ver_combo.addItem(f"Add to existing v{ev:03d}/", ev)
        self.pub_ver_combo.blockSignals(False)
        if not self._updating_ui:
            self._refresh_preview()

    def _reload_repo_assets(self) -> None:
        if not self._operations:
            return
        comp = str(self.repo_comp_combo.currentData() or self.source.component_path)
        snap = load_component_snapshot(self.source.project_root, comp)
        op = self.selected_operation()
        suggested = suggest_repo_asset_path(self.workspace, snap, self.source, op)
        choices = list(dict.fromkeys([suggested, *sorted(snap.repo_assets.keys())]))

        self.repo_asset_combo.blockSignals(True)
        self.repo_asset_combo.clear()
        for ap in choices:
            self.repo_asset_combo.addItem(ap)
        self.repo_asset_combo.setCurrentText(suggested)
        self.repo_asset_combo.blockSignals(False)
        if not self._updating_ui:
            self._refresh_preview()

    def _on_destination_mode_changed(self) -> None:
        self._sync_destination_subpanels()
        self._refresh_preview()

    def _sync_destination_subpanels(self) -> None:
        self.same_sub_widget.setVisible(self.can_same_release and self.radio_same_release.isChecked())
        self.pub_sub_widget.setVisible(self.radio_published.isChecked())
        self.repo_sub_widget.setVisible(self.radio_repo.isChecked())

        if self.radio_same_release.isChecked():
            self.note_edit.setPlaceholderText("Leave blank to keep existing release note")
        elif self._operations:
            op = self.selected_operation()
            self.note_edit.setPlaceholderText(f"Auto: {op.label} from {self.source.rel_path}")

    def _refresh_preview(self) -> None:
        if not self._operations:
            self.preview_path_label.setText("No compatible conversion operations for this file.")
            return
        op = self.selected_operation()
        dest = self.build_destination()
        try:
            rel_preview = preview_destination_path(
                self.workspace,
                self.source.project_root,
                self.source,
                op,
                dest,
            )
            self.preview_path_label.setText(f"→ {rel_preview}")
        except Exception as exc:
            self.preview_path_label.setText(f"(Preview unavailable: {exc})")

    # ---------------- Validation & Result Accessors ----------------

    def _on_accept(self) -> None:
        show_inline_validation(self, "")
        if not self._operations:
            show_inline_validation(self, "No compatible conversion operation is selected.")
            return
        op = self.selected_operation()
        dest = self.build_destination()
        if dest.mode == "published" and not (self.pub_deliv_combo.currentText() or "").strip():
            show_inline_validation(self, "Deliverable Name is required.")
            self.pub_deliv_combo.setFocus()
            return
        if dest.mode == "repo" and not (self.repo_asset_combo.currentText() or "").strip():
            show_inline_validation(self, "Repo Asset Path is required.")
            self.repo_asset_combo.setFocus()
            return
        if dest.mode == "same_release":
            preview_rel = preview_destination_path(
                self.workspace, self.source.project_root, self.source, op, dest
            )
            src_proj_rel = f"{self.source.component_path}/{self.source.rel_path}"
            if preview_rel == src_proj_rel:
                show_inline_validation(
                    self,
                    "Output filename would overwrite the source file. Enter a distinct Output Label.",
                )
                self.same_label_edit.setFocus()
                return
        self.accept()

    def selected_operation(self) -> DeriveOperation:
        op_id = str(self.op_combo.currentData() or "")
        for op in self._operations:
            if op.id == op_id:
                return op
        return self._operations[0]

    def selected_options(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, widget in self._option_widgets.items():
            if isinstance(widget, QComboBox):
                out[key] = str(widget.currentData() if widget.currentData() is not None else widget.currentText())
            elif isinstance(widget, QLineEdit):
                out[key] = widget.text().strip()
        return out

    def build_destination(self) -> DeriveDestination:
        tags = [t.strip() for t in self.tags_edit.text().split(",") if t.strip()]
        note = self.note_edit.text().strip()
        if self.can_same_release and self.radio_same_release.isChecked():
            return DeriveDestination(
                mode="same_release",
                component_path=self.source.component_path,
                deliverable_name=self.source.deliverable_path,
                target_version=self.source.version,
                output_label=self.same_label_edit.text().strip(),
                comment=note,
                tags=tags,
            )
        if self.radio_published.isChecked():
            comp = str(self.pub_comp_combo.currentData() or self.source.component_path)
            deliv = self.workspace.normalize_deliverable_name(self.pub_deliv_combo.currentText() or "main")
            target_v = self.pub_ver_combo.currentData()
            return DeriveDestination(
                mode="published",
                component_path=comp,
                deliverable_name=deliv,
                target_version=int(target_v) if target_v is not None else None,
                output_label=self.pub_label_edit.text().strip(),
                comment=note,
                tags=tags,
            )
        comp = str(self.repo_comp_combo.currentData() or self.source.component_path)
        return DeriveDestination(
            mode="repo",
            component_path=comp,
            asset_path=self.repo_asset_combo.currentText().strip(),
            comment=note,
            tags=tags,
        )
