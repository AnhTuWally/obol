"""Unit tests for Qt-free preview classification, extractors, disk cache, and vault-synced custom thumbs."""

from __future__ import annotations

import math
import os
import struct
import tempfile
import time
import unittest
import wave
import zipfile
from pathlib import Path

from obol.core.hub import ObolHub
from obol.core.models import GlobalConfig
from obol.core.preview import (
    PreviewDiskCache,
    PreviewKind,
    classify_preview_kind,
    delete_custom_thumbnail_file,
    get_component_thumbs_dir,
    probe_file_core,
    resolve_custom_thumbnail,
)
from obol.core.sync import SyncEngine
from obol.core.workspace import ObolWorkspace


def _write_test_wav(path: Path, freq: float = 440.0, duration_sec: float = 0.25, rate: int = 8000) -> None:
    n_frames = int(rate * duration_sec)
    frames = bytearray()
    for i in range(n_frames):
        val = int(28000 * math.sin(2.0 * math.pi * freq * i / rate))
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))


class TestPreviewCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.cache = PreviewDiskCache(self.root / "cache" / "thumbnails")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_global_config_defaults_and_roundtrip(self) -> None:
        cfg = GlobalConfig()
        self.assertTrue(cfg.show_inline_thumbnails)
        self.assertEqual(cfg.thumbnail_cache_max_mb, 200)
        rt = GlobalConfig.from_dict({"show_inline_thumbnails": False, "thumbnail_cache_max_mb": 50})
        self.assertFalse(rt.show_inline_thumbnails)
        self.assertEqual(rt.thumbnail_cache_max_mb, 50)

    def test_classify_preview_kind(self) -> None:
        self.assertEqual(classify_preview_kind(Path("shot.PNG")), PreviewKind.IMAGE)
        self.assertEqual(classify_preview_kind(Path("cut.mp4")), PreviewKind.VIDEO)
        self.assertEqual(classify_preview_kind(Path("stem.wav")), PreviewKind.AUDIO)
        self.assertEqual(classify_preview_kind(Path("script.pdf")), PreviewKind.PDF)
        self.assertEqual(classify_preview_kind(Path("notes.md")), PreviewKind.TEXT)
        self.assertEqual(classify_preview_kind(Path("mix.rpp")), PreviewKind.DCC)
        self.assertEqual(classify_preview_kind(Path("blob.bin")), PreviewKind.UNKNOWN)

    def test_wav_probe_extracts_meta_peaks_and_uses_cache(self) -> None:
        wav_path = self.root / "tone.wav"
        _write_test_wav(wav_path, duration_sec=0.5, rate=8000)

        meta, img_path = probe_file_core(wav_path, self.cache)
        self.assertEqual(meta.kind, PreviewKind.AUDIO)
        self.assertIsNone(img_path)
        self.assertEqual(meta.sample_rate, 8000)
        self.assertEqual(meta.channels, 1)
        self.assertEqual(meta.bit_depth, 16)
        self.assertAlmostEqual(meta.duration_sec, 0.5, places=2)
        self.assertTrue(len(meta.waveform_peaks) > 0)
        self.assertGreater(max(meta.waveform_peaks), 0.5)
        chips = meta.summary_chips()
        self.assertIn("8 kHz", chips)
        self.assertIn("Mono", chips)

        # Cache hit check
        st = wav_path.stat()
        key = self.cache.cache_key(wav_path, st.st_size, st.st_mtime_ns, bucket="card")
        self.assertIsNotNone(self.cache.get_meta(key))

        # Mutate file -> new cache key
        time.sleep(0.02)
        _write_test_wav(wav_path, duration_sec=1.0, rate=8000)
        meta2, _ = probe_file_core(wav_path, self.cache)
        self.assertAlmostEqual(meta2.duration_sec, 1.0, places=2)

    def test_kra_extracts_embedded_preview_png(self) -> None:
        kra_path = self.root / "paint.kra"
        fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        with zipfile.ZipFile(kra_path, "w") as zf:
            zf.writestr("mergedimage.png", fake_png)

        meta, img_path = probe_file_core(kra_path, self.cache)
        self.assertEqual(meta.kind, PreviewKind.DCC)
        self.assertEqual(meta.dcc_summary, "Krita Document")
        self.assertIsNotNone(img_path)
        assert img_path is not None
        self.assertEqual(img_path.read_bytes(), fake_png)

    def test_rpp_and_text_extractors(self) -> None:
        rpp = self.root / "song.rpp"
        rpp.write_text(
            "<REAPER_PROJECT 0.1\n  TEMPO 128.5 4 4\n  <TRACK\n  >\n  <TRACK\n  >\n>\n",
            encoding="utf-8",
        )
        meta_rpp, img_rpp = probe_file_core(rpp, self.cache)
        self.assertEqual(meta_rpp.kind, PreviewKind.DCC)
        self.assertIsNone(img_rpp)
        self.assertIn("2 tracks", meta_rpp.dcc_summary)
        self.assertIn("128.5 BPM", meta_rpp.dcc_summary)
        self.assertIn("4/4", meta_rpp.dcc_summary)

        txt = self.root / "notes.txt"
        txt.write_text("Line 1\nLine 2\nLine 3\n", encoding="utf-8")
        meta_txt, _ = probe_file_core(txt, self.cache)
        self.assertEqual(meta_txt.kind, PreviewKind.TEXT)
        self.assertEqual(meta_txt.line_count, 3)
        self.assertIn("Line 2", meta_txt.text_snippet)

    def test_missing_and_remote_only(self) -> None:
        missing = self.root / "does_not_exist.wav"
        meta_m, img_m = probe_file_core(missing, self.cache)
        self.assertEqual(meta_m.kind, PreviewKind.MISSING)
        self.assertIsNone(img_m)

        meta_r, img_r = probe_file_core(missing, self.cache, is_remote_only=True)
        self.assertTrue(meta_r.is_remote_only)
        self.assertIn("On Server (not checked out)", meta_r.summary_chips())
        self.assertIsNone(img_r)

    def test_disk_cache_prune(self) -> None:
        for idx in range(5):
            p = self.cache.cache_dir / f"item_{idx}.png"
            p.write_bytes(b"x" * 1024)
            os.utime(p, (1000 + idx, 1000 + idx))
        removed = self.cache.prune_if_needed(max_bytes=2500)
        self.assertGreaterEqual(removed, 3)

    def test_custom_thumbnail_stored_in_obol_and_synced_with_vault(self) -> None:
        hub = ObolHub(hub_dir=self.root / "hub")
        hub.set_client_root(self.root / "client")
        vault_dir = self.root / "vault"
        hub.connect_vault(vault_dir)

        ws = ObolWorkspace(hub)
        proj_root = self.root / "client" / "sync_proj"
        ws.init_project("sync_proj", proj_root, project_template="simple_media")
        ws.create_component(proj_root, "audio/main", software_override="reaper")

        thumbs_dir = get_component_thumbs_dir(proj_root, "audio/main")
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        custom_file = thumbs_dir / "w_v001.png"
        custom_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 32)

        resolved = resolve_custom_thumbnail(proj_root, "audio/main", "thumbs/w_v001.png")
        self.assertEqual(resolved, custom_file.resolve())
        # Path traversal outside component meta dir is rejected
        self.assertIsNone(resolve_custom_thumbnail(proj_root, "audio/main", "../../outside.png"))

        sync = SyncEngine(hub)
        sync.sync_metadata("sync_proj")

        vault_thumb = (
            vault_dir / "projects" / "sync_proj" / ".obol" / "tasks" / "audio__main" / "thumbs" / "w_v001.png"
        )
        self.assertTrue(vault_thumb.is_file())
        self.assertEqual(vault_thumb.read_bytes(), custom_file.read_bytes())

        delete_custom_thumbnail_file(proj_root, "audio/main", "thumbs/w_v001.png")
        self.assertFalse(custom_file.exists())


if __name__ == "__main__":
    unittest.main()
