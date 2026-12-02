"""DCC integration: background status polling, Exchange Bar, send/export, REAPER/Resolve/FilmCraft actions.

Mixed into `ObolMainWindow` (see app.py); methods rely on widgets and state created there."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QInputDialog,
    QMessageBox,
    QTreeWidgetItem,
)

from obol.core.models import VersionBundle
from obol.core.storage import (
    discover_project_components,
    load_component_snapshot,
)
from obol.gui.components import (
    repolish,
    busy_cursor,
    run_with_busy_state,
)
from obol.gui.filmcraft_dialogs import FilmCraftExportPublishDialog, FilmCraftImportDialog
from obol.gui.icons import get_icon
from obol.gui.media_manager_dialog import DCCMediaManagerDialog
from obol.gui.reaper_dialogs import ReaperExportPublishDialog, ReaperImportDialog
from obol.gui.resolve_dialogs import (
    ResolveExportPublishDialog,
    ResolveProjectLinkDialog,
    ResolveRestoreSnapshotDialog,
    confirm_resolve_unlink,
)
from obol.gui.send_browser_dialog import DCCSendBrowserDialog
from obol.gui.tokens import (
    ICON_SM,
    INFO_PALE,
    TEXT_SECONDARY,
    WARNING,
)
from obol.plugins.resolve_bridge import ResolveSessionState, is_resolve_running
from obol.plugins.resolve_snapshot import save_resolve_version
from obol.plugins.send_registry import DCCSendContext, DCCSendResult, ResolvedDCCTarget



_repolish = repolish


class DccMixin:
    def _on_dcc_poll_tick(self) -> None:
        if not self.isActiveWindow() and (time.monotonic() - self._last_poll_ts) < self._IDLE_POLL_S:
            return
        self._request_dcc_status_refresh()

    def _request_dcc_status_refresh(self, force_reports: bool = False) -> None:
        """Gathers bridge/integration/target state on the poller thread; the UI applies it when ready."""
        self._last_poll_ts = time.monotonic()
        want_reports = (
            force_reports
            or self._reports_cache is None
            or (time.monotonic() - self._reports_cache_ts) > self._REPORTS_TTL_S
        )
        ctx = self._make_dcc_send_context()
        reaper_bridge = self.reaper_bridge
        resolve_bridge = self.resolve_bridge
        filmcraft_bridge = self.filmcraft_bridge
        integration_manager = self.integration_manager
        send_registry = self.send_registry

        def _job() -> dict[str, Any]:
            return {
                "reaper": reaper_bridge.get_state(),
                "resolve": resolve_bridge.get_state(),
                "filmcraft": filmcraft_bridge.get_state(query_live=False),
                "reports": integration_manager.list_reports() if want_reports else None,
                "targets": send_registry.resolve_targets(ctx),
            }

        self._status_poller.submit(_job)

    def _refresh_reaper_status_pill(self) -> None:
        """Backwards-compatible entry point: request a fresh DCC status poll (incl. integration reports)."""
        self._request_dcc_status_refresh(force_reports=True)

    def _apply_dcc_poll_result(self, result: Any) -> None:
        if isinstance(result, Exception) or not isinstance(result, dict):
            return
        st = result["reaper"]
        if st.connected:
            ver_txt = f" ({st.reaper_version})" if st.reaper_version else ""
            self.dcc_state_text["reaper"] = f"REAPER: Connected{ver_txt}"
        else:
            self.dcc_state_text["reaper"] = "REAPER: Offline"

        rst = result["resolve"]
        self._last_resolve_state = rst
        if rst.connected:
            mode_txt = "Studio" if rst.mode == "studio_api" else "Bridge"
            self.dcc_state_text["resolve"] = f"Resolve: {mode_txt}"
        else:
            self.dcc_state_text["resolve"] = "Resolve: Offline"
        self._refresh_resolve_project_banner(state=rst)

        fst = result["filmcraft"]
        if fst.connected:
            self.dcc_state_text["filmcraft"] = f"FilmCraft: Live (:{fst.control_port})"
        else:
            self.dcc_state_text["filmcraft"] = "FilmCraft: Offline"

        if result.get("reports") is not None:
            self._reports_cache = list(result["reports"])
            self._reports_cache_ts = time.monotonic()
        reports = self._reports_cache or []
        live_names = [r.display_name.split()[0] for r in reports if r.bridge_connected]
        drift_cnt = sum(1 for r in reports if r.needs_update)
        inst_cnt = sum(1 for r in reports if r.installed)
        if live_names:
            self.dcc_status_pill.setText(f"DCC: {', '.join(live_names)} Live ●")
            self.dcc_status_pill.setObjectName("StatusPillOnline")
        elif drift_cnt:
            self.dcc_status_pill.setText(f"DCC: {drift_cnt} Update Needed ⚠")
            self.dcc_status_pill.setObjectName("StatusPillOffline")
        elif inst_cnt:
            self.dcc_status_pill.setText(f"DCC: {inst_cnt} Ready")
            self.dcc_status_pill.setObjectName("StatusPillLocal")
        else:
            self.dcc_status_pill.setText("DCC: Setup…")
            self.dcc_status_pill.setObjectName("StatusPillLocal")
        tooltip_lines = [f"• {self.dcc_state_text[k]}" for k in ("reaper", "resolve", "filmcraft")]
        tooltip_lines += ["", "Click to manage DCC Integrations"]
        self.dcc_status_pill.setToolTip("\n".join(tooltip_lines))
        _repolish(self.dcc_status_pill)

        self._cached_dcc_targets = result["targets"]
        self._refresh_dcc_target_ui(refresh_bridges=False)
        browser = getattr(self, "_send_browser", None)
        if browser is not None:
            browser.on_targets_changed(self._cached_dcc_targets)
        hub_dlg = getattr(self, "_dcc_hub", None)
        if hub_dlg is not None and hub_dlg is not browser:
            hub_dlg.on_targets_changed(self._cached_dcc_targets)

    def _choose_dcc_option(self, title: str, prompt: str, labels: list[str]) -> Optional[int]:
        chosen, ok = QInputDialog.getItem(self, title, prompt, labels, 0, False)
        if not ok or not chosen or chosen not in labels:
            return None
        return labels.index(chosen)

    def _make_dcc_send_context(self, component_path: Optional[str] = None) -> DCCSendContext:
        """Send context for the active component, or for `component_path` (e.g. from the Send to DCC browser)."""
        comp = self.active_component_path if component_path is None else component_path
        if comp == self.active_component_path:
            software = self.active_snapshot.software if self.active_snapshot else ""
        else:
            try:
                software = load_component_snapshot(self.active_project_root, comp).software if self.active_project_root else ""
            except Exception:  # noqa: BLE001 - a broken component should not block sending
                software = ""
        return DCCSendContext(
            hub=self.hub,
            workspace=self.workspace,
            project_root=self.active_project_root,
            project_name=self.active_project_name,
            component_path=comp,
            component_software=software,
            choose_option=self._choose_dcc_option,
        )

    def _send_paths_for_published_item(self, item: QTreeWidgetItem) -> list[Path]:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return []
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) < 3:
            return []
        comp_dir = self.active_project_root / self.active_component_path
        kind, dpath, ver = str(data[0]), str(data[1]), int(data[2])
        if kind == "file" and len(data) > 3 and data[3]:
            p = comp_dir / str(data[3])
            return [p] if p.is_file() else []

        deliv = self.active_snapshot.published_deliverables.get(dpath)
        versions = self.active_snapshot.published_versions if dpath == "__legacy__" else (deliv.versions if deliv else [])
        bundle = next((v for v in versions if v.version == ver), None)
        if not bundle:
            return []

        paths: list[Path] = []
        for tf in bundle.files:
            if tf.rel_path:
                cand = comp_dir / tf.rel_path
                if cand.is_file():
                    paths.append(cand)
        if not paths and bundle.primary_file:
            cand = comp_dir / bundle.primary_file
            if cand.is_file():
                paths.append(cand)
        return paths

    @staticmethod
    def _dedupe_paths(paths: list[Path]) -> list[Path]:
        seen: set[Path] = set()
        out: list[Path] = []
        for p in paths:
            rp = p.resolve()
            if rp not in seen and p.is_file():
                seen.add(rp)
                out.append(p)
        return out

    def _selected_sendable_paths(self) -> list[Path]:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return []
        tab_idx = self.triad_tabs.currentIndex()
        collected: list[Path] = []
        if tab_idx == 1:
            items = self.repo_version_list.selectedItems()
            if not items and self.repo_version_list.currentItem() is not None:
                items = [self.repo_version_list.currentItem()]  # type: ignore[list-item]
            for it in items:
                p = self._drag_path_for_repo_item(it)
                if p is not None:
                    collected.append(p)
        elif tab_idx == 2:
            items = self.published_version_tree.selectedItems()
            if not items and self.published_version_tree.currentItem() is not None:
                items = [self.published_version_tree.currentItem()]  # type: ignore[list-item]
            for it in items:
                collected.extend(self._send_paths_for_published_item(it))
        return self._dedupe_paths(collected)

    def _resolve_export_dcc_key(self, active: Optional[ResolvedDCCTarget]) -> str:
        if active is not None:
            return active.target.key
        if self.active_snapshot and self.active_snapshot.software in ("reaper", "resolve", "filmcraft"):
            return self.active_snapshot.software
        return ""

    def _refresh_dcc_target_ui(self, refresh_bridges: bool = True) -> None:
        if not hasattr(self, "dcc_exchange_bar"):
            return
        if refresh_bridges or self._cached_dcc_targets is None:
            self._cached_dcc_targets = self.send_registry.resolve_targets(self._make_dcc_send_context())
        active, live_targets, offline_targets = self._cached_dcc_targets
        pinned_key = self.hub.config.pinned_dcc_target.strip()

        # Populate Target DCC dropdown (only when its entries actually changed, never while it is open)
        if active is not None and not active.is_pinned and active.status.live:
            auto_lbl = f"Auto → {active.target.display_name} ● ({active.status.mode_badge})"
        elif active is not None and not active.is_pinned and active.status.can_send_offline:
            auto_lbl = f"Auto → {active.target.display_name} ({active.status.mode_badge})"
        elif live_targets:
            first_live = live_targets[0]
            auto_lbl = f"Auto → {first_live.target.display_name} ● ({first_live.status.mode_badge})"
        else:
            auto_lbl = "Auto (No Live DCC)"
        target_entries: list[tuple[str, str]] = [(auto_lbl, "")]
        target_entries += [(f"{rt.target.display_name} ● ({rt.status.mode_badge})", rt.target.key) for rt in live_targets]
        target_entries += [(f"{rt.target.display_name} ({rt.status.mode_badge})", rt.target.key) for rt in offline_targets]
        current_entries = [
            (self.dcc_target_combo.itemText(i), str(self.dcc_target_combo.itemData(i) or ""))
            for i in range(self.dcc_target_combo.count())
        ]
        popup_open = self.dcc_target_combo.view().isVisible() or self.dcc_mode_combo.view().isVisible()
        if target_entries != current_entries and not popup_open:
            self.dcc_target_combo.blockSignals(True)
            self.dcc_target_combo.clear()
            for lbl, key in target_entries:
                self.dcc_target_combo.addItem(lbl, key)
            sel_target_idx = 0
            if pinned_key:
                found_idx = self.dcc_target_combo.findData(pinned_key)
                if found_idx >= 0:
                    sel_target_idx = found_idx
            self.dcc_target_combo.setCurrentIndex(sel_target_idx)
            self.dcc_target_combo.blockSignals(False)

        # Populate Mode dropdown for active target (only when the target or its modes changed)
        prev_mode_id = str(self.dcc_mode_combo.currentData() or "")
        mode_entries: list[tuple[str, str]] = (
            [(m.label, m.id) for m in active.target.get_modes()] if active is not None else [("— No active DCC —", "")]
        )
        current_modes = [
            (self.dcc_mode_combo.itemText(i), str(self.dcc_mode_combo.itemData(i) or ""))
            for i in range(self.dcc_mode_combo.count())
        ]
        active_key = active.target.key if active is not None else ""
        modes_unchanged = popup_open or (mode_entries == current_modes and self._last_dcc_target_key == active_key)
        self.dcc_mode_combo.blockSignals(True)
        if modes_unchanged:
            self.dcc_mode_combo.setEnabled(active is not None)
        elif active is not None:
            self.dcc_mode_combo.clear()
            modes = active.target.get_modes()
            same_target = self._last_dcc_target_key == active.target.key
            desired_mode_id = (
                prev_mode_id
                if (same_target and any(m.id == prev_mode_id for m in modes))
                else active.default_mode.id
            )
            self._last_dcc_target_key = active.target.key
            for m in modes:
                self.dcc_mode_combo.addItem(m.label, m.id)
            mode_idx = self.dcc_mode_combo.findData(desired_mode_id)
            if mode_idx >= 0:
                self.dcc_mode_combo.setCurrentIndex(mode_idx)
            self.dcc_mode_combo.setEnabled(True)
        else:
            self._last_dcc_target_key = ""
            self.dcc_mode_combo.clear()
            self.dcc_mode_combo.addItem("— No active DCC —", "")
            self.dcc_mode_combo.setEnabled(False)
        self.dcc_mode_combo.blockSignals(False)

        # Update Send button & Mode combo visibility
        tab_idx = self.triad_tabs.currentIndex()
        self.dcc_mode_combo.setVisible(tab_idx != 0)
        paths = self._selected_sendable_paths()
        has_files = bool(paths)
        can_send = bool(self.active_snapshot is not None and has_files and active is not None)
        self.dcc_send_btn.setEnabled(can_send or (tab_idx == 0 and self.active_project_root is not None))

        if tab_idx == 0:
            self.dcc_send_btn.setText("Browse && Send…")
            self.dcc_send_btn.setIcon(get_icon("search", TEXT_SECONDARY, ICON_SM))
            if self.dcc_send_btn.objectName():
                self.dcc_send_btn.setObjectName("")
                repolish(self.dcc_send_btn)
            self.dcc_send_btn.setToolTip(
                "Browse all repo assets and published media in the project and send them to a DCC (Ctrl+D)"
            )
        elif active is not None:
            modes = active.target.get_modes()
            sel_mode_id = str(self.dcc_mode_combo.currentData() or "")
            sel_mode = next((m for m in modes if m.id == sel_mode_id), active.default_mode)
            count_txt = f" {len(paths)} Files" if len(paths) > 1 else ""
            if sel_mode.is_update_action:
                self.dcc_send_btn.setText(f"Update in {active.target.display_name}")
                self.dcc_send_btn.setIcon(get_icon("refresh", INFO_PALE if can_send else TEXT_SECONDARY, ICON_SM))
            else:
                self.dcc_send_btn.setText(f"Send{count_txt} to {active.target.display_name}")
                self.dcc_send_btn.setIcon(get_icon("send", INFO_PALE if can_send else TEXT_SECONDARY, ICON_SM))
            desired_obj = "AccentOutlineButton" if can_send else ""
            if self.dcc_send_btn.objectName() != desired_obj:
                self.dcc_send_btn.setObjectName(desired_obj)
                repolish(self.dcc_send_btn)
            if has_files:
                self.dcc_send_btn.setToolTip(
                    f"Send selected media to {active.target.full_name} using '{sel_mode.label}' (Ctrl+D)"
                )
            else:
                self.dcc_send_btn.setToolTip(
                    f"Select file(s) in Repo Assets or Published tab to send to {active.target.full_name} (Ctrl+D)"
                )
        else:
            self.dcc_send_btn.setText("Send Media")
            self.dcc_send_btn.setIcon(get_icon("send", TEXT_SECONDARY, ICON_SM))
            if self.dcc_send_btn.objectName():
                self.dcc_send_btn.setObjectName("")
                repolish(self.dcc_send_btn)
            self.dcc_send_btn.setToolTip(
                "Open a live DCC or pick a DCC in the dropdown to send Repo/Published media (Ctrl+D)"
            )

        # Update Loaded Media & Export buttons
        export_key = self._resolve_export_dcc_key(active)
        label_map = {"reaper": "REAPER", "resolve": "Resolve", "filmcraft": "FilmCraft"}
        if hasattr(self, "dcc_media_btn"):
            self.dcc_media_btn.setEnabled(self.active_project_root is not None or active is not None)
            self.dcc_media_btn.setIcon(get_icon("layers", TEXT_SECONDARY, ICON_SM))
            if export_key:
                media_label = label_map.get(export_key) or (active.target.display_name if active else export_key.title())
                self.dcc_media_btn.setText(f"Loaded ({media_label})…")
                self.dcc_media_btn.setToolTip(
                    f"Inspect loaded media in {media_label}, check for updates, and version up or down (Ctrl+M)"
                )
            else:
                self.dcc_media_btn.setText("Loaded Media…")
                self.dcc_media_btn.setToolTip(
                    "Inspect loaded media in a DCC, check for updates, and version up or down (Ctrl+M)"
                )

        self.dcc_export_btn.setEnabled(self.active_snapshot is not None)
        self.dcc_export_btn.setIcon(get_icon("dcc_pull", TEXT_SECONDARY, ICON_SM))
        if export_key:
            exp_label = label_map.get(export_key) or (active.target.display_name if active else export_key.title())
            self.dcc_export_btn.setText(f"Export ({exp_label})…")
            self.dcc_export_btn.setToolTip(f"Export / render & publish directly from {exp_label}")
        else:
            self.dcc_export_btn.setText("Export / Publish…")
            self.dcc_export_btn.setToolTip("Publish deliverables into the active component")

    def _set_pinned_dcc_target(self, target_key: str, refresh_bridges: bool = True) -> None:
        self.hub.set_pinned_dcc_target(target_key)
        self._refresh_dcc_target_ui(refresh_bridges=refresh_bridges)
        if not target_key:
            self.show_status_message("✓ Active target DCC: Auto (Follow Live)")
        else:
            target = self.send_registry.get(target_key)
            name = target.display_name if target else target_key
            self.show_status_message(f"✓ Pinned target DCC: {name}")

    def _on_dcc_target_combo_changed(self, _idx: int) -> None:
        key = str(self.dcc_target_combo.currentData() or "")
        self._set_pinned_dcc_target(key, refresh_bridges=True)

    def _on_dcc_mode_combo_changed(self, _idx: int) -> None:
        mode_id = str(self.dcc_mode_combo.currentData() or "")
        if self._cached_dcc_targets is not None and mode_id:
            active = self._cached_dcc_targets[0]
            if active is not None:
                chosen = next((m for m in active.target.get_modes() if m.id == mode_id), None)
                if chosen is not None and chosen.remember_as_default:
                    self.hub.set_preferred_dcc_mode(active.target.key, chosen.id)
                    active.default_mode = chosen
        self._refresh_dcc_target_ui(refresh_bridges=False)

    def _dispatch_send_to_dcc(
        self,
        target_key: str,
        paths: list[Path],
        mode_id: Optional[str] = None,
        silent: bool = False,
        component_path: Optional[str] = None,
    ) -> DCCSendResult:
        res = self.send_registry.send(target_key, paths, mode_id, self._make_dcc_send_context(component_path))
        self._refresh_dcc_target_ui(refresh_bridges=True)
        if res.ok:
            self.show_status_message(f"✓ {res.message}")
        elif not res.details.get("cancelled") and not silent:
            target = self.send_registry.get(target_key)
            title = f"Send to {target.display_name}" if target else "Send to DCC"
            if res.offline_hint:
                QMessageBox.information(self, title, res.message)
            else:
                QMessageBox.warning(self, title, res.message)
        return res

    def _action_send_selected_to_active_dcc(self) -> None:
        paths = self._selected_sendable_paths()
        if not paths:
            # Nothing selected here (or Working tab): open the project-wide browser instead of doing nothing.
            self._action_open_dcc_send_browser()
            return
        if self._cached_dcc_targets is None:
            self._cached_dcc_targets = self.send_registry.resolve_targets(self._make_dcc_send_context())
        active = self._cached_dcc_targets[0]
        if active is None:
            self.show_status_message("No active DCC target — select a DCC in the DCC bar first")
            return
        mode_id = str(self.dcc_mode_combo.currentData() or active.default_mode.id)
        self._dispatch_send_to_dcc(active.target.key, paths, mode_id=mode_id)

    def _get_or_create_dcc_hub(self) -> Any:
        from obol.gui.dcc_hub_dialog import DCCHubDialog

        dlg = getattr(self, "_dcc_hub", None)
        if dlg is None:
            dlg = DCCHubDialog(self)
            self._dcc_hub = dlg
            self._send_browser = dlg
        return dlg

    def _action_open_dcc_send_browser(self) -> None:
        """Opens (or raises) the unified DCC Hub on the Browse & Send tab (Ctrl+Shift+D)."""
        if self.active_project_root is None:
            self.show_status_message("Open a project to browse media to send")
            return
        dlg = self._get_or_create_dcc_hub()
        dlg.open_tab(0)

    def _notify_send_browser_dirty(self) -> None:
        for attr in ("_dcc_hub", "_send_browser"):
            dlg = getattr(self, attr, None)
            if dlg is not None:
                dlg.mark_dirty()

    def _action_export_from_active_dcc(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        if self._cached_dcc_targets is None:
            self._cached_dcc_targets = self.send_registry.resolve_targets(self._make_dcc_send_context())
        export_key = self._resolve_export_dcc_key(self._cached_dcc_targets[0])
        if export_key == "reaper":
            self._action_export_from_reaper()
        elif export_key == "resolve":
            self._action_export_from_resolve()
        elif export_key == "filmcraft":
            self._action_export_from_filmcraft()
        else:
            self._action_publish_deliverable()

    def _action_refresh_dcc_targets(self) -> None:
        self._refresh_reaper_status_pill()
        self.show_status_message("✓ Refreshed DCC status")

    def _action_open_dcc_media_manager(self, initial_dcc: str = "") -> None:
        if self._cached_dcc_targets is None:
            self._cached_dcc_targets = self.send_registry.resolve_targets(self._make_dcc_send_context())
        active = self._cached_dcc_targets[0]
        dcc_key = initial_dcc or self._resolve_export_dcc_key(active) or "reaper"
        target_file: Optional[Path] = None
        if dcc_key == "reaper" and not self.reaper_bridge.is_connected():
            if self.active_project_root and self.active_component_path and self.active_snapshot:
                ver = self._selected_working_version()
                bundle = (
                    next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
                    if ver is not None
                    else (self.active_snapshot.working_versions[-1] if self.active_snapshot.working_versions else None)
                )
                if bundle and bundle.primary_file:
                    cand = (self.active_project_root / self.active_component_path / bundle.primary_file).resolve()
                    if cand.suffix.lower() == ".rpp" and cand.is_file():
                        target_file = cand
        elif dcc_key == "filmcraft" and not self.filmcraft_bridge.is_live_bridge_listening(timeout_s=0.05):
            target_file = self._active_working_fcproj(fallback_any_component=True)

        dlg = self._get_or_create_dcc_hub()
        dlg.open_tab(1, initial_dcc=dcc_key, target_file=target_file)

    def _action_open_reaper_update_dialog(self, initial_tab: int = 1) -> None:
        active_rpp = self.reaper_bridge.get_state().active_rpp
        if not active_rpp and self.active_project_root and self.active_component_path and self.active_snapshot:
            ver = self._selected_working_version()
            bundle = (
                next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
                if ver is not None
                else (self.active_snapshot.working_versions[-1] if self.active_snapshot.working_versions else None)
            )
            if bundle and bundle.primary_file:
                cand = (self.active_project_root / self.active_component_path / bundle.primary_file).resolve()
                if cand.is_file():
                    active_rpp = str(cand)
        dlg = ReaperImportDialog(
            self,
            self.hub,
            self.workspace,
            self.reaper_bridge,
            active_rpp=active_rpp,
            initial_tab=initial_tab,
        )
        dlg.exec()

    def _action_update_asset_in_reaper(
        self,
        target_path: Path,
        update_mode: str = "replace_source",
        silent: bool = False,
    ) -> dict[str, Any]:
        if update_mode == "replace_source":
            res = self._dispatch_send_to_dcc("reaper", [target_path], mode_id="update_existing", silent=silent)
            if res.details:
                return dict(res.details)
            return {"updated_takes": res.sent_count, "updated_items": 0}
        if not target_path.is_file() or not self.active_project_root:
            if not silent:
                QMessageBox.warning(self, "Update in REAPER", "Target file is not available locally on disk.")
            return {"updated_takes": 0, "updated_items": 0}

        target_meta = self.workspace.describe_asset_file(self.active_project_root, target_path)
        if target_meta is None:
            if not silent:
                QMessageBox.warning(self, "Update in REAPER", "Could not resolve target file to an Obol repo/ or published/ asset.")
            return {"updated_takes": 0, "updated_items": 0}

        if not self.reaper_bridge.is_connected():
            if not silent:
                QMessageBox.information(
                    self,
                    "REAPER Bridge Offline",
                    "REAPER Bridge is not currently running.\n\n"
                    "Open REAPER (with Obol Bridge running) to update imported MIDI or media takes.",
                )
            return {"updated_takes": 0, "updated_items": 0}

        try:
            session_items = self.reaper_bridge.query_session_media()
            take_updates: list[dict[str, Any]] = []
            replacements: dict[str, str] = {}
            target_key = (target_meta["component"], target_meta["scope"], target_meta["asset_key"])
            for sit in session_items:
                resolved = self.workspace.resolve_reaper_session_item(self.active_project_root, sit)
                if resolved is None:
                    continue
                if (resolved["component"], resolved["kind"], resolved["asset_key"]) != target_key:
                    continue
                curr_file = Path(str(resolved["current_file"]))
                replacements[str(curr_file)] = str(target_path.resolve())
                take_updates.append({
                    "take_guid": str(resolved.get("take_guid") or ""),
                    "item_guid": str(resolved.get("item_guid") or ""),
                    "old_path": str(curr_file),
                    "target_path": str(target_path.resolve()),
                    "asset_meta": target_meta,
                })

            if not take_updates:
                if not silent:
                    QMessageBox.information(
                        self,
                        "Update in REAPER",
                        f"No takes matching '{target_meta['component']} / {target_meta['asset_key']}' were found in the active REAPER session.",
                    )
                return {"updated_takes": 0, "updated_items": 0}

            res = self.reaper_bridge.update_media_sources(
                replacements=replacements,
                take_updates=take_updates,
                update_mode=update_mode,
                midi_mode="preserve",
                match_length="auto",
            )
            self.show_status_message(
                f"✓ Updated {res.get('updated_takes', 0)} take(s) in REAPER to v{int(target_meta['version']):03d}"
            )
            return res
        except Exception as exc:
            if not silent:
                QMessageBox.warning(self, "Update in REAPER", str(exc))
            return {"updated_takes": 0, "updated_items": 0}

    def _action_export_from_reaper(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        active_rpp = self.reaper_bridge.get_state().active_rpp
        dlg = ReaperExportPublishDialog(
            self,
            self.hub,
            self.workspace,
            self.reaper_bridge,
            active_rpp=active_rpp,
            default_project=self.active_project_name,
            default_component=self.active_component_path,
        )
        if dlg.exec() == ReaperExportPublishDialog.DialogCode.Accepted:
            self._refresh_component_triad()
            self.show_status_message("✓ Exported & published from REAPER")

    def _action_load_files_into_resolve(self, paths: list[Path], append_to_timeline: bool = False) -> None:
        mode = "timeline" if append_to_timeline else "media_pool"
        self._dispatch_send_to_dcc("resolve", paths, mode_id=mode)

    # ------------------------------------------------------------------------------------------------------
    # DaVinci Resolve: Open in Resolve / Link / Obol Bridge / Save Version / Restore
    # ------------------------------------------------------------------------------------------------------
    _RESOLVE_WAIT_TIMEOUT_S = 300.0
    _RESOLVE_WAIT_POLL_MS = 1000

    @staticmethod
    def _resolve_age_text(iso_str: str) -> tuple[str, float]:
        """('2h ago', age in minutes) for an ISO timestamp; ('', -1) when it can't be parsed."""
        try:
            ts = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return "", -1.0
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        minutes = max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 60.0)
        if minutes < 1:
            txt = "just now"
        elif minutes < 60:
            txt = f"{int(minutes)} min ago"
        elif minutes < 60 * 24:
            txt = f"{int(minutes // 60)}h ago"
        else:
            txt = f"{int(minutes // (60 * 24))}d ago"
        return txt, minutes

    def _resolve_latest_drp(self) -> tuple[Optional[Path], str]:
        """Latest saved .drp of the active component and a label like 'v007, 2h ago'."""
        snap = self.active_snapshot
        if not snap or not snap.working_versions or not self.active_project_root or not self.active_component_path:
            return None, ""
        last_w = snap.working_versions[-1]
        cand = (self.active_project_root / self.active_component_path / last_w.primary_file).resolve()
        if not (cand.is_file() and cand.suffix.lower() == ".drp"):
            return None, ""
        age, _ = self._resolve_age_text(last_w.created_at)
        return cand, f"{last_w.version_label}, {age}" if age else last_w.version_label

    def _resolve_wait_for_active(self) -> Optional[dict[str, Any]]:
        w = getattr(self, "_resolve_wait", None)
        if w and w.get("component") == self.active_component_path and w.get("project_root") == self.active_project_root:
            return w
        return None

    def _refresh_resolve_project_banner(self, state: Optional[Any] = None) -> None:
        if not hasattr(self, "resolve_project_banner"):
            return
        snap = self.active_snapshot
        if snap is None or snap.software != "resolve":
            self.resolve_project_banner.setVisible(False)
            return

        self.resolve_project_banner.setVisible(True)
        link = snap.resolve_link
        if state is None:
            # Never query Resolve on the UI thread: use the last polled state and ask for a fresh one.
            state = self._last_resolve_state
            self._request_dcc_status_refresh()
            if self._last_resolve_state is not None and self._last_resolve_state is not state:
                return  # a synchronous (offscreen) poll already re-rendered the banner
        rst = state if state is not None else ResolveSessionState()
        waiting = self._resolve_wait_for_active()
        last_w = snap.working_versions[-1] if snap.working_versions else None
        age_txt, age_min = self._resolve_age_text(last_w.created_at) if last_w else ("", -1.0)
        linked_open = bool(link and link.project_name and rst.connected and rst.project_name == link.project_name)
        threshold = max(1, int(getattr(self.hub.config, "resolve_save_reminder_minutes", 60) or 60))
        save_overdue = bool(linked_open and last_w is not None and age_min > threshold)
        sig = (
            snap.component_path,
            link.project_name if link else "",
            link.database_name if link else "",
            link.folder_path if link else "",
            bool(rst.connected),
            rst.project_name,
            rst.timeline_name,
            bool(waiting),
            last_w.version if last_w else 0,
            age_txt,
            save_overdue,
            getattr(self, "_resolve_banner_note", ""),
        )
        if sig == getattr(self, "_resolve_banner_sig", None):
            return
        self._resolve_banner_sig = sig

        # Last saved: vNNN · <age>, amber once overdue while the linked project is open (never auto-saves)
        if last_w is not None:
            self.resolve_banner_saved_label.setText(
                f"Last saved: {last_w.version_label} · {age_txt}" if age_txt else f"Last saved: {last_w.version_label}"
            )
        else:
            self.resolve_banner_saved_label.setText("No saved versions yet")
        self.resolve_banner_saved_label.setStyleSheet(f"color: {WARNING};" if save_overdue else "")
        self.resolve_banner_saved_label.setToolTip(
            f"More than {threshold} min since the last Save Version — consider saving." if save_overdue else ""
        )

        self.resolve_cancel_wait_btn.setVisible(bool(waiting))
        self.resolve_open_btn.setEnabled(not waiting)
        if link and link.project_name:
            loc_parts = [p for p in (link.database_name, link.folder_path) if p]
            loc_txt = f"  <span style='color:#9ca3af'>({' / '.join(loc_parts)})</span>" if loc_parts else ""
            self.resolve_banner_title.setText(f"<b>Resolve Project:</b> {link.project_name}{loc_txt}")
        else:
            self.resolve_banner_title.setText("<b>Resolve Project:</b> Not linked")

        if waiting:
            if rst.connected:
                self.resolve_banner_sub.setText(f"Obol Bridge connected — opening '{waiting['link'].project_name}'…")
            elif waiting.get("autostart"):
                self.resolve_banner_sub.setText(
                    "Waiting for Resolve… (the Obol Bridge should start by itself — if not: "
                    "Workspace → Scripts → Obol - Start Bridge)"
                )
            else:
                self.resolve_banner_sub.setText("Waiting for Resolve…  In Resolve: Workspace → Scripts → Obol - Start Bridge")
            self.resolve_banner_status_pill.setText("Waiting…")
            self.resolve_banner_status_pill.setObjectName("StatusPillLocal")
            self.resolve_open_btn.setText("Open in Resolve")
        elif link and link.project_name:
            if linked_open:
                note = getattr(self, "_resolve_banner_note", "")
                tl_txt = f" • Timeline: {rst.timeline_name}" if rst.timeline_name else ""
                self.resolve_banner_sub.setText(note or f"Open in DaVinci Resolve{tl_txt}")
                self.resolve_banner_status_pill.setText("Active in Resolve")
                self.resolve_banner_status_pill.setObjectName("StatusPillOnline")
            elif rst.connected:
                other = rst.project_name or "(Project Manager)"
                self.resolve_banner_sub.setText(f"Currently open in Resolve: {other}")
                self.resolve_banner_status_pill.setText("Other Project Open")
                self.resolve_banner_status_pill.setObjectName("StatusPillLocal")
            else:
                self.resolve_banner_sub.setText("Resolve is offline — Open in Resolve launches it and opens this project.")
                self.resolve_banner_status_pill.setText("Resolve Offline")
                self.resolve_banner_status_pill.setObjectName("StatusPillOffline")
            self.resolve_open_btn.setText("Open in Resolve")
        else:
            self.resolve_banner_sub.setText("Click Open in Resolve: Obol links, launches and opens the project for you.")
            self.resolve_banner_status_pill.setText("Not Linked")
            self.resolve_banner_status_pill.setObjectName("StatusPillLocal")
            self.resolve_open_btn.setText("Open in Resolve")

        st_obj = self.resolve_banner_status_pill.style()
        st_obj.unpolish(self.resolve_banner_status_pill)
        st_obj.polish(self.resolve_banner_status_pill)

    def _force_resolve_banner_refresh(self) -> None:
        self._resolve_banner_sig = None
        self._refresh_resolve_project_banner(state=self._last_resolve_state)

    def _populate_resolve_banner_menu(self) -> None:
        menu = self.resolve_banner_menu
        menu.clear()
        snap = self.active_snapshot
        link = snap.resolve_link if snap else None
        linked = bool(link and link.project_name)
        menu.addAction("Open in Resolve", self._action_open_resolve_project)
        menu.addAction("Save Version", lambda: self._action_resolve_save_version())
        if snap and snap.working_versions:
            last_v = snap.working_versions[-1].version
            menu.addAction(f"Restore v{last_v:03d}…", lambda v=last_v: self._action_restore_resolve_snapshot(v))
        menu.addSeparator()
        menu.addAction("Change Link…" if linked else "Link…", self._action_change_resolve_link)
        act_unlink = menu.addAction("Unlink…", lambda: self._action_unlink_resolve_project())
        act_unlink.setEnabled(linked)
        menu.addSeparator()
        menu.addAction("Resolve Integration…", lambda: self.open_integrations_manager_dialog("resolve"))

    # ---- Link / Unlink / Change link -------------------------------------------------------------------
    def _action_link_resolve_project(self) -> bool:
        """Opens the Link dialog; on [Link & Open] it opens the project (live, or launch-and-wait offline)."""
        if not self.active_project_root or not self.active_component_path:
            return False
        dlg = ResolveProjectLinkDialog(
            self,
            self.hub,
            self.workspace,
            self.resolve_bridge,
            self.active_project_root,
            self.active_component_path,
        )
        if dlg.exec() != ResolveProjectLinkDialog.DialogCode.Accepted:
            return False
        self._apply_resolve_link_dialog_result(dlg)
        return True

    def _apply_resolve_link_dialog_result(self, dlg: Any) -> None:
        self._refresh_component_triad()
        if dlg.unlinked:
            self.show_status_message("Unlinked the Resolve project (the project and saved versions are kept)")
            return
        if dlg.saved_link:
            self.show_status_message(f"✓ Linked to Resolve project '{dlg.saved_link.project_name}'")
            plan = dlg.open_plan or {}
            self._open_resolve_link(
                dlg.saved_link,
                create_if_missing=bool(plan.get("create_if_missing")),
                seed_drp=plan.get("seed_drp"),
            )

    def _action_unlink_resolve_project(self, confirm: bool = True) -> bool:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return False
        link = self.active_snapshot.resolve_link
        if link is None or not link.project_name:
            return False
        if confirm and not confirm_resolve_unlink(self, link):
            return False
        self.workspace.set_resolve_link(self.active_project_root, self.active_component_path, None)
        self._refresh_component_triad()
        self.show_status_message(f"Unlinked '{link.project_name}' — the Resolve project and saved versions are kept")
        return True

    def _action_change_resolve_link(self) -> bool:
        """Change link…: unlink, then reopen the Link dialog (the ledger keeps both RESOLVE_LINK_UPDATED events).
        Cancelling the dialog restores the previous link."""
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return False
        prev = self.active_snapshot.resolve_link
        proot, comp = self.active_project_root, self.active_component_path
        if prev is not None and prev.project_name:
            self.workspace.set_resolve_link(proot, comp, None)
            self._refresh_component_triad()
        if self._action_link_resolve_project():
            return True
        if prev is not None and prev.project_name:
            self.workspace.set_resolve_link(proot, comp, prev)
            self._refresh_component_triad()
        return False

    # ---- Open in Resolve ---------------------------------------------------------------------------------
    def _action_open_resolve_project(self) -> None:
        """The one primary button: links (if needed), launches Resolve (if needed), waits and opens the project."""
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        link = self.active_snapshot.resolve_link
        if link is None or not link.project_name:
            self._action_link_resolve_project()
            return
        self._open_resolve_link(link)

    def _open_resolve_link(
        self,
        link: Any,
        *,
        create_if_missing: bool = False,
        seed_drp: Optional[Path] = None,
    ) -> None:
        latest_drp, _ = self._resolve_latest_drp()
        bridge = self.resolve_bridge
        if bridge.is_connected():
            try:
                with busy_cursor():
                    res = bridge.open_project(
                        link.project_name,
                        database_name=link.database_name,
                        database_type=link.database_type,
                        folder_path=link.folder_path,
                        create_if_missing=create_if_missing,
                        seed_drp=seed_drp,
                    )
            except Exception as exc:
                QMessageBox.warning(self, "Open in Resolve", str(exc))
                return
            self._handle_resolve_open_outcome(link, res)
            return

        # Offline: first-run script check, stage the request, launch Resolve (unless running) and wait.
        if not self._ensure_resolve_scripts_installed():
            return
        try:
            res = bridge.open_or_stage_project(
                link.project_name,
                database_name=link.database_name,
                database_type=link.database_type,
                folder_path=link.folder_path,
                create_if_missing=create_if_missing,
                seed_drp=seed_drp,
                latest_drp=latest_drp,
                launch_if_offline=True,
                wait_studio_s=0.0,
            )
        except Exception as exc:
            bridge.clear_pending_open()
            QMessageBox.warning(self, "Open in Resolve", str(exc))
            return
        if res.get("mode") == "live":
            self._handle_resolve_open_outcome(link, res)
            return
        self._start_resolve_wait(link, str(res.get("request_id") or ""), bool(res.get("already_running")))

    def _handle_resolve_open_outcome(self, link: Any, res: dict[str, Any]) -> None:
        """Shared by the live path and the post-launch path (pending_open_result.json)."""
        status = str(res.get("status") or "")
        if not status:
            status = "opened" if res.get("opened") else ("missing" if res.get("missing") else "error")
        if status == "opened":
            self._resolve_banner_note = f"✓ {link.project_name} open in Resolve"
            self._request_dcc_status_refresh()
            self._force_resolve_banner_refresh()
            if res.get("already_open"):
                self.show_status_message(f"✓ '{link.project_name}' is already open in DaVinci Resolve")
            elif res.get("created"):
                self.show_status_message(f"✓ Created and opened '{link.project_name}' in DaVinci Resolve")
            else:
                self.show_status_message(f"✓ {link.project_name} open in Resolve")
            return
        if status == "missing":
            latest_drp, _ = self._resolve_latest_drp()
            self._handle_resolve_missing(link, latest_drp)
            return
        err = str(res.get("error") or res.get("message") or "Resolve did not confirm the project switch")
        self.show_status_message(f"⚠ Could not open '{link.project_name}' in Resolve: {err}", 8000)

    def _ensure_resolve_scripts_installed(self) -> bool:
        """W1: offers the one-time script install before relying on 'Obol - Start Bridge'."""
        try:
            installed = self.resolve_installer.scripts_installed()
        except Exception:
            installed = None
        if installed is None or installed:
            return True  # can't tell (Scripts folder not found) or all good
        running = is_resolve_running()
        box = QMessageBox(self)
        box.setWindowTitle("Set Up Resolve")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText("Obol needs to add a few scripts to Resolve (one time).")
        if running:
            box.setInformativeText("Restart Resolve so the scripts appear.")
        btn_install = box.addButton("Install", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_install)
        box.exec()
        if box.clickedButton() != btn_install:
            return False
        try:
            self.resolve_installer.install(allow_studio_api=False)
        except Exception as exc:
            QMessageBox.warning(self, "Install Resolve Scripts", str(exc))
            return False
        self.show_status_message(
            "✓ Installed the Obol scripts into Resolve" + (" — restart Resolve so they appear" if running else "")
        )
        return True

    # ---- waiting for Resolve (non-modal banner state) ----------------------------------------------------
    def _start_resolve_wait(self, link: Any, request_id: str = "", already_running: bool = False) -> None:
        try:
            autostart = bool(self.resolve_installer.autostart_installed())
        except Exception:
            autostart = False
        self._resolve_banner_note = ""
        self._resolve_wait = {
            "link": link,
            "request_id": request_id,
            "started": time.monotonic(),
            "component": self.active_component_path,
            "project_root": self.active_project_root,
            "autostart": autostart,
            "already_running": already_running,
        }
        timer = getattr(self, "_resolve_wait_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setInterval(self._RESOLVE_WAIT_POLL_MS)
            timer.timeout.connect(self._on_resolve_wait_tick)
            self._resolve_wait_timer = timer
        timer.start()
        self._force_resolve_banner_refresh()
        verb = "Resolve is already running" if already_running else "Launched DaVinci Resolve"
        hint = "" if autostart else " — in Resolve run Workspace → Scripts → Obol - Start Bridge"
        self.show_status_message(f"{verb} • waiting to open '{link.project_name}'{hint}", 10000)

    def _finish_resolve_wait(self) -> None:
        self._resolve_wait = None
        timer = getattr(self, "_resolve_wait_timer", None)
        if timer is not None:
            timer.stop()
        self._force_resolve_banner_refresh()

    def _cancel_resolve_wait(self, message: str = "Stopped waiting for Resolve") -> None:
        self.resolve_bridge.clear_pending_open()
        self.resolve_bridge.clear_pending_open_result()
        self._finish_resolve_wait()
        self.show_status_message(message)

    def _on_resolve_wait_tick(self) -> None:
        w = getattr(self, "_resolve_wait", None)
        if not w:
            timer = getattr(self, "_resolve_wait_timer", None)
            if timer is not None:
                timer.stop()
            return
        bridge = self.resolve_bridge
        link = w["link"]
        result = bridge.read_pending_open_result(w.get("request_id", ""))
        if result is not None:
            bridge.clear_pending_open_result()
            self._finish_resolve_wait()
            self._handle_resolve_open_outcome(link, result)
            return

        st = bridge.get_state()
        if st.connected and st.mode == "studio_api":
            # Studio never reads pending_open.json: open it directly now that Resolve answers.
            bridge.clear_pending_open()
            self._finish_resolve_wait()
            self._open_resolve_link(link)
            return
        if st.connected and st.project_name == link.project_name and bridge.read_pending_open() is None:
            # An older bridge script without pending_open_result.json: the open project tells us enough.
            self._finish_resolve_wait()
            self._handle_resolve_open_outcome(link, {"status": "opened"})
            return
        if st.connected != bool(getattr(self._last_resolve_state, "connected", False)):
            self._last_resolve_state = st
            self._force_resolve_banner_refresh()
        if time.monotonic() - float(w["started"]) > self._RESOLVE_WAIT_TIMEOUT_S:
            self._cancel_resolve_wait(
                f"Gave up waiting for Resolve to open '{link.project_name}' — click Open in Resolve to try again"
            )

    # ---- missing project chooser (W6) --------------------------------------------------------------------
    def _build_resolve_missing_box(self, link: Any, latest_drp: Optional[Path]) -> tuple[QMessageBox, dict[str, Any]]:
        box = QMessageBox(self)
        box.setWindowTitle("Resolve Project Not Found")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"'{link.project_name}' isn't in this machine's Resolve Project Library.")
        buttons: dict[str, Any] = {}
        if latest_drp is not None:
            _, label = self._resolve_latest_drp()
            buttons["import"] = box.addButton(
                f"Import latest saved version ({label or latest_drp.name}) && Open", QMessageBox.ButtonRole.AcceptRole
            )
        buttons["create"] = box.addButton("Create Empty Project && Open", QMessageBox.ButtonRole.ActionRole)
        buttons["relink"] = box.addButton("Link Different Project…", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(buttons.get("import") or buttons["create"])
        return box, buttons

    def _ask_resolve_missing_choice(self, link: Any, latest_drp: Optional[Path]) -> str:
        """Returns 'import' / 'create' / 'relink' / '' (cancel)."""
        box, buttons = self._build_resolve_missing_box(link, latest_drp)
        box.exec()
        clicked = box.clickedButton()
        return next((k for k, b in buttons.items() if b is clicked), "")

    def _handle_resolve_missing(self, link: Any, latest_drp: Optional[Path]) -> None:
        choice = self._ask_resolve_missing_choice(link, latest_drp)
        bridge = self.resolve_bridge

        def _opened(msg: str) -> Any:
            def _done(_r: Any) -> None:
                self._resolve_banner_note = f"✓ {link.project_name} open in Resolve"
                self._request_dcc_status_refresh()
                self._force_resolve_banner_refresh()
                self.show_status_message(msg)

            return _done

        if choice == "import" and latest_drp is not None:
            drp = latest_drp
            self._run_long_op(
                lambda: bridge.import_project_drp(
                    drp,
                    link.project_name,
                    database_name=link.database_name,
                    database_type=link.database_type,
                    folder_path=link.folder_path,
                    open_after=True,
                ),
                _opened(f"✓ Imported the latest saved version and opened '{link.project_name}' in Resolve"),
                busy=f"Importing the latest saved version into Resolve as '{link.project_name}'…",
                error_title="Open in Resolve Failed",
            )
        elif choice == "create":
            self._run_long_op(
                lambda: bridge.create_project(
                    link.project_name,
                    database_name=link.database_name,
                    database_type=link.database_type,
                    folder_path=link.folder_path,
                ),
                _opened(f"✓ Created and opened '{link.project_name}' in DaVinci Resolve"),
                busy=f"Creating Resolve project '{link.project_name}'…",
                error_title="Open in Resolve Failed",
            )
        elif choice == "relink":
            self._action_change_resolve_link()

    # ---- Save Version (one code path: plugins/resolve_snapshot.py) ---------------------------------------
    def _ask_resolve_mismatch(self, linked_name: str, open_name: str) -> str:
        """Returns 'switch' / 'current' / '' (cancel)."""
        box = QMessageBox(self)
        box.setWindowTitle("Different Resolve Project Open")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(f"This component is linked to '{linked_name}', but Resolve has '{open_name}' open.")
        btn_switch = box.addButton(f"Switch to '{linked_name}' and save", QMessageBox.ButtonRole.AcceptRole)
        btn_current = box.addButton(f"Save '{open_name}' instead", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_switch)
        box.exec()
        if box.clickedButton() == btn_switch:
            return "switch"
        if box.clickedButton() == btn_current:
            return "current"
        return ""

    def _action_resolve_save_version(self, comment: str = "") -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        rst = self.resolve_bridge.get_state()
        if not rst.connected:
            ans = QMessageBox.question(
                self,
                "Save Version",
                "Resolve isn't running. Add a .drp file from disk instead?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._action_ingest_working_file()
            return

        link = self.active_snapshot.resolve_link
        on_mismatch = "error"
        if link and link.project_name and rst.project_name and rst.project_name != link.project_name:
            on_mismatch = self._ask_resolve_mismatch(link.project_name, rst.project_name)
            if not on_mismatch:
                return

        project_root, comp = self.active_project_root, self.active_component_path
        bridge, ws = self.resolve_bridge, self.workspace
        proj_label = (link.project_name if (link and on_mismatch != "current") else rst.project_name) or "Resolve"

        def _work() -> Any:
            return save_resolve_version(ws, bridge, project_root, comp, comment=comment, on_mismatch=on_mismatch)

        def _done(bundle: Any) -> None:
            self._refresh_component_triad()
            self._force_resolve_banner_refresh()
            self.show_status_message(f"✓ Saved version {bundle.version_label} (working/{bundle.version_label})")

        self._run_long_op(_work, _done, busy=f"Saving a version of '{proj_label}' from Resolve…", error_title="Save Version Failed")

    # Old name kept for callers/scripts
    _action_resolve_snapshot_drp = _action_resolve_save_version

    # ---- Restore (W7) ---------------------------------------------------------------------------------------
    def _action_restore_resolve_snapshot(self, version: int) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        bundle = next((v for v in self.active_snapshot.working_versions if v.version == version), None)
        if bundle is None or not bundle.primary_file:
            return
        drp_path = (self.active_project_root / self.active_component_path / bundle.primary_file).resolve()
        if not drp_path.is_file() or drp_path.suffix.lower() != ".drp":
            QMessageBox.warning(self, "Restore", f"No .drp file found in working/v{version:03d}/.")
            return
        dlg = ResolveRestoreSnapshotDialog(
            self,
            self.workspace,
            self.resolve_bridge,
            self.active_project_root,
            self.active_component_path,
            version,
            drp_path,
        )
        if dlg.exec() == ResolveRestoreSnapshotDialog.DialogCode.Accepted:
            self._refresh_component_triad()
            if dlg.relinked:
                self.show_status_message(
                    f"✓ Rolled back to v{version:03d}: linked to '{dlg.restored_project_name}' and saved as {dlg.new_version_label}"
                )
            else:
                self.show_status_message(f"✓ Opened a copy of v{version:03d} as '{dlg.restored_project_name}' in Resolve")

    def _action_export_from_resolve(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        dlg = ResolveExportPublishDialog(
            self,
            self.hub,
            self.workspace,
            self.resolve_bridge,
            default_project=self.active_project_name,
            default_component=self.active_component_path,
        )
        if dlg.exec() == ResolveExportPublishDialog.DialogCode.Accepted:
            self._refresh_component_triad()
            self.show_status_message("✓ Exported & published from DaVinci Resolve")

    def _list_project_filmcraft_files(self) -> list[tuple[str, Path]]:
        if not self.active_project_root or not self.active_project_root.is_dir():
            return []
        found: list[tuple[str, Path]] = []
        for comp in discover_project_components(self.active_project_root):
            snap = load_component_snapshot(self.active_project_root, comp)
            if not snap.working_versions:
                continue
            latest = snap.working_versions[-1]
            if not latest.primary_file:
                continue
            p = (self.active_project_root / comp / latest.primary_file).resolve()
            if (snap.software == "filmcraft" or p.suffix.lower() == ".fcproj") and p.is_file():
                found.append((comp, p))
        return found

    def _active_working_fcproj(
        self,
        version: Optional[int] = None,
        fallback_any_component: bool = False,
    ) -> Optional[Path]:
        if self.active_project_root and self.active_component_path and self.active_snapshot:
            if self.active_snapshot.software == "filmcraft" and self.active_snapshot.working_versions:
                ver = version if version is not None else self._selected_working_version()
                bundle = (
                    next((v for v in self.active_snapshot.working_versions if v.version == ver), None)
                    if ver is not None
                    else self.active_snapshot.working_versions[-1]
                )
                if bundle and bundle.primary_file:
                    p = (self.active_project_root / self.active_component_path / bundle.primary_file).resolve()
                    if p.suffix.lower() == ".fcproj" and p.is_file():
                        return p
        if fallback_any_component:
            candidates = self._list_project_filmcraft_files()
            if len(candidates) == 1:
                return candidates[0][1]
        return None

    def _action_import_dialog_filmcraft(self, version: Optional[int] = None) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        fcproj = self._active_working_fcproj(version=version)
        dlg = FilmCraftImportDialog(
            self,
            self.hub,
            self.workspace,
            self.filmcraft_bridge,
            active_fcproj=str(fcproj) if fcproj else "",
            default_project=self.active_project_name,
            default_component=self.active_component_path,
        )
        dlg.exec()

    def _action_export_from_filmcraft(self, version: Optional[int] = None) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        fcproj = self._active_working_fcproj(version=version)
        dlg = FilmCraftExportPublishDialog(
            self,
            self.hub,
            self.workspace,
            self.filmcraft_bridge,
            active_fcproj=str(fcproj) if fcproj else "",
            default_project=self.active_project_name,
            default_component=self.active_component_path,
        )
        if dlg.exec() == FilmCraftExportPublishDialog.DialogCode.Accepted:
            self._refresh_component_triad()
            self.show_status_message("✓ Exported & published from FilmCraft")

    def _action_reaper_increment_save(
        self,
        comment: str = "",
        silent: bool = False,
    ) -> Optional[VersionBundle]:
        if not self.reaper_bridge.is_connected():
            if not silent:
                QMessageBox.information(
                    self,
                    "REAPER Bridge Offline",
                    "REAPER Bridge is not currently running.\n\n"
                    "Start REAPER (with Obol Bridge enabled) to increment-save the active session directly.",
                )
            return None

        st = self.reaper_bridge.get_state()
        rpp_ctx = self.workspace.resolve_working_file_context(Path(st.active_rpp)) if st.active_rpp else None
        if rpp_ctx is not None:
            target_proot = rpp_ctx.project_root
            target_comp = rpp_ctx.component_path
            src_ver: Optional[int] = rpp_ctx.working_version
        else:
            target_proot = self.active_project_root
            target_comp = self.active_component_path
            src_ver = self._selected_working_version() if self.triad_tabs.currentIndex() == 0 else None

        if not target_proot or not target_comp:
            if not silent:
                QMessageBox.warning(
                    self,
                    "Increment Save in REAPER",
                    "Select an Obol component (or open a working .rpp inside an Obol project) first.",
                )
            return None

        prep = self.workspace.prepare_next_working_version(
            target_proot,
            target_comp,
            source_version=src_ver,
            extension=".rpp",
        )
        target_rpp = Path(prep["primary_file"])
        ver_dir = Path(prep["version_dir"])
        bridge = self.reaper_bridge
        result_holder: list[VersionBundle] = []

        def _work() -> tuple[Any, VersionBundle]:
            try:
                save_res = bridge.save_project_as(target_rpp, ensure_open=True)
                if not target_rpp.is_file():
                    raise FileNotFoundError(f"REAPER did not write target file: {target_rpp}")
            except Exception:
                if ver_dir.is_dir() and not any(ver_dir.iterdir()):
                    ver_dir.rmdir()
                raise
            bundle = self.workspace.register_saved_working_version(
                target_proot,
                target_comp,
                version=int(prep["version"]),
                primary_file=target_rpp,
                parent_version=int(prep["parent_version"]),
                comment=comment or f"Increment saved from REAPER ({prep['version_label']})",
            )
            return save_res, bundle

        def _done(res: tuple[Any, VersionBundle]) -> None:
            save_res, bundle = res
            result_holder.append(bundle)
            self._refresh_component_triad()
            if save_res.get("reloaded") or not save_res.get("switched_in_place", True):
                ver_txt = str(save_res.get("reaper_version") or st.reaper_version or "").strip()
                ver_label = f"REAPER {ver_txt}" if ver_txt else "this REAPER version"
                self.show_status_message(
                    f"✓ Increment saved {target_comp}/working/{bundle.version_label} "
                    f"(reloaded — {ver_label} lacks in-place Save As; upgrade to REAPER 7.34+)"
                )
            else:
                self.show_status_message(f"✓ Increment saved REAPER session as {target_comp}/working/{bundle.version_label}")

        def _error(exc: Exception) -> None:
            self.show_status_message(f"✗ Increment Save Failed: {exc}", level="error")
            if not silent:
                QMessageBox.warning(self, "Increment Save Failed", str(exc))

        run_with_busy_state(
            self,
            _work,
            on_success=_done,
            on_error=_error,
            disable_widgets=[self.central_stack],
            busy_message=f"Saving REAPER session as {prep['version_label']}…",
            status_callback=self.show_status_message,
        )
        # Offscreen/tests run synchronously and get the bundle back; on desktop the result arrives via _done.
        return result_holder[0] if result_holder else None

    def _action_collect_external_media(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        ver = self._selected_working_version() if self.triad_tabs.currentIndex() == 0 else None
        sw = self.active_snapshot.software if self.active_snapshot else ""
        dcc_lbl = "FilmCraft" if sw == "filmcraft" else "Reaper"
        ext_lbl = ".fcproj" if sw == "filmcraft" else ".rpp"
        externals = self.workspace.scan_external_dependencies(
            self.active_project_root, self.active_component_path, working_version=ver
        )
        if not externals:
            self.show_status_message(f"✓ {dcc_lbl}: all media in the {ext_lbl} is already inside repo/")
            return
        msg = "\n".join(f"• {d.raw_reference} → repo/{d.suggested_category}/{d.suggested_asset_name}/v001/" for d in externals)
        ans = QMessageBox.question(
            self,
            "Collect External Media into Repo",
            f"Found {len(externals)} external reference(s) outside repo/:\n\n{msg}\n\nIngest all into repo/ and relink {ext_lbl}?",
        )
        if ans == QMessageBox.StandardButton.Yes:
            project_root, comp = self.active_project_root, self.active_component_path

            def _done(collected: Any) -> None:
                self._refresh_component_triad()
                self.show_status_message(f"✓ Collected {len(collected)} media file(s) into repo/")

            self._run_long_op(
                lambda: self.workspace.collect_external_dependencies(project_root, comp, working_version=ver),
                _done,
                busy=f"Collecting {len(externals)} external media file(s) into repo/…",
                error_title="Collect Media Failed",
            )
