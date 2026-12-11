import json
import locale
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from stroop_app.audio import AudioWorker


class AudioWorkerTests(unittest.TestCase):
    def run_capture(self, status="", adc_time=1000.0, native_json=False):
        worker = AudioWorker(Path("synthetic-model"))

        class FakeAbort(Exception):
            pass

        class FakeModel:
            def __init__(self, path):
                pass

            def vosk_model_find_word(self, word):
                return 1

        class FakeRecognizer:
            def __init__(self, *args):
                self.words_enabled = False

            def SetWords(self, enabled):
                self.words_enabled = enabled

            def AcceptWaveform(self, data):
                worker.stop()  # Finish after one input buffer.
                return True

            def Result(self):
                if not self.words_enabled:
                    raise AssertionError("Word timing must be enabled")
                if native_json:
                    # Reproduce Vosk's locale-sensitive native number formatter.
                    return ('{\n  "result" : [{\n      "conf" : '
                            + locale.format_string("%.6f", 0.8)
                            + ',\n      "end" : ' + locale.format_string("%.6f", 0.005)
                            + ',\n      "start" : ' + locale.format_string("%.6f", 0.0)
                            + ',\n      "word" : "синий"\n    }],\n  "text" : "синий"\n}')
                return json.dumps({"text": "синий", "result": [
                    {"word": "синий", "start": 0, "end": 0.005, "conf": 0.8}]})

        class FakeStream:
            active = True
            latency = 0.01
            time = 1000.01

            def __init__(self, **kwargs):
                self.callback = kwargs["callback"]

            def __enter__(self):
                try:
                    self.callback(b"\0" * 320, 160, types.SimpleNamespace(
                        inputBufferAdcTime=adc_time, currentTime=1000.01), status)
                except FakeAbort:
                    self.active = False
                return self

            def __exit__(self, *args):
                self.active = False

        sounddevice = types.SimpleNamespace(
            query_devices=lambda *args: {"default_samplerate": 16000, "name": "synthetic"},
            check_input_settings=lambda **kwargs: None,
            RawInputStream=FakeStream, CallbackAbort=FakeAbort,
        )
        vosk = types.SimpleNamespace(Model=FakeModel, KaldiRecognizer=FakeRecognizer,
                                     SetLogLevel=lambda level: None)
        with patch.dict("sys.modules", sounddevice=sounddevice, vosk=vosk), \
                patch("stroop_app.audio.is_model", return_value=True), \
                patch("stroop_app.audio.version", return_value="synthetic"), \
                patch.object(AudioWorker, "_cached_path", None), \
                patch.object(AudioWorker, "_cached_model", None):
            worker.run()
        return list(worker.events.queue)

    def test_final_result_has_adc_based_word_times(self):
        events = self.run_capture()
        result = next(event.value for event in events if event.kind == "result")
        self.assertEqual(result.text, "синий")
        self.assertAlmostEqual(result.words[0].end - result.words[0].start, 0.005)
        self.assertLessEqual(result.words[0].end, result.received_at)
        self.assertFalse(any(event.kind == "error" for event in events))
        self.assertEqual(events[-1].kind, "stopped")

    def test_input_overflow_is_fatal(self):
        events = self.run_capture(status="input overflow")
        errors = [event.value for event in events if event.kind == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("input overflow", errors[0])
        self.assertFalse(any(event.kind == "result" for event in events))

    def test_invalid_adc_timestamp_is_fatal(self):
        events = self.run_capture(adc_time=float("nan"))
        self.assertTrue(any(event.kind == "error" and "ADC" in event.value for event in events))
        self.assertFalse(any(event.kind == "result" for event in events))

    def test_native_json_recovers_from_russian_numeric_locale(self):
        previous = locale.setlocale(locale.LC_NUMERIC)
        other_categories = {category: locale.setlocale(category)
                            for category in (locale.LC_CTYPE, locale.LC_TIME)}
        try:
            for name in ("ru_RU.UTF-8", "Russian_Russia.1251"):
                try:
                    locale.setlocale(locale.LC_NUMERIC, name)
                    break
                except locale.Error:
                    continue
            else:
                self.skipTest("Russian numeric locale is unavailable")
            self.assertEqual(locale.localeconv()["decimal_point"], ",")
            events = self.run_capture(native_json=True)
            result = next(event.value for event in events if event.kind == "result")
            self.assertEqual(result.text, "синий")
            self.assertEqual(result.words[0].confidence, 0.8)
            self.assertAlmostEqual(result.words[0].end - result.words[0].start, 0.005)
            self.assertFalse(any(event.kind == "error" for event in events))
            ready = next(event.value for event in events if event.kind == "ready")
            self.assertEqual(ready["numeric_locale"], "C")
            for category, value in other_categories.items():
                self.assertEqual(locale.setlocale(category), value)
        finally:
            locale.setlocale(locale.LC_NUMERIC, previous)


if __name__ == "__main__":
    unittest.main()
