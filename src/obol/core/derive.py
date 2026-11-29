"""Media conversion and derived representation engine for Obol (Qt-free, ffmpeg-backed)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from obol.core.index import ProjectIndex
from obol.core.models import (
    ComponentSnapshot,
    PublishItem,
    VersionBundle,
    clean_for_toml,
)
from obol.core.preview import AUDIO_EXTS, VIDEO_EXTS
from obol.core.storage import (
    append_event,
    compute_file_sha256,
    load_component_snapshot,
    normalize_rel_path,
    save_component_snapshot,
)
from obol.core.workspace import ObolWorkspace

_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass(frozen=True)
class DeriveOption:
    """User-configurable parameter for a DeriveOperation."""

    key: str
    label: str
    kind: str  # "choice" | "text"
    default: str
    choices: tuple[tuple[str, str], ...] = ()  # (value, display_label)
    placeholder: str = ""


@dataclass(frozen=True)
class DeriveOperation:
    """Built-in conversion / derivation operation."""

    id: str
    label: str
    category: str
    description: str
    input_extensions: frozenset[str]
    output_extension: str
    default_label_suffix: str = ""
    options: tuple[DeriveOption, ...] = ()
    build_args: Callable[[Path, Path, dict[str, str]], list[str]] = field(
        default=lambda src, dst, _opts: []
    )

    def supports_extension(self, ext: str) -> bool:
        return ext.lower() in self.input_extensions

    def default_options(self) -> dict[str, str]:
        return {opt.key: opt.default for opt in self.options}


@dataclass
class DeriveSource:
    """Resolved managed file in repo/ or published/ to derive from."""

    project_root: Path
    component_path: str
    kind: str  # "repo" | "published"
    rel_path: str
    abs_path: Path
    asset_path: str = ""
    deliverable_path: str = ""
    version: int = 0
    source_working_version: Optional[int] = None
    repo_author: str = ""
    repo_source: str = ""
    repo_url: str = ""
    repo_license: str = ""
    repo_tags: list[str] = field(default_factory=list)

    def source_ref(self) -> str:
        return f"{self.component_path}:{self.rel_path}"


@dataclass
class DeriveDestination:
    """Target registration destination for a derived output."""

    mode: str  # "same_release" | "published" | "repo"
    component_path: str
    deliverable_name: str = ""
    target_version: Optional[int] = None
    output_label: str = ""
    asset_path: str = ""
    comment: str = ""
    tags: list[str] = field(default_factory=list)


@dataclass
class DeriveResult:
    """Outcome of a completed derive operation."""

    operation: DeriveOperation
    source: DeriveSource
    destination: DeriveDestination
    output_rel_path: str
    output_abs_path: Path
    bundle: VersionBundle
    asset_path: str = ""
    deliverable_path: str = ""
    command: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------------------------------------------
# Built-in FFmpeg Argument Builders
# --------------------------------------------------------------------------------------------------------------

_FFMPEG_BASE = ["-y", "-hide_banner", "-loglevel", "error", "-nostdin"]


def _args_extract_audio_wav(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    codec = opts.get("bit_depth") or "pcm_s24le"
    sr = (opts.get("sample_rate") or "").strip()
    args = [*_FFMPEG_BASE, "-i", str(src), "-vn", "-c:a", codec]
    if sr:
        args.extend(["-ar", sr])
    args.append(str(dst))
    return args


def _args_extract_audio_mp3(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    br = opts.get("bitrate") or "320k"
    sr = (opts.get("sample_rate") or "").strip()
    args = [*_FFMPEG_BASE, "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", br]
    if sr:
        args.extend(["-ar", sr])
    args.append(str(dst))
    return args


def _args_extract_audio_m4a(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    br = opts.get("bitrate") or "256k"
    return [
        *_FFMPEG_BASE,
        "-i",
        str(src),
        "-vn",
        "-c:a",
        "aac",
        "-b:a",
        br,
        "-movflags",
        "+faststart",
        str(dst),
    ]


def _args_video_proxy_mp4(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    height = (opts.get("height") or "").strip()
    crf = opts.get("crf") or "23"
    args = [
        *_FFMPEG_BASE,
        "-i",
        str(src),
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        crf,
        "-pix_fmt",
        "yuv420p",
    ]
    if height:
        args.extend(["-vf", f"scale=-2:'min({int(height)},ih)'"])
    args.extend(["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)])
    return args


def _args_strip_audio_mp4(src: Path, dst: Path, _opts: dict[str, str]) -> list[str]:
    if src.suffix.lower() in {".mp4", ".mov", ".m4v"}:
        return [*_FFMPEG_BASE, "-i", str(src), "-c:v", "copy", "-an", "-movflags", "+faststart", str(dst)]
    return [
        *_FFMPEG_BASE,
        "-i",
        str(src),
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-an",
        "-movflags",
        "+faststart",
        str(dst),
    ]


def _args_extract_frame_png(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    ts = (opts.get("timestamp") or "00:00:01").strip() or "00:00:01"
    return [*_FFMPEG_BASE, "-ss", ts, "-i", str(src), "-frames:v", "1", str(dst)]


def _args_audio_to_wav(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    codec = opts.get("bit_depth") or "pcm_s24le"
    sr = (opts.get("sample_rate") or "").strip()
    ch = (opts.get("channels") or "").strip()
    args = [*_FFMPEG_BASE, "-i", str(src), "-vn", "-c:a", codec]
    if sr:
        args.extend(["-ar", sr])
    if ch:
        args.extend(["-ac", ch])
    args.append(str(dst))
    return args


def _args_audio_to_mp3(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    br = opts.get("bitrate") or "320k"
    sr = (opts.get("sample_rate") or "").strip()
    args = [*_FFMPEG_BASE, "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", br]
    if sr:
        args.extend(["-ar", sr])
    args.append(str(dst))
    return args


def _args_audio_to_flac(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    sr = (opts.get("sample_rate") or "").strip()
    args = [*_FFMPEG_BASE, "-i", str(src), "-vn", "-c:a", "flac"]
    if sr:
        args.extend(["-ar", sr])
    args.append(str(dst))
    return args


def _args_audio_normalize_wav(src: Path, dst: Path, opts: dict[str, str]) -> list[str]:
    lufs = opts.get("target_lufs") or "-14"
    sr = (opts.get("sample_rate") or "").strip()
    args = [
        *_FFMPEG_BASE,
        "-i",
        str(src),
        "-vn",
        "-af",
        f"loudnorm=I={lufs}:TP=-1.5:LRA=11",
        "-c:a",
        "pcm_s24le",
    ]
    if sr:
        args.extend(["-ar", sr])
    args.append(str(dst))
    return args


BUILTIN_OPERATIONS: tuple[DeriveOperation, ...] = (
    DeriveOperation(
        id="extract_audio_wav",
        label="Extract Audio (WAV)",
        category="Video → Audio",
        description="Extract uncompressed PCM WAV audio track from a video file.",
        input_extensions=VIDEO_EXTS,
        output_extension=".wav",
        options=(
            DeriveOption(
                key="sample_rate",
                label="Sample Rate",
                kind="choice",
                default="48000",
                choices=(("48000", "48 kHz"), ("44100", "44.1 kHz"), ("96000", "96 kHz"), ("", "Source")),
            ),
            DeriveOption(
                key="bit_depth",
                label="Bit Depth",
                kind="choice",
                default="pcm_s24le",
                choices=(
                    ("pcm_s24le", "24-bit PCM"),
                    ("pcm_s16le", "16-bit PCM"),
                    ("pcm_f32le", "32-bit Float"),
                ),
            ),
        ),
        build_args=_args_extract_audio_wav,
    ),
    DeriveOperation(
        id="extract_audio_mp3",
        label="Extract Audio (MP3)",
        category="Video → Audio",
        description="Extract compressed MP3 audio track from a video file.",
        input_extensions=VIDEO_EXTS,
        output_extension=".mp3",
        options=(
            DeriveOption(
                key="bitrate",
                label="Bitrate",
                kind="choice",
                default="320k",
                choices=(("320k", "320 kbps"), ("192k", "192 kbps"), ("128k", "128 kbps")),
            ),
            DeriveOption(
                key="sample_rate",
                label="Sample Rate",
                kind="choice",
                default="",
                choices=(("", "Source"), ("48000", "48 kHz"), ("44100", "44.1 kHz")),
            ),
        ),
        build_args=_args_extract_audio_mp3,
    ),
    DeriveOperation(
        id="extract_audio_m4a",
        label="Extract Audio (M4A / AAC)",
        category="Video → Audio",
        description="Extract AAC audio in an M4A container from a video file.",
        input_extensions=VIDEO_EXTS,
        output_extension=".m4a",
        options=(
            DeriveOption(
                key="bitrate",
                label="Bitrate",
                kind="choice",
                default="256k",
                choices=(("256k", "256 kbps"), ("192k", "192 kbps"), ("128k", "128 kbps")),
            ),
        ),
        build_args=_args_extract_audio_m4a,
    ),
    DeriveOperation(
        id="video_proxy_mp4",
        label="Create Proxy Video (MP4)",
        category="Video",
        description="Transcode a lighter H.264 MP4 proxy for review or editing.",
        input_extensions=VIDEO_EXTS,
        output_extension=".mp4",
        default_label_suffix="proxy",
        options=(
            DeriveOption(
                key="height",
                label="Max Height",
                kind="choice",
                default="720",
                choices=(("720", "720p"), ("1080", "1080p"), ("540", "540p"), ("", "Source")),
            ),
            DeriveOption(
                key="crf",
                label="Quality (CRF)",
                kind="choice",
                default="23",
                choices=(("23", "23 (Balanced)"), ("18", "18 (High Quality)"), ("28", "28 (Compact)")),
            ),
        ),
        build_args=_args_video_proxy_mp4,
    ),
    DeriveOperation(
        id="strip_audio_mp4",
        label="Strip Audio (Silent MP4)",
        category="Video",
        description="Remove audio streams to produce a silent MP4 video.",
        input_extensions=VIDEO_EXTS,
        output_extension=".mp4",
        default_label_suffix="silent",
        options=(),
        build_args=_args_strip_audio_mp4,
    ),
    DeriveOperation(
        id="extract_frame_png",
        label="Extract Still Frame (PNG)",
        category="Video → Image",
        description="Capture a single PNG still frame from a video at a given timestamp.",
        input_extensions=VIDEO_EXTS,
        output_extension=".png",
        default_label_suffix="still",
        options=(
            DeriveOption(
                key="timestamp",
                label="Timestamp",
                kind="text",
                default="00:00:01",
                placeholder="HH:MM:SS or seconds",
            ),
        ),
        build_args=_args_extract_frame_png,
    ),
    DeriveOperation(
        id="audio_to_wav",
        label="Convert / Resample Audio (WAV)",
        category="Audio",
        description="Convert or resample an audio file to uncompressed PCM WAV.",
        input_extensions=AUDIO_EXTS,
        output_extension=".wav",
        default_label_suffix="wav",
        options=(
            DeriveOption(
                key="sample_rate",
                label="Sample Rate",
                kind="choice",
                default="48000",
                choices=(("48000", "48 kHz"), ("44100", "44.1 kHz"), ("96000", "96 kHz"), ("", "Source")),
            ),
            DeriveOption(
                key="bit_depth",
                label="Bit Depth",
                kind="choice",
                default="pcm_s24le",
                choices=(
                    ("pcm_s24le", "24-bit PCM"),
                    ("pcm_s16le", "16-bit PCM"),
                    ("pcm_f32le", "32-bit Float"),
                ),
            ),
            DeriveOption(
                key="channels",
                label="Channels",
                kind="choice",
                default="",
                choices=(("", "Keep"), ("2", "Stereo"), ("1", "Mono")),
            ),
        ),
        build_args=_args_audio_to_wav,
    ),
    DeriveOperation(
        id="audio_to_mp3",
        label="Convert Audio to MP3",
        category="Audio",
        description="Encode an audio file as MP3 for lightweight sharing.",
        input_extensions=AUDIO_EXTS,
        output_extension=".mp3",
        default_label_suffix="mp3",
        options=(
            DeriveOption(
                key="bitrate",
                label="Bitrate",
                kind="choice",
                default="320k",
                choices=(("320k", "320 kbps"), ("192k", "192 kbps"), ("128k", "128 kbps")),
            ),
            DeriveOption(
                key="sample_rate",
                label="Sample Rate",
                kind="choice",
                default="",
                choices=(("", "Source"), ("48000", "48 kHz"), ("44100", "44.1 kHz")),
            ),
        ),
        build_args=_args_audio_to_mp3,
    ),
    DeriveOperation(
        id="audio_to_flac",
        label="Convert Audio to FLAC",
        category="Audio",
        description="Losslessly compress an audio file to FLAC.",
        input_extensions=AUDIO_EXTS,
        output_extension=".flac",
        default_label_suffix="flac",
        options=(
            DeriveOption(
                key="sample_rate",
                label="Sample Rate",
                kind="choice",
                default="",
                choices=(("", "Source"), ("48000", "48 kHz"), ("44100", "44.1 kHz")),
            ),
        ),
        build_args=_args_audio_to_flac,
    ),
    DeriveOperation(
        id="audio_normalize_wav",
        label="Normalize Loudness (WAV)",
        category="Audio",
        description="EBU R128 loudness normalization to 24-bit PCM WAV (from audio or video).",
        input_extensions=AUDIO_EXTS | VIDEO_EXTS,
        output_extension=".wav",
        default_label_suffix="norm",
        options=(
            DeriveOption(
                key="target_lufs",
                label="Target Loudness",
                kind="choice",
                default="-14",
                choices=(("-14", "-14 LUFS (Streaming)"), ("-16", "-16 LUFS (Podcast / Web)"), ("-23", "-23 LUFS (Broadcast)")),
            ),
            DeriveOption(
                key="sample_rate",
                label="Sample Rate",
                kind="choice",
                default="48000",
                choices=(("48000", "48 kHz"), ("44100", "44.1 kHz"), ("", "Source")),
            ),
        ),
        build_args=_args_audio_normalize_wav,
    ),
)

_OPERATIONS_BY_ID: dict[str, DeriveOperation] = {op.id: op for op in BUILTIN_OPERATIONS}


# --------------------------------------------------------------------------------------------------------------
# Lookup, Source Resolution & Smart Destination Suggestions
# --------------------------------------------------------------------------------------------------------------


def find_ffmpeg(override: str = "") -> Optional[str]:
    """Finds the ffmpeg executable on PATH or via explicit override."""
    if override:
        cand = Path(override).expanduser()
        if cand.is_file():
            return str(cand)
        resolved = shutil.which(override)
        return resolved
    return shutil.which("ffmpeg")


def list_operations(ext: Optional[str] = None) -> list[DeriveOperation]:
    """Lists built-in operations, optionally filtered to those supporting `ext`."""
    if not ext:
        return list(BUILTIN_OPERATIONS)
    norm_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    return [op for op in BUILTIN_OPERATIONS if op.supports_extension(norm_ext)]


def get_operation(op_id: str) -> DeriveOperation:
    """Returns a built-in DeriveOperation by id, raising KeyError if unknown."""
    key = (op_id or "").strip()
    if key not in _OPERATIONS_BY_ID:
        raise KeyError(f"Unknown derive operation '{op_id}'.")
    return _OPERATIONS_BY_ID[key]


def resolve_source_from_snapshot(
    project_root: Path,
    component_path: str,
    snapshot: ComponentSnapshot,
    *,
    kind: str,
    asset_path: str = "",
    deliverable_path: str = "",
    version: Optional[int] = None,
    rel_path: str = "",
) -> DeriveSource:
    """Resolves a DeriveSource from a ComponentSnapshot's repo/ or published/ records."""
    norm_comp = normalize_rel_path(component_path)
    comp_dir = project_root / norm_comp

    if kind == "repo":
        norm_asset = normalize_rel_path(asset_path)
        asset = snapshot.repo_assets.get(norm_asset)
        if asset is None:
            raise KeyError(f"Repo asset '{norm_asset}' not found in '{norm_comp}'.")
        if not asset.versions:
            raise ValueError(f"Repo asset '{norm_asset}' has no versions.")
        ver_num = version if version is not None else max(v.version for v in asset.versions)
        bundle = next((v for v in asset.versions if v.version == ver_num), None)
        if bundle is None:
            raise KeyError(f"Repo asset '{norm_asset}' version v{ver_num:03d} not found.")
        chosen_rel = rel_path or bundle.primary_file or (bundle.files[0].rel_path if bundle.files else "")
        if not chosen_rel:
            raise ValueError(f"Repo asset '{norm_asset}' v{ver_num:03d} has no files.")
        return DeriveSource(
            project_root=project_root,
            component_path=norm_comp,
            kind="repo",
            rel_path=chosen_rel,
            abs_path=comp_dir / chosen_rel,
            asset_path=asset.asset_path,
            version=bundle.version,
            repo_author=asset.author,
            repo_source=asset.source,
            repo_url=asset.url,
            repo_license=asset.license,
            repo_tags=list(asset.tags),
        )

    if kind == "published":
        dpath = "__legacy__" if deliverable_path == "__legacy__" else ObolWorkspace.normalize_deliverable_name(deliverable_path or "main")
        if dpath == "__legacy__":
            versions = snapshot.published_versions
        else:
            deliv = snapshot.published_deliverables.get(dpath)
            if deliv is None:
                raise KeyError(f"Deliverable '{dpath}' not found in '{norm_comp}'.")
            versions = deliv.versions
        if not versions:
            raise ValueError(f"Deliverable '{dpath}' has no published releases.")
        ver_num = version if version is not None else max(v.version for v in versions)
        bundle = next((v for v in versions if v.version == ver_num), None)
        if bundle is None:
            raise KeyError(f"Published release '{dpath}' v{ver_num:03d} not found.")

        chosen_rel = ""
        if rel_path:
            # Allow either exact rel_path or filename match inside bundle.files
            for tf in bundle.files:
                if tf.rel_path == rel_path or Path(tf.rel_path).name == rel_path:
                    chosen_rel = tf.rel_path
                    break
            if not chosen_rel:
                raise KeyError(f"File '{rel_path}' not found in '{dpath}' v{ver_num:03d}.")
        else:
            chosen_rel = bundle.primary_file or (bundle.files[0].rel_path if bundle.files else "")
        if not chosen_rel:
            raise ValueError(f"Published release '{dpath}' v{ver_num:03d} has no files.")
        return DeriveSource(
            project_root=project_root,
            component_path=norm_comp,
            kind="published",
            rel_path=chosen_rel,
            abs_path=comp_dir / chosen_rel,
            deliverable_path=dpath,
            version=bundle.version,
            source_working_version=bundle.source_working_version or None,
        )

    raise ValueError(f"Unsupported derive source kind '{kind}' (expected 'repo' or 'published').")


