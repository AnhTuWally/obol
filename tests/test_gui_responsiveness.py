"""Tests for GUI responsiveness & error feedback: background DCC polling, status levels, progress relay."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout

from obol.core.hub import ObolHub
from obol.core.workspace import ObolWorkspace
from obol.gui.app import ObolMainWindow
from obol.gui.components import run_with_busy_state, show_inline_validation
from obol.gui.status_poller import BackgroundPoller


class TestGuiResponsiveness(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.hub = ObolHub(hub_dir=self.root / "hub")
        self.hub.set_client_root(self.root / "client")
        self.ws = ObolWorkspace(self.hub)
        self.ws.init_project("resp_proj", self.root / "client" / "resp_proj", project_template="simple_media")
        self.hub.set_last_active_project("resp_proj")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_background_poller_runs_sync_offscreen_and_reports_errors_as_values(self) -> None:
        poller = BackgroundPoller()
        results: list[object] = []
        poller.resultReady.connect(results.append)
        self.assertTrue(poller.submit(lambda: 42))
        self.assertEqual(results, [42])
        self.assertFalse(poller.busy)
        poller.submit(lambda: 1 / 0)
        self.assertIsInstance(results[-1], ZeroDivisionError)

    def test_dcc_poll_does_not_rebuild_unchanged_target_combo(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        win._request_dcc_status_refresh(force_reports=True)
        self.assertIn("REAPER:", win.dcc_status_pill.toolTip())
        with mock.patch.object(win.dcc_target_combo, "clear") as clear_spy:
            win._request_dcc_status_refresh()
            win._request_dcc_status_refresh()
        clear_spy.assert_not_called()
        # Integration reports are cached between polls (they spawn subprocess/TCP probes)
        with mock.patch.object(win.integration_manager, "list_reports") as reports_spy:
            win._request_dcc_status_refresh()
        reports_spy.assert_not_called()
        win.close()

    def test_status_message_levels(self) -> None:
        win = ObolMainWindow(hub=self.hub)
        cases = {
            "✓ Created working/v002": "SuccessText",
            "⚠ No new exported files": "WarningText",
            "✗ Publish Failed: disk full": "ErrorText",
            "Launched DaVinci Resolve": "InfoText",
        }
        for msg, obj_name in cases.items():
            win.show_status_message(msg)
            self.assertEqual(win.status_feedback_label.objectName(), obj_name, msg)
        win.show_status_message("Anything", level="error")
        self.assertEqual(win.status_feedback_label.objectName(), "ErrorText")
        win.close()

    def test_long_op_errors_are_reported_and_raised_offscreen(self) -> None:
        win = ObolMainWindow(hub=self.hub)

        def _boom() -> None:
            raise OSError("read-only target")

        with self.assertRaises(OSError):
            win._run_long_op(_boom, lambda _r: None, busy="Working…", error_title="Publish Failed")
        self.assertIn("Publish Failed", win.status_feedback_label.text())
        self.assertEqual(win.status_feedback_label.objectName(), "ErrorText")
        self.assertTrue(win.central_stack.isEnabled())  # re-enabled after failure
        win.close()

    def test_progress_relay_forwards_messages(self) -> None:
        seen: list[str] = []

        def _work(progress) -> int:  # type: ignore[no-untyped-def]
            for i in range(3):
                progress(f"step {i + 1}/3")
            return 3

        result = run_with_busy_state(None, _work, status_callback=seen.append, with_progress=True)
        self.assertEqual(result, 3)
        self.assertEqual(seen, ["step 1/3", "step 2/3", "step 3/3"])

    def test_inline_validation_banner_is_reused(self) -> None:
        dlg = QWidget()
        QVBoxLayout(dlg)
        b1 = show_inline_validation(dlg, "Name is required.")
        b2 = show_inline_validation(dlg, "Still required.")
        self.assertIs(b1, b2)
        self.assertEqual(b1.text(), "Still required.")
        self.assertEqual(b1.objectName(), "FeedbackError")
        dlg.close()


if __name__ == "__main__":
    unittest.main()
