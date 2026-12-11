"""Exercise Qt painting, queued finals and on-disk results without a microphone."""

import csv
import json
import os
import queue
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from stroop_app.audio import AudioEvent
from stroop_app.core import COLORS, Recognition, SpokenWord
from stroop_app.qt_bootstrap import prepare_qt_plugins
from stroop_app.ui import STYLE, Window


class FakeAudio:
    def __init__(self, path, device):
        self.events = queue.Queue()
        self.alive = False

    def start(self):
        self.alive = True
        self.events.put(AudioEvent("ready", {"device": "synthetic", "sample_rate": 16000}))

    def stop(self):
        self.alive = False

    def is_alive(self):
        return self.alive


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        prepare_qt_plugins()
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle("Fusion")
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.patches = [patch("stroop_app.ui.input_devices", return_value=[]),
                        patch("stroop_app.ui.is_model", return_value=True),
                        patch("stroop_app.ui.AudioWorker", FakeAudio)]
        for mock in self.patches:
            mock.start()
        self.window = Window()
        self.window.output.setText(self.temporary.name)
        for spin in self.window.counts.values():
            spin.setValue(1)
        self.window.show()
        QTest.qWait(30)

    def tearDown(self):
        self.window.close()
        QTest.qWait(20)
        for mock in reversed(self.patches):
            mock.stop()
        self.temporary.cleanup()

    def start_run(self):
        self.window._start_run()
        QTest.qWait(30)
        for _ in range(3):
            self.window._countdown_tick()
        QTest.qWait(30)
        self.assertEqual(self.window.phase, "waiting")

    def answer(self, text):
        QTest.qWait(20)
        now = time.perf_counter()
        result = Recognition(text, (SpokenWord(text, now - 0.01, now - 0.005, 0.95),), now)
        self.window.worker.events.put(AudioEvent("result", result))
        QTest.qWait(40)

    def test_full_session_unknown_wrong_answer_and_paint_timestamps(self):
        self.start_run()
        original = self.window.session.current
        self.answer("[unk]")
        self.assertIs(self.window.session.current, original)
        self.assertEqual(len(original.ignored), 1)
        wrong = next(color.key for color in COLORS if color.key != original.stimulus.ink)
        self.answer(wrong)
        self.assertFalse(original.correct)
        self.assertIsNotNone(original.next_presented_at)
        self.assertGreaterEqual(original.next_presented_at, original.recognized_at)
        self.answer(self.window.session.current.stimulus.ink)
        self.answer(self.window.session.current.stimulus.ink)
        self.assertEqual(self.window.phase, "finished")
        self.assertIs(self.window.stack.currentWidget(), self.window.results_page)
        self.assertEqual(self.window.result_table.rowCount(), 3)
        with self.window.writer.path.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["correct"], "0")
        self.assertEqual(rows[0]["ignored_count"], "1")
        self.assertGreater(float(rows[0]["next_stimulus_ms"]), float(rows[0]["recognition_ms"]))
        self.assertEqual(rows[-1]["next_stimulus_ms"], "")
        self.assertEqual(json.loads(self.window.writer.meta_path.read_text())["status"], "completed")

    def test_microphone_failure_saves_interrupted_current_trial(self):
        self.start_run()
        self.window.worker.events.put(AudioEvent("error", "synthetic overflow"))
        QTest.qWait(30)
        self.assertEqual(self.window.phase, "finished")
        metadata = json.loads(self.window.writer.meta_path.read_text())
        self.assertEqual(metadata["status"], "error")
        self.assertIn("synthetic overflow", metadata["reason"])
        self.assertTrue(self.window.session.current.interrupted)

    def test_stop_during_countdown_creates_no_phantom_trial(self):
        self.window._start_run()
        QTest.qWait(30)
        self.window._stop_run()
        self.assertEqual(len(self.window.session.records), 0)
        with self.window.writer.path.open(encoding="utf-8-sig", newline="") as file:
            self.assertEqual(list(csv.DictReader(file)), [])


if __name__ == "__main__":
    unittest.main()
