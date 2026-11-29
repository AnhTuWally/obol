"""Shared "where does this publish go?" form used by the DCC Export & Publish dialogs.

Every export dialog (REAPER, Resolve, FilmCraft) needs the same two blocks:

* context: Obol project -> component -> source working version
* release: deliverable name -> target version (new release / add to existing) -> note -> tags

`PublishTargetForm` owns those widgets and the reload logic between them. Dialogs place
`context_widget` and `release_widget` wherever their layout wants them and keep only their
DCC-specific export options.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from obol.core.hub import ObolHub
from obol.core.models import ComponentSnapshot, VersionBundle, default_deliverables_for
from obol.core.storage import discover_project_components, load_component_snapshot
from obol.core.workspace import ObolWorkspace

# (label, data) for one entry of the "Source Working" combo
WorkingItemBuilder = Callable[[VersionBundle, Path, str], tuple[str, Any]]


def _default_working_item(w: VersionBundle, _proot: Path, _comp: str) -> tuple[str, Any]:
    return w.version_label, w.version


class PublishTargetForm(QWidget):
    """Project / component / working version + deliverable / target version / note / tags."""

    # Emitted after the component's working versions and deliverables were reloaded
    componentReloaded = Signal()
    # Emitted after target versions were reloaded, with the default output base name (e.g. "main_v003")
    targetVersionsReloaded = Signal(str)

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        *,
        software: str,
        project_label: str = "Target Obol Project:",
        component_label: str = "Target Component:",
        working_label: str = "Source Working:",
        note_placeholder: str = "Release notes",
        working_item: Optional[WorkingItemBuilder] = None,
        empty_working_item: Optional[tuple[str, Any]] = ("v001 (new)", 1),
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.software = software
        self._working_item = working_item or _default_working_item
        self._empty_working_item = empty_working_item

        # --- context block ---
        self.context_widget = QWidget(self)
        self.context_form = QFormLayout(self.context_widget)
        self.context_form.setContentsMargins(0, 0, 0, 0)
        self.project_combo = QComboBox()
        for p in self.hub.list_projects():
            self.project_combo.addItem(p.name, p.local_path)
        self.component_combo = QComboBox()
        self.working_ver_combo = QComboBox()
        self.context_form.addRow(project_label, self.project_combo)
        self.context_form.addRow(component_label, self.component_combo)
        self.context_form.addRow(working_label, self.working_ver_combo)

        # --- release block ---
        self.release_widget = QWidget(self)
        self.release_form = QFormLayout(self.release_widget)
        self.release_form.setContentsMargins(0, 0, 0, 0)
        self.deliverable_combo = QComboBox()
        self.deliverable_combo.setEditable(True)
        self.target_ver_combo = QComboBox()
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText(note_placeholder)
        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("comma-separated tags")
        self.release_form.addRow("Deliverable Name:", self.deliverable_combo)
        self.release_form.addRow("Target Version:", self.target_ver_combo)
        self.release_form.addRow("Note:", self.note_edit)
        self.release_form.addRow("Tags:", self.tags_edit)

        # The form itself is only a holder; dialogs embed the two blocks
        self.hide()

        self.project_combo.currentIndexChanged.connect(lambda _i: self.reload_components())
        self.component_combo.currentIndexChanged.connect(lambda _i: self.reload_component_details())
        self.deliverable_combo.currentTextChanged.connect(lambda _t: self.reload_target_versions())

    # ---------------- selection ----------------
    def select(self, project_name: str = "", component_path: str = "") -> None:
        """Selects a project (by name) and component, then reloads everything below them."""
        if project_name:
            idx = self.project_combo.findText(project_name)
            if idx >= 0:
                self.project_combo.blockSignals(True)
                self.project_combo.setCurrentIndex(idx)
                self.project_combo.blockSignals(False)
        self.reload_components(preselect_comp=component_path)

    def set_context_rows_visible(self, visible: bool) -> None:
        """Hides the project/component/working rows (e.g. when the open DCC file already pins them)."""
        for row in range(self.context_form.rowCount()):
            for role in (QFormLayout.ItemRole.LabelRole, QFormLayout.ItemRole.FieldRole):
                it = self.context_form.itemAt(row, role)
                if it is not None and it.widget() is not None:
                    it.widget().setVisible(visible)

    # ---------------- values ----------------
    def project_name(self) -> str:
        return self.project_combo.currentText()

    def project_root(self) -> Optional[Path]:
        raw = self.project_combo.currentData()
        return Path(str(raw)) if raw else None

    def component_path(self) -> str:
        return str(self.component_combo.currentData() or self.component_combo.currentText())

    def working_data(self) -> Any:
        return self.working_ver_combo.currentData()

    def working_version(self) -> int:
        data = self.working_ver_combo.currentData()
        if isinstance(data, tuple) and data:
            data = data[0]
        try:
            return int(data or 1)
        except (TypeError, ValueError):
            return 1

    def deliverable_name(self) -> str:
        return self.workspace.normalize_deliverable_name(self.deliverable_combo.currentText())

    def target_version(self) -> Optional[int]:
        return self.target_ver_combo.currentData()

    def comment(self) -> str:
        return self.note_edit.text().strip()

    def tags(self) -> list[str]:
        return [t.strip() for t in self.tags_edit.text().split(",") if t.strip()]

    def _snapshot(self) -> Optional[ComponentSnapshot]:
        proot, comp = self.project_root(), self.component_path()
        if proot and comp and proot.is_dir():
            return load_component_snapshot(proot, comp)
        return None

    # ---------------- reload chain ----------------
    def reload_components(self, preselect_comp: str = "") -> None:
        self.component_combo.blockSignals(True)
        self.component_combo.clear()
        proot = self.project_root()
        if proot and proot.is_dir():
            for comp in discover_project_components(proot):
                self.component_combo.addItem(comp, comp)
        if preselect_comp:
            idx = self.component_combo.findData(preselect_comp)
            if idx >= 0:
                self.component_combo.setCurrentIndex(idx)
        self.component_combo.blockSignals(False)
        self.reload_component_details()

    def reload_component_details(self) -> None:
        self.working_ver_combo.blockSignals(True)
        self.working_ver_combo.clear()
        self.deliverable_combo.blockSignals(True)
        curr_deliv = self.deliverable_combo.currentText().strip() or "main"
        self.deliverable_combo.clear()
        defaults = default_deliverables_for(self.software)
        snap = self._snapshot()
        if snap is not None:
            proot, comp = self.project_root(), self.component_path()
            for w in reversed(snap.working_versions):
                label, data = self._working_item(w, proot, comp)  # type: ignore[arg-type]
                self.working_ver_combo.addItem(label, data)
            if not snap.working_versions and self._empty_working_item is not None:
                self.working_ver_combo.addItem(*self._empty_working_item)
            names = list(dict.fromkeys(list(snap.published_deliverables.keys()) + defaults))
        else:
            if self._empty_working_item is not None:
                self.working_ver_combo.addItem(*self._empty_working_item)
            names = defaults
        for d in names:
            self.deliverable_combo.addItem(d)
        self.working_ver_combo.blockSignals(False)
        self.deliverable_combo.setCurrentText(curr_deliv)
        self.deliverable_combo.blockSignals(False)
        self.reload_target_versions()
        self.componentReloaded.emit()

    def reload_target_versions(self) -> None:
        self.target_ver_combo.clear()
        next_v = 1
        existing_vers: list[int] = []
        snap = self._snapshot()
        if snap is not None:
            deliv = snap.published_deliverables.get(self.deliverable_name())
            if deliv and deliv.versions:
                existing_vers = sorted((v.version for v in deliv.versions), reverse=True)
                next_v = max(existing_vers) + 1
        self.target_ver_combo.addItem(f"New Release (v{next_v:03d})", None)
        for ev in existing_vers:
            self.target_ver_combo.addItem(f"Add to existing v{ev:03d}/", ev)
        self.targetVersionsReloaded.emit(f"{self.deliverable_name()}_v{next_v:03d}")


class ExistingFilesPicker(QWidget):
    """List of already-rendered files to publish, with Browse… / Remove Selected."""

    def __init__(self, parent: Optional[QWidget] = None, *, browse_title: str = "Select Rendered Deliverable Files") -> None:
        super().__init__(parent)
        self._browse_title = browse_title
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.list_widget, 1)
        btns = QHBoxLayout()
        self.browse_btn = QPushButton("Browse Files...")
        self.browse_btn.clicked.connect(self.browse)
        self.remove_btn = QPushButton("Remove Selected")
        self.remove_btn.clicked.connect(self.remove_selected)
        btns.addWidget(self.browse_btn)
        btns.addWidget(self.remove_btn)
        btns.addStretch()
        layout.addLayout(btns)

    def browse(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, self._browse_title)
        self.add_files([Path(f) for f in files])

    def add_files(self, files: list[Path]) -> None:
        existing = set(self.files())
        for f in files:
            if f not in existing:
                self.list_widget.addItem(str(f))
                existing.add(f)

    def remove_selected(self) -> None:
        for it in self.list_widget.selectedItems():
            self.list_widget.takeItem(self.list_widget.row(it))

    def files(self) -> list[Path]:
        return [Path(self.list_widget.item(i).text()) for i in range(self.list_widget.count())]
