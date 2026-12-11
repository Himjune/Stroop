import csv
import io
import json
import tempfile
import unittest
import zipfile
from collections import Counter
from pathlib import Path

from stroop_app.core import (
    AudioTimeline, Recognition, Session, SpokenWord, Stimulus, decode_result, make_plan,
)
from stroop_app.model import MODEL_NAME, checked_members
from stroop_app.storage import SessionWriter


class ProtocolTests(unittest.TestCase):
    def test_plan_counts_pair_balance_and_reproducibility(self):
        counts = {"congruent": 23, "incongruent": 35, "neutral": 9}
        plan = make_plan(counts, 123)
        self.assertEqual(plan, make_plan(counts, 123))
        self.assertEqual(Counter(item.condition for item in plan), counts)
        for condition in counts:
            frequencies = Counter((item.ink, item.word) for item in plan if item.condition == condition)
            self.assertLessEqual(max(frequencies.values()) - min(frequencies.values()), 1)
        for item in plan:
            if item.condition == "congruent":
                self.assertEqual(item.ink, item.word)
            elif item.condition == "incongruent":
                self.assertNotEqual(item.ink, item.word)
            else:
                self.assertIsNone(item.word)
                self.assertEqual(item.text, "XXXX")

    def test_invalid_counts(self):
        for counts in ({"congruent": 0, "incongruent": 0, "neutral": 0},
                       {"congruent": -1, "incongruent": 1, "neutral": 1}):
            with self.assertRaises(ValueError):
                make_plan(counts, 0)

    def setUp(self):
        self.session = Session([Stimulus("neutral", "красный", None)] * 3)
        self.session.present(100)

    def result(self, text, start=100.25, end=100.6, received=101):
        return Recognition(text, (SpokenWord(text, start, end, 0.9),), received)

    def test_unknown_does_not_advance(self):
        for text in ("[unk]", "привет", ""):
            self.assertFalse(self.session.accept(self.result(text)))
        self.assertIsNone(self.session.current.answer)
        self.assertEqual(len(self.session.records), 1)
        self.assertEqual(len(self.session.current.ignored), 2)

    def test_wrong_color_is_accepted_and_all_three_times_are_distinct(self):
        self.assertTrue(self.session.accept(self.result("синий")))
        record = self.session.current
        self.assertFalse(record.correct)
        self.assertEqual(record.ms(record.answer.start), 250)
        self.assertAlmostEqual(record.ms(record.answer.end), 600)
        self.assertEqual(record.ms(record.recognized_at), 1000)
        self.session.present(101.02)
        self.assertAlmostEqual(record.ms(record.next_presented_at), 1020)

    def test_stale_audio_and_repeated_result_cannot_answer_next_trial(self):
        result = self.result("красный")
        self.assertTrue(self.session.accept(result))
        self.assertFalse(self.session.accept(result))
        self.session.present(102)
        self.assertFalse(self.session.accept(result))
        # A word crossing stimulus onset also belongs to the preceding period.
        self.assertFalse(self.session.accept(self.result("красный", 101.9, 102.2, 102.5)))
        self.assertTrue(self.session.accept(self.result("красный", 102.3, 102.7, 103)))

    def test_multiple_words_are_consumed_once_and_yo_is_supported(self):
        self.session = Session([Stimulus("neutral", "желтый", None)] * 2)
        self.session.present(100)
        result = Recognition("[unk] жёлтый синий", (
            SpokenWord("[unk]", 100.1, 100.2), SpokenWord("жёлтый", 100.3, 100.7),
            SpokenWord("синий", 100.8, 101.0)), 101.5)
        self.assertTrue(self.session.accept(result))
        self.assertTrue(self.session.current.correct)
        self.session.present(102)
        self.assertFalse(self.session.accept(result))

    def test_missing_word_times_are_not_replaced_by_recognition_time(self):
        self.assertFalse(self.session.accept(Recognition("красный", (), 101)))
        self.assertIsNone(self.session.current.answer)

    def test_invalid_word_timing_is_rejected(self):
        for start, end, received in [(100.5, 100.3, 101), (100.3, 102, 101),
                                     (float("nan"), 100.6, 101)]:
            self.assertFalse(self.session.accept(self.result("красный", start, end, received)))


