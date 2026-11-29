"""Automated unit and headless Qt integration tests for DaVinci Resolve integration."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from obol.cli.main import run_cli
from obol.core.hub import ObolHub
from obol.core.models import ResolveProjectLink, default_software_profiles
from obol.core.storage import load_component_snapshot, read_component_history
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.resolve_dialogs import (
    ResolveExportPublishDialog,
    ResolveImportDialog,
    ResolveLinkThisProjectDialog,
    ResolveLinkedProjectsPickerDialog,
    ResolveProjectLinkDialog,
    ResolveRestoreSnapshotDialog,
)
from obol.plugins.integrations import DCCIntegrationManager
from obol.plugins.resolve_bridge import ResolveBridgeClient, is_pending_open_stale
from obol.plugins.resolve_installer import ResolveInstaller
from obol.plugins.resolve_scripts import (
    LEGACY_RESOLVE_UTILITY_SCRIPTS,
    RESOLVE_UTILITY_SCRIPTS,
    render_resolve_lib_lua,
    render_resolve_publish_action_lua,
)
from obol.plugins.resolve_snapshot import (
    ResolveOfflineError,
    ResolveProjectMismatchError,
    save_resolve_version,
)


class _MockClip:
    def __init__(self, name: str, file_path: str, media_id: str = "m1") -> None:
        self._name = name
        self._file_path = file_path
        self._media_id = media_id
        self.meta: dict[str, str] = {}

    def GetName(self) -> str:
        return self._name

    def GetClipProperty(self, key: str) -> str:
        if key == "File Path":
            return self._file_path
        return ""

    def GetMediaId(self) -> str:
        return self._media_id

    def SetThirdPartyMetadata(self, data: dict[str, str]) -> bool:
        self.meta.update(data)
        return True

    def ReplaceClipPreserveSubClip(self, new_path: str) -> bool:
        self._file_path = new_path
        return True


class _MockFolder:
    def __init__(self, name: str) -> None:
        self._name = name
        self._clips: list[_MockClip] = []
        self._subs: list[_MockFolder] = []

    def GetName(self) -> str:
        return self._name

    def GetClipList(self) -> list[_MockClip]:
        return list(self._clips)

    def GetSubFolderList(self) -> list[_MockFolder]:
        return list(self._subs)


class _MockMediaPool:
    def __init__(self) -> None:
        self.root = _MockFolder("Master")
        self.current = self.root
        self.appended: list[_MockClip] = []

    def GetRootFolder(self) -> _MockFolder:
        return self.root

    def GetCurrentFolder(self) -> _MockFolder:
        return self.current

    def SetCurrentFolder(self, folder: _MockFolder) -> bool:
        self.current = folder
        return True

    def AddSubFolder(self, parent: _MockFolder, name: str) -> _MockFolder:
        sub = _MockFolder(name)
        parent._subs.append(sub)
        return sub

    def ImportMedia(self, paths: list[str]) -> list[_MockClip]:
        imported: list[_MockClip] = []
        for idx, p in enumerate(paths):
            c = _MockClip(Path(p).name, p, media_id=f"clip_{idx}")
            self.current._clips.append(c)
            imported.append(c)
        return imported

    def AppendToTimeline(self, clips: list[_MockClip]) -> list[str]:
        self.appended.extend(clips)
        return ["tl_item"]


class _MockTimeline:
    def GetName(self) -> str:
        return "Edit_v001"


class _MockProject:
    def __init__(self, name: str = "MusicVideo_Resolve") -> None:
        self._name = name
        self.media_pool = _MockMediaPool()
        self.timeline = _MockTimeline()
        self.render_settings: dict[str, Any] = {}
        self.loaded_preset = ""
        self.jobs: list[str] = []

    def GetName(self) -> str:
        return self._name

    def GetMediaPool(self) -> _MockMediaPool:
        return self.media_pool

    def GetCurrentTimeline(self) -> _MockTimeline:
        return self.timeline

    def GetRenderPresetList(self) -> list[str]:
        return ["H.264 Master", "ProRes 422 HQ"]

    def GetQuickExportRenderPresets(self) -> list[str]:
        return ["H.264 Master", "YouTube 1080p"]

    def LoadRenderPreset(self, name: str) -> bool:
        self.loaded_preset = name
        return True

    def SetRenderSettings(self, settings: dict[str, Any]) -> bool:
        self.render_settings.update(settings)
        return True

    def AddRenderJob(self) -> str:
        jid = f"job_{len(self.jobs) + 1}"
        self.jobs.append(jid)
        return jid

    def StartRendering(self, job_id: str) -> bool:
        out_dir = Path(self.render_settings["TargetDir"])
        cname = self.render_settings.get("CustomName") or "render"
        (out_dir / f"{cname}.mp4").write_bytes(b"MP4DATA")
        return True

    def IsRenderingInProgress(self) -> bool:
        return False

    def GetRenderJobStatus(self, job_id: str) -> dict[str, Any]:
        return {"JobStatus": "Complete", "CompletionPercentage": 100}

    def RenderWithQuickExport(self, preset: str, params: dict[str, Any]) -> dict[str, Any]:
        out_dir = Path(params["TargetDir"])
        cname = params.get("CustomName") or "quick"
        (out_dir / f"{cname}.mov").write_bytes(b"MOVDATA")
        return {"status": "Complete"}

    def ExportCurrentFrameAsStill(self, file_path: str) -> bool:
        Path(file_path).write_bytes(b"PNGDATA")
        return True


class _MockProjectManager:
    def __init__(self, project: _MockProject) -> None:
        self.project = project
        self.projects: dict[str, _MockProject] = {project.GetName(): project}
        self.databases: list[dict[str, str]] = [
            {"DbName": "Local Database", "DbType": "Disk"},
            {"DbName": "Studio_PG", "DbType": "PostgreSQL"},
        ]
        self.current_db: dict[str, str] = dict(self.databases[0])
        self.folders: set[str] = {"Obol"}
        self.current_folder: str = "root"
        self.saved_count = 0
        self.exported_drp = ""
        self.imported_drps: list[tuple[str, str]] = []

    def GetCurrentDatabase(self) -> dict[str, str]:
        return dict(self.current_db)

    def GetDatabaseList(self) -> list[dict[str, str]]:
        return [dict(d) for d in self.databases]

    def SetCurrentDatabase(self, db_info: dict[str, Any]) -> bool:
        for d in self.databases:
            if d["DbName"] == db_info.get("DbName"):
                self.current_db = dict(d)
                return True
        return False

    def GotoRootFolder(self) -> bool:
        self.current_folder = "root"
        return True

    def GetCurrentFolder(self) -> str:
        return self.current_folder

    def GetFolderListInCurrentFolder(self) -> list[str]:
        return sorted(self.folders)

    def CreateFolder(self, name: str) -> bool:
        self.folders.add(name)
        return True

    def OpenFolder(self, name: str) -> bool:
        if name in self.folders:
            self.current_folder = name
            return True
        return False

    def GetProjectListInCurrentFolder(self) -> list[str]:
        return sorted(self.projects.keys())

    def GetCurrentProject(self) -> _MockProject:
        return self.project

    def LoadProject(self, proj_name: str) -> Any:
        found = self.projects.get(proj_name)
        if found is None:
            return None
        self.project = found
        return found

    def CreateProject(self, proj_name: str) -> Any:
        if proj_name in self.projects:
            return None
        p = _MockProject(name=proj_name)
        self.projects[proj_name] = p
        self.project = p
        return p

    def SaveProject(self) -> bool:
        self.saved_count += 1
        return True

    def ImportProject(self, file_path: str, proj_name: str = "") -> bool:
        target = proj_name or Path(file_path).stem
        if target in self.projects or not Path(file_path).is_file():
            return False
        self.projects[target] = _MockProject(name=target)
        self.imported_drps.append((file_path, target))
        return True

    def ExportProject(self, proj_name: str, file_path: str, with_stills: bool = True) -> bool:
        self.exported_drp = file_path
        Path(file_path).write_bytes(b"DRPDATA")
        return True


class _MockResolveApp:
    def __init__(self) -> None:
        self.project = _MockProject()
        self.pm = _MockProjectManager(self.project)
        self.opened_page = "edit"

    def GetProductName(self) -> str:
        return "DaVinci Resolve Studio"

    def GetVersionString(self) -> str:
        return "19.1.0"

    def GetCurrentPage(self) -> str:
        return self.opened_page

    def OpenPage(self, page: str) -> bool:
        self.opened_page = page
        return True

    def GetProjectManager(self) -> _MockProjectManager:
        return self.pm


class TestResolveIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.ws = ObolWorkspace(self.hub)
        self.bridge = ResolveBridgeClient(self.hub, allow_studio_api=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_orphaned_bridge_heartbeat_is_offline(self) -> None:
        self.bridge.state_path.parent.mkdir(parents=True, exist_ok=True)

        # Newer bridge explicitly reports Resolve gone.
        self.bridge.state_path.write_text(
            json.dumps({"connected": True, "resolve_alive": False, "heartbeat": time.time()}), encoding="utf-8"
        )
        self.assertFalse(self.bridge.is_connected())

        # Legacy loop orphaned in fuscript.exe: fresh heartbeat, empty version, no Resolve process.
        legacy = {"connected": True, "heartbeat": time.time(), "product_name": "DaVinci Resolve", "version": ""}
        self.bridge.state_path.write_text(json.dumps(legacy), encoding="utf-8")
        with patch("obol.plugins.resolve_bridge.is_resolve_running", return_value=False):
            self.assertFalse(self.bridge.is_connected())
        self.assertTrue(self.bridge.stop_flag_path.is_file())

        # Same legacy state while Resolve really is running stays connected.
        self.bridge.stop_flag_path.unlink()
        fresh = ResolveBridgeClient(self.hub, allow_studio_api=False)
        with patch("obol.plugins.resolve_bridge.is_resolve_running", return_value=True):
            self.assertTrue(fresh.is_connected())
        self.assertFalse(fresh.stop_flag_path.exists())

    def test_start_bridge_lua_takes_over_and_exits_without_resolve(self) -> None:
        from obol.plugins.resolve_scripts import render_resolve_start_bridge_lua

        lua = render_resolve_start_bridge_lua()
        self.assertIn("bridge_owner.txt", lua)
        self.assertIn("resolve_alive", lua)
        self.assertNotIn("Obol Bridge is already running", lua)

    def test_resolve_profile_template_and_plugin(self) -> None:
        profiles = default_software_profiles()
        self.assertIn("resolve", profiles)
        self.assertEqual(profiles["resolve"].plugin, "resolve")
        self.assertIn(".drp", profiles["resolve"].extensions)

        tm = self.hub.template_manager
        task_tpls = tm.list_task_templates()
        self.assertIn("resolve_video", task_tpls)
        self.assertEqual(task_tpls["resolve_video"].software, "resolve")

        plug = self.hub.plugin_registry.get("resolve")
        self.assertEqual(plug.name, "resolve")
        proj = self.ws.init_project("dvr_proj", self.root / "dvr_proj")
        snap = self.ws.create_component(proj, "edit", task_template="resolve_video")
        self.assertEqual(snap.software, "resolve")
        # Resolve manages projects in its database; without a real .drp seed, no placeholder .drp should be created
        self.assertEqual(snap.working_versions, [])

    def test_resolve_bridge_file_ipc_and_bindings(self) -> None:
        self.bridge.set_project_binding("ResolveProjA", "mv_proj", "video/edit")
        self.assertEqual(
            self.bridge.get_project_binding("ResolveProjA"),
            {"project_name": "mv_proj", "component_path": "video/edit"},
        )

        self.assertFalse(self.bridge.is_connected())
        self.bridge.state_path.write_text(
            json.dumps({
                "connected": True,
                "heartbeat": time.time(),
                "product_name": "DaVinci Resolve",
                "version": "19.1",
                "project_name": "ResolveProjA",
                "timeline_name": "MainCut",
                "current_page": "edit",
                "current_bin": "Master",
                "render_presets": ["H.264 Master"],
                "quick_export_presets": ["ProRes 422"],
            }),
            encoding="utf-8",
        )
        st = self.bridge.get_state()
        self.assertTrue(st.connected)
        self.assertEqual(st.mode, "lua_bridge")
        self.assertEqual(st.project_name, "ResolveProjA")

        stop_evt = threading.Event()

        def _mock_lua_daemon() -> None:
            while not stop_evt.is_set():
                for f in sorted(self.bridge.inbox_dir.glob("*.json")):
                    req = json.loads(f.read_text(encoding="utf-8"))
                    f.unlink(missing_ok=True)
                    act = req["action"]
                    if act == "query_media_pool":
                        resp = {
                            "id": req["id"],
                            "ok": True,
                            "result": {"items": [{"name": "a.wav", "file_path": "D:/a.wav", "bin_path": "Master"}]},
                        }
                    else:
                        resp = {"id": req["id"], "ok": True, "result": {"echo": act, "params": req["params"]}}
                    (self.bridge.outbox_dir / f"{req['id']}.json").write_text(json.dumps(resp), encoding="utf-8")
                time.sleep(0.02)

        t = threading.Thread(target=_mock_lua_daemon, daemon=True)
        t.start()
        try:
            clip = self.root / "clip.mov"
            clip.write_bytes(b"MOV")
            r_imp = self.bridge.import_media([clip], bin_path="Obol/edit/repo", append_to_timeline=True)
            self.assertEqual(r_imp["params"]["bin_path"], "Obol/edit/repo")
            self.assertTrue(r_imp["params"]["append_to_timeline"])

            items = self.bridge.query_media_pool()
            self.assertEqual(len(items), 1)

            r_rep = self.bridge.replace_media_pool_clips({str(clip): str(clip)})
            self.assertEqual(r_rep["echo"], "replace_media_pool_clips")

            r_ren = self.bridge.render_deliver_job(self.root / "pub", custom_name="main_v001", preset_name="H.264 Master")
            self.assertEqual(r_ren["params"]["preset_name"], "H.264 Master")

            r_qe = self.bridge.render_quick_export(self.root / "pub", preset_name="ProRes 422", custom_name="qe_v001")
            self.assertEqual(r_qe["echo"], "render_quick_export")

            r_st = self.bridge.stage_deliver_page(self.root / "pub", custom_name="stage_v001", add_job=True)
            self.assertTrue(r_st["params"]["add_job"])

            r_still = self.bridge.export_current_still(self.root / "pub" / "still.png")
            self.assertEqual(r_still["echo"], "export_current_still")

            r_drp = self.bridge.export_project_drp(self.root / "snap.drp")
            self.assertEqual(r_drp["echo"], "export_project_drp")
        finally:
            stop_evt.set()
            t.join(timeout=2.0)

        self.bridge.stop_lua_bridge()
        self.assertTrue(self.bridge.stop_flag_path.is_file())

        with self.assertRaises(TimeoutError):
            self.bridge.send_command("query_media_pool", {}, timeout_s=0.25)
        self.assertEqual(list(self.bridge.inbox_dir.glob("*.json")), [])

    def test_resolve_bridge_direct_studio_mock(self) -> None:
        mock_res = _MockResolveApp()
        studio_bridge = ResolveBridgeClient(self.hub, allow_studio_api=False, studio_resolve_obj=mock_res)

        st = studio_bridge.get_state()
        self.assertTrue(st.connected)
        self.assertEqual(st.mode, "studio_api")
        self.assertEqual(st.project_name, "MusicVideo_Resolve")
        self.assertEqual(st.render_presets, ["H.264 Master", "ProRes 422 HQ"])

        v1_clip = self.root / "audio_v001.wav"
        v2_clip = self.root / "audio_v002.wav"
        v1_clip.write_bytes(b"WAV1")
        v2_clip.write_bytes(b"WAV2")

        res_imp = studio_bridge.import_media(
            [v1_clip],
            bin_path="Obol/audio/published",
            append_to_timeline=True,
            asset_meta={"component": "audio"},
        )
        self.assertEqual(res_imp["imported"], 1)
        self.assertEqual(res_imp["bin"], "Obol/audio/published")
        self.assertEqual(len(mock_res.project.media_pool.appended), 1)

        pool_items = studio_bridge.query_media_pool()
        self.assertEqual(len(pool_items), 1)
        self.assertEqual(pool_items[0]["bin_path"], "Master/Obol/audio/published")

        res_rep = studio_bridge.replace_media_pool_clips({str(v1_clip): str(v2_clip)})
        self.assertEqual(res_rep["replaced"], 1)

        out_dir = self.root / "deliver_out"
        r_del = studio_bridge.render_deliver_job(out_dir, custom_name="main_v001", preset_name="ProRes 422 HQ")
        self.assertEqual(len(r_del["rendered_files"]), 1)
        self.assertTrue((out_dir / "main_v001.mp4").is_file())

        r_qe = studio_bridge.render_quick_export(out_dir, preset_name="H.264 Master", custom_name="quick_v001")
        self.assertEqual(len(r_qe["rendered_files"]), 1)

        r_stage = studio_bridge.stage_deliver_page(out_dir, custom_name="staged_v001", add_job=True)
        self.assertEqual(mock_res.opened_page, "deliver")
        self.assertTrue(r_stage["job_id"])

        still_file = out_dir / "frame.png"
        studio_bridge.export_current_still(still_file)
        self.assertTrue(still_file.is_file())

        drp_file = self.root / "proj.drp"
        studio_bridge.export_project_drp(drp_file)
        self.assertTrue(drp_file.is_file())

    def test_resolve_installer_install_idempotent_and_uninstall(self) -> None:
        scripts_dir = self.root / "ResolveScripts"
        (scripts_dir / "Utility").mkdir(parents=True, exist_ok=True)
        user_script = scripts_dir / "Utility" / "MyCustomTool.lua"
        user_script.write_text("-- keep me\n", encoding="utf-8")

        fake_exe = self.root / "Resolve.exe"
        fake_exe.write_bytes(b"MZ")

        inst = ResolveInstaller(self.hub)
        st1 = inst.install(scripts_dir=scripts_dir, executable_override=str(fake_exe), allow_studio_api=False)
        self.assertTrue(st1["all_scripts_installed"])
        self.assertEqual(len(st1["scripts_installed"]), len(RESOLVE_UTILITY_SCRIPTS))
        self.assertTrue(st1["deliver_script_installed"])
        self.assertTrue((scripts_dir / "Utility" / "Obol" / "obol_resolve_config.lua").is_file())
        self.assertTrue((scripts_dir / "Utility" / "Obol" / "obol_resolve_lib.lua").is_file())
        self.assertEqual(self.hub.get_software_profile("resolve").executable, str(fake_exe))

        # Idempotent re-install
        st2 = inst.install(scripts_dir=scripts_dir, allow_studio_api=False)
        self.assertTrue(st2["all_scripts_installed"])

        # Uninstall leaves unrelated user scripts untouched
        st_un = inst.uninstall(scripts_dir=scripts_dir, allow_studio_api=False)
        self.assertEqual(st_un["scripts_installed"], [])
        self.assertFalse(st_un["deliver_script_installed"])
        self.assertFalse((scripts_dir / "Utility" / "Obol").exists())
        self.assertTrue(user_script.is_file())

    def test_resolve_cli_commands(self) -> None:
        proj = self.ws.init_project("cli_dvr", self.root / "cli_dvr")
        self.ws.create_component(proj, "video/grade", task_template="resolve_video")

        scripts_dir = self.root / "CLI_ResolveScripts"
        self.assertEqual(
            run_cli(["resolve", "install", "--scripts-dir", str(scripts_dir), "--no-studio-api", "--json"], hub=self.hub),
            0,
        )
        self.assertEqual(
            run_cli(["resolve", "status", "--scripts-dir", str(scripts_dir), "--no-studio-api", "--json"], hub=self.hub),
            0,
        )
        self.assertEqual(
            run_cli(
                ["resolve", "bind", "--resolve-project", "CLI_Resolve", "-p", "cli_dvr", "-t", "video/grade", "--json"],
                hub=self.hub,
            ),
            0,
        )
        self.assertEqual(
            run_cli(
                ["resolve", "prepare-publish", "-p", "cli_dvr", "-t", "video/grade", "--name", "main", "--json"],
                hub=self.hub,
            ),
            0,
        )
        exp_dir = proj / "video" / "grade" / "published" / "main" / "v001"
        self.assertTrue(exp_dir.is_dir())
        (exp_dir / "graded_master.mp4").write_bytes(b"MP4")
        self.assertEqual(
            run_cli(
                [
                    "resolve",
                    "sync-publish",
                    "-p",
                    "cli_dvr",
                    "-t",
                    "video/grade",
                    "--name",
                    "main",
                    "--version",
                    "1",
                    "--from-working",
                    "1",
                    "-m",
                    "Final color",
                    "--tag",
                    "hdr",
                    "--json",
                ],
                hub=self.hub,
            ),
            0,
        )
        self.assertEqual(
            run_cli(["resolve", "uninstall", "--scripts-dir", str(scripts_dir), "--no-studio-api", "--json"], hub=self.hub),
            0,
        )

    def test_resolve_dialogs_and_main_window_smoke(self) -> None:
        proj = self.ws.init_project("gui_dvr", self.root / "gui_dvr")
        self.ws.create_component(proj, "finish", task_template="resolve_video")

        stem_v1 = self.root / "mix_v1.wav"
        stem_v2 = self.root / "mix_v2.wav"
        stem_v1.write_bytes(b"WAV1")
        stem_v2.write_bytes(b"WAV2")
        b_mix1 = self.ws.publish_version(proj, "audio", [stem_v1], deliverable_name="main")
        self.ws.publish_version(proj, "audio", [stem_v2], deliverable_name="main")
        mix_v1_path = (proj / "audio" / b_mix1.primary_file).resolve()

        # Test ResolveImportDialog in Resolve Lua script context_file/result_file mode
        res_imp_file = self.root / "imp_result.json"
        ctx_data = {
            "project_name": "DVR_Clip_Test",
            "current_bin": "Master",
            "render_presets": ["H.264 Master"],
            "quick_export_presets": ["ProRes 422"],
            "media_pool_clips": [
                {"name": mix_v1_path.name, "file_path": str(mix_v1_path), "bin_path": "Master/Audio"}
            ],
        }
        d_imp = ResolveImportDialog(
            None,
            self.hub,
            self.ws,
            self.bridge,
            context_data=ctx_data,
            result_file=res_imp_file,
            default_project="gui_dvr",
            default_component="finish",
        )
        self.assertGreaterEqual(d_imp.asset_tree.topLevelItemCount(), 2)
        self.assertEqual(d_imp.updates_table.rowCount(), 1)
        self.assertTrue(d_imp.updates_table.item(0, 7).text().startswith("Update Available"))

        # Select an importable file and confirm result JSON is written
        d_imp.asset_tree.topLevelItem(0).setSelected(True)
        d_imp._on_import_selected()
        self.assertTrue(res_imp_file.is_file())
        imp_plan = json.loads(res_imp_file.read_text(encoding="utf-8"))
        self.assertEqual(imp_plan["action"], "import_media")
        self.assertTrue(imp_plan["params"]["file_paths"])
        d_imp.close()

        # Version updates in script mode return a replacement plan instead of calling Resolve
        res_upd_file = self.root / "upd_result.json"
        d_upd = ResolveImportDialog(
            None,
            self.hub,
            self.ws,
            self.bridge,
            context_data=ctx_data,
            result_file=res_upd_file,
            default_project="gui_dvr",
            default_component="finish",
        )
        with patch.object(self.bridge, "replace_media_pool_clips", side_effect=AssertionError("must not call Resolve")):
            d_upd._on_apply_updates()
        upd_plan = json.loads(res_upd_file.read_text(encoding="utf-8"))
        self.assertEqual(upd_plan["action"], "replace_media_pool_clips")
        self.assertIn(str(mix_v1_path), upd_plan["params"]["replacements"])
        d_upd.close()

        # Test ResolveExportPublishDialog in result_file mode
        res_pub_file = self.root / "pub_result.json"
        d_pub = ResolveExportPublishDialog(
            None,
            self.hub,
            self.ws,
            self.bridge,
            context_data=ctx_data,
            result_file=res_pub_file,
            default_project="gui_dvr",
            default_component="finish",
        )
        d_pub.note_edit.setText("Review cut")
        d_pub._on_execute()
        self.assertTrue(res_pub_file.is_file())
        pub_plan = json.loads(res_pub_file.read_text(encoding="utf-8"))
        self.assertEqual(pub_plan["action"], "render_deliver_job")
        self.assertEqual(pub_plan["sync_args"]["component_path"], "finish")
        self.assertEqual(
            self.bridge.get_project_binding("DVR_Clip_Test"),
            {"project_name": "gui_dvr", "component_path": "finish"},
        )
        d_pub.close()

        win = ObolMainWindow(hub=self.hub, initial_project="gui_dvr", initial_component="finish")
        self.assertIn("Resolve:", win.dcc_state_text["resolve"])
        self.assertIn("Resolve", win.dcc_export_btn.text())
        self.assertFalse(win.resolve_project_banner.isHidden())
        self.assertEqual(win.working_vup_btn.text(), "Save Version")
        self.assertEqual(win.resolve_save_btn.text(), "Save Version")
        self.assertEqual(win.resolve_banner_saved_label.text(), "No saved versions yet")
        win.close()

    def test_resolve_project_link_lifecycle_and_guard(self) -> None:
        proj = self.ws.init_project("film_link", self.root / "film_link")
        self.ws.create_component(proj, "grade", task_template="resolve_video")

        # Resolve component must NOT create a bogus placeholder text .drp via version_up_working
        with self.assertRaises(RuntimeError):
            self.ws.version_up_working(proj, "grade")

        # Default Resolve project name suggestion
        suggested = self.ws.default_resolve_project_name(proj, "grade")
        self.assertTrue(suggested.endswith("_grade"))

        # Persist ResolveProjectLink in snapshot.toml and mirror into project_bindings.json
        link = ResolveProjectLink(
            project_name="FilmLink_Grade",
            database_name="Local Database",
            database_type="Disk",
            folder_path="Obol",
        )
        self.ws.set_resolve_link(proj, "grade", link)
        reloaded = load_component_snapshot(proj, "grade")
        self.assertIsNotNone(reloaded.resolve_link)
        assert reloaded.resolve_link is not None
        self.assertEqual(reloaded.resolve_link.project_name, "FilmLink_Grade")
        self.assertEqual(reloaded.resolve_link.database_name, "Local Database")
        self.assertEqual(reloaded.resolve_link.folder_path, "Obol")
        self.assertEqual(
            self.bridge.get_project_binding("FilmLink_Grade"),
            {"project_name": "film_link", "component_path": "grade"},
        )

        linked_list = self.ws.list_resolve_linked_components()
        self.assertEqual(len(linked_list), 1)
        self.assertEqual(linked_list[0]["resolve_project"], "FilmLink_Grade")

        # Unlinking clears both snapshot and reverse binding
        self.ws.set_resolve_link(proj, "grade", None)
        self.assertIsNone(load_component_snapshot(proj, "grade").resolve_link)
        self.assertIsNone(self.bridge.get_project_binding("FilmLink_Grade"))

    def test_resolve_bridge_project_manager_and_pending_open(self) -> None:
        mock_res = _MockResolveApp()
        studio_bridge = ResolveBridgeClient(self.hub, allow_studio_api=True, studio_resolve_obj=mock_res)

        # List projects
        listing = studio_bridge.list_projects()
        self.assertEqual(listing["database_name"], "Local Database")
        self.assertIn("MusicVideo_Resolve", listing["projects"])

        # Open missing project without create_if_missing returns structured missing result
        miss = studio_bridge.open_project("NewSpot_Edit", create_if_missing=False)
        self.assertFalse(miss["opened"])
        self.assertTrue(miss["missing"])

        # Create project in folder & switch DB
        created = studio_bridge.create_project(
            "NewSpot_Edit",
            database_name="Studio_PG",
            database_type="PostgreSQL",
            folder_path="Obol",
        )
        self.assertTrue(created["created"])
        self.assertEqual(mock_res.pm.GetCurrentProject().GetName(), "NewSpot_Edit")
        self.assertEqual(mock_res.pm.current_db["DbName"], "Studio_PG")
        self.assertEqual(mock_res.pm.current_folder, "Obol")

        # Switch back to MusicVideo_Resolve consistently
        sw = studio_bridge.open_project("MusicVideo_Resolve")
        self.assertTrue(sw["opened"])
        self.assertEqual(mock_res.pm.GetCurrentProject().GetName(), "MusicVideo_Resolve")

        # Export .drp calls SaveProject() first
        snap_drp = self.root / "snap_v001.drp"
        studio_bridge.export_project_drp(snap_drp, save_first=True)
        self.assertTrue(snap_drp.is_file())
        self.assertEqual(mock_res.pm.saved_count, 1)

        # Import historical .drp under non-colliding name
        imp = studio_bridge.import_project_drp(snap_drp, "MusicVideo_Resolve_v001", open_after=True)
        self.assertTrue(imp["imported"])
        self.assertTrue(imp["opened"])
        self.assertEqual(mock_res.pm.GetCurrentProject().GetName(), "MusicVideo_Resolve_v001")

        # Offline pending_open handoff
        offline_bridge = ResolveBridgeClient(self.hub, allow_studio_api=False)
        staged = offline_bridge.open_or_stage_project(
            "MusicVideo_Resolve",
            database_name="Local Database",
            folder_path="Obol",
            latest_drp=snap_drp,
            launch_if_offline=False,
        )
        self.assertEqual(staged["mode"], "staged_pending")
        pending = offline_bridge.read_pending_open()
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["project_name"], "MusicVideo_Resolve")
        self.assertEqual(pending["folder_path"], "Obol")
        offline_bridge.clear_pending_open()
        self.assertIsNone(offline_bridge.read_pending_open())

    def test_resolve_project_cli_and_dialogs(self) -> None:
        proj = self.ws.init_project("cli_rlink", self.root / "cli_rlink")
        self.ws.create_component(proj, "edit", task_template="resolve_video")

        # CLI: obol resolve link & open (offline staged)
        rc = run_cli(
            [
                "resolve", "link",
                "-p", "cli_rlink",
                "-t", "edit",
                "--resolve-project", "CLI_Edit_Proj",
                "--database", "Local Database",
                "--folder", "Obol",
                "--json",
            ],
            hub=self.hub,
        )
        self.assertEqual(rc, 0)
        snap = load_component_snapshot(proj, "edit")
        self.assertIsNotNone(snap.resolve_link)
        assert snap.resolve_link is not None
        self.assertEqual(snap.resolve_link.project_name, "CLI_Edit_Proj")

        rc_open = run_cli(
            ["resolve", "open", "-p", "cli_rlink", "-t", "edit", "--no-launch", "--no-studio-api", "--json"],
            hub=self.hub,
        )
        self.assertEqual(rc_open, 0)
        self.assertIsNotNone(self.bridge.read_pending_open())
        self.bridge.clear_pending_open()

        # Dialogs: ResolveProjectLinkDialog, ResolveRestoreSnapshotDialog, ResolveLinkedProjectsPickerDialog
        mock_res = _MockResolveApp()
        studio_bridge = ResolveBridgeClient(self.hub, allow_studio_api=True, studio_resolve_obj=mock_res)

        d_link = ResolveProjectLinkDialog(None, self.hub, self.ws, studio_bridge, proj, "edit")
        d_link._on_use_active_project()
        self.assertEqual(d_link.selected_option(), ResolveProjectLinkDialog.OPT_OPEN)
        d_link._on_save()
        self.assertEqual(load_component_snapshot(proj, "edit").resolve_link.project_name, "MusicVideo_Resolve")
        d_link.close()

        # Ingest a .drp snapshot and restore it via ResolveRestoreSnapshotDialog
        raw_drp = self.root / "edit_snap.drp"
        raw_drp.write_bytes(b"DRPDATA")
        wb = self.ws.ingest_working_files(proj, "edit", [raw_drp], comment="Test snapshot")
        drp_abs = (proj / "edit" / wb.primary_file).resolve()

        d_rest = ResolveRestoreSnapshotDialog(None, self.ws, studio_bridge, proj, "edit", wb.version, drp_abs)
        self.assertEqual(d_rest.target_name_edit.text(), "MusicVideo_Resolve_v001")
        d_rest._on_import()
        self.assertEqual(d_rest.restored_project_name, "MusicVideo_Resolve_v001")
        self.assertEqual(mock_res.pm.GetCurrentProject().GetName(), "MusicVideo_Resolve_v001")
        d_rest.close()

        # Picker dialog in result_file mode
        pick_res = self.root / "pick_result.json"
        d_pick = ResolveLinkedProjectsPickerDialog(
            None, self.hub, self.ws, studio_bridge, context_data={"project_name": "MusicVideo_Resolve"}, result_file=pick_res
        )
        self.assertGreaterEqual(d_pick.tree.topLevelItemCount(), 1)
        d_pick.tree.setCurrentItem(d_pick.tree.topLevelItem(0))
        d_pick._on_open()
        self.assertTrue(pick_res.is_file())
        pick_plan = json.loads(pick_res.read_text(encoding="utf-8"))
        self.assertEqual(pick_plan["action"], "open_project")
        self.assertEqual(pick_plan["params"]["project_name"], "MusicVideo_Resolve")
        d_pick.close()


_REAL_SCRIPTS_INSTALLED = ResolveInstaller.scripts_installed
_REAL_AUTOSTART_INSTALLED = ResolveInstaller.autostart_installed


class _FakeLuaBridge:
    """Python stand-in for the 'Obol - Start Bridge' Lua loop (file IPC), backed by the _MockResolveApp tree.

    Mirrors the Lua contract: heartbeat in state.json, pending_open.json handled once (requests older than
    PENDING_OPEN_MAX_AGE_S are dropped), outcome written to outbox/pending_open_result.json, inbox commands
    answered in outbox/<id>.json.
    """

    def __init__(self, bridge: ResolveBridgeClient, mock_res: "_MockResolveApp", start_delay_s: float = 0.0) -> None:
        self.bridge = bridge
        self.mock_res = mock_res
        self.start_delay_s = start_delay_s
        self.executor = ResolveBridgeClient(bridge.hub, bridge_dir=bridge.bridge_dir, allow_studio_api=False)
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.handled_pending: list[dict[str, Any]] = []

    def __enter__(self) -> "_FakeLuaBridge":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop_evt.set()
        self.thread.join(timeout=2.0)
        # Like the Lua loop on stop: mark the bridge offline
        self.bridge.state_path.write_text(json.dumps({"connected": False, "heartbeat": time.time()}), encoding="utf-8")

    def _write_state(self) -> None:
        pm = self.mock_res.pm
        proj = pm.GetCurrentProject()
        self.bridge.state_path.write_text(
            json.dumps({
                "connected": True,
                "heartbeat": time.time(),
                "product_name": "DaVinci Resolve",
                "version": "19.1",
                "project_name": proj.GetName() if proj else "",
                "database_name": pm.current_db["DbName"],
                "folder_path": "" if pm.current_folder == "root" else pm.current_folder,
                "timeline_name": "Edit_v001",
            }),
            encoding="utf-8",
        )

    def _exec(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        return self.executor._exec_direct_studio(self.mock_res, action, params)

    def _process_pending(self) -> None:
        req = self.bridge.read_pending_open()
        if req is None:
            return
        self.bridge.clear_pending_open()
        if is_pending_open_stale(req):
            return
        self.handled_pending.append(req)
        out: dict[str, Any] = {"request_id": req.get("request_id", ""), "project_name": req["project_name"]}
        try:
            res = self._exec("open_project", req)
            out["status"] = "opened" if res.get("opened") else ("missing" if res.get("missing") else "error")
            out["created"] = bool(res.get("created"))
        except Exception as exc:
            out.update(status="error", error=str(exc))
        self.bridge.pending_open_result_path.write_text(json.dumps(out), encoding="utf-8")

    def _run(self) -> None:
        if self.stop_evt.wait(self.start_delay_s):
            return
        while not self.stop_evt.is_set():
            self._write_state()
            self._process_pending()
            for f in sorted(self.bridge.inbox_dir.glob("*.json")):
                req = json.loads(f.read_text(encoding="utf-8"))
                f.unlink(missing_ok=True)
                try:
                    resp = {"id": req["id"], "ok": True, "result": self._exec(req["action"], req["params"])}
                except Exception as exc:
                    resp = {"id": req["id"], "ok": False, "error": str(exc)}
                (self.bridge.outbox_dir / f"{req['id']}.json").write_text(json.dumps(resp), encoding="utf-8")
            time.sleep(0.02)


class TestResolveFreeWorkflow(unittest.TestCase):
    """Resolve Free workflow (docs/resolve-workflow-plan.md): Open in Resolve, Link, Save Version, Restore."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.ws = ObolWorkspace(self.hub)
        self.bridge = ResolveBridgeClient(self.hub, allow_studio_api=False)
        self.proj = self.ws.init_project("ep_proj", self.root / "ep_proj")
        self.ws.create_component(self.proj, "edit", task_template="resolve_video")
        self.mock_res = _MockResolveApp()
        self.studio = ResolveBridgeClient(self.hub, allow_studio_api=True, studio_resolve_obj=self.mock_res)
        # Never touch a real Resolve install or process from tests
        self._patches = [
            patch("obol.plugins.resolve_bridge.is_resolve_running", return_value=False),
            patch("obol.gui.window_dcc.is_resolve_running", return_value=False),
            patch.object(ResolveInstaller, "scripts_installed", return_value=True),
            patch.object(ResolveInstaller, "autostart_installed", return_value=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    # -- helpers ------------------------------------------------------------------------------------------
    def _events(self, event: str) -> list[Any]:
        return [e for e in read_component_history(self.proj, "edit", limit=200) if e.event == event]

    def _add_project(self, name: str) -> None:
        self.mock_res.pm.projects[name] = _MockProject(name=name)

    def _window(self) -> ObolMainWindow:
        win = ObolMainWindow(hub=self.hub, initial_project="ep_proj", initial_component="edit")
        win.resolve_bridge.launch_resolve_app = lambda *a, **k: Path("Resolve.exe")  # type: ignore[method-assign]
        return win

    def _drive_wait(self, win: ObolMainWindow, timeout_s: float = 6.0) -> None:
        deadline = time.monotonic() + timeout_s
        while getattr(win, "_resolve_wait", None) and time.monotonic() < deadline:
            win._on_resolve_wait_tick()
            self.app.processEvents()
            time.sleep(0.05)

    # -- Save Version service ---------------------------------------------------------------------------
    def test_save_version_service_navigates_disk_aware_metadata_and_ledger(self) -> None:
        self.ws.set_resolve_link(
            self.proj,
            "edit",
            ResolveProjectLink(project_name="MusicVideo_Resolve", database_name="Local Database", folder_path="Obol"),
        )
        (self.proj / "edit" / "working" / "v005").mkdir(parents=True)  # stray folder from a crashed save
        self.assertEqual(self.mock_res.pm.current_folder, "root")

        bundle = save_resolve_version(self.ws, self.studio, self.proj, "edit", comment="first cut")
        self.assertEqual(bundle.version, 6)
        self.assertEqual(bundle.primary_file, "working/v006/edit_v006.drp")
        self.assertTrue((self.proj / "edit" / bundle.primary_file).is_file())
        # Navigated to the linked folder before ExportProject, and saved first
        self.assertEqual(self.mock_res.pm.current_folder, "Obol")
        self.assertEqual(self.mock_res.pm.saved_count, 1)
        for key in ("resolve_project", "resolve_database", "resolve_folder", "resolve_timeline", "machine", "user"):
            self.assertIn(key, bundle.custom)
        self.assertEqual(bundle.custom["resolve_project"], "MusicVideo_Resolve")
        self.assertEqual(bundle.custom["resolve_folder"], "Obol")
        ingested = self._events("WORKING_INGESTED")
        self.assertEqual(ingested[0].payload["custom"]["resolve_project"], "MusicVideo_Resolve")
        self.assertIn("machine", ingested[0].payload["custom"])
        # ingest_working_files shares the same disk-aware numbering
        raw = self.root / "other.drp"
        raw.write_bytes(b"DRP")
        (self.proj / "edit" / "working" / "v009").mkdir()
        self.assertEqual(self.ws.ingest_working_files(self.proj, "edit", [raw]).version, 10)

    def test_save_version_auto_links_and_handles_mismatch(self) -> None:
        bundle = save_resolve_version(self.ws, self.studio, self.proj, "edit")
        link = load_component_snapshot(self.proj, "edit").resolve_link
        assert link is not None
        self.assertEqual(link.project_name, "MusicVideo_Resolve")
        self.assertEqual(bundle.version, 1)

        self._add_project("EP01_edit")
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="EP01_edit"))
        with self.assertRaises(ResolveProjectMismatchError):
            save_resolve_version(self.ws, self.studio, self.proj, "edit")
        cur = save_resolve_version(self.ws, self.studio, self.proj, "edit", on_mismatch="current")
        self.assertEqual(cur.custom["resolve_project"], "MusicVideo_Resolve")
        sw = save_resolve_version(self.ws, self.studio, self.proj, "edit", on_mismatch="switch")
        self.assertEqual(sw.custom["resolve_project"], "EP01_edit")
        self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), "EP01_edit")
        with self.assertRaises(ResolveOfflineError):
            save_resolve_version(self.ws, self.bridge, self.proj, "edit")

    def test_register_version_cli_round_trip_and_save_version_alias(self) -> None:
        drp = self.root / "exported_in_resolve.drp"
        drp.write_bytes(b"DRPDATA")
        ctx_file = self.root / "ctx.json"
        ctx_file.write_text(
            json.dumps({
                "project_name": "EP01_edit",
                "database_name": "Local Database",
                "database_type": "Disk",
                "folder_path": "Obol/ep",
                "timeline_name": "Main",
                "media_pool_clips": [],
            }),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_cli(
                [
                    "resolve", "register-version", "--drp", str(drp), "--context-file", str(ctx_file),
                    "-p", "ep_proj", "-t", "edit", "-m", "from Lua", "--json",
                ],
                hub=self.hub,
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertEqual(out["version"], 1)
        self.assertEqual(out["custom"]["resolve_timeline"], "Main")
        self.assertFalse(drp.exists())  # moved into working/v001
        snap = load_component_snapshot(self.proj, "edit")
        self.assertEqual(snap.working_versions[0].comment, "from Lua")
        self.assertEqual(snap.working_versions[0].custom["resolve_folder"], "Obol/ep")
        assert snap.resolve_link is not None
        self.assertEqual((snap.resolve_link.project_name, snap.resolve_link.folder_path), ("EP01_edit", "Obol/ep"))
        self.assertEqual(
            self.bridge.get_project_binding("EP01_edit", "Local Database", "Obol/ep"),
            {"project_name": "ep_proj", "component_path": "edit"},
        )
        # The preferred alias and the old name both exist; offline they fail cleanly
        for cmd in ("save-version", "snapshot"):
            with self.assertRaises(SystemExit):
                run_cli(["resolve", cmd, "-p", "ep_proj", "-t", "edit", "--no-studio-api"], hub=self.hub)

    # -- Open in Resolve ----------------------------------------------------------------------------------
    def test_open_waits_for_bridge_then_lands_in_project(self) -> None:
        self._add_project("EP01_edit")
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="EP01_edit"))
        win = self._window()
        try:
            win._action_open_resolve_project()
            self.assertIsNotNone(win._resolve_wait)
            pending = self.bridge.read_pending_open()
            assert pending is not None
            self.assertIn("created_at", pending)
            self.assertTrue(pending["request_id"])
            self.assertEqual(win.resolve_banner_status_pill.text(), "Waiting…")
            self.assertIn("Obol - Start Bridge", win.resolve_banner_sub.text())
            self.assertFalse(win.resolve_cancel_wait_btn.isHidden())

            with _FakeLuaBridge(self.bridge, self.mock_res, start_delay_s=0.3) as fake:
                self._drive_wait(win)
                self.assertEqual(len(fake.handled_pending), 1)
            self.assertIsNone(win._resolve_wait)
            self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), "EP01_edit")
            self.assertIn("EP01_edit open in Resolve", win.status_feedback_label.text())
            self.assertTrue(win.resolve_cancel_wait_btn.isHidden())
        finally:
            win.close()

    def test_open_missing_project_offers_import_latest_as_default(self) -> None:
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="Gone_Proj"))
        raw = self.root / "saved.drp"
        raw.write_bytes(b"DRP")
        self.ws.ingest_working_files(self.proj, "edit", [raw])
        win = self._window()
        try:
            latest, _lbl = win._resolve_latest_drp()
            assert latest is not None
            box, buttons = win._build_resolve_missing_box(win.active_snapshot.resolve_link, latest)
            self.assertIs(box.defaultButton(), buttons["import"])
            self.assertIn("Import latest saved version (v001", buttons["import"].text())
            box.deleteLater()

            choices: list[str] = []

            def _choose(_link: Any, _drp: Any) -> str:
                choices.append("asked")
                return "import"

            win._ask_resolve_missing_choice = _choose  # type: ignore[method-assign]
            win._action_open_resolve_project()
            with _FakeLuaBridge(self.bridge, self.mock_res) as _fake:
                self._drive_wait(win)
                self.assertEqual(choices, ["asked"])  # the post-launch path reached the shared chooser
                self.assertEqual(self.mock_res.pm.imported_drps[-1][1], "Gone_Proj")
            self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), "Gone_Proj")
        finally:
            win.close()

    def test_stale_pending_open_is_ignored_and_cancel_clears_it(self) -> None:
        self._add_project("EP01_edit")
        self.bridge.write_pending_open({"project_name": "EP01_edit", "created_at": time.time() - 700})
        self.assertIsNone(self.bridge.read_pending_open(max_age_s=600))
        with _FakeLuaBridge(self.bridge, self.mock_res) as fake:
            time.sleep(0.3)
            self.assertEqual(fake.handled_pending, [])
        self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), "MusicVideo_Resolve")
        self.assertIsNone(self.bridge.read_pending_open_result())
        lib = render_resolve_lib_lua()
        self.assertIn("PENDING_OPEN_MAX_AGE_S = 600", lib)
        self.assertIn("pending_open_result.json", lib)

        # Cancel / timeout deletes the staged request
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="EP01_edit"))
        win = self._window()
        try:
            win._action_open_resolve_project()
            self.assertIsNotNone(self.bridge.read_pending_open())
            win._cancel_resolve_wait()
            self.assertIsNone(self.bridge.read_pending_open())
            self.assertIsNone(win._resolve_wait)
            win._action_open_resolve_project()
            win._resolve_wait["started"] -= win._RESOLVE_WAIT_TIMEOUT_S + 1
            win._on_resolve_wait_tick()
            self.assertIsNone(self.bridge.read_pending_open())
            self.assertIn("Gave up waiting", win.status_feedback_label.text())
        finally:
            win.close()

    def test_resolve_already_running_is_not_relaunched(self) -> None:
        with patch("obol.plugins.resolve_bridge.is_resolve_running", return_value=True), patch(
            "obol.plugins.resolve_bridge.subprocess.Popen", side_effect=AssertionError("must not relaunch")
        ):
            self.assertIsNone(self.bridge.launch_resolve_app())
            res = self.bridge.open_or_stage_project("EP01_edit", launch_if_offline=True)
        self.assertEqual(res["mode"], "staged_pending")
        self.assertTrue(res["already_running"])
        self.assertEqual(res["launched_executable"], "")
        self.assertIsNotNone(self.bridge.read_pending_open())

    def test_first_run_offers_script_install(self) -> None:
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="EP01_edit"))
        win = self._window()
        try:
            with patch.object(ResolveInstaller, "scripts_installed", return_value=False), patch.object(
                QMessageBox, "exec", return_value=0
            ), patch.object(QMessageBox, "clickedButton", return_value=None):
                win._action_open_resolve_project()  # user cancels the install prompt
            self.assertIsNone(win._resolve_wait)
            self.assertIsNone(self.bridge.read_pending_open())
        finally:
            win.close()

    # -- Link dialog ------------------------------------------------------------------------------------
    def test_link_dialog_default_follows_bridge_state(self) -> None:
        offline = ResolveProjectLinkDialog(None, self.hub, self.ws, self.bridge, self.proj, "edit")
        self.assertEqual(offline.default_option, ResolveProjectLinkDialog.OPT_CREATE)
        self.assertFalse(offline.radios[offline.OPT_OPEN].isEnabled())
        self.assertFalse(offline.radios[offline.OPT_LIBRARY].isEnabled())
        self.assertFalse(offline.offline_row.isHidden())
        self.assertEqual(offline.folder_edit.text(), f"Obol/{self.ws.load_project_config(self.proj).code}")
        offline.close()

        online = ResolveProjectLinkDialog(None, self.hub, self.ws, self.studio, self.proj, "edit")
        self.assertEqual(online.default_option, ResolveProjectLinkDialog.OPT_OPEN)
        self.assertIn("MusicVideo_Resolve", online.radios[online.OPT_OPEN].text())
        online.close()

        # The open project is already linked to another component -> "Create new" is the default
        self.ws.create_component(self.proj, "trailer", task_template="resolve_video")
        self.ws.set_resolve_link(self.proj, "trailer", ResolveProjectLink(project_name="MusicVideo_Resolve"))
        taken = ResolveProjectLinkDialog(None, self.hub, self.ws, self.studio, self.proj, "edit")
        self.assertEqual(taken.default_option, ResolveProjectLinkDialog.OPT_CREATE)
        taken.close()

    def test_link_dialog_offline_create_stages_create_if_missing(self) -> None:
        win = self._window()
        try:
            dlg = ResolveProjectLinkDialog(win, self.hub, self.ws, self.bridge, self.proj, "edit")
            default_name = self.ws.default_resolve_project_name(self.proj, "edit")
            dlg._on_save()
            assert dlg.saved_link is not None
            self.assertEqual(dlg.saved_link.project_name, default_name)
            code_folder = f"Obol/{self.ws.load_project_config(self.proj).code}"
            self.assertEqual(dlg.saved_link.folder_path, code_folder)
            self.assertTrue(dlg.open_plan["create_if_missing"])
            win._apply_resolve_link_dialog_result(dlg)
            pending = self.bridge.read_pending_open()
            assert pending is not None
            self.assertTrue(pending["create_if_missing"])
            self.assertEqual(pending["folder_path"], code_folder)
            self.assertIsNotNone(win._resolve_wait)
            with _FakeLuaBridge(self.bridge, self.mock_res):
                self._drive_wait(win)
            self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), default_name)
            self.assertIn("Obol", self.mock_res.pm.folders)
        finally:
            win.close()

    def test_link_dialog_options_and_name_collision(self) -> None:
        # Open project
        d_open = ResolveProjectLinkDialog(None, self.hub, self.ws, self.studio, self.proj, "edit")
        d_open._on_save()
        self.assertEqual(d_open.saved_link.project_name, "MusicVideo_Resolve")
        self.assertFalse(d_open.open_plan["create_if_missing"])

        # Create new with a name that already exists -> offer link-existing
        self._add_project("Taken_Name")
        d_col = ResolveProjectLinkDialog(None, self.hub, self.ws, self.studio, self.proj, "edit")
        d_col.radios[d_col.OPT_CREATE].setChecked(True)
        d_col.project_name_edit.setText("Taken_Name")
        d_col.folder_edit.setText("")
        asked: list[str] = []
        d_col._confirm_link_existing = lambda name: asked.append(name) or False  # type: ignore[method-assign]
        d_col._on_save()
        self.assertEqual(asked, ["Taken_Name"])
        self.assertIsNone(d_col.saved_link)  # declined -> nothing linked
        d_col._confirm_link_existing = lambda name: True  # type: ignore[method-assign]
        d_col._on_save()
        self.assertEqual(d_col.saved_link.project_name, "Taken_Name")
        self.assertFalse(d_col.open_plan["create_if_missing"])

        # Pick from library
        d_lib = ResolveProjectLinkDialog(None, self.hub, self.ws, self.studio, self.proj, "edit")
        d_lib.folder_edit.setText("")
        d_lib._refresh_resolve_library()
        names = [d_lib.library_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(d_lib.library_list.count())]
        self.assertIn("Taken_Name", names)
        d_lib.radios[d_lib.OPT_LIBRARY].setChecked(True)
        d_lib.library_list.setCurrentRow(names.index("Taken_Name"))
        d_lib._on_save()
        self.assertEqual(d_lib.saved_link.project_name, "Taken_Name")
        self.assertEqual(d_lib.saved_link.database_name, "Local Database")

        # Import a .drp: stored as the next working version and staged as the seed of a new project
        src = self.root / "client_cut.drp"
        src.write_bytes(b"DRPCLIENT")
        d_drp = ResolveProjectLinkDialog(None, self.hub, self.ws, self.bridge, self.proj, "edit")
        d_drp.radios[d_drp.OPT_DRP].setChecked(True)
        d_drp.drp_edit.setText(str(src))
        d_drp.project_name_edit.setText("Client_Cut")
        d_drp._on_save()
        self.assertTrue(src.is_file())  # copied, not moved
        self.assertEqual(d_drp.imported_bundle.version, 1)
        self.assertTrue(str(d_drp.open_plan["seed_drp"]).endswith("edit_v001.drp"))
        self.assertTrue(d_drp.open_plan["create_if_missing"])
        self.assertEqual(load_component_snapshot(self.proj, "edit").resolve_link.project_name, "Client_Cut")

        # Each option's open plan drives the right bridge call (live)
        win = self._window()
        try:
            win.resolve_bridge = self.studio
            win._apply_resolve_link_dialog_result(d_drp)
            self.assertEqual(self.mock_res.pm.imported_drps[-1][1], "Client_Cut")
            self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), "Client_Cut")
        finally:
            win.close()

    # -- bindings, unlink, change link -------------------------------------------------------------------
    def test_bindings_composite_key_and_legacy_keys(self) -> None:
        self.bridge.set_project_binding("EP01_edit", "ep_proj", "edit", database_name="Local Database", folder_path="Obol/ep")
        raw = json.loads(self.bridge.bindings_path.read_text(encoding="utf-8"))
        self.assertIn("Local Database|Obol/ep|EP01_edit", raw)
        self.assertEqual(
            self.bridge.get_project_binding("EP01_edit", "Local Database", "Obol/ep"),
            {"project_name": "ep_proj", "component_path": "edit"},
        )
        self.assertIsNotNone(self.bridge.get_project_binding("EP01_edit"))  # caller doesn't know db/folder
        self.assertIsNone(self.bridge.get_project_binding("EP01_edit", "Local Database", "Elsewhere"))
        # Same name in another folder doesn't collide
        self.bridge.set_project_binding("EP01_edit", "ep_proj", "trailer", database_name="Local Database", folder_path="Obol/tr")
        self.assertEqual(
            self.bridge.get_project_binding("EP01_edit", "Local Database", "Obol/tr")["component_path"], "trailer"
        )
        # Old name-only keys still resolve, and get migrated on the next write
        raw = json.loads(self.bridge.bindings_path.read_text(encoding="utf-8"))
        raw["Legacy_Proj"] = {"project_name": "ep_proj", "component_path": "edit"}
        self.bridge.bindings_path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(
            self.bridge.get_project_binding("Legacy_Proj", "Local Database", "Any/Folder"),
            {"project_name": "ep_proj", "component_path": "edit"},
        )
        self.bridge.set_project_binding("Legacy_Proj", "ep_proj", "edit", database_name="Local Database", folder_path="X")
        raw = json.loads(self.bridge.bindings_path.read_text(encoding="utf-8"))
        self.assertNotIn("Legacy_Proj", raw)
        self.assertIn("Local Database|X|Legacy_Proj", raw)
        self.assertIn("function M.find_binding(ctx)", render_resolve_lib_lua())

    def test_unlink_and_change_link(self) -> None:
        link = ResolveProjectLink(project_name="MusicVideo_Resolve", database_name="Local Database", folder_path="Obol")
        self.ws.set_resolve_link(self.proj, "edit", link)
        raw = self.root / "keep.drp"
        raw.write_bytes(b"DRP")
        wb = self.ws.ingest_working_files(self.proj, "edit", [raw])
        drp_abs = self.proj / "edit" / wb.primary_file
        win = self._window()
        try:
            before = len(self._events("RESOLVE_LINK_UPDATED"))
            self.assertTrue(win._action_unlink_resolve_project(confirm=False))
            self.assertIsNone(load_component_snapshot(self.proj, "edit").resolve_link)
            evts = self._events("RESOLVE_LINK_UPDATED")
            self.assertEqual(len(evts), before + 1)
            self.assertEqual(evts[0].payload["project_name"], "")
            self.assertIsNone(self.bridge.get_project_binding("MusicVideo_Resolve", "Local Database", "Obol"))
            self.assertTrue(drp_abs.is_file())
            self.assertIn("MusicVideo_Resolve", self.mock_res.pm.projects)

            # Change link…: unlink + new link (both events kept); cancelling restores the old link
            self.ws.set_resolve_link(self.proj, "edit", link)
            win._refresh_component_triad()
            n0 = len(self._events("RESOLVE_LINK_UPDATED"))

            def _relink() -> bool:
                self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="New_Proj"))
                return True

            win._action_link_resolve_project = _relink  # type: ignore[method-assign]
            self.assertTrue(win._action_change_resolve_link())
            self.assertEqual(len(self._events("RESOLVE_LINK_UPDATED")), n0 + 2)
            self.assertEqual(load_component_snapshot(self.proj, "edit").resolve_link.project_name, "New_Proj")

            win._refresh_component_triad()
            win._action_link_resolve_project = lambda: False  # type: ignore[method-assign]
            self.assertFalse(win._action_change_resolve_link())
            self.assertEqual(load_component_snapshot(self.proj, "edit").resolve_link.project_name, "New_Proj")
        finally:
            win.close()

    def test_link_this_project_dialog_in_resolve(self) -> None:
        self.ws.create_component(self.proj, "notes")  # non-Resolve component sorts after Resolve ones
        ctx = {"project_name": "My Cut", "database_name": "Local Database", "folder_path": "Obol"}
        res_file = self.root / "link_res.json"
        dlg = ResolveLinkThisProjectDialog(None, self.hub, self.ws, self.bridge, context_data=ctx, result_file=res_file)
        self.assertTrue(dlg.current_box.isHidden())
        self.assertEqual(dlg.tree.topLevelItem(0).text(2), "resolve")
        dlg._on_link()
        out = json.loads(res_file.read_text(encoding="utf-8"))
        self.assertEqual(out["linked"]["component_path"], "edit")
        link = load_component_snapshot(self.proj, "edit").resolve_link
        self.assertEqual((link.project_name, link.folder_path), ("My Cut", "Obol"))

        again = ResolveLinkThisProjectDialog(None, self.hub, self.ws, self.bridge, context_data=ctx, result_file=res_file)
        self.assertFalse(again.current_box.isHidden())
        again._on_unlink(confirm=False)
        self.assertIsNone(load_component_snapshot(self.proj, "edit").resolve_link)
        self.assertIsNone(self.bridge.get_project_binding("My Cut", "Local Database", "Obol"))
        self.assertTrue(json.loads(res_file.read_text(encoding="utf-8"))["unlinked"])

    # -- Restore ---------------------------------------------------------------------------------------------
    def test_restore_copy_vs_roll_back(self) -> None:
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="MusicVideo_Resolve"))
        v1 = save_resolve_version(self.ws, self.studio, self.proj, "edit")
        save_resolve_version(self.ws, self.studio, self.proj, "edit")
        drp_v1 = (self.proj / "edit" / v1.primary_file).resolve()

        d_copy = ResolveRestoreSnapshotDialog(None, self.ws, self.studio, self.proj, "edit", 1, drp_v1)
        self.assertTrue(d_copy.copy_radio.isChecked())
        d_copy._on_import()
        self.assertEqual(d_copy.restored_project_name, "MusicVideo_Resolve_v001")
        snap = load_component_snapshot(self.proj, "edit")
        self.assertEqual(snap.resolve_link.project_name, "MusicVideo_Resolve")
        self.assertEqual(len(snap.working_versions), 2)

        d_rb = ResolveRestoreSnapshotDialog(None, self.ws, self.studio, self.proj, "edit", 1, drp_v1)
        d_rb.rollback_radio.setChecked(True)
        self.assertEqual(d_rb.target_name_edit.text(), "MusicVideo_Resolve_rollback_v001")
        d_rb._on_import()
        snap = load_component_snapshot(self.proj, "edit")
        self.assertEqual(snap.resolve_link.project_name, "MusicVideo_Resolve_rollback_v001")
        self.assertEqual(snap.working_versions[-1].version, 3)
        self.assertEqual(snap.working_versions[-1].comment, "Rolled back from v001")
        self.assertEqual(d_rb.new_version_label, "v003")
        self.assertIn("MusicVideo_Resolve", self.mock_res.pm.projects)  # old project untouched

        # CLI roll back over file IPC (fake Obol Bridge) picks a non-colliding name
        with _FakeLuaBridge(self.bridge, self.mock_res):
            time.sleep(0.1)
            rc = run_cli(
                ["resolve", "restore", "-p", "ep_proj", "-t", "edit", "--version", "1", "--rollback", "--no-studio-api", "--json"],
                hub=self.hub,
            )
        self.assertEqual(rc, 0)
        snap = load_component_snapshot(self.proj, "edit")
        self.assertEqual(snap.resolve_link.project_name, "MusicVideo_Resolve_rollback_v001_2")
        self.assertEqual(snap.working_versions[-1].version, 4)

    # -- Publish / installer / GUI Save Version --------------------------------------------------------
    def test_publish_save_version_first_default(self) -> None:
        res_file = self.root / "pub.json"
        ctx = {"project_name": "MusicVideo_Resolve", "render_presets": [], "quick_export_presets": []}
        d_pub = ResolveExportPublishDialog(
            None, self.hub, self.ws, self.bridge, context_data=ctx, result_file=res_file,
            default_project="ep_proj", default_component="edit",
        )
        self.assertTrue(d_pub.drp_snapshot_chk.isChecked())
        d_pub._on_execute()
        plan = json.loads(res_file.read_text(encoding="utf-8"))
        self.assertEqual(plan["drp_snapshot"]["component_path"], "edit")
        self.assertIn("source_working_version", plan["sync_args"])
        d_pub.close()
        self.assertIn("register-version", render_resolve_publish_action_lua())
        self.assertNotIn('"work", "ingest"', render_resolve_publish_action_lua())

        d_live = ResolveExportPublishDialog(
            None, self.hub, self.ws, self.studio, default_project="ep_proj", default_component="edit",
        )
        self.assertTrue(d_live.drp_snapshot_chk.isChecked())
        with patch.object(QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok):
            d_live._on_execute()
        assert d_live.saved_version_bundle is not None and d_live.published_bundle is not None
        self.assertEqual(d_live.published_bundle.source_working_version, d_live.saved_version_bundle.version)
        d_live.close()

    def test_installer_renames_scripts_and_experimental_autostart(self) -> None:
        scripts_dir = self.root / "ResolveScripts"
        util = scripts_dir / "Utility"
        util.mkdir(parents=True)
        for old in LEGACY_RESOLVE_UTILITY_SCRIPTS:
            (util / old).write_text("-- old obol script\n", encoding="utf-8")
        inst = ResolveInstaller(self.hub)
        with patch.object(ResolveInstaller, "scripts_installed", _REAL_SCRIPTS_INSTALLED), patch.object(
            ResolveInstaller, "autostart_installed", _REAL_AUTOSTART_INSTALLED
        ):
            self.assertFalse(inst.scripts_installed(scripts_dir))
            st = inst.install(scripts_dir=scripts_dir, allow_studio_api=False)
            self.assertTrue(inst.scripts_installed(scripts_dir))
            for old in LEGACY_RESOLVE_UTILITY_SCRIPTS:
                self.assertFalse((util / old).exists(), old)
            self.assertIn("Obol - Start Bridge.lua", st["scripts_installed"])
            self.assertIn("Obol - Link This Project.lua", st["scripts_installed"])
            self.assertIn("Obol - Save Version.lua", st["scripts_installed"])
            self.assertFalse(st["autostart_installed"])  # experimental: off by default

            st_on = inst.install(scripts_dir=scripts_dir, allow_studio_api=False, auto_start_bridge=True)
            self.assertTrue(st_on["autostart_installed"])
            lib = (scripts_dir / "Obol_AutoStart.scriptlib").read_text(encoding="utf-8")
            self.assertIn("BEGIN OBOL BRIDGE AUTOSTART", lib)
            self.assertIn("Obol - Start Bridge.lua", lib)
            self.assertIn("autostart_marker.json", lib)
            # None keeps the current state (e.g. "Install all detected")
            self.assertTrue(inst.install(scripts_dir=scripts_dir, allow_studio_api=False)["autostart_installed"])
            rep = DCCIntegrationManager(self.hub, allow_resolve_studio_api=False).get_report("resolve", target_dir=scripts_dir)
            row = next(c for c in rep.checks if c.label.startswith("Auto-Start Bridge"))
            self.assertEqual(row.state, "warn")  # installed but never ran
            self.assertTrue(inst.install(scripts_dir=scripts_dir, allow_studio_api=False, auto_start_bridge=False)["autostart_installed"] is False)
            inst.install(scripts_dir=scripts_dir, allow_studio_api=False, auto_start_bridge=True)
            inst.uninstall(scripts_dir=scripts_dir, allow_studio_api=False)
            self.assertFalse((scripts_dir / "Obol_AutoStart.scriptlib").exists())

    def test_gui_save_version_mismatch_and_last_saved_banner(self) -> None:
        self._add_project("EP01_edit")
        self.ws.set_resolve_link(self.proj, "edit", ResolveProjectLink(project_name="EP01_edit"))
        win = self._window()
        try:
            win.resolve_bridge = self.studio
            win._ask_resolve_mismatch = lambda linked, open_: "switch"  # type: ignore[method-assign]
            win._action_resolve_save_version()
            snap = load_component_snapshot(self.proj, "edit")
            self.assertEqual(snap.working_versions[-1].custom["resolve_project"], "EP01_edit")
            self.assertEqual(self.mock_res.pm.GetCurrentProject().GetName(), "EP01_edit")
            win._force_resolve_banner_refresh()
            self.assertTrue(win.resolve_banner_saved_label.text().startswith("Last saved: v001"))
            # Amber once the last save is older than the reminder threshold while the project is open
            self.hub.config.resolve_save_reminder_minutes = 1
            with patch.object(type(win), "_resolve_age_text", staticmethod(lambda _iso: ("2h ago", 120.0))):
                win._refresh_resolve_project_banner(state=self.studio.get_state())
            self.assertIn("2h ago", win.resolve_banner_saved_label.text())
            self.assertIn("#fbbf24", win.resolve_banner_saved_label.styleSheet())
            self.assertEqual(self.hub.config.to_dict()["resolve_save_reminder_minutes"], 1)
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
