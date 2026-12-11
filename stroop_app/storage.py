"""Incremental CSV output, plus a reproducible session manifest."""

from __future__ import annotations

import csv
import json
import platform
import re
import sys
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import __version__
from .core import TrialRecord


FIELDS = (
    "session_id", "participant", "trial", "condition", "stimulus", "expected_color",
    "response", "correct", "status", "onset_ms", "offset_ms", "recognition_ms",
    "next_stimulus_ms", "offset_to_next_ms", "recognition_to_next_ms",
    "stimulus_perf_s", "word_start_perf_s", "word_end_perf_s", "recognition_perf_s",
    "next_stimulus_perf_s", "transcript", "confidence", "ignored_count", "ignored_json",
)


def rounded(value):
    return round(value, 6) if value is not None else ""


class SessionWriter:
    def __init__(self, directory: Path, participant: str, plan, seed: int, audio: dict):
        self.started = datetime.now().astimezone()
        self.session_id = self.started.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        slug = re.sub(r"[^\w-]+", "_", participant, flags=re.UNICODE).strip("_")[:48]
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / (self.session_id + ("_" + slug if slug else "") + ".csv")
        self.meta_path = self.path.with_suffix(".json")
        self.participant = participant
        self.written: set[int] = set()
        self.metadata = {
            "session_id": self.session_id, "participant": participant,
            "started_at": self.started.isoformat(), "status": "running",
            "app_version": __version__, "python": sys.version,
            "platform": platform.platform(), "seed": seed,
            "plan": [asdict(stimulus) for stimulus in plan], "audio": audio,
            "timing": {
                "clock": "time.perf_counter",
                "stimulus": "Qt paintEvent finished drawing; physical display onset not calibrated",
                "word": "Vosk start/end, mapped through PortAudio inputBufferAdcTime",
                "recognition": "perf_counter immediately after Vosk Result()",
                "transition": "first paint of next stimulus, after final recognized color",
            },
        }
        self.file = self.path.open("x", newline="", encoding="utf-8-sig")
        try:
            self.writer = csv.DictWriter(self.file, fieldnames=FIELDS)
            self.writer.writeheader()
            self.file.flush()
            self._save_metadata()
        except Exception:
            self.file.close()
            raise

    def _save_metadata(self):
        temporary = self.meta_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self.metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.meta_path)

    def write(self, record: TrialRecord):
        if record.number in self.written:
            return
        answer = record.answer
        next_at = record.next_presented_at
        self.writer.writerow({
            "session_id": self.session_id, "participant": self.participant,
            "trial": record.number, "condition": record.stimulus.condition,
            "stimulus": record.stimulus.text, "expected_color": record.stimulus.ink,
            "response": answer.text if answer else "", "correct": int(record.correct) if answer else "",
            "status": ("correct" if record.correct else "error") if answer else "interrupted",
            "onset_ms": rounded(record.ms(answer.start)) if answer else "",
            "offset_ms": rounded(record.ms(answer.end)) if answer else "",
            "recognition_ms": rounded(record.ms(record.recognized_at)),
            "next_stimulus_ms": rounded(record.ms(next_at)),
            "offset_to_next_ms": rounded((next_at - answer.end) * 1000) if next_at is not None and answer else "",
            "recognition_to_next_ms": rounded((next_at - record.recognized_at) * 1000) if next_at is not None and answer else "",
            "stimulus_perf_s": rounded(record.presented_at),
            "word_start_perf_s": rounded(answer.start) if answer else "",
            "word_end_perf_s": rounded(answer.end) if answer else "",
            "recognition_perf_s": rounded(record.recognized_at),
            "next_stimulus_perf_s": rounded(next_at), "transcript": record.transcript,
            "confidence": rounded(answer.confidence) if answer else "",
            "ignored_count": len(record.ignored),
            "ignored_json": json.dumps(record.ignored, ensure_ascii=False),
        })
        self.file.flush()
        self.written.add(record.number)

    def close(self, status: str, reason: str = ""):
        if self.file.closed:
            return
        try:
            self.metadata.update(status=status, reason=reason,
                                 ended_at=datetime.now().astimezone().isoformat(),
                                 saved_trials=len(self.written))
            self._save_metadata()
        finally:
            self.file.close()
