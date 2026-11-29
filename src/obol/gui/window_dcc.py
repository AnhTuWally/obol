"""DCC integration: background status polling, Exchange Bar, send/export, REAPER/Resolve/FilmCraft actions.

Mixed into `ObolMainWindow` (see app.py); methods rely on widgets and state created there."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt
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
)
from obol.gui.tokens import (
    ICON_SM,
    INFO_PALE,
    TEXT_SECONDARY,
)
from obol.plugins.resolve_bridge import ResolveSessionState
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

    def _choose_dcc_option(self, title: str, prompt: str, labels: list[str]) -> Optional[int]:
        chosen, ok = QInputDialog.getItem(self, title, prompt, labels, 0, False)
        if not ok or not chosen or chosen not in labels:
            return None
        return labels.index(chosen)

    def _make_dcc_send_context(self) -> DCCSendContext:
        return DCCSendContext(
            hub=self.hub,
            workspace=self.workspace,
            project_root=self.active_project_root,
            project_name=self.active_project_name,
            component_path=self.active_component_path,
            component_software=(self.active_snapshot.software if self.active_snapshot else ""),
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

        # Update Send button
        tab_idx = self.triad_tabs.currentIndex()
        paths = self._selected_sendable_paths()
        has_files = bool(paths)
        can_send = bool(self.active_snapshot is not None and has_files and active is not None)
        self.dcc_send_btn.setEnabled(can_send)

        if tab_idx == 0:
            self.dcc_send_btn.setText("Send (Repo/Published)")
            self.dcc_send_btn.setIcon(get_icon("send", TEXT_SECONDARY, ICON_SM))
            if self.dcc_send_btn.objectName():
                self.dcc_send_btn.setObjectName("")
                repolish(self.dcc_send_btn)
            self.dcc_send_btn.setToolTip(
                "Switch to Repo Assets or Published tab to send media to a DCC (Ctrl+D)"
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

        # Update Media Manager & Export buttons
        export_key = self._resolve_export_dcc_key(active)
        label_map = {"reaper": "REAPER", "resolve": "Resolve", "filmcraft": "FilmCraft"}
        if hasattr(self, "dcc_media_btn"):
            self.dcc_media_btn.setEnabled(self.active_project_root is not None or active is not None)
            self.dcc_media_btn.setIcon(get_icon("layers", TEXT_SECONDARY, ICON_SM))
            if export_key:
                media_label = label_map.get(export_key) or (active.target.display_name if active else export_key.title())
                self.dcc_media_btn.setText(f"Media ({media_label})…")
                self.dcc_media_btn.setToolTip(
                    f"Inspect loaded media in {media_label}, check for updates, and version up or down (Ctrl+M)"
                )
            else:
                self.dcc_media_btn.setText("Media…")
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
    ) -> DCCSendResult:
        res = self.send_registry.send(target_key, paths, mode_id, self._make_dcc_send_context())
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
            return
        if self._cached_dcc_targets is None:
            self._cached_dcc_targets = self.send_registry.resolve_targets(self._make_dcc_send_context())
        active = self._cached_dcc_targets[0]
        if active is None:
            self.show_status_message("No active DCC target — select a DCC in the DCC bar first")
            return
        mode_id = str(self.dcc_mode_combo.currentData() or active.default_mode.id)
        self._dispatch_send_to_dcc(active.target.key, paths, mode_id=mode_id)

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

        dlg = DCCMediaManagerDialog(
            self,
            self.hub,
            self.workspace,
            self.media_registry,
            initial_dcc=dcc_key,
            project_root=self.active_project_root,
            project_name=self.active_project_name,
            component_path=self.active_component_path,
            target_file=target_file,
        )
        dlg.exec()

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
        sig = (
            snap.component_path,
            link.project_name if link else "",
            link.database_name if link else "",
            link.folder_path if link else "",
            bool(rst.connected),
            rst.project_name,
            rst.timeline_name,
        )
        if sig == getattr(self, "_resolve_banner_sig", None):
            return
        self._resolve_banner_sig = sig

        if link and link.project_name:
            loc_parts = [p for p in (link.database_name, link.folder_path) if p]
            loc_txt = f"  <span style='color:#9ca3af'>({' / '.join(loc_parts)})</span>" if loc_parts else ""
            self.resolve_banner_title.setText(f"<b>Resolve Project:</b> {link.project_name}{loc_txt}")
            if rst.connected and rst.project_name == link.project_name:
                tl_txt = f" • Timeline: {rst.timeline_name}" if rst.timeline_name else ""
                self.resolve_banner_sub.setText(f"Live in DaVinci Resolve{tl_txt}")
                self.resolve_banner_status_pill.setText("Active in Resolve")
                self.resolve_banner_status_pill.setObjectName("StatusPillOnline")
                self.resolve_open_btn.setText("Open in Resolve")
            elif rst.connected:
                other = rst.project_name or "(Project Manager)"
                self.resolve_banner_sub.setText(f"Currently open in Resolve: {other}")
                self.resolve_banner_status_pill.setText("Other Project Open")
                self.resolve_banner_status_pill.setObjectName("StatusPillLocal")
                self.resolve_open_btn.setText("Switch in Resolve")
            else:
                self.resolve_banner_sub.setText("Resolve is offline — click Open in Resolve to launch & queue this project.")
                self.resolve_banner_status_pill.setText("Resolve Offline")
                self.resolve_banner_status_pill.setObjectName("StatusPillOffline")
                self.resolve_open_btn.setText("Open in Resolve")
        else:
            self.resolve_banner_title.setText("<b>Resolve Project:</b> Not linked")
            self.resolve_banner_sub.setText(
                "Link an existing Resolve project or create a new one so Obol opens it consistently."
            )
            self.resolve_banner_status_pill.setText("Not Linked")
            self.resolve_banner_status_pill.setObjectName("StatusPillLocal")
            self.resolve_open_btn.setText("Link & Open…")

        st_obj = self.resolve_banner_status_pill.style()
        st_obj.unpolish(self.resolve_banner_status_pill)
        st_obj.polish(self.resolve_banner_status_pill)

    def _action_link_resolve_project(self) -> None:
        if not self.active_project_root or not self.active_component_path:
            return
        dlg = ResolveProjectLinkDialog(
            self,
            self.hub,
            self.workspace,
            self.resolve_bridge,
            self.active_project_root,
            self.active_component_path,
        )
        if dlg.exec() == ResolveProjectLinkDialog.DialogCode.Accepted:
            self._refresh_component_triad()
            if dlg.unlinked:
                self.show_status_message("Unlinked DaVinci Resolve project")
            elif dlg.saved_link:
                self.show_status_message(f"✓ Linked Resolve project '{dlg.saved_link.project_name}'")

    def _action_open_resolve_project(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        link = self.active_snapshot.resolve_link
        if link is None or not link.project_name:
            self._action_link_resolve_project()
            return

        latest_drp: Optional[Path] = None
        if self.active_snapshot.working_versions:
            last_w = self.active_snapshot.working_versions[-1]
            cand = (self.active_project_root / self.active_component_path / last_w.primary_file).resolve()
            if cand.is_file() and cand.suffix.lower() == ".drp":
                latest_drp = cand

        if self.resolve_bridge.is_connected():
            try:
                with busy_cursor():
                    res = self.resolve_bridge.open_project(
                        link.project_name,
                        database_name=link.database_name,
                        database_type=link.database_type,
                        folder_path=link.folder_path,
                        create_if_missing=False,
                    )
            except Exception as exc:
                QMessageBox.warning(self, "Open in Resolve", str(exc))
                return

            if res.get("opened"):
                self._refresh_resolve_project_banner()
                msg = (
                    f"✓ '{link.project_name}' is already open in DaVinci Resolve"
                    if res.get("already_open")
                    else f"✓ Opened '{link.project_name}' in DaVinci Resolve"
                )
                self.show_status_message(msg)
                return

            if res.get("missing"):
                box = QMessageBox(self)
                box.setWindowTitle("Resolve Project Not Found")
                box.setIcon(QMessageBox.Icon.Question)
                box.setText(
                    f"DaVinci Resolve project '{link.project_name}' was not found in the Project Library on this machine."
                )
                btn_import = None
                if latest_drp is not None:
                    last_lbl = self.active_snapshot.working_versions[-1].version_label
                    btn_import = box.addButton(
                        f"Import Latest .drp ({last_lbl}) & Open",
                        QMessageBox.ButtonRole.AcceptRole,
                    )
                btn_create = box.addButton("Create Empty Project & Open", QMessageBox.ButtonRole.ActionRole)
                btn_relink = box.addButton("Link Different Project…", QMessageBox.ButtonRole.ActionRole)
                box.addButton(QMessageBox.StandardButton.Cancel)
                box.exec()
                clicked = box.clickedButton()
                bridge = self.resolve_bridge
                if btn_import is not None and clicked == btn_import:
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
                        lambda _r: (
                            self._refresh_resolve_project_banner(),
                            self.show_status_message(f"✓ Imported latest .drp and opened '{link.project_name}' in Resolve"),
                        ),
                        busy=f"Importing .drp into Resolve as '{link.project_name}'…",
                        error_title="Open in Resolve Failed",
                    )
                elif clicked == btn_create:
                    self._run_long_op(
                        lambda: bridge.create_project(
                            link.project_name,
                            database_name=link.database_name,
                            database_type=link.database_type,
                            folder_path=link.folder_path,
                        ),
                        lambda _r: (
                            self._refresh_resolve_project_banner(),
                            self.show_status_message(f"✓ Created & opened '{link.project_name}' in DaVinci Resolve"),
                        ),
                        busy=f"Creating Resolve project '{link.project_name}'…",
                        error_title="Open in Resolve Failed",
                    )
                elif clicked == btn_relink:
                    self._action_link_resolve_project()
                return

            # Connected but neither opened nor missing: don't launch a second Resolve instance.
            err = str(res.get("error") or res.get("message") or "Resolve did not confirm the project switch")
            self.show_status_message(f"⚠ Could not open '{link.project_name}' in Resolve: {err}", 8000)
            return

        # Resolve is currently offline -> stage pending_open.json and launch Resolve app
        try:
            self.resolve_bridge.open_or_stage_project(
                link.project_name,
                database_name=link.database_name,
                database_type=link.database_type,
                folder_path=link.folder_path,
                create_if_missing=False,
                latest_drp=latest_drp,
                launch_if_offline=True,
                wait_studio_s=0.0,
            )
            # Non-modal: the hint lives in the status bar (and its tooltip) instead of a blocking box.
            self.status_feedback_label.setToolTip(
                "Resolve Studio: once Resolve has loaded, click 'Open in Resolve' again.\n"
                "Resolve Free: run Workspace → Scripts → Utility → 'Obol - Open Linked Project' "
                "(or start 'Obol - Live Bridge') inside Resolve."
            )
            self.show_status_message(
                f"Launched DaVinci Resolve • Queued '{link.project_name}' — click Open in Resolve again once it has loaded",
                10000,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Launch DaVinci Resolve", str(exc))

    def _action_resolve_snapshot_drp(self) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        rst = self.resolve_bridge.get_state()
        if not rst.connected:
            ans = QMessageBox.question(
                self,
                "Resolve Offline — Snapshot .drp",
                "DaVinci Resolve is not currently connected.\n\n"
                "To snapshot a live Resolve project into working/vNNN/, connect via Resolve Studio or run "
                "'Obol - Snapshot Working .drp' inside Resolve.\n\n"
                "Would you like to ingest an existing .drp file from disk instead?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._action_ingest_working_file()
            return

        link = self.active_snapshot.resolve_link
        if link and link.project_name and rst.project_name and rst.project_name != link.project_name:
            box = QMessageBox(self)
            box.setWindowTitle("Different Resolve Project Open")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(
                f"This component is linked to '{link.project_name}', but Resolve currently has '{rst.project_name}' open."
            )
            btn_switch = box.addButton(f"Switch to '{link.project_name}' & Snapshot", QMessageBox.ButtonRole.AcceptRole)
            btn_current = box.addButton(f"Snapshot '{rst.project_name}' Anyway", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() == btn_switch:
                try:
                    self.resolve_bridge.open_project(
                        link.project_name,
                        database_name=link.database_name,
                        database_type=link.database_type,
                        folder_path=link.folder_path,
                    )
                    rst = self.resolve_bridge.get_state()
                except Exception as exc:
                    QMessageBox.warning(self, "Switch Resolve Project Failed", str(exc))
                    return
            elif box.clickedButton() != btn_current:
                return

        proj_label = rst.project_name or (link.project_name if link else "Resolve")
        tmp_drp = self.resolve_bridge.tmp_dir / f"{self.active_component_path.split('/')[-1]}_snapshot.drp"
        project_root, comp = self.active_project_root, self.active_component_path
        bridge = self.resolve_bridge

        def _work() -> Any:
            bridge.export_project_drp(tmp_drp, with_stills_and_luts=True, save_first=True)
            if not tmp_drp.is_file():
                raise RuntimeError("Resolve did not write the .drp snapshot file.")
            custom_meta = {
                "resolve_project": proj_label,
                "resolve_database": rst.database_name,
                "resolve_folder": rst.folder_path,
                "resolve_timeline": rst.timeline_name,
            }
            custom_meta = {k: v for k, v in custom_meta.items() if v}
            bundle = self.workspace.ingest_working_files(
                project_root=project_root,
                component_path=comp,
                source_paths=[tmp_drp],
                comment=f"Resolve .drp snapshot ({proj_label})",
                copy_mode="move",
                custom=custom_meta,
            )
            if link is None and rst.project_name:
                from obol.core.models import ResolveProjectLink

                self.workspace.set_resolve_link(
                    project_root,
                    comp,
                    ResolveProjectLink(
                        project_name=rst.project_name,
                        database_name=rst.database_name,
                        database_type=rst.database_type,
                        folder_path=rst.folder_path,
                    ),
                )
            return bundle

        def _done(bundle: Any) -> None:
            self._refresh_component_triad()
            self.show_status_message(f"✓ Saved Resolve .drp snapshot → working/{bundle.version_label}")

        self._run_long_op(
            _work, _done, busy=f"Exporting .drp snapshot of '{proj_label}' from Resolve…", error_title="Snapshot .drp Failed"
        )

    def _action_restore_resolve_snapshot(self, version: int) -> None:
        if not self.active_project_root or not self.active_component_path or not self.active_snapshot:
            return
        bundle = next((v for v in self.active_snapshot.working_versions if v.version == version), None)
        if bundle is None or not bundle.primary_file:
            return
        drp_path = (self.active_project_root / self.active_component_path / bundle.primary_file).resolve()
        if not drp_path.is_file() or drp_path.suffix.lower() != ".drp":
            QMessageBox.warning(self, "Restore Snapshot", f"No .drp file found in working/v{version:03d}/.")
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
            self.show_status_message(f"✓ Imported v{version:03d} snapshot as '{dlg.restored_project_name}' in Resolve")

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
