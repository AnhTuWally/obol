"""Shared reusable UI primitives, feedback banners, busy runners, and composite widgets."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence

from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _qt_is_valid

from obol.gui.icons import get_icon
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.tokens import ICON_SM, TEXT_MUTED

_ACTIVE_BUSY_WORKERS: list[tuple[QThread, QObject]] = []
_QUIT_HOOKED_APP_IDS: set[int] = set()


def _wait_for_active_busy_workers() -> None:
    """Wait briefly for any in-flight busy threads before Qt tears down QApplication."""
    for thread, _coordinator in list(_ACTIVE_BUSY_WORKERS):
        if _qt_is_valid(thread) and thread.isRunning():
            thread.wait(5000)


def repolish(widget: QWidget) -> None:
    """Re-evaluates QSS styling on a widget after dynamic property or objectName changes."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def open_folder_in_os(folder: Path) -> bool:
    """Opens a local folder in the OS file browser; returns False if missing or unopenable."""
    if not folder.exists():
        return False
    if sys.platform == "win32":
        try:
            os.startfile(str(folder))  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))


class InlineStatusBanner(QLabel):
    """Non-blocking inline status banner styled via QSS feedback object names."""

    _LEVEL_OBJECT_NAMES: dict[str, str] = {
        "ok": "FeedbackSuccess",
        "success": "FeedbackSuccess",
        "warn": "FeedbackWarning",
        "warning": "FeedbackWarning",
        "err": "FeedbackError",
        "error": "FeedbackError",
        "info": "FeedbackInfo",
    }

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        word_wrap: bool = True,
        initially_hidden: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setWordWrap(word_wrap)
        self.setObjectName("FeedbackInfo")
        if initially_hidden:
            self.hide()

    def set_feedback(self, message: str, level: str = "ok") -> None:
        """Displays a styled status message and refreshes QSS styling."""
        if not message:
            self.clear_feedback()
            return
        obj_name = self._LEVEL_OBJECT_NAMES.get(level.lower(), "FeedbackInfo")
        self.setObjectName(obj_name)
        self.setText(message)
        repolish(self)
        self.show()

    def clear_feedback(self) -> None:
        """Clears and hides the status banner."""
        self.clear()
        self.hide()


def show_inline_validation(dialog: QWidget, message: str, level: str = "error") -> InlineStatusBanner:
    """Shows a non-modal validation message inside `dialog` (just above its footer) instead of a pop-up.

    The banner is created on first use and reused; it hides itself again when `message` is empty.
    """
    banner = getattr(dialog, "_validation_banner", None)
    if banner is None or not _qt_is_valid(banner):
        banner = InlineStatusBanner(dialog)
        layout = dialog.layout()
        if layout is not None:
            # Insert above the last item (conventionally the DialogFooter)
            idx = max(0, layout.count() - 1)
            insert = getattr(layout, "insertWidget", None)
            if callable(insert):
                insert(idx, banner)
            else:
                layout.addWidget(banner)
        dialog._validation_banner = banner  # type: ignore[attr-defined]
    banner.set_feedback(message, level)
    return banner


class DialogFooter(QWidget):
    """Consistent dialog footer enforcing [left widgets] [stretch] [Cancel/Close] [Primary]."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        left_widgets: Sequence[QWidget] = (),
        cancel_button: Optional[QPushButton] = None,
        primary_button: Optional[QPushButton] = None,
    ) -> None:
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 4, 0, 0)
        self._layout.setSpacing(8)

        for w in left_widgets:
            self._layout.addWidget(w)
        self._layout.addStretch()
        if cancel_button is not None:
            self._layout.addWidget(cancel_button)
        if primary_button is not None:
            self._layout.addWidget(primary_button)

    def add_left_widget(self, widget: QWidget) -> None:
        """Inserts a secondary action widget on the left side before the stretch spacer."""
        self._layout.insertWidget(max(0, self._layout.count() - 1), widget)


def confirm_destructive_action(
    parent: Optional[QWidget],
    title: str,
    message: str,
    confirm_label: str = "Delete",
    informative_text: str = "",
) -> bool:
    """Shows a confirmation dialog with an explicit destructive verb and Cancel as default."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setText(message)
    if informative_text:
        box.setInformativeText(informative_text)
    confirm_btn = box.addButton(confirm_label, QMessageBox.ButtonRole.DestructiveRole)
    cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel_btn)
    box.exec()
    return box.clickedButton() is confirm_btn