class TimingTests(unittest.TestCase):
    def test_sample_times_use_capture_times_and_survive_buffer_boundaries(self):
        timeline = AudioTimeline(1000)
        timeline.append(100, 500)
        timeline.append(100, 500.101)
        self.assertEqual(timeline.at(0), 500)
        self.assertAlmostEqual(timeline.at(0.1), 500.101)
        result = decode_result({"text": "красный", "result": [
            {"word": "красный", "start": 0.05, "end": 0.15, "conf": 0.8}]}, timeline, 501)
        self.assertAlmostEqual(result.words[0].start, 500.05)
        self.assertAlmostEqual(result.words[0].end, 500.151)
        self.assertEqual(result.received_at, 501)

    def test_capture_gaps_and_out_of_range_times_fail_explicitly(self):
        timeline = AudioTimeline(16000)
        timeline.append(1600, 100)
        with self.assertRaises(ValueError):
            timeline.append(1600, 101)
        with self.assertRaises(ValueError):
            timeline.at(1)


class StorageTests(unittest.TestCase):
    def test_csv_transition_timing_last_trial_and_manifest(self):
        plan = [Stimulus("neutral", "красный", None)] * 2
        session = Session(plan)
        session.present(10)
        session.accept(Recognition("синий", (SpokenWord("синий", 10.2, 10.6, 0.9),), 11))
        session.present(11.02)
        session.accept(Recognition("красный", (SpokenWord("красный", 11.4, 11.8),), 12))
        with tempfile.TemporaryDirectory() as directory:
            writer = SessionWriter(Path(directory), "Участник 1", plan, 123, {"sample_rate": 16000})
            writer.write(session.records[0])
            writer.write(session.records[0])  # Idempotent persistence.
            # Rows are visible even before the experiment is closed.
            with writer.path.open(encoding="utf-8-sig", newline="") as file:
                self.assertEqual(len(list(csv.DictReader(file))), 1)
            writer.write(session.records[1])
            writer.close("completed")
            with writer.path.open(encoding="utf-8-sig", newline="") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["correct"], "0")
            self.assertEqual(rows[0]["onset_ms"], "200.0")
            self.assertEqual(rows[0]["next_stimulus_ms"], "1020.0")
            self.assertEqual(rows[0]["offset_to_next_ms"], "420.0")
            self.assertEqual(rows[1]["next_stimulus_ms"], "")
            self.assertEqual(rows[1]["correct"], "1")
            manifest = json.loads(writer.meta_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "completed")
            self.assertEqual(manifest["seed"], 123)
            self.assertEqual(manifest["saved_trials"], 2)

    def test_interrupted_trial_has_no_invented_answer_or_time(self):
        session = Session([Stimulus("neutral", "красный", None)])
        record = session.present(10)
        record.interrupted = True
        with tempfile.TemporaryDirectory() as directory:
            writer = SessionWriter(Path(directory), "", session.plan, 0, {})
            writer.write(record)
            writer.close("interrupted")
            with writer.path.open(encoding="utf-8-sig", newline="") as file:
                row = next(csv.DictReader(file))
            self.assertEqual(row["status"], "interrupted")
            self.assertEqual(row["onset_ms"], "")
            self.assertEqual(row["correct"], "")


class ModelArchiveTests(unittest.TestCase):
    def test_archive_cannot_write_outside_model_directory(self):
        for name in ("../escape", f"{MODEL_NAME}/../../escape", "/absolute", "wrong/model"):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as archive:
                archive.writestr(name, "x")
            with zipfile.ZipFile(data) as archive:
                with self.assertRaises(ValueError):
                    checked_members(archive)


if __name__ == "__main__":
    unittest.main()
