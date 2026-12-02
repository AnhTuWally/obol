"""Shared reusable UI primitives, feedback banners, busy runners, and composite widgets."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence

from PySide6.QtCore import QObject, QPoint, QSize, QThread, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QDesktopServices, QFont, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _qt_is_valid

from obol.core.preview import resolve_custom_thumbnail
from obol.gui.icons import get_icon
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.tokens import ICON_SM, TEXT_MUTED, TEXT_SECONDARY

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
    """Shared importable-asset filter bar, multi-column tree, and live preview pane for DCC import dialogs."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        search_placeholder: str = "Filter assets…",
        hub: Optional[Any] = None,
        thumbnail_service: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self._hub = hub if hub is not None else getattr(parent, "hub", None)
        self._last_project_root: Optional[Path] = None
        self._inline_thumb_items: dict[str, list[QTreeWidgetItem]] = {}
        self._quick_look_dlg: Optional[Any] = None
        self._owns_thumb_service = False

        svc = thumbnail_service
        if svc is None and parent is not None:
            svc = getattr(parent, "thumbnail_service", None)
            if svc is None:
                win = parent.window()
                svc = getattr(win, "thumbnail_service", None) if win is not None else None
        if svc is None and self._hub is not None:
            from obol.gui.thumbnail_service import ThumbnailService

            svc = ThumbnailService(self._hub, parent=self)
            self._owns_thumb_service = True
        self._thumbnail_service = svc
        if self._thumbnail_service is not None:
            self._thumbnail_service.previewReady.connect(self._on_inline_thumb_ready)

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

        hub_cfg = getattr(self._hub, "config", None)
        thumbs_default = bool(getattr(hub_cfg, "show_inline_thumbnails", True))
        self.thumbs_check = QCheckBox("Thumbs")
        self.thumbs_check.setChecked(thumbs_default)
        self.thumbs_check.setToolTip("Show inline thumbnails for media that have one")
        self.thumbs_check.toggled.connect(self._on_thumbs_toggled)
        filter_row.addWidget(self.thumbs_check)

        self.preview_pane_check = QCheckBox("Preview")
        self.preview_pane_check.setChecked(True)
        self.preview_pane_check.setToolTip("Show live side preview pane")
        self.preview_pane_check.toggled.connect(self._on_preview_pane_toggled)
        filter_row.addWidget(self.preview_pane_check)
        root.addLayout(filter_row)

        self.content_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.content_splitter.setHandleWidth(6)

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
        self.asset_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.asset_tree.customContextMenuRequested.connect(self._ctx_asset_tree)
        self.asset_tree.currentItemChanged.connect(lambda _c, _p: self._sync_preview_pane())
        self.asset_tree.itemSelectionChanged.connect(self._sync_preview_pane)

        sc_ql = QShortcut(QKeySequence(Qt.Key.Key_Space), self.asset_tree, activated=self._action_quick_look)
        sc_ql.setContext(Qt.ShortcutContext.WidgetShortcut)

        self.preview_pane = QFrame(self.content_splitter)
        self.preview_pane.setObjectName("PanelCard")
        self.preview_pane.setMinimumWidth(240)
        self.preview_pane.setMaximumWidth(380)
        pv_lay = QVBoxLayout(self.preview_pane)
        pv_lay.setContentsMargins(10, 10, 10, 10)
        pv_lay.setSpacing(6)

        pv_hdr = QHBoxLayout()
        pv_hdr.setSpacing(6)
        self.preview_badge = QLabel("Preview")
        self.preview_badge.setObjectName("ContextBadge")
        pv_hdr.addWidget(self.preview_badge)
        pv_hdr.addStretch(1)
        pv_lay.addLayout(pv_hdr)

        self.preview_title_label = QLabel("No media selected")
        pv_tfont = QFont(self.font())
        pv_tfont.setBold(True)
        pv_tfont.setPointSize(max(10, pv_tfont.pointSize() + 1))
        self.preview_title_label.setFont(pv_tfont)
        self.preview_title_label.setWordWrap(True)
        pv_lay.addWidget(self.preview_title_label)

        self.preview_subtitle_label = QLabel("")
        self.preview_subtitle_label.setObjectName("MutedText")
        self.preview_subtitle_label.setWordWrap(True)
        pv_lay.addWidget(self.preview_subtitle_label)

        self.preview_card: Optional[Any] = None
        if self._thumbnail_service is not None:
            from obol.gui.preview_widgets import InspectorPreviewCard

            self.preview_card = InspectorPreviewCard(self._thumbnail_service, parent=self.preview_pane)
            self.preview_card.quickLookRequested.connect(self._action_quick_look)
            self.preview_card.hide()
            pv_lay.addWidget(self.preview_card)

        self.preview_empty_label = QLabel("Select a file to preview\nPress Space for full Quick Preview")
        self.preview_empty_label.setObjectName("MutedText")
        self.preview_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_empty_label.setWordWrap(True)
        pv_lay.addWidget(self.preview_empty_label, 1)

        self.preview_details_label = QLabel("")
        self.preview_details_label.setObjectName("MutedText")
        self.preview_details_label.setWordWrap(True)
        self.preview_details_label.hide()
        pv_lay.addWidget(self.preview_details_label)

        pv_lay.addStretch(1)

        pv_actions = QHBoxLayout()
        pv_actions.setSpacing(6)
        self.preview_ql_btn = QPushButton("Quick Preview (Space)")
        self.preview_ql_btn.setObjectName("SubtleToolButton")
        self.preview_ql_btn.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        self.preview_ql_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.preview_ql_btn.setEnabled(False)
        self.preview_ql_btn.clicked.connect(self._action_quick_look)
        pv_actions.addWidget(self.preview_ql_btn, 1)

        self.preview_folder_btn = QPushButton("Folder")
        self.preview_folder_btn.setObjectName("SubtleToolButton")
        self.preview_folder_btn.setIcon(get_icon("folder", TEXT_SECONDARY, ICON_SM))
        self.preview_folder_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.preview_folder_btn.setEnabled(False)
        self.preview_folder_btn.clicked.connect(self._action_open_selected_folder)
        pv_actions.addWidget(self.preview_folder_btn)
        pv_lay.addLayout(pv_actions)

        self.content_splitter.addWidget(self.asset_tree)
        self.content_splitter.addWidget(self.preview_pane)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 0)
        self.content_splitter.setSizes([620, 300])
        root.addWidget(self.content_splitter, 1)

    def _resolve_entry_custom_thumb(self, entry: dict[str, Any], proot: Optional[Path]) -> Optional[Path]:
        if proot is None:
            return None
        thumb_rel = str(entry.get("thumbnail") or "")
        comp = str(entry.get("component") or "")
        if not thumb_rel or not comp:
            return None
        return resolve_custom_thumbnail(proot, comp, thumb_rel)

    def refresh_row_thumbnails(self, project_root: Optional[Path] = None) -> None:
        """Populates inline thumbnails on rows that actually have a visual thumbnail."""
        if project_root is not None:
            self._last_project_root = project_root
        proot = self._last_project_root
        self._inline_thumb_items.clear()
        show_thumbs = self.thumbs_check.isChecked() and self._thumbnail_service is not None
        self.asset_tree.setIconSize(QSize(32, 20) if show_thumbs else QSize(16, 16))

        for i in range(self.asset_tree.topLevelItemCount()):
            item = self.asset_tree.topLevelItem(i)
            if item is None:
                continue
            if not show_thumbs:
                item.setIcon(0, QIcon())
                continue
            entry = item.data(0, Qt.ItemDataRole.UserRole)
            if not isinstance(entry, dict) or not entry.get("file_path"):
                item.setIcon(0, QIcon())
                continue
            fpath = Path(str(entry["file_path"]))
            custom_thumb = self._resolve_entry_custom_thumb(entry, proot)
            req_key, hit = self._thumbnail_service.request_preview(
                fpath,
                bucket="row",
                target_size=(64, 40),
                custom_thumb_path=custom_thumb,
                is_remote_only=not bool(entry.get("exists", True)),
            )
            if hit is not None:
                pix, _meta = hit
                if pix is not None and not pix.isNull():
                    item.setIcon(0, QIcon(pix))
                else:
                    item.setIcon(0, QIcon())
            else:
                item.setIcon(0, QIcon())
                self._inline_thumb_items.setdefault(req_key, []).append(item)

        self._sync_preview_pane()

    def _on_thumbs_toggled(self, checked: bool) -> None:
        if self._hub is not None and hasattr(self._hub, "config"):
            self._hub.config.show_inline_thumbnails = bool(checked)
            self._hub.save_config()
        self.refresh_row_thumbnails()

    def _on_preview_pane_toggled(self, checked: bool) -> None:
        self.preview_pane.setVisible(bool(checked))
        if not checked:
            if self.preview_card is not None:
                self.preview_card.stop_playback()
        else:
            self._sync_preview_pane()

    def _on_inline_thumb_ready(self, req_key: str, pix: object, _meta: object) -> None:
        items = self._inline_thumb_items.pop(req_key, [])
        if not items or not self.thumbs_check.isChecked():
            return
        if not isinstance(pix, QPixmap) or pix.isNull():
            return
        icon = QIcon(pix)
        for item in items:
            if _qt_is_valid(item) and item.treeWidget() is self.asset_tree:
                item.setIcon(0, icon)

    def _preview_info_for_item(self, item: Optional[QTreeWidgetItem]) -> Optional[dict[str, Any]]:
        if item is None:
            return None
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(entry, dict) or not entry.get("file_path"):
            return None
        fpath = Path(str(entry["file_path"]))
        proot = self._last_project_root
        if proot is None and self.project_combo.currentData():
            proot = Path(str(self.project_combo.currentData()))
        custom_thumb = self._resolve_entry_custom_thumb(entry, proot)
        scope = str(entry.get("scope") or "")
        badge = "Published" if scope == "published" else ("Repo Asset" if scope == "repo" else "Media")
        comp = str(entry.get("component") or "")
        ver_lbl = str(entry.get("version_label") or "")
        asset_key = str(entry.get("asset_key") or "")
        sub_parts = [p for p in (comp, asset_key, ver_lbl) if p]
        return {
            "path": fpath,
            "custom_thumb": custom_thumb,
            "badge": badge,
            "title": str(entry.get("file_name") or fpath.name),
            "subtitle": "  •  ".join(sub_parts),
            "note": str(entry.get("note") or ""),
            "tags": [str(t) for t in (entry.get("tags") or []) if str(t).strip()],
            "author": str(entry.get("author") or ""),
            "license": str(entry.get("license") or ""),
            "is_remote": not bool(entry.get("exists", True)),
        }

    def _active_preview_item(self) -> Optional[QTreeWidgetItem]:
        curr = self.asset_tree.currentItem()
        if curr is not None and self._preview_info_for_item(curr) is not None:
            return curr
        for it in self.asset_tree.selectedItems():
            if self._preview_info_for_item(it) is not None:
                return it
        return curr

    def _sync_preview_pane(self) -> None:
        if not self.preview_pane_check.isChecked():
            return
        info = self._preview_info_for_item(self._active_preview_item())
        if info is None:
            self.preview_badge.setText("Preview")
            self.preview_title_label.setText("No media selected")
            self.preview_subtitle_label.setText("")
            self.preview_details_label.hide()
            self.preview_empty_label.show()
            self.preview_ql_btn.setEnabled(False)
            self.preview_folder_btn.setEnabled(False)
            if self.preview_card is not None:
                self.preview_card.set_target(None)
            return

        self.preview_empty_label.hide()
        self.preview_badge.setText(info["badge"])
        self.preview_title_label.setText(info["title"])
        self.preview_subtitle_label.setText(info["subtitle"])

        detail_parts: list[str] = []
        if info["note"]:
            detail_parts.append(f"Note: {info['note']}")
        if info["tags"]:
            detail_parts.append(f"Tags: {', '.join(info['tags'])}")
        credit = " · ".join(p for p in (info["author"], info["license"]) if p)
        if credit:
            detail_parts.append(f"Credit: {credit}")
        if detail_parts:
            self.preview_details_label.setText("\n".join(detail_parts))
            self.preview_details_label.show()
        else:
            self.preview_details_label.hide()

        self.preview_ql_btn.setEnabled(self._thumbnail_service is not None)
        self.preview_folder_btn.setEnabled(info["path"].parent.exists())
        if self.preview_card is not None:
            self.preview_card.set_target(
                info["path"],
                custom_thumb_path=info["custom_thumb"],
                title=info["title"],
                file_count=1,
                is_remote_only=info["is_remote"],
                can_customize=False,
            )

    def _action_open_selected_folder(self) -> None:
        info = self._preview_info_for_item(self._active_preview_item())
        if info is not None:
            open_folder_in_os(info["path"].parent)

    def _ctx_asset_tree(self, pos: QPoint) -> None:
        item = self.asset_tree.itemAt(pos)
        if item is None:
            return
        info = self._preview_info_for_item(item)
        if info is None:
            return
        menu = QMenu(self)
        act_ql = menu.addAction("Quick Preview\tSpace")
        act_ql.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        act_ql.setEnabled(self._thumbnail_service is not None)
        act_folder = menu.addAction("Open Folder in Explorer")
        act_copy = menu.addAction("Copy File Path")
        chosen = menu.exec(self.asset_tree.viewport().mapToGlobal(pos))
        if chosen == act_ql:
            self._action_quick_look()
        elif chosen == act_folder:
            open_folder_in_os(info["path"].parent)
        elif chosen == act_copy:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(str(info["path"]))

    def _action_quick_look(self) -> None:
        if self._thumbnail_service is None:
            return
        info = self._preview_info_for_item(self._active_preview_item())
        if info is None:
            return
        from obol.gui.preview_widgets import QuickLookDialog

        if self._quick_look_dlg is None:
            self._quick_look_dlg = QuickLookDialog(self._thumbnail_service, parent=self)
            self._quick_look_dlg.stepRequested.connect(self._step_quick_look)
        self._quick_look_dlg.show_target(
            info["path"],
            custom_thumb_path=info["custom_thumb"],
            title=info["title"],
            is_remote_only=info["is_remote"],
            note=info["note"],
        )
        self._quick_look_dlg.show()
        self._quick_look_dlg.raise_()
        self._quick_look_dlg.activateWindow()

    def _step_quick_look(self, delta: int) -> None:
        curr = self.asset_tree.currentItem()
        if curr is None:
            return
        nxt = self.asset_tree.itemBelow(curr) if delta > 0 else self.asset_tree.itemAbove(curr)
        while nxt is not None:
            info = self._preview_info_for_item(nxt)
            if info is not None and not nxt.isHidden():
                self.asset_tree.setCurrentItem(nxt)
                if self._quick_look_dlg is not None and self._quick_look_dlg.isVisible():
                    self._quick_look_dlg.show_target(
                        info["path"],
                        custom_thumb_path=info["custom_thumb"],
                        title=info["title"],
                        is_remote_only=info["is_remote"],
                        note=info["note"],
                    )
                return
            nxt = self.asset_tree.itemBelow(nxt) if delta > 0 else self.asset_tree.itemAbove(nxt)

    def shutdown_preview(self) -> None:
        if self.preview_card is not None:
            self.preview_card.stop_playback()
        if self._quick_look_dlg is not None:
            try:
                self._quick_look_dlg.close()
            except Exception:
                pass
        if self._owns_thumb_service and self._thumbnail_service is not None:
            self._thumbnail_service.shutdown()

    def hideEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        if self.preview_card is not None:
            self.preview_card.stop_playback()
        super().hideEvent(event)  # type: ignore[arg-type]

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self.shutdown_preview()
        super().closeEvent(event)  # type: ignore[arg-type]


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
        ("Ctrl+Shift+D", "Browse Project Media to Send to DCC…"),
        ("Ctrl+M", "Open DCC Media Manager…"),
        ("Ctrl+S", "Save Inspector Metadata"),
        ("Ctrl+Shift+C", "Copy Metadata"),
        ("Ctrl+Shift+V", "Paste Metadata"),
        ("Ctrl+F", "Focus Active Search Filter"),
        ("Ctrl+K", "Command Palette & Cross-Project Search…"),
        ("Ctrl+Shift+K", "Cross-Project Asset Crate…"),
        ("Ctrl+0", "Project Overview (Health, Activity & Storage)"),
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