class _BusyThread(QThread):
    """Runs work_fn on a dedicated background thread and captures result or exception."""

    def __init__(self, work_fn: Callable[[], Any]) -> None:
        super().__init__()
        self._work_fn = work_fn
        self.result: Any = None
        self.error: Optional[Exception] = None
        self.succeeded: bool = False

    def run(self) -> None:
        try:
            self.result = self._work_fn()
            self.succeeded = True
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            self.succeeded = False


class _BusyCoordinator(QObject):
    """Main-thread QObject receiver ensuring worker completion callbacks run on the GUI thread."""

    def __init__(self, on_complete: Callable[[], None]) -> None:
        super().__init__()
        self._on_complete = on_complete

    @Slot()
    def handle_thread_finished(self) -> None:
        self._on_complete()


@contextlib.contextmanager
def busy_cursor() -> Iterator[None]:
    """Shows a wait cursor for short blocking calls (e.g. a quick bridge round-trip) on the UI thread."""
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        yield
    finally:
        QApplication.restoreOverrideCursor()


class _ProgressRelay(QObject):
    """Lives on the GUI thread; `report()` may be called from any thread (signal is queued across threads)."""

    message = Signal(str)

    def report(self, text: str) -> None:
        self.message.emit(str(text))


def run_with_busy_state(
    parent: Optional[QWidget],
    work_fn: Callable[..., Any],
    *,
    on_success: Optional[Callable[[Any], None]] = None,
    on_error: Optional[Callable[[Exception], None]] = None,
    disable_widgets: Sequence[QWidget] = (),
    busy_message: str = "",
    status_callback: Optional[Callable[[str], None]] = None,
    with_progress: bool = False,
) -> Any:
    """Executes work_fn synchronously in offscreen mode or in a QThread with WaitCursor on desktop.

    With `with_progress=True`, work_fn is called as `work_fn(progress)` where `progress(text)` is
    thread-safe and forwards text to `status_callback` on the GUI thread (e.g. "Copying 3/12…").
    """
    app = QApplication.instance()
    prev_states: list[tuple[QWidget, bool]] = [(w, w.isEnabled()) for w in disable_widgets if w is not None]

    relay: Optional[_ProgressRelay] = None
    if with_progress:
        relay = _ProgressRelay()
        if status_callback is not None:
            relay.message.connect(status_callback)
        _relay_ref = relay
        _raw_work_fn = work_fn

        def work_fn() -> Any:  # type: ignore[no-redef]
            return _raw_work_fn(_relay_ref.report)

    def _set_disabled(disabled: bool) -> None:
        for w, was_enabled in prev_states:
            if _qt_is_valid(w):
                w.setEnabled(False if disabled else was_enabled)

    if status_callback is not None and busy_message:
        status_callback(busy_message)

    if app is None or app.platformName() == "offscreen":
        _set_disabled(True)
        try:
            result = work_fn()
        except Exception as exc:  # noqa: BLE001
            _set_disabled(False)
            if on_error is not None:
                on_error(exc)
                return None
            raise
        _set_disabled(False)
        if on_success is not None:
            on_success(result)
        return result

    app_id = id(app)
    if app_id not in _QUIT_HOOKED_APP_IDS:
        _QUIT_HOOKED_APP_IDS.add(app_id)
        app.aboutToQuit.connect(_wait_for_active_busy_workers)

    _set_disabled(True)
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)

    thread = _BusyThread(work_fn)
    if relay is not None:
        thread._progress_relay = relay  # type: ignore[attr-defined]  # keep alive for the thread's lifetime
    pair: list[tuple[QThread, QObject]] = []

    def _on_thread_finished() -> None:
        if _qt_is_valid(thread):
            thread.wait()
        QApplication.restoreOverrideCursor()
        _set_disabled(False)
        if pair and pair[0] in _ACTIVE_BUSY_WORKERS:
            _ACTIVE_BUSY_WORKERS.remove(pair[0])

        succeeded = thread.succeeded
        result = thread.result
        error = thread.error

        try:
            if parent is not None and not _qt_is_valid(parent):
                return
            if succeeded:
                if on_success is not None:
                    on_success(result)
            else:
                exc = error if error is not None else RuntimeError("Operation failed.")
                if on_error is not None:
                    on_error(exc)
                else:
                    QMessageBox.warning(parent, "Operation Failed", str(exc))
        finally:
            if _qt_is_valid(thread):
                thread.deleteLater()
            if pair and _qt_is_valid(pair[0][1]):
                pair[0][1].deleteLater()

    coordinator = _BusyCoordinator(_on_thread_finished)
    entry = (thread, coordinator)
    pair.append(entry)
    _ACTIVE_BUSY_WORKERS.append(entry)

    thread.finished.connect(coordinator.handle_thread_finished, Qt.ConnectionType.QueuedConnection)
    thread.start()
    return None


