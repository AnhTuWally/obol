"""Main 3-Pane PySide6 Desktop GUI for Obol."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

from PySide6.QtCore import QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QIcon, QKeySequence, QPixmap, QResizeEvent, QShortcut
from shiboken6 import isValid as qt_is_valid
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QToolButton,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from obol.core.hub import ObolHub
from obol.core.models import ComponentSnapshot, VaultStatus
from obol.core.preview import resolve_custom_thumbnail
from obol.core.search import CratePullResult, SearchHit, SearchHitKind
from obol.core.storage import (
    Reconciler,
    discover_project_components,
    load_component_snapshot,
    read_component_history,
    order_tree_paths,
)
from obol.core.sync import SyncEngine
from obol.core.workspace import ObolWorkspace
from obol.gui.component_tree import (
    COLOR_ROLE,
    ICON_ROLE,
    KIND_ROLE,
    PATH_ROLE,
    ComponentAppearanceDialog,
    ComponentColorDelegate,
    ComponentTreeWidget,
)
from obol.gui.components import (
    ShortcutsDialog,
    attach_search_icon,
    open_folder_in_os,
    repolish,
    install_no_wheel_guard,
    run_with_busy_state,
)
from obol.gui.dialogs import (
    CreditsReportDialog,
    NewProjectWizardDialog,
    ProjectAndVaultManagerDialog,
    SoftwareSettingsDialog,
    TemplateManagerDialog,
)
from obol.gui.drop_widgets import DropTreeWidget, install_tab_hover_switch
from obol.gui.icons import get_icon, resolve_component_icon
from obol.gui.command_palette import CommandPaletteDialog
from obol.gui.integrations_dialog import IntegrationsManagerDialog
from obol.gui.project_overview import ProjectOverviewWidget
from obol.gui.metadata_widgets import CustomMetadataEditor
from obol.gui.preview_widgets import InspectorPreviewCard
from obol.gui.software_icons import get_software_icon
from obol.gui.status_poller import BackgroundPoller
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.thumbnail_service import ThumbnailService
from obol.gui.tokens import (
    ACCENT_LIGHT,
    DANGER_TEXT,
    ICON_BTN_SIZE,
    ICON_SM,
    INFO,
    TEXT_BRIGHT,
    TEXT_DISABLED,
    TEXT_FAINT,
    TEXT_MUTED,
    TEXT_SECONDARY,
    TEXT_SUBTLE,
    TEXT_WHITE,
    WARNING_PALE,
    WARNING_TEXT,
)
from obol.plugins.filmcraft_bridge import FilmCraftBridgeClient
from obol.plugins.filmcraft_installer import FilmCraftInstaller
from obol.plugins.integrations import DCCIntegrationManager
from obol.plugins.media_registry import DCCMediaRegistry
from obol.plugins.reaper_bridge import ReaperBridgeClient
from obol.plugins.reaper_installer import ReaperInstaller
from obol.plugins.resolve_bridge import ResolveBridgeClient
from obol.plugins.resolve_installer import ResolveInstaller
from obol.plugins.send_registry import DCCSendRegistry, ResolvedDCCTarget


from obol.gui.formatting import _format_size, _format_timestamp  # noqa: F401 (re-exported)
from obol.gui.window_context_menus import ContextMenusMixin
from obol.gui.window_dcc import DccMixin
from obol.gui.window_inspector import InspectorMixin
from obol.gui.window_triad_actions import TriadActionsMixin

_repolish = repolish
_open_folder_in_os = open_folder_in_os



class ObolMainWindow(InspectorMixin, TriadActionsMixin, DccMixin, ContextMenusMixin, QMainWindow):
    """3-Pane Desktop GUI: (1) Component Hierarchy Tree, (2) Tabbed Triad Workspace, (3) Context-Aware Inspector."""

    def __init__(
        self,
        hub: Optional[ObolHub] = None,
        initial_project: str = "",
        initial_component: str = "",
    ) -> None:
        super().__init__()
        self.hub = hub or ObolHub()
        self.workspace = ObolWorkspace(self.hub)
        self.sync = SyncEngine(self.hub)
        self.reaper_bridge = ReaperBridgeClient(self.hub)
        self.reaper_installer = ReaperInstaller(self.hub)
        allow_studio = QApplication.platformName() != "offscreen"
        self.resolve_bridge = ResolveBridgeClient(
            self.hub,
            allow_studio_api=allow_studio,
        )
        self.resolve_installer = ResolveInstaller(self.hub)
        self.filmcraft_bridge = FilmCraftBridgeClient(self.hub)
        self.filmcraft_installer = FilmCraftInstaller(self.hub)
        self.integration_manager = DCCIntegrationManager(self.hub, allow_resolve_studio_api=allow_studio)
        self.send_registry = DCCSendRegistry(
            self.hub,
            reaper_bridge=self.reaper_bridge,
            resolve_bridge=self.resolve_bridge,
            filmcraft_bridge=self.filmcraft_bridge,
            allow_resolve_studio_api=allow_studio,
        )
        self.media_registry = DCCMediaRegistry(
            self.hub,
            reaper_bridge=self.reaper_bridge,
            resolve_bridge=self.resolve_bridge,
            filmcraft_bridge=self.filmcraft_bridge,
            allow_resolve_studio_api=allow_studio,
        )
        self.thumbnail_service = ThumbnailService(self.hub, parent=self)
        self.thumbnail_service.previewReady.connect(self._on_inline_thumbnail_ready)
        self._inline_thumb_targets: dict[str, list[tuple[QTreeWidget, QTreeWidgetItem, int]]] = {}
        self._quick_look_dlg: Optional[Any] = None
        self._command_palette_dlg: Optional[Any] = None
        self._palette_action_callbacks: dict[str, Callable[[], Any]] = {}

        self.active_project_name: str = initial_project or self.hub.config.last_active_project
        self.active_project_root: Optional[Path] = None
        self.active_component_path: str = initial_component
        self.active_snapshot: Optional[ComponentSnapshot] = None
        self.selected_repo_asset_path: str = ""
        self.selected_deliverable_path: str = ""
        self._selected_group_prefix: str = ""
        self._selected_repo_category: str = ""
        self._selected_deliv_category: str = ""
        self._last_triad_tab_idx: int = 0
        self._last_dcc_target_key: str = ""
        self._cached_dcc_targets: Optional[
            tuple[Optional[ResolvedDCCTarget], list[ResolvedDCCTarget], list[ResolvedDCCTarget]]
        ] = None
        self._meta_loading: bool = False
        self._meta_dirty: bool = False
        self._insp_target_ctx: Optional[tuple[Any, ...]] = None
        self._copied_metadata: Optional[dict[str, Any]] = None

        self._mono_font = QFont("Consolas")
        self._mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self._mono_font.setPointSize(max(9, self.font().pointSize() - 1))

        self._meta_autosave_timer = QTimer(self)
        self._meta_autosave_timer.setSingleShot(True)
        self._meta_autosave_timer.setInterval(500)
        self._meta_autosave_timer.timeout.connect(self._on_autosave_timer_fired)

        self.setWindowTitle("Obol")
        self.resize(960, 640)
        self.setMinimumSize(540, 440)
        apply_studio_dark_theme(self)

        self._user_components_override: Optional[bool] = None
        self._user_inspector_override: Optional[bool] = None
        self._responsive_mode: str = ""
        self._dcc_bar_two_row: Optional[bool] = None

        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ---------------- Streamlined Top Header Bar ----------------
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(8, 4, 8, 4)
        top_layout.setSpacing(5)

        logo_path = Path(__file__).parent / "assets" / "obol_icon.png"
        if logo_path.is_file():
            logo_lbl = QLabel()
            pix = QPixmap(str(logo_path)).scaled(
                18, 18, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            logo_lbl.setPixmap(pix)
            top_layout.addWidget(logo_lbl)

        self.brand_label = QLabel("OBOL")
        self.brand_label.setObjectName("BrandWordmark")
        top_layout.addWidget(self.brand_label)

        self.brand_divider = QFrame()
        self.brand_divider.setObjectName("VerticalDivider")
        self.brand_divider.setFixedHeight(16)
        top_layout.addWidget(self.brand_divider)

        self.project_combo = QComboBox()
        self.project_combo.setMinimumWidth(150)
        self.project_combo.setEditable(True)
        self.project_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.project_combo.lineEdit().setPlaceholderText("Search projects…")
        completer = self.project_combo.completer()
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.project_combo.setCompleter(completer)
        self.project_combo.textActivated.connect(self._on_project_combo_changed)
        install_no_wheel_guard(self.project_combo)
        self.project_combo.lineEdit().editingFinished.connect(self._restore_project_text)
        top_layout.addWidget(self.project_combo)

        new_proj_top_btn = QToolButton()
        new_proj_top_btn.setText("New Project")
        new_proj_top_btn.setObjectName("SubtleToolButton")
        new_proj_top_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        new_proj_top_btn.setIcon(get_icon("plus", TEXT_SECONDARY))
        new_proj_top_btn.setIconSize(QSize(14, 14))
        new_proj_top_btn.setToolTip("Create a new Obol project (Ctrl+N) — use the arrow to open an existing project folder")
        new_proj_top_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        new_proj_top_btn.clicked.connect(self.open_new_project_wizard)
        new_proj_menu = QMenu(new_proj_top_btn)
        new_proj_menu.addAction("New Project…", self.open_new_project_wizard)
        new_proj_menu.addAction("Open Existing Project Folder…", self._register_existing_project_shortcut)
        new_proj_top_btn.setMenu(new_proj_menu)
        self.new_proj_top_btn = new_proj_top_btn
        top_layout.addWidget(new_proj_top_btn)

        self.projects_mgr_btn = QPushButton("Projects")
        self.projects_mgr_btn.setObjectName("SubtleToolButton")
        self.projects_mgr_btn.setIcon(get_icon("layers", TEXT_SECONDARY, ICON_SM))
        self.projects_mgr_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.projects_mgr_btn.setToolTip("Manage, archive, un-archive, or delete projects (Ctrl+Shift+P)")
        self.projects_mgr_btn.clicked.connect(lambda: self.open_projects_and_vault_dialog(expand_storage=False))
        top_layout.addWidget(self.projects_mgr_btn)

        top_layout.addStretch(1)

        self.fast_drop_btn = QPushButton()
        self.fast_drop_btn.setIconSize(QSize(14, 14))
        self.fast_drop_btn.setToolTip(
            "When OFF: dropping files opens naming & metadata dialogs.\n"
            "When ON: dropped files ingest or publish immediately with auto-routed defaults."
        )
        self.fast_drop_btn.clicked.connect(self._toggle_fast_drop)
        self._update_fast_drop_button()
        top_layout.addWidget(self.fast_drop_btn)

        self.overview_btn = QPushButton("Overview")
        self.overview_btn.setObjectName("GhostButton")
        self.overview_btn.setIcon(get_icon("activity", TEXT_MUTED, ICON_SM))
        self.overview_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.overview_btn.setToolTip("Project Overview: Health, Activity & Storage (Ctrl+0)")
        self.overview_btn.clicked.connect(lambda: self.open_project_overview())
        top_layout.addWidget(self.overview_btn)

        self.palette_btn = QPushButton("Search")
        self.palette_btn.setObjectName("GhostButton")
        self.palette_btn.setIcon(get_icon("search", TEXT_MUTED, ICON_SM))
        self.palette_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.palette_btn.setToolTip("Command Palette & Cross-Project Search (Ctrl+K)")
        self.palette_btn.clicked.connect(self.open_command_palette)
        top_layout.addWidget(self.palette_btn)

        self.cred_btn = QPushButton("Credits")
        self.cred_btn.setObjectName("GhostButton")
        self.cred_btn.setIcon(get_icon("file_text", TEXT_MUTED, ICON_SM))
        self.cred_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.cred_btn.setToolTip("Open Project Attribution & License Audit")
        self.cred_btn.clicked.connect(self.open_credits_dialog)
        top_layout.addWidget(self.cred_btn)

        self.refresh_btn = QPushButton("")
        self.refresh_btn.setObjectName("GhostButton")
        self.refresh_btn.setIcon(get_icon("refresh", TEXT_MUTED, ICON_SM))
        self.refresh_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.refresh_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.refresh_btn.setToolTip("Scan disk for external file changes and reload view (F5)")
        self.refresh_btn.clicked.connect(self._action_refresh_and_reconcile)
        top_layout.addWidget(self.refresh_btn)

        self.toggle_components_btn = QPushButton("")
        self.toggle_components_btn.setObjectName("SubtleToolButton")
        self.toggle_components_btn.setCheckable(True)
        self.toggle_components_btn.setChecked(True)
        self.toggle_components_btn.setIcon(get_icon("layers", TEXT_SECONDARY, ICON_SM))
        self.toggle_components_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.toggle_components_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.toggle_components_btn.setToolTip("Show / hide Components pane (Ctrl+1)")
        self.toggle_components_btn.clicked.connect(self._on_toggle_components_clicked)
        top_layout.addWidget(self.toggle_components_btn)

        self.toggle_inspector_btn = QPushButton("")
        self.toggle_inspector_btn.setObjectName("SubtleToolButton")
        self.toggle_inspector_btn.setCheckable(True)
        self.toggle_inspector_btn.setChecked(True)
        self.toggle_inspector_btn.setIcon(get_icon("eye", TEXT_SECONDARY, ICON_SM))
        self.toggle_inspector_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.toggle_inspector_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.toggle_inspector_btn.setToolTip("Show / hide Inspector pane (Ctrl+2)")
        self.toggle_inspector_btn.clicked.connect(self._on_toggle_inspector_clicked)
        top_layout.addWidget(self.toggle_inspector_btn)

        settings_btn = QPushButton("Settings")
        settings_btn.setObjectName("GhostButton")
        settings_btn.setIcon(get_icon("settings", TEXT_MUTED, ICON_SM))
        settings_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        settings_btn.setToolTip("Configure Auto-Save, Templates, Software Profiles, Vault & DCC Integrations")
        self.settings_btn = settings_btn
        settings_menu = QMenu(settings_btn)

        self.auto_save_meta_action = settings_menu.addAction("Auto-Save Inspector Metadata")
        self.auto_save_meta_action.setCheckable(True)
        self.auto_save_meta_action.setChecked(self.hub.config.auto_save_metadata)
        self.auto_save_meta_action.toggled.connect(self._toggle_auto_save_metadata)
        settings_menu.addSeparator()

        act_tpl = settings_menu.addAction("3-Tier Templates…")
        act_tpl.triggered.connect(lambda: self.open_template_manager_dialog(initial_tab=0))
        act_seeds = settings_menu.addAction("Software Seed Templates…")
        act_seeds.triggered.connect(lambda: self.open_template_manager_dialog(initial_tab=2))
        act_sw = settings_menu.addAction("Software Profiles…")
        act_sw.triggered.connect(self.open_software_settings_dialog)
        act_dcc = settings_menu.addAction("DCC Integrations…")
        act_dcc.triggered.connect(lambda: self.open_integrations_manager_dialog(""))
        act_root = settings_menu.addAction("Change Client Workspace Root…")
        act_root.triggered.connect(self._prompt_change_client_root)
        settings_menu.addSeparator()
        act_shortcuts = settings_menu.addAction("Keyboard Shortcuts…")
        act_shortcuts.setIcon(get_icon("keyboard", TEXT_SECONDARY, ICON_SM))
        act_shortcuts.triggered.connect(self.open_shortcuts_dialog)
        act_hub = settings_menu.addAction("Open Global Hub Folder (~/.obol)")
        act_hub.triggered.connect(lambda: open_folder_in_os(self.hub.hub_dir))
        settings_btn.setMenu(settings_menu)
        top_layout.addWidget(settings_btn)

        root_layout.addWidget(top_bar)

        # ---------------- Archived Project Notice Banner ----------------
        self.archived_banner = QFrame()
        self.archived_banner.setObjectName("ArchivedBanner")
        ab_layout = QHBoxLayout(self.archived_banner)
        ab_layout.setContentsMargins(14, 6, 14, 6)
        ab_layout.setSpacing(10)
        self.archived_banner_label = QLabel("This project is archived (hidden from the active project switcher).")
        self.archived_banner_label.setObjectName("ArchivedBannerText")
        self.unarchive_active_btn = QPushButton("Un-archive Project")
        self.unarchive_active_btn.setObjectName("SubtleToolButton")
        self.unarchive_active_btn.setIcon(get_icon("archive_restore", WARNING_PALE, ICON_SM))
        self.unarchive_active_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.unarchive_active_btn.clicked.connect(self._unarchive_active_project)
        ab_layout.addWidget(self.archived_banner_label, 1)
        ab_layout.addWidget(self.unarchive_active_btn)
        self.archived_banner.hide()
        root_layout.addWidget(self.archived_banner)

        # ---------------- Central Stack: Welcome Empty State vs 3-Pane Workspace ----------------
        self.central_stack = QStackedWidget()
        self.central_stack.addWidget(self._build_welcome_page())

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setContentsMargins(6, 4, 6, 4)
        self.main_splitter.setHandleWidth(4)

        # Pane 1: Arbitrary-Depth Component Hierarchy Tree + Filter
        pane1 = QFrame()
        pane1.setObjectName("PanelCard")
        self._pane1 = pane1
        p1_layout = QVBoxLayout(pane1)
        p1_layout.setContentsMargins(6, 6, 6, 6)
        p1_layout.setSpacing(5)
        p1_header = QHBoxLayout()
        p1_title = QLabel("Components")
        p1_title.setObjectName("SectionHeader")
        add_comp_btn = QPushButton()
        add_comp_btn.setObjectName("GhostButton")
        add_comp_btn.setIcon(get_icon("plus", TEXT_SECONDARY, ICON_SM))
        add_comp_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        add_comp_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        add_comp_btn.setToolTip("Add a new Triad Component (Ctrl+Shift+N)")
        add_comp_btn.clicked.connect(lambda: self._prompt_add_component())
        p1_header.addWidget(p1_title)
        p1_header.addStretch()
        p1_header.addWidget(add_comp_btn)
        p1_layout.addLayout(p1_header)

        self.project_overview_nav_btn = QPushButton("Project Overview")
        self.project_overview_nav_btn.setObjectName("SubtleToolButton")
        self.project_overview_nav_btn.setCheckable(True)
        self.project_overview_nav_btn.setIcon(get_icon("activity", TEXT_SECONDARY, ICON_SM))
        self.project_overview_nav_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.project_overview_nav_btn.setToolTip("View Project Health, Activity Timeline & Storage Analyzer (Ctrl+0)")
        self.project_overview_nav_btn.clicked.connect(lambda: self.open_project_overview())
        p1_layout.addWidget(self.project_overview_nav_btn)

        self.comp_filter_edit = QLineEdit()
        self.comp_filter_edit.setObjectName("FilterInput")
        self.comp_filter_edit.setPlaceholderText("Filter components…")
        self.comp_filter_edit.setClearButtonEnabled(True)
        attach_search_icon(self.comp_filter_edit)
        self.comp_filter_edit.textChanged.connect(self._filter_component_tree)
        p1_layout.addWidget(self.comp_filter_edit)

        self.component_tree = ComponentTreeWidget()
        self.component_tree.setItemDelegate(ComponentColorDelegate(self.component_tree))
        self.component_tree.setIconSize(QSize(16, 16))
        self.component_tree.setIndentation(14)
        self.component_tree.setHeaderLabels(["Component", "App"])
        self.component_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.component_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.component_tree.set_empty_placeholder("No components yet", "Click '+' above to create a Triad component")
        self.component_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.component_tree.customContextMenuRequested.connect(self._ctx_component_tree)
        self.component_tree.currentItemChanged.connect(self._on_component_tree_selected)
        self.component_tree.itemClicked.connect(self._on_component_tree_item_clicked)
        self.component_tree.itemExpanded.connect(self._on_component_group_toggled)
        self.component_tree.dropRejected.connect(self._on_component_tree_drop_rejected)
        self.component_tree.itemCollapsed.connect(self._on_component_group_toggled)
        self.component_tree.orderChanged.connect(self._on_component_order_changed)
        p1_layout.addWidget(self.component_tree, 1)

        self.main_splitter.addWidget(pane1)

        # Pane 2: Center Triad Workspace vs Group Overview Stack
        pane2 = QFrame()
        pane2.setObjectName("WorkspaceCard")
        p2_outer = QVBoxLayout(pane2)
        p2_outer.setContentsMargins(6, 4, 6, 6)
        p2_outer.setSpacing(4)

        self.workspace_stack = QStackedWidget()
        triad_page = QWidget()
        p2_layout = QVBoxLayout(triad_page)
        p2_layout.setContentsMargins(0, 0, 0, 0)
        p2_layout.setSpacing(4)

        # Component Context Header (Breadcrumb + Bound Software + Overflow Menu)
        comp_hdr = QFrame()
        comp_hdr.setObjectName("ComponentHeader")
        comp_hdr_layout = QHBoxLayout(comp_hdr)
        comp_hdr_layout.setContentsMargins(2, 0, 2, 3)
        comp_hdr_layout.setSpacing(6)

        self.comp_breadcrumb_btn = QPushButton("Select a component")
        self.comp_breadcrumb_btn.setObjectName("BreadcrumbButton")
        self.comp_breadcrumb_btn.setIcon(get_icon("folder", TEXT_MUTED, ICON_SM))
        self.comp_breadcrumb_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.comp_breadcrumb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.comp_breadcrumb_btn.setToolTip("Open component folder in OS Explorer")
        self.comp_breadcrumb_btn.clicked.connect(self._open_active_component_folder)
        comp_hdr_layout.addWidget(self.comp_breadcrumb_btn, 1)

        sw_lbl = QLabel("App:")
        sw_lbl.setObjectName("MutedText")
        comp_hdr_layout.addWidget(sw_lbl)

        self.insp_software_combo = QComboBox()
        self.insp_software_combo.setMinimumWidth(115)
        self.insp_software_combo.setToolTip("Software bound to this component")
        self.insp_software_combo.currentIndexChanged.connect(self._on_component_software_changed)
        install_no_wheel_guard(self.insp_software_combo)
        comp_hdr_layout.addWidget(self.insp_software_combo)

        self.sw_exe_hint_label = QLabel("")
        self.sw_exe_hint_label.setObjectName("MutedText")
        comp_hdr_layout.addWidget(self.sw_exe_hint_label)

        self.comp_more_btn = QPushButton()
        self.comp_more_btn.setObjectName("GhostButton")
        self.comp_more_btn.setIcon(get_icon("more_horiz", TEXT_MUTED, 15))
        self.comp_more_btn.setIconSize(QSize(15, 15))
        self.comp_more_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.comp_more_btn.setToolTip("Component actions")
        comp_menu = QMenu(self.comp_more_btn)
        act_c_open = comp_menu.addAction("Open Component Folder in Explorer")
        act_c_open.triggered.connect(self._open_active_component_folder)
        act_c_copy = comp_menu.addAction("Copy Component Folder Path")
        act_c_copy.triggered.connect(self._copy_active_component_path)
        act_c_app = comp_menu.addAction("Customize Icon && Color…")
        act_c_app.triggered.connect(lambda: self._customize_component_appearance(self.active_component_path) if self.active_component_path else None)
        act_c_cap = comp_menu.addAction("Capture as Component Template…")
        act_c_cap.triggered.connect(lambda: self._capture_component_as_template(self.active_component_path) if self.active_component_path else None)
        comp_menu.addSeparator()
        act_c_del = comp_menu.addAction("Delete Component…")
        act_c_del.triggered.connect(self._action_delete_component)
        self.comp_more_btn.setMenu(comp_menu)
        comp_hdr_layout.addWidget(self.comp_more_btn)

        p2_layout.addWidget(comp_hdr)

        self.triad_tabs = QTabWidget()
        install_tab_hover_switch(self.triad_tabs)
        self.inline_thumbs_btn = QToolButton()
        self.inline_thumbs_btn.setObjectName("SubtleToolButton")
        self.inline_thumbs_btn.setText("Thumbs")
        self.inline_thumbs_btn.setIcon(get_icon("image", TEXT_SECONDARY, ICON_SM))
        self.inline_thumbs_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.inline_thumbs_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.inline_thumbs_btn.setCheckable(True)
        self.inline_thumbs_btn.setChecked(bool(self.hub.config.show_inline_thumbnails))
        self.inline_thumbs_btn.setMaximumHeight(24)
        self.inline_thumbs_btn.setToolTip("Show inline file thumbnails in Working, Repo Assets, and Published lists")
        self.inline_thumbs_btn.toggled.connect(self._toggle_inline_thumbnails)
        self.triad_tabs.setCornerWidget(self.inline_thumbs_btn, Qt.Corner.TopRightCorner)

        # Tab 0: Working
        working_tab = QWidget()
        w_layout = QVBoxLayout(working_tab)
        w_layout.setContentsMargins(0, 4, 0, 0)
        w_layout.setSpacing(4)
        w_top = QHBoxLayout()
        w_top.setSpacing(6)
        self.working_filter_edit = QLineEdit()
        self.working_filter_edit.setObjectName("FilterInput")
        self.working_filter_edit.setPlaceholderText("Filter working versions…")
        self.working_filter_edit.setClearButtonEnabled(True)
        self.working_filter_edit.setMaximumWidth(230)
        attach_search_icon(self.working_filter_edit)
        self.working_filter_edit.textChanged.connect(self._filter_working_list)
        w_top.addWidget(self.working_filter_edit)
        w_top.addStretch()
        ing_work_btn = QPushButton("Ingest File…")
        ing_work_btn.setObjectName("SubtleToolButton")
        ing_work_btn.setIcon(get_icon("ingest", TEXT_SECONDARY, ICON_SM))
        ing_work_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        ing_work_btn.setToolTip("Ingest an external file or folder bundle as the next working version (Ctrl+I)")
        ing_work_btn.clicked.connect(self._action_ingest_working_file)
        w_top.addWidget(ing_work_btn)
        self.working_vup_btn = QPushButton("Version Up")
        self.working_vup_btn.setObjectName("PrimaryButton")
        self.working_vup_btn.setIcon(get_icon("version_up", TEXT_WHITE, ICON_SM))
        self.working_vup_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.working_vup_btn.setToolTip("Create next working/vNNN/ immediately (Ctrl+U)")
        self.working_vup_btn.clicked.connect(lambda: self._action_version_up_working())
        w_top.addWidget(self.working_vup_btn)
        w_layout.addLayout(w_top)

        # DaVinci Resolve Live Project Banner (visible only on resolve components)
        self.resolve_project_banner = QFrame()
        self.resolve_project_banner.setObjectName("PanelCard")
        self.resolve_project_banner.setVisible(False)
        rb_layout = QHBoxLayout(self.resolve_project_banner)
        rb_layout.setContentsMargins(10, 8, 10, 8)
        rb_layout.setSpacing(8)
        rb_info = QVBoxLayout()
        rb_info.setSpacing(2)
        self.resolve_banner_title = QLabel("<b>Resolve Project:</b> Not linked")
        self.resolve_banner_sub = QLabel("Click Open in Resolve: Obol links, launches and opens the project for you.")
        self.resolve_banner_sub.setObjectName("MutedText")
        self.resolve_banner_saved_label = QLabel("")
        self.resolve_banner_saved_label.setObjectName("MutedText")
        rb_info.addWidget(self.resolve_banner_title)
        rb_info.addWidget(self.resolve_banner_sub)
        rb_info.addWidget(self.resolve_banner_saved_label)
        rb_layout.addLayout(rb_info, 1)

        self.resolve_banner_status_pill = QLabel("Not Linked")
        self.resolve_banner_status_pill.setObjectName("StatusPillLocal")
        rb_layout.addWidget(self.resolve_banner_status_pill)

        self.resolve_open_btn = QPushButton("Open in Resolve")
        self.resolve_open_btn.setObjectName("PrimaryButton")
        self.resolve_open_btn.clicked.connect(self._action_open_resolve_project)
        rb_layout.addWidget(self.resolve_open_btn)

        self.resolve_cancel_wait_btn = QPushButton("Cancel")
        self.resolve_cancel_wait_btn.setToolTip("Stop waiting for Resolve and drop the queued open request")
        self.resolve_cancel_wait_btn.clicked.connect(lambda: self._cancel_resolve_wait())
        self.resolve_cancel_wait_btn.setVisible(False)
        rb_layout.addWidget(self.resolve_cancel_wait_btn)

        self.resolve_save_btn = QPushButton("Save Version")
        self.resolve_save_btn.setToolTip("Export the Resolve project as .drp into the next working/vNNN/ (Ctrl+U)")
        self.resolve_save_btn.clicked.connect(lambda: self._action_resolve_save_version())
        rb_layout.addWidget(self.resolve_save_btn)

        # ⋯ menu: Change link / Unlink / Restore / integration settings
        self.resolve_link_btn = QToolButton()
        self.resolve_link_btn.setText("⋯")
        self.resolve_link_btn.setObjectName("SubtleToolButton")
        self.resolve_link_btn.setToolTip("More Resolve actions (change link, unlink, restore…)")
        self.resolve_link_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.resolve_banner_menu = QMenu(self.resolve_link_btn)
        self.resolve_banner_menu.aboutToShow.connect(self._populate_resolve_banner_menu)
        self.resolve_link_btn.setMenu(self.resolve_banner_menu)
        rb_layout.addWidget(self.resolve_link_btn)
        w_layout.addWidget(self.resolve_project_banner)

        self.working_list = DropTreeWidget()
        self.working_list.setRootIsDecorated(False)
        self.working_list.setAlternatingRowColors(True)
        self.working_list.setHeaderLabels(["Version", "Primary File", "Created", "Note"])
        self.working_list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.working_list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.working_list.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.working_list.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.working_list.setColumnWidth(1, 190)
        self.working_list.set_empty_placeholder(
            "No working versions yet",
            "Click 'Version Up' or drop project files/folders here",
        )
        self.working_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.working_list.customContextMenuRequested.connect(self._ctx_working_list)
        self.working_list.currentItemChanged.connect(self._on_working_version_selected)
        self.working_list.itemDoubleClicked.connect(self._on_working_item_double_clicked)
        self.working_list.filesDropped.connect(self._handle_working_drop)
        self.working_list.enable_file_drag_out(self._drag_path_for_working_item)
        w_layout.addWidget(self.working_list, 1)
        self.triad_tabs.addTab(working_tab, "Working (0)")

        # Tab 1: Repo Assets (Master–Detail)
        repo_tab = QWidget()
        r_layout = QVBoxLayout(repo_tab)
        r_layout.setContentsMargins(0, 4, 0, 0)
        r_layout.setSpacing(4)
        self.r_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.r_splitter.setHandleWidth(4)

        r_left = QWidget()
        rl_layout = QVBoxLayout(r_left)
        rl_layout.setContentsMargins(0, 0, 2, 0)
        rl_layout.setSpacing(4)
        rl_top = QHBoxLayout()
        rl_top.setSpacing(4)
        self.repo_filter_edit = QLineEdit()
        self.repo_filter_edit.setObjectName("FilterInput")
        self.repo_filter_edit.setPlaceholderText("Filter assets…")
        self.repo_filter_edit.setClearButtonEnabled(True)
        attach_search_icon(self.repo_filter_edit)
        self.repo_filter_edit.textChanged.connect(self._filter_repo_asset_tree)
        rl_top.addWidget(self.repo_filter_edit, 1)

        new_asset_btn = QPushButton("New Asset")
        new_asset_btn.setObjectName("SubtleToolButton")
        new_asset_btn.setIcon(get_icon("plus", TEXT_SECONDARY, ICON_SM))
        new_asset_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        new_asset_btn.setToolTip("Create an empty named Repo Asset slot before dropping files into it")
        new_asset_btn.clicked.connect(self._action_new_repo_asset)
        self.repo_crate_btn = QPushButton("Crate…")
        self.repo_crate_btn.setObjectName("SubtleToolButton")
        self.repo_crate_btn.setIcon(get_icon("cube", TEXT_SECONDARY, ICON_SM))
        self.repo_crate_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.repo_crate_btn.setToolTip(
            "Pull an asset from another project into repo/ with provenance preserved (Ctrl+Shift+K)"
        )
        self.repo_crate_btn.clicked.connect(self.open_asset_crate)
        ing_new_btn = QPushButton("Ingest…")
        ing_new_btn.setObjectName("PrimaryButton")
        ing_new_btn.setIcon(get_icon("ingest", TEXT_WHITE, ICON_SM))
        ing_new_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        ing_new_btn.setToolTip("Ingest file(s) into repo/ with provenance & credits (Ctrl+I)")
        ing_new_btn.clicked.connect(self._action_ingest_repo_file)
        rl_top.addWidget(new_asset_btn)
        rl_top.addWidget(self.repo_crate_btn)
        rl_top.addWidget(ing_new_btn)
        rl_layout.addLayout(rl_top)

        self.repo_asset_tree = DropTreeWidget()
        self.repo_asset_tree.setIndentation(14)
        self.repo_asset_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.repo_asset_tree.setHeaderLabels(["Asset", "Ver", "Used"])
        self.repo_asset_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.repo_asset_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.repo_asset_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.repo_asset_tree.set_empty_placeholder(
            "No repo assets yet",
            "Drop audio, MIDI, textures, or reference files here",
        )
        self.repo_asset_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.repo_asset_tree.customContextMenuRequested.connect(self._ctx_repo_asset_tree)
        self.repo_asset_tree.itemDoubleClicked.connect(self._on_repo_asset_double_clicked)
        self.repo_asset_tree.currentItemChanged.connect(self._on_repo_asset_selected)
        self.repo_asset_tree.itemSelectionChanged.connect(self._update_copy_paste_buttons)
        self.repo_asset_tree.filesDropped.connect(self._handle_repo_tree_drop)
        rl_layout.addWidget(self.repo_asset_tree, 1)

        r_right = QWidget()
        rr_layout = QVBoxLayout(r_right)
        rr_layout.setContentsMargins(2, 0, 0, 0)
        rr_layout.setSpacing(4)
        rr_top = QHBoxLayout()
        self.repo_ver_header = QLabel("Versions in repo/")
        self.repo_ver_header.setObjectName("SectionHeader")
        self.repo_ver_header.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        ing_ver_btn = QPushButton("+ New Version…")
        ing_ver_btn.setObjectName("SubtleToolButton")
        ing_ver_btn.setToolTip("Ingest next version v(N+1) into the selected Repo Asset")
        ing_ver_btn.clicked.connect(self._action_ingest_repo_version)
        rr_top.addWidget(self.repo_ver_header, 1)
        rr_top.addWidget(ing_ver_btn)
        rr_layout.addLayout(rr_top)

        self.repo_version_list = DropTreeWidget()
        self.repo_version_list.setRootIsDecorated(False)
        self.repo_version_list.setAlternatingRowColors(True)
        self.repo_version_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.repo_version_list.setHeaderLabels(["Version", "File", "Size", "Note"])
        self.repo_version_list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.repo_version_list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.repo_version_list.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.repo_version_list.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.repo_version_list.setColumnWidth(1, 160)
        self.repo_version_list.set_empty_placeholder(
            "No asset versions",
            "Select an asset or drop a file here for v(N+1)",
        )
        self.repo_version_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.repo_version_list.customContextMenuRequested.connect(self._ctx_repo_version_list)
        self.repo_version_list.currentItemChanged.connect(self._on_repo_version_selected)
        self.repo_version_list.itemSelectionChanged.connect(lambda: self._refresh_dcc_target_ui(refresh_bridges=False))
        self.repo_version_list.itemDoubleClicked.connect(self._on_repo_version_double_clicked)
        self.repo_version_list.filesDropped.connect(self._handle_repo_version_drop)
        self.repo_version_list.enable_file_drag_out(self._drag_path_for_repo_item)
        rr_layout.addWidget(self.repo_version_list, 1)

        self.r_splitter.addWidget(r_left)
        self.r_splitter.addWidget(r_right)
        self.r_splitter.setSizes([240, 360])
        r_layout.addWidget(self.r_splitter)
        self.triad_tabs.addTab(repo_tab, "Repo Assets (0)")

        # Tab 2: Published
        published_tab = QWidget()
        p_layout = QVBoxLayout(published_tab)
        p_layout.setContentsMargins(0, 4, 0, 0)
        p_layout.setSpacing(4)
        self.p_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.p_splitter.setHandleWidth(4)

        p_left = QWidget()
        pl_layout = QVBoxLayout(p_left)
        pl_layout.setContentsMargins(0, 0, 2, 0)
        pl_layout.setSpacing(4)
        pl_top = QHBoxLayout()
        pl_top.setSpacing(4)
        self.pub_filter_edit = QLineEdit()
        self.pub_filter_edit.setObjectName("FilterInput")
        self.pub_filter_edit.setPlaceholderText("Filter deliverables…")
        self.pub_filter_edit.setClearButtonEnabled(True)
        attach_search_icon(self.pub_filter_edit)
        self.pub_filter_edit.textChanged.connect(self._filter_published_deliverable_tree)
        pl_top.addWidget(self.pub_filter_edit, 1)

        new_deliv_btn = QPushButton("New Deliverable")
        new_deliv_btn.setObjectName("SubtleToolButton")
        new_deliv_btn.setIcon(get_icon("plus", TEXT_SECONDARY, ICON_SM))
        new_deliv_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        new_deliv_btn.setToolTip("Create an empty deliverable (e.g. stems) to publish releases into")
        new_deliv_btn.clicked.connect(self._action_new_deliverable)
        pub_btn = QPushButton("Publish…")
        pub_btn.setObjectName("PrimaryButton")
        pub_btn.setIcon(get_icon("publish", TEXT_WHITE, ICON_SM))
        pub_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        pub_btn.setToolTip("Stage & publish deliverable file(s) (Ctrl+P)")
        pub_btn.clicked.connect(self._action_publish_deliverable)
        pl_top.addWidget(new_deliv_btn)
        pl_top.addWidget(pub_btn)
        pl_layout.addLayout(pl_top)

        self.published_deliverable_tree = DropTreeWidget()
        self.published_deliverable_tree.setIndentation(14)
        self.published_deliverable_tree.setHeaderLabels(["Deliverable", "Releases"])
        self.published_deliverable_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.published_deliverable_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.published_deliverable_tree.set_empty_placeholder(
            "No deliverables yet",
            "Drop exports (.wav, .mp4, .png) here to publish",
        )
        self.published_deliverable_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.published_deliverable_tree.customContextMenuRequested.connect(self._ctx_published_deliverable_tree)
        self.published_deliverable_tree.itemDoubleClicked.connect(self._on_published_deliverable_double_clicked)
        self.published_deliverable_tree.currentItemChanged.connect(self._on_published_deliverable_selected)
        self.published_deliverable_tree.filesDropped.connect(self._handle_published_deliverable_drop)
        pl_layout.addWidget(self.published_deliverable_tree, 1)

        p_right = QWidget()
        pr_layout = QVBoxLayout(p_right)
        pr_layout.setContentsMargins(2, 0, 0, 0)
        pr_layout.setSpacing(4)
        pr_top = QHBoxLayout()
        self.pub_ver_header = QLabel("Releases in published/")
        self.pub_ver_header.setObjectName("SectionHeader")
        self.pub_ver_header.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        # Manual export is a two-step flow; show both steps instead of hiding them in a dropdown
        self.manual_export_prepare_btn = QPushButton("① Export Folder")
        self.manual_export_prepare_btn.setObjectName("SubtleToolButton")
        self.manual_export_prepare_btn.setToolTip(
            "Manual export, step 1: create the next published/<deliverable>/vNNN/ folder and open it.\n"
            "Render or copy your exports into it from any app."
        )
        self.manual_export_prepare_btn.clicked.connect(self._action_open_publish_export_folder)
        self.manual_export_sync_btn = QPushButton("② Register Exports")
        self.manual_export_sync_btn.setObjectName("SubtleToolButton")
        self.manual_export_sync_btn.setToolTip(
            "Manual export, step 2: register the files you rendered into the export folder as a release"
        )
        self.manual_export_sync_btn.clicked.connect(self._action_sync_published_folder)

        pr_top.addWidget(self.pub_ver_header, 1)
        pr_top.addWidget(self.manual_export_prepare_btn)
        pr_top.addWidget(self.manual_export_sync_btn)
        pr_layout.addLayout(pr_top)

        self.published_version_tree = DropTreeWidget()
        self.published_version_tree.setAlternatingRowColors(True)
        self.published_version_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.published_version_tree.setHeaderLabels(["Version / File", "Types", "Source / Size", "Note"])
        self.published_version_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.published_version_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.published_version_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.published_version_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.published_version_tree.setColumnWidth(0, 150)
        self.published_version_tree.set_empty_placeholder(
            "No releases published yet",
            "Click 'Publish…' or drop exported files here (or onto an existing vNNN row)",
        )
        self.published_version_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.published_version_tree.customContextMenuRequested.connect(self._ctx_published_version_tree)
        self.published_version_tree.currentItemChanged.connect(self._on_published_version_selected)
        self.published_version_tree.itemSelectionChanged.connect(lambda: self._refresh_dcc_target_ui(refresh_bridges=False))
        self.published_version_tree.itemDoubleClicked.connect(self._on_published_item_double_clicked)
        self.published_version_tree.filesDropped.connect(self._handle_published_version_drop)
        self.published_version_tree.enable_file_drag_out(self._drag_path_for_published_item)
        pr_layout.addWidget(self.published_version_tree, 1)

        self.p_splitter.addWidget(p_left)
        self.p_splitter.addWidget(p_right)
        self.p_splitter.setSizes([220, 380])
        p_layout.addWidget(self.p_splitter)
        self.triad_tabs.addTab(published_tab, "Published (0)")

        self.triad_tabs.currentChanged.connect(self._on_triad_tab_changed)
        p2_layout.addWidget(self.triad_tabs, 1)

        self.workspace_stack.addWidget(triad_page)
        self.workspace_stack.addWidget(self._build_group_overview_page())
        self.project_overview_widget = ProjectOverviewWidget(self)
        self.project_overview_widget.openComponentRequested.connect(self._jump_to_component_from_overview)
        self.project_overview_widget.openTargetRequested.connect(self._jump_to_target_from_overview)
        self.project_overview_widget.openCreditsRequested.connect(self.open_credits_dialog)
        self.project_overview_widget.addComponentRequested.connect(lambda: self._prompt_add_component())
        self.workspace_stack.addWidget(self.project_overview_widget)
        p2_outer.addWidget(self.workspace_stack, 1)

        # Compact, responsive 3-verb DCC Exchange Bar (visible on both Triad & Group Overview)
        self.dcc_exchange_bar = QFrame()
        self.dcc_exchange_bar.setObjectName("DccExchangeBar")
        self._dcc_bar_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.dcc_exchange_bar)
        self._dcc_bar_layout.setContentsMargins(6, 4, 6, 4)
        self._dcc_bar_layout.setSpacing(5)

        self._dcc_target_group = QWidget()
        dcc_tgt_layout = QHBoxLayout(self._dcc_target_group)
        dcc_tgt_layout.setContentsMargins(0, 0, 0, 0)
        dcc_tgt_layout.setSpacing(4)

        self.dcc_target_combo = QComboBox()
        self.dcc_target_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.dcc_target_combo.setMinimumContentsLength(12)
        self.dcc_target_combo.setToolTip("Choose Auto (follow live DCC) or pin a specific DCC target")
        self.dcc_target_combo.currentIndexChanged.connect(self._on_dcc_target_combo_changed)
        dcc_tgt_layout.addWidget(self.dcc_target_combo, 2)

        self.dcc_mode_combo = QComboBox()
        self.dcc_mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.dcc_mode_combo.setMinimumContentsLength(11)
        self.dcc_mode_combo.setToolTip("Choose how media is sent into the selected DCC")
        self.dcc_mode_combo.currentIndexChanged.connect(self._on_dcc_mode_combo_changed)
        dcc_tgt_layout.addWidget(self.dcc_mode_combo, 2)
        install_no_wheel_guard(self.dcc_target_combo, self.dcc_mode_combo)

        self.dcc_refresh_btn = QPushButton()
        self.dcc_refresh_btn.setObjectName("GhostButton")
        self.dcc_refresh_btn.setIcon(get_icon("refresh", TEXT_MUTED, ICON_SM))
        self.dcc_refresh_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.dcc_refresh_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.dcc_refresh_btn.setToolTip("Refresh live DCC connection status")
        self.dcc_refresh_btn.clicked.connect(self._action_refresh_dcc_targets)
        dcc_tgt_layout.addWidget(self.dcc_refresh_btn)

        self._dcc_action_group = QWidget()
        dcc_act_layout = QHBoxLayout(self._dcc_action_group)
        dcc_act_layout.setContentsMargins(0, 0, 0, 0)
        dcc_act_layout.setSpacing(4)

        self.dcc_send_btn = QToolButton()
        self.dcc_send_btn.setText("Send Media")
        self.dcc_send_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.dcc_send_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.dcc_send_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.dcc_send_btn.setIcon(get_icon("send", TEXT_SECONDARY, ICON_SM))
        self.dcc_send_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.dcc_send_btn.setToolTip("Send selected Repo Assets or Published file(s) to the target DCC (Ctrl+D)")
        self.dcc_send_btn.clicked.connect(self._action_send_selected_to_active_dcc)
        send_menu = QMenu(self.dcc_send_btn)
        act_browse_all = send_menu.addAction("Browse All Project Media… (Ctrl+Shift+D)")
        act_browse_all.setIcon(get_icon("search", TEXT_SECONDARY, ICON_SM))
        act_browse_all.triggered.connect(self._action_open_dcc_send_browser)
        self.dcc_send_btn.setMenu(send_menu)
        dcc_act_layout.addWidget(self.dcc_send_btn, 2)

        self.dcc_media_btn = QPushButton("Loaded Media…")
        self.dcc_media_btn.setIcon(get_icon("layers", TEXT_SECONDARY, ICON_SM))
        self.dcc_media_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.dcc_media_btn.setToolTip(
            "Inspect loaded media in the target DCC, check for updates, and version up or down (Ctrl+M)"
        )
        self.dcc_media_btn.clicked.connect(lambda: self._action_open_dcc_media_manager())
        dcc_act_layout.addWidget(self.dcc_media_btn, 1)

        self.dcc_export_btn = QPushButton("Export…")
        self.dcc_export_btn.setIcon(get_icon("dcc_pull", TEXT_SECONDARY, ICON_SM))
        self.dcc_export_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.dcc_export_btn.setToolTip("Export / render & publish from the selected DCC")
        self.dcc_export_btn.clicked.connect(self._action_export_from_active_dcc)
        dcc_act_layout.addWidget(self.dcc_export_btn, 1)

        self._dcc_bar_layout.addWidget(self._dcc_target_group, 4)
        self._dcc_bar_layout.addWidget(self._dcc_action_group, 5)
        p2_outer.addWidget(self.dcc_exchange_bar)
        self.main_splitter.addWidget(pane2)

        # Pane 3: Scrollable, Action-First, Context-Aware Inspector
        pane3 = QFrame()
        pane3.setObjectName("PanelCard")
        self._pane3 = pane3
        p3_outer = QVBoxLayout(pane3)
        p3_outer.setContentsMargins(0, 0, 0, 0)
        p3_outer.setSpacing(0)

        insp_scroll = QScrollArea()
        insp_scroll.setObjectName("InspectorScroll")
        insp_scroll.setWidgetResizable(True)
        insp_scroll.setFrameShape(QFrame.Shape.NoFrame)
        insp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        insp_body = QWidget()
        p3_layout = QVBoxLayout(insp_body)
        p3_layout.setContentsMargins(8, 8, 8, 8)
        p3_layout.setSpacing(6)

        insp_hdr_row = QHBoxLayout()
        insp_hdr_row.setSpacing(6)
        self.insp_context_badge = QLabel("Working")
        self.insp_context_badge.setObjectName("ContextBadge")
        self.meta_state_label = QLabel("")
        self.meta_state_label.setObjectName("MetaSavedBadge")
        insp_hdr_row.addWidget(self.insp_context_badge)
        insp_hdr_row.addStretch()
        insp_hdr_row.addWidget(self.meta_state_label)
        p3_layout.addLayout(insp_hdr_row)

        self.selected_item_label = QLabel("No version selected")
        sel_font = QFont(self.font())
        sel_font.setBold(True)
        sel_font.setPointSize(max(10, sel_font.pointSize() + 1))
        self.selected_item_label.setFont(sel_font)
        self.selected_item_label.setWordWrap(True)
        p3_layout.addWidget(self.selected_item_label)

        self.insp_lineage_label = QLabel("")
        self.insp_lineage_label.setObjectName("MutedText")
        self.insp_lineage_label.setWordWrap(True)
        p3_layout.addWidget(self.insp_lineage_label)

        self.inspector_preview_card = InspectorPreviewCard(self.thumbnail_service, parent=insp_body)
        self.inspector_preview_card.set_collapsed(bool(self._recall_ui_value("preview_card_collapsed", False)))
        self.inspector_preview_card.collapsedChanged.connect(
            lambda c: self._remember_ui_value("preview_card_collapsed", bool(c))
        )
        self.inspector_preview_card.quickLookRequested.connect(self._action_quick_look)
        self.inspector_preview_card.setCustomThumbnailRequested.connect(self._action_set_custom_thumbnail)
        self.inspector_preview_card.clearCustomThumbnailRequested.connect(self._action_clear_custom_thumbnail)
        self.inspector_preview_card.hide()
        p3_layout.addWidget(self.inspector_preview_card)

        # Action-First Primary Controls
        self.launch_btn = QPushButton("Launch Working File")
        self.launch_btn.setObjectName("PrimaryButton")
        self.launch_btn.setIcon(get_icon("play", TEXT_WHITE))
        self.launch_btn.setIconSize(QSize(13, 13))
        self.launch_btn.clicked.connect(self._action_primary_open)
        p3_layout.addWidget(self.launch_btn)

        # Working-Tab Only Actions
        self.working_actions_box = QWidget()
        wa_layout = QVBoxLayout(self.working_actions_box)
        wa_layout.setContentsMargins(0, 0, 0, 0)
        wa_layout.setSpacing(6)

        self.pub_from_working_btn = QPushButton("Publish from Working…")
        self.pub_from_working_btn.setObjectName("SubtleToolButton")
        self.pub_from_working_btn.setToolTip("Publish deliverables linked to this working version")
        self.pub_from_working_btn.clicked.connect(self._action_publish_from_selected_working)
        wa_layout.addWidget(self.pub_from_working_btn)

        row_reaper = QHBoxLayout()
        row_reaper.setContentsMargins(0, 0, 0, 0)
        row_reaper.setSpacing(6)
        self.reaper_inc_save_btn = QPushButton("Increment Save (→ v002)")
        self.reaper_inc_save_btn.setObjectName("SubtleToolButton")
        self.reaper_inc_save_btn.setToolTip(
            "Use REAPER Save As to save directly to the next working version while keeping it open (Ctrl+Shift+S)"
        )
        self.reaper_inc_save_btn.clicked.connect(lambda: self._action_reaper_increment_save())
        row_reaper.addWidget(self.reaper_inc_save_btn, 1)

        self.reaper_update_media_btn = QPushButton("Update Media/MIDI…")
        self.reaper_update_media_btn.setObjectName("SubtleToolButton")
        self.reaper_update_media_btn.setToolTip(
            "Scan the open REAPER session (or active .rpp) for newer Obol MIDI & media versions"
        )
        self.reaper_update_media_btn.clicked.connect(lambda: self._action_open_reaper_update_dialog(initial_tab=1))
        row_reaper.addWidget(self.reaper_update_media_btn, 1)
        wa_layout.addLayout(row_reaper)

        self.collect_media_btn = QPushButton("Scan && Collect External .rpp Media")
        self.collect_media_btn.setObjectName("SubtleToolButton")
        self.collect_media_btn.clicked.connect(self._action_collect_external_media)
        wa_layout.addWidget(self.collect_media_btn)

        self.save_seed_btn = QPushButton("Save as Seed Template…")
        self.save_seed_btn.setObjectName("SubtleToolButton")
        self.save_seed_btn.clicked.connect(
            lambda: (
                self._save_working_as_seed_template(self._selected_working_version())  # type: ignore[arg-type]
                if self._selected_working_version() is not None
                else None
            )
        )
        wa_layout.addWidget(self.save_seed_btn)
        p3_layout.addWidget(self.working_actions_box)

        # Repo-Tab Only Actions
        self.repo_actions_box = QWidget()
        ra_layout = QVBoxLayout(self.repo_actions_box)
        ra_layout.setContentsMargins(0, 0, 0, 0)
        ra_layout.setSpacing(6)
        self.repo_new_ver_btn = QPushButton("+ Ingest New Version…")
        self.repo_new_ver_btn.setObjectName("SubtleToolButton")
        self.repo_new_ver_btn.clicked.connect(self._action_ingest_repo_version)
        ra_layout.addWidget(self.repo_new_ver_btn)
        self.repo_derive_btn = QPushButton("Convert / Derive…")
        self.repo_derive_btn.setObjectName("SubtleToolButton")
        self.repo_derive_btn.setIcon(get_icon("convert", TEXT_SECONDARY, ICON_SM))
        self.repo_derive_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.repo_derive_btn.setToolTip("Convert or extract a new representation from the selected file (Ctrl+Shift+T)")
        self.repo_derive_btn.clicked.connect(lambda: self._action_derive_selected())
        ra_layout.addWidget(self.repo_derive_btn)
        p3_layout.addWidget(self.repo_actions_box)

        # Published-Tab Only Actions
        self.published_actions_box = QWidget()
        pa_layout = QVBoxLayout(self.published_actions_box)
        pa_layout.setContentsMargins(0, 0, 0, 0)
        pa_layout.setSpacing(6)
        self.pub_attach_btn = QPushButton("+ Attach More Files…")
        self.pub_attach_btn.setObjectName("SubtleToolButton")
        self.pub_attach_btn.clicked.connect(self._action_attach_to_selected_release)
        pa_layout.addWidget(self.pub_attach_btn)
        self.pub_derive_btn = QPushButton("Convert / Derive…")
        self.pub_derive_btn.setObjectName("SubtleToolButton")
        self.pub_derive_btn.setIcon(get_icon("convert", TEXT_SECONDARY, ICON_SM))
        self.pub_derive_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.pub_derive_btn.setToolTip("Convert or extract a new representation from the selected file (Ctrl+Shift+T)")
        self.pub_derive_btn.clicked.connect(lambda: self._action_derive_selected())
        pa_layout.addWidget(self.pub_derive_btn)
        p3_layout.addWidget(self.published_actions_box)

        sep1 = QFrame()
        sep1.setObjectName("DividerLine")
        p3_layout.addWidget(sep1)

        meta_hdr_row = QHBoxLayout()
        meta_hdr_row.setSpacing(4)
        meta_hdr = QLabel("Metadata")
        meta_hdr.setObjectName("SectionHeader")
        self.copy_meta_btn = QPushButton()
        self.copy_meta_btn.setObjectName("GhostButton")
        self.copy_meta_btn.setIcon(get_icon("copy", TEXT_MUTED, ICON_SM))
        self.copy_meta_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.copy_meta_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.copy_meta_btn.setToolTip("Copy metadata from selected item (Ctrl+Shift+C)")
        self.copy_meta_btn.clicked.connect(self._action_copy_metadata)
        self.paste_meta_btn = QPushButton()
        self.paste_meta_btn.setObjectName("GhostButton")
        self.paste_meta_btn.setIcon(get_icon("clipboard", TEXT_MUTED, ICON_SM))
        self.paste_meta_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.paste_meta_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.paste_meta_btn.setToolTip("Paste copied metadata to selected item(s) (Ctrl+Shift+V)")
        self.paste_meta_btn.clicked.connect(lambda: self._action_paste_metadata(merge=False))
        self.paste_meta_btn.setEnabled(False)
        meta_hdr_row.addWidget(meta_hdr)
        meta_hdr_row.addStretch()
        meta_hdr_row.addWidget(self.copy_meta_btn)
        meta_hdr_row.addWidget(self.paste_meta_btn)
        p3_layout.addLayout(meta_hdr_row)

        self.meta_form = QFormLayout()
        self.meta_form.setSpacing(4)
        self.insp_author_edit = QLineEdit()
        self.insp_source_edit = QLineEdit()

        self.insp_url_container = QWidget()
        url_row = QHBoxLayout(self.insp_url_container)
        url_row.setContentsMargins(0, 0, 0, 0)
        url_row.setSpacing(4)
        self.insp_url_edit = QLineEdit()
        self.insp_url_edit.setPlaceholderText("https://...")
        self.open_url_btn = QPushButton()
        self.open_url_btn.setObjectName("GhostButton")
        self.open_url_btn.setIcon(get_icon("external_link", ACCENT_LIGHT, ICON_SM))
        self.open_url_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.open_url_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.open_url_btn.setToolTip("Open URL in browser")
        self.open_url_btn.setEnabled(False)
        self.open_url_btn.clicked.connect(self._open_insp_url)
        self.insp_url_edit.textChanged.connect(lambda txt: self.open_url_btn.setEnabled(bool(txt.strip())))
        url_row.addWidget(self.insp_url_edit, 1)
        url_row.addWidget(self.open_url_btn)

        self.insp_license_combo = QComboBox()
        self.insp_license_combo.setEditable(True)
        self.insp_license_combo.addItems(
            ["", "Original", "Royalty-Free", "CC-BY-4.0", "CC0", "Work for Hire", "Temp / Scratch Only", "Unspecified"]
        )
        self.insp_license_edit = self.insp_license_combo.lineEdit()
        self.insp_tags_edit = QLineEdit()
        self.insp_tags_edit.setPlaceholderText("comma-separated tags")
        self.insp_comment_edit = QLineEdit()
        self.insp_comment_edit.setPlaceholderText("Notes for this version / release")

        for edit_w in (
            self.insp_author_edit,
            self.insp_source_edit,
            self.insp_url_edit,
            self.insp_tags_edit,
            self.insp_comment_edit,
        ):
            edit_w.textEdited.connect(self._on_metadata_field_edited)
            edit_w.editingFinished.connect(self._on_metadata_editing_finished)
        if self.insp_license_edit is not None:
            self.insp_license_edit.textEdited.connect(self._on_metadata_field_edited)
            self.insp_license_edit.editingFinished.connect(self._on_metadata_editing_finished)
        self.insp_license_combo.activated.connect(self._on_license_activated)

        self.meta_form.addRow("Author", self.insp_author_edit)
        self.meta_form.addRow("Source", self.insp_source_edit)
        self.meta_form.addRow("URL", self.insp_url_container)
        self.meta_form.addRow("License", self.insp_license_combo)
        self.meta_form.addRow("Tags", self.insp_tags_edit)
        self.insp_comment_label = QLabel("Note")
        self.meta_form.addRow(self.insp_comment_label, self.insp_comment_edit)
        p3_layout.addLayout(self.meta_form)

        self.insp_custom_meta = CustomMetadataEditor(
            self,
            hidden_keys={"seed_template", "thumbnail", "derived_from_sha256", "derived_op_label"},
        )
        self.insp_custom_meta.edited.connect(self._on_metadata_field_edited)
        self.insp_custom_meta.committed.connect(self._on_metadata_editing_finished)
        p3_layout.addWidget(self.insp_custom_meta)

        self.save_meta_btn = QPushButton("Save Metadata (Ctrl+S)")
        self.save_meta_btn.clicked.connect(lambda: self._save_inspector_metadata(silent_refresh=False))
        p3_layout.addWidget(self.save_meta_btn)

        # Component history (from the ledger) — collapsed by default, loaded on demand
        self.history_toggle_btn = QPushButton("History ▸")
        self.history_toggle_btn.setObjectName("GhostButton")
        self.history_toggle_btn.setCheckable(True)
        self.history_toggle_btn.setToolTip("Recent changes to this component (versions, ingests, publishes, deletes)")
        self.history_toggle_btn.toggled.connect(self._on_history_toggled)
        p3_layout.addWidget(self.history_toggle_btn)
        self.history_list = QListWidget()
        self.history_list.setObjectName("HistoryList")
        self.history_list.setMaximumHeight(170)
        self.history_list.setWordWrap(True)
        self.history_list.hide()
        p3_layout.addWidget(self.history_list)

        p3_layout.addStretch(1)

        sep2 = QFrame()
        sep2.setObjectName("DividerLine")
        p3_layout.addWidget(sep2)

        folder_row = QHBoxLayout()
        folder_row.setSpacing(6)
        self.open_explorer_btn = QPushButton("Folder")
        self.open_explorer_btn.setObjectName("SubtleToolButton")
        self.open_explorer_btn.setIcon(get_icon("folder", TEXT_SECONDARY))
        self.open_explorer_btn.setIconSize(QSize(13, 13))
        self.open_explorer_btn.setToolTip("Open the selected item's folder in OS Explorer")
        self.open_explorer_btn.clicked.connect(self._action_open_in_explorer)
        self.copy_path_btn = QPushButton("Copy Path")
        self.copy_path_btn.setObjectName("SubtleToolButton")
        self.copy_path_btn.setIcon(get_icon("copy", TEXT_SECONDARY))
        self.copy_path_btn.setIconSize(QSize(13, 13))
        self.copy_path_btn.setToolTip("Copy the selected item's full path to clipboard")
        self.copy_path_btn.clicked.connect(self._action_copy_selected_path)
        folder_row.addWidget(self.open_explorer_btn)
        folder_row.addWidget(self.copy_path_btn)
        p3_layout.addLayout(folder_row)

        self.vault_actions_box = QWidget()
        va_layout = QHBoxLayout(self.vault_actions_box)
        va_layout.setContentsMargins(0, 0, 0, 0)
        va_layout.setSpacing(6)
        co_ver_btn = QPushButton("Check Out")
        co_ver_btn.setObjectName("SubtleToolButton")
        co_ver_btn.clicked.connect(self._action_checkout_selected)
        off_ver_btn = QPushButton("Offload")
        off_ver_btn.setObjectName("SubtleToolButton")
        off_ver_btn.clicked.connect(self._action_offload_selected)
        va_layout.addWidget(co_ver_btn)
        va_layout.addWidget(off_ver_btn)
        p3_layout.addWidget(self.vault_actions_box)

        self.delete_selected_btn = QPushButton("Delete Selected…")
        self.delete_selected_btn.setObjectName("DangerButton")
        self.delete_selected_btn.setIcon(get_icon("trash", DANGER_TEXT, ICON_SM))
        self.delete_selected_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.delete_selected_btn.setToolTip("Delete the currently selected item (Del)")
        self.delete_selected_btn.clicked.connect(self._action_delete_active_selection)
        p3_layout.addWidget(self.delete_selected_btn)

        insp_scroll.setWidget(insp_body)
        p3_outer.addWidget(insp_scroll, 1)

        self.main_splitter.addWidget(pane3)
        self.main_splitter.setSizes([200, 500, 250])
        self.central_stack.addWidget(self.main_splitter)
        root_layout.addWidget(self.central_stack, 1)

        # ---------------- Minimalist Bottom Status Bar ----------------
        status_bar = QFrame()
        status_bar.setObjectName("StatusBar")
        sb_layout = QHBoxLayout(status_bar)
        sb_layout.setContentsMargins(8, 3, 8, 3)
        sb_layout.setSpacing(6)

        self.client_root_btn = QPushButton()
        self.client_root_btn.setObjectName("BreadcrumbButton")
        self.client_root_btn.setIcon(get_icon("folder", TEXT_MUTED, ICON_SM))
        self.client_root_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.client_root_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.client_root_btn.clicked.connect(self._prompt_change_client_root)

        self.status_feedback_label = QLabel("")
        self.status_feedback_label.setObjectName("InfoText")
        self._feedback_timer = QTimer(self)
        self._feedback_timer.setSingleShot(True)
        self._feedback_timer.timeout.connect(self._clear_status_message)

        self.dcc_status_pill = QPushButton("DCC: Setup…")
        self.dcc_status_pill.setObjectName("StatusPillLocal")
        self.dcc_status_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dcc_status_pill.setToolTip("Manage REAPER, DaVinci Resolve, FilmCraft, and DCC integrations")
        self.dcc_status_pill.clicked.connect(lambda: self.open_integrations_manager_dialog(""))

        # Per-DCC status summary lines (shown in the DCC pill tooltip), filled by the background poller
        self.dcc_state_text: dict[str, str] = {
            "reaper": "REAPER: Offline",
            "resolve": "Resolve: Offline",
            "filmcraft": "FilmCraft: Offline",
        }
        self._last_resolve_state: Any = None
        self._resolve_wait: Optional[dict[str, Any]] = None  # non-modal "Waiting for Resolve…" state
        self._resolve_banner_note = ""
        self._reports_cache: Optional[list[Any]] = None
        self._reports_cache_ts: float = 0.0
        self._last_poll_ts: float = 0.0
        self._status_poller = BackgroundPoller(self)
        self._status_poller.resultReady.connect(self._apply_dcc_poll_result)

        self.vault_status_pill = QPushButton("Standalone Local")
        self.vault_status_pill.setObjectName("StatusPillLocal")
        self.vault_status_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.vault_status_pill.setToolTip("Click to manage Projects & Server Vault")
        self.vault_status_pill.clicked.connect(lambda: self.open_projects_and_vault_dialog(expand_storage=True))

        sb_layout.addWidget(self.client_root_btn)
        sb_layout.addWidget(self.status_feedback_label, 1)
        sb_layout.addWidget(self.dcc_status_pill)
        sb_layout.addWidget(self.vault_status_pill)
        root_layout.addWidget(status_bar)

        # DCC status: polled off the UI thread. Every 3 s while the window is active, every 15 s otherwise.
        self._dcc_poll_timer = QTimer(self)
        self._dcc_poll_timer.setInterval(3000)
        self._dcc_poll_timer.timeout.connect(self._on_dcc_poll_tick)
        if QApplication.platformName() != "offscreen":
            self._dcc_poll_timer.start()

        for drop_list, target in (
            (self.working_list, "working/"),
            (self.repo_asset_tree, "repo/"),
            (self.repo_version_list, "repo/"),
            (self.published_deliverable_tree, "published/"),
            (self.published_version_tree, "published/"),
        ):
            drop_list.externalDragEntered.connect(lambda n, t=target: self._on_external_drag_entered(n, t))

        self._install_shortcuts()
        self._restore_window_geometry()
        self._apply_responsive_layout()
        self.refresh_all()

    def _build_welcome_page(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.addStretch(1)

        card = QFrame()
        card.setObjectName("EmptyStateCard")
        card.setMaximumWidth(560)
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(28, 28, 28, 28)
        c_layout.setSpacing(12)

        title = QLabel("Welcome to Obol")
        title_font = QFont(self.font())
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        c_layout.addWidget(title)

        sub = QLabel(
            "Organize any creative project into Triad Components without cluttering your working folders:\n\n"
            "• Working (working/v001/…) — Editable project files (.rpp, .blend, .kra) with 1-click Version Up\n"
            "• Repo Assets (repo/<asset>/v001/…) — Versioned stems, samples & references with author/license credits\n"
            "• Published (published/<deliverable>/v001/…) — Multi-format final deliverables linked to their source"
        )
        sub.setObjectName("MutedText")
        sub.setWordWrap(True)
        c_layout.addWidget(sub)

        self.welcome_archived_hint = QLabel("")
        self.welcome_archived_hint.setObjectName("WarningText")
        self.welcome_archived_hint.setWordWrap(True)
        self.welcome_archived_hint.hide()
        c_layout.addWidget(self.welcome_archived_hint)

        btns = QHBoxLayout()
        create_btn = QPushButton("New Project…")
        create_btn.setObjectName("PrimaryButton")
        create_btn.setIcon(get_icon("plus", TEXT_WHITE, ICON_SM))
        create_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        create_btn.clicked.connect(self.open_new_project_wizard)
        reg_btn = QPushButton("Register Existing Project Folder…")
        reg_btn.clicked.connect(self._register_existing_project_shortcut)
        vault_btn = QPushButton("Manage Projects…")
        vault_btn.clicked.connect(lambda: self.open_projects_and_vault_dialog(expand_storage=False))
        btns.addWidget(create_btn)
        btns.addWidget(reg_btn)
        btns.addWidget(vault_btn)
        btns.addStretch()
        c_layout.addLayout(btns)

        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(card)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)
        return page

    def _build_group_overview_page(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)

        card = QFrame()
        card.setObjectName("EmptyStateCard")
        card.setMaximumWidth(520)
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(22, 20, 22, 20)
        c_layout.setSpacing(10)

        self.group_title_label = QLabel("Group")
        tfont = QFont(self.font())
        tfont.setPointSize(14)
        tfont.setBold(True)
        self.group_title_label.setFont(tfont)
        c_layout.addWidget(self.group_title_label)

        sub = QLabel("Component group — double-click or choose a component below to open its Triad workspace.")
        sub.setObjectName("MutedText")
        sub.setWordWrap(True)
        c_layout.addWidget(sub)

        self.group_children_list = QListWidget()
        self.group_children_list.setMaximumHeight(210)
        self.group_children_list.itemActivated.connect(self._on_group_child_activated)
        c_layout.addWidget(self.group_children_list)

        btns = QHBoxLayout()
        self.open_group_child_btn = QPushButton("Open Selected Component")
        self.open_group_child_btn.setObjectName("PrimaryButton")
        self.open_group_child_btn.setEnabled(False)
        self.open_group_child_btn.clicked.connect(self._open_selected_group_child)
        self.group_children_list.currentItemChanged.connect(self._on_group_child_current_changed)

        add_btn = QPushButton("Add Component in Group…")
        add_btn.setObjectName("SubtleToolButton")
        add_btn.setIcon(get_icon("plus", TEXT_SECONDARY, ICON_SM))
        add_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        add_btn.clicked.connect(lambda: self._prompt_add_component(self._selected_group_prefix))
        open_btn = QPushButton("Open Group Folder")
        open_btn.setObjectName("SubtleToolButton")
        open_btn.setIcon(get_icon("folder", TEXT_SECONDARY, ICON_SM))
        open_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        open_btn.clicked.connect(
            lambda: open_folder_in_os(self.active_project_root / self._selected_group_prefix)
            if (self.active_project_root and self._selected_group_prefix)
            else None
        )
        btns.addWidget(self.open_group_child_btn)
        btns.addWidget(add_btn)
        btns.addWidget(open_btn)
        btns.addStretch()
        c_layout.addLayout(btns)

        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(card)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)
        return page

    def _on_group_child_current_changed(
        self, cur: Optional[QListWidgetItem], _prev: Optional[QListWidgetItem]
    ) -> None:
        self.open_group_child_btn.setEnabled(cur is not None)

    def _open_selected_group_child(self) -> None:
        item = self.group_children_list.currentItem()
        if item is not None:
            self._on_group_child_activated(item)

    def _on_group_child_activated(self, item: QListWidgetItem) -> None:
        comp_path = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not comp_path:
            return
        found = self._find_component_tree_item(comp_path)
        if found is not None:
            self.component_tree.setCurrentItem(found)

    def _find_component_tree_item(self, comp_path: str) -> Optional[QTreeWidgetItem]:
        def _visit(it: QTreeWidgetItem) -> Optional[QTreeWidgetItem]:
            if it.data(0, Qt.ItemDataRole.UserRole + 1) == "component" and it.data(0, Qt.ItemDataRole.UserRole) == comp_path:
                return it
            for idx in range(it.childCount()):
                res = _visit(it.child(idx))
                if res is not None:
                    return res
            return None

        for i in range(self.component_tree.topLevelItemCount()):
            res = _visit(self.component_tree.topLevelItem(i))
            if res is not None:
                return res
        return None

    def _shortcut_table(self) -> list[tuple[str, str, Callable[[], Any]]]:
        """Single source of truth for window shortcuts: registered by _install_shortcuts and shown in Ctrl+/."""
        return [
            ("Ctrl+N", "New Project…", self.open_new_project_wizard),
            ("Ctrl+Shift+P", "Open Project Manager…", lambda: self.open_projects_and_vault_dialog(expand_storage=False)),
            ("Ctrl+Shift+N", "Add Component…", self._prompt_add_component),
            ("Ctrl+U", "Version Up Working (Save Version for Resolve)", lambda: self._action_version_up_working()),
            ("Ctrl+Shift+S", "REAPER Increment Save", self._shortcut_reaper_increment_save),
            ("Ctrl+I", "Ingest… (Working / Repo) or Publish… (Published tab)", self._action_context_ingest),
            ("Ctrl+P", "Publish Deliverable…", self._action_publish_deliverable),
            ("Ctrl+Shift+T", "Convert / Derive Representation…", self._action_derive_selected),
            ("Ctrl+D", "Send Selected Media to DCC (opens the browser if nothing is selected)", self._action_send_selected_to_active_dcc),
            ("Ctrl+Shift+D", "Browse Project Media to Send to DCC…", self._action_open_dcc_send_browser),
            ("Ctrl+M", "Open DCC Media Manager…", lambda: self._action_open_dcc_media_manager()),
            ("Ctrl+S", "Save Inspector Metadata", lambda: self._save_inspector_metadata(silent_refresh=False)),
            ("Ctrl+Shift+C", "Copy Metadata", self._action_copy_metadata),
            ("Ctrl+Shift+V", "Paste Metadata", lambda: self._action_paste_metadata(merge=False)),
            ("Ctrl+F", "Focus Active Search Filter", self._focus_active_filter),
            ("Ctrl+K", "Command Palette & Cross-Project Search…", self.open_command_palette),
            ("Ctrl+Shift+K", "Cross-Project Asset Crate…", self.open_asset_crate),
            ("F5", "Refresh (rescan disk)", self._action_refresh_and_reconcile),
            ("Delete", "Delete Selected Item", self._action_delete_focused_widget),
            ("Ctrl+/", "Show Keyboard Shortcuts…", self.open_shortcuts_dialog),
            ("Ctrl+1", "Toggle Components Pane", self._toggle_components_pane),
            ("Ctrl+2", "Toggle Inspector Pane", self._toggle_inspector_pane),
            ("Ctrl+0", "Project Overview (Health, Activity & Storage)", lambda: self.open_project_overview()),
        ]

    _WIDGET_SHORTCUT_HELP: list[tuple[str, str]] = [
        ("Space", "Quick Preview selected file (Working / Repo / Published)"),
        ("Alt+Up / Alt+Down", "Reorder Selected Component / Group (component tree)"),
        ("Double-click", "Open version / latest asset / release folder"),
    ]

    def _install_shortcuts(self) -> None:
        for keys, _desc, callback in self._shortcut_table():
            QShortcut(QKeySequence(keys), self, activated=callback)
        sc_up = QShortcut(QKeySequence("Alt+Up"), self.component_tree, activated=self._shortcut_move_component_up)
        sc_up.setContext(Qt.ShortcutContext.WidgetShortcut)
        sc_down = QShortcut(QKeySequence("Alt+Down"), self.component_tree, activated=self._shortcut_move_component_down)
        sc_down.setContext(Qt.ShortcutContext.WidgetShortcut)
        for tree_w in (
            self.working_list,
            self.repo_version_list,
            self.repo_asset_tree,
            self.published_version_tree,
            self.published_deliverable_tree,
        ):
            sc_ql = QShortcut(QKeySequence(Qt.Key.Key_Space), tree_w, activated=self._action_quick_look)
            sc_ql.setContext(Qt.ShortcutContext.WidgetShortcut)

    def _shortcut_reaper_increment_save(self) -> None:
        is_reaper_comp = bool(self.active_snapshot and self.active_snapshot.software == "reaper")
        if not is_reaper_comp:
            st = self.reaper_bridge.get_state()
            has_live_reaper = bool(self.reaper_bridge.is_connected() and st.active_rpp)
            if not has_live_reaper:
                self.show_status_message("Increment Save (Ctrl+Shift+S) is available for REAPER components")
                return
        self._action_reaper_increment_save()

    def open_shortcuts_dialog(self) -> None:
        dlg = ShortcutsDialog(
            self, shortcuts=[(k, d) for k, d, _cb in self._shortcut_table()] + self._WIDGET_SHORTCUT_HELP
        )
        dlg.exec()

    def _focus_active_filter(self) -> None:
        if self.focusWidget() is self.component_tree:
            self.comp_filter_edit.setFocus()
            self.comp_filter_edit.selectAll()
            return
        idx = self.triad_tabs.currentIndex()
        target = self.working_filter_edit if idx == 0 else (self.repo_filter_edit if idx == 1 else self.pub_filter_edit)
        target.setFocus()
        target.selectAll()

    @staticmethod
    def _ui_settings() -> Optional[QSettings]:
        """Per-user UI state store; None in offscreen/tests so runs never touch the real user profile."""
        if QApplication.platformName() == "offscreen":
            return None
        return QSettings("Obol", "ObolDesktop")

    def _remember_ui_value(self, key: str, value: Any) -> None:
        st = self._ui_settings()
        if st is not None:
            st.setValue(key, value)

    def _recall_ui_value(self, key: str, default: Any = None) -> Any:
        st = self._ui_settings()
        return st.value(key, default) if st is not None else default

    def _restore_window_geometry(self) -> None:
        if QApplication.platformName() == "offscreen":
            return
        settings = QSettings("Obol", "ObolDesktop")
        tab_idx = settings.value("last_triad_tab")
        try:
            if tab_idx is not None and 0 <= int(tab_idx) < self.triad_tabs.count():  # type: ignore[arg-type]
                self.triad_tabs.setCurrentIndex(int(tab_idx))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
        geom = settings.value("window_geometry")
        if geom is not None:
            self.restoreGeometry(geom)  # type: ignore[arg-type]
        for key, splitter in (
            ("main_splitter_state", self.main_splitter),
            ("repo_splitter_state", self.r_splitter),
            ("pub_splitter_state", self.p_splitter),
        ):
            state = settings.value(key)
            if state is not None:
                splitter.restoreState(state)  # type: ignore[arg-type]

    def _save_window_geometry(self) -> None:
        if QApplication.platformName() == "offscreen":
            return
        settings = QSettings("Obol", "ObolDesktop")
        settings.setValue("window_geometry", self.saveGeometry())
        settings.setValue("main_splitter_state", self.main_splitter.saveState())
        settings.setValue("repo_splitter_state", self.r_splitter.saveState())
        settings.setValue("pub_splitter_state", self.p_splitter.saveState())

    _STATUS_LEVEL_STYLES = {
        "info": "InfoText",
        "success": "SuccessText",
        "warning": "WarningText",
        "error": "ErrorText",
    }

    @staticmethod
    def _infer_status_level(message: str) -> str:
        head = message.lstrip()[:1]
        low = message.lower()
        if head in ("✓", "✔"):
            return "success"
        if head in ("✗", "✖", "❌") or "failed" in low or low.startswith("error"):
            return "error"
        if head == "⚠" or low.startswith(("no ", "cannot", "can't", "could not", "nothing")) or "not available" in low:
            return "warning"
        return "info"

    def show_status_message(self, message: str, duration_ms: int = 4000, level: str = "") -> None:
        """Shows a transient status-bar message styled by level (info/success/warning/error).

        When `level` is omitted it is inferred from the message ("✓ …" success, "⚠ …" warning, …).
        Warnings and errors stay visible longer.
        """
        lvl = level or self._infer_status_level(message)
        self.status_feedback_label.setText(message)
        self.status_feedback_label.setObjectName(self._STATUS_LEVEL_STYLES.get(lvl, "InfoText"))
        _repolish(self.status_feedback_label)
        if lvl in ("warning", "error"):
            duration_ms = max(duration_ms, 8000)
        self._feedback_timer.start(duration_ms)

    def _run_long_op(
        self,
        work: Callable[..., Any],
        on_done: Callable[[Any], None],
        *,
        busy: str,
        error_title: str,
        with_progress: bool = False,
    ) -> None:
        """Runs file-copy / bridge work off the UI thread with a busy cursor and status message.

        The workspace panes are disabled while it runs so the selection can't change under the
        operation. Failures are shown in the status bar (red) and in a warning dialog.
        """

        def _on_error(exc: Exception) -> None:
            self.show_status_message(f"✗ {error_title}: {exc}", level="error")
            if QApplication.platformName() == "offscreen":
                raise exc
            QMessageBox.warning(self, error_title, str(exc))

        run_with_busy_state(
            self,
            work,
            on_success=on_done,
            on_error=_on_error,
            disable_widgets=[w for w in (getattr(self, "central_stack", None), getattr(self, "project_combo", None)) if w],
            busy_message=busy,
            status_callback=self.show_status_message,
            with_progress=with_progress,
        )

    def _clear_status_message(self) -> None:
        self.status_feedback_label.setText("")
        self.status_feedback_label.setToolTip("")

    def _register_existing_project_shortcut(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Existing Obol Project Folder",
            str(self.hub.get_client_root()),
        )
        if folder:
            entry = self.hub.register_project(Path(folder))
            self.active_project_name = entry.name
            self.hub.set_last_active_project(entry.name)
            self.refresh_all()
            self.show_status_message(f"✓ Registered '{entry.name}'")

    def showEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)  # type: ignore[arg-type]
        self._apply_responsive_layout()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def _on_toggle_components_clicked(self, checked: bool) -> None:
        self._user_components_override = bool(checked)
        self._apply_responsive_layout()

    def _on_toggle_inspector_clicked(self, checked: bool) -> None:
        self._user_inspector_override = bool(checked)
        self._apply_responsive_layout()

    def _toggle_components_pane(self) -> None:
        currently_shown = not self._pane1.isHidden()
        self._user_components_override = not currently_shown
        self._apply_responsive_layout()

    def _toggle_inspector_pane(self) -> None:
        currently_shown = not self._pane3.isHidden()
        self._user_inspector_override = not currently_shown
        self._apply_responsive_layout()

    def _apply_responsive_layout(self) -> None:
        if not hasattr(self, "_pane1") or not hasattr(self, "_pane3"):
            return
        w = max(0, self.width())
        mode = "wide" if w >= 900 else ("medium" if w >= 680 else "compact")
        if mode != self._responsive_mode:
            self._responsive_mode = mode
            self._user_components_override = None
            self._user_inspector_override = None

        default_comp = mode in ("wide", "medium")
        default_insp = mode == "wide"
        show_comp = default_comp if self._user_components_override is None else self._user_components_override
        show_insp = default_insp if self._user_inspector_override is None else self._user_inspector_override

        self._pane1.setVisible(show_comp)
        self._pane3.setVisible(show_insp)

        self.toggle_components_btn.blockSignals(True)
        self.toggle_components_btn.setChecked(show_comp)
        self.toggle_components_btn.blockSignals(False)

        self.toggle_inspector_btn.blockSignals(True)
        self.toggle_inspector_btn.setChecked(show_insp)
        self.toggle_inspector_btn.blockSignals(False)

        # Stack Repo Assets and Published master-detail panes vertically below 900px
        split_orient = Qt.Orientation.Horizontal if mode == "wide" else Qt.Orientation.Vertical
        if self.r_splitter.orientation() != split_orient:
            self.r_splitter.setOrientation(split_orient)
        if self.p_splitter.orientation() != split_orient:
            self.p_splitter.setOrientation(split_orient)

        # Wrap DCC bar into 2 compact rows below 760px
        two_row_dcc = w < 760
        if two_row_dcc != self._dcc_bar_two_row:
            self._dcc_bar_two_row = two_row_dcc
            self._dcc_bar_layout.setDirection(
                QBoxLayout.Direction.TopToBottom if two_row_dcc else QBoxLayout.Direction.LeftToRight
            )

        # Compact TopBar labels below 680px so nothing clips down to 540px
        is_compact = mode == "compact"
        self.brand_label.setVisible(not is_compact)
        self.brand_divider.setVisible(not is_compact)
        self.new_proj_top_btn.setText("" if is_compact else "New Project")
        self.new_proj_top_btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonIconOnly if is_compact else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.projects_mgr_btn.setText("" if is_compact else "Projects")
        self.overview_btn.setText("" if is_compact else "Overview")
        self.palette_btn.setText("" if is_compact else "Search")
        self.cred_btn.setText("" if is_compact else "Credits")
        self.settings_btn.setText("" if is_compact else "Settings")
        self._update_fast_drop_button()

    def closeEvent(self, event: object) -> None:
        if hasattr(self, "_meta_autosave_timer"):
            self._meta_autosave_timer.stop()
        self._flush_pending_metadata_if_autosave()
        if not self._confirm_discard_or_save_dirty_metadata():
            if hasattr(event, "ignore"):
                event.ignore()  # type: ignore[attr-defined]
            return
        self._save_window_geometry()
        if hasattr(self, "inspector_preview_card"):
            self.inspector_preview_card.stop_playback()
        for child_dlg_attr in ("_quick_look_dlg", "_dcc_hub", "_send_browser", "_command_palette_dlg"):
            dlg = getattr(self, child_dlg_attr, None)
            if dlg is not None:
                try:
                    dlg.close()
                except Exception:
                    pass
        if hasattr(self, "_dcc_poll_timer"):
            self._dcc_poll_timer.stop()
        if hasattr(self, "_status_poller"):
            self._status_poller.shutdown()
        if hasattr(self, "thumbnail_service"):
            self.thumbnail_service.shutdown()
        super().closeEvent(event)  # type: ignore[arg-type]

    def _confirm_discard_or_save_dirty_metadata(self) -> bool:
        if self._meta_loading:
            return True
        if not (self._meta_dirty and not self.hub.config.auto_save_metadata and self._insp_target_ctx is not None):
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved Metadata Changes")
        box.setText("You have unsaved metadata changes in the Inspector.")
        box.setInformativeText("Save your changes before switching?")
        save_btn = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
        discard_btn = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(save_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is save_btn:
            self._save_inspector_metadata(silent_refresh=True, target_ctx=self._insp_target_ctx)
            return True
        if clicked is discard_btn:
            self._meta_dirty = False
            self._update_metadata_save_ui()
            return True
        if clicked is cancel_btn or clicked is None:
            return False
        return False

    # ---------------- DCC status polling (background) ----------------
    _REPORTS_TTL_S = 60.0
    _IDLE_POLL_S = 15.0

    def _on_external_drag_entered(self, count: int, target: str) -> None:
        """Tells the user, before they release, whether a drop ingests immediately or opens a dialog."""
        noun = f"{count} item{'s' if count != 1 else ''}"
        if self.hub.config.fast_drop:
            self.show_status_message(
                f"⚡ Fast Drop ON — dropping {noun} ingests into {target} immediately with default names", 3000,
                level="warning",
            )
        else:
            self.show_status_message(f"Drop {noun} to review names and metadata before ingesting into {target}", 3000)

    def _update_fast_drop_button(self) -> None:
        on = self.hub.config.fast_drop
        is_compact = getattr(self, "_responsive_mode", "") == "compact"
        if is_compact:
            self.fast_drop_btn.setText("Fast" if on else "")
        else:
            self.fast_drop_btn.setText("Fast Drop: ON" if on else "Fast Drop: OFF")
        self.fast_drop_btn.setIcon(get_icon("bolt", WARNING_TEXT if on else TEXT_FAINT))
        self.fast_drop_btn.setObjectName("FastDropActive" if on else "GhostButton")
        _repolish(self.fast_drop_btn)

    def _toggle_fast_drop(self) -> None:
        self.hub.config.fast_drop = not self.hub.config.fast_drop
        self.hub.save_config()
        self._update_fast_drop_button()
        state = "ON (auto-ingest on drop)" if self.hub.config.fast_drop else "OFF (prompt on drop)"
        self.show_status_message(f"Fast Drop: {state}")

    def _toggle_auto_save_metadata(self, checked: bool) -> None:
        self.hub.config.auto_save_metadata = bool(checked)
        self.hub.save_config()
        if checked and self._meta_dirty:
            self._save_inspector_metadata(silent_refresh=True)
        self._update_metadata_save_ui()
        state = "ON" if checked else "OFF (use Ctrl+S to save)"
        self.show_status_message(f"Inspector Auto-Save: {state}")

    def refresh_all(self) -> None:
        if hasattr(self, "auto_save_meta_action"):
            self.auto_save_meta_action.blockSignals(True)
            self.auto_save_meta_action.setChecked(self.hub.config.auto_save_metadata)
            self.auto_save_meta_action.blockSignals(False)
        self._request_dcc_status_refresh()
        self.insp_software_combo.blockSignals(True)
        self.insp_software_combo.clear()
        for k in sorted(self.hub.config.software.keys()):
            prof = self.hub.config.software[k]
            self.insp_software_combo.addItem(get_software_icon(prof), f"{prof.display_name} ({k})", k)
        self.insp_software_combo.blockSignals(False)

        v_status = self.hub.get_vault_status()
        vault_online = v_status == VaultStatus.ONLINE
        self.vault_actions_box.setVisible(vault_online)
        client_root = self.hub.get_client_root()
        self.client_root_btn.setText(f"Root: {client_root.name or client_root}")
        self.client_root_btn.setToolTip(f"Client Workspace Root: {client_root} (Click to change)")

        if v_status == VaultStatus.ONLINE:
            self.vault_status_pill.setText("Vault Online")
            self.vault_status_pill.setObjectName("StatusPillOnline")
        elif v_status == VaultStatus.OFFLINE:
            self.vault_status_pill.setText("Vault Offline")
            self.vault_status_pill.setObjectName("StatusPillOffline")
        else:
            self.vault_status_pill.setText("Standalone Local")
            self.vault_status_pill.setObjectName("StatusPillLocal")
        _repolish(self.vault_status_pill)

        active_projects = self.hub.list_active_projects()
        archived_projects = self.hub.list_archived_projects()

        # If the user explicitly opened an archived project via Project Manager, keep it accessible in the combo
        explicit_entry = self.hub.get_project(self.active_project_name) if self.active_project_name else None
        combo_projects = list(active_projects)
        if explicit_entry is not None and explicit_entry.archived:
            combo_projects.append(explicit_entry)

        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        for p in combo_projects:
            self.project_combo.addItem(p.name)
        if self.active_project_name and self.project_combo.findText(self.active_project_name) >= 0:
            self.project_combo.setCurrentText(self.active_project_name)
        elif self.hub.config.last_active_project and self.project_combo.findText(self.hub.config.last_active_project) >= 0:
            self.active_project_name = self.hub.config.last_active_project
            self.project_combo.setCurrentText(self.active_project_name)
        elif active_projects:
            self.active_project_name = active_projects[0].name
            self.project_combo.setCurrentText(self.active_project_name)
        else:
            self.active_project_name = ""
        self.project_combo.blockSignals(False)

        if hasattr(self, "welcome_archived_hint"):
            if not active_projects and archived_projects:
                noun = "project" if len(archived_projects) == 1 else "projects"
                self.welcome_archived_hint.setText(
                    f"You have {len(archived_projects)} archived {noun}. "
                    "Open Manage Projects to un-archive one or create a new project."
                )
                self.welcome_archived_hint.show()
            else:
                self.welcome_archived_hint.hide()

        active_entry = self.hub.get_project(self.active_project_name) if self.active_project_name else None
        if self.active_project_name and active_entry is not None and not active_entry.archived:
            self.hub.set_last_active_project(self.active_project_name)

        self._load_active_project()

    def _action_refresh_and_reconcile(self) -> None:
        proot = self.active_project_root

        def _do_reconcile() -> None:
            if proot and proot.is_dir():
                Reconciler.reconcile_project(proot)

        def _done(_res: object) -> None:
            was_overview = self.workspace_stack.currentIndex() == 2
            self.refresh_all()
            if was_overview and self.active_project_root is not None:
                self.open_project_overview()
            self.show_status_message("✓ Synced & refreshed from disk")

        run_with_busy_state(
            self,
            _do_reconcile,
            on_success=_done,
            disable_widgets=[self.refresh_btn],
            busy_message="Syncing & reconciling from disk…",
            status_callback=self.show_status_message,
        )

    def _prompt_change_client_root(self) -> None:
        current_root = str(self.hub.get_client_root())
        folder = QFileDialog.getExistingDirectory(self, "Select Local Client Workspace Root", current_root)
        if folder:
            self.hub.set_client_root(Path(folder))
            self.refresh_all()
            self.show_status_message(f"✓ Client Root set to {folder}")

    def _restore_project_text(self) -> None:
        if self.project_combo.findText(self.project_combo.currentText()) < 0:
            self.project_combo.setCurrentText(self.active_project_name)

    def _on_project_combo_changed(self, proj_name: str) -> None:
        if proj_name and proj_name != self.active_project_name:
            self._flush_pending_metadata_if_autosave()
            if not self._confirm_discard_or_save_dirty_metadata():
                self.project_combo.blockSignals(True)
                self.project_combo.setCurrentText(self.active_project_name)
                self.project_combo.blockSignals(False)
                return
            self.active_project_name = proj_name
            self.active_component_path = ""
            self.hub.set_last_active_project(proj_name)
            self._load_active_project()

    def _clear_component_triad(self) -> None:
        self.active_component_path = ""
        self.active_snapshot = None
        self.selected_repo_asset_path = ""
        self.selected_deliverable_path = ""
        self.comp_breadcrumb_btn.setText("No component selected")
        self.working_list.clear()
        self.repo_asset_tree.clear()
        self.repo_version_list.clear()
        self.published_deliverable_tree.clear()
        self.published_version_tree.clear()
        self.triad_tabs.setTabText(0, "Working (0)")
        self.triad_tabs.setTabText(1, "Repo Assets (0)")
        self.triad_tabs.setTabText(2, "Published (0)")
        self._sync_inspector_to_active_tab()

    def _build_nested_tree_parent(
        self,
        tree: QTreeWidget,
        rel_path: str,
        group_cache: dict[str, QTreeWidgetItem],
        group_role_tag: str,
    ) -> tuple[QTreeWidget | QTreeWidgetItem, str]:
        """Creates or reuses collapsible folder nodes for slash-nested paths, returning (parent, leaf_name)."""
        parts = [p for p in rel_path.split("/") if p]
        if len(parts) <= 1:
            return tree, rel_path
        parent: QTreeWidget | QTreeWidgetItem = tree
        prefix = ""
        for part in parts[:-1]:
            prefix = f"{prefix}/{part}" if prefix else part
            if prefix not in group_cache:
                g_item = QTreeWidgetItem(parent, [f"{part}/", ""])
                g_item.setData(0, Qt.ItemDataRole.UserRole, prefix)
                g_item.setData(0, Qt.ItemDataRole.UserRole + 1, group_role_tag)
                font = g_item.font(0)
                font.setBold(True)
                g_item.setFont(0, font)
                g_item.setForeground(0, QColor(TEXT_SUBTLE))
                group_cache[prefix] = g_item
            parent = group_cache[prefix]
        return parent, parts[-1]

    def _load_active_project(self) -> None:
        self._notify_send_browser_dirty()
        self.component_tree.clear()
        self._selected_group_prefix = ""
        self.workspace_stack.setCurrentIndex(0)
        self.project_overview_nav_btn.setChecked(False)
        if not self.active_project_name:
            self.active_project_root = None
            self.archived_banner.hide()
            self.cred_btn.setEnabled(False)
            self.overview_btn.setEnabled(False)
            self.project_overview_nav_btn.setEnabled(False)
            self.project_overview_nav_btn.setText("Project Overview")
            self.central_stack.setCurrentIndex(0)
            self._clear_component_triad()
            return

        entry = self.hub.get_project(self.active_project_name)
        if not entry:
            self.active_project_root = None
            self.archived_banner.hide()
            self.cred_btn.setEnabled(False)
            self.overview_btn.setEnabled(False)
            self.project_overview_nav_btn.setEnabled(False)
            self.project_overview_nav_btn.setText("Project Overview")
            self.central_stack.setCurrentIndex(0)
            self._clear_component_triad()
            return

        self.archived_banner.setVisible(bool(entry.archived))
        if entry.archived:
            self.archived_banner_label.setText(
                f"Project '{entry.name}' is archived (hidden from the active project switcher)."
            )

        self.cred_btn.setEnabled(True)
        self.overview_btn.setEnabled(True)
        self.project_overview_nav_btn.setEnabled(True)
        self.project_overview_nav_btn.setText(f"{entry.name} — Overview")
        self.central_stack.setCurrentIndex(1)
        self.active_project_root = Path(entry.local_path)
        if self.hub.get_vault_status() == VaultStatus.ONLINE and not (self.active_project_root / ".obol").is_dir():
            self.sync.sync_metadata(entry.name)

        components = discover_project_components(self.active_project_root)
        proj_cfg = self.workspace.load_project_config(self.active_project_root)
        snapshots: dict[str, ComponentSnapshot] = {
            comp: load_component_snapshot(self.active_project_root, comp)
            for comp in components
        }

        # Build parent -> children adjacency map so groups and components interleave in custom order
        children_by_parent: dict[str, set[str]] = {"": set()}
        group_paths: set[str] = set()
        for comp in components:
            parts = [p for p in comp.split("/") if p]
            parent_key = ""
            for depth in range(len(parts) - 1):
                g_path = "/".join(parts[: depth + 1])
                group_paths.add(g_path)
                children_by_parent.setdefault(parent_key, set()).add(g_path)
                children_by_parent.setdefault(g_path, set())
                parent_key = g_path
            children_by_parent.setdefault(parent_key, set()).add(comp)

        if not self.active_component_path and self.active_project_name:
            remembered = str(self._recall_ui_value(f"last_component/{self.active_project_name}", "") or "")
            if remembered in snapshots:
                self.active_component_path = remembered

        first_item: Optional[QTreeWidgetItem] = None

        def _populate_level(parent_widget: QTreeWidget | QTreeWidgetItem, parent_key: str) -> None:
            nonlocal first_item
            raw_children = list(children_by_parent.get(parent_key, set()))
            ordered_children = order_tree_paths(raw_children, proj_cfg.component_order)
            for path in ordered_children:
                leaf_name = path.split("/")[-1]
                if path in group_paths and path not in snapshots:
                    g_item = QTreeWidgetItem(parent_widget, [f"{leaf_name}/", ""])
                    g_item.setData(0, PATH_ROLE, path)
                    g_item.setData(0, KIND_ROLE, "group")
                    font = g_item.font(0)
                    font.setBold(True)
                    g_item.setFont(0, font)
                    g_item.setForeground(0, QColor(TEXT_SUBTLE))
                    g_style = proj_cfg.group_styles.get(path, {})
                    g_icon_spec = str(g_style.get("icon", "") or "")
                    g_color = str(g_style.get("color", "") or "")
                    g_item.setData(0, COLOR_ROLE, g_color)
                    g_item.setData(0, ICON_ROLE, g_icon_spec)
                    g_item.setIcon(
                        0,
                        resolve_component_icon(
                            g_icon_spec,
                            g_color,
                            is_group=True,
                            project_root=self.active_project_root,
                            size=15,
                        ),
                    )
                    _populate_level(g_item, path)
                elif path in snapshots:
                    snap = snapshots[path]
                    item = QTreeWidgetItem(parent_widget, [leaf_name, snap.software])
                    item.setData(0, PATH_ROLE, path)
                    item.setData(0, KIND_ROLE, "component")
                    item.setData(0, COLOR_ROLE, snap.color)
                    item.setData(0, ICON_ROLE, snap.icon)
                    item.setIcon(0, self._resolve_component_tree_icon(path, snap))
                    item.setFont(1, self._mono_font)
                    item.setForeground(1, QColor(TEXT_DISABLED))
                    item.setToolTip(0, path)
                    if first_item is None or path == self.active_component_path:
                        first_item = item

        _populate_level(self.component_tree, "")

        self.component_tree.blockSignals(True)
        self.component_tree.expandAll()
        self.component_tree.blockSignals(False)
        self._apply_collapsed_groups()
        if self.comp_filter_edit.text().strip():
            self._filter_component_tree(self.comp_filter_edit.text())

        if first_item is not None:
            self.component_tree.setCurrentItem(first_item)
        else:
            self._clear_component_triad()
            self.open_project_overview()

    def _on_component_tree_drop_rejected(self, reason: str) -> None:
        if reason == "filtered":
            self.show_status_message("⚠ Clear the component filter to reorder components", level="warning")
        else:
            self.show_status_message(
                "⚠ Drop files on the Working, Repo Assets or Published list — the component tree only reorders",
                level="warning",
            )

    def _collapsed_groups_key(self) -> str:
        return f"collapsed_groups/{self.active_project_name}"

    def _apply_collapsed_groups(self) -> None:
        raw = self._recall_ui_value(self._collapsed_groups_key(), [])
        collapsed = {str(x) for x in (raw if isinstance(raw, list) else [raw] if raw else [])}
        if not collapsed:
            return
        self.component_tree.blockSignals(True)

        def _walk(item: QTreeWidgetItem) -> None:
            if item.data(0, KIND_ROLE) == "group" and str(item.data(0, PATH_ROLE) or "") in collapsed:
                item.setExpanded(False)
            for i in range(item.childCount()):
                _walk(item.child(i))

        for i in range(self.component_tree.topLevelItemCount()):
            _walk(self.component_tree.topLevelItem(i))
        self.component_tree.blockSignals(False)

    def _on_component_group_toggled(self, item: QTreeWidgetItem) -> None:
        if item.data(0, KIND_ROLE) != "group" or not self.active_project_name:
            return
        raw = self._recall_ui_value(self._collapsed_groups_key(), [])
        collapsed = {str(x) for x in (raw if isinstance(raw, list) else [raw] if raw else [])}
        path = str(item.data(0, PATH_ROLE) or "")
        if item.isExpanded():
            collapsed.discard(path)
        else:
            collapsed.add(path)
        self._remember_ui_value(self._collapsed_groups_key(), sorted(collapsed))

    _HISTORY_LABELS = {
        "COMPONENT_CREATED": "Component created",
        "COMPONENT_APPEARANCE_UPDATED": "Icon/color changed",
        "WORKING_VERSIONED": "Working {version_label}",
        "WORKING_INGESTED": "Ingested working {version_label}",
        "WORKING_DISCOVERED": "Found working {version_label} on disk",
        "WORKING_METADATA_UPDATED": "Edited working {version_label} metadata",
        "WORKING_VERSION_DELETED": "Deleted working {version_label}",
        "REPO_ASSET_CREATED": "New repo asset {asset_path}",
        "REPO_INGESTED": "Ingested {asset_path} {version_label}",
        "REPO_METADATA_UPDATED": "Edited {asset_path} metadata",
        "REPO_VERSION_DELETED": "Deleted {asset_path} {version_label}",
        "REPO_ASSET_DELETED": "Deleted repo asset {asset_path}",
        "DELIVERABLE_CREATED": "New deliverable {deliverable_path}",
        "FILE_PUBLISHED": "Published {deliverable_path} {version_label}",
        "FILE_PUBLISHED_ADDED": "Added files to {deliverable_path} {version_label}",
        "PUBLISHED_METADATA_UPDATED": "Edited {deliverable_path} {version_label} metadata",
        "PUBLISHED_VERSION_DELETED": "Deleted {deliverable_path} {version_label}",
        "DELIVERABLE_DELETED": "Deleted deliverable {deliverable_path}",
        "FILE_DERIVED": "Derived {output_rel} ({op_label})",
        "RESOLVE_LINK_UPDATED": "Resolve project link changed",
    }

    @classmethod
    def _describe_history_event(cls, event: str, payload: dict[str, Any]) -> str:
        fields = dict(payload)
        if "version_label" not in fields:
            ver = fields.get("version")
            fields["version_label"] = f"v{int(ver):03d}" if isinstance(ver, (int, float, str)) and str(ver).isdigit() else ""
        for key in ("asset_path", "deliverable_path"):
            fields.setdefault(key, "")
        template = cls._HISTORY_LABELS.get(event, event.replace("_", " ").capitalize())
        try:
            text = template.format(**fields)
        except (KeyError, ValueError, IndexError):
            text = template
        comment = str(payload.get("comment") or "").strip()
        if comment:
            text += f" — {comment[:60]}"
        return " ".join(text.split())

    def _on_history_toggled(self, checked: bool) -> None:
        self.history_toggle_btn.setText("History ▾" if checked else "History ▸")
        self.history_list.setVisible(checked)
        if checked:
            self._refresh_history_list()

    def _refresh_history_list(self) -> None:
        if not hasattr(self, "history_list") or not self.history_toggle_btn.isChecked():
            return
        self.history_list.clear()
        if not self.active_project_root or not self.active_component_path:
            return
        try:
            events = read_component_history(self.active_project_root, self.active_component_path, limit=40)
        except OSError as exc:
            self.history_list.addItem(f"Could not read history: {exc}")
            return
        if not events:
            self.history_list.addItem("No recorded history yet")
            return
        for evt in events:
            when = evt.ts.replace("T", " ")[:16]
            item = QListWidgetItem(f"{when}  {self._describe_history_event(evt.event, evt.payload)}")
            item.setToolTip(f"{evt.event}\n{json.dumps(evt.payload, indent=1)[:800]}")
            self.history_list.addItem(item)

    def _component_sample_file(self, comp_path: str, snap: ComponentSnapshot) -> Optional[Path]:
        if not self.active_project_root or not snap.working_versions:
            return None
        latest = snap.working_versions[-1]
        if not latest.primary_file:
            return None
        cand = self.active_project_root / comp_path / latest.primary_file
        return cand if cand.is_file() else None

    def _resolve_component_tree_icon(self, comp_path: str, snap: ComponentSnapshot) -> Any:
        prof = self.hub.get_software_profile(snap.software)
        sample_file = self._component_sample_file(comp_path, snap)
        return resolve_component_icon(
            snap.icon,
            snap.color,
            is_group=False,
            software_profile=prof,
            sample_file=sample_file,
            project_root=self.active_project_root,
            size=16,
        )

    def _update_breadcrumb_icon(self, snap: Optional[ComponentSnapshot]) -> None:
        if snap is not None and (snap.icon or snap.color):
            icon = self._resolve_component_tree_icon(snap.component_path, snap)
            if not icon.isNull():
                self.comp_breadcrumb_btn.setIcon(icon)
                return
        self.comp_breadcrumb_btn.setIcon(get_icon("folder", TEXT_MUTED, ICON_SM))

    def _find_group_tree_item(self, group_prefix: str) -> Optional[QTreeWidgetItem]:
        def _visit(item: QTreeWidgetItem) -> Optional[QTreeWidgetItem]:
            if item.data(0, KIND_ROLE) == "group" and item.data(0, PATH_ROLE) == group_prefix:
                return item
            for idx in range(item.childCount()):
                found = _visit(item.child(idx))
                if found is not None:
                    return found
            return None

        for i in range(self.component_tree.topLevelItemCount()):
            res = _visit(self.component_tree.topLevelItem(i))
            if res is not None:
                return res
        return None

    def _on_component_order_changed(self, ordered_paths: list[str]) -> None:
        if not self.active_project_root:
            return
        self.workspace.set_component_order(self.active_project_root, ordered_paths)
        self.show_status_message("✓ Saved component order")

    def _reset_component_order(self) -> None:
        if not self.active_project_root:
            return
        self.workspace.set_component_order(self.active_project_root, [])
        self._load_active_project()
        self.show_status_message("✓ Reset component order to A–Z")

    def _shortcut_move_component_up(self) -> None:
        self.component_tree.move_item_up()

    def _shortcut_move_component_down(self) -> None:
        self.component_tree.move_item_down()

    def _customize_component_appearance(self, comp_path: str) -> None:
        if not self.active_project_root or not comp_path:
            return
        snap = load_component_snapshot(self.active_project_root, comp_path)
        prof = self.hub.get_software_profile(snap.software)
        sample_file = self._component_sample_file(comp_path, snap)
        dlg = ComponentAppearanceDialog(
            self,
            display_name=comp_path.split("/")[-1],
            initial_icon=snap.icon,
            initial_color=snap.color,
            is_group=False,
            software_label=snap.software,
            software_profile=prof,
            sample_file=sample_file,
            project_root=self.active_project_root,
        )
        if dlg.exec() != ComponentAppearanceDialog.DialogCode.Accepted:
            return
        new_icon, new_color = dlg.get_values()
        updated = self.workspace.set_component_appearance(
            self.active_project_root,
            comp_path,
            icon=new_icon,
            color=new_color,
        )
        tree_item = self._find_component_tree_item(comp_path)
        if tree_item is not None:
            tree_item.setData(0, COLOR_ROLE, updated.color)
            tree_item.setData(0, ICON_ROLE, updated.icon)
            tree_item.setIcon(0, self._resolve_component_tree_icon(comp_path, updated))
            self.component_tree.viewport().update()
        if comp_path == self.active_component_path:
            self.active_snapshot = updated
            self._update_breadcrumb_icon(updated)
        self.show_status_message(f"✓ Updated appearance for '{comp_path}'")

    def _customize_group_appearance(self, group_prefix: str) -> None:
        if not self.active_project_root or not group_prefix:
            return
        proj_cfg = self.workspace.load_project_config(self.active_project_root)
        cur_style = proj_cfg.group_styles.get(group_prefix, {})
        dlg = ComponentAppearanceDialog(
            self,
            display_name=group_prefix.split("/")[-1],
            initial_icon=str(cur_style.get("icon", "") or ""),
            initial_color=str(cur_style.get("color", "") or ""),
            is_group=True,
            project_root=self.active_project_root,
        )
        if dlg.exec() != ComponentAppearanceDialog.DialogCode.Accepted:
            return
        new_icon, new_color = dlg.get_values()
        self.workspace.set_group_appearance(
            self.active_project_root,
            group_prefix,
            icon=new_icon,
            color=new_color,
        )
        tree_item = self._find_group_tree_item(group_prefix)
        if tree_item is not None:
            tree_item.setData(0, COLOR_ROLE, new_color)
            tree_item.setData(0, ICON_ROLE, new_icon)
            tree_item.setIcon(
                0,
                resolve_component_icon(
                    new_icon,
                    new_color,
                    is_group=True,
                    project_root=self.active_project_root,
                    size=15,
                ),
            )
            self.component_tree.viewport().update()
        self.show_status_message(f"✓ Updated appearance for group '{group_prefix}/'")

    def _filter_component_tree(self, text: str) -> None:
        needle = text.strip().lower()

        def _visit(item: QTreeWidgetItem) -> bool:
            kind = item.data(0, Qt.ItemDataRole.UserRole + 1)
            if kind == "component":
                comp_path = str(item.data(0, Qt.ItemDataRole.UserRole) or "").lower()
                sw = item.text(1).lower()
                visible = (not needle) or (needle in comp_path) or (needle in sw)
                item.setHidden(not visible)
                return visible
            any_child_visible = False
            for idx in range(item.childCount()):
                if _visit(item.child(idx)):
                    any_child_visible = True
            group_path = str(item.data(0, Qt.ItemDataRole.UserRole) or "").lower()
            visible = any_child_visible or (bool(needle) and needle in group_path)
            item.setHidden(not visible)
            if visible and needle:
                item.setExpanded(True)
            return visible

        for i in range(self.component_tree.topLevelItemCount()):
            _visit(self.component_tree.topLevelItem(i))
        self.component_tree.set_filter_active(bool(needle), text)

    def _filter_working_list(self, text: str) -> None:
        needle = text.strip().lower()
        for i in range(self.working_list.topLevelItemCount()):
            it = self.working_list.topLevelItem(i)
            hay = " ".join(it.text(c).lower() for c in range(4))
            it.setHidden(bool(needle) and needle not in hay)
        self.working_list.set_filter_active(bool(needle), text)

    def _filter_repo_asset_tree(self, text: str) -> None:
        needle = text.strip().lower()

        def _visit(item: QTreeWidgetItem) -> bool:
            kind = item.data(0, Qt.ItemDataRole.UserRole + 1)
            if kind == "repo_asset":
                apath = str(item.data(0, Qt.ItemDataRole.UserRole) or "").lower()
                visible = (not needle) or (needle in apath) or (needle in item.text(0).lower())
                item.setHidden(not visible)
                return visible
            any_child = False
            for idx in range(item.childCount()):
                if _visit(item.child(idx)):
                    any_child = True
            gpath = str(item.data(0, Qt.ItemDataRole.UserRole) or "").lower()
            visible = any_child or (bool(needle) and needle in gpath)
            item.setHidden(not visible)
            if visible and needle:
                item.setExpanded(True)
            return visible

        for i in range(self.repo_asset_tree.topLevelItemCount()):
            _visit(self.repo_asset_tree.topLevelItem(i))
        self.repo_asset_tree.set_filter_active(bool(needle), text)

    def _filter_published_deliverable_tree(self, text: str) -> None:
        needle = text.strip().lower()

        def _visit(item: QTreeWidgetItem) -> bool:
            kind = item.data(0, Qt.ItemDataRole.UserRole + 1)
            if kind == "deliverable":
                dpath = str(item.data(0, Qt.ItemDataRole.UserRole) or "").lower()
                visible = (not needle) or (needle in dpath) or (needle in item.text(0).lower())
                item.setHidden(not visible)
                return visible
            any_child = False
            for idx in range(item.childCount()):
                if _visit(item.child(idx)):
                    any_child = True
            gpath = str(item.data(0, Qt.ItemDataRole.UserRole) or "").lower()
            visible = any_child or (bool(needle) and needle in gpath)
            item.setHidden(not visible)
            if visible and needle:
                item.setExpanded(True)
            return visible

        for i in range(self.published_deliverable_tree.topLevelItemCount()):
            _visit(self.published_deliverable_tree.topLevelItem(i))
        self.published_deliverable_tree.set_filter_active(bool(needle), text)

    def _open_active_component_folder(self) -> None:
        if self.active_project_root and self.active_component_path:
            _open_folder_in_os(self.active_project_root / self.active_component_path)
        elif self.active_project_root:
            _open_folder_in_os(self.active_project_root)

    def _copy_active_component_path(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(str(self.active_project_root / self.active_component_path))
            self.show_status_message("✓ Copied component path")

    def _populate_group_overview(self, group_prefix: str) -> None:
        self.group_title_label.setText(f"{group_prefix}/")
        self.group_children_list.clear()
        if not self.active_project_root:
            return
        prefix_slash = f"{group_prefix}/"
        for comp in discover_project_components(self.active_project_root):
            if comp.startswith(prefix_slash):
                snap = load_component_snapshot(self.active_project_root, comp)
                rel = comp[len(prefix_slash) :]
                it = QListWidgetItem(f"{rel}   [{snap.software}]")
                it.setData(Qt.ItemDataRole.UserRole, comp)
                self.group_children_list.addItem(it)

    def _on_component_tree_item_clicked(self, item: Optional[QTreeWidgetItem], _col: int) -> None:
        if self.workspace_stack.currentIndex() == 2 and item is not None:
            self._on_component_tree_selected(item, None)

    def _on_component_tree_selected(self, current: Optional[QTreeWidgetItem], prev: Optional[QTreeWidgetItem]) -> None:
        if current is None or self.active_project_root is None:
            return
        self._flush_pending_metadata_if_autosave()
        if prev is not None and not self._confirm_discard_or_save_dirty_metadata():
            self.component_tree.blockSignals(True)
            self.component_tree.setCurrentItem(prev)
            self.component_tree.blockSignals(False)
            return
        self.project_overview_nav_btn.setChecked(False)
        kind = current.data(0, Qt.ItemDataRole.UserRole + 1)
        if kind == "group":
            self._selected_group_prefix = str(current.data(0, Qt.ItemDataRole.UserRole) or "")
            self._selected_repo_category = ""
            self._selected_deliv_category = ""
            self._populate_group_overview(self._selected_group_prefix)
            self.workspace_stack.setCurrentIndex(1)
            self._sync_inspector_to_active_tab()
            return
        comp_path = current.data(0, Qt.ItemDataRole.UserRole)
        if not comp_path:
            return
        self._selected_group_prefix = ""
        self._selected_repo_category = ""
        self._selected_deliv_category = ""
        self.workspace_stack.setCurrentIndex(0)
        if str(comp_path) != self.active_component_path:
            # A filter typed for the previous component would show a confusing "No matches" here
            for edit in (self.working_filter_edit, self.repo_filter_edit, self.pub_filter_edit):
                if edit.text():
                    edit.blockSignals(True)
                    edit.clear()
                    edit.blockSignals(False)
        self.active_component_path = str(comp_path)
        if self.active_project_name:
            self._remember_ui_value(f"last_component/{self.active_project_name}", self.active_component_path)
        full_path = self.active_project_root / self.active_component_path
        self.comp_breadcrumb_btn.setText(self.active_component_path.replace("/", " / "))
        self.comp_breadcrumb_btn.setToolTip(f"{full_path}\nClick to open in OS Explorer")
        self._refresh_component_triad()

    def _refresh_component_triad(self) -> None:
        self._refresh_component_triad_impl()
        self._notify_send_browser_dirty()
        self._update_version_up_label()
        self._refresh_history_list()

    def _refresh_component_triad_impl(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        snap = load_component_snapshot(self.active_project_root, self.active_component_path)
        self.active_snapshot = snap
        self.comp_breadcrumb_btn.setText(self.active_component_path.replace("/", " / "))
        self._update_breadcrumb_icon(snap)

        self.insp_software_combo.blockSignals(True)
        sw_idx = self.insp_software_combo.findData(snap.software)
        if sw_idx >= 0:
            self.insp_software_combo.setCurrentIndex(sw_idx)
        else:
            self.insp_software_combo.setCurrentText(snap.software)
        self.insp_software_combo.blockSignals(False)
        self._update_software_exe_hint(snap.software)
        self._sync_software_action_visibility(snap.software)
        self._refresh_resolve_project_banner()
        if snap.software == "resolve":
            self.working_vup_btn.setText("Save Version")
            self.working_vup_btn.setToolTip("Export the Resolve project as .drp into the next working/vNNN/ (Ctrl+U)")
            self.working_list.set_empty_placeholder(
                "No saved versions yet",
                "Click 'Open in Resolve' above, then 'Save Version' — or drop a .drp file here",
            )
        else:
            self.working_vup_btn.setText("Version Up")
            self.working_vup_btn.setToolTip("Create next working/vNNN/ from the selected version (Ctrl+U)")
            self.working_list.set_empty_placeholder(
                "No working versions yet",
                "Click 'Version Up' or drop project files/folders here",
            )

        # Populate Working tab (multi-column)
        prev_working_ver = self._selected_working_version()
        self.working_list.blockSignals(True)
        self.working_list.clear()
        self.working_list.setIconSize(QSize(32, 20) if self.hub.config.show_inline_thumbnails else QSize(16, 16))
        latest_w_ver = max((w.version for w in snap.working_versions), default=0)
        selected_w_item: Optional[QTreeWidgetItem] = None
        for w in reversed(snap.working_versions):
            primary_abs = self.active_project_root / self.active_component_path / w.primary_file
            is_locked = primary_abs.is_file() and not os.access(primary_abs, os.W_OK)
            is_latest = w.version == latest_w_ver
            latest_badge = " ★" if is_latest else ""
            note_txt = w.comment
            if w.tags:
                note_txt = f"{note_txt}  [{', '.join(w.tags)}]" if note_txt else f"[{', '.join(w.tags)}]"
            item = QTreeWidgetItem(
                self.working_list,
                [
                    f"{w.version_label}{latest_badge}",
                    Path(w.primary_file).name if w.primary_file else "—",
                    _format_timestamp(w.created_at),
                    note_txt,
                ],
            )
            if is_locked:
                item.setIcon(0, get_icon("lock", TEXT_MUTED, ICON_SM))
            item.setData(0, Qt.ItemDataRole.UserRole, w.version)
            item.setFont(0, self._mono_font)
            item.setForeground(0, QColor(INFO if is_latest else TEXT_BRIGHT))
            item.setForeground(2, QColor(TEXT_FAINT))
            item.setForeground(3, QColor(TEXT_SUBTLE))
            item.setToolTip(0, f"{w.folder_rel}/{Path(w.primary_file).name}")
            if w.primary_file:
                self._request_row_thumbnail(
                    self.working_list,
                    item,
                    1,
                    primary_abs,
                    custom_thumb_rel=str(w.custom.get("thumbnail") or ""),
                )
            if selected_w_item is None or w.version == prev_working_ver:
                selected_w_item = item
        self.working_list.blockSignals(False)
        if selected_w_item is not None:
            self.working_list.setCurrentItem(selected_w_item)
        if self.working_filter_edit.text().strip():
            self._filter_working_list(self.working_filter_edit.text())
        self.triad_tabs.setTabText(0, f"Working ({len(snap.working_versions)})")

        # Populate Repo Assets tab (nested categories)
        self.repo_asset_tree.blockSignals(True)
        self.repo_asset_tree.clear()
        repo_groups: dict[str, QTreeWidgetItem] = {}
        first_asset_item: Optional[QTreeWidgetItem] = None
        for apath, asset in sorted(snap.repo_assets.items()):
            parent_node, leaf_name = self._build_nested_tree_parent(
                self.repo_asset_tree, apath, repo_groups, "repo_category"
            )
            used_str = f"{len(asset.used_by_working_versions)}w" if asset.used_by_working_versions else "—"
            aitem = QTreeWidgetItem(parent_node, [leaf_name, f"{len(asset.versions)}v", used_str])
            aitem.setData(0, Qt.ItemDataRole.UserRole, apath)
            aitem.setData(0, Qt.ItemDataRole.UserRole + 1, "repo_asset")
            aitem.setFont(1, self._mono_font)
            aitem.setForeground(1, QColor(TEXT_FAINT))
            aitem.setForeground(2, QColor(TEXT_FAINT))
            aitem.setToolTip(0, f"repo/{apath}/")
            if first_asset_item is None or apath == self.selected_repo_asset_path:
                first_asset_item = aitem
        self.repo_asset_tree.expandAll()
        self.repo_asset_tree.blockSignals(False)
        if self.repo_filter_edit.text().strip():
            self._filter_repo_asset_tree(self.repo_filter_edit.text())
        self.triad_tabs.setTabText(1, f"Repo Assets ({len(snap.repo_assets)})")
        if first_asset_item is not None:
            # Select without the signal, then run the handler exactly once
            self.repo_asset_tree.blockSignals(True)
            self.repo_asset_tree.setCurrentItem(first_asset_item)
            self.repo_asset_tree.blockSignals(False)
            self._on_repo_asset_selected(first_asset_item, None)
        else:
            self.selected_repo_asset_path = ""
            self.repo_ver_header.setText("Versions in repo/")
            self.repo_version_list.clear()

        # Populate Published tab (named deliverables + legacy)
        self.published_deliverable_tree.blockSignals(True)
        self.published_deliverable_tree.clear()
        deliv_groups: dict[str, QTreeWidgetItem] = {}
        first_deliv_item: Optional[QTreeWidgetItem] = None
        total_pub_releases = 0
        for dpath, deliv in sorted(snap.published_deliverables.items()):
            total_pub_releases += len(deliv.versions)
            parent_node, leaf_name = self._build_nested_tree_parent(
                self.published_deliverable_tree, dpath, deliv_groups, "deliv_category"
            )
            ditem = QTreeWidgetItem(parent_node, [leaf_name, f"{len(deliv.versions)}v"])
            ditem.setData(0, Qt.ItemDataRole.UserRole, dpath)
            ditem.setData(0, Qt.ItemDataRole.UserRole + 1, "deliverable")
            ditem.setFont(1, self._mono_font)
            ditem.setForeground(1, QColor(TEXT_FAINT))
            ditem.setToolTip(0, f"published/{dpath}/")
            if first_deliv_item is None or dpath == self.selected_deliverable_path:
                first_deliv_item = ditem
        if snap.published_versions:
            total_pub_releases += len(snap.published_versions)
            litem = QTreeWidgetItem(self.published_deliverable_tree, ["(legacy)", f"{len(snap.published_versions)}v"])
            litem.setData(0, Qt.ItemDataRole.UserRole, "__legacy__")
            litem.setData(0, Qt.ItemDataRole.UserRole + 1, "deliverable")
            litem.setFont(1, self._mono_font)
            litem.setForeground(1, QColor(TEXT_FAINT))
            if first_deliv_item is None or self.selected_deliverable_path == "__legacy__":
                first_deliv_item = litem
        self.published_deliverable_tree.expandAll()
        self.published_deliverable_tree.blockSignals(False)
        if self.pub_filter_edit.text().strip():
            self._filter_published_deliverable_tree(self.pub_filter_edit.text())

        self.triad_tabs.setTabText(2, f"Published ({total_pub_releases})")
        if first_deliv_item is not None:
            # Select without the signal, then run the handler exactly once
            self.published_deliverable_tree.blockSignals(True)
            self.published_deliverable_tree.setCurrentItem(first_deliv_item)
            self.published_deliverable_tree.blockSignals(False)
            self._on_published_deliverable_selected(first_deliv_item, None)
        else:
            self.selected_deliverable_path = ""
            self.published_version_tree.clear()
            self.pub_ver_header.setText("Releases in published/")

        self._sync_inspector_to_active_tab()

    def _on_triad_tab_changed(self, idx: int) -> None:
        self._flush_pending_metadata_if_autosave()
        if idx != self._last_triad_tab_idx and not self._confirm_discard_or_save_dirty_metadata():
            self.triad_tabs.blockSignals(True)
            self.triad_tabs.setCurrentIndex(self._last_triad_tab_idx)
            self.triad_tabs.blockSignals(False)
            return
        self._remember_ui_value("last_triad_tab", idx)
        self._last_triad_tab_idx = idx
        self._sync_inspector_to_active_tab()

    def _on_repo_asset_selected(self, current: Optional[QTreeWidgetItem], prev: Optional[QTreeWidgetItem]) -> None:
        if current is None or self.active_snapshot is None:
            return
        self._flush_pending_metadata_if_autosave()
        if prev is not None and prev is not current and not self._confirm_discard_or_save_dirty_metadata():
            self.repo_asset_tree.blockSignals(True)
            self.repo_asset_tree.setCurrentItem(prev)
            self.repo_asset_tree.blockSignals(False)
            return
        if current.data(0, Qt.ItemDataRole.UserRole + 1) == "repo_category":
            cat = str(current.data(0, Qt.ItemDataRole.UserRole) or "")
            self.selected_repo_asset_path = ""
            self._selected_repo_category = cat
            self.repo_version_list.blockSignals(True)
            self.repo_version_list.clear()
            self.repo_version_list.blockSignals(False)
            self.repo_ver_header.setText(f"Category: {cat}/")
            self._sync_inspector_to_active_tab()
            return
        apath = str(current.data(0, Qt.ItemDataRole.UserRole) or "")
        if not apath:
            return
        self._selected_repo_category = ""
        self.selected_repo_asset_path = apath
        asset = self.active_snapshot.repo_assets.get(apath)
        self.repo_version_list.blockSignals(True)
        self.repo_version_list.clear()
        if not asset:
            self.repo_version_list.blockSignals(False)
            self._sync_inspector_to_active_tab()
            return
        self.repo_ver_header.setText(f"Versions in repo/{apath}/")
        self.repo_version_list.setIconSize(
            QSize(32, 20) if self.hub.config.show_inline_thumbnails else QSize(16, 16)
        )
        asset_thumb_rel = str(asset.custom.get("thumbnail") or "")
        for rv in reversed(asset.versions):
            primary_tf = rv.files[0] if rv.files else None
            size_txt = _format_size(primary_tf.size_bytes) if primary_tf else "—"
            fname = Path(rv.primary_file).name if rv.primary_file else "—"
            item = QTreeWidgetItem(
                self.repo_version_list,
                [rv.version_label, fname, size_txt, rv.comment],
            )
            item.setData(0, Qt.ItemDataRole.UserRole, rv.version)
            item.setFont(0, self._mono_font)
            item.setFont(2, self._mono_font)
            item.setForeground(2, QColor(TEXT_FAINT))
            item.setForeground(3, QColor(TEXT_SUBTLE))
            self.repo_version_list.addTopLevelItem(item)
            if rv.primary_file and self.active_project_root and self.active_component_path:
                self._request_row_thumbnail(
                    self.repo_version_list,
                    item,
                    1,
                    self.active_project_root / self.active_component_path / rv.primary_file,
                    custom_thumb_rel=asset_thumb_rel,
                )
        self.repo_version_list.blockSignals(False)
        if self.repo_version_list.count() > 0:
            self.repo_version_list.setCurrentRow(0)
        self._sync_inspector_to_active_tab()

    def _on_repo_version_selected(self, current: Optional[QTreeWidgetItem], prev: Optional[QTreeWidgetItem]) -> None:
        self._flush_pending_metadata_if_autosave()
        if prev is not None and prev is not current and not self._confirm_discard_or_save_dirty_metadata():
            self.repo_version_list.blockSignals(True)
            self.repo_version_list.setCurrentItem(prev)
            self.repo_version_list.blockSignals(False)
            return
        self._sync_inspector_to_active_tab()

    def _on_working_version_selected(self, current: Optional[QTreeWidgetItem], prev: Optional[QTreeWidgetItem]) -> None:
        self._flush_pending_metadata_if_autosave()
        if prev is not None and prev is not current and not self._confirm_discard_or_save_dirty_metadata():
            self.working_list.blockSignals(True)
            self.working_list.setCurrentItem(prev)
            self.working_list.blockSignals(False)
            return
        self._update_version_up_label()
        self._sync_inspector_to_active_tab()

    def _update_version_up_label(self) -> None:
        """'Version Up' branches from the selected version — say so when that isn't the latest."""
        snap = self.active_snapshot
        if snap is None or snap.software == "resolve":
            return
        sel = self._selected_working_version()
        latest = max((w.version for w in snap.working_versions), default=0)
        if sel is not None and latest and sel != latest:
            self.working_vup_btn.setText(f"Version Up from v{sel:03d}")
        else:
            self.working_vup_btn.setText("Version Up")

    def _on_published_deliverable_selected(
        self, current: Optional[QTreeWidgetItem], prev: Optional[QTreeWidgetItem]
    ) -> None:
        if current is None or self.active_snapshot is None:
            return
        self._flush_pending_metadata_if_autosave()
        if prev is not None and prev is not current and not self._confirm_discard_or_save_dirty_metadata():
            self.published_deliverable_tree.blockSignals(True)
            self.published_deliverable_tree.setCurrentItem(prev)
            self.published_deliverable_tree.blockSignals(False)
            return
        if current.data(0, Qt.ItemDataRole.UserRole + 1) == "deliv_category":
            cat = str(current.data(0, Qt.ItemDataRole.UserRole) or "")
            self.selected_deliverable_path = ""
            self._selected_deliv_category = cat
            self.published_version_tree.blockSignals(True)
            self.published_version_tree.clear()
            self.published_version_tree.blockSignals(False)
            self.pub_ver_header.setText(f"Category: {cat}/")
            self._sync_inspector_to_active_tab()
            return
        self._selected_deliv_category = ""
        self.published_version_tree.blockSignals(True)
        self.published_version_tree.clear()
        dpath = str(current.data(0, Qt.ItemDataRole.UserRole) or "")
        self.selected_deliverable_path = dpath
        if dpath == "__legacy__":
            versions = self.active_snapshot.published_versions
            self.pub_ver_header.setText("Legacy Releases in published/")
        else:
            deliv = self.active_snapshot.published_deliverables.get(dpath)
            if not deliv:
                self.published_version_tree.blockSignals(False)
                self._sync_inspector_to_active_tab()
                return
            versions = deliv.versions
            self.pub_ver_header.setText(f"Releases in published/{dpath}/")

        self.published_version_tree.setIconSize(
            QSize(32, 20) if self.hub.config.show_inline_thumbnails else QSize(16, 16)
        )
        first_ver_item: Optional[QTreeWidgetItem] = None
        for pv in reversed(versions):
            ftypes = sorted({(tf.file_type or Path(tf.rel_path).suffix.lstrip(".")).upper() for tf in pv.files if tf.rel_path})
            type_badges = ", ".join(ftypes) if ftypes else "EMPTY"
            src_str = f"← working/v{pv.source_working_version:03d}" if pv.source_working_version else ""
            ver_item = QTreeWidgetItem(
                self.published_version_tree,
                [f"{pv.version_label}/ ({len(pv.files)} file{'s' if len(pv.files) != 1 else ''})", type_badges, src_str, pv.comment],
            )
            ver_item.setData(0, Qt.ItemDataRole.UserRole, ("version", dpath, pv.version))
            ver_item.setForeground(1, QColor(INFO))
            ver_item.setForeground(2, QColor(TEXT_FAINT))
            ver_item.setForeground(3, QColor(TEXT_SUBTLE))
            pv_thumb_rel = str(pv.custom.get("thumbnail") or "")
            pv_primary_rel = pv.primary_file or (pv.files[0].rel_path if pv.files else "")
            if pv_primary_rel and self.active_project_root and self.active_component_path:
                self._request_row_thumbnail(
                    self.published_version_tree,
                    ver_item,
                    0,
                    self.active_project_root / self.active_component_path / pv_primary_rel,
                    custom_thumb_rel=pv_thumb_rel,
                )
            if first_ver_item is None:
                first_ver_item = ver_item
            for tf in pv.files:
                ftype = (tf.file_type or Path(tf.rel_path).suffix.lstrip(".")).upper()
                child = QTreeWidgetItem(
                    ver_item,
                    [Path(tf.rel_path).name, ftype, _format_size(tf.size_bytes), tf.output_label],
                )
                child.setData(0, Qt.ItemDataRole.UserRole, ("file", dpath, pv.version, tf.rel_path))
                child.setFont(2, self._mono_font)
                child.setForeground(1, QColor(TEXT_FAINT))
                child.setForeground(2, QColor(TEXT_FAINT))
                if tf.rel_path and self.active_project_root and self.active_component_path:
                    self._request_row_thumbnail(
                        self.published_version_tree,
                        child,
                        0,
                        self.active_project_root / self.active_component_path / tf.rel_path,
                        custom_thumb_rel=pv_thumb_rel,
                    )
        self.published_version_tree.expandAll()
        self.published_version_tree.blockSignals(False)
        if first_ver_item is not None:
            self.published_version_tree.setCurrentItem(first_ver_item)
        self._sync_inspector_to_active_tab()

    def _on_published_version_selected(
        self, current: Optional[QTreeWidgetItem], prev: Optional[QTreeWidgetItem]
    ) -> None:
        self._flush_pending_metadata_if_autosave()
        if prev is not None and prev is not current and not self._confirm_discard_or_save_dirty_metadata():
            self.published_version_tree.blockSignals(True)
            self.published_version_tree.setCurrentItem(prev)
            self.published_version_tree.blockSignals(False)
            return
        self._sync_inspector_to_active_tab()

    # ---------------- Inline Row Thumbnails ----------------

    def _toggle_inline_thumbnails(self, checked: bool) -> None:
        self.hub.config.show_inline_thumbnails = bool(checked)
        self.hub.save_config()
        self._refresh_inline_thumbnails_for_active_component()

    def _refresh_inline_thumbnails_for_active_component(self) -> None:
        self._inline_thumb_targets.clear()
        if self.active_project_root and self.active_component_path:
            self._refresh_component_triad_impl()
        else:
            for tree_w in (self.working_list, self.repo_version_list, self.published_version_tree):
                tree_w.setIconSize(
                    QSize(32, 20) if self.hub.config.show_inline_thumbnails else QSize(16, 16)
                )

    def _request_row_thumbnail(
        self,
        tree: QTreeWidget,
        item: QTreeWidgetItem,
        col: int,
        abs_path: Path,
        *,
        custom_thumb_rel: str = "",
    ) -> None:
        if not self.hub.config.show_inline_thumbnails:
            return
        custom_thumb: Optional[Path] = None
        if custom_thumb_rel and self.active_project_root and self.active_component_path:
            custom_thumb = resolve_custom_thumbnail(
                self.active_project_root, self.active_component_path, custom_thumb_rel
            )

        req_key, hit = self.thumbnail_service.request_preview(
            abs_path,
            bucket="row",
            target_size=(64, 40),
            custom_thumb_path=custom_thumb,
            is_remote_only=self._is_vault_remote_only(abs_path),
        )
        if hit is not None:
            pix, _meta = hit
            if pix is not None and not pix.isNull():
                item.setIcon(col, QIcon(pix))
            return
        self._inline_thumb_targets.setdefault(req_key, []).append((tree, item, col))

    def _on_inline_thumbnail_ready(self, req_key: str, pix: object, _meta: object) -> None:
        targets = self._inline_thumb_targets.pop(req_key, [])
        if not targets or not self.hub.config.show_inline_thumbnails:
            return
        if not isinstance(pix, QPixmap) or pix.isNull():
            return
        icon = QIcon(pix)
        for tree, item, col in targets:
            if qt_is_valid(tree) and qt_is_valid(item) and item.treeWidget() is tree:
                item.setIcon(col, icon)

    def open_new_project_wizard(self) -> None:
        dlg = NewProjectWizardDialog(self, self.hub, self.workspace)
        if dlg.exec() == NewProjectWizardDialog.DialogCode.Accepted and dlg.created_project_name:
            self.active_project_name = dlg.created_project_name
            self.active_component_path = ""
            self.refresh_all()
            self.show_status_message(f"✓ Created project '{dlg.created_project_name}'")

    def _settings_fingerprint(self) -> str:
        """Cheap fingerprint of hub config + template files, to skip a full refresh when nothing changed."""
        parts = [json.dumps(self.hub.config.to_dict(), sort_keys=True, default=str)]
        root = getattr(self.hub.template_manager, "templates_root", None)
        if root is not None and Path(root).is_dir():
            stats = [(str(f), f.stat().st_mtime_ns) for f in Path(root).rglob("*") if f.is_file()]
            parts.append(json.dumps(sorted(stats)))
        return "\n".join(parts)

    def _refresh_if_settings_changed(self, before: str) -> None:
        if self._settings_fingerprint() != before:
            self.refresh_all()

    def open_software_settings_dialog(self) -> None:
        before = self._settings_fingerprint()
        dlg = SoftwareSettingsDialog(self, self.hub)
        dlg.exec()
        self._refresh_if_settings_changed(before)

    def open_integrations_manager_dialog(self, initial_dcc: str = "") -> None:
        dlg = IntegrationsManagerDialog(
            self,
            self.hub,
            initial_dcc=initial_dcc,
            allow_resolve_studio_api=(QApplication.platformName() != "offscreen"),
        )
        dlg.exec()
        self._reports_cache = None  # integrations may have changed: re-probe on the next poll
        self._request_dcc_status_refresh(force_reports=True)

    def open_template_manager_dialog(self, initial_tab: int = 0) -> None:
        dlg = TemplateManagerDialog(
            self,
            self.hub,
            active_project_root=self.active_project_root,
            active_component_path=self.active_component_path,
            initial_tab=initial_tab,
        )
        before = self._settings_fingerprint()
        dlg.exec()
        self._refresh_if_settings_changed(before)

    def _unarchive_active_project(self) -> None:
        if not self.active_project_name:
            return
        entry = self.hub.unarchive_project(self.active_project_name)
        self.hub.set_last_active_project(entry.name)
        self.refresh_all()
        self.show_status_message(f"✓ Restored '{entry.name}' to Active projects")

    def open_projects_and_vault_dialog(self, expand_storage: bool = False) -> None:
        before = self.hub.get_project(self.active_project_name) if self.active_project_name else None
        was_archived = bool(before is not None and before.archived)
        dlg = ProjectAndVaultManagerDialog(self, self.hub, self.sync, expand_storage=expand_storage)
        dlg.exec()
        if dlg.selected_project_name:
            self.active_project_name = dlg.selected_project_name
            self.active_component_path = ""
        elif self.active_project_name:
            cur = self.hub.get_project(self.active_project_name)
            # Leave the project only if it was deleted, or archived during this dialog session.
            # An archived project the user was already viewing stays open.
            if cur is None or (cur.archived and not was_archived):
                self.active_project_name = ""
                self.active_component_path = ""
        self.refresh_all()

    def open_credits_dialog(self) -> None:
        if not self.active_project_root:
            return
        project_root, project_name = self.active_project_root, self.active_project_name

        def _show(rows: Any) -> None:
            CreditsReportDialog(self, project_name, rows).exec()

        self._run_long_op(
            lambda: self.workspace.generate_credits_report(project_root),
            _show,
            busy="Building credits report…",
            error_title="Credits Report Failed",
        )

    # ---------------- Project Overview (Health, Activity & Storage) ----------------

    def open_project_overview(self, initial_tab: Optional[int] = None) -> None:
        """Switches the center workspace to Project Overview and refreshes the project scan."""
        if not self.active_project_root:
            self.project_overview_nav_btn.setChecked(False)
            return
        self.central_stack.setCurrentIndex(1)
        self.workspace_stack.setCurrentIndex(2)
        self.project_overview_nav_btn.setChecked(True)
        if initial_tab is not None and 0 <= initial_tab < self.project_overview_widget.tabs.count():
            self.project_overview_widget.tabs.setCurrentIndex(initial_tab)
        self.project_overview_widget.load_project(self.active_project_root, self.active_project_name)

    def _jump_to_component_from_overview(self, component_path: str) -> None:
        if not component_path:
            return
        self._jump_to_target_from_overview(component_path, "", "", 0)

    def _jump_to_target_from_overview(
        self,
        component_path: str,
        triad_type: str,
        asset_path: str,
        version: int,
    ) -> None:
        if not self.active_project_root:
            return
        kind_map = {
            "working": SearchHitKind.WORKING,
            "repo": SearchHitKind.REPO_ASSET,
            "published": SearchHitKind.PUBLISHED,
        }
        kind = kind_map.get(triad_type, SearchHitKind.COMPONENT)
        hit = SearchHit(
            kind=kind,
            title=component_path,
            subtitle="",
            badge="",
            project_name=self.active_project_name,
            project_root=self.active_project_root,
            component_path=component_path,
            triad_type=triad_type,
            asset_path=asset_path,
            version=version,
        )
        self.navigate_to_search_hit(hit)
        self.workspace_stack.setCurrentIndex(0)
        self.project_overview_nav_btn.setChecked(False)

    # ---------------- Command Palette & Cross-Project Asset Crate ----------------

    def _build_palette_actions(self) -> tuple[list[SearchHit], dict[str, Callable[[], Any]]]:
        hits: list[SearchHit] = []
        callbacks: dict[str, Callable[[], Any]] = {}

        for idx, (keys, desc, cb) in enumerate(self._shortcut_table()):
            if keys == "Ctrl+K":
                continue
            aid = f"shortcut:{idx}:{keys}"
            callbacks[aid] = cb
            hits.append(
                SearchHit(
                    kind=SearchHitKind.ACTION,
                    title=desc.rstrip("…"),
                    subtitle=f"Shortcut ({keys})",
                    badge="Action",
                    action_id=aid,
                    shortcut=keys,
                )
            )

        extra_actions: list[tuple[str, str, str, Callable[[], Any]]] = [
            ("menu:overview_health", "Project Overview: Health & Readiness", "Inspect component publish readiness & license issues", lambda: self.open_project_overview(initial_tab=0)),
            ("menu:overview_activity", "Project Overview: Activity Timeline", "Browse chronological activity across all components", lambda: self.open_project_overview(initial_tab=1)),
            ("menu:overview_storage", "Project Overview: Storage Analyzer", "Inspect disk usage per triad & largest version folders", lambda: self.open_project_overview(initial_tab=2)),
            ("menu:credits", "Credits Report & License Audit", "Open project attribution report", self.open_credits_dialog),
            ("menu:templates", "3-Tier Templates Manager", "Manage project & task templates", lambda: self.open_template_manager_dialog(initial_tab=0)),
            ("menu:seeds", "Software Seed Templates", "Manage scoped seed versions", lambda: self.open_template_manager_dialog(initial_tab=2)),
            ("menu:software", "Software Profiles", "Configure executables & version-up rules", self.open_software_settings_dialog),
            ("menu:integrations", "DCC Integrations Manager", "Install/diagnose REAPER, Resolve & FilmCraft bridges", lambda: self.open_integrations_manager_dialog("")),
            ("menu:fast_drop", "Toggle Fast Drop Mode", "Auto-ingest/publish dropped files without prompts", self._toggle_fast_drop),
            ("menu:open_proj", "Open Active Project Folder", "Reveal current project root in OS Explorer", lambda: self.active_project_root and open_folder_in_os(self.active_project_root)),
            ("menu:open_comp", "Open Active Component Folder", "Reveal active component in OS Explorer", self._open_active_component_folder),
        ]
        for aid, title, subtitle, cb in extra_actions:
            callbacks[aid] = cb
            hits.append(
                SearchHit(
                    kind=SearchHitKind.ACTION,
                    title=title,
                    subtitle=subtitle,
                    badge="Action",
                    action_id=aid,
                )
            )
        return hits, callbacks

    def _open_palette_dialog(self, *, initial_preset: str, initial_scope: str) -> None:
        actions, callbacks = self._build_palette_actions()
        self._palette_action_callbacks = callbacks
        if self._command_palette_dlg is None or not qt_is_valid(self._command_palette_dlg):
            self._command_palette_dlg = CommandPaletteDialog(
                self,
                self.hub,
                self.workspace,
                active_project=self.active_project_name,
                active_project_root=self.active_project_root,
                active_component=self.active_component_path,
                actions=actions,
                thumbnail_service=self.thumbnail_service,
                initial_preset=initial_preset,
                initial_scope=initial_scope,
                on_navigate=self.navigate_to_search_hit,
                on_asset_pulled=self._on_crate_asset_pulled,
            )
        else:
            self._command_palette_dlg.refresh_context(
                active_project=self.active_project_name,
                active_project_root=self.active_project_root,
                active_component=self.active_component_path,
                actions=actions,
                initial_preset=initial_preset,
                initial_scope=initial_scope,
            )
        self._command_palette_dlg.show()
        self._command_palette_dlg.raise_()
        self._command_palette_dlg.activateWindow()

    def open_command_palette(self) -> None:
        """Opens the Ctrl+K Command Palette & Cross-Project Search dialog."""
        self._open_palette_dialog(initial_preset="all", initial_scope="all")

    def open_asset_crate(self) -> None:
        """Opens the Cross-Project Asset Crate (repo assets from other projects by default)."""
        local_count = sum(
            1
            for entry in self.hub.list_projects(include_archived=False)
            if entry.local_path and (Path(entry.local_path) / ".obol").is_dir()
        )
        scope = "other" if local_count > 1 else "all"
        self._open_palette_dialog(initial_preset="repo", initial_scope=scope)

    def _on_crate_asset_pulled(self, result: CratePullResult) -> None:
        if (
            self.active_project_root == result.target_project_root
            and self.active_component_path == result.target_component_path
        ):
            self._refresh_component_triad()
        self.show_status_message(
            f"✓ Pulled '{result.asset.asset_path}' v{result.bundle.version:03d} from {result.source_project_name}"
        )

    @staticmethod
    def _find_tree_item_by_role(
        tree: QTreeWidget,
        role_val: Any,
        *,
        kind_tag: str = "",
    ) -> Optional[QTreeWidgetItem]:
        def _visit(it: QTreeWidgetItem) -> Optional[QTreeWidgetItem]:
            matches_val = it.data(0, Qt.ItemDataRole.UserRole) == role_val
            matches_kind = not kind_tag or it.data(0, Qt.ItemDataRole.UserRole + 1) == kind_tag
            if matches_val and matches_kind:
                return it
            for idx in range(it.childCount()):
                res = _visit(it.child(idx))
                if res is not None:
                    return res
            return None

        for i in range(tree.topLevelItemCount()):
            res = _visit(tree.topLevelItem(i))
            if res is not None:
                return res
        return None

    def navigate_to_search_hit(self, hit: SearchHit) -> bool:
        """Executes an action hit or jumps across projects/components/tabs to select the target item."""
        if hit.kind == SearchHitKind.ACTION:
            cb = self._palette_action_callbacks.get(hit.action_id)
            if cb is not None:
                cb()
            return True

        if hit.project_name and hit.project_name != self.active_project_name:
            self._flush_pending_metadata_if_autosave()
            if not self._confirm_discard_or_save_dirty_metadata():
                return False
            self.active_project_name = hit.project_name
            self.active_component_path = ""
            if not hit.is_archived_project:
                self.hub.set_last_active_project(hit.project_name)
            combo_idx = self.project_combo.findText(hit.project_name)
            if combo_idx >= 0:
                self.project_combo.blockSignals(True)
                self.project_combo.setCurrentIndex(combo_idx)
                self.project_combo.blockSignals(False)
                self._load_active_project()
            else:
                self.refresh_all()

        if hit.kind == SearchHitKind.PROJECT:
            return True

        if hit.component_path:
            if self.comp_filter_edit.text():
                self.comp_filter_edit.clear()
            found_comp = self._find_component_tree_item(hit.component_path)
            if found_comp is not None:
                self.component_tree.setCurrentItem(found_comp)
            self.workspace_stack.setCurrentIndex(0)
            self.project_overview_nav_btn.setChecked(False)

        if hit.kind == SearchHitKind.WORKING:
            self.triad_tabs.setCurrentIndex(0)
            if hit.version > 0:
                for i in range(self.working_list.topLevelItemCount()):
                    it = self.working_list.topLevelItem(i)
                    if it is not None and it.data(0, Qt.ItemDataRole.UserRole) == hit.version:
                        self.working_list.setCurrentItem(it)
                        break
        elif hit.kind == SearchHitKind.REPO_ASSET:
            self.triad_tabs.setCurrentIndex(1)
            if self.repo_filter_edit.text():
                self.repo_filter_edit.clear()
            asset_item = self._find_tree_item_by_role(
                self.repo_asset_tree, hit.asset_path, kind_tag="repo_asset"
            )
            if asset_item is not None:
                self.repo_asset_tree.setCurrentItem(asset_item)
                if hit.version > 0:
                    for i in range(self.repo_version_list.topLevelItemCount()):
                        it = self.repo_version_list.topLevelItem(i)
                        if it is not None and it.data(0, Qt.ItemDataRole.UserRole) == hit.version:
                            self.repo_version_list.setCurrentItem(it)
                            break
        elif hit.kind == SearchHitKind.PUBLISHED:
            self.triad_tabs.setCurrentIndex(2)
            if self.pub_filter_edit.text():
                self.pub_filter_edit.clear()
            target_deliv = hit.asset_path or "__legacy__"
            deliv_item = self._find_tree_item_by_role(
                self.published_deliverable_tree, target_deliv, kind_tag="deliverable"
            )
            if deliv_item is not None:
                self.published_deliverable_tree.setCurrentItem(deliv_item)
                if hit.version > 0:
                    for i in range(self.published_version_tree.topLevelItemCount()):
                        it = self.published_version_tree.topLevelItem(i)
                        data = it.data(0, Qt.ItemDataRole.UserRole) if it is not None else None
                        if (
                            isinstance(data, tuple)
                            and len(data) >= 3
                            and data[0] == "version"
                            and data[2] == hit.version
                        ):
                            self.published_version_tree.setCurrentItem(it)
                            break
        return True


