"""Inspector Preview Card (with inline audio player & custom thumbnails) and Spacebar Quick Look dialog."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QDragEnterEvent, QDropEvent, QFont, QImage, QKeyEvent, QKeySequence, QMouseEvent, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from obol.core.preview import IMAGE_EXTS, PreviewKind, PreviewMetadata, format_duration_short
from obol.gui.icons import get_icon
from obol.gui.theme import apply_studio_dark_theme
from obol.gui.thumbnail_service import ThumbnailService, decode_image_scaled, render_waveform_image
from obol.gui.tokens import (
    ACCENT_LIGHT,
    BG_CARD,
    BG_INPUT,
    BG_SUBTLE,
    BORDER_CONTROL,
    BORDER_DEFAULT,
    BORDER_HOVER,
    ICON_BTN_SIZE,
    ICON_SM,
    TEXT_BRIGHT,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    TEXT_SUBTLE,
)

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QVideoWidget
except ImportError:  # pragma: no cover
    QAudioOutput = None  # type: ignore[assignment]
    QMediaPlayer = None  # type: ignore[assignment]
    QVideoWidget = None  # type: ignore[assignment]

try:
    from PySide6.QtPdf import QPdfDocument
except ImportError:  # pragma: no cover
    QPdfDocument = None  # type: ignore[assignment]


_KIND_ICON: dict[PreviewKind, str] = {
    PreviewKind.IMAGE: "image",
    PreviewKind.VIDEO: "video",
    PreviewKind.AUDIO: "audio_waveform",
    PreviewKind.PDF: "file_text",
    PreviewKind.TEXT: "file_text",
    PreviewKind.DCC: "layers",
    PreviewKind.UNKNOWN: "file_text",
    PreviewKind.MISSING: "warning",
}


class _PreviewCanvas(QFrame):
    """Interactive 16:9 preview viewport supporting click-to-Quick-Look, image drop, and Ctrl+V paste."""

    clicked = Signal()
    imageDropped = Signal(object)  # QImage
    imagePathDropped = Signal(object)  # Path

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("PreviewCanvas")
        self.setFixedHeight(148)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"QFrame#PreviewCanvas {{ background-color: {BG_INPUT}; border: 1px solid {BORDER_DEFAULT}; border-radius: 6px; }}"
            f"QFrame#PreviewCanvas:hover {{ border-color: {BORDER_HOVER}; }}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        self._stack = QStackedWidget(self)
        self._stack.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        # Page 0: Pixmap image / waveform / poster
        self._pix_label = QLabel()
        self._pix_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pix_label.setStyleSheet("background: transparent; border: none;")
        self._stack.addWidget(self._pix_label)

        # Page 1: Monospace text snippet
        self._text_label = QLabel()
        self._text_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._text_label.setWordWrap(True)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(8)
        self._text_label.setFont(mono)
        self._text_label.setStyleSheet(f"color: {TEXT_SECONDARY}; background: transparent; border: none; padding: 2px;")
        self._stack.addWidget(self._text_label)

        # Page 2: Icon + summary placeholder (DCC / Unknown / Remote / Missing)
        ph_widget = QWidget()
        ph_widget.setStyleSheet("background: transparent; border: none;")
        ph_layout = QVBoxLayout(ph_widget)
        ph_layout.setContentsMargins(8, 8, 8, 8)
        ph_layout.setSpacing(6)
        ph_layout.addStretch(1)
        self._ph_icon = QLabel()
        self._ph_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._ph_icon.setStyleSheet("background: transparent; border: none;")
        self._ph_title = QLabel()
        self._ph_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._ph_title.setWordWrap(True)
        self._ph_title.setStyleSheet(f"color: {TEXT_SECONDARY}; font-weight: 600; background: transparent; border: none;")
        self._ph_sub = QLabel()
        self._ph_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._ph_sub.setWordWrap(True)
        self._ph_sub.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; background: transparent; border: none;")
        ph_layout.addWidget(self._ph_icon)
        ph_layout.addWidget(self._ph_title)
        ph_layout.addWidget(self._ph_sub)
        ph_layout.addStretch(1)
        self._stack.addWidget(ph_widget)

        layout.addWidget(self._stack, 1)

        # Overlay badges (top-right)
        self._badge_label = QLabel("", self)
        self._badge_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._badge_label.setStyleSheet(
            f"background-color: rgba(19, 19, 23, 210); color: {TEXT_BRIGHT}; "
            f"border: 1px solid {BORDER_CONTROL}; border-radius: 9px; padding: 1px 7px; font-size: 10px; font-weight: 600;"
        )
        self._badge_label.hide()

        self._raw_pixmap: Optional[QPixmap] = None

        paste_sc = QShortcut(QKeySequence.StandardKey.Paste, self, activated=self._paste_from_clipboard)
        paste_sc.setContext(Qt.ShortcutContext.WidgetShortcut)

    def _paste_from_clipboard(self) -> None:
        cb = QApplication.clipboard()
        if cb is None:
            return
        img = cb.image()
        if not img.isNull():
            self.imageDropped.emit(img)

    def set_badge(self, text: str) -> None:
        if text:
            self._badge_label.setText(text)
            self._badge_label.adjustSize()
            self._position_badge()
            self._badge_label.show()
            self._badge_label.raise_()
        else:
            self._badge_label.hide()

    def _position_badge(self) -> None:
        if self._badge_label.isVisible():
            self._badge_label.move(max(6, self.width() - self._badge_label.width() - 8), 8)

    def show_pixmap(self, pix: QPixmap) -> None:
        self._raw_pixmap = pix
        self._stack.setCurrentIndex(0)
        self._update_scaled_pixmap()

    def show_text(self, snippet: str) -> None:
        self._raw_pixmap = None
        self._text_label.setText(snippet or "(empty text file)")
        self._stack.setCurrentIndex(1)

    def show_placeholder(self, icon_name: str, title: str, subtitle: str = "") -> None:
        self._raw_pixmap = None
        self._ph_icon.setPixmap(get_icon(icon_name, ACCENT_LIGHT if icon_name != "warning" else TEXT_MUTED, 28).pixmap(28, 28))
        self._ph_title.setText(title)
        self._ph_sub.setText(subtitle)
        self._ph_sub.setVisible(bool(subtitle))
        self._stack.setCurrentIndex(2)

    def _update_scaled_pixmap(self) -> None:
        if self._raw_pixmap is None or self._raw_pixmap.isNull():
            return
        avail = self._pix_label.size()
        if avail.width() < 8 or avail.height() < 8:
            avail = QSize(max(120, self.width() - 16), max(80, self.height() - 16))
        scaled = self._raw_pixmap.scaled(avail, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self._pix_label.setPixmap(scaled)

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        self._update_scaled_pixmap()
        self._position_badge()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        md = event.mimeData()
        if md.hasImage():
            event.acceptProposedAction()
            return
        if md.hasUrls():
            for url in md.urls():
                if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in IMAGE_EXTS:
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        md = event.mimeData()
        if md.hasUrls():
            for url in md.urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.suffix.lower() in IMAGE_EXTS and p.is_file():
                        self.imagePathDropped.emit(p)
                        event.acceptProposedAction()
                        return
        if md.hasImage():
            img = md.imageData()
            if isinstance(img, QImage) and not img.isNull():
                self.imageDropped.emit(img)
                event.acceptProposedAction()
                return
        event.ignore()


class InspectorPreviewCard(QFrame):
    """Collapsible Inspector preview card with inline audio auditioning and custom thumbnail support."""

    quickLookRequested = Signal()
    setCustomThumbnailRequested = Signal(object)  # None (browse) | Path | QImage
    clearCustomThumbnailRequested = Signal()
    collapsedChanged = Signal(bool)

    def __init__(self, thumbnail_service: ThumbnailService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("InspectorPreviewCard")
        self.thumbnail_service = thumbnail_service
        self.thumbnail_service.previewReady.connect(self._on_preview_ready)

        self._current_path: Optional[Path] = None
        self._current_custom_thumb: Optional[Path] = None
        self._current_title: str = ""
        self._current_file_count: int = 1
        self._current_is_remote: bool = False
        self._current_extra_summary: str = ""
        self._current_req_key: str = ""
        self._current_meta: Optional[PreviewMetadata] = None
        self._current_pixmap: Optional[QPixmap] = None
        self._collapsed: bool = False
        self._can_customize: bool = False

        # Lazy audio player (never instantiated in offscreen mode)
        self._player: Optional[object] = None
        self._audio_out: Optional[object] = None
        self._audio_scrubbing: bool = False
        self._loaded_audio_path: Optional[Path] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 2, 0, 2)
        root.setSpacing(6)

        # Header row
        hdr = QHBoxLayout()
        hdr.setSpacing(4)
        self.collapse_btn = QPushButton("Preview ▾")
        self.collapse_btn.setObjectName("GhostButton")
        self.collapse_btn.setToolTip("Show/hide file preview")
        self.collapse_btn.clicked.connect(self._toggle_collapsed)
        hdr.addWidget(self.collapse_btn)
        hdr.addStretch(1)

        self.quick_look_btn = QPushButton()
        self.quick_look_btn.setObjectName("GhostButton")
        self.quick_look_btn.setIcon(get_icon("maximize", TEXT_SECONDARY, ICON_SM))
        self.quick_look_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.quick_look_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.quick_look_btn.setToolTip("Quick Preview (Space)")
        self.quick_look_btn.clicked.connect(self.quickLookRequested.emit)
        hdr.addWidget(self.quick_look_btn)

        self.more_btn = QToolButton()
        self.more_btn.setObjectName("SubtleToolButton")
        self.more_btn.setIcon(get_icon("more_horiz", TEXT_SECONDARY, ICON_SM))
        self.more_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.more_btn.setFixedSize(ICON_BTN_SIZE, ICON_BTN_SIZE)
        self.more_btn.setToolTip("Preview & custom thumbnail options")
        self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._menu = QMenu(self.more_btn)
        self._menu.aboutToShow.connect(self._populate_menu)
        self.more_btn.setMenu(self._menu)
        hdr.addWidget(self.more_btn)
        root.addLayout(hdr)

        # Collapsible body
        self.body_widget = QWidget(self)
        body_layout = QVBoxLayout(self.body_widget)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(5)

        self.canvas = _PreviewCanvas(self.body_widget)
        self.canvas.clicked.connect(self.quickLookRequested.emit)
        self.canvas.imageDropped.connect(self.setCustomThumbnailRequested.emit)
        self.canvas.imagePathDropped.connect(self.setCustomThumbnailRequested.emit)
        body_layout.addWidget(self.canvas)

        # Inline audio bar
        self.audio_bar = QFrame(self.body_widget)
        self.audio_bar.setStyleSheet(
            f"background-color: {BG_SUBTLE}; border: 1px solid {BORDER_DEFAULT}; border-radius: 5px;"
        )
        ab_layout = QHBoxLayout(self.audio_bar)
        ab_layout.setContentsMargins(6, 4, 8, 4)
        ab_layout.setSpacing(6)
        self.audio_play_btn = QPushButton()
        self.audio_play_btn.setObjectName("GhostButton")
        self.audio_play_btn.setIcon(get_icon("play", ACCENT_LIGHT, ICON_SM))
        self.audio_play_btn.setIconSize(QSize(ICON_SM, ICON_SM))
        self.audio_play_btn.setFixedSize(24, 24)
        self.audio_play_btn.setToolTip("Play / Pause audio preview")
        self.audio_play_btn.clicked.connect(self._toggle_audio)
        ab_layout.addWidget(self.audio_play_btn)

        self.audio_slider = QSlider(Qt.Orientation.Horizontal)
        self.audio_slider.setRange(0, 0)
        self.audio_slider.sliderPressed.connect(self._on_slider_pressed)
        self.audio_slider.sliderReleased.connect(self._on_slider_released)
        self.audio_slider.sliderMoved.connect(self._on_slider_moved)
        ab_layout.addWidget(self.audio_slider, 1)

        self.audio_time_label = QLabel("00:00")
        self.audio_time_label.setObjectName("MutedText")
        self.audio_time_label.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")
        ab_layout.addWidget(self.audio_time_label)
        self.audio_bar.hide()
        body_layout.addWidget(self.audio_bar)

        self.meta_label = QLabel("")
        self.meta_label.setObjectName("MutedText")
        self.meta_label.setWordWrap(True)
        self.meta_label.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
        body_layout.addWidget(self.meta_label)

        root.addWidget(self.body_widget)

    def is_collapsed(self) -> bool:
        return self._collapsed

    def set_collapsed(self, collapsed: bool, *, emit_signal: bool = False) -> None:
        self._collapsed = bool(collapsed)
        self.body_widget.setVisible(not self._collapsed)
        self.collapse_btn.setText("Preview ▸" if self._collapsed else "Preview ▾")
        if self._collapsed:
            self.stop_playback()
        elif self._current_path is not None:
            self._request_current()
        if emit_signal:
            self.collapsedChanged.emit(self._collapsed)

    def _toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed, emit_signal=True)

    def _populate_menu(self) -> None:
        self._menu.clear()
        act_ql = self._menu.addAction("Quick Preview\tSpace")
        act_ql.setEnabled(self._current_path is not None)
        act_ql.triggered.connect(self.quickLookRequested.emit)
        self._menu.addSeparator()

        act_set = self._menu.addAction("Set Custom Thumbnail…")
        act_set.setEnabled(self._can_customize)
        act_set.triggered.connect(lambda: self.setCustomThumbnailRequested.emit(None))

        cb = QApplication.clipboard()
        has_cb_img = bool(cb is not None and not cb.image().isNull())
        act_paste = self._menu.addAction("Paste Thumbnail from Clipboard")
        act_paste.setEnabled(self._can_customize and has_cb_img)
        act_paste.triggered.connect(self._paste_clipboard_thumb)

        act_clear = self._menu.addAction("Clear Custom Thumbnail")
        act_clear.setEnabled(self._can_customize and self._current_custom_thumb is not None)
        act_clear.triggered.connect(self.clearCustomThumbnailRequested.emit)

    def _paste_clipboard_thumb(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            img = cb.image()
            if not img.isNull():
                self.setCustomThumbnailRequested.emit(img)

    def set_target(
        self,
        path: Optional[Path],
        *,
        custom_thumb_path: Optional[Path] = None,
        title: str = "",
        file_count: int = 1,
        is_remote_only: bool = False,
        extra_summary: str = "",
        can_customize: bool = False,
    ) -> None:
        """Updates the preview card for the currently selected item (or hides if None)."""
        if self._current_path != path:
            self.stop_playback()

        self._current_path = path
        self._current_custom_thumb = custom_thumb_path
        self._current_title = title or (path.name if path else "")
        self._current_file_count = max(1, int(file_count))
        self._current_is_remote = bool(is_remote_only)
        self._current_extra_summary = extra_summary
        self._can_customize = bool(can_customize)

        if path is None:
            self._current_req_key = ""
            self._current_meta = None
            self._current_pixmap = None
            self.audio_bar.hide()
            self.setVisible(False)
            return

        self.setVisible(True)
        self.quick_look_btn.setEnabled(True)
        if not self._collapsed:
            self._request_current()

    def current_state(self) -> tuple[Optional[Path], Optional[PreviewMetadata], Optional[QPixmap], str]:
        return self._current_path, self._current_meta, self._current_pixmap, self._current_title

    def _request_current(self) -> None:
        if self._current_path is None:
            return
        req_key, hit = self.thumbnail_service.request_preview(
            self._current_path,
            bucket="card",
            target_size=(340, 190),
            custom_thumb_path=self._current_custom_thumb,
            is_remote_only=self._current_is_remote,
        )
        self._current_req_key = req_key
        if hit is not None:
            pix, meta = hit
            self._apply_result(pix, meta)
        else:
            self.canvas.set_badge("")
            self.canvas.show_placeholder("eye", self._current_title, "Loading preview…")
            self.meta_label.setText(self._current_extra_summary)
            self.audio_bar.hide()

    def _on_preview_ready(self, req_key: str, pix: object, meta: object) -> None:
        if req_key != self._current_req_key:
            return
        if isinstance(meta, PreviewMetadata):
            self._apply_result(pix if isinstance(pix, QPixmap) else None, meta)

    def _apply_result(self, pix: Optional[QPixmap], meta: PreviewMetadata) -> None:
        self._current_meta = meta
        self._current_pixmap = pix

        badges: list[str] = []
        if self._current_file_count > 1:
            badges.append(f"+{self._current_file_count - 1} files")
        if meta.is_custom_thumb:
            badges.append("Custom")
        self.canvas.set_badge(" · ".join(badges))

        if pix is not None and not pix.isNull():
            self.canvas.show_pixmap(pix)
        elif meta.kind == PreviewKind.TEXT:
            self.canvas.show_text(meta.text_snippet)
        elif meta.is_remote_only:
            self.canvas.show_placeholder("archive", meta.file_name or self._current_title, "On Server — Check Out to preview")
        elif meta.kind == PreviewKind.MISSING:
            self.canvas.show_placeholder("warning", self._current_title or "No preview file", "File not found on disk")
        else:
            icon_name = _KIND_ICON.get(meta.kind, "file_text")
            sub = meta.dcc_summary or self._current_extra_summary or (meta.ext.upper().lstrip(".") + " file" if meta.ext else "")
            self.canvas.show_placeholder(icon_name, meta.file_name or self._current_title, sub)

        chips = meta.summary_chips()
        if self._current_extra_summary and self._current_extra_summary not in chips:
            chips = [self._current_extra_summary] + chips
        self.meta_label.setText(" · ".join(chips))

        can_play_audio = (
            meta.kind == PreviewKind.AUDIO
            and not meta.is_remote_only
            and self._current_path is not None
            and self._current_path.is_file()
            and QMediaPlayer is not None
            and QApplication.platformName() != "offscreen"
        )
        self.audio_bar.setVisible(can_play_audio)
        if can_play_audio:
            dur_txt = format_duration_short(meta.duration_sec) or "00:00"
            if self._loaded_audio_path != self._current_path:
                self.audio_slider.setRange(0, int(meta.duration_sec * 1000) if meta.duration_sec > 0 else 0)
                self.audio_slider.setValue(0)
                self.audio_time_label.setText(f"00:00 / {dur_txt}")
                self.audio_play_btn.setIcon(get_icon("play", ACCENT_LIGHT, ICON_SM))

    def _ensure_player(self) -> bool:
        if QMediaPlayer is None or QAudioOutput is None or QApplication.platformName() == "offscreen":
            return False
        if self._player is None:
            player = QMediaPlayer(self)
            audio = QAudioOutput(self)
            audio.setVolume(0.85)
            player.setAudioOutput(audio)
            player.positionChanged.connect(self._on_audio_position)
            player.durationChanged.connect(self._on_audio_duration)
            player.playbackStateChanged.connect(self._on_audio_state)
            self._player = player
            self._audio_out = audio
        return True

    def _toggle_audio(self) -> None:
        if self._current_path is None or not self._current_path.is_file():
            return
        if not self._ensure_player():
            return
        player: QMediaPlayer = self._player  # type: ignore[assignment]
        if self._loaded_audio_path != self._current_path:
            player.setSource(QUrl.fromLocalFile(str(self._current_path)))
            self._loaded_audio_path = self._current_path
        if player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            player.pause()
        else:
            player.play()

    def _on_audio_state(self, state: object) -> None:
        if QMediaPlayer is None:
            return
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.audio_play_btn.setIcon(get_icon("pause" if playing else "play", ACCENT_LIGHT, ICON_SM))

    def _on_audio_duration(self, duration_ms: int) -> None:
        self.audio_slider.setRange(0, max(0, duration_ms))
        self._update_time_label(self.audio_slider.value(), duration_ms)

    def _on_audio_position(self, pos_ms: int) -> None:
        if not self._audio_scrubbing:
            self.audio_slider.setValue(pos_ms)
        self._update_time_label(pos_ms, self.audio_slider.maximum())

    def _on_slider_pressed(self) -> None:
        self._audio_scrubbing = True

    def _on_slider_moved(self, val: int) -> None:
        self._update_time_label(val, self.audio_slider.maximum())

    def _on_slider_released(self) -> None:
        self._audio_scrubbing = False
        if self._player is not None:
            self._player.setPosition(self.audio_slider.value())  # type: ignore[attr-defined]

    def _update_time_label(self, pos_ms: int, dur_ms: int) -> None:
        cur = format_duration_short(pos_ms / 1000.0) or "00:00"
        tot = format_duration_short(dur_ms / 1000.0) or "00:00"
        self.audio_time_label.setText(f"{cur} / {tot}")

    def stop_playback(self) -> None:
        if self._player is not None:
            try:
                self._player.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
        self._loaded_audio_path = None
        self.audio_play_btn.setIcon(get_icon("play", ACCENT_LIGHT, ICON_SM))


class QuickLookDialog(QDialog):
    """Spacebar Quick Look overlay with full image/video/audio/PDF/text preview and Up/Down stepping."""

    stepRequested = Signal(int)  # -1 = previous row, +1 = next row

    def __init__(self, thumbnail_service: ThumbnailService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.thumbnail_service = thumbnail_service
        self.setWindowTitle("Quick Preview")
        self.resize(860, 620)
        apply_studio_dark_theme(self)

        self._path: Optional[Path] = None
        self._meta: Optional[PreviewMetadata] = None
        self._full_image_pix: Optional[QPixmap] = None
        self._zoom_1to1: bool = False
        self._pdf_doc: Optional[object] = None
        self._pdf_page: int = 0
        self._player: Optional[object] = None
        self._audio_out: Optional[object] = None
        self._scrubbing: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        self.title_label = QLabel("Quick Preview")
        tfont = QFont(self.font())
        tfont.setBold(True)
        tfont.setPointSize(max(11, tfont.pointSize() + 2))
        self.title_label.setFont(tfont)
        hdr.addWidget(self.title_label, 1)

        self.hint_label = QLabel("↑/↓ step  •  Space / Esc close")
        self.hint_label.setObjectName("MutedText")
        hdr.addWidget(self.hint_label)
        root.addLayout(hdr)

        # Content stack
        self.stack = QStackedWidget(self)
        self.stack.setStyleSheet(f"background-color: {BG_INPUT}; border: 1px solid {BORDER_DEFAULT}; border-radius: 8px;")

        # 0: Image viewer
        img_page = QWidget()
        img_lay = QVBoxLayout(img_page)
        img_lay.setContentsMargins(8, 8, 8, 8)
        self.img_scroll = QScrollArea()
        self.img_scroll.setWidgetResizable(True)
        self.img_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.img_label = QLabel()
        self.img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_scroll.setWidget(self.img_label)
        img_lay.addWidget(self.img_scroll, 1)
        img_bar = QHBoxLayout()
        self.zoom_btn = QPushButton("Actual Size (1:1)")
        self.zoom_btn.setObjectName("SubtleToolButton")
        self.zoom_btn.setCheckable(True)
        self.zoom_btn.toggled.connect(self._toggle_zoom)
        img_bar.addStretch(1)
        img_bar.addWidget(self.zoom_btn)
        img_lay.addLayout(img_bar)
        self.stack.addWidget(img_page)

        # 1: Video / Audio player page
        media_page = QWidget()
        media_lay = QVBoxLayout(media_page)
        media_lay.setContentsMargins(10, 10, 10, 10)
        media_lay.setSpacing(8)
        self.media_stage = QStackedWidget()
        self._video_widget: Optional[QWidget] = None
        if QVideoWidget is not None and QApplication.platformName() != "offscreen":
            vw = QVideoWidget()
            self._video_widget = vw
            self.media_stage.addWidget(vw)
        else:
            self._video_widget = QLabel("Video preview")
            self._video_widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.media_stage.addWidget(self._video_widget)

        self.wave_label = QLabel()
        self.wave_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.media_stage.addWidget(self.wave_label)
        media_lay.addWidget(self.media_stage, 1)

        ctrl_row = QHBoxLayout()
        self.media_play_btn = QPushButton("Play")
        self.media_play_btn.setObjectName("PrimaryButton")
        self.media_play_btn.setIcon(get_icon("play", TEXT_PRIMARY, ICON_SM))
        self.media_play_btn.clicked.connect(self._toggle_media_play)
        ctrl_row.addWidget(self.media_play_btn)

        self.media_slider = QSlider(Qt.Orientation.Horizontal)
        self.media_slider.setRange(0, 0)
        self.media_slider.sliderPressed.connect(lambda: setattr(self, "_scrubbing", True))
        self.media_slider.sliderReleased.connect(self._on_media_scrub_released)
        ctrl_row.addWidget(self.media_slider, 1)

        self.media_time_label = QLabel("00:00 / 00:00")
        self.media_time_label.setObjectName("MutedText")
        ctrl_row.addWidget(self.media_time_label)
        media_lay.addLayout(ctrl_row)
        self.stack.addWidget(media_page)

        # 2: PDF page viewer
        pdf_page = QWidget()
        pdf_lay = QVBoxLayout(pdf_page)
        pdf_lay.setContentsMargins(8, 8, 8, 8)
        self.pdf_scroll = QScrollArea()
        self.pdf_scroll.setWidgetResizable(True)
        self.pdf_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pdf_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.pdf_label = QLabel()
        self.pdf_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pdf_scroll.setWidget(self.pdf_label)
        pdf_lay.addWidget(self.pdf_scroll, 1)
        pdf_nav = QHBoxLayout()
        self.pdf_prev_btn = QPushButton("◀ Prev Page")
        self.pdf_prev_btn.setObjectName("SubtleToolButton")
        self.pdf_prev_btn.clicked.connect(lambda: self._step_pdf(-1))
        self.pdf_page_label = QLabel("Page 1 / 1")
        self.pdf_page_label.setObjectName("MutedText")
        self.pdf_next_btn = QPushButton("Next Page ▶")
        self.pdf_next_btn.setObjectName("SubtleToolButton")
        self.pdf_next_btn.clicked.connect(lambda: self._step_pdf(+1))
        pdf_nav.addStretch(1)
        pdf_nav.addWidget(self.pdf_prev_btn)
        pdf_nav.addWidget(self.pdf_page_label)
        pdf_nav.addWidget(self.pdf_next_btn)
        pdf_nav.addStretch(1)
        pdf_lay.addLayout(pdf_nav)
        self.stack.addWidget(pdf_page)

        # 3: Text viewer
        text_page = QWidget()
        text_lay = QVBoxLayout(text_page)
        text_lay.setContentsMargins(8, 8, 8, 8)
        self.text_edit = QPlainTextEdit()
        self.text_edit.setReadOnly(True)
        tmono = QFont("Consolas")
        tmono.setStyleHint(QFont.StyleHint.Monospace)
        tmono.setPointSize(10)
        self.text_edit.setFont(tmono)
        self.text_edit.setStyleSheet(f"background-color: {BG_INPUT}; color: {TEXT_PRIMARY}; border: none;")
        text_lay.addWidget(self.text_edit, 1)
        self.stack.addWidget(text_page)

        # 4: Fallback / DCC / Remote summary
        fb_page = QWidget()
        fb_lay = QVBoxLayout(fb_page)
        fb_lay.setContentsMargins(20, 20, 20, 20)
        fb_lay.setSpacing(10)
        fb_lay.addStretch(1)
        self.fb_icon = QLabel()
        self.fb_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.fb_title = QLabel()
        self.fb_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.fb_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 14px; font-weight: 600;")
        self.fb_sub = QLabel()
        self.fb_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.fb_sub.setWordWrap(True)
        self.fb_sub.setStyleSheet(f"color: {TEXT_MUTED};")
        fb_lay.addWidget(self.fb_icon)
        fb_lay.addWidget(self.fb_title)
        fb_lay.addWidget(self.fb_sub)
        fb_lay.addStretch(1)
        self.stack.addWidget(fb_page)

        root.addWidget(self.stack, 1)

        # Footer
        footer = QHBoxLayout()
        self.chips_label = QLabel("")
        self.chips_label.setObjectName("MutedText")
        self.chips_label.setWordWrap(True)
        footer.addWidget(self.chips_label, 1)

        self.open_os_btn = QPushButton("Open in Default App")
        self.open_os_btn.setObjectName("SubtleToolButton")
        self.open_os_btn.clicked.connect(self._open_in_os)
        footer.addWidget(self.open_os_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def show_target(
        self,
        path: Optional[Path],
        *,
        custom_thumb_path: Optional[Path] = None,
        title: str = "",
        is_remote_only: bool = False,
        note: str = "",
        meta_hint: Optional[PreviewMetadata] = None,
    ) -> None:
        self._stop_media()
        self._close_pdf()
        self._path = path
        self._zoom_1to1 = False
        self.zoom_btn.setChecked(False)
        self.title_label.setText(title or (path.name if path else "Quick Preview"))

        if path is None:
            self.stack.setCurrentIndex(4)
            self.fb_icon.setPixmap(get_icon("warning", TEXT_MUTED, 40).pixmap(40, 40))
            self.fb_title.setText("Nothing selected")
            self.fb_sub.setText("")
            self.chips_label.setText("")
            self.open_os_btn.setEnabled(False)
            return

        self.open_os_btn.setEnabled((not is_remote_only) and path.is_file())

        # Fetch card-level metadata synchronously/from cache if not supplied
        meta = meta_hint
        if meta is None:
            _, hit = self.thumbnail_service.request_preview(
                path,
                bucket="card",
                target_size=(340, 190),
                custom_thumb_path=custom_thumb_path,
                is_remote_only=is_remote_only,
            )
            if hit is not None:
                _, meta = hit
        if meta is None:
            meta = PreviewMetadata(kind=PreviewKind.MISSING if not path.is_file() else PreviewKind.UNKNOWN, file_name=path.name, ext=path.suffix.lower(), is_remote_only=is_remote_only)
        self._meta = meta

        chips = meta.summary_chips()
        if note:
            chips.append(note)
        self.chips_label.setText(" · ".join(chips))

        if is_remote_only or not path.is_file():
            if custom_thumb_path and custom_thumb_path.is_file():
                img, _, _ = decode_image_scaled(custom_thumb_path, (1280, 960))
                if img is not None and not img.isNull():
                    self._full_image_pix = QPixmap.fromImage(img)
                    self.stack.setCurrentIndex(0)
                    self._render_image_page()
                    return
            self.stack.setCurrentIndex(4)
            self.fb_icon.setPixmap(get_icon("archive" if is_remote_only else "warning", TEXT_MUTED, 44).pixmap(44, 44))
            self.fb_title.setText(path.name)
            self.fb_sub.setText("File is on Server Vault — Check Out to preview locally." if is_remote_only else "File not found on disk.")
            return

        if meta.kind == PreviewKind.IMAGE:
            img, nw, nh = decode_image_scaled(path, (1600, 1200))
            if img is not None and not img.isNull():
                self._full_image_pix = QPixmap.fromImage(img)
                if nw > 0 and nh > 0:
                    meta.width, meta.height = nw, nh
                    self.chips_label.setText(" · ".join(meta.summary_chips() + ([note] if note else [])))
                self.stack.setCurrentIndex(0)
                self._render_image_page()
                return

        if meta.kind == PreviewKind.PDF and QPdfDocument is not None:
            doc = QPdfDocument(self)
            if doc.load(str(path)) == QPdfDocument.Status.Ready and doc.pageCount() > 0:
                self._pdf_doc = doc
                self._pdf_page = 0
                self.stack.setCurrentIndex(2)
                self._render_pdf_page()
                return
            doc.close()

        if meta.kind == PreviewKind.TEXT:
            try:
                raw = path.read_bytes()[:262_144]
                txt = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
            except OSError:
                txt = "(Unable to read file)"
            self.text_edit.setPlainText(txt)
            self.stack.setCurrentIndex(3)
            return

        if meta.kind == PreviewKind.AUDIO:
            peaks = meta.waveform_peaks or [0.25] * 64
            wave_img = render_waveform_image(peaks, 760, 260)
            self.wave_label.setPixmap(QPixmap.fromImage(wave_img))
            self.media_stage.setCurrentIndex(1)
            self.stack.setCurrentIndex(1)
            self._prepare_media(path)
            return

        if meta.kind == PreviewKind.VIDEO:
            if QMediaPlayer is not None and QVideoWidget is not None and QApplication.platformName() != "offscreen":
                self.media_stage.setCurrentIndex(0)
                self.stack.setCurrentIndex(1)
                self._prepare_media(path)
                return
            # Offscreen fallback: show poster if cached
            _, hit = self.thumbnail_service.request_preview(path, bucket="card", target_size=(640, 360))
            if hit is not None and hit[0] is not None:
                self._full_image_pix = hit[0]
                self.stack.setCurrentIndex(0)
                self._render_image_page()
                return

        if custom_thumb_path and custom_thumb_path.is_file():
            img, _, _ = decode_image_scaled(custom_thumb_path, (1280, 960))
            if img is not None and not img.isNull():
                self._full_image_pix = QPixmap.fromImage(img)
                self.stack.setCurrentIndex(0)
                self._render_image_page()
                return

        if meta.kind == PreviewKind.DCC and path.suffix.lower() == ".kra":
            _, hit = self.thumbnail_service.request_preview(path, bucket="card", target_size=(640, 360))
            if hit is not None and hit[0] is not None:
                self._full_image_pix = hit[0]
                self.stack.setCurrentIndex(0)
                self._render_image_page()
                return

        self.stack.setCurrentIndex(4)
        self.fb_icon.setPixmap(get_icon(_KIND_ICON.get(meta.kind, "file_text"), ACCENT_LIGHT, 48).pixmap(48, 48))
        self.fb_title.setText(path.name)
        self.fb_sub.setText(meta.dcc_summary or "No visual preview available for this file type. Use 'Open in Default App'.")

    def _toggle_zoom(self, checked: bool) -> None:
        self._zoom_1to1 = bool(checked)
        self._render_image_page()

    def _render_image_page(self) -> None:
        if self._full_image_pix is None or self._full_image_pix.isNull():
            return
        if self._zoom_1to1:
            self.img_label.setPixmap(self._full_image_pix)
        else:
            avail = self.img_scroll.viewport().size()
            if avail.width() < 50 or avail.height() < 50:
                avail = QSize(780, 480)
            scaled = self._full_image_pix.scaled(
                avail, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            self.img_label.setPixmap(scaled)

    def _render_pdf_page(self) -> None:
        if self._pdf_doc is None or QPdfDocument is None:
            return
        doc: QPdfDocument = self._pdf_doc  # type: ignore[assignment]
        total = doc.pageCount()
        self._pdf_page = max(0, min(total - 1, self._pdf_page))
        pt = doc.pagePointSize(self._pdf_page)
        avail = self.pdf_scroll.viewport().size()
        if avail.width() < 50 or avail.height() < 50:
            avail = QSize(780, 480)
        sz = QSize(int(pt.width() * 2), int(pt.height() * 2)).scaled(avail, Qt.AspectRatioMode.KeepAspectRatio)
        img = doc.render(self._pdf_page, sz)
        if not img.isNull():
            self.pdf_label.setPixmap(QPixmap.fromImage(img))
        self.pdf_page_label.setText(f"Page {self._pdf_page + 1} / {total}")
        self.pdf_prev_btn.setEnabled(self._pdf_page > 0)
        self.pdf_next_btn.setEnabled(self._pdf_page + 1 < total)

    def _step_pdf(self, delta: int) -> None:
        self._pdf_page += delta
        self._render_pdf_page()

    def _close_pdf(self) -> None:
        if self._pdf_doc is not None:
            try:
                self._pdf_doc.close()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._pdf_doc = None

    def _prepare_media(self, path: Path) -> None:
        if QMediaPlayer is None or QAudioOutput is None or QApplication.platformName() == "offscreen":
            self.media_play_btn.setEnabled(False)
            return
        self.media_play_btn.setEnabled(True)
        if self._player is None:
            player = QMediaPlayer(self)
            audio = QAudioOutput(self)
            audio.setVolume(0.85)
            player.setAudioOutput(audio)
            if isinstance(self._video_widget, QVideoWidget):
                player.setVideoOutput(self._video_widget)
            player.positionChanged.connect(self._on_media_pos)
            player.durationChanged.connect(self._on_media_dur)
            player.playbackStateChanged.connect(self._on_media_state)
            self._player = player
            self._audio_out = audio
        self._player.setSource(QUrl.fromLocalFile(str(path)))  # type: ignore[attr-defined]
        self._player.play()  # type: ignore[attr-defined]

    def _toggle_media_play(self) -> None:
        if self._player is None or QMediaPlayer is None:
            return
        if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:  # type: ignore[attr-defined]
            self._player.pause()  # type: ignore[attr-defined]
        else:
            self._player.play()  # type: ignore[attr-defined]

    def _on_media_state(self, state: object) -> None:
        if QMediaPlayer is None:
            return
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.media_play_btn.setText("Pause" if playing else "Play")
        self.media_play_btn.setIcon(get_icon("pause" if playing else "play", TEXT_PRIMARY, ICON_SM))

    def _on_media_dur(self, dur_ms: int) -> None:
        self.media_slider.setRange(0, max(0, dur_ms))
        self._update_media_time(self.media_slider.value(), dur_ms)

    def _on_media_pos(self, pos_ms: int) -> None:
        if not self._scrubbing:
            self.media_slider.setValue(pos_ms)
        self._update_media_time(pos_ms, self.media_slider.maximum())

    def _on_media_scrub_released(self) -> None:
        self._scrubbing = False
        if self._player is not None:
            self._player.setPosition(self.media_slider.value())  # type: ignore[attr-defined]

    def _update_media_time(self, pos_ms: int, dur_ms: int) -> None:
        cur = format_duration_short(pos_ms / 1000.0) or "00:00"
        tot = format_duration_short(dur_ms / 1000.0) or "00:00"
        self.media_time_label.setText(f"{cur} / {tot}")

    def _stop_media(self) -> None:
        if self._player is not None:
            try:
                self._player.stop()  # type: ignore[attr-defined]
            except Exception:
                pass

    def _open_in_os(self) -> None:
        if self._path is not None and self._path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._path)))

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        if self.stack.currentIndex() == 0 and not self._zoom_1to1:
            self._render_image_page()
        elif self.stack.currentIndex() == 2:
            self._render_pdf_page()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Space, Qt.Key.Key_Escape):
            self.close()
            event.accept()
            return
        if key == Qt.Key.Key_Up:
            self.stepRequested.emit(-1)
            event.accept()
            return
        if key == Qt.Key.Key_Down:
            self.stepRequested.emit(+1)
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: object) -> None:
        self._stop_media()
        self._close_pdf()
        super().closeEvent(event)  # type: ignore[arg-type]