def cached_importable_assets(owner: Any, workspace: Any, project_root: Path, current_component: str = "") -> list[dict]:
    """Per-dialog cache for `workspace.list_importable_assets` (a full project scan).

    Typing in a filter box re-filters the cached rows instead of rescanning the disk every keystroke.
    Call `owner._importable_cache.clear()` to force a rescan.
    """
    cache: dict[tuple[str, str], list[dict]] = owner.__dict__.setdefault("_importable_cache", {})
    key = (str(project_root), current_component)
    if key not in cache:
        cache[key] = list(workspace.list_importable_assets(project_root, current_component=current_component))
    return cache[key]


class _NoWheelUnlessFocused(QObject):
    """Event filter: a combo/spin box only reacts to the mouse wheel once it has keyboard focus.

    Stops values from changing by accident while scrolling the window past them.
    """

    def eventFilter(self, obj: QObject, event: Any) -> bool:  # noqa: N802 (Qt override)
        from PySide6.QtCore import QEvent

        if event.type() == QEvent.Type.Wheel and isinstance(obj, QWidget) and not obj.hasFocus():
            event.ignore()
            return True
        return False


_NO_WHEEL_FILTER: Optional[_NoWheelUnlessFocused] = None


def install_no_wheel_guard(*widgets: QWidget) -> None:
    """Ignores wheel events on the given widgets unless they have focus (see `_NoWheelUnlessFocused`)."""
    global _NO_WHEEL_FILTER
    if _NO_WHEEL_FILTER is None:
        _NO_WHEEL_FILTER = _NoWheelUnlessFocused()
    for w in widgets:
        if w is None:
            continue
        w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        w.installEventFilter(_NO_WHEEL_FILTER)


def remember_dialog_fields(
    dialog: QWidget, key: str, fields: dict[str, QWidget], *, size: bool = True, save_on_close: bool = False
) -> None:
    """Restores the last-used values of `fields` (and the dialog size) and saves them when the dialog is accepted.

    Supports QComboBox (by item text), QCheckBox, QLineEdit. Values that no longer exist (e.g. a deleted
    template) are skipped. No-op in offscreen/tests so automated runs never read or write the user profile.
    """
    app = QApplication.instance()
    if app is None or app.platformName() == "offscreen":
        return
    from PySide6.QtCore import QSettings

    settings = QSettings("Obol", "ObolDesktop")
    prefix = f"dialogs/{key}/"

    def _as_bool(v: Any) -> bool:
        return v is True or str(v).lower() in ("1", "true", "yes")

    for name, w in fields.items():
        val = settings.value(prefix + name)
        if val is None or w is None:
            continue
        if isinstance(w, QComboBox):
            idx = w.findText(str(val))
            if idx >= 0:
                w.setCurrentIndex(idx)
        elif isinstance(w, QCheckBox):
            w.setChecked(_as_bool(val))
        elif isinstance(w, QLineEdit):
            w.setText(str(val))
    if size:
        geom = settings.value(prefix + "__geometry")
        if geom is not None:
            dialog.restoreGeometry(geom)  # type: ignore[arg-type]

    def _save() -> None:
        for name, w in fields.items():
            if w is None or not _qt_is_valid(w):
                continue
            if isinstance(w, QComboBox):
                settings.setValue(prefix + name, w.currentText())
            elif isinstance(w, QCheckBox):
                settings.setValue(prefix + name, bool(w.isChecked()))
            elif isinstance(w, QLineEdit):
                settings.setValue(prefix + name, w.text())
        if size:
            settings.setValue(prefix + "__geometry", dialog.saveGeometry())

    # Forms save only when confirmed; tool dialogs with a plain "Close" (save_on_close) save on any close.
    sig = getattr(dialog, "finished" if save_on_close else "accepted", None)
    if sig is not None:
        sig.connect(lambda *_a: _save())


