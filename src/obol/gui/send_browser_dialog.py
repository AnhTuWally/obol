"""Project-wide "Send to DCC" browser: every sendable repo asset / published deliverable in one window.

Opened from the DCC Exchange Bar ("Browse…", Ctrl+Shift+D, or Ctrl+D with nothing selected). Unlike the bar,
which only sees the active component's Repo/Published tabs, this lists the whole project grouped as
Component → Asset/Deliverable → versions → files, so media can be found and sent without switching components.

`group_sendable_assets` is the Qt-free grouping/filtering core (unit-tested on its own); the dialog only renders it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from PySide6.QtCore import QEvent, QMimeData, QPoint, QSize, Qt, QUrl
from PySide6.QtGui import QColor, QDrag, QFont, QIcon, QKeySequence, QPixmap, QResizeEvent, QShortcut
from shiboken6 import isValid as qt_is_valid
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
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from obol.core.models import VaultStatus
from obol.core.preview import resolve_custom_thumbnail
from obol.gui.components import (
    DialogFooter,
    InlineStatusBanner,
    attach_search_icon,
    install_no_wheel_guard,
    open_folder_in_os,
    remember_dialog_fields,
    repolish,
    run_with_busy_state,
)
from obol.gui.icons import get_icon
from obol.gui.preview_widgets import InspectorPreviewCard
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.thumbnail_service import ThumbnailService
from obol.gui.tokens import ICON_SM, INFO_PALE, TEXT_DISABLED, TEXT_MUTED, TEXT_SECONDARY, TEXT_SUBTLE

# --------------------------------------------------------------------------------------------------------------
# Qt-free grouping
# --------------------------------------------------------------------------------------------------------------

_AUDIO_EXT = {"wav", "aif", "aiff", "flac", "mp3", "ogg", "m4a", "aac", "bwf", "mid", "midi"}
_VIDEO_EXT = {"mov", "mp4", "mxf", "avi", "mkv", "webm", "m4v", "r3d", "braw"}
_IMAGE_EXT = {"png", "jpg", "jpeg", "tif", "tiff", "exr", "dpx", "psd", "gif", "bmp", "webp"}


def file_kind(file_type: str) -> str:
    """Coarse media kind for icons: audio / video / image / other."""
    ft = (file_type or "").lower().lstrip(".")
    if ft in _AUDIO_EXT:
        return "audio"
    if ft in _VIDEO_EXT:
        return "video"
    if ft in _IMAGE_EXT:
        return "image"
    return "other"


@dataclass
class SendableFile:
    path: Path
    file_name: str
    file_type: str
    output_label: str = ""
    exists: bool = True


@dataclass
class VersionGroup:
    version: int
    label: str
    is_latest: bool
    note: str = ""
    thumbnail: str = ""
    author: str = ""
    license: str = ""
    tags: list[str] = field(default_factory=list)
    files: list[SendableFile] = field(default_factory=list)

    @property
    def sendable_paths(self) -> list[Path]:
        return [f.path for f in self.files if f.exists]


@dataclass
class AssetGroup:
    component: str
    scope: str  # "repo" | "published"
    asset_key: str
    name: str
    versions: list[VersionGroup] = field(default_factory=list)  # newest first

    @property
    def latest(self) -> Optional[VersionGroup]:
        return self.versions[0] if self.versions else None

    @property
    def display_name(self) -> str:
        if self.asset_key == "__legacy__":
            return "Published (legacy)"
        return self.name or self.asset_key


@dataclass
class ComponentGroup:
    component: str
    is_current: bool
    assets: list[AssetGroup] = field(default_factory=list)

    @property
    def latest_paths(self) -> list[Path]:
        out: list[Path] = []
        for a in self.assets:
            if a.latest is not None:
                out.extend(a.latest.sendable_paths)
        return out


def _row_matches(row: dict[str, Any], terms: list[str]) -> bool:
    if not terms:
        return True
    hay = " ".join(
        str(row.get(k) or "")
        for k in ("component", "name", "asset_key", "file_name", "output_label", "note", "file_type", "version_label")
    ).lower()
    return all(t in hay for t in terms)


def available_file_types(rows: Iterable[dict[str, Any]]) -> list[str]:
    return sorted({str(r.get("file_type") or "").lower() for r in rows if r.get("file_type")})


def group_sendable_assets(
    rows: Iterable[dict[str, Any]],
    *,
    latest_only: bool = True,
    scope: str = "all",
    file_type: str = "",
    query: str = "",
    current_component: str = "",
) -> list[ComponentGroup]:
    """Groups `ObolWorkspace.list_importable_assets` rows into Component → Asset → Version → files.

    - `scope`: "all" | "repo" | "published".
    - `file_type`: keep only files of this extension ("" = any).
    - `query`: whitespace-separated terms, all of which must appear in the component/asset/file/label/note text.
    - `latest_only`: keep only each asset's latest version.
    The current component sorts first; others alphabetically. Versions are newest first. Assets left with no
    files after filtering are dropped, as are components left with no assets.
    """
    terms = [t for t in (query or "").lower().split() if t]
    ft_filter = (file_type or "").lower().lstrip(".")

    assets: dict[tuple[str, str, str], AssetGroup] = {}
    versions: dict[tuple[str, str, str, int], VersionGroup] = {}
    for row in rows:
        row_scope = str(row.get("scope") or "")
        if scope in ("repo", "published") and row_scope != scope:
            continue
        if latest_only and not row.get("is_latest"):
            continue
        row_ft = str(row.get("file_type") or "").lower()
        if ft_filter and row_ft != ft_filter:
            continue
        if not _row_matches(row, terms):
            continue

        comp = str(row.get("component") or "")
        akey = (comp, row_scope, str(row.get("asset_key") or ""))
        asset = assets.get(akey)
        if asset is None:
            asset = AssetGroup(component=comp, scope=row_scope, asset_key=akey[2], name=str(row.get("name") or ""))
            assets[akey] = asset
        ver_num = int(row.get("version") or 0)
        vkey = (*akey, ver_num)
        ver = versions.get(vkey)
        if ver is None:
            ver = VersionGroup(
                version=ver_num,
                label=str(row.get("version_label") or f"v{ver_num:03d}"),
                is_latest=bool(row.get("is_latest")),
                note=str(row.get("note") or ""),
                thumbnail=str(row.get("thumbnail") or ""),
                author=str(row.get("author") or ""),
                license=str(row.get("license") or ""),
                tags=[str(t) for t in (row.get("tags") or []) if str(t).strip()],
            )
            versions[vkey] = ver
            asset.versions.append(ver)
        else:
            if not ver.thumbnail and row.get("thumbnail"):
                ver.thumbnail = str(row.get("thumbnail") or "")
            if not ver.author and row.get("author"):
                ver.author = str(row.get("author") or "")
            if not ver.license and row.get("license"):
                ver.license = str(row.get("license") or "")
            if not ver.tags and row.get("tags"):
                ver.tags = [str(t) for t in (row.get("tags") or []) if str(t).strip()]
        fpath = Path(row["file_path"]) if row.get("file_path") else Path(str(row.get("file_name") or ""))
        ver.files.append(
            SendableFile(
                path=fpath,
                file_name=str(row.get("file_name") or fpath.name),
                file_type=row_ft,
                output_label=str(row.get("output_label") or ""),
                exists=bool(row.get("exists", True)),
            )
        )

    comps: dict[str, ComponentGroup] = {}
    for asset in assets.values():
        asset.versions.sort(key=lambda v: v.version, reverse=True)
        cg = comps.get(asset.component)
        if cg is None:
            cg = ComponentGroup(component=asset.component, is_current=asset.component == current_component)
            comps[asset.component] = cg
        cg.assets.append(asset)

    scope_order = {"repo": 0, "published": 1}
    for cg in comps.values():
        cg.assets.sort(key=lambda a: (scope_order.get(a.scope, 2), a.display_name.lower()))
    return sorted(comps.values(), key=lambda c: (not c.is_current, c.component.lower()))


# --------------------------------------------------------------------------------------------------------------
# Dialog
# --------------------------------------------------------------------------------------------------------------

PATHS_ROLE = Qt.ItemDataRole.UserRole
COMPONENT_ROLE = Qt.ItemDataRole.UserRole + 1
KIND_ROLE = Qt.ItemDataRole.UserRole + 2  # "component" | "asset" | "version" | "file"
CUSTOM_THUMB_ROLE = Qt.ItemDataRole.UserRole + 3  # Optional[Path]
PREVIEW_INFO_ROLE = Qt.ItemDataRole.UserRole + 4  # Optional[dict[str, Any]]

_KIND_ICON = {"audio": "audio_waveform", "video": "film", "image": "image", "other": "file_text"}


class _SendTree(QTreeWidget):
    """Tree whose selection can be dragged out as local file URLs (into a DCC or Explorer)."""

    def __init__(self, owner: Any) -> None:
        super().__init__(owner)
        self._owner = owner
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)

    def startDrag(self, _supported: Qt.DropAction) -> None:  # noqa: N802 (Qt override)
        paths = self._owner.selected_paths()
        if not paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


class DCCSendBrowserWidget(QWidget):
    """Reusable project-wide browser of sendable media with a one-click Send to the target DCC."""

    _STALE_AFTER_S = 30.0

    def __init__(
        self,
        host: Any,
        parent: Optional[QWidget] = None,
        *,
        show_target_row: bool = True,
        show_close_button: bool = False,
        close_callback: Optional[Any] = None,
        margins: tuple[int, int, int, int] = (8, 8, 8, 8),
    ) -> None:
        super().__init__(parent)
        self.host = host
        self._show_target_row = show_target_row
        self._rows: list[dict[str, Any]] = []
        self._rows_project: Optional[Path] = None
        self._loaded_ts = 0.0
        self._dirty = True
        self._loading = False
        self._last_target_key = ""
        self._user_preview_override: Optional[bool] = None
        self._syncing_preview_auto: bool = False
        self._owns_thumb_service = False
        self._thumbnail_service = getattr(host, "thumbnail_service", None)
        if self._thumbnail_service is None and getattr(host, "hub", None) is not None:
            self._thumbnail_service = ThumbnailService(host.hub, parent=self)
            self._owns_thumb_service = True
        self._inline_thumb_items: dict[str, list[QTreeWidgetItem]] = {}
        self._quick_look_dlg: Optional[Any] = None
        if self._thumbnail_service is not None:
            self._thumbnail_service.previewReady.connect(self._on_inline_thumb_ready)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(*margins)
        layout.setSpacing(6)

        # Target row (shown in standalone dialog; hidden when hosted in DCCHubDialog with a shared header)
        self.target_combo: Optional[QComboBox] = None
        self.status_pill: Optional[QLabel] = None
        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumWidth(145)
        self.mode_combo.setToolTip("How media is placed in the DCC")

        if show_target_row:
            target_row = QHBoxLayout()
            target_row.setSpacing(6)
            target_row.addWidget(QLabel("Send to:"))
            self.target_combo = QComboBox()
            self.target_combo.setMinimumWidth(190)
            self.target_combo.setToolTip("Auto follows the live DCC; pick one to pin it (shared with the DCC bar)")
            target_row.addWidget(self.target_combo, 1)
            target_row.addWidget(QLabel("Mode:"))
            target_row.addWidget(self.mode_combo, 1)
            self.status_pill = QLabel("No live DCC")
            self.status_pill.setObjectName("StatusPillLocal")
            target_row.addWidget(self.status_pill)
            layout.addLayout(target_row)
            install_no_wheel_guard(self.target_combo)

        # Filter row
        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search component, asset, file, note…  (Ctrl+F)")
        self.search_edit.setClearButtonEnabled(True)
        attach_search_icon(self.search_edit)
        filter_row.addWidget(self.search_edit, 3)
        self.scope_combo = QComboBox()
        self.scope_combo.addItem("Repo & Published", "all")
        self.scope_combo.addItem("Repo Assets", "repo")
        self.scope_combo.addItem("Published", "published")
        filter_row.addWidget(self.scope_combo)
        self.type_combo = QComboBox()
        self.type_combo.addItem("All file types", "")
        self.type_combo.setMinimumContentsLength(9)
        filter_row.addWidget(self.type_combo)
        self.latest_only_check = QCheckBox("Latest only")
        self.latest_only_check.setChecked(True)
        self.latest_only_check.setToolTip("Show only each asset's latest version (uncheck to browse older versions)")
        filter_row.addWidget(self.latest_only_check)
        hub_cfg = getattr(getattr(host, "hub", None), "config", None)
        thumbs_default = bool(getattr(hub_cfg, "show_inline_thumbnails", True))
        self.thumbs_check = QCheckBox("Thumbs")
        self.thumbs_check.setChecked(thumbs_default)
        self.thumbs_check.setToolTip("Show inline file thumbnails")
        filter_row.addWidget(self.thumbs_check)
        self.preview_pane_check = QCheckBox("Preview")
        self.preview_pane_check.setChecked(True)
        self.preview_pane_check.setToolTip("Show live side preview pane")
        filter_row.addWidget(self.preview_pane_check)
        layout.addLayout(filter_row)
        install_no_wheel_guard(self.mode_combo, self.scope_combo, self.type_combo)

        # Content splitter: Left = Media Tree, Right = Live Preview Pane
        self.content_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.content_splitter.setHandleWidth(4)

        tree_container = QWidget(self.content_splitter)
        tree_lay = QVBoxLayout(tree_container)
        tree_lay.setContentsMargins(0, 0, 0, 0)
        tree_lay.setSpacing(4)

        self.tree = _SendTree(self)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setHeaderLabels(["Name", "Type", "Version", "Note"])
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        hdr = self.tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(3, 180)
        tree_lay.addWidget(self.tree, 1)

        self.empty_label = QLabel("")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setStyleSheet(f"color: {TEXT_MUTED};")
        self.empty_label.hide()
        tree_lay.addWidget(self.empty_label)

        self.preview_pane = QFrame(self.content_splitter)
        self.preview_pane.setObjectName("PanelCard")
        self.preview_pane.setMinimumWidth(220)
        self.preview_pane.setMaximumWidth(360)
        pv_lay = QVBoxLayout(self.preview_pane)
        pv_lay.setContentsMargins(8, 8, 8, 8)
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

        self.preview_card: Optional[InspectorPreviewCard] = None
        if self._thumbnail_service is not None:
            self.preview_card = InspectorPreviewCard(self._thumbnail_service, parent=self.preview_pane)
            self.preview_card.quickLookRequested.connect(self._action_quick_look)
            self.preview_card.hide()
            pv_lay.addWidget(self.preview_card)

        self.preview_empty_label = QLabel("Select an asset, version, or file to preview\nPress Space for full Quick Preview")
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

        self.content_splitter.addWidget(tree_container)
        self.content_splitter.addWidget(self.preview_pane)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 0)
        self.content_splitter.setSizes([540, 280])
        layout.addWidget(self.content_splitter, 1)

        self.banner = InlineStatusBanner(self)
        layout.addWidget(self.banner)

        # Footer / Action row
        self.selection_label = QLabel("Nothing selected")
        self.selection_label.setStyleSheet(f"color: {TEXT_SUBTLE};")
        self.selection_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setIcon(get_icon("refresh", TEXT_SECONDARY, ICON_SM))
        self.refresh_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.refresh_btn.setToolTip("Rescan the project and live DCCs")
        self.send_btn = QPushButton("Send")
        self.send_btn.setIcon(get_icon("send", TEXT_SECONDARY, ICON_SM))
        self.send_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.send_btn.setDefault(False)
        self.send_btn.setAutoDefault(False)

        left_widgets: list[QWidget] = [self.refresh_btn, self.selection_label]
        if not show_target_row:
            mode_lbl = QLabel("Mode:")
            mode_lbl.setObjectName("MutedText")
            left_widgets.extend([mode_lbl, self.mode_combo])

        close_btn: Optional[QPushButton] = None
        if show_close_button:
            close_btn = QPushButton("Close")
            close_btn.setAutoDefault(False)
            if close_callback is not None:
                close_btn.clicked.connect(close_callback)

        layout.addWidget(
            DialogFooter(
                self,
                left_widgets=left_widgets,
                cancel_button=close_btn,
                primary_button=self.send_btn,
            )
        )

        # Signals
        self.search_edit.textChanged.connect(lambda _t: self._rebuild_tree())
        self.scope_combo.currentIndexChanged.connect(lambda _i: self._rebuild_tree())
        self.type_combo.currentIndexChanged.connect(lambda _i: self._rebuild_tree())
        self.latest_only_check.toggled.connect(lambda _c: self._rebuild_tree())
        self.thumbs_check.toggled.connect(self._on_thumbs_toggled)
        self.preview_pane_check.toggled.connect(self._on_preview_pane_toggled)
        self.tree.itemSelectionChanged.connect(self._on_tree_selection_changed)
        self.tree.currentItemChanged.connect(lambda _c, _p: self._sync_preview_pane())
        self.tree.customContextMenuRequested.connect(self._ctx_tree)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        if self.target_combo is not None:
            self.target_combo.currentIndexChanged.connect(self._on_target_changed)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.refresh_btn.clicked.connect(lambda: self.reload(refresh_targets=True))
        self.send_btn.clicked.connect(self.send_selected)

        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)
        for key in ("Return", "Enter"):
            sc = QShortcut(QKeySequence(key), self.tree, activated=self.send_selected)
            sc.setContext(Qt.ShortcutContext.WidgetShortcut)
        sc_ql = QShortcut(QKeySequence(Qt.Key.Key_Space), self.tree, activated=self._action_quick_look)
        sc_ql.setContext(Qt.ShortcutContext.WidgetShortcut)

        self._on_preview_pane_toggled(self.preview_pane_check.isChecked())

    # ---- public API used by the main window & hub -----------------------------------------------------------

    def prepare_for_show(self) -> None:
        if self._needs_reload():
            self.reload(refresh_targets=True)
        else:
            self._rebuild_tree()
            self.refresh_targets()

    def mark_dirty(self) -> None:
        self._dirty = True
        if self.isVisible() and self.window().isActiveWindow():
            self.reload()

    def on_targets_changed(self, cached: Any) -> None:
        if self.isVisible():
            self._apply_targets(cached)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        if self._user_preview_override is None:
            want_preview = self.width() >= 680
            if self.preview_pane_check.isChecked() != want_preview:
                self._syncing_preview_auto = True
                try:
                    self.preview_pane_check.setChecked(want_preview)
                finally:
                    self._syncing_preview_auto = False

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

    # ---- data ------------------------------------------------------------------------------------------------

    def _project_root(self) -> Optional[Path]:
        return getattr(self.host, "active_project_root", None)

    def _current_component(self) -> str:
        return str(getattr(self.host, "active_component_path", "") or "")

    def _needs_reload(self) -> bool:
        return (
            self._dirty
            or self._rows_project != self._project_root()
            or (time.monotonic() - self._loaded_ts) > self._STALE_AFTER_S
        )

    def reload(self, refresh_targets: bool = False) -> None:
        if refresh_targets:
            self.refresh_targets()
        project_root = self._project_root()
        if project_root is None:
            self._rows, self._rows_project = [], None
            self._dirty = False
            self._rebuild_tree()
            return
        if self._loading:
            return
        self._loading = True
        workspace = self.host.workspace

        def _work() -> list[dict[str, Any]]:
            return list(workspace.list_importable_assets(project_root, current_component=""))

        def _done(rows: list[dict[str, Any]]) -> None:
            self._loading = False
            self._rows = rows
            self._rows_project = project_root
            self._loaded_ts = time.monotonic()
            self._dirty = False
            self._refresh_type_combo()
            self._rebuild_tree()

        def _fail(exc: Exception) -> None:
            self._loading = False
            self.banner.set_feedback(f"Could not scan project: {exc}", "error")

        run_with_busy_state(
            self,
            _work,
            on_success=_done,
            on_error=_fail,
            disable_widgets=[self.refresh_btn],
        )

    def _refresh_type_combo(self) -> None:
        prev = str(self.type_combo.currentData() or "")
        types = available_file_types(self._rows)
        self.type_combo.blockSignals(True)
        self.type_combo.clear()
        self.type_combo.addItem("All file types", "")
        for ft in types:
            self.type_combo.addItem(f".{ft}", ft)
        idx = self.type_combo.findData(prev)
        self.type_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.type_combo.blockSignals(False)

    # ---- tree ------------------------------------------------------------------------------------------------

    def _rebuild_tree(self) -> None:
        current = self._current_component()
        groups = group_sendable_assets(
            self._rows,
            latest_only=self.latest_only_check.isChecked(),
            scope=str(self.scope_combo.currentData() or "all"),
            file_type=str(self.type_combo.currentData() or ""),
            query=self.search_edit.text(),
            current_component=current,
        )
        filtering = bool(self.search_edit.text().strip()) or bool(self.type_combo.currentData())
        latest_only = self.latest_only_check.isChecked()

        self._inline_thumb_items.clear()
        show_thumbs = self.thumbs_check.isChecked() and self._thumbnail_service is not None
        self.tree.setIconSize(QSize(32, 20) if show_thumbs else QSize(16, 16))
        self.tree.setUpdatesEnabled(False)
        self.tree.clear()
        proot = self._project_root()
        for cg in groups:
            c_item = self._make_item(
                self.tree,
                [cg.component.replace("/", " / ") + ("  (current)" if cg.is_current else ""), "", "", ""],
                kind="component",
                component=cg.component,
                paths=cg.latest_paths,
                icon="folder",
            )
            font = c_item.font(0)
            font.setBold(True)
            c_item.setFont(0, font)
            c_item.setText(1, f"{len(cg.assets)} asset{'s' if len(cg.assets) != 1 else ''}")
            c_item.setToolTip(0, "Select to send the latest version of every asset in this component")

            for asset in cg.assets:
                latest = asset.latest
                latest_thumb = self._resolve_version_thumb(proot, cg.component, latest)
                latest_primary = self._primary_file_for_version(latest)
                a_item = self._make_item(
                    c_item,
                    [
                        asset.display_name,
                        "Published" if asset.scope == "published" else "Repo",
                        latest.label if latest else "",
                        latest.note if latest else "",
                    ],
                    kind="asset",
                    component=cg.component,
                    paths=latest.sendable_paths if latest else [],
                    icon="publish" if asset.scope == "published" else "database",
                )
                a_item.setData(0, CUSTOM_THUMB_ROLE, latest_thumb)
                a_item.setData(
                    0,
                    PREVIEW_INFO_ROLE,
                    self._build_version_preview_info(cg.component, asset, latest, latest_primary),
                )
                a_item.setToolTip(0, f"{asset.asset_key}\nSelect to send the latest version ({latest.label if latest else '—'})")
                if latest_primary is not None:
                    self._request_tree_item_thumb(a_item, latest_primary.path, custom_thumb=latest_thumb, is_exists=latest_primary.exists)
                if latest_only:
                    if latest is not None:
                        self._add_file_items(a_item, cg.component, asset, latest, custom_thumb=latest_thumb)
                else:
                    for ver in asset.versions:
                        ver_thumb = self._resolve_version_thumb(proot, cg.component, ver)
                        ver_primary = self._primary_file_for_version(ver)
                        v_item = self._make_item(
                            a_item,
                            [ver.label + ("  (latest)" if ver.is_latest else ""), f"{len(ver.files)} file(s)", ver.label, ver.note],
                            kind="version",
                            component=cg.component,
                            paths=ver.sendable_paths,
                            icon="layers",
                        )
                        v_item.setData(0, CUSTOM_THUMB_ROLE, ver_thumb)
                        v_item.setData(
                            0,
                            PREVIEW_INFO_ROLE,
                            self._build_version_preview_info(cg.component, asset, ver, ver_primary),
                        )
                        if ver_primary is not None:
                            self._request_tree_item_thumb(v_item, ver_primary.path, custom_thumb=ver_thumb, is_exists=ver_primary.exists)
                        self._add_file_items(v_item, cg.component, asset, ver, custom_thumb=ver_thumb)
                if filtering:
                    a_item.setExpanded(True)
            c_item.setExpanded(cg.is_current or filtering or len(groups) == 1)
        self.tree.setUpdatesEnabled(True)

        if not groups:
            if self._project_root() is None:
                msg = "Open a project to browse its media."
            elif not self._rows:
                msg = "This project has no repo assets or published deliverables yet."
            else:
                msg = "Nothing matches the current filters."
            self.empty_label.setText(msg)
            self.empty_label.show()
        else:
            self.empty_label.hide()
        self._update_send_button()
        self._sync_preview_pane()

    @staticmethod
    def _resolve_version_thumb(
        proot: Optional[Path], component: str, ver: Optional[VersionGroup]
    ) -> Optional[Path]:
        if proot is None or ver is None or not ver.thumbnail:
            return None
        return resolve_custom_thumbnail(proot, component, ver.thumbnail)

    @staticmethod
    def _primary_file_for_version(ver: Optional[VersionGroup]) -> Optional[SendableFile]:
        if ver is None or not ver.files:
            return None
        for f in ver.files:
            if f.exists:
                return f
        return ver.files[0]

    @staticmethod
    def _build_version_preview_info(
        component: str,
        asset: AssetGroup,
        ver: Optional[VersionGroup],
        primary: Optional[SendableFile],
    ) -> Optional[dict[str, Any]]:
        if ver is None or primary is None:
            return None
        scope_lbl = "Published" if asset.scope == "published" else "Repo Asset"
        return {
            "badge": scope_lbl,
            "title": f"{asset.display_name} · {ver.label}",
            "subtitle": f"{component}  •  {primary.file_name}",
            "note": ver.note,
            "tags": list(ver.tags),
            "author": ver.author,
            "license": ver.license,
            "file_count": max(1, len(ver.files)),
            "exists": primary.exists,
            "primary_path": str(primary.path),
        }

    def _add_file_items(
        self,
        parent: QTreeWidgetItem,
        component: str,
        asset: AssetGroup,
        ver: VersionGroup,
        *,
        custom_thumb: Optional[Path] = None,
    ) -> None:
        scope_lbl = "Published File" if asset.scope == "published" else "Repo File"
        for f in ver.files:
            label = f.file_name + (f"  — {f.output_label}" if f.output_label else "")
            item = self._make_item(
                parent,
                [label, f".{f.file_type}" if f.file_type else "", ver.label, ""],
                kind="file",
                component=component,
                paths=[f.path] if f.exists else [],
                icon=_KIND_ICON[file_kind(f.file_type)],
            )
            item.setData(0, CUSTOM_THUMB_ROLE, custom_thumb)
            item.setData(
                0,
                PREVIEW_INFO_ROLE,
                {
                    "badge": scope_lbl,
                    "title": f.file_name,
                    "subtitle": f"{component}  •  {asset.display_name} ({ver.label})",
                    "note": ver.note,
                    "tags": list(ver.tags),
                    "author": ver.author,
                    "license": ver.license,
                    "file_count": 1,
                    "exists": f.exists,
                    "primary_path": str(f.path),
                },
            )
            item.setToolTip(0, str(f.path))
            if not f.exists:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
                item.setToolTip(0, f"Missing on disk: {f.path}")
                for col in range(4):
                    item.setForeground(col, QColor(TEXT_DISABLED))
            else:
                self._request_tree_item_thumb(item, f.path, custom_thumb=custom_thumb, is_exists=True)

    def _is_vault_remote_only(self, path: Path, exists: bool) -> bool:
        if exists or path.is_file():
            return False
        hub = getattr(self.host, "hub", None)
        if hub is None or not hasattr(hub, "get_vault_status"):
            return False
        return hub.get_vault_status() != VaultStatus.DISABLED

    def _request_tree_item_thumb(
        self,
        item: QTreeWidgetItem,
        path: Path,
        *,
        custom_thumb: Optional[Path] = None,
        is_exists: bool = True,
    ) -> None:
        if not self.thumbs_check.isChecked() or self._thumbnail_service is None:
            return
        if not is_exists and custom_thumb is None:
            return
        req_key, hit = self._thumbnail_service.request_preview(
            path,
            bucket="row",
            target_size=(64, 40),
            custom_thumb_path=custom_thumb,
            is_remote_only=self._is_vault_remote_only(path, is_exists),
        )
        if hit is not None:
            pix, _meta = hit
            if pix is not None and not pix.isNull():
                item.setIcon(0, QIcon(pix))
        else:
            self._inline_thumb_items.setdefault(req_key, []).append(item)

    def _on_thumbs_toggled(self, checked: bool) -> None:
        hub = getattr(self.host, "hub", None)
        if hub is not None and hasattr(hub, "config"):
            hub.config.show_inline_thumbnails = bool(checked)
            hub.save_config()
        self._rebuild_tree()

    def _on_preview_pane_toggled(self, checked: bool) -> None:
        if not self._syncing_preview_auto:
            self._user_preview_override = bool(checked)
        self.preview_pane.setVisible(bool(checked))
        if not checked:
            if self.preview_card is not None:
                self.preview_card.stop_playback()
        else:
            self._sync_preview_pane()

    def _on_tree_selection_changed(self) -> None:
        self._update_send_button()
        self._sync_preview_pane()

    def _on_inline_thumb_ready(self, req_key: str, pix: object, _meta: object) -> None:
        items = self._inline_thumb_items.pop(req_key, [])
        if not items or not isinstance(pix, QPixmap) or pix.isNull():
            return
        icon = QIcon(pix)
        for item in items:
            if qt_is_valid(item) and item.treeWidget() is self.tree:
                item.setIcon(0, icon)

    def _preview_info_for_item(self, item: Optional[QTreeWidgetItem]) -> Optional[dict[str, Any]]:
        if item is None:
            return None
        info = item.data(0, PREVIEW_INFO_ROLE)
        if isinstance(info, dict) and info.get("primary_path"):
            path = Path(str(info["primary_path"]))
            custom_thumb = item.data(0, CUSTOM_THUMB_ROLE)
            ct_path = custom_thumb if isinstance(custom_thumb, Path) else None
            exists = bool(info.get("exists", True)) and path.is_file()
            return {
                "path": path,
                "custom_thumb": ct_path,
                "badge": str(info.get("badge") or "Preview"),
                "title": str(info.get("title") or path.name),
                "subtitle": str(info.get("subtitle") or ""),
                "note": str(info.get("note") or ""),
                "tags": list(info.get("tags") or []),
                "author": str(info.get("author") or ""),
                "license": str(info.get("license") or ""),
                "file_count": int(info.get("file_count") or 1),
                "is_remote": self._is_vault_remote_only(path, exists),
            }
        paths = item.data(0, PATHS_ROLE) or []
        if not paths or str(item.data(0, KIND_ROLE) or "") == "component":
            return None
        p = Path(str(paths[0]))
        return {
            "path": p,
            "custom_thumb": None,
            "badge": "Preview",
            "title": item.text(0),
            "subtitle": str(item.data(0, COMPONENT_ROLE) or ""),
            "note": item.text(3),
            "tags": [],
            "author": "",
            "license": "",
            "file_count": len(paths),
            "is_remote": False,
        }

    def _active_preview_item(self) -> Optional[QTreeWidgetItem]:
        curr = self.tree.currentItem()
        if curr is not None and self._preview_info_for_item(curr) is not None:
            return curr
        for it in self.tree.selectedItems():
            if self._preview_info_for_item(it) is not None:
                return it
        return curr

    def _sync_preview_pane(self) -> None:
        if not hasattr(self, "preview_pane") or not self.preview_pane_check.isChecked():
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
                file_count=info["file_count"],
                is_remote_only=info["is_remote"],
                can_customize=False,
            )

    def _action_open_selected_folder(self) -> None:
        info = self._preview_info_for_item(self._active_preview_item())
        if info is None:
            return
        folder = info["path"].parent
        if not open_folder_in_os(folder):
            self.banner.set_feedback(f"Folder not found: {folder}", "warn")

    def _ctx_tree(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        info = self._preview_info_for_item(item)
        menu = QMenu(self)
        act_ql = menu.addAction("Quick Preview\tSpace")
        act_ql.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        act_ql.setEnabled(info is not None and self._thumbnail_service is not None)
        act_send = menu.addAction("Send Selected to DCC")
        act_send.setIcon(get_icon("send", TEXT_SECONDARY, ICON_SM))
        act_send.setEnabled(self.send_btn.isEnabled())
        menu.addSeparator()
        act_folder = menu.addAction("Open Folder in Explorer")
        act_folder.setEnabled(info is not None)
        act_copy = menu.addAction("Copy File Path")
        act_copy.setEnabled(info is not None)
        chosen = menu.exec(self.tree.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == act_ql:
            self._action_quick_look()
        elif chosen == act_send:
            self.send_selected()
        elif chosen == act_folder and info is not None:
            open_folder_in_os(info["path"].parent)
        elif chosen == act_copy and info is not None:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(str(info["path"]))
                self.banner.set_feedback("✓ Copied file path", "ok")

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
        curr = self.tree.currentItem()
        if curr is None:
            return
        nxt = self.tree.itemBelow(curr) if delta > 0 else self.tree.itemAbove(curr)
        while nxt is not None:
            info = self._preview_info_for_item(nxt)
            if info is not None and not nxt.isHidden():
                self.tree.setCurrentItem(nxt)
                if self._quick_look_dlg is not None and self._quick_look_dlg.isVisible():
                    self._quick_look_dlg.show_target(
                        info["path"],
                        custom_thumb_path=info["custom_thumb"],
                        title=info["title"],
                        is_remote_only=info["is_remote"],
                        note=info["note"],
                    )
                return
            nxt = self.tree.itemBelow(nxt) if delta > 0 else self.tree.itemAbove(nxt)

    @staticmethod
    def _make_item(
        parent: Any, texts: list[str], *, kind: str, component: str, paths: list[Path], icon: str
    ) -> QTreeWidgetItem:
        item = QTreeWidgetItem(parent, texts)
        item.setData(0, PATHS_ROLE, [str(p) for p in paths])
        item.setData(0, COMPONENT_ROLE, component)
        item.setData(0, KIND_ROLE, kind)
        item.setIcon(0, get_icon(icon, TEXT_SECONDARY, ICON_SM))
        return item

    # ---- selection -------------------------------------------------------------------------------------------

    def selected_by_component(self) -> dict[str, list[Path]]:
        """Selected files grouped by component (deduplicated, existing files only, selection order kept)."""
        out: dict[str, list[Path]] = {}
        seen: set[str] = set()
        for item in self.tree.selectedItems():
            comp = str(item.data(0, COMPONENT_ROLE) or "")
            for p in item.data(0, PATHS_ROLE) or []:
                key = str(Path(p))
                if key in seen:
                    continue
                path = Path(p)
                if not path.is_file():
                    continue
                seen.add(key)
                out.setdefault(comp, []).append(path)
        return out

    def selected_paths(self) -> list[Path]:
        return [p for paths in self.selected_by_component().values() for p in paths]

    # ---- targets ---------------------------------------------------------------------------------------------

    def refresh_targets(self) -> None:
        cached = self.host.send_registry.resolve_targets(self.host._make_dcc_send_context())
        self.host._cached_dcc_targets = cached
        self._apply_targets(cached)

    def _active_target(self) -> Any:
        cached = getattr(self.host, "_cached_dcc_targets", None)
        return cached[0] if cached else None

    def _apply_targets(self, cached: Any) -> None:
        if not cached:
            return
        active, live_targets, offline_targets = cached
        if active is not None and not active.is_pinned and active.status.live:
            auto_lbl = f"Auto → {active.target.display_name} ●"
        elif active is not None and not active.is_pinned and active.status.can_send_offline:
            auto_lbl = f"Auto → {active.target.display_name} ({active.status.mode_badge})"
        else:
            auto_lbl = "Auto (No Live DCC)"
        entries: list[tuple[str, str]] = [(auto_lbl, "")]
        entries += [(f"{rt.target.display_name} ● ({rt.status.mode_badge})", rt.target.key) for rt in live_targets]
        entries += [(f"{rt.target.display_name} ({rt.status.mode_badge})", rt.target.key) for rt in offline_targets]
        popup_open = self.mode_combo.view().isVisible() or (
            self.target_combo is not None and self.target_combo.view().isVisible()
        )
        if self.target_combo is not None:
            current = [
                (self.target_combo.itemText(i), str(self.target_combo.itemData(i) or ""))
                for i in range(self.target_combo.count())
            ]
            if entries != current and not popup_open:
                pinned = self.host.hub.config.pinned_dcc_target.strip()
                self.target_combo.blockSignals(True)
                self.target_combo.clear()
                for lbl, key in entries:
                    self.target_combo.addItem(lbl, key)
                idx = self.target_combo.findData(pinned) if pinned else 0
                self.target_combo.setCurrentIndex(idx if idx >= 0 else 0)
                self.target_combo.blockSignals(False)

        key = active.target.key if active is not None else ""
        if key != self._last_target_key and not popup_open:
            self._last_target_key = key
            self.mode_combo.blockSignals(True)
            self.mode_combo.clear()
            if active is not None:
                for m in active.target.get_modes():
                    self.mode_combo.addItem(m.label, m.id)
                idx = self.mode_combo.findData(active.default_mode.id)
                self.mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
                self.mode_combo.setEnabled(True)
            else:
                self.mode_combo.addItem("— No active DCC —", "")
                self.mode_combo.setEnabled(False)
            self.mode_combo.blockSignals(False)

        if self.status_pill is not None:
            if active is not None and active.status.live:
                self.status_pill.setText(f"{active.target.display_name} Live ●")
                self.status_pill.setObjectName("StatusPillOnline")
            elif active is not None:
                self.status_pill.setText(f"{active.target.display_name} ({active.status.mode_badge})")
                self.status_pill.setObjectName("StatusPillLocal")
            else:
                self.status_pill.setText("No live DCC")
                self.status_pill.setObjectName("StatusPillOffline")
            repolish(self.status_pill)
        self._update_send_button()

    def _on_target_changed(self, _idx: int) -> None:
        if self.target_combo is None:
            return
        key = str(self.target_combo.currentData() or "")
        self.host._set_pinned_dcc_target(key, refresh_bridges=True)
        self._apply_targets(self.host._cached_dcc_targets)

    def _on_mode_changed(self, _idx: int) -> None:
        active = self._active_target()
        mode_id = str(self.mode_combo.currentData() or "")
        if active is not None and mode_id:
            chosen = next((m for m in active.target.get_modes() if m.id == mode_id), None)
            if chosen is not None and chosen.remember_as_default:
                self.host.hub.set_preferred_dcc_mode(active.target.key, chosen.id)
                active.default_mode = chosen
        self._update_send_button()

    def _selected_mode(self) -> Any:
        active = self._active_target()
        if active is None:
            return None
        mode_id = str(self.mode_combo.currentData() or "")
        return next((m for m in active.target.get_modes() if m.id == mode_id), active.default_mode)

    # ---- send ------------------------------------------------------------------------------------------------

    def _update_send_button(self) -> None:
        by_comp = self.selected_by_component()
        n_files = sum(len(v) for v in by_comp.values())
        n_comps = len(by_comp)
        if n_files:
            comp_txt = f" · {n_comps} components" if n_comps > 1 else ""
            self.selection_label.setText(f"{n_files} file{'s' if n_files != 1 else ''} selected{comp_txt}")
        else:
            self.selection_label.setText("Select an asset, version or file (Ctrl/Shift for several)")

        active = self._active_target()
        mode = self._selected_mode()
        can_send = bool(n_files and active is not None)
        self.send_btn.setEnabled(can_send)
        if active is None:
            self.send_btn.setText("Send (no DCC)")
            self.send_btn.setToolTip("Open a DCC with the Obol bridge running, or pin a DCC above")
        elif mode is not None and mode.is_update_action:
            self.send_btn.setText(f"Update in {active.target.display_name}")
            self.send_btn.setToolTip(f"Update matching media in {active.target.full_name} (Enter)")
        else:
            count = f" {n_files} Files" if n_files > 1 else ""
            self.send_btn.setText(f"Send{count} to {active.target.display_name}")
            self.send_btn.setToolTip(f"Send to {active.target.full_name} using '{mode.label if mode else ''}' (Enter)")
        self.send_btn.setIcon(get_icon("send", INFO_PALE if can_send else TEXT_SECONDARY, ICON_SM))
        desired = "AccentOutlineButton" if can_send else ""
        if self.send_btn.objectName() != desired:
            self.send_btn.setObjectName(desired)
            repolish(self.send_btn)

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if str(item.data(0, KIND_ROLE) or "") in ("file", "version"):
            self.tree.clearSelection()
            item.setSelected(True)
            self.send_selected()

    def send_selected(self) -> None:
        by_comp = self.selected_by_component()
        active = self._active_target()
        if not by_comp:
            self.banner.set_feedback("Select something to send first.", "warn")
            return
        if active is None:
            self.banner.set_feedback("No DCC to send to — open a DCC with the Obol bridge, or pin one above.", "warn")
            return
        mode = self._selected_mode()
        mode_id = mode.id if mode is not None else None
        target_key = active.target.key

        sent = 0
        messages: list[str] = []
        for comp, paths in by_comp.items():
            res = self.host._dispatch_send_to_dcc(target_key, paths, mode_id=mode_id, silent=True, component_path=comp)
            if res.details.get("cancelled"):
                self.banner.set_feedback("Send cancelled.", "info")
                return
            if not res.ok:
                level = "info" if res.offline_hint else "error"
                prefix = f"{sent} file(s) sent. " if sent else ""
                self.banner.set_feedback(f"{prefix}{comp}: {res.message}", level)
                return
            sent += len(paths)
            if res.message:
                messages.append(res.message)
        summary = messages[0] if len(messages) == 1 else f"Sent {sent} files to {active.target.display_name}"
        self.banner.set_feedback(f"✓ {summary}", "ok")

    # ---- misc ------------------------------------------------------------------------------------------------

    def _focus_search(self) -> None:
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 (Qt override)
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and self.isVisible():
            if self._needs_reload():
                self.reload()
            else:
                self._rebuild_tree_if_current_changed()

    def _rebuild_tree_if_current_changed(self) -> None:
        top = self.tree.topLevelItem(0)
        current = self._current_component()
        shown_current = ""
        if top is not None and str(top.text(0)).endswith("(current)"):
            shown_current = str(top.data(0, COMPONENT_ROLE) or "")
        if shown_current != current:
            self._rebuild_tree()

    def hideEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        if self.preview_card is not None:
            self.preview_card.stop_playback()
        super().hideEvent(event)  # type: ignore[arg-type]

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self.shutdown_preview()
        super().closeEvent(event)  # type: ignore[arg-type]


class DCCSendBrowserDialog(QDialog):
    """Non-modal, project-wide browser of sendable media with a one-click Send to the target DCC."""

    def __init__(self, host: Any) -> None:
        super().__init__(host)
        self.host = host
        self.setWindowTitle("Obol — Send to DCC")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setModal(False)
        self.resize(860, 540)
        self.setMinimumSize(540, 400)
        apply_studio_dark_theme(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.browser_widget = DCCSendBrowserWidget(
            host,
            parent=self,
            show_target_row=True,
            show_close_button=True,
            close_callback=self.close,
            margins=(10, 10, 10, 10),
        )
        layout.addWidget(self.browser_widget, 1)

        remember_dialog_fields(
            self,
            "dcc_send_browser",
            {
                "scope": self.browser_widget.scope_combo,
                "latest_only": self.browser_widget.latest_only_check,
                "preview_pane": self.browser_widget.preview_pane_check,
            },
            save_on_close=True,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.browser_widget, name)

    def open_and_focus(self) -> None:
        """Shows/raises the window, rescanning first if the project changed or data is stale."""
        self.browser_widget.prepare_for_show()
        self.show()
        self.raise_()
        self.activateWindow()
        self.browser_widget._focus_search()

    def mark_dirty(self) -> None:
        self.browser_widget.mark_dirty()

    def on_targets_changed(self, cached: Any) -> None:
        if self.isVisible():
            self.browser_widget.on_targets_changed(cached)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 (Qt override)
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and self.isVisible():
            if self.browser_widget._needs_reload():
                self.browser_widget.reload()
            else:
                self.browser_widget._rebuild_tree_if_current_changed()

    def hideEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        if self.browser_widget.preview_card is not None:
            self.browser_widget.preview_card.stop_playback()
        super().hideEvent(event)  # type: ignore[arg-type]

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self.browser_widget.shutdown_preview()
        super().closeEvent(event)  # type: ignore[arg-type]
