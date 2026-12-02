"""Project Overview dashboard: Health & Readiness, Activity Timeline, and Storage Analyzer."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPaintEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as qt_is_valid

from obol.core.analytics import (
    ActivityEntry,
    ComponentHealthRow,
    LargestItemRow,
    ProjectOverviewReport,
    build_project_overview,
)
from obol.gui.components import (
    attach_search_icon,
    install_no_wheel_guard,
    open_folder_in_os,
    run_with_busy_state,
)
from obol.gui.formatting import _format_size, _format_timestamp
from obol.gui.icons import get_icon
from obol.gui.tokens import (
    ACCENT,
    BG_INPUT,
    BORDER_DEFAULT,
    ERROR_TEXT,
    ICON_BTN_SIZE,
    ICON_SM,
    INFO,
    SUCCESS,
    TEXT_BRIGHT,
    TEXT_DISABLED,
    TEXT_FAINT,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    TEXT_SUBTLE,
    TEXT_WHITE,
    WARNING,
    WARNING_TEXT,
)


class _TriadStorageBar(QWidget):
    """Compact proportional stacked bar showing Working / Repo / Published / Meta+Other disk usage."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(14)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._segments: list[tuple[int, str]] = []
        self._total: int = 0

    def set_breakdown(
        self,
        *,
        working_bytes: int,
        repo_bytes: int,
        published_bytes: int,
        meta_other_bytes: int,
    ) -> None:
        self._segments = [
            (max(0, int(working_bytes)), ACCENT),
            (max(0, int(repo_bytes)), SUCCESS),
            (max(0, int(published_bytes)), WARNING),
            (max(0, int(meta_other_bytes)), TEXT_DISABLED),
        ]
        self._total = sum(v for v, _c in self._segments)
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 (Qt override)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))

        clip_path = QPainterPath()
        clip_path.addRoundedRect(rect, 5.0, 5.0)
        painter.setClipPath(clip_path)

        painter.fillRect(rect, QColor(BG_INPUT))

        if self._total > 0:
            x = rect.left()
            total_w = rect.width()
            nonzero = [(v, c) for v, c in self._segments if v > 0]
            for idx, (val, color_hex) in enumerate(nonzero):
                if idx == len(nonzero) - 1:
                    seg_w = max(0.0, rect.right() - x)
                else:
                    seg_w = max(2.0, total_w * (val / self._total))
                painter.fillRect(QRectF(x, rect.top(), seg_w, rect.height()), QColor(color_hex))
                x += seg_w

        painter.setClipping(False)
        painter.setPen(QColor(BORDER_DEFAULT))
        painter.drawRoundedRect(rect, 5.0, 5.0)


