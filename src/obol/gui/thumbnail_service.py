"""Async Thumbnail & Preview Service with two-tier (memory LRU + disk) caching."""

from __future__ import annotations

import atexit
import os
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from obol.core.hub import ObolHub
from obol.core.preview import (
    PreviewDiskCache,
    PreviewKind,
    PreviewMetadata,
    get_component_thumbs_dir,
    probe_file_core,
)
from obol.gui.tokens import ACCENT, ACCENT_LIGHT, BG_INPUT, BORDER_DEFAULT, TEXT_FAINT

try:
    from PySide6.QtSvg import QSvgRenderer
except ImportError:  # pragma: no cover
    QSvgRenderer = None  # type: ignore[assignment]

try:
    from PySide6.QtPdf import QPdfDocument
except ImportError:  # pragma: no cover
    QPdfDocument = None  # type: ignore[assignment]


_LRU_MAX_ENTRIES = 512
_ACTIVE_THUMBNAIL_SERVICES: "weakref.WeakSet[ThumbnailService]" = weakref.WeakSet()
_HOOKED_QUIT_APP_IDS: set[int] = set()


def _shutdown_all_services() -> None:
    """Clears cached QPixmaps and waits for thread pools before Shiboken tears down QApplication."""
    for svc in list(_ACTIVE_THUMBNAIL_SERVICES):
        try:
            svc.shutdown()
        except Exception:
            pass


atexit.register(_shutdown_all_services)


def render_waveform_image(peaks: list[float], width: int, height: int) -> QImage:
    """Renders normalized waveform peaks into a dark studio QImage (safe on worker threads)."""
    w = max(16, int(width))
    h = max(12, int(height))
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(BG_INPUT))
    if not peaks:
        return img

    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    mid_y = h / 2.0

    # Subtle center line
    painter.setPen(QColor(BORDER_DEFAULT))
    painter.drawLine(0, int(mid_y), w, int(mid_y))

    n = len(peaks)
    slot_w = w / float(n)
    bar_w = max(1.0, slot_w * 0.68)
    max_half = max(2.0, (h - 6) / 2.0)

    painter.setPen(Qt.PenStyle.NoPen)
    for idx, amp in enumerate(peaks):
        clamped = max(0.04, min(1.0, float(amp)))
        half_h = max(1.5, clamped * max_half)
        x = idx * slot_w + (slot_w - bar_w) / 2.0
        y = mid_y - half_h
        bar_h = half_h * 2.0
        # Slight gradient feel by alternating primary/light accent near peaks
        color = QColor(ACCENT_LIGHT if clamped > 0.65 else ACCENT)
        painter.setBrush(color)
        radius = min(1.5, bar_w / 2.0)
        painter.drawRoundedRect(int(round(x)), int(round(y)), max(1, int(round(bar_w))), max(2, int(round(bar_h))), radius, radius)

    painter.end()
    return img