def install_gui_excepthook(hub_dir: Optional[Path] = None) -> None:
    """Shows unhandled exceptions in a dialog (with copyable traceback) instead of failing silently.

    Under pythonw there is no console, so without this a failing slot just looks like a dead button.
    The traceback is also appended to `<hub>/logs/gui_errors.log`.
    """
    import traceback

    log_path = (hub_dir / "logs" / "gui_errors.log") if hub_dir else None
    showing: list[bool] = [False]

    def _hook(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        sys.__stderr__ and sys.__stderr__.write(text)  # type: ignore[func-returns-value]
        if log_path is not None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n{text}\n")
            except OSError:
                pass
        if issubclass(exc_type, KeyboardInterrupt) or showing[0]:
            return
        app = QApplication.instance()
        if app is None or app.platformName() == "offscreen":
            return
        showing[0] = True
        try:
            QApplication.restoreOverrideCursor()
            box = QMessageBox(QApplication.activeWindow())
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("Obol — Unexpected Error")
            box.setText(f"{exc_type.__name__}: {exc}")
            box.setInformativeText(
                "The action did not complete. Your files are unchanged unless the status bar says otherwise."
                + (f"\n\nDetails were saved to:\n{log_path}" if log_path else "")
            )
            box.setDetailedText(text)
            box.exec()
        finally:
            showing[0] = False

    sys.excepthook = _hook


def launch_gui(
    hub: Optional[ObolHub] = None,
    initial_project: str = "",
    initial_component: str = "",
) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    from PySide6.QtGui import QIcon

    icon_path = Path(__file__).parent / "assets" / "obol_icon.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    win = ObolMainWindow(
        hub=hub,
        initial_project=initial_project,
        initial_component=initial_component,
    )
    install_gui_excepthook(getattr(win.hub, "hub_dir", None))
    win.show()
    return app.exec()