def _clean_base_stem(source: DeriveSource) -> str:
    if source.kind == "repo" and source.asset_path:
        raw = source.asset_path.split("/")[-1]
    elif source.kind == "published" and source.deliverable_path and source.deliverable_path != "__legacy__":
        raw = source.deliverable_path.split("/")[-1]
    else:
        raw = source.abs_path.stem
    raw = re.sub(r"_v\d+$", "", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_").lower()
    return cleaned or "derived"


def suggest_repo_asset_path(
    workspace: ObolWorkspace,
    target_snapshot: ComponentSnapshot,
    source: DeriveSource,
    op: DeriveOperation,
) -> str:
    """Suggests an auto-routed repo/ asset path, suffixing if same-extension collision would occur."""
    stem = _clean_base_stem(source)
    routed, _, _ = workspace._auto_route_repo_asset_path(
        target_snapshot,
        Path(f"{stem}{op.output_extension}"),
    )
    same_comp = normalize_rel_path(source.component_path) == normalize_rel_path(target_snapshot.component_path)
    same_ext = op.output_extension.lower() == source.abs_path.suffix.lower()
    if source.kind == "repo" and same_comp and same_ext and routed == source.asset_path:
        suffix = op.default_label_suffix or "derived"
        routed, _, _ = workspace._auto_route_repo_asset_path(
            target_snapshot,
            Path(f"{stem}_{suffix}{op.output_extension}"),
        )
    return routed


def suggest_destination(
    workspace: ObolWorkspace,
    source: DeriveSource,
    op: DeriveOperation,
) -> DeriveDestination:
    """Returns smart default destination for deriving `op` from `source`."""
    if source.kind == "published" and source.deliverable_path and source.deliverable_path != "__legacy__":
        same_ext = op.output_extension.lower() == source.abs_path.suffix.lower()
        label = (op.default_label_suffix or op.id) if same_ext else ""
        return DeriveDestination(
            mode="same_release",
            component_path=source.component_path,
            deliverable_name=source.deliverable_path,
            target_version=source.version,
            output_label=label,
        )

    snap = load_component_snapshot(source.project_root, source.component_path)
    return DeriveDestination(
        mode="repo",
        component_path=source.component_path,
        asset_path=suggest_repo_asset_path(workspace, snap, source, op),
    )


def _effective_publish_label(
    workspace: ObolWorkspace,
    target_snapshot: ComponentSnapshot,
    source: DeriveSource,
    op: DeriveOperation,
    dest: DeriveDestination,
) -> tuple[str, str, int, set[str], str]:
    """Resolves (deliv_path, ver_label, ver_num, existing_names, effective_output_label) for publish modes."""
    deliv_raw = source.deliverable_path if dest.mode == "same_release" else (dest.deliverable_name or "main")
    deliv_path = workspace.normalize_deliverable_name(deliv_raw)
    deliv = target_snapshot.published_deliverables.get(deliv_path)

    target_v = source.version if dest.mode == "same_release" else dest.target_version
    existing_bundle = (
        next((v for v in deliv.versions if v.version == target_v), None)
        if (deliv is not None and target_v is not None)
        else None
    )
    if existing_bundle is not None:
        ver_num = existing_bundle.version
        existing_names = {Path(tf.rel_path).name for tf in existing_bundle.files}
    else:
        ver_num = (max((v.version for v in deliv.versions), default=0) if deliv else 0) + 1
        existing_names = set()
    ver_label = f"v{ver_num:03d}"

    label = (dest.output_label or "").strip()
    if not label and existing_bundle is not None:
        # Check if an unlabeled output would collide with an existing file (especially source file)
        probe_name = f"{_clean_base_stem(source)}{op.output_extension}"
        deliv_leaf = deliv_path.split("/")[-1]
        candidate = workspace.resolve_publish_target_filename(
            deliverable_leaf=deliv_leaf,
            version_label=ver_label,
            source_path=Path(probe_name),
            ext_counts=Counter({op.output_extension.lower(): 1}),
            output_label="",
            keep_original_name=False,
            existing_filenames=None,
        )
        if candidate in existing_names or (dest.mode == "same_release" and candidate == source.abs_path.name):
            label = op.default_label_suffix or op.id
    return deliv_path, ver_label, ver_num, existing_names, label


def preview_destination_path(
    workspace: ObolWorkspace,
    project_root: Path,
    source: DeriveSource,
    op: DeriveOperation,
    dest: DeriveDestination,
) -> str:
    """Computes the exact project-relative output path that execute_derive will register."""
    norm_comp = normalize_rel_path(dest.component_path or source.component_path)
    snap = load_component_snapshot(project_root, norm_comp)

    if dest.mode == "repo":
        explicit = (dest.asset_path or "").strip()
        if explicit:
            resolved_asset_path, _, asset_name = workspace._auto_route_repo_asset_path(
                snap,
                Path(f"{_clean_base_stem(source)}{op.output_extension}"),
                explicit_asset_path=explicit,
            )
        else:
            resolved_asset_path = suggest_repo_asset_path(workspace, snap, source, op)
            asset_name = resolved_asset_path.split("/")[-1]
        existing = snap.repo_assets.get(resolved_asset_path)
        next_ver = (max((v.version for v in existing.versions), default=0) if existing else 0) + 1
        ver_label = f"v{next_ver:03d}"
        fname = f"{asset_name}_{ver_label}{op.output_extension}"
        return f"{norm_comp}/repo/{resolved_asset_path}/{ver_label}/{fname}"

    deliv_path, ver_label, _ver_num, existing_names, eff_label = _effective_publish_label(
        workspace, snap, source, op, dest
    )
    deliv_leaf = deliv_path.split("/")[-1]
    staged_probe = Path(f"{_clean_base_stem(source)}{op.output_extension}")
    fname = workspace.resolve_publish_target_filename(
        deliverable_leaf=deliv_leaf,
        version_label=ver_label,
        source_path=staged_probe,
        ext_counts=Counter({op.output_extension.lower(): 1}),
        output_label=eff_label,
        keep_original_name=False,
        existing_filenames=existing_names,
    )
    return f"{norm_comp}/published/{deliv_path}/{ver_label}/{fname}"


# --------------------------------------------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------------------------------------------


def _run_ffmpeg(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_SUBPROCESS_FLAGS,
    )


def execute_derive(
    workspace: ObolWorkspace,
    source: DeriveSource,
    op: DeriveOperation,
    dest: DeriveDestination,
    *,
    options: Optional[dict[str, str]] = None,
    ffmpeg_path: str = "",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> DeriveResult:
    """Runs `op` on `source` via ffmpeg in a temp staging dir and registers the result in Obol."""
    if not source.abs_path.is_file():
        raise FileNotFoundError(f"Source file not found on disk: {source.abs_path}")

    ffmpeg_exe = find_ffmpeg(ffmpeg_path)
    if not ffmpeg_exe:
        raise RuntimeError(
            "FFmpeg was not found on PATH. Install FFmpeg (e.g. `winget install Gyan.FFmpeg`) and restart Obol."
        )

    merged_opts = op.default_options()
    if options:
        for k, v in options.items():
            merged_opts[str(k)] = str(v)

    target_comp = normalize_rel_path(dest.component_path or source.component_path)
    target_snap = load_component_snapshot(source.project_root, target_comp)
    target_comp_dir = source.project_root / target_comp

    if progress_cb:
        progress_cb(f"Computing source checksum for {source.abs_path.name}…")
    src_sha256 = compute_file_sha256(source.abs_path)

    lineage_custom: dict[str, Any] = clean_for_toml(
        {
            "derived_from": source.source_ref(),
            "derived_op": op.id,
            "derived_op_label": op.label,
            "derived_from_sha256": src_sha256,
        }
    )

    stem = _clean_base_stem(source)
    with tempfile.TemporaryDirectory(prefix="obol_derive_") as tmp_dir:
        staged_out = Path(tmp_dir) / f"{stem}{op.output_extension}"
        cmd = [ffmpeg_exe, *op.build_args(source.abs_path, staged_out, merged_opts)]

        if progress_cb:
            progress_cb(f"Running {op.label} on {source.abs_path.name}…")

        proc = _run_ffmpeg(cmd)
        if (proc.returncode != 0 or not staged_out.is_file() or staged_out.stat().st_size == 0) and op.id == "extract_frame_png":
            ts = (merged_opts.get("timestamp") or "").strip()
            if ts and ts not in ("0", "0.0", "00:00:00", "00:00:00.000"):
                staged_out.unlink(missing_ok=True)
                fallback_opts = dict(merged_opts)
                fallback_opts["timestamp"] = "0"
                cmd = [ffmpeg_exe, *op.build_args(source.abs_path, staged_out, fallback_opts)]
                proc = _run_ffmpeg(cmd)

        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            if len(err_detail) > 600:
                err_detail = err_detail[-600:]
            raise RuntimeError(f"FFmpeg failed during '{op.label}': {err_detail}")
        if not staged_out.is_file() or staged_out.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg produced an empty or missing output for '{op.label}'.")

        if progress_cb:
            progress_cb("Registering derived file in Obol…")

        if dest.mode == "repo":
            target_asset_path = (dest.asset_path or "").strip() or suggest_repo_asset_path(
                workspace, target_snap, source, op
            )
            merged_tags = list(dict.fromkeys([*(source.repo_tags if source.kind == "repo" else []), *dest.tags]))
            author = source.repo_author if source.kind == "repo" else ""
            source_info = (
                source.repo_source if (source.kind == "repo" and source.repo_source) else f"Derived from {source.source_ref()}"
            )
            url = source.repo_url if source.kind == "repo" else ""
            license_info = source.repo_license if source.kind == "repo" else ""
            comment = (dest.comment or "").strip() or f"{op.label} from {source.rel_path}"

            asset, bundle = workspace.ingest_repo_asset(
                project_root=source.project_root,
                component_path=target_comp,
                source_file=staged_out,
                asset_path=target_asset_path,
                author=author,
                source_info=source_info,
                url=url,
                license_info=license_info,
                tags=merged_tags,
                comment=comment,
                custom=lineage_custom,
                copy_mode="copy",
            )
            output_rel = bundle.primary_file
            output_abs = target_comp_dir / output_rel
            event_payload = {
                "source_component": source.component_path,
                "source_rel": source.rel_path,
                "source_kind": source.kind,
                "op_id": op.id,
                "op_label": op.label,
                "target_mode": "repo",
                "output_rel": output_rel,
                "asset_path": asset.asset_path,
                "version": bundle.version,
            }
            out_asset_path = asset.asset_path
            out_deliv_path = ""
        elif dest.mode in ("same_release", "published"):
            deliv_path, ver_label, ver_num, existing_names, eff_label = _effective_publish_label(
                workspace, target_snap, source, op, dest
            )
            deliv_leaf = deliv_path.split("/")[-1]
            expected_name = workspace.resolve_publish_target_filename(
                deliverable_leaf=deliv_leaf,
                version_label=ver_label,
                source_path=staged_out,
                ext_counts=Counter({op.output_extension.lower(): 1}),
                output_label=eff_label,
                keep_original_name=False,
                existing_filenames=existing_names,
            )
            if dest.mode == "same_release" and expected_name == source.abs_path.name:
                eff_label = eff_label or op.default_label_suffix or op.id
                expected_name = workspace.resolve_publish_target_filename(
                    deliverable_leaf=deliv_leaf,
                    version_label=ver_label,
                    source_path=staged_out,
                    ext_counts=Counter({op.output_extension.lower(): 1}),
                    output_label=eff_label,
                    keep_original_name=False,
                    existing_filenames=existing_names,
                )

            target_ver = source.version if dest.mode == "same_release" else dest.target_version
            # For same_release, leave existing release comment untouched when user didn't supply one
            comment = (dest.comment or "").strip()
            if dest.mode != "same_release" and not comment:
                comment = f"{op.label} from {source.rel_path}"

            bundle = workspace.publish_version(
                project_root=source.project_root,
                component_path=target_comp,
                source_working_version=source.source_working_version,
                comment=comment,
                tags=list(dest.tags),
                deliverable_name=deliv_path,
                publish_items=[PublishItem(source_path=staged_out, output_label=eff_label)],
                target_version=target_ver,
                custom=lineage_custom,
            )
            matched = next(
                (tf.rel_path for tf in bundle.files if Path(tf.rel_path).name == expected_name),
                bundle.files[-1].rel_path if bundle.files else bundle.primary_file,
            )
            output_rel = matched
            output_abs = target_comp_dir / output_rel
            event_payload = {
                "source_component": source.component_path,
                "source_rel": source.rel_path,
                "source_kind": source.kind,
                "op_id": op.id,
                "op_label": op.label,
                "target_mode": dest.mode,
                "output_rel": output_rel,
                "deliverable_path": deliv_path,
                "version": bundle.version,
            }
            out_asset_path = ""
            out_deliv_path = deliv_path
        else:
            raise ValueError(f"Unknown derive destination mode '{dest.mode}'.")

    # Record FILE_DERIVED ledger event on the target component
    updated_snap = load_component_snapshot(source.project_root, target_comp)
    evt = append_event(source.project_root, target_comp, "FILE_DERIVED", event_payload)
    updated_snap.last_event_id = evt.id
    save_component_snapshot(source.project_root, updated_snap)
    ProjectIndex(source.project_root).index_component(updated_snap)

    return DeriveResult(
        operation=op,
        source=source,
        destination=dest,
        output_rel_path=output_rel,
        output_abs_path=output_abs,
        bundle=bundle,
        asset_path=out_asset_path,
        deliverable_path=out_deliv_path,
        command=cmd,
    )
