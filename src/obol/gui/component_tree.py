"""Reorderable component tree widget, left colour accent bar delegate, and icon/colour picker dialog."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QModelIndex, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QPainter,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from obol.gui.components import DialogFooter, attach_search_icon
from obol.gui.drop_widgets import DropTreeWidget
from obol.gui.icons import (
    APP_ICON_SENTINEL,
    COMPONENT_COLOR_PALETTE,
    COMPONENT_ICON_CATALOG,
    get_icon,
    resolve_component_icon,
)
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.tokens import (
    ACCENT_BORDER,
    BG_BUTTON,
    BG_CARD,
    BG_LIST,
    BORDER_CONTROL,
    BORDER_DEFAULT,
    ICON_SM,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
)

if TYPE_CHECKING:
    from obol.core.models import SoftwareProfile

PATH_ROLE = Qt.ItemDataRole.UserRole
KIND_ROLE = Qt.ItemDataRole.UserRole + 1
COLOR_ROLE = Qt.ItemDataRole.UserRole + 2
ICON_ROLE = Qt.ItemDataRole.UserRole + 3


class ComponentColorDelegate(QStyledItemDelegate):
    """Draws a crisp 3px left colour accent strip on component/group rows that have a custom colour."""

    BAR_WIDTH = 3

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        super().paint(painter, option, index)
        if index.column() != 0:
            return
        raw_color = str(index.data(COLOR_ROLE) or "").strip()
        if not raw_color:
            return
        qcolor = QColor(raw_color)
        if not qcolor.isValid():
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        rect = option.rect
        bar_h = max(6.0, float(rect.height() - 6))
        bar_rect = QRectF(
            float(rect.left() + 2),
            float(rect.top()) + (float(rect.height()) - bar_h) / 2.0,
            float(self.BAR_WIDTH),
            bar_h,
        )
        painter.drawRoundedRect(bar_rect, 1.5, 1.5)
        painter.restore()


class ComponentTreeWidget(DropTreeWidget):
    """QTreeWidget supporting same-parent sibling drag-and-drop and keyboard/menu re-ordering."""

    orderChanged = Signal(list)
    # Emitted when a drag can't be accepted: "files" (external files dropped here) or "filtered"
    dropRejected = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._dragged_item: Optional[QTreeWidgetItem] = None

    def collect_tree_order(self) -> list[str]:
        """Returns pre-order list of all component and group paths in their current display order."""
        ordered: list[str] = []

        def _visit(item: QTreeWidgetItem) -> None:
            raw_path = str(item.data(0, PATH_ROLE) or "").strip()
            if raw_path:
                ordered.append(raw_path)
            for idx in range(item.childCount()):
                child = item.child(idx)
                if child is not None:
                    _visit(child)

        for i in range(self.topLevelItemCount()):
            top = self.topLevelItem(i)
            if top is not None:
                _visit(top)
        return ordered

    def can_move_item(self, item: Optional[QTreeWidgetItem], delta: int) -> bool:
        """Returns True if item can move by delta (-1 up, +1 down) within its parent."""
        if item is None or self._filter_active or delta == 0:
            return False
        parent = item.parent()
        if parent is None:
            idx = self.indexOfTopLevelItem(item)
            count = self.topLevelItemCount()
        else:
            idx = parent.indexOfChild(item)
            count = parent.childCount()
        target_idx = idx + delta
        return 0 <= idx < count and 0 <= target_idx < count

    def move_item_by(self, item: Optional[QTreeWidgetItem], delta: int) -> bool:
        """Moves item up (delta=-1) or down (delta=+1) among siblings and emits orderChanged."""
        if not self.can_move_item(item, delta) or item is None:
            return False
        parent = item.parent()
        was_expanded = item.isExpanded()
        was_current = self.currentItem() is item

        self.blockSignals(True)
        try:
            if parent is None:
                old_idx = self.indexOfTopLevelItem(item)
                taken = self.takeTopLevelItem(old_idx)
                if taken is None:
                    return False
                self.insertTopLevelItem(old_idx + delta, taken)
                moved = taken
            else:
                old_idx = parent.indexOfChild(item)
                taken = parent.takeChild(old_idx)
                if taken is None:
                    return False
                parent.insertChild(old_idx + delta, taken)
                moved = taken
            moved.setExpanded(was_expanded)
            if was_current:
                self.setCurrentItem(moved)
        finally:
            self.blockSignals(False)

        self.orderChanged.emit(self.collect_tree_order())
        return True

    def move_item_up(self, item: Optional[QTreeWidgetItem] = None) -> bool:
        return self.move_item_by(item if item is not None else self.currentItem(), -1)

    def move_item_down(self, item: Optional[QTreeWidgetItem] = None) -> bool:
        return self.move_item_by(item if item is not None else self.currentItem(), +1)

    def _compute_sibling_insert_index(
        self,
        dragged: QTreeWidgetItem,
        target: Optional[QTreeWidgetItem],
        indicator: QAbstractItemView.DropIndicatorPosition,
    ) -> Optional[int]:
        """Validates a same-parent sibling drop and returns the target insertion index, or None if invalid."""
        if self._filter_active:
            return None
        if indicator == QAbstractItemView.DropIndicatorPosition.OnItem:
            return None

        parent = dragged.parent()
        if target is None:
            if parent is None and indicator == QAbstractItemView.DropIndicatorPosition.OnViewport:
                return self.topLevelItemCount()
            return None

        if target is dragged or target.parent() is not parent:
            return None

        target_idx = (
            self.indexOfTopLevelItem(target)
            if parent is None
            else parent.indexOfChild(target)
        )
        if target_idx < 0:
            return None
        if indicator == QAbstractItemView.DropIndicatorPosition.BelowItem:
            return target_idx + 1
        return target_idx

    def startDrag(self, supportedActions: Qt.DropAction) -> None:  # noqa: N802
        if self._filter_active:
            return
        item = self.currentItem()
        if item is None:
            return
        self._dragged_item = item
        try:
            mime = self.model().mimeData(self.selectedIndexes())
            if mime is None:
                return
            drag = QDrag(self)
            drag.setMimeData(mime)
            # Handle drag directly so QAbstractItemView.startDrag never calls clearOrRemove()
            # on the item we manually repositioned in dropEvent().
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self._dragged_item = None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.source() is self and not self._filter_active:
            self._dragged_item = self._dragged_item or self.currentItem()
            event.acceptProposedAction()
            return
        if event.source() is self and self._filter_active:
            self.dropRejected.emit("filtered")
        elif event.mimeData() is not None and event.mimeData().hasUrls():
            self.dropRejected.emit("files")
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.source() is not self or self._filter_active:
            event.ignore()
            return
        # Let QTreeWidget update the drop indicator geometry, then validate same-parent constraint
        QAbstractItemView.dragMoveEvent(self, event)
        dragged = self._dragged_item or self.currentItem()
        if dragged is None:
            event.ignore()
            return
        pos = event.position().toPoint() if hasattr(event, "position") else QPoint()
        target = self.itemAt(pos)
        indicator = self.dropIndicatorPosition()
        insert_idx = self._compute_sibling_insert_index(dragged, target, indicator)
        if insert_idx is None:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        QAbstractItemView.dragLeaveEvent(self, event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.source() is not self or self._filter_active:
            event.ignore()
            return
        dragged = self._dragged_item or self.currentItem()
        if dragged is None:
            event.ignore()
            return
        pos = event.position().toPoint() if hasattr(event, "position") else QPoint()
        target = self.itemAt(pos)
        indicator = self.dropIndicatorPosition()
        insert_idx = self._compute_sibling_insert_index(dragged, target, indicator)
        if insert_idx is None:
            event.ignore()
            return

        parent = dragged.parent()
        old_idx = (
            self.indexOfTopLevelItem(dragged)
            if parent is None
            else parent.indexOfChild(dragged)
        )
        if old_idx < 0:
            event.ignore()
            return
        if insert_idx > old_idx:
            insert_idx -= 1
        if insert_idx == old_idx:
            event.accept()
            return

        was_expanded = dragged.isExpanded()
        self.blockSignals(True)
        try:
            if parent is None:
                taken = self.takeTopLevelItem(old_idx)
                if taken is not None:
                    self.insertTopLevelItem(insert_idx, taken)
                    taken.setExpanded(was_expanded)
                    self.setCurrentItem(taken)
            else:
                taken = parent.takeChild(old_idx)
                if taken is not None:
                    parent.insertChild(insert_idx, taken)
                    taken.setExpanded(was_expanded)
                    self.setCurrentItem(taken)
        finally:
            self.blockSignals(False)

        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        self.orderChanged.emit(self.collect_tree_order())


class _PreviewRowWidget(QFrame):
    """Live preview strip showing how the component or group row will appear in the sidebar."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._accent_color: str = ""
        self.setMinimumHeight(36)
        self.setStyleSheet(
            f"background-color: {BG_LIST}; border: 1px solid {BORDER_DEFAULT}; border-radius: 6px;"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(8)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(18, 18)
        self.icon_label.setStyleSheet("border: none; background: transparent;")
        layout.addWidget(self.icon_label)

        self.name_label = QLabel()
        self.name_label.setStyleSheet(f"border: none; background: transparent; color: {TEXT_PRIMARY}; font-weight: 600;")
        layout.addWidget(self.name_label, 1)

        self.sw_label = QLabel()
        self.sw_label.setStyleSheet(f"border: none; background: transparent; color: {TEXT_MUTED}; font-size: 11px;")
        layout.addWidget(self.sw_label)

    def set_preview(self, name: str, sw_text: str, icon_obj: object, color_hex: str) -> None:
        self._accent_color = (color_hex or "").strip()
        self.name_label.setText(name)
        self.sw_label.setText(sw_text)
        if hasattr(icon_obj, "isNull") and not icon_obj.isNull():  # type: ignore[union-attr]
            self.icon_label.setPixmap(icon_obj.pixmap(QSize(16, 16)))  # type: ignore[union-attr]
            self.icon_label.show()
        else:
            self.icon_label.clear()
            self.icon_label.hide()
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        super().paintEvent(event)
        if not self._accent_color:
            return
        qcolor = QColor(self._accent_color)
        if not qcolor.isValid():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        bar_rect = QRectF(3.0, 5.0, 3.5, max(8.0, float(self.height() - 10)))
        painter.drawRoundedRect(bar_rect, 1.5, 1.5)
        painter.end()


class ComponentAppearanceDialog(QDialog):
    """Modal picker for customizing a component or group folder's icon and colour."""

    def __init__(
        self,
        parent: Optional[QWidget],
        *,
        display_name: str,
        initial_icon: str = "",
        initial_color: str = "",
        is_group: bool = False,
        software_label: str = "",
        software_profile: Optional["SoftwareProfile"] = None,
        sample_file: Optional[Path] = None,
        project_root: Optional[Path] = None,
    ) -> None:
        super().__init__(parent)
        self._display_name = display_name
        self._is_group = is_group
        self._software_label = software_label
        self._software_profile = software_profile
        self._sample_file = sample_file
        self._project_root = project_root

        self._selected_icon: str = (initial_icon or "").strip()
        self._selected_color: str = (initial_color or "").strip()

        kind_word = "Group" if is_group else "Component"
        self.setWindowTitle(f"Customize {kind_word} — {display_name}")
        self.resize(470, 510)
        apply_studio_dark_theme(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        # Live preview
        prev_hdr = QLabel("PREVIEW")
        prev_hdr.setObjectName("SectionHeader")
        root.addWidget(prev_hdr)

        self.preview_row = _PreviewRowWidget(self)
        root.addWidget(self.preview_row)

        # Colour section
        col_hdr_row = QHBoxLayout()
        col_hdr = QLabel("COLOUR ACCENT")
        col_hdr.setObjectName("SectionHeader")
        col_hdr_row.addWidget(col_hdr)
        col_hdr_row.addStretch()

        self.custom_color_btn = QPushButton("Custom…")
        self.custom_color_btn.setObjectName("SubtleToolButton")
        self.custom_color_btn.clicked.connect(self._pick_custom_color)
        col_hdr_row.addWidget(self.custom_color_btn)

        self.clear_color_btn = QPushButton("None")
        self.clear_color_btn.setObjectName("GhostButton")
        self.clear_color_btn.clicked.connect(lambda: self._select_color(""))
        col_hdr_row.addWidget(self.clear_color_btn)
        root.addLayout(col_hdr_row)

        swatch_grid = QGridLayout()
        swatch_grid.setSpacing(6)
        self._swatch_buttons: dict[str, QPushButton] = {}
        for idx, (hex_col, label) in enumerate(COMPONENT_COLOR_PALETTE):
            btn = QPushButton()
            btn.setFixedSize(26, 26)
            btn.setToolTip(f"{label} ({hex_col})")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, c=hex_col: self._select_color(c))
            self._swatch_buttons[hex_col.lower()] = btn
            swatch_grid.addWidget(btn, idx // 8, idx % 8)
        root.addLayout(swatch_grid)

        # Icon section
        icon_hdr_row = QHBoxLayout()
        icon_hdr = QLabel("ICON")
        icon_hdr.setObjectName("SectionHeader")
        icon_hdr_row.addWidget(icon_hdr)
        icon_hdr_row.addStretch()

        if not is_group:
            self.app_icon_btn = QPushButton("Use Bound App Icon")
            self.app_icon_btn.setObjectName("SubtleToolButton")
            app_ic = resolve_component_icon(
                APP_ICON_SENTINEL,
                "",
                software_profile=software_profile,
                sample_file=sample_file,
                size=ICON_SM,
            )
            if not app_ic.isNull():
                self.app_icon_btn.setIcon(app_ic)
                self.app_icon_btn.setIconSize(QSize(ICON_SM, ICON_SM))
            self.app_icon_btn.clicked.connect(lambda: self._select_icon(APP_ICON_SENTINEL))
            icon_hdr_row.addWidget(self.app_icon_btn)
        else:
            self.app_icon_btn = None

        self.custom_icon_btn = QPushButton("Custom Image…")
        self.custom_icon_btn.setObjectName("SubtleToolButton")
        self.custom_icon_btn.clicked.connect(self._pick_custom_image)
        icon_hdr_row.addWidget(self.custom_icon_btn)

        self.clear_icon_btn = QPushButton("None")
        self.clear_icon_btn.setObjectName("GhostButton")
        self.clear_icon_btn.clicked.connect(lambda: self._select_icon(""))
        icon_hdr_row.addWidget(self.clear_icon_btn)
        root.addLayout(icon_hdr_row)

        self.icon_filter_edit = QLineEdit()
        self.icon_filter_edit.setObjectName("FilterInput")
        self.icon_filter_edit.setPlaceholderText("Filter built-in icons…")
        self.icon_filter_edit.setClearButtonEnabled(True)
        attach_search_icon(self.icon_filter_edit)
        self.icon_filter_edit.textChanged.connect(self._filter_icons)
        root.addWidget(self.icon_filter_edit)

        icon_scroll = QScrollArea()
        icon_scroll.setWidgetResizable(True)
        icon_scroll.setFrameShape(QFrame.Shape.NoFrame)
        icon_scroll.setStyleSheet(f"QScrollArea {{ background-color: {BG_CARD}; border: 1px solid {BORDER_DEFAULT}; border-radius: 6px; }}")

        self._icon_grid_host = QWidget()
        self._icon_grid_host.setStyleSheet(f"background-color: {BG_CARD};")
        self._icon_grid = QGridLayout(self._icon_grid_host)
        self._icon_grid.setContentsMargins(8, 8, 8, 8)
        self._icon_grid.setSpacing(6)

        self._icon_buttons: list[tuple[str, str, QPushButton]] = []
        for idx, (icon_key, icon_label) in enumerate(COMPONENT_ICON_CATALOG):
            btn = QPushButton()
            btn.setFixedSize(44, 36)
            btn.setIconSize(QSize(18, 18))
            btn.setToolTip(f"{icon_label} ({icon_key})")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=icon_key: self._select_icon(k))
            self._icon_buttons.append((icon_key, icon_label, btn))
            self._icon_grid.addWidget(btn, idx // 7, idx % 7)

        icon_scroll.setWidget(self._icon_grid_host)
        root.addWidget(icon_scroll, 1)

        self.custom_path_label = QLabel("")
        self.custom_path_label.setObjectName("MutedText")
        self.custom_path_label.setWordWrap(True)
        self.custom_path_label.hide()
        root.addWidget(self.custom_path_label)

        reset_btn = QPushButton("Reset to Default")
        reset_btn.setObjectName("GhostButton")
        reset_btn.clicked.connect(self._reset_defaults)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)

        apply_btn = QPushButton("Apply")
        apply_btn.setObjectName("PrimaryButton")
        apply_btn.setDefault(True)
        apply_btn.clicked.connect(self.accept)

        root.addWidget(
            DialogFooter(
                self,
                left_widgets=[reset_btn],
                cancel_button=cancel_btn,
                primary_button=apply_btn,
            )
        )

        self._refresh_visuals()

    def _select_color(self, hex_color: str) -> None:
        self._selected_color = (hex_color or "").strip()
        self._refresh_visuals()

    def _select_icon(self, icon_spec: str) -> None:
        self._selected_icon = (icon_spec or "").strip()
        self._refresh_visuals()

    def _reset_defaults(self) -> None:
        self._selected_icon = ""
        self._selected_color = ""
        self._refresh_visuals()

    def _pick_custom_color(self) -> None:
        initial = QColor(self._selected_color) if self._selected_color else QColor("#3b82f6")
        chosen = QColorDialog.getColor(initial, self, "Choose Component Colour")
        if chosen.isValid():
            self._select_color(chosen.name())

    def _pick_custom_image(self) -> None:
        start_dir = str(self._project_root) if self._project_root and self._project_root.is_dir() else ""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Choose Custom Icon Image",
            start_dir,
            "Icon & Image Files (*.png *.svg *.ico *.jpg *.jpeg *.bmp);;All Files (*)",
        )
        if chosen:
            # Store relative path if inside project_root for portability across machines
            spec = chosen
            if self._project_root is not None:
                try:
                    rel = Path(chosen).resolve().relative_to(self._project_root.resolve())
                    spec = rel.as_posix()
                except ValueError:
                    spec = chosen
            self._select_icon(spec)

    def _filter_icons(self, text: str) -> None:
        needle = text.strip().lower()
        visible_idx = 0
        for key, label, btn in self._icon_buttons:
            matches = (not needle) or (needle in key.lower()) or (needle in label.lower())
            btn.setVisible(matches)
            if matches:
                self._icon_grid.addWidget(btn, visible_idx // 7, visible_idx % 7)
                visible_idx += 1

    def _refresh_visuals(self) -> None:
        active_col = self._selected_color.lower()
        for hex_col, btn in self._swatch_buttons.items():
            is_sel = hex_col == active_col
            border = "2px solid #ffffff" if is_sel else f"1px solid {BORDER_CONTROL}"
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {hex_col}; border: {border}; border-radius: 13px; padding: 0px; }}"
                f"QPushButton:hover {{ border: 2px solid #e4e4e7; }}"
            )

        tint = self._selected_color or TEXT_SECONDARY
        for key, _label, btn in self._icon_buttons:
            btn.setIcon(get_icon(key, color=tint, size=18))
            is_sel = self._selected_icon == key
            if is_sel:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: #1d3566; border: 1px solid {ACCENT_BORDER}; border-radius: 6px; padding: 2px; }}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {BG_LIST}; border: 1px solid {BORDER_DEFAULT}; border-radius: 6px; padding: 2px; }}"
                    f"QPushButton:hover {{ background-color: {BG_BUTTON}; border-color: {BORDER_CONTROL}; }}"
                )

        if self.app_icon_btn is not None:
            is_app = self._selected_icon == APP_ICON_SENTINEL
            self.app_icon_btn.setObjectName("PrimaryButton" if is_app else "SubtleToolButton")
            self.app_icon_btn.style().unpolish(self.app_icon_btn)
            self.app_icon_btn.style().polish(self.app_icon_btn)

        builtin_keys = {k for k, _ in COMPONENT_ICON_CATALOG}
        if self._selected_icon and self._selected_icon not in builtin_keys and self._selected_icon != APP_ICON_SENTINEL:
            self.custom_path_label.setText(f"Custom image: {self._selected_icon}")
            self.custom_path_label.show()
        elif self._selected_icon == APP_ICON_SENTINEL:
            self.custom_path_label.setText("Using bound software application icon")
            self.custom_path_label.show()
        else:
            self.custom_path_label.hide()

        resolved = resolve_component_icon(
            self._selected_icon,
            self._selected_color,
            is_group=self._is_group,
            software_profile=self._software_profile,
            sample_file=self._sample_file,
            project_root=self._project_root,
            size=16,
        )
        label = f"{self._display_name}/" if self._is_group and not self._display_name.endswith("/") else self._display_name
        self.preview_row.set_preview(label, "" if self._is_group else self._software_label, resolved, self._selected_color)

    def get_values(self) -> tuple[str, str]:
        """Returns (icon_spec, color_hex)."""
        return self._selected_icon, self._selected_color
