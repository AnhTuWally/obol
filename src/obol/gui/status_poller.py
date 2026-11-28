"""Background polling of DCC bridge state so the UI thread never blocks on IPC/TCP/subprocess probes."""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtWidgets import QApplication


class _PollWorker(QObject):
    finished = Signal(object)

    @Slot(object)
    def run(self, job: Callable[[], Any]) -> None:
        try:
            result: Any = job()
        except Exception as exc:  # surfaced to the UI as a value, never raised across threads
            result = exc
        self.finished.emit(result)


class BackgroundPoller(QObject):
    """Runs one job at a time on a dedicated QThread and emits `resultReady(result)` on the UI thread.

    In offscreen mode (tests/headless) jobs run synchronously so behaviour stays deterministic.
    A job submitted while another is still running is dropped (`submit` returns False): polling
    jobs are idempotent, and the next tick will pick up fresh state anyway.
    """

    resultReady = Signal(object)
    _request = Signal(object)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._busy = False
        self._sync = QApplication.platformName() == "offscreen"
        self._thread: Optional[QThread] = None
        self._worker: Optional[_PollWorker] = None
        if not self._sync:
            self._thread = QThread(self)
            self._thread.setObjectName("ObolStatusPoller")
            self._worker = _PollWorker()
            self._worker.moveToThread(self._thread)
            self._request.connect(self._worker.run)
            self._worker.finished.connect(self._on_finished)
            self._thread.start()

    @property
    def busy(self) -> bool:
        return self._busy

    def submit(self, job: Callable[[], Any]) -> bool:
        if self._busy:
            return False
        self._busy = True
        if self._sync:
            try:
                result: Any = job()
            except Exception as exc:
                result = exc
            self._on_finished(result)
            return True
        self._request.emit(job)
        return True

    @Slot(object)
    def _on_finished(self, result: Any) -> None:
        self._busy = False
        self.resultReady.emit(result)

    def shutdown(self, timeout_ms: int = 3000) -> None:
        if self._thread is not None and self._thread.isRunning():
            self._thread.quit()
            self._thread.wait(timeout_ms)