def decode_image_scaled(path: Path, target_size: tuple[int, int]) -> tuple[Optional[QImage], int, int]:
    """Decodes an image or SVG file scaled cleanly to fit target_size (safe on worker threads).

    Returns `(QImage_or_None, natural_width, natural_height)`.
    """
    tw = max(8, int(target_size[0]))
    th = max(8, int(target_size[1]))
    ext = path.suffix.lower()

    if ext == ".svg" and QSvgRenderer is not None:
        try:
            renderer = QSvgRenderer(str(path))
            if renderer.isValid():
                def_sz = renderer.defaultSize()
                nw = def_sz.width() or tw
                nh = def_sz.height() or th
                scaled = QSize(nw, nh).scaled(tw, th, Qt.AspectRatioMode.KeepAspectRatio)
                img = QImage(scaled, QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(Qt.GlobalColor.transparent)
                painter = QPainter(img)
                renderer.render(painter)
                painter.end()
                return img, nw, nh
        except Exception:
            return None, 0, 0

    try:
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        orig_sz = reader.size()
        nw = orig_sz.width() if orig_sz.isValid() else 0
        nh = orig_sz.height() if orig_sz.isValid() else 0
        if orig_sz.isValid() and orig_sz.width() > 0 and orig_sz.height() > 0:
            scaled = orig_sz.scaled(tw, th, Qt.AspectRatioMode.KeepAspectRatio)
            reader.setScaledSize(scaled)
        img = reader.read()
        if img.isNull():
            return None, nw, nh
        if nw == 0:
            nw, nh = img.width(), img.height()
        if img.width() > tw or img.height() > th:
            img = img.scaled(tw, th, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        return img, nw, nh
    except Exception:
        return None, 0, 0


def _render_pdf_page0_main_thread(
    pdf_path: Path,
    target_size: tuple[int, int],
    disk_out_png: Optional[Path] = None,
) -> tuple[Optional[QImage], int]:
    """Renders page 0 of a PDF on the UI thread via QPdfDocument. Returns `(QImage_or_None, page_count)`."""
    if QPdfDocument is None or not pdf_path.is_file():
        return None, 0
    doc = QPdfDocument()
    try:
        status = doc.load(str(pdf_path))
        if status != QPdfDocument.Status.Ready or doc.pageCount() <= 0:
            return None, 0
        pages = doc.pageCount()
        pt_sz = doc.pagePointSize(0)
        tw = max(32, int(target_size[0]))
        th = max(32, int(target_size[1]))
        if pt_sz.width() > 0 and pt_sz.height() > 0:
            render_sz = QSize(int(pt_sz.width() * 2), int(pt_sz.height() * 2)).scaled(
                tw, th, Qt.AspectRatioMode.KeepAspectRatio
            )
        else:
            render_sz = QSize(tw, th)
        img = doc.render(0, render_sz)
        if img.isNull():
            return None, pages
        if disk_out_png is not None:
            try:
                disk_out_png.parent.mkdir(parents=True, exist_ok=True)
                tmp = disk_out_png.with_suffix(".tmp.png")
                if img.save(str(tmp), "PNG"):
                    os.replace(tmp, disk_out_png)
                else:
                    tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return img, pages
    except Exception:
        return None, 0
    finally:
        doc.close()


class _ThumbnailJob(QRunnable):
    """Background worker that probes a file and decodes a QImage (never touches QPixmap)."""

    def __init__(
        self,
        service: ThumbnailService,
        req_key: str,
        path: Path,
        cache: PreviewDiskCache,
        target_size: tuple[int, int],
        bucket: str,
        custom_thumb_path: Optional[Path],
        is_remote_only: bool,
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._service = service
        self._req_key = req_key
        self._path = path
        self._cache = cache
        self._target_size = target_size
        self._bucket = bucket
        self._custom_thumb_path = custom_thumb_path
        self._is_remote_only = is_remote_only

    def run(self) -> None:
        img: Optional[QImage] = None
        meta = PreviewMetadata(kind=PreviewKind.MISSING, file_name=self._path.name, ext=self._path.suffix.lower())
        img_path: Optional[Path] = None
        try:
            meta, img_path = probe_file_core(
                self._path,
                self._cache,
                bucket=self._bucket,
                is_remote_only=self._is_remote_only,
                custom_thumb_path=self._custom_thumb_path,
            )
            if img_path is not None and img_path.is_file():
                decoded, nw, nh = decode_image_scaled(img_path, self._target_size)
                img = decoded
                if meta.kind == PreviewKind.IMAGE and not meta.is_custom_thumb and nw > 0 and nh > 0:
                    meta.width = nw
                    meta.height = nh
            elif meta.kind == PreviewKind.AUDIO and meta.waveform_peaks:
                img = render_waveform_image(meta.waveform_peaks, self._target_size[0], self._target_size[1])
        except Exception:
            img = None
        self._service._workerFinished.emit(
            self._req_key,
            self._path,
            img,
            meta,
            img_path,
            self._bucket,
            self._target_size,
        )


class ThumbnailService(QObject):
    """Coordinates memory LRU, disk cache, and bounded async thumbnail/preview generation."""

    previewReady = Signal(str, object, object)  # (req_key, QPixmap_or_None, PreviewMetadata)
    _workerFinished = Signal(str, object, object, object, object, str, object)

    def __init__(self, hub: ObolHub, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.hub = hub
        cache_dir = hub.hub_dir / "cache" / "thumbnails"
        self.disk_cache = PreviewDiskCache(cache_dir)
        self._lru: OrderedDict[str, tuple[Optional[QPixmap], PreviewMetadata]] = OrderedDict()
        self._in_flight: set[str] = set()
        self._sync = QApplication.platformName() == "offscreen"
        self._pool: Optional[QThreadPool] = None
        if not self._sync:
            self._pool = QThreadPool(self)
            self._pool.setMaxThreadCount(3)
        self._requests_since_prune = 0
        self._shutting_down = False
        self._workerFinished.connect(self._on_worker_finished)
        _ACTIVE_THUMBNAIL_SERVICES.add(self)
        app = QApplication.instance()
        if app is not None and id(app) not in _HOOKED_QUIT_APP_IDS:
            _HOOKED_QUIT_APP_IDS.add(id(app))
            app.aboutToQuit.connect(_shutdown_all_services)

    def make_request_key(
        self,
        path: Path,
        *,
        bucket: str = "card",
        target_size: tuple[int, int] = (320, 180),
        custom_thumb_path: Optional[Path] = None,
        is_remote_only: bool = False,
    ) -> str:
        size_bytes = 0
        mtime_ns = 0
        if not is_remote_only:
            try:
                st = path.stat()
                size_bytes = st.st_size
                mtime_ns = st.st_mtime_ns
            except OSError:
                pass
        c_stamp = ""
        if custom_thumb_path is not None:
            try:
                cst = custom_thumb_path.stat()
                c_stamp = f"{custom_thumb_path}:{cst.st_size}:{cst.st_mtime_ns}"
            except OSError:
                c_stamp = str(custom_thumb_path)
        return (
            f"{os.path.normcase(str(path))}|{size_bytes}|{mtime_ns}|"
            f"{bucket}|{target_size[0]}x{target_size[1]}|{int(is_remote_only)}|{c_stamp}"
        )

    def request_preview(
        self,
        path: Path,
        *,
        bucket: str = "card",
        target_size: tuple[int, int] = (320, 180),
        custom_thumb_path: Optional[Path] = None,
        is_remote_only: bool = False,
    ) -> tuple[str, Optional[tuple[Optional[QPixmap], PreviewMetadata]]]:
        """Returns `(req_key, cached_hit_or_None)`. On miss, queues async extraction and emits `previewReady`."""
        req_key = self.make_request_key(
            path,
            bucket=bucket,
            target_size=target_size,
            custom_thumb_path=custom_thumb_path,
            is_remote_only=is_remote_only,
        )
        hit = self._lru.get(req_key)
        if hit is not None:
            self._lru.move_to_end(req_key)
            return req_key, hit

        if self._shutting_down:
            return req_key, None

        if self._sync:
            meta, img_path = probe_file_core(
                path,
                self.disk_cache,
                bucket=bucket,
                is_remote_only=is_remote_only,
                custom_thumb_path=custom_thumb_path,
            )
            img: Optional[QImage] = None
            if img_path is not None and img_path.is_file():
                decoded, nw, nh = decode_image_scaled(img_path, target_size)
                img = decoded
                if meta.kind == PreviewKind.IMAGE and not meta.is_custom_thumb and nw > 0 and nh > 0:
                    meta.width = nw
                    meta.height = nh
            elif meta.kind == PreviewKind.AUDIO and meta.waveform_peaks:
                img = render_waveform_image(meta.waveform_peaks, target_size[0], target_size[1])
            elif meta.kind == PreviewKind.PDF and not is_remote_only and path.is_file():
                disk_key = self._disk_key_for(path, bucket, custom_thumb_path)
                out_png = self.disk_cache.reserve_image_path(disk_key) if disk_key else None
                img, pages = _render_pdf_page0_main_thread(path, target_size, disk_out_png=out_png)
                if pages > 0:
                    meta.page_count = pages
                    if disk_key:
                        self.disk_cache.put_meta(disk_key, meta)
            pix = QPixmap.fromImage(img) if (img is not None and not img.isNull()) else None
            self._put_lru(req_key, (pix, meta))
            return req_key, (pix, meta)

        if req_key not in self._in_flight and self._pool is not None:
            self._in_flight.add(req_key)
            job = _ThumbnailJob(
                self,
                req_key,
                path,
                self.disk_cache,
                target_size,
                bucket,
                custom_thumb_path,
                is_remote_only,
            )
            self._pool.start(job)

        return req_key, None

    def _disk_key_for(self, path: Path, bucket: str, custom_thumb_path: Optional[Path]) -> str:
        try:
            st = path.stat()
            c_stamp = ""
            if custom_thumb_path and custom_thumb_path.is_file():
                cst = custom_thumb_path.stat()
                c_stamp = f"{custom_thumb_path.name}:{cst.st_size}:{cst.st_mtime_ns}"
            return self.disk_cache.cache_key(path, st.st_size, st.st_mtime_ns, bucket=bucket, custom_stamp=c_stamp)
        except OSError:
            return ""

    @Slot(str, object, object, object, object, str, object)
    def _on_worker_finished(
        self,
        req_key: str,
        path: object,
        img_obj: object,
        meta_obj: object,
        img_path_obj: object,
        bucket: str,
        target_size_obj: object,
    ) -> None:
        self._in_flight.discard(req_key)
        if self._shutting_down:
            return
        meta = meta_obj if isinstance(meta_obj, PreviewMetadata) else PreviewMetadata(kind=PreviewKind.UNKNOWN)
        img = img_obj if isinstance(img_obj, QImage) else None

        if (
            img is None
            and meta.kind == PreviewKind.PDF
            and not meta.is_remote_only
            and isinstance(path, Path)
            and path.is_file()
            and img_path_obj is None
        ):
            tsize = target_size_obj if isinstance(target_size_obj, tuple) else (320, 180)
            disk_key = self._disk_key_for(path, bucket, None)
            out_png = self.disk_cache.reserve_image_path(disk_key) if disk_key else None
            img, pages = _render_pdf_page0_main_thread(path, tsize, disk_out_png=out_png)
            if pages > 0:
                meta.page_count = pages
                if disk_key:
                    self.disk_cache.put_meta(disk_key, meta)

        pix = QPixmap.fromImage(img) if (img is not None and not img.isNull()) else None
        self._put_lru(req_key, (pix, meta))
        self._requests_since_prune += 1
        if self._requests_since_prune >= 64:
            self._requests_since_prune = 0
            max_bytes = max(10, int(self.hub.config.thumbnail_cache_max_mb)) * 1024 * 1024
            self.disk_cache.prune_if_needed(max_bytes)
        self.previewReady.emit(req_key, pix, meta)

    def _put_lru(self, key: str, value: tuple[Optional[QPixmap], PreviewMetadata]) -> None:
        self._lru[key] = value
        self._lru.move_to_end(key)
        while len(self._lru) > _LRU_MAX_ENTRIES:
            self._lru.popitem(last=False)

    def invalidate_path(self, path: Path) -> None:
        prefix = f"{os.path.normcase(str(path))}|"
        stale = [k for k in self._lru if k.startswith(prefix)]
        for k in stale:
            self._lru.pop(k, None)

    def save_custom_thumbnail_image(
        self,
        project_root: Path,
        component_path: str,
        thumb_id: str,
        source: Path | QImage,
    ) -> Optional[str]:
        """Scales source image to max 640x360 and saves atomically into .obol/tasks/<slug>/thumbs/<thumb_id>.png."""
        img: Optional[QImage] = None
        if isinstance(source, QImage):
            img = source
        elif isinstance(source, Path):
            decoded, _, _ = decode_image_scaled(source, (640, 360))
            img = decoded
        if img is None or img.isNull():
            return None

        if img.width() > 640 or img.height() > 360:
            img = img.scaled(640, 360, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)

        thumbs_dir = get_component_thumbs_dir(project_root, component_path)
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in thumb_id).strip("_") or "thumb"
        dest = thumbs_dir / f"{safe_id}.png"
        tmp = thumbs_dir / f"{safe_id}.tmp.png"
        if not img.save(str(tmp), "PNG"):
            tmp.unlink(missing_ok=True)
            return None
        os.replace(tmp, dest)
        return f"thumbs/{safe_id}.png"

    def shutdown(self) -> None:
        self._shutting_down = True
        self._lru.clear()
        if self._pool is not None and not self._sync:
            self._pool.waitForDone(2000)
