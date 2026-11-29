"""Qt-free media probing, waveform/poster/DCC extractors, disk thumbnail cache, and vault-synced custom thumbs."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import wave
import zipfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from obol.core.storage import get_component_meta_dir

EXTRACTOR_VERSION = 1

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".svg", ".ico"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".mxf", ".m4v"})
AUDIO_EXTS = frozenset({".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg", ".m4a", ".aac", ".bwf"})
PDF_EXTS = frozenset({".pdf"})
TEXT_EXTS = frozenset({".txt", ".md", ".srt", ".vtt", ".json", ".toml", ".csv", ".xml", ".lua", ".py", ".log"})
DCC_EXTS = frozenset({".rpp", ".drp", ".blend", ".fcproj", ".als", ".kra", ".psd", ".mid", ".midi"})

_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_TEMPO_RE = re.compile(r"^\s*TEMPO\s+([0-9]+(?:\.[0-9]+)?)(?:\s+(\d+)\s+(\d+))?", re.MULTILINE)
_TRACK_RE = re.compile(r"^\s*<TRACK\b", re.MULTILINE)


class PreviewKind(str, Enum):
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    PDF = "pdf"
    TEXT = "text"
    DCC = "dcc"
    UNKNOWN = "unknown"
    MISSING = "missing"


def classify_preview_kind(path: Path) -> PreviewKind:
    """Classifies a file path into a coarse PreviewKind based on its extension."""
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return PreviewKind.IMAGE
    if ext in VIDEO_EXTS:
        return PreviewKind.VIDEO
    if ext in AUDIO_EXTS:
        return PreviewKind.AUDIO
    if ext in PDF_EXTS:
        return PreviewKind.PDF
    if ext in TEXT_EXTS:
        return PreviewKind.TEXT
    if ext in DCC_EXTS:
        return PreviewKind.DCC
    return PreviewKind.UNKNOWN


def format_duration_short(seconds: float) -> str:
    """Formats seconds as MM:SS or H:MM:SS."""
    if seconds <= 0:
        return ""
    total = int(round(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_size_short(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes > 0:
        return f"{size_bytes} B"
    return ""


@dataclass
class PreviewMetadata:
    """Extracted preview and technical context for one file."""

    kind: PreviewKind
    file_name: str = ""
    ext: str = ""
    size_bytes: int = 0
    width: int = 0
    height: int = 0
    duration_sec: float = 0.0
    fps: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    bit_depth: int = 0
    codec: str = ""
    page_count: int = 0
    line_count: int = 0
    text_snippet: str = ""
    dcc_summary: str = ""
    waveform_peaks: list[float] = field(default_factory=list)
    is_custom_thumb: bool = False
    is_remote_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "file_name": self.file_name,
            "ext": self.ext,
            "size_bytes": int(self.size_bytes),
            "width": int(self.width),
            "height": int(self.height),
            "duration_sec": float(self.duration_sec),
            "fps": float(self.fps),
            "sample_rate": int(self.sample_rate),
            "channels": int(self.channels),
            "bit_depth": int(self.bit_depth),
            "codec": self.codec,
            "page_count": int(self.page_count),
            "line_count": int(self.line_count),
            "text_snippet": self.text_snippet,
            "dcc_summary": self.dcc_summary,
            "waveform_peaks": [round(float(x), 4) for x in self.waveform_peaks],
            "is_custom_thumb": bool(self.is_custom_thumb),
            "is_remote_only": bool(self.is_remote_only),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PreviewMetadata:
        kind_raw = str(data.get("kind", PreviewKind.UNKNOWN.value))
        try:
            kind = PreviewKind(kind_raw)
        except ValueError:
            kind = PreviewKind.UNKNOWN
        peaks_raw = data.get("waveform_peaks") or []
        peaks = [max(0.0, min(1.0, float(x))) for x in peaks_raw] if isinstance(peaks_raw, list) else []
        return cls(
            kind=kind,
            file_name=str(data.get("file_name", "")),
            ext=str(data.get("ext", "")),
            size_bytes=int(data.get("size_bytes", 0) or 0),
            width=int(data.get("width", 0) or 0),
            height=int(data.get("height", 0) or 0),
            duration_sec=float(data.get("duration_sec", 0.0) or 0.0),
            fps=float(data.get("fps", 0.0) or 0.0),
            sample_rate=int(data.get("sample_rate", 0) or 0),
            channels=int(data.get("channels", 0) or 0),
            bit_depth=int(data.get("bit_depth", 0) or 0),
            codec=str(data.get("codec", "")),
            page_count=int(data.get("page_count", 0) or 0),
            line_count=int(data.get("line_count", 0) or 0),
            text_snippet=str(data.get("text_snippet", "")),
            dcc_summary=str(data.get("dcc_summary", "")),
            waveform_peaks=peaks,
            is_custom_thumb=bool(data.get("is_custom_thumb", False)),
            is_remote_only=bool(data.get("is_remote_only", False)),
        )

    def summary_chips(self) -> list[str]:
        """Returns concise metadata chips for display under the preview."""
        chips: list[str] = []
        if self.is_remote_only:
            chips.append("On Server (not checked out)")
        if self.width > 0 and self.height > 0:
            chips.append(f"{self.width}×{self.height}")
        if self.fps > 0:
            fps_txt = f"{self.fps:.2f}".rstrip("0").rstrip(".")
            chips.append(f"{fps_txt} fps")
        if self.duration_sec > 0:
            chips.append(format_duration_short(self.duration_sec))
        if self.sample_rate > 0:
            khz = self.sample_rate / 1000.0
            sr_txt = f"{khz:.1f}".rstrip("0").rstrip(".")
            chips.append(f"{sr_txt} kHz")
        if self.channels > 0:
            if self.channels == 1:
                chips.append("Mono")
            elif self.channels == 2:
                chips.append("Stereo")
            else:
                chips.append(f"{self.channels} ch")
        if self.bit_depth > 0:
            chips.append(f"{self.bit_depth}-bit")
        if self.codec:
            chips.append(self.codec.upper() if len(self.codec) <= 6 else self.codec)
        if self.page_count > 0:
            chips.append(f"{self.page_count} page{'s' if self.page_count != 1 else ''}")
        if self.line_count > 0:
            chips.append(f"{self.line_count} line{'s' if self.line_count != 1 else ''}")
        if self.dcc_summary:
            chips.append(self.dcc_summary)
        size_txt = format_size_short(self.size_bytes)
        if size_txt:
            chips.append(size_txt)
        if self.is_custom_thumb:
            chips.append("Custom thumb")
        return chips


class PreviewDiskCache:
    """Persistent SHA-256 keyed thumbnail & metadata cache under <hub_dir>/cache/thumbnails/."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def cache_key(
        path: Path,
        size_bytes: int,
        mtime_ns: int,
        bucket: str = "default",
        custom_stamp: str = "",
    ) -> str:
        raw = f"{os.path.normcase(str(path))}|{size_bytes}|{mtime_ns}|{EXTRACTOR_VERSION}|{bucket}|{custom_stamp}"
        return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()

    def meta_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def image_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.png"

    def get_meta(self, key: str) -> Optional[PreviewMetadata]:
        mp = self.meta_path(key)
        if not mp.is_file():
            return None
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return PreviewMetadata.from_dict(data)
        except Exception:
            return None
        return None

    def put_meta(self, key: str, meta: PreviewMetadata) -> None:
        mp = self.meta_path(key)
        tmp = mp.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(meta.to_dict(), separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, mp)
        except OSError:
            tmp.unlink(missing_ok=True)

    def get_image_path(self, key: str) -> Optional[Path]:
        ip = self.image_path(key)
        if ip.is_file() and ip.stat().st_size > 0:
            return ip
        return None

    def reserve_image_path(self, key: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        return self.image_path(key)

    def prune_if_needed(self, max_bytes: int) -> int:
        """Evicts oldest cache files when total cache size exceeds max_bytes. Returns removed file count."""
        if max_bytes <= 0 or not self.cache_dir.is_dir():
            return 0
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file() or p.suffix == ".tmp":
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            total += st.st_size
            entries.append((st.st_mtime, st.st_size, p))
        if total <= max_bytes:
            return 0
        entries.sort(key=lambda row: row[0])
        removed = 0
        target = int(max_bytes * 0.8)
        for _mtime, fsize, p in entries:
            if total <= target:
                break
            try:
                p.unlink(missing_ok=True)
                total -= fsize
                removed += 1
            except OSError:
                continue
        return removed


# --------------------------------------------------------------------------------------------------------------
# Vault-synced custom thumbnail helpers (stored under <project>/.obol/tasks/<slug>/thumbs/)
# --------------------------------------------------------------------------------------------------------------


def get_component_thumbs_dir(project_root: Path, component_path: str) -> Path:
    """Returns the component's vault-synced thumbnail directory inside .obol/."""
    return get_component_meta_dir(project_root, component_path) / "thumbs"


def resolve_custom_thumbnail(project_root: Path, component_path: str, thumb_rel: str) -> Optional[Path]:
    """Safely resolves a custom thumbnail relative path inside the component's .obol metadata dir."""
    rel = (thumb_rel or "").replace("\\", "/").strip("/")
    if not rel:
        return None
    meta_dir = get_component_meta_dir(project_root, component_path).resolve()
    candidate = (meta_dir / rel).resolve()
    try:
        candidate.relative_to(meta_dir)
    except ValueError:
        return None
    if candidate.is_file():
        return candidate
    return None


def delete_custom_thumbnail_file(project_root: Path, component_path: str, thumb_rel: str) -> None:
    """Deletes a custom thumbnail file inside .obol/ if it exists."""
    target = resolve_custom_thumbnail(project_root, component_path, thumb_rel)
    if target is not None:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


# --------------------------------------------------------------------------------------------------------------
# Media / DCC / Text Extractors
# --------------------------------------------------------------------------------------------------------------


def _compute_pcm_peaks(raw: bytes, sample_width: int, channels: int, num_bars: int) -> list[float]:
    """Computes normalized peak bars [0.0..1.0] from interleaved signed PCM bytes."""
    if not raw or sample_width not in (1, 2, 3, 4) or channels <= 0 or num_bars <= 0:
        return []
    frame_size = sample_width * channels
    total_frames = len(raw) // frame_size
    if total_frames <= 0:
        return []

    max_val = float(128 if sample_width == 1 else (1 << (8 * sample_width - 1)))
    step_frames = max(1, total_frames // num_bars)
    stride = max(1, step_frames // 32)  # subsample very long files for speed
    peaks: list[float] = []

    for bar_idx in range(num_bars):
        start_f = (bar_idx * total_frames) // num_bars
        end_f = ((bar_idx + 1) * total_frames) // num_bars
        if end_f <= start_f:
            end_f = min(total_frames, start_f + 1)
        sq_sum = 0.0
        count = 0
        peak_val = 0.0
        for f_idx in range(start_f, end_f, stride):
            offset = f_idx * frame_size
            if offset + sample_width > len(raw):
                break
            if sample_width == 1:
                sample = (raw[offset] - 128) / max_val
            elif sample_width == 2:
                sample = struct.unpack_from("<h", raw, offset)[0] / max_val
            elif sample_width == 3:
                b0, b1, b2 = raw[offset], raw[offset + 1], raw[offset + 2]
                val = b0 | (b1 << 8) | (b2 << 16)
                if val & 0x800000:
                    val -= 0x1000000
                sample = val / max_val
            else:
                sample = struct.unpack_from("<i", raw, offset)[0] / max_val
            aval = abs(sample)
            if aval > peak_val:
                peak_val = aval
            sq_sum += sample * sample
            count += 1
        rms = math.sqrt(sq_sum / count) if count > 0 else 0.0
        blended = min(1.0, max(0.0, 0.55 * peak_val + 0.45 * rms * 1.4))
        peaks.append(blended)

    mx = max(peaks, default=0.0)
    if mx > 0.05 and mx < 0.85:
        scale = 0.9 / mx
        peaks = [min(1.0, p * scale) for p in peaks]
    return peaks


def extract_wav_peaks_and_meta(path: Path, num_bars: int = 96) -> tuple[dict[str, Any], list[float]]:
    """Extracts WAV metadata and normalized waveform peaks using Python's stdlib wave module."""
    meta: dict[str, Any] = {}
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            n_frames = wf.getnframes()
            duration = (n_frames / float(sample_rate)) if sample_rate > 0 else 0.0
            meta = {
                "channels": channels,
                "bit_depth": sample_width * 8,
                "sample_rate": sample_rate,
                "duration_sec": duration,
                "codec": "pcm",
            }
            if n_frames <= 0 or sample_width not in (1, 2, 3, 4):
                return meta, []
            # Cap read to ~24 MB by reading chunks across the file if massive
            frame_size = sample_width * channels
            max_frames_to_read = 6_000_000
            if n_frames <= max_frames_to_read:
                raw = wf.readframes(n_frames)
                peaks = _compute_pcm_peaks(raw, sample_width, channels, num_bars)
            else:
                peaks = []
                chunk_frames = max(1, min(16384, n_frames // num_bars))
                for bar_idx in range(num_bars):
                    pos = (bar_idx * n_frames) // num_bars
                    wf.setpos(min(n_frames - 1, pos))
                    raw = wf.readframes(chunk_frames)
                    if not raw or len(raw) < frame_size:
                        peaks.append(0.0)
                    else:
                        sub = _compute_pcm_peaks(raw, sample_width, channels, 1)
                        peaks.append(sub[0] if sub else 0.0)
            return meta, peaks
    except Exception:
        return meta, []


def _parse_rate(rate_str: str) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return float(num) / d if d != 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


def probe_with_ffprobe(path: Path, timeout_sec: float = 5.0) -> dict[str, Any]:
    """Runs ffprobe if available on PATH and returns parsed stream/format attributes."""
    exe = shutil.which("ffprobe")
    if not exe:
        return {}
    cmd = [
        exe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=_SUBPROCESS_FLAGS,
        )
        if proc.returncode != 0 or not proc.stdout:
            return {}
        data = json.loads(proc.stdout)
    except Exception:
        return {}

    out: dict[str, Any] = {}
    fmt = data.get("format") or {}
    try:
        if fmt.get("duration"):
            out["duration_sec"] = float(fmt["duration"])
    except (TypeError, ValueError):
        pass

    streams = data.get("streams") or []
    for st in streams:
        ctype = st.get("codec_type")
        if ctype == "video" and "width" not in out:
            out["width"] = int(st.get("width") or 0)
            out["height"] = int(st.get("height") or 0)
            out["fps"] = _parse_rate(str(st.get("avg_frame_rate") or st.get("r_frame_rate") or ""))
            out["codec"] = str(st.get("codec_name") or "")
            if not out.get("duration_sec") and st.get("duration"):
                try:
                    out["duration_sec"] = float(st["duration"])
                except (TypeError, ValueError):
                    pass
        elif ctype == "audio" and "sample_rate" not in out:
            try:
                out["sample_rate"] = int(st.get("sample_rate") or 0)
            except (TypeError, ValueError):
                pass
            try:
                out["channels"] = int(st.get("channels") or 0)
            except (TypeError, ValueError):
                pass
            if not out.get("codec"):
                out["codec"] = str(st.get("codec_name") or "")
            if not out.get("duration_sec") and st.get("duration"):
                try:
                    out["duration_sec"] = float(st["duration"])
                except (TypeError, ValueError):
                    pass
    return out


def extract_ffmpeg_audio_peaks(path: Path, num_bars: int = 96, timeout_sec: float = 8.0) -> list[float]:
    """Decodes compressed audio to 8 kHz mono s16le via ffmpeg and computes waveform bars."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return []
    cmd = [
        exe,
        "-v",
        "error",
        "-i",
        str(path),
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "-t",
        "600",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_sec,
            creationflags=_SUBPROCESS_FLAGS,
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        return _compute_pcm_peaks(proc.stdout, 2, 1, num_bars)
    except Exception:
        return []


def extract_video_poster_ffmpeg(
    path: Path,
    out_png: Path,
    *,
    duration_sec: float = 0.0,
    max_width: int = 480,
    timeout_sec: float = 8.0,
) -> bool:
    """Extracts a single scaled PNG poster frame using ffmpeg."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    seek = min(1.0, duration_sec * 0.1) if duration_sec > 0.5 else 0.0
    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_png.with_suffix(".tmp.png")
    for ss in ([seek, 0.0] if seek > 0 else [0.0]):
        cmd = [
            exe,
            "-y",
            "-v",
            "error",
            "-ss",
            f"{ss:.2f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            f"scale='min({int(max_width)},iw)':-2",
            str(tmp_out),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout_sec,
                creationflags=_SUBPROCESS_FLAGS,
            )
            if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                os.replace(tmp_out, out_png)
                return True
        except Exception:
            pass
    tmp_out.unlink(missing_ok=True)
    return False


def extract_kra_preview(path: Path, out_png: Path) -> bool:
    """Extracts embedded mergedimage.png or preview.png from a Krita (.kra) ZIP archive."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            for candidate in ("mergedimage.png", "preview.png"):
                if candidate in names:
                    data = zf.read(candidate)
                    if data:
                        out_png.parent.mkdir(parents=True, exist_ok=True)
                        tmp = out_png.with_suffix(".tmp.png")
                        tmp.write_bytes(data)
                        os.replace(tmp, out_png)
                        return True
    except Exception:
        return False
    return False


def parse_rpp_summary(path: Path) -> str:
    """Parses a REAPER .rpp project file for track count, BPM, and time signature."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            head = f.read(512_000)
    except OSError:
        return ""
    track_count = len(_TRACK_RE.findall(head))
    parts: list[str] = []
    if track_count > 0:
        parts.append(f"{track_count} track{'s' if track_count != 1 else ''}")
    m = _TEMPO_RE.search(head)
    if m:
        bpm_txt = m.group(1).rstrip("0").rstrip(".")
        parts.append(f"{bpm_txt} BPM")
        if m.group(2) and m.group(3):
            parts.append(f"{m.group(2)}/{m.group(3)}")
    return " · ".join(parts)


def parse_drp_summary(path: Path) -> str:
    """Inspects a DaVinci Resolve .drp archive for project/timeline count."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
    except Exception:
        return "Resolve Project Archive"
    timelines = [n for n in names if "SeqContainer" in n and n.endswith(".xml")]
    if timelines:
        return f"{len(timelines)} timeline{'s' if len(timelines) != 1 else ''}"
    return "Resolve Project Archive"


def extract_text_snippet(path: Path, max_bytes: int = 16384, max_lines: int = 12) -> tuple[str, int]:
    """Reads up to max_bytes of a text file and returns (preview_snippet, total_sampled_lines)."""
    try:
        raw = path.read_bytes()[:max_bytes]
    except OSError:
        return "", 0
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    lines = text.splitlines()
    snippet = "\n".join(lines[:max_lines])
    return snippet, len(lines)


def probe_file_core(
    path: Path,
    cache: Optional[PreviewDiskCache] = None,
    *,
    bucket: str = "card",
    is_remote_only: bool = False,
    custom_thumb_path: Optional[Path] = None,
) -> tuple[PreviewMetadata, Optional[Path]]:
    """Probes file metadata and extracts any disk-cached preview PNG.

    Returns `(PreviewMetadata, image_file_to_load_or_None)`.
    Note: Direct image formats (`.png`, `.jpg`, etc.) return `(meta, path)` directly
    so Qt can decode them with `QImageReader.setScaledSize`; PDFs are rasterized in the GUI layer.
    """
    ext = path.suffix.lower()
    kind = classify_preview_kind(path)

    if is_remote_only:
        return (
            PreviewMetadata(
                kind=PreviewKind.MISSING if kind == PreviewKind.UNKNOWN else kind,
                file_name=path.name,
                ext=ext,
                is_remote_only=True,
                is_custom_thumb=bool(custom_thumb_path and custom_thumb_path.is_file()),
            ),
            custom_thumb_path if (custom_thumb_path and custom_thumb_path.is_file()) else None,
        )

    if not path.is_file():
        if custom_thumb_path and custom_thumb_path.is_file():
            return (
                PreviewMetadata(
                    kind=kind,
                    file_name=path.name,
                    ext=ext,
                    is_custom_thumb=True,
                ),
                custom_thumb_path,
            )
        return PreviewMetadata(kind=PreviewKind.MISSING, file_name=path.name, ext=ext), None

    try:
        st = path.stat()
        size_bytes = st.st_size
        mtime_ns = st.st_mtime_ns
    except OSError:
        return PreviewMetadata(kind=PreviewKind.MISSING, file_name=path.name, ext=ext), None

    custom_stamp = ""
    has_custom = bool(custom_thumb_path and custom_thumb_path.is_file())
    if has_custom and custom_thumb_path is not None:
        try:
            cst = custom_thumb_path.stat()
            custom_stamp = f"{custom_thumb_path.name}:{cst.st_size}:{cst.st_mtime_ns}"
        except OSError:
            has_custom = False

    key = ""
    if cache is not None:
        key = cache.cache_key(path, size_bytes, mtime_ns, bucket=bucket, custom_stamp=custom_stamp)
        cached_meta = cache.get_meta(key)
        if cached_meta is not None:
            if has_custom and custom_thumb_path is not None:
                return cached_meta, custom_thumb_path
            if cached_meta.kind == PreviewKind.IMAGE:
                return cached_meta, path
            cached_img = cache.get_image_path(key)
            return cached_meta, cached_img

    meta = PreviewMetadata(
        kind=kind,
        file_name=path.name,
        ext=ext,
        size_bytes=size_bytes,
        is_custom_thumb=has_custom,
    )
    img_out: Optional[Path] = custom_thumb_path if has_custom else None

    if kind == PreviewKind.IMAGE:
        if img_out is None:
            img_out = path
    elif kind == PreviewKind.VIDEO:
        probed = probe_with_ffprobe(path)
        meta.width = int(probed.get("width") or 0)
        meta.height = int(probed.get("height") or 0)
        meta.fps = float(probed.get("fps") or 0.0)
        meta.duration_sec = float(probed.get("duration_sec") or 0.0)
        meta.codec = str(probed.get("codec") or "")
        if img_out is None and cache is not None:
            target_png = cache.reserve_image_path(key)
            if extract_video_poster_ffmpeg(path, target_png, duration_sec=meta.duration_sec):
                img_out = target_png
    elif kind == PreviewKind.AUDIO:
        if ext in (".wav", ".bwf"):
            wmeta, peaks = extract_wav_peaks_and_meta(path)
            meta.channels = int(wmeta.get("channels") or 0)
            meta.bit_depth = int(wmeta.get("bit_depth") or 0)
            meta.sample_rate = int(wmeta.get("sample_rate") or 0)
            meta.duration_sec = float(wmeta.get("duration_sec") or 0.0)
            meta.codec = str(wmeta.get("codec") or "")
            meta.waveform_peaks = peaks
        else:
            probed = probe_with_ffprobe(path)
            meta.channels = int(probed.get("channels") or 0)
            meta.sample_rate = int(probed.get("sample_rate") or 0)
            meta.duration_sec = float(probed.get("duration_sec") or 0.0)
            meta.codec = str(probed.get("codec") or ext.lstrip("."))
            meta.waveform_peaks = extract_ffmpeg_audio_peaks(path)
    elif kind == PreviewKind.TEXT:
        snippet, line_count = extract_text_snippet(path)
        meta.text_snippet = snippet
        meta.line_count = line_count
    elif kind == PreviewKind.DCC:
        if ext == ".kra":
            if img_out is None and cache is not None:
                target_png = cache.reserve_image_path(key)
                if extract_kra_preview(path, target_png):
                    img_out = target_png
            meta.dcc_summary = "Krita Document"
        elif ext == ".rpp":
            meta.dcc_summary = parse_rpp_summary(path) or "REAPER Project"
        elif ext == ".drp":
            meta.dcc_summary = parse_drp_summary(path)
        elif ext == ".blend":
            meta.dcc_summary = "Blender 3D Scene"
        elif ext == ".fcproj":
            meta.dcc_summary = "FilmCraft Project"
        elif ext in (".mid", ".midi"):
            meta.dcc_summary = "MIDI Sequence"
        elif ext == ".als":
            meta.dcc_summary = "Ableton Live Set"
        elif ext == ".psd":
            meta.dcc_summary = "Photoshop Document"

    if cache is not None and key:
        cache.put_meta(key, meta)

    return meta, img_out
