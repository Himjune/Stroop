"""Audio capture and recognition stay outside Qt's GUI thread."""

from __future__ import annotations

import json
import locale
import math
import queue
import threading
import time
from array import array
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

from .core import COLORS, AudioTimeline, decode_result
from .model import is_model


@dataclass(frozen=True)
class AudioEvent:
    kind: str
    value: object = None


def input_devices():
    import sounddevice as sd

    devices = []
    apis = sd.query_hostapis()
    for index, device in enumerate(sd.query_devices()):
        if device["max_input_channels"] > 0:
            devices.append((index, f"{device['name']} · {apis[device['hostapi']]['name']}"))
    return devices


def grammar_for(model) -> list[str]:
    grammar = []
    for color in COLORS:
        aliases = [alias for alias in color.aliases if model.vosk_model_find_word(alias) >= 0]
        if not aliases:
            raise ValueError(f"В словаре модели нет цвета «{color.label}».")
        grammar.extend(aliases)
    if model.vosk_model_find_word("[unk]") < 0:
        raise ValueError("Модель не поддерживает [unk]. Выберите рекомендуемую модель.")
    return grammar + ["[unk]"]


class AudioWorker(threading.Thread):
    # Keep one loaded model across microphone checks and sessions.
    _cached_path = None
    _cached_model = None
    _model_lock = threading.Lock()

    def __init__(self, path: Path, device=None):
        super().__init__(name="stroop-recognizer", daemon=True)
        self.path = path.resolve()
        self.device = device
        self.events: queue.Queue[AudioEvent] = queue.Queue()
        self.cancel = threading.Event()
        self.blocks = queue.Queue(maxsize=128)
        self.capture_error = ""

    def stop(self):
        self.cancel.set()

    def emit(self, kind, value=None):
        self.events.put(AudioEvent(kind, value))

    def run(self):
        try:
            self._listen()
        except Exception as error:
            if not self.cancel.is_set():
                self.emit("error", self.capture_error or str(error))
        finally:
            self.emit("stopped")

    def _listen(self):
        # QApplication applies the system locale. Vosk's native JSON formatter
        # follows LC_NUMERIC and otherwise emits decimal commas (e.g. 1,000000).
        # Set it before model loading as well as result serialization; preserve
        # LC_CTYPE/LC_TIME and the other locale categories.
        locale.setlocale(locale.LC_NUMERIC, "C")

        import sounddevice as sd
        from vosk import KaldiRecognizer, Model, SetLogLevel

        if not is_model(self.path):
            raise ValueError("Модель не найдена. Скачайте её или выберите распакованную папку модели.")
        SetLogLevel(-1)
        self.emit("status", "Загружаю модель…")
        with self._model_lock:
            if self.__class__._cached_path != self.path:
                model = Model(str(self.path))
                self.__class__._cached_model = model
                self.__class__._cached_path = self.path
            model = self.__class__._cached_model
        if self.cancel.is_set():
            return
        grammar = grammar_for(model)
        device_info = sd.query_devices(self.device, "input")
        sample_rate = int(device_info["default_samplerate"])
        sd.check_input_settings(device=self.device, channels=1, dtype="int16", samplerate=sample_rate)
        recognizer = KaldiRecognizer(model, sample_rate, json.dumps(grammar, ensure_ascii=False))
        recognizer.SetWords(True)
        # 0.3.45 uses the model's endpoint rules; never accept unstable partials.
        timeline = AudioTimeline(sample_rate)

        def callback(indata, frames, timestamp, status):
            if status:
                self.capture_error = f"Сбой аудиопотока: {status}. Сеанс остановлен."
                raise sd.CallbackAbort
            try:
                self.blocks.put_nowait((bytes(indata), frames,
                                        float(timestamp.inputBufferAdcTime),
                                        float(timestamp.currentTime)))
            except queue.Full:
                self.capture_error = "Переполнена очередь аудио. Сеанс остановлен."
                raise sd.CallbackAbort

        self.emit("status", "Открываю микрофон…")
        with sd.RawInputStream(device=self.device, samplerate=sample_rate,
                               channels=1, dtype="int16", blocksize=0,
                               latency="low", callback=callback) as stream:
            # PortAudio and perf_counter may have different epochs. Bracket reads
            # and select the shortest interval to estimate their clock offset.
            readings = []
            for _ in range(8):
                before = time.perf_counter()
                stream_time = stream.time
                after = time.perf_counter()
                readings.append((after - before, (before + after) / 2 - stream_time))
            uncertainty, clock_offset = min(readings)
            self.emit("ready", {
                "model": str(self.path), "grammar": grammar,
                "device": device_info["name"], "sample_rate": sample_rate,
                "input_latency_s": stream.latency,
                "clock_sync_half_interval_s": uncertainty / 2,
                "sounddevice_version": version("sounddevice"), "vosk_version": version("vosk"),
                "numeric_locale": locale.setlocale(locale.LC_NUMERIC),
                "endpoint": "model default; transition on final Result()",
            })
            last_meter = last_partial = 0.0
            while not self.cancel.is_set():
                if self.capture_error:
                    raise RuntimeError(self.capture_error)
                try:
                    data, frames, adc_time, callback_time = self.blocks.get(timeout=0.1)
                except queue.Empty:
                    if not stream.active:
                        raise RuntimeError("Поток микрофона неожиданно остановился.")
                    continue
                if (not math.isfinite(adc_time) or not math.isfinite(callback_time)
                        or not -0.01 <= callback_time - adc_time < 10):
                    raise RuntimeError("Микрофон не предоставляет корректные временные метки ADC.")
                timeline.append(frames, adc_time + clock_offset)
                complete = recognizer.AcceptWaveform(data)
                if complete:
                    raw = recognizer.Result()
                    received_at = time.perf_counter()
                    self.emit("result", decode_result(json.loads(raw), timeline, received_at))
                now = time.perf_counter()
                if now - last_meter >= 0.05:
                    samples = array("h", data)
                    rms = math.sqrt(sum(x * x for x in samples) / max(1, len(samples))) / 32768
                    db = 20 * math.log10(max(rms, 1e-6))
                    self.emit("level", max(0, min(100, round((db + 60) / 60 * 100))))
                    last_meter = now
                if not complete and now - last_partial >= 0.1:
                    self.emit("partial", json.loads(recognizer.PartialResult()).get("partial", ""))
                    last_partial = now
