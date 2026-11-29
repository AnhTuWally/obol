"""Tests for Convert / Derive Representation engine, CLI, and GUI."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog

from obol.cli.main import run_cli
from obol.core.derive import (
    DeriveDestination,
    execute_derive,
    find_ffmpeg,
    get_operation,
    list_operations,
    preview_destination_path,
    resolve_source_from_snapshot,
    suggest_destination,
)
from obol.core.hub import ObolHub
from obol.core.storage import load_component_snapshot, read_component_history
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.derive_dialog import DeriveRepresentationDialog


def _make_test_mp4(path: Path) -> None:
    ffmpeg_exe = find_ffmpeg()
    assert ffmpeg_exe is not None
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=0.5:size=160x90:rate=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=0.5",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


class TestDeriveUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        self.proot = self.ws.init_project(
            "DeriveTest",
            self.root / "client" / "DeriveTest",
            project_template="simple_media",
            custom_components=["video", "audio"],
            seed_initial_working=False,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_list_operations_filters_by_extension(self) -> None:
        mp4_ops = {op.id for op in list_operations(".mp4")}
        self.assertIn("extract_audio_wav", mp4_ops)
        self.assertIn("extract_audio_mp3", mp4_ops)
        self.assertIn("video_proxy_mp4", mp4_ops)
        self.assertIn("strip_audio_mp4", mp4_ops)
        self.assertIn("extract_frame_png", mp4_ops)
        self.assertIn("audio_normalize_wav", mp4_ops)
        self.assertNotIn("audio_to_flac", mp4_ops)

        wav_ops = {op.id for op in list_operations("wav")}
        self.assertIn("audio_to_mp3", wav_ops)
        self.assertIn("audio_to_flac", wav_ops)
        self.assertIn("audio_normalize_wav", wav_ops)
        self.assertNotIn("video_proxy_mp4", wav_ops)

        self.assertEqual(list_operations(".txt"), [])

    def test_suggest_destination_defaults_and_preview(self) -> None:
        src_mp4 = self.root / "clip.mp4"
        src_mp4.write_bytes(b"fake-mp4")
        self.ws.publish_version(
            self.proot,
            "video",
            source_files=[src_mp4],
            deliverable_name="main",
            comment="Master video",
        )
        snap_v = load_component_snapshot(self.proot, "video")
        pub_source = resolve_source_from_snapshot(
            self.proot, "video", snap_v, kind="published", deliverable_path="main", version=1
        )

        # Published .mp4 -> WAV attaches to same release cleanly without label
        op_wav = get_operation("extract_audio_wav")
        dest_wav = suggest_destination(self.ws, pub_source, op_wav)
        self.assertEqual(dest_wav.mode, "same_release")
        self.assertEqual(dest_wav.deliverable_name, "main")
        self.assertEqual(dest_wav.target_version, 1)
        self.assertEqual(dest_wav.output_label, "")
        self.assertEqual(
            preview_destination_path(self.ws, self.proot, pub_source, op_wav, dest_wav),
            "video/published/main/v001/main_v001.wav",
        )

        # Published .mp4 -> Proxy .mp4 attaches to same release with 'proxy' label
        op_proxy = get_operation("video_proxy_mp4")
        dest_proxy = suggest_destination(self.ws, pub_source, op_proxy)
        self.assertEqual(dest_proxy.mode, "same_release")
        self.assertEqual(dest_proxy.output_label, "proxy")
        self.assertEqual(
            preview_destination_path(self.ws, self.proot, pub_source, op_proxy, dest_proxy),
            "video/published/main/v001/main_proxy_v001.mp4",
        )

        # Repo .mp4 -> WAV routes into repo/audio/<stem>/v001/
        self.ws.ingest_repo_asset(self.proot, "video", src_mp4, asset_path="references/clip")
        snap_v2 = load_component_snapshot(self.proot, "video")
        repo_mp4 = resolve_source_from_snapshot(
            self.proot, "video", snap_v2, kind="repo", asset_path="references/clip"
        )
        dest_repo_wav = suggest_destination(self.ws, repo_mp4, op_wav)
        self.assertEqual(dest_repo_wav.mode, "repo")
        self.assertEqual(dest_repo_wav.asset_path, "audio/clip")
        self.assertEqual(
            preview_destination_path(self.ws, self.proot, repo_mp4, op_wav, dest_repo_wav),
            "video/repo/audio/clip/v001/clip_v001.wav",
        )

        # Repo .wav -> normalized .wav suffixes asset path to avoid colliding with source stream
        src_wav = self.root / "vox.wav"
        src_wav.write_bytes(b"fake-wav")
        self.ws.ingest_repo_asset(self.proot, "audio", src_wav, asset_path="audio/vox")
        snap_a = load_component_snapshot(self.proot, "audio")
        repo_wav = resolve_source_from_snapshot(
            self.proot, "audio", snap_a, kind="repo", asset_path="audio/vox"
        )
        op_norm = get_operation("audio_normalize_wav")
        dest_norm = suggest_destination(self.ws, repo_wav, op_norm)
        self.assertEqual(dest_norm.mode, "repo")
        self.assertEqual(dest_norm.asset_path, "audio/vox_norm")
        self.assertEqual(
            preview_destination_path(self.ws, self.proot, repo_wav, op_norm, dest_norm),
            "audio/repo/audio/vox_norm/v001/vox_norm_v001.wav",
        )

    def test_missing_ffmpeg_or_nonzero_exit_raises_clean_error(self) -> None:
        src_mp4 = self.root / "clip.mp4"
        src_mp4.write_bytes(b"fake-mp4")
        self.ws.ingest_repo_asset(self.proot, "video", src_mp4, asset_path="references/clip")
        snap = load_component_snapshot(self.proot, "video")
        source = resolve_source_from_snapshot(self.proot, "video", snap, kind="repo", asset_path="references/clip")
        op = get_operation("extract_audio_wav")
        dest = suggest_destination(self.ws, source, op)

        with patch("obol.core.derive.find_ffmpeg", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                execute_derive(self.ws, source, op, dest)
            self.assertIn("FFmpeg", str(ctx.exception))

        fake_proc = subprocess.CompletedProcess(args=["ffmpeg"], returncode=1, stdout="", stderr="bad input stream")
        with patch("obol.core.derive.find_ffmpeg", return_value="ffmpeg"), patch(
            "obol.core.derive._run_ffmpeg", return_value=fake_proc
        ):
            with self.assertRaises(RuntimeError) as ctx2:
                execute_derive(self.ws, source, op, dest)
            self.assertIn("bad input stream", str(ctx2.exception))


@unittest.skipUnless(find_ffmpeg(), "ffmpeg not installed")
class TestDeriveFFmpegAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        self.proot = self.ws.init_project(
            "StudioProj",
            self.root / "client" / "StudioProj",
            project_template="simple_media",
            custom_components=["video", "audio"],
            seed_initial_working=False,
        )
        self.sample_mp4 = self.root / "sample.mp4"
        _make_test_mp4(self.sample_mp4)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_publish_same_release_extract_mp3_and_proxy_mp4_and_still(self) -> None:
        self.ws.publish_version(
            self.proot,
            "video",
            source_files=[self.sample_mp4],
            deliverable_name="main",
            comment="Original edit master",
        )
        snap = load_component_snapshot(self.proot, "video")
        source = resolve_source_from_snapshot(
            self.proot, "video", snap, kind="published", deliverable_path="main", version=1
        )

        # 1) Extract MP3 into same release
        op_mp3 = get_operation("extract_audio_mp3")
        dest_mp3 = suggest_destination(self.ws, source, op_mp3)
        res_mp3 = execute_derive(self.ws, source, op_mp3, dest_mp3)
        self.assertEqual(res_mp3.output_rel_path, "published/main/v001/main_v001.mp3")
        self.assertTrue(res_mp3.output_abs_path.is_file())
        self.assertGreater(res_mp3.output_abs_path.stat().st_size, 0)

        snap_after = load_component_snapshot(self.proot, "video")
        rel_bundle = snap_after.published_deliverables["main"].versions[0]
        self.assertEqual(rel_bundle.comment, "Original edit master")
        self.assertEqual(rel_bundle.custom.get("derived_from"), "video:published/main/v001/main_v001.mp4")
        self.assertEqual(rel_bundle.custom.get("derived_op"), "extract_audio_mp3")
        file_names = {Path(tf.rel_path).name for tf in rel_bundle.files}
        self.assertEqual(file_names, {"main_v001.mp4", "main_v001.mp3"})

        # 2) Create proxy MP4 into same release (does not overwrite main_v001.mp4)
        op_proxy = get_operation("video_proxy_mp4")
        dest_proxy = suggest_destination(self.ws, source, op_proxy)
        res_proxy = execute_derive(self.ws, source, op_proxy, dest_proxy)
        self.assertEqual(res_proxy.output_rel_path, "published/main/v001/main_proxy_v001.mp4")
        self.assertTrue(res_proxy.output_abs_path.is_file())

        # 3) Extract still PNG on 0.5s clip (exercises short-clip timestamp=0 fallback)
        op_still = get_operation("extract_frame_png")
        dest_still = suggest_destination(self.ws, source, op_still)
        res_still = execute_derive(self.ws, source, op_still, dest_still)
        self.assertEqual(res_still.output_rel_path, "published/main/v001/main_v001.png")
        self.assertTrue(res_still.output_abs_path.is_file())
        self.assertGreater(res_still.output_abs_path.stat().st_size, 0)

        # Ledger includes FILE_DERIVED events
        events = read_component_history(self.proot, "video", limit=20)
        derived_events = [e for e in events if e.event == "FILE_DERIVED"]
        self.assertEqual(len(derived_events), 3)

    def test_cross_component_and_repo_provenance_inheritance(self) -> None:
        # Cross-component: video published -> audio repo
        self.ws.publish_version(
            self.proot,
            "video",
            source_files=[self.sample_mp4],
            deliverable_name="main",
            comment="Cut",
        )
        snap_v = load_component_snapshot(self.proot, "video")
        pub_src = resolve_source_from_snapshot(
            self.proot, "video", snap_v, kind="published", deliverable_path="main", version=1
        )
        op_wav = get_operation("extract_audio_wav")
        dest_cross = DeriveDestination(
            mode="repo",
            component_path="audio",
            asset_path="audio/main_ref",
        )
        res_cross = execute_derive(self.ws, pub_src, op_wav, dest_cross)
        self.assertEqual(res_cross.output_rel_path, "repo/audio/main_ref/v001/main_ref_v001.wav")
        self.assertTrue((self.proot / "audio" / res_cross.output_rel_path).is_file())

        # Repo -> Repo provenance inheritance
        self.ws.ingest_repo_asset(
            self.proot,
            "video",
            self.sample_mp4,
            asset_path="references/broll",
            author="Jane Doe",
            source_info="Camera A",
            url="https://example.com/broll",
            license_info="CC-BY-4.0",
            tags=["broll"],
        )
        snap_v2 = load_component_snapshot(self.proot, "video")
        repo_src = resolve_source_from_snapshot(
            self.proot, "video", snap_v2, kind="repo", asset_path="references/broll"
        )
        dest_repo = suggest_destination(self.ws, repo_src, op_wav)
        res_repo = execute_derive(self.ws, repo_src, op_wav, dest_repo)
        snap_v3 = load_component_snapshot(self.proot, "video")
        derived_asset = snap_v3.repo_assets[res_repo.asset_path]
        self.assertEqual(derived_asset.author, "Jane Doe")
        self.assertEqual(derived_asset.source, "Camera A")
        self.assertEqual(derived_asset.url, "https://example.com/broll")
        self.assertEqual(derived_asset.license, "CC-BY-4.0")
        self.assertEqual(derived_asset.custom.get("derived_from"), "video:repo/references/broll/v001/broll_v001.mp4")

    def test_cli_derive_ops_and_run_roundtrip(self) -> None:
        buf_ops = StringIO()
        with redirect_stdout(buf_ops):
            rc = run_cli(["derive", "ops", "--ext", ".mp4", "--json"], hub=self.hub)
        self.assertEqual(rc, 0)
        ops_json = json.loads(buf_ops.getvalue())
        self.assertTrue(any(o["id"] == "extract_audio_wav" for o in ops_json["operations"]))

        self.ws.publish_version(
            self.proot,
            "video",
            source_files=[self.sample_mp4],
            deliverable_name="main",
            comment="CLI source",
        )
        buf_run = StringIO()
        with redirect_stdout(buf_run):
            rc2 = run_cli(
                [
                    "derive",
                    "run",
                    "-p",
                    "StudioProj",
                    "-t",
                    "video",
                    "--from-publish",
                    "main",
                    "--op",
                    "extract_audio_wav",
                    "--opt",
                    "sample_rate=44100",
                    "--json",
                ],
                hub=self.hub,
            )
        self.assertEqual(rc2, 0)
        run_json = json.loads(buf_run.getvalue())
        self.assertTrue(run_json["ok"])
        self.assertEqual(run_json["output_rel_path"], "published/main/v001/main_v001.wav")
        self.assertTrue(Path(run_json["output_abs_path"]).is_file())


class TestDeriveGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        self.proot = self.ws.init_project(
            "GuiProj",
            self.root / "client" / "GuiProj",
            project_template="simple_media",
            custom_components=["video", "audio"],
            seed_initial_working=False,
        )
        self.clip = self.root / "clip.mp4"
        self.clip.write_bytes(b"mp4-bytes")
        self.notes = self.root / "notes.txt"
        self.notes.write_text("plain text", encoding="utf-8")

    def tearDown(self) -> None:
        self.app.processEvents()
        self.tmp.cleanup()

    def test_derive_dialog_preview_and_destination_switching(self) -> None:
        self.ws.publish_version(
            self.proot,
            "video",
            source_files=[self.clip],
            deliverable_name="main",
            comment="Edit",
        )
        snap = load_component_snapshot(self.proot, "video")
        source = resolve_source_from_snapshot(
            self.proot, "video", snap, kind="published", deliverable_path="main", version=1
        )
        dlg = DeriveRepresentationDialog(
            None,
            self.hub,
            self.ws,
            source,
            preselected_op_id="extract_audio_mp3",
            ffmpeg_available=True,
        )
        self.assertEqual(dlg.selected_operation().id, "extract_audio_mp3")
        self.assertTrue(dlg.radio_same_release.isChecked())
        self.assertIn("video/published/main/v001/main_v001.mp3", dlg.preview_path_label.text())

        # Switch to Repo Asset in 'audio' component
        dlg.radio_repo.setChecked(True)
        audio_idx = dlg.repo_comp_combo.findData("audio")
        self.assertGreaterEqual(audio_idx, 0)
        dlg.repo_comp_combo.setCurrentIndex(audio_idx)
        self.assertIn("audio/repo/audio/main/v001/main_v001.mp3", dlg.preview_path_label.text())

        dest = dlg.build_destination()
        self.assertEqual(dest.mode, "repo")
        self.assertEqual(dest.component_path, "audio")
        self.assertEqual(dest.asset_path, "audio/main")
        dlg.close()
        dlg.deleteLater()

    def test_main_window_buttons_lineage_and_action(self) -> None:
        self.ws.ingest_repo_asset(
            self.proot,
            "video",
            self.clip,
            asset_path="references/clip",
            custom={
                "derived_from": "video:published/main/v001/main_v001.mp4",
                "derived_op": "video_proxy_mp4",
                "derived_op_label": "Create Proxy Video (MP4)",
            },
        )
        self.ws.ingest_repo_asset(self.proot, "video", self.notes, asset_path="references/notes")
        self.ws.publish_version(
            self.proot,
            "video",
            source_files=[self.clip],
            deliverable_name="main",
            comment="Master",
        )

        win = ObolMainWindow(hub=self.hub, initial_project="GuiProj", initial_component="video")
        try:
            shortcut_keys = {k for k, _d, _cb in win._shortcut_table()}
            self.assertIn("Ctrl+Shift+T", shortcut_keys)

            # Repo tab: mp4 enables repo_derive_btn and displays lineage; txt disables it
            win.triad_tabs.setCurrentIndex(1)
            for i in range(win.repo_asset_tree.topLevelItemCount()):
                cat_item = win.repo_asset_tree.topLevelItem(i)
                for j in range(cat_item.childCount()):
                    child = cat_item.child(j)
                    ap = child.data(0, Qt.ItemDataRole.UserRole)
                    if ap == "references/clip":
                        win.repo_asset_tree.setCurrentItem(child)
                        break
            self.assertTrue(win.repo_derive_btn.isEnabled())
            self.assertIn("Derived from video:published/main/v001/main_v001.mp4", win.insp_lineage_label.text())

            for i in range(win.repo_asset_tree.topLevelItemCount()):
                cat_item = win.repo_asset_tree.topLevelItem(i)
                for j in range(cat_item.childCount()):
                    child = cat_item.child(j)
                    if child.data(0, Qt.ItemDataRole.UserRole) == "references/notes":
                        win.repo_asset_tree.setCurrentItem(child)
                        break
            self.assertFalse(win.repo_derive_btn.isEnabled())

            # Published tab: mp4 enables pub_derive_btn and triggers _action_derive_selected
            win.triad_tabs.setCurrentIndex(2)
            self.assertTrue(win.pub_derive_btn.isEnabled())

            fake_res = type(
                "FakeRes",
                (),
                {
                    "destination": DeriveDestination(mode="same_release", component_path="video"),
                    "output_rel_path": "published/main/v001/main_v001.wav",
                    "output_abs_path": self.proot / "video/published/main/v001/main_v001.wav",
                    "asset_path": "",
                    "deliverable_path": "main",
                },
            )()
            with patch("obol.gui.window_triad_actions.DeriveRepresentationDialog") as dlg_cls, patch(
                "obol.gui.window_triad_actions.execute_derive", return_value=fake_res
            ) as exec_mock:
                inst = dlg_cls.return_value
                inst.exec.return_value = QDialog.DialogCode.Accepted
                inst.selected_operation.return_value = get_operation("extract_audio_wav")
                inst.selected_options.return_value = {"sample_rate": "48000"}
                inst.build_destination.return_value = DeriveDestination(
                    mode="same_release",
                    component_path="video",
                    deliverable_name="main",
                    target_version=1,
                )
                win._action_derive_selected()

            exec_mock.assert_called_once()
            self.assertIn("Derived video/published/main/v001/main_v001.wav", win.status_feedback_label.text())
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
