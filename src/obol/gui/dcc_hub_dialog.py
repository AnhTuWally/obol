"""Unified non-modal DCC Hub dialog combining Browse & Send, Loaded Media, and quick Export."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from obol.gui.components import install_no_wheel_guard, remember_dialog_fields, repolish
from obol.gui.icons import get_icon
from obol.gui.media_manager_dialog import DCCMediaManagerWidget
from obol.gui.send_browser_dialog import DCCSendBrowserWidget
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.tokens import ICON_BTN_SIZE, ICON_SM, TEXT_MUTED, TEXT_SECONDARY
from obol.plugins.media_registry import DCCMediaContext, DCCMediaSessionInfo


class DCCHubDialog(QDialog):
    """Unified companion window for DCC workflows: Browse & Send, Loaded Media, and Export."""

    def __init__(self, host: Any) -> None:
        super().__init__(host)
        self.host = host
        self.setWindowTitle("Obol — DCC Hub")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setModal(False)
        self.resize(820, 540)
        self.setMinimumSize(540, 420)
        apply_studio_dark_theme(self)

        self._media_dcc_key: str = "reaper"
        self._media_initialized: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # Shared compact header
        header = QFrame()
        header.setObjectName("DccExchangeBar")
        hdr_layout = QHBoxLayout(header)
        hdr_layout.setContentsMargins(8, 5, 8, 5)
        hdr_layout.setSpacing(6)

        tgt_lbl = QLabel("Target:")
        tgt_lbl.setObjectName("MutedText")
        hdr_layout.addWidget(tgt_lbl)

        self.target_combo = QComboBox()
        self.target_combo.setMinimumWidth(190)
        self.target_combo.setToolTip("Auto follows the live DCC; pick one to pin it (shared with the main window)")
        hdr_layout.addWidget(self.target_combo, 1)
        install_no_wheel_guard(self.target_combo)

        self.status_pill = QLabel("No live DCC")
        self.status_pill.setObjectName("StatusPillLocal")
        hdr_layout.addWidget(self.status_pill)

        self.refresh_btn = QPushButton("")
        self.refresh_btn.setObjectName("GhostButton")
        self.refresh_btn.setIcon(get_icon("refresh", TEXT_MUTED, ICON_SM))
        self.refresh_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.refresh_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.refresh_btn.setToolTip("Refresh DCC status and current tab")
        self.refresh_btn.clicked.connect(self._refresh_active_tab)
        hdr_layout.addWidget(self.refresh_btn)

        self.export_btn = QPushButton("Export…")
        self.export_btn.setObjectName("SubtleToolButton")
        self.export_btn.setIcon(get_icon("dcc_pull", TEXT_SECONDARY, ICON_SM))
        self.export_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.export_btn.setToolTip("Export / render & publish from the selected DCC")
        self.export_btn.clicked.connect(self._action_export)
        hdr_layout.addWidget(self.export_btn)

        layout.addWidget(header)

        # Tabs: 0 = Browse & Send, 1 = Loaded Media
        self.tabs = QTabWidget()

        self.send_widget = DCCSendBrowserWidget(
            host,
            parent=self,
            show_target_row=False,
            show_close_button=False,
            margins=(6, 6, 6, 6),
        )
        self.tabs.addTab(self.send_widget, "Browse & Send")

        media_tab = QWidget()
        mt_layout = QVBoxLayout(media_tab)
        mt_layout.setContentsMargins(6, 6, 6, 6)
        mt_layout.setSpacing(6)

        session_row = QHBoxLayout()
        session_row.setSpacing(6)
        sess_lbl = QLabel("Session / File:")
        sess_lbl.setObjectName("MutedText")
        session_row.addWidget(sess_lbl)
        self.target_file_combo = QComboBox()
        self.target_file_combo.setMinimumWidth(220)
        session_row.addWidget(self.target_file_combo, 1)
        install_no_wheel_guard(self.target_file_combo)
        mt_layout.addLayout(session_row)

        self.media_widget = DCCMediaManagerWidget(
            self,
            hub=host.hub,
            workspace=host.workspace,
            registry=host.media_registry,
            dcc_key="reaper",
            project_root=getattr(host, "active_project_root", None),
            project_name=str(getattr(host, "active_project_name", "") or ""),
            component_path=str(getattr(host, "active_component_path", "") or ""),
        )
        mt_layout.addWidget(self.media_widget, 1)
        self.tabs.addTab(media_tab, "Loaded Media")

        layout.addWidget(self.tabs, 1)

        # Signals
        self.target_combo.currentIndexChanged.connect(self._on_target_changed)
        self.target_file_combo.currentIndexChanged.connect(self._on_target_file_changed)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        remember_dialog_fields(
            self,
            "dcc_hub",
            {
                "scope": self.send_widget.scope_combo,
                "latest_only": self.send_widget.latest_only_check,
                "preview_pane": self.send_widget.preview_pane_check,
            },
            save_on_close=True,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.send_widget, name)

    # ---- Public API --------------------------------------------------------------------------------------

    def open_tab(
        self,
        index: int = 0,
        *,
        initial_dcc: str = "",
        target_file: Optional[Path] = None,
    ) -> None:
        """Opens/raises the DCC Hub on the requested tab (`0` = Browse & Send, `1` = Loaded Media)."""
        self.refresh_targets()
        idx = max(0, min(self.tabs.count() - 1, int(index)))
        if idx == 0:
            self.send_widget.prepare_for_show()
        else:
            self._prepare_media_tab(initial_dcc=initial_dcc, target_file=target_file, rescan=True)

        self.tabs.blockSignals(True)
        self.tabs.setCurrentIndex(idx)
        self.tabs.blockSignals(False)

        self.show()
        self.raise_()
        self.activateWindow()
        if idx == 0:
            self.send_widget._focus_search()

    def open_and_focus(self) -> None:
        self.open_tab(0)

    def mark_dirty(self) -> None:
        self.send_widget.mark_dirty()

    def on_targets_changed(self, cached: Any) -> None:
        if self.isVisible():
            self._apply_targets(cached)
            self.send_widget.on_targets_changed(cached)

    def refresh_targets(self) -> None:
        cached = self.host.send_registry.resolve_targets(self.host._make_dcc_send_context())
        self.host._cached_dcc_targets = cached
        self._apply_targets(cached)
        self.send_widget._apply_targets(cached)

    # ---- Target & Tab Sync -------------------------------------------------------------------------------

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

        popup_open = self.target_combo.view().isVisible()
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

        export_key = self.host._resolve_export_dcc_key(active)
        label_map = {"reaper": "REAPER", "resolve": "Resolve", "filmcraft": "FilmCraft"}
        self.export_btn.setEnabled(getattr(self.host, "active_snapshot", None) is not None)
        if export_key:
            exp_label = label_map.get(export_key) or (active.target.display_name if active else export_key.title())
            self.export_btn.setText(f"Export ({exp_label})…")
        else:
            self.export_btn.setText("Export…")

    def _on_target_changed(self, _idx: int) -> None:
        key = str(self.target_combo.currentData() or "")
        self.host._set_pinned_dcc_target(key, refresh_bridges=True)
        self._apply_targets(self.host._cached_dcc_targets)
        self.send_widget._apply_targets(self.host._cached_dcc_targets)
        if self.tabs.currentIndex() == 1:
            self._prepare_media_tab(rescan=True)

    def _on_tab_changed(self, idx: int) -> None:
        if idx == 0:
            self.send_widget.prepare_for_show()
        elif idx == 1:
            self._prepare_media_tab(rescan=not self._media_initialized)

    def _refresh_active_tab(self) -> None:
        self.refresh_targets()
        if self.tabs.currentIndex() == 0:
            self.send_widget.reload(refresh_targets=False)
        else:
            self._prepare_media_tab(rescan=True)

    def _action_export(self) -> None:
        self.host._action_export_from_active_dcc()

    # ---- Loaded Media Tab Helpers ------------------------------------------------------------------------

    def _resolve_media_dcc_key(self, requested: str = "") -> str:
        adapters = {a.key for a in self.host.media_registry.list_adapters()}
        if requested and requested in adapters:
            return requested
        cached = getattr(self.host, "_cached_dcc_targets", None)
        active = cached[0] if cached else None
        if active is not None and active.target.key in adapters:
            return str(active.target.key)
        exp = self.host._resolve_export_dcc_key(active)
        if exp in adapters:
            return exp
        return self._media_dcc_key if self._media_dcc_key in adapters else "reaper"

    def _media_base_context(self) -> DCCMediaContext:
        return DCCMediaContext(
            hub=self.host.hub,
            workspace=self.host.workspace,
            project_root=getattr(self.host, "active_project_root", None),
            project_name=str(getattr(self.host, "active_project_name", "") or ""),
            component_path=str(getattr(self.host, "active_component_path", "") or ""),
        )

    def _prepare_media_tab(
        self,
        *,
        initial_dcc: str = "",
        target_file: Optional[Path] = None,
        rescan: bool = True,
    ) -> None:
        dcc_key = self._resolve_media_dcc_key(initial_dcc)
        self._media_dcc_key = dcc_key
        adapter = self.host.media_registry.get(dcc_key)

        self.target_file_combo.blockSignals(True)
        self.target_file_combo.clear()
        if adapter is not None:
            sess = adapter.get_session_info(self._media_base_context())
            if sess.mode == "live":
                live_lbl = f"(Active Live Session — {sess.session_label})" if sess.session_label else "(Active Live Session)"
                self.target_file_combo.addItem(live_lbl, "")
            for label, fpath in sess.available_targets:
                self.target_file_combo.addItem(label, fpath)
        if self.target_file_combo.count() == 0:
            self.target_file_combo.addItem("(No local session or project file)", "")

        if target_file is not None:
            norm_target = str(Path(target_file).resolve())
            idx = self.target_file_combo.findData(norm_target)
            if idx >= 0:
                self.target_file_combo.setCurrentIndex(idx)
        self.target_file_combo.blockSignals(False)

        self._sync_media_context()
        if rescan:
            self.media_widget.scan(silent=True)
            self._media_initialized = True

    def _sync_media_context(self) -> None:
        raw_tf = str(self.target_file_combo.currentData() or "").strip()
        target_p = Path(raw_tf) if raw_tf else None
        self.media_widget.set_context(
            dcc_key=self._media_dcc_key,
            project_root=getattr(self.host, "active_project_root", None),
            project_name=str(getattr(self.host, "active_project_name", "") or ""),
            component_path=str(getattr(self.host, "active_component_path", "") or ""),
            target_file=target_p,
            clear_target_file=(target_p is None),
        )

    def _on_target_file_changed(self, _idx: int) -> None:
        self._sync_media_context()
        self.media_widget.scan(silent=True)

    def _update_status_pill(self, sess: DCCMediaSessionInfo) -> None:
        if sess.mode in ("live", "script_context"):
            self.status_pill.setText(f"{sess.display_name} Live ●")
            self.status_pill.setObjectName("StatusPillOnline")
        elif sess.mode == "offline_project":
            self.status_pill.setText(f"Project: {sess.session_label}")
            self.status_pill.setObjectName("StatusPillLocal")
        else:
            self.status_pill.setText(f"{sess.display_name} Offline")
            self.status_pill.setObjectName("StatusPillOffline")
        repolish(self.status_pill)

    # ---- Qt Lifecycle ------------------------------------------------------------------------------------

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 (Qt override)
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and self.isVisible():
            if self.tabs.currentIndex() == 0:
                if self.send_widget._needs_reload():
                    self.send_widget.reload()
                else:
                    self.send_widget._rebuild_tree_if_current_changed()

    def hideEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self.send_widget.preview_card.stop_playback() if self.send_widget.preview_card is not None else None
        self.media_widget.preview_card.stop_playback()
        super().hideEvent(event)  # type: ignore[arg-type]

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt override)
        self.send_widget.shutdown_preview()
        self.media_widget.shutdown_preview()
        super().closeEvent(event)  # type: ignore[arg-type]