def _parse_iso_utc(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


class ProjectOverviewWidget(QWidget):
    """Center-pane Project Health, Activity Timeline & Storage Analyzer dashboard."""

    openComponentRequested = Signal(str)
    openTargetRequested = Signal(str, str, str, int)  # (component_path, triad_type, asset_path, version)
    openCreditsRequested = Signal()
    addComponentRequested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._report: Optional[ProjectOverviewReport] = None
        self._project_root: Optional[Path] = None
        self._project_name: str = ""
        self._scan_seq: int = 0

        self._mono_font = QFont("Consolas")
        self._mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self._mono_font.setPointSize(max(9, self.font().pointSize() - 1))

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)
        root.setSpacing(8)

        # ---------------- Header ----------------
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        self.title_label = QLabel("Project Overview")
        tfont = QFont(self.font())
        tfont.setBold(True)
        tfont.setPointSize(max(12, tfont.pointSize() + 3))
        self.title_label.setFont(tfont)
        self.subtitle_label = QLabel("Select a project to inspect health, activity, and storage.")
        self.subtitle_label.setObjectName("MutedText")
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.subtitle_label)
        hdr.addLayout(title_col, 1)

        self.resume_btn = QPushButton("Resume Last Active")
        self.resume_btn.setObjectName("PrimaryButton")
        self.resume_btn.setIcon(get_icon("play", TEXT_WHITE, ICON_SM))
        self.resume_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.resume_btn.setEnabled(False)
        self.resume_btn.clicked.connect(self._on_resume_clicked)
        hdr.addWidget(self.resume_btn)

        self.add_comp_btn = QPushButton("+ Component")
        self.add_comp_btn.setObjectName("SubtleToolButton")
        self.add_comp_btn.setIcon(get_icon("plus", TEXT_SECONDARY, ICON_SM))
        self.add_comp_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.add_comp_btn.setToolTip("Create a new Triad component in this project (Ctrl+Shift+N)")
        self.add_comp_btn.clicked.connect(self.addComponentRequested.emit)
        hdr.addWidget(self.add_comp_btn)

        self.open_folder_btn = QPushButton("Folder")
        self.open_folder_btn.setObjectName("SubtleToolButton")
        self.open_folder_btn.setIcon(get_icon("folder", TEXT_SECONDARY, ICON_SM))
        self.open_folder_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.open_folder_btn.setToolTip("Open project root folder in OS Explorer")
        self.open_folder_btn.clicked.connect(self._on_open_project_folder)
        hdr.addWidget(self.open_folder_btn)

        self.refresh_btn = QPushButton("")
        self.refresh_btn.setObjectName("GhostButton")
        self.refresh_btn.setIcon(get_icon("refresh", TEXT_MUTED, ICON_SM))
        self.refresh_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.refresh_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.refresh_btn.setToolTip("Rescan project health, activity, and storage")
        self.refresh_btn.clicked.connect(self.refresh)
        hdr.addWidget(self.refresh_btn)
        root.addLayout(hdr)

        # ---------------- KPI Strip ----------------
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(6)
        self.kpi_components_val, self.kpi_components_sub, card_c = self._make_kpi_card("Components")
        self.kpi_versions_val, self.kpi_versions_sub, card_v = self._make_kpi_card("Versions & Assets")
        self.kpi_storage_val, self.kpi_storage_sub, card_s = self._make_kpi_card("Disk Usage")
        self.kpi_health_val, self.kpi_health_sub, card_h = self._make_kpi_card("Health & Attribution")
        for card in (card_c, card_v, card_s, card_h):
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        # ---------------- Tabbed Dashboard ----------------
        self.tabs = QTabWidget()

        # Tab 0: Health & Readiness
        health_tab = QWidget()
        hl_lay = QVBoxLayout(health_tab)
        hl_lay.setContentsMargins(0, 6, 0, 0)
        hl_lay.setSpacing(6)

        h_bar = QHBoxLayout()
        h_bar.setSpacing(6)
        self.health_filter_combo = QComboBox()
        self.health_filter_combo.addItem("All Components", "all")
        self.health_filter_combo.addItem("Needs Publish", "needs_publish")
        self.health_filter_combo.addItem("Missing Licenses", "missing_license")
        self.health_filter_combo.addItem("Missing Files", "missing_files")
        self.health_filter_combo.addItem("Up to Date", "ready")
        install_no_wheel_guard(self.health_filter_combo)
        self.health_filter_combo.currentIndexChanged.connect(self._refresh_health_tree)
        h_bar.addWidget(self.health_filter_combo)

        self.health_search_edit = QLineEdit()
        self.health_search_edit.setObjectName("FilterInput")
        self.health_search_edit.setPlaceholderText("Filter components or software…")
        self.health_search_edit.setClearButtonEnabled(True)
        attach_search_icon(self.health_search_edit)
        self.health_search_edit.textChanged.connect(self._refresh_health_tree)
        h_bar.addWidget(self.health_search_edit, 1)

        self.health_credits_btn = QPushButton("Credits Audit…")
        self.health_credits_btn.setObjectName("SubtleToolButton")
        self.health_credits_btn.setIcon(get_icon("file_text", TEXT_SECONDARY, ICON_SM))
        self.health_credits_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.health_credits_btn.clicked.connect(self.openCreditsRequested.emit)
        h_bar.addWidget(self.health_credits_btn)
        hl_lay.addLayout(h_bar)

        self.health_tree = QTreeWidget()
        self.health_tree.setRootIsDecorated(False)
        self.health_tree.setAlternatingRowColors(True)
        self.health_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.health_tree.setHeaderLabels(
            ["Component", "App", "Status", "Working", "Published", "Repo", "Issues"]
        )
        hh = self.health_tree.header()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4, 5, 6):
            hh.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.health_tree.itemDoubleClicked.connect(self._on_health_double_clicked)
        hl_lay.addWidget(self.health_tree, 1)
        self.tabs.addTab(health_tab, "Health & Readiness")

        # Tab 1: Activity Timeline
        act_tab = QWidget()
        al_lay = QVBoxLayout(act_tab)
        al_lay.setContentsMargins(0, 6, 0, 0)
        al_lay.setSpacing(6)

        a_bar = QHBoxLayout()
        a_bar.setSpacing(6)
        self.activity_filter_edit = QLineEdit()
        self.activity_filter_edit.setObjectName("FilterInput")
        self.activity_filter_edit.setPlaceholderText("Filter activity, component, or note…")
        self.activity_filter_edit.setClearButtonEnabled(True)
        attach_search_icon(self.activity_filter_edit)
        self.activity_filter_edit.textChanged.connect(self._refresh_activity_tree)
        a_bar.addWidget(self.activity_filter_edit, 1)

        self.activity_range_combo = QComboBox()
        self.activity_range_combo.addItem("All Time", "all")
        self.activity_range_combo.addItem("Last 24h", "24h")
        self.activity_range_combo.addItem("Last 7 days", "7d")
        self.activity_range_combo.addItem("Last 30 days", "30d")
        install_no_wheel_guard(self.activity_range_combo)
        self.activity_range_combo.currentIndexChanged.connect(self._refresh_activity_tree)
        a_bar.addWidget(self.activity_range_combo)

        self.activity_scope_combo = QComboBox()
        self.activity_scope_combo.addItem("All Events", "all")
        self.activity_scope_combo.addItem("Working", "working")
        self.activity_scope_combo.addItem("Repo", "repo")
        self.activity_scope_combo.addItem("Published", "published")
        install_no_wheel_guard(self.activity_scope_combo)
        self.activity_scope_combo.currentIndexChanged.connect(self._refresh_activity_tree)
        a_bar.addWidget(self.activity_scope_combo)
        al_lay.addLayout(a_bar)

        self.activity_tree = QTreeWidget()
        self.activity_tree.setRootIsDecorated(False)
        self.activity_tree.setAlternatingRowColors(True)
        self.activity_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.activity_tree.setHeaderLabels(["When", "Component", "Activity", "Scope"])
        ah = self.activity_tree.header()
        ah.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        ah.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ah.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        ah.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.activity_tree.itemDoubleClicked.connect(self._on_activity_double_clicked)
        al_lay.addWidget(self.activity_tree, 1)
        self.tabs.addTab(act_tab, "Activity Timeline")

        # Tab 2: Storage Analyzer
        sto_tab = QWidget()
        sl_lay = QVBoxLayout(sto_tab)
        sl_lay.setContentsMargins(0, 6, 0, 0)
        sl_lay.setSpacing(6)

        self.storage_bar = _TriadStorageBar()
        sl_lay.addWidget(self.storage_bar)

        self.storage_legend_label = QLabel("Working: 0 B · Repo: 0 B · Published: 0 B · Meta/Other: 0 B")
        self.storage_legend_label.setObjectName("MutedText")
        sl_lay.addWidget(self.storage_legend_label)

        sto_split = QSplitter(Qt.Orientation.Vertical)
        sto_split.setHandleWidth(4)

        self.storage_comp_tree = QTreeWidget()
        self.storage_comp_tree.setRootIsDecorated(False)
        self.storage_comp_tree.setAlternatingRowColors(True)
        self.storage_comp_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.storage_comp_tree.setHeaderLabels(
            ["Component", "Total", "Working", "Repo", "Published", "Share"]
        )
        sch = self.storage_comp_tree.header()
        sch.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4, 5):
            sch.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.storage_comp_tree.itemDoubleClicked.connect(self._on_storage_comp_double_clicked)
        sto_split.addWidget(self.storage_comp_tree)

        largest_wrap = QWidget()
        lw_lay = QVBoxLayout(largest_wrap)
        lw_lay.setContentsMargins(0, 4, 0, 0)
        lw_lay.setSpacing(4)
        l_hdr = QHBoxLayout()
        l_title = QLabel("Largest Version Folders")
        l_title.setObjectName("SectionHeader")
        l_hdr.addWidget(l_title)
        l_hdr.addStretch(1)
        self.open_largest_folder_btn = QPushButton("Open Folder")
        self.open_largest_folder_btn.setObjectName("SubtleToolButton")
        self.open_largest_folder_btn.setIcon(get_icon("folder", TEXT_SECONDARY, ICON_SM))
        self.open_largest_folder_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.open_largest_folder_btn.setEnabled(False)
        self.open_largest_folder_btn.clicked.connect(self._on_open_largest_folder)
        l_hdr.addWidget(self.open_largest_folder_btn)
        lw_lay.addLayout(l_hdr)

        self.largest_items_tree = QTreeWidget()
        self.largest_items_tree.setRootIsDecorated(False)
        self.largest_items_tree.setAlternatingRowColors(True)
        self.largest_items_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.largest_items_tree.setHeaderLabels(["Version Folder", "Component", "Triad", "Files", "Size"])
        lh = self.largest_items_tree.header()
        lh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4):
            lh.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.largest_items_tree.currentItemChanged.connect(
            lambda cur, _prev: self.open_largest_folder_btn.setEnabled(cur is not None)
        )
        self.largest_items_tree.itemDoubleClicked.connect(self._on_largest_double_clicked)
        lw_lay.addWidget(self.largest_items_tree, 1)
        sto_split.addWidget(largest_wrap)
        sto_split.setSizes([210, 180])
        sl_lay.addWidget(sto_split, 1)

        self.tabs.addTab(sto_tab, "Storage Analyzer")
        root.addWidget(self.tabs, 1)

    def _make_kpi_card(self, label_text: str) -> tuple[QLabel, QLabel, QFrame]:
        card = QFrame()
        card.setObjectName("PanelCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(2)

        lbl = QLabel(label_text)
        lbl.setObjectName("MutedText")
        lay.addWidget(lbl)

        val_lbl = QLabel("—")
        vfont = QFont(self.font())
        vfont.setBold(True)
        vfont.setPointSize(max(13, vfont.pointSize() + 4))
        val_lbl.setFont(vfont)
        lay.addWidget(val_lbl)

        sub_lbl = QLabel("")
        sub_lbl.setObjectName("MutedText")
        sub_lbl.setWordWrap(True)
        lay.addWidget(sub_lbl)
        return val_lbl, sub_lbl, card

    def load_project(self, project_root: Path, project_name: str = "") -> None:
        """Asynchronously (or synchronously offscreen) scans project_root and populates the dashboard."""
        self._project_root = project_root
        self._project_name = project_name or project_root.name
        self._scan_seq += 1
        seq = self._scan_seq
        self.title_label.setText(f"{self._project_name} — Overview")
        self.subtitle_label.setText(f"Scanning {project_root}…")

        def _scan() -> ProjectOverviewReport:
            return build_project_overview(project_root, project_name=self._project_name)

        def _done(report: object) -> None:
            if not qt_is_valid(self) or seq != self._scan_seq:
                return
            if isinstance(report, ProjectOverviewReport):
                self.apply_report(report)

        def _err(exc: Exception) -> None:
            if not qt_is_valid(self) or seq != self._scan_seq:
                return
            self.subtitle_label.setText(f"Failed to scan project: {exc}")

        run_with_busy_state(
            self,
            _scan,
            on_success=_done,
            on_error=_err,
            disable_widgets=(self.refresh_btn,),
        )

    def refresh(self) -> None:
        if self._project_root is not None:
            self.load_project(self._project_root, self._project_name)

    def apply_report(self, report: ProjectOverviewReport) -> None:
        """Populates all KPI cards, Health, Activity, and Storage widgets from a ProjectOverviewReport."""
        self._report = report
        self.title_label.setText(f"{report.project_name} — Overview")
        self.subtitle_label.setText(str(report.project_root))

        if report.last_active_component:
            self.resume_btn.setEnabled(True)
            self.resume_btn.setText(f"Resume {report.last_active_component}")
            tip = report.last_active_summary or report.last_active_component
            if report.last_active_at:
                tip += f" ({_format_timestamp(report.last_active_at)})"
            self.resume_btn.setToolTip(tip)
        else:
            self.resume_btn.setEnabled(False)
            self.resume_btn.setText("Resume Last Active")
            self.resume_btn.setToolTip("No recent activity yet")

        # Highlight "+ Component" button when the project is empty
        self.add_comp_btn.setObjectName("PrimaryButton" if report.component_count == 0 else "SubtleToolButton")
        style = self.add_comp_btn.style()
        if style is not None:
            style.unpolish(self.add_comp_btn)
            style.polish(self.add_comp_btn)

        # KPI Cards
        self.kpi_components_val.setText(str(report.component_count))
        self.kpi_components_sub.setText(
            f"{report.ready_component_count} up to date · {report.unpublished_component_count} need publish"
        )

        self.kpi_versions_val.setText(
            f"{report.working_version_count + report.published_release_count}"
        )
        self.kpi_versions_sub.setText(
            f"{report.working_version_count} working · {report.repo_asset_count} repo · {report.published_release_count} pub"
        )

        self.kpi_storage_val.setText(_format_size(report.total_bytes))
        self.kpi_storage_sub.setText(
            f"W {_format_size(report.working_bytes)} · R {_format_size(report.repo_bytes)} · P {_format_size(report.published_bytes)}"
        )

        issues = report.missing_license_count + report.missing_local_files_count
        self.kpi_health_val.setText("Clean" if issues == 0 and report.unpublished_component_count == 0 else f"{issues} issue(s)")
        self.kpi_health_sub.setText(
            f"{report.missing_license_count} missing lic · {report.missing_local_files_count} missing file"
        )

        self._refresh_health_tree()
        self._refresh_activity_tree()
        self._refresh_storage_views()

    def _refresh_health_tree(self) -> None:
        self.health_tree.clear()
        if self._report is None:
            return
        mode = str(self.health_filter_combo.currentData() or "all")
        q = self.health_search_edit.text().strip().lower()

        for row in self._report.health_rows:
            if mode == "needs_publish" and row.status not in ("unpublished_work", "no_publish"):
                continue
            if mode == "missing_license" and row.missing_license_count == 0:
                continue
            if mode == "missing_files" and row.missing_local_files_count == 0:
                continue
            if mode == "ready" and row.status != "ready":
                continue
            if q and q not in row.component_path.lower() and q not in row.software.lower() and q not in row.status_label.lower():
                continue

            issue_parts: list[str] = []
            if row.missing_license_count > 0:
                issue_parts.append(f"{row.missing_license_count} lic")
            if row.missing_local_files_count > 0:
                issue_parts.append(f"{row.missing_local_files_count} missing")
            issues_txt = ", ".join(issue_parts) if issue_parts else "—"

            w_txt = f"v{row.latest_working_ver:03d}" if row.latest_working_ver > 0 else "—"
            p_txt = f"v{row.latest_published_ver:03d}" if row.latest_published_ver > 0 else "—"
            item = QTreeWidgetItem(
                self.health_tree,
                [
                    row.component_path,
                    row.software or "—",
                    row.status_label,
                    w_txt,
                    p_txt,
                    str(row.repo_asset_count),
                    issues_txt,
                ],
            )
            item.setData(0, Qt.ItemDataRole.UserRole, row)
            item.setForeground(0, QColor(TEXT_BRIGHT))
            item.setFont(1, self._mono_font)
            item.setFont(3, self._mono_font)
            item.setFont(4, self._mono_font)
            item.setFont(5, self._mono_font)

            if row.status in ("unpublished_work", "no_publish"):
                item.setForeground(2, QColor(WARNING_TEXT))
            elif row.status == "ready":
                item.setForeground(2, QColor(SUCCESS))
            else:
                item.setForeground(2, QColor(TEXT_FAINT))

            if row.missing_local_files_count > 0:
                item.setForeground(6, QColor(ERROR_TEXT))
            elif row.missing_license_count > 0:
                item.setForeground(6, QColor(WARNING_TEXT))
            else:
                item.setForeground(6, QColor(TEXT_FAINT))

    def _refresh_activity_tree(self) -> None:
        self.activity_tree.clear()
        if self._report is None:
            return
        q = self.activity_filter_edit.text().strip().lower()
        rng = str(self.activity_range_combo.currentData() or "all")
        scope = str(self.activity_scope_combo.currentData() or "all")

        cutoff: Optional[datetime] = None
        now = datetime.now(timezone.utc)
        if rng == "24h":
            cutoff = now - timedelta(hours=24)
        elif rng == "7d":
            cutoff = now - timedelta(days=7)
        elif rng == "30d":
            cutoff = now - timedelta(days=30)

        for entry in self._report.activity:
            if scope != "all" and entry.triad_type != scope:
                continue
            if cutoff is not None:
                dt = _parse_iso_utc(entry.ts)
                if dt is None or dt < cutoff:
                    continue
            if q and q not in entry.component_path.lower() and q not in entry.summary.lower() and q not in entry.event_type.lower():
                continue

            scope_txt = entry.triad_type.capitalize() if entry.triad_type else "Component"
            item = QTreeWidgetItem(
                self.activity_tree,
                [_format_timestamp(entry.ts), entry.component_path, entry.summary, scope_txt],
            )
            item.setData(0, Qt.ItemDataRole.UserRole, entry)
            item.setFont(0, self._mono_font)
            item.setForeground(0, QColor(TEXT_FAINT))
            item.setForeground(1, QColor(INFO))
            item.setForeground(2, QColor(TEXT_PRIMARY))
            item.setForeground(3, QColor(TEXT_SUBTLE))

    def _refresh_storage_views(self) -> None:
        self.storage_comp_tree.clear()
        self.largest_items_tree.clear()
        self.open_largest_folder_btn.setEnabled(False)
        if self._report is None:
            return

        r = self._report
        meta_other = r.meta_bytes + r.other_bytes
        self.storage_bar.set_breakdown(
            working_bytes=r.working_bytes,
            repo_bytes=r.repo_bytes,
            published_bytes=r.published_bytes,
            meta_other_bytes=meta_other,
        )
        self.storage_legend_label.setText(
            f"Working: {_format_size(r.working_bytes)}  ·  "
            f"Repo: {_format_size(r.repo_bytes)}  ·  "
            f"Published: {_format_size(r.published_bytes)}  ·  "
            f"Meta & Other: {_format_size(meta_other)}"
        )

        denom = max(1, r.working_bytes + r.repo_bytes + r.published_bytes)
        for srow in r.storage_rows:
            pct = (srow.total_bytes / denom) * 100.0 if r.total_bytes > 0 else 0.0
            item = QTreeWidgetItem(
                self.storage_comp_tree,
                [
                    srow.component_path,
                    _format_size(srow.total_bytes),
                    _format_size(srow.working_bytes),
                    _format_size(srow.repo_bytes),
                    _format_size(srow.published_bytes),
                    f"{pct:.0f}%",
                ],
            )
            item.setData(0, Qt.ItemDataRole.UserRole, srow.component_path)
            item.setForeground(0, QColor(TEXT_BRIGHT))
            for col in (1, 2, 3, 4, 5):
                item.setFont(col, self._mono_font)
                item.setForeground(col, QColor(TEXT_SECONDARY if col == 1 else TEXT_FAINT))

        for lrow in r.largest_items:
            item = QTreeWidgetItem(
                self.largest_items_tree,
                [
                    lrow.label,
                    lrow.component_path,
                    lrow.triad_type.capitalize(),
                    str(lrow.file_count),
                    _format_size(lrow.size_bytes),
                ],
            )
            item.setData(0, Qt.ItemDataRole.UserRole, lrow)
            item.setForeground(0, QColor(TEXT_BRIGHT))
            item.setForeground(1, QColor(INFO))
            item.setForeground(2, QColor(TEXT_SUBTLE))
            item.setFont(3, self._mono_font)
            item.setFont(4, self._mono_font)

    def _on_resume_clicked(self) -> None:
        if self._report and self._report.last_active_component:
            self.openComponentRequested.emit(self._report.last_active_component)

    def _on_open_project_folder(self) -> None:
        if self._project_root is not None:
            open_folder_in_os(self._project_root)

    def _on_health_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        row = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(row, ComponentHealthRow):
            self.openComponentRequested.emit(row.component_path)

    def _on_activity_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(entry, ActivityEntry):
            self.openTargetRequested.emit(
                entry.component_path, entry.triad_type, entry.asset_path, entry.version
            )

    def _on_storage_comp_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        comp_path = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
        if comp_path:
            self.openComponentRequested.emit(comp_path)

    def _on_largest_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        lrow = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(lrow, LargestItemRow):
            self.openTargetRequested.emit(
                lrow.component_path, lrow.triad_type, lrow.asset_path, lrow.version
            )

    def _on_open_largest_folder(self) -> None:
        item = self.largest_items_tree.currentItem()
        if item is None:
            return
        lrow = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(lrow, LargestItemRow):
            open_folder_in_os(lrow.folder_path)