def attach_search_icon(line_edit: QLineEdit) -> QAction:
    """Attaches a leading monochrome search SVG icon to a filter QLineEdit."""
    return line_edit.addAction(
        get_icon("search", TEXT_MUTED, ICON_SM),
        QLineEdit.ActionPosition.LeadingPosition,
    )


class DCCAssetBrowserWidget(QWidget):
    """Shared importable-asset filter bar and multi-column tree for DCC import dialogs."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        search_placeholder: str = "Filter assets…",
    ) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)

        filter_row.addWidget(QLabel("Project:"))
        self.project_combo = QComboBox()
        filter_row.addWidget(self.project_combo)

        filter_row.addWidget(QLabel("Scope:"))
        self.scope_combo = QComboBox()
        self.scope_combo.addItem("All Repo & Published", "all")
        self.scope_combo.addItem("Component Repo Only", "repo")
        self.scope_combo.addItem("Published Deliverables Only", "published")
        filter_row.addWidget(self.scope_combo)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(search_placeholder)
        self.search_edit.setClearButtonEnabled(True)
        attach_search_icon(self.search_edit)
        filter_row.addWidget(self.search_edit, 1)
        root.addLayout(filter_row)

        self.asset_tree = QTreeWidget()
        self.asset_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.asset_tree.setAlternatingRowColors(True)
        self.asset_tree.setHeaderLabels(["File / Asset", "Kind", "Component", "Version", "Details"])
        self.asset_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.asset_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.asset_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.asset_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.asset_tree.header().setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        self.asset_tree.setColumnWidth(4, 180)
        root.addWidget(self.asset_tree, 1)


class ShortcutsDialog(QDialog):
    """Keyboard shortcuts reference dialog for Obol."""

    # Fallback list used when no live table is passed; the main window passes the exact table it registers.
    SHORTCUTS: list[tuple[str, str]] = [
        ("Ctrl+N", "New Project…"),
        ("Ctrl+Shift+P", "Open Project Manager…"),
        ("Ctrl+Shift+N", "Add Component…"),
        ("Alt+Up / Alt+Down", "Reorder Selected Component / Group"),
        ("Ctrl+U", "Version Up Working"),
        ("Ctrl+Shift+S", "REAPER Increment Save"),
        ("Ctrl+I", "Ingest File… (Working / Repo)"),
        ("Ctrl+P", "Publish Deliverable…"),
        ("Ctrl+D", "Send Selected Media to DCC"),
        ("Ctrl+M", "Open DCC Media Manager…"),
        ("Ctrl+S", "Save Inspector Metadata"),
        ("Ctrl+Shift+C", "Copy Metadata"),
        ("Ctrl+Shift+V", "Paste Metadata"),
        ("Ctrl+F", "Focus Active Search Filter"),
        ("F5", "Refresh & Reconcile"),
        ("Delete", "Delete Selected Item"),
        ("Ctrl+/", "Show Keyboard Shortcuts…"),
    ]

    def __init__(self, parent: Optional[QWidget] = None, shortcuts: Optional[list[tuple[str, str]]] = None) -> None:
        super().__init__(parent)
        if shortcuts is not None:
            self.SHORTCUTS = list(shortcuts)
        self.setWindowTitle("Keyboard Shortcuts")
        self.resize(520, 440)
        apply_studio_dark_theme(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        hdr = QLabel("Obol Keyboard Shortcuts")
        hdr.setObjectName("SectionHeader")
        layout.addWidget(hdr)

        self.table = QTableWidget(len(self.SHORTCUTS), 2)
        self.table.setHorizontalHeaderLabels(["Shortcut", "Action"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)

        for row_idx, (keys, desc) in enumerate(self.SHORTCUTS):
            k_item = QTableWidgetItem(keys)
            k_item.setFlags(k_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            d_item = QTableWidgetItem(desc)
            d_item.setFlags(d_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row_idx, 0, k_item)
            self.table.setItem(row_idx, 1, d_item)
        layout.addWidget(self.table, 1)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        layout.addWidget(DialogFooter(self, primary_button=close_btn))
