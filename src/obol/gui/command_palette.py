"""Ctrl+K Command Palette, Cross-Project Omni-Search, and Shared Asset Crate dialog."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import QEvent, QObject, QSize, Qt
from PySide6.QtGui import QColor, QFont, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from obol.core.hub import ObolHub
from obol.core.search import (
    SMART_FILTER_PRESETS,
    CratePullResult,
    CrossProjectSearchEngine,
    SearchHit,
    SearchHitKind,
    pull_asset_into_component,
)
from obol.core.workspace import ObolWorkspace
from obol.gui.components import (
    InlineStatusBanner,
    attach_search_icon,
    install_no_wheel_guard,
    open_folder_in_os,
    repolish,
)
from obol.gui.formatting import _format_timestamp
from obol.gui.icons import get_icon
from obol.gui.preview_widgets import InspectorPreviewCard, QuickLookDialog
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.thumbnail_service import ThumbnailService
from obol.gui.tokens import (
    ACCENT_LIGHT,
    ICON_SM,
    INFO,
    TEXT_BRIGHT,
    TEXT_FAINT,
    TEXT_MUTED,
    TEXT_SECONDARY,
    TEXT_SUBTLE,
    TEXT_WHITE,
    WARNING_TEXT,
)

_KIND_ICON: dict[SearchHitKind, str] = {
    SearchHitKind.ACTION: "bolt",
    SearchHitKind.PROJECT: "layers",
    SearchHitKind.COMPONENT: "folder",
    SearchHitKind.REPO_ASSET: "cube",
    SearchHitKind.PUBLISHED: "publish",
    SearchHitKind.WORKING: "file_text",
}


class CommandPaletteDialog(QDialog):
    """Unified Ctrl+K Command Palette, Cross-Project Search, and Shared Asset Crate."""

    def __init__(
        self,
        parent: Optional[QWidget],
        hub: ObolHub,
        workspace: ObolWorkspace,
        *,
        active_project: str = "",
        active_project_root: Optional[Path] = None,
        active_component: str = "",
        actions: Sequence[SearchHit] = (),
        thumbnail_service: Optional[ThumbnailService] = None,
        initial_preset: str = "all",
        initial_scope: str = "all",
        on_navigate: Optional[Callable[[SearchHit], Any]] = None,
        on_asset_pulled: Optional[Callable[[CratePullResult], Any]] = None,
    ) -> None:
        super().__init__(parent)
        self.hub = hub
        self.workspace = workspace
        self.engine = CrossProjectSearchEngine(hub)
        self.active_project = active_project
        self.active_project_root = active_project_root
        self.active_component = active_component
        self._actions: list[SearchHit] = list(actions)
        self._thumbnail_service = thumbnail_service
        self._on_navigate = on_navigate
        self._on_asset_pulled = on_asset_pulled

        self._active_preset = initial_preset or "all"
        self._all_hits: list[SearchHit] = []
        self._filtered_hits: list[SearchHit] = []
        self._quick_look_dlg: Optional[QuickLookDialog] = None
        self._preset_buttons: dict[str, QPushButton] = {}

        self._mono_font = QFont("Consolas")
        self._mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self._mono_font.setPointSize(max(9, self.font().pointSize() - 1))

        self.setWindowTitle("Command Palette & Cross-Project Asset Crate")
        self.resize(840, 560)
        self.setMinimumSize(620, 420)
        apply_studio_dark_theme(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(8)

        # ---------------- Search & Scope Header ----------------
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("FilterInput")
        self.search_edit.setPlaceholderText(
            "Search projects, assets, components, tags, licenses… (type > for actions)"
        )
        self.search_edit.setClearButtonEnabled(True)
        attach_search_icon(self.search_edit)
        self.search_edit.textChanged.connect(self._apply_filter)
        self.search_edit.installEventFilter(self)
        hdr.addWidget(self.search_edit, 1)

        self.scope_combo = QComboBox()
        self.scope_combo.setMinimumWidth(138)
        install_no_wheel_guard(self.scope_combo)
        self.scope_combo.currentIndexChanged.connect(self._reload_index_hits)
        hdr.addWidget(self.scope_combo)

        self.archived_chk = QCheckBox("Archived")
        self.archived_chk.setToolTip("Include archived projects in search results")
        self.archived_chk.toggled.connect(self._on_archived_toggled)
        hdr.addWidget(self.archived_chk)

        self.refresh_btn = QPushButton("")
        self.refresh_btn.setObjectName("GhostButton")
        self.refresh_btn.setIcon(get_icon("refresh", TEXT_MUTED, ICON_SM))
        self.refresh_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.refresh_btn.setFixedSize(26, 26)
        self.refresh_btn.setToolTip("Rebuild SQLite search indexes across visible projects")
        self.refresh_btn.clicked.connect(lambda: self._reload_index_hits(force_rebuild=True))
        hdr.addWidget(self.refresh_btn)
        root.addLayout(hdr)

        # ---------------- Smart Filter Chips ----------------
        chip_row = QHBoxLayout()
        chip_row.setSpacing(4)
        for key, label in SMART_FILTER_PRESETS:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setObjectName("SubtleToolButton")
            btn.clicked.connect(lambda _checked=False, k=key: self._set_preset(k))
            self._preset_buttons[key] = btn
            chip_row.addWidget(btn)
        chip_row.addStretch(1)
        root.addLayout(chip_row)

        # ---------------- Results + Detail / Crate Splitter ----------------
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setHandleWidth(4)

        self.results_tree = QTreeWidget()
        self.results_tree.setRootIsDecorated(False)
        self.results_tree.setAlternatingRowColors(True)
        self.results_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results_tree.setHeaderLabels(["Item", "Context", "Type"])
        self.results_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.results_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.results_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.results_tree.currentItemChanged.connect(self._on_hit_selected)
        self.results_tree.itemDoubleClicked.connect(lambda *_args: self._activate_selected_hit())
        self.splitter.addWidget(self.results_tree)

        detail_panel = QFrame()
        detail_panel.setObjectName("PanelCard")
        dp_lay = QVBoxLayout(detail_panel)
        dp_lay.setContentsMargins(10, 10, 10, 10)
        dp_lay.setSpacing(8)

        self.preview_card: Optional[InspectorPreviewCard] = None
        if self._thumbnail_service is not None:
            self.preview_card = InspectorPreviewCard(self._thumbnail_service, parent=detail_panel)
            self.preview_card.quickLookRequested.connect(self._action_quick_look)
            self.preview_card.hide()
            dp_lay.addWidget(self.preview_card)

        self.detail_title = QLabel("Select a result")
        tfont = QFont(self.font())
        tfont.setBold(True)
        tfont.setPointSize(max(10, tfont.pointSize() + 1))
        self.detail_title.setFont(tfont)
        self.detail_title.setWordWrap(True)
        dp_lay.addWidget(self.detail_title)

        self.detail_subtitle = QLabel("")
        self.detail_subtitle.setObjectName("MutedText")
        self.detail_subtitle.setWordWrap(True)
        dp_lay.addWidget(self.detail_subtitle)

        self.detail_meta_label = QLabel("")
        self.detail_meta_label.setWordWrap(True)
        self.detail_meta_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dp_lay.addWidget(self.detail_meta_label)

        # Shared Asset Crate Box
        self.crate_box = QFrame()
        self.crate_box.setObjectName("WorkspaceCard")
        cb_lay = QVBoxLayout(self.crate_box)
        cb_lay.setContentsMargins(8, 8, 8, 8)
        cb_lay.setSpacing(6)

        crate_hdr = QLabel("Shared Asset Crate")
        crate_hdr.setObjectName("SectionHeader")
        cb_lay.addWidget(crate_hdr)

        self.crate_target_label = QLabel("")
        self.crate_target_label.setWordWrap(True)
        cb_lay.addWidget(self.crate_target_label)

        path_row = QHBoxLayout()
        path_row.setSpacing(4)
        path_lbl = QLabel("Target repo/:")
        path_lbl.setObjectName("MutedText")
        self.crate_asset_path_edit = QLineEdit()
        self.crate_asset_path_edit.setPlaceholderText("e.g. audio/snare or stems/mix")
        path_row.addWidget(path_lbl)
        path_row.addWidget(self.crate_asset_path_edit, 1)
        cb_lay.addLayout(path_row)

        self.pull_btn = QPushButton("Pull to Repo")
        self.pull_btn.setObjectName("PrimaryButton")
        self.pull_btn.setIcon(get_icon("ingest", TEXT_WHITE, ICON_SM))
        self.pull_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.pull_btn.setToolTip("Copy into active component's repo/ with full provenance (Ctrl+Enter)")
        self.pull_btn.clicked.connect(self._pull_selected_to_crate)
        cb_lay.addWidget(self.pull_btn)
        self.crate_box.hide()
        dp_lay.addWidget(self.crate_box)

        dp_lay.addStretch(1)

        act_row = QHBoxLayout()
        act_row.setSpacing(6)
        self.primary_btn = QPushButton("Jump to Item")
        self.primary_btn.setObjectName("AccentOutlineButton")
        self.primary_btn.setEnabled(False)
        self.primary_btn.clicked.connect(self._activate_selected_hit)
        act_row.addWidget(self.primary_btn, 1)

        self.quick_look_btn = QPushButton("Quick Look")
        self.quick_look_btn.setObjectName("SubtleToolButton")
        self.quick_look_btn.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        self.quick_look_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.quick_look_btn.setEnabled(False)
        self.quick_look_btn.clicked.connect(self._action_quick_look)
        act_row.addWidget(self.quick_look_btn)

        self.open_folder_btn = QPushButton("Folder")
        self.open_folder_btn.setObjectName("SubtleToolButton")
        self.open_folder_btn.setIcon(get_icon("folder", TEXT_SECONDARY, ICON_SM))
        self.open_folder_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.open_folder_btn.setEnabled(False)
        self.open_folder_btn.clicked.connect(self._open_selected_folder)
        act_row.addWidget(self.open_folder_btn)
        dp_lay.addLayout(act_row)

        self.splitter.addWidget(detail_panel)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([500, 310])
        root.addWidget(self.splitter, 1)

        # ---------------- Footer Banner & Hint ----------------
        self.banner = InlineStatusBanner(self)
        root.addWidget(self.banner)

        hint_lbl = QLabel(
            "↑/↓ Navigate  ·  Enter Open / Run  ·  Ctrl+Enter Pull to Repo  ·  Space Quick Look  ·  Esc Close"
        )
        hint_lbl.setObjectName("MutedText")
        root.addWidget(hint_lbl)

        sc_space = QShortcut(QKeySequence(Qt.Key.Key_Space), self.results_tree, activated=self._action_quick_look)
        sc_space.setContext(Qt.ShortcutContext.WidgetShortcut)
        for pull_seq in ("Ctrl+Return", "Ctrl+Enter"):
            sc_pull = QShortcut(QKeySequence(pull_seq), self, activated=self._pull_selected_to_crate)
            sc_pull.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)

        self._populate_scope_combo(initial_scope=initial_scope or "all")
        self._sync_preset_buttons()
        self._reload_index_hits()
        self.search_edit.setFocus()

    def refresh_context(
        self,
        *,
        active_project: str = "",
        active_project_root: Optional[Path] = None,
        active_component: str = "",
        actions: Sequence[SearchHit] = (),
        initial_preset: str = "all",
        initial_scope: str = "all",
    ) -> None:
        """Refreshes active project/component context and reloads hits when reopening the palette."""
        self.active_project = active_project
        self.active_project_root = active_project_root
        self.active_component = active_component
        self._actions = list(actions)
        self._active_preset = initial_preset or "all"
        self.banner.clear_feedback()
        self._populate_scope_combo(initial_scope=initial_scope or "all")
        self._sync_preset_buttons()
        self._reload_index_hits()
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def _populate_scope_combo(self, *, initial_scope: str = "all") -> None:
        include_arch = self.archived_chk.isChecked()
        self.scope_combo.blockSignals(True)
        self.scope_combo.clear()
        self.scope_combo.addItem("All Projects", "all")
        self.scope_combo.addItem("Current Project", "current")
        self.scope_combo.addItem("Other Projects", "other")
        for entry in self.hub.list_projects(include_archived=include_arch):
            proot = Path(entry.local_path) if entry.local_path else None
            if proot is not None and (proot / ".obol").is_dir():
                label = f"{entry.name} (archived)" if entry.archived else entry.name
                self.scope_combo.addItem(label, f"proj:{entry.name}")
        idx = self.scope_combo.findData(initial_scope)
        self.scope_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.scope_combo.blockSignals(False)

    def _on_archived_toggled(self, _checked: bool) -> None:
        curr_scope = str(self.scope_combo.currentData() or "all")
        self._populate_scope_combo(initial_scope=curr_scope)
        self._reload_index_hits()

    def _set_preset(self, preset_key: str) -> None:
        self._active_preset = preset_key
        self._sync_preset_buttons()
        self._apply_filter()

    def _sync_preset_buttons(self) -> None:
        for key, btn in self._preset_buttons.items():
            active = key == self._active_preset
            btn.blockSignals(True)
            btn.setChecked(active)
            btn.setObjectName("PrimaryButton" if active else "SubtleToolButton")
            btn.blockSignals(False)
            repolish(btn)

    def _current_scope_args(self) -> tuple[str, str]:
        scope_val = str(self.scope_combo.currentData() or "all")
        if scope_val == "current":
            return (self.active_project or "__none__", "")
        if scope_val == "other":
            return ("", self.active_project)
        if scope_val.startswith("proj:"):
            return (scope_val[5:], "")
        return ("", "")

    def _reload_index_hits(self, *_args: Any, force_rebuild: bool = False) -> None:
        scope_proj, excl_proj = self._current_scope_args()
        self._all_hits = self.engine.collect_hits(
            active_project=self.active_project,
            include_archived=self.archived_chk.isChecked(),
            scope_project=scope_proj,
            exclude_project=excl_proj,
            force_rebuild=force_rebuild,
        )
        self._apply_filter()
        if force_rebuild:
            self.banner.set_feedback("✓ Search index refreshed across projects", "ok")

    def _apply_filter(self) -> None:
        query = self.search_edit.text()
        self._filtered_hits = self.engine.filter_and_rank(
            self._all_hits,
            query,
            active_project=self.active_project,
            preset=self._active_preset,
            actions=self._actions,
            limit=120,
        )
        self.results_tree.blockSignals(True)
        self.results_tree.clear()
        for hit in self._filtered_hits:
            type_col = hit.shortcut or hit.badge
            item = QTreeWidgetItem(self.results_tree, [hit.title, hit.subtitle, type_col])
            icon_name = _KIND_ICON.get(hit.kind, "file_text")
            icon_color = ACCENT_LIGHT if hit.kind == SearchHitKind.ACTION else TEXT_SECONDARY
            item.setIcon(0, get_icon(icon_name, icon_color, ICON_SM))
            item.setData(0, Qt.ItemDataRole.UserRole, hit)
            item.setForeground(0, QColor(TEXT_BRIGHT))
            item.setForeground(1, QColor(TEXT_SUBTLE))
            item.setFont(2, self._mono_font)
            badge_color = INFO if hit.kind in (SearchHitKind.PUBLISHED, SearchHitKind.ACTION) else TEXT_FAINT
            if hit.extra.get("unpublished_work"):
                badge_color = WARNING_TEXT
            item.setForeground(2, QColor(badge_color))
        self.results_tree.blockSignals(False)

        if self.results_tree.topLevelItemCount() > 0:
            self.results_tree.setCurrentItem(self.results_tree.topLevelItem(0))
        else:
            self._clear_details()

    def _selected_hit(self) -> Optional[SearchHit]:
        item = self.results_tree.currentItem()
        if item is None:
            return None
        hit = item.data(0, Qt.ItemDataRole.UserRole)
        return hit if isinstance(hit, SearchHit) else None

    def _clear_details(self) -> None:
        if self.preview_card is not None:
            self.preview_card.set_target(None)
        self.detail_title.setText("No matching results" if self.search_edit.text().strip() else "No items indexed")
        self.detail_subtitle.setText("Try clearing filters, enabling Archived, or typing > for actions.")
        self.detail_meta_label.setText("")
        self.crate_box.hide()
        self.primary_btn.setEnabled(False)
        self.quick_look_btn.setEnabled(False)
        self.open_folder_btn.setEnabled(False)

    def _on_hit_selected(self, current: Optional[QTreeWidgetItem], _prev: Optional[QTreeWidgetItem]) -> None:
        hit = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        if not isinstance(hit, SearchHit):
            self._clear_details()
            return

        self.detail_title.setText(hit.title)
        self.detail_subtitle.setText(hit.subtitle)

        meta_lines: list[str] = []
        if hit.project_name:
            meta_lines.append(f"Project: {hit.project_name}")
        if hit.component_path:
            meta_lines.append(f"Component: {hit.component_path}")
        if hit.version > 0:
            meta_lines.append(f"Version: v{hit.version:03d}")
        if hit.software:
            meta_lines.append(f"Software: {hit.software}")
        if hit.author:
            meta_lines.append(f"Author: {hit.author}")
        if hit.license:
            meta_lines.append(f"License: {hit.license}")
        if hit.source:
            meta_lines.append(f"Source: {hit.source}")
        if hit.url:
            meta_lines.append(f"URL: {hit.url}")
        if hit.tags:
            meta_lines.append(f"Tags: {', '.join(hit.tags)}")
        if hit.comment:
            meta_lines.append(f"Note: {hit.comment}")
        if hit.created_at:
            meta_lines.append(f"Created: {_format_timestamp(hit.created_at)}")
        if hit.shortcut:
            meta_lines.append(f"Shortcut: {hit.shortcut}")
        self.detail_meta_label.setText("\n".join(meta_lines))

        if self.preview_card is not None:
            if hit.primary_file_abs is not None and hit.primary_file_abs.is_file():
                self.preview_card.set_target(
                    hit.primary_file_abs,
                    title=hit.primary_file_abs.name,
                    extra_summary=hit.badge,
                )
                self.preview_card.show()
            else:
                self.preview_card.set_target(None)

        # Asset Crate target card
        if hit.can_pull_to_crate:
            self.crate_box.show()
            self.crate_asset_path_edit.setText(hit.suggested_crate_asset_path())
            if self.active_project_root is not None and self.active_component:
                self.crate_target_label.setText(
                    f"Target: {self.active_project} / {self.active_component} / repo/"
                )
                self.crate_target_label.setStyleSheet("")
                self.pull_btn.setEnabled(True)
            else:
                self.crate_target_label.setText(
                    "Select a component in the main window to enable pulling into repo/."
                )
                self.crate_target_label.setStyleSheet(f"color: {WARNING_TEXT};")
                self.pull_btn.setEnabled(False)
        else:
            self.crate_box.hide()
            self.pull_btn.setEnabled(False)

        if hit.kind == SearchHitKind.ACTION:
            self.primary_btn.setText("Run Action")
        elif hit.kind == SearchHitKind.PROJECT:
            self.primary_btn.setText("Switch Project")
        else:
            self.primary_btn.setText("Jump to Item")
        self.primary_btn.setEnabled(True)

        has_file = hit.primary_file_abs is not None and hit.primary_file_abs.is_file()
        self.quick_look_btn.setEnabled(has_file and self._thumbnail_service is not None)
        self.open_folder_btn.setEnabled(self._target_folder_for_hit(hit) is not None)

    def _target_folder_for_hit(self, hit: SearchHit) -> Optional[Path]:
        if hit.primary_file_abs is not None and hit.primary_file_abs.parent.exists():
            return hit.primary_file_abs.parent
        if hit.project_root is not None and hit.component_path:
            comp_dir = hit.project_root / hit.component_path
            if comp_dir.exists():
                return comp_dir
        if hit.project_root is not None and hit.project_root.exists():
            return hit.project_root
        return None

    def _open_selected_folder(self) -> None:
        hit = self._selected_hit()
        if hit is None:
            return
        folder = self._target_folder_for_hit(hit)
        if folder is None or not open_folder_in_os(folder):
            self.banner.set_feedback("Target folder is not present on disk.", "warn")

    def _activate_selected_hit(self) -> None:
        hit = self._selected_hit()
        if hit is None:
            return
        if self._on_navigate is not None:
            handled = self._on_navigate(hit)
            if handled is False:
                return
        self.accept()

    def _pull_selected_to_crate(self) -> None:
        hit = self._selected_hit()
        if hit is None or not hit.can_pull_to_crate:
            return
        if self.active_project_root is None or not self.active_component:
            self.banner.set_feedback("Select a target component in the main window first.", "warn")
            return
        if hit.project_root is None:
            self.banner.set_feedback("Source project root is missing.", "error")
            return

        target_asset = self.crate_asset_path_edit.text().strip() or None
        try:
            res = pull_asset_into_component(
                self.workspace,
                source_project_name=hit.project_name,
                source_project_root=hit.project_root,
                source_component_path=hit.component_path,
                source_triad_type=hit.triad_type,
                source_asset_path=hit.asset_path,
                source_version=hit.version,
                source_file_rel=hit.primary_file_rel,
                target_project_root=self.active_project_root,
                target_component_path=self.active_component,
                target_asset_path=target_asset,
            )
        except Exception as exc:  # noqa: BLE001
            self.banner.set_feedback(f"Pull failed: {exc}", "error")
            return

        self.banner.set_feedback(
            f"✓ Pulled into {self.active_component}/repo/{res.asset.asset_path}/v{res.bundle.version:03d} "
            f"(from {res.source_project_name})",
            "ok",
        )
        if self._on_asset_pulled is not None:
            self._on_asset_pulled(res)

    def _action_quick_look(self) -> None:
        if self._thumbnail_service is None:
            return
        hit = self._selected_hit()
        if hit is None or hit.primary_file_abs is None or not hit.primary_file_abs.is_file():
            return
        if self._quick_look_dlg is None:
            self._quick_look_dlg = QuickLookDialog(self._thumbnail_service, parent=self)
            self._quick_look_dlg.stepRequested.connect(self._step_quick_look)
        self._quick_look_dlg.show_target(
            hit.primary_file_abs,
            title=f"{hit.title} ({hit.project_name})",
            note=hit.comment,
        )
        self._quick_look_dlg.show()
        self._quick_look_dlg.raise_()
        self._quick_look_dlg.activateWindow()

    def _step_quick_look(self, delta: int) -> None:
        curr = self.results_tree.currentItem()
        if curr is None:
            return
        nxt = self.results_tree.itemBelow(curr) if delta > 0 else self.results_tree.itemAbove(curr)
        while nxt is not None:
            hit = nxt.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(hit, SearchHit) and hit.primary_file_abs is not None and hit.primary_file_abs.is_file():
                self.results_tree.setCurrentItem(nxt)
                if self._quick_look_dlg is not None and self._quick_look_dlg.isVisible():
                    self._quick_look_dlg.show_target(
                        hit.primary_file_abs,
                        title=f"{hit.title} ({hit.project_name})",
                        note=hit.comment,
                    )
                return
            nxt = self.results_tree.itemBelow(nxt) if delta > 0 else self.results_tree.itemAbove(nxt)

    def _move_selection(self, delta: int) -> None:
        count = self.results_tree.topLevelItemCount()
        if count <= 0:
            return
        curr = self.results_tree.currentItem()
        idx = self.results_tree.indexOfTopLevelItem(curr) if curr is not None else -1
        new_idx = max(0, min(count - 1, idx + delta))
        self.results_tree.setCurrentItem(self.results_tree.topLevelItem(new_idx))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        if watched is self.search_edit and event.type() == QEvent.Type.KeyPress:
            key_ev = event if isinstance(event, QKeyEvent) else None
            if key_ev is not None:
                key = key_ev.key()
                if key == Qt.Key.Key_Down:
                    self._move_selection(1)
                    return True
                if key == Qt.Key.Key_Up:
                    self._move_selection(-1)
                    return True
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    if not (key_ev.modifiers() & Qt.KeyboardModifier.ControlModifier):
                        self._activate_selected_hit()
                        return True
                if key == Qt.Key.Key_Escape:
                    self.reject()
                    return True
        return super().eventFilter(watched, event)

    def _cleanup_media(self) -> None:
        if self.preview_card is not None:
            self.preview_card.stop_playback()
        if self._quick_look_dlg is not None:
            try:
                self._quick_look_dlg.close()
            except Exception:
                pass

    def done(self, result: int) -> None:
        self._cleanup_media()
        super().done(result)

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self._cleanup_media()
        super().closeEvent(event)  # type: ignore[arg-type]
