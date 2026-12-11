"""Experiment rules; all timestamps use time.perf_counter(), in seconds."""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Color:
    key: str
    label: str
    hex: str
    aliases: tuple[str, ...]


COLORS = (
    Color("красный", "Красный", "#ff6677", ("красный",)),
    Color("синий", "Синий", "#6eabff", ("синий",)),
    Color("желтый", "Жёлтый", "#f6d85b", ("желтый", "жёлтый")),
    Color("зеленый", "Зелёный", "#5cdb9b", ("зеленый", "зелёный")),
)
COLOR_BY_KEY = {color.key: color for color in COLORS}
CONDITIONS = {
    "congruent": "Совпадающие",
    "incongruent": "Несовпадающие",
    "neutral": "Нейтральные",
}


def normalize(word: str) -> str:
    return word.strip().lower().replace("ё", "е")


@dataclass(frozen=True)
class Stimulus:
    condition: str
    ink: str
    word: Optional[str]

    @property
    def text(self) -> str:
        return COLOR_BY_KEY[self.word].label.upper() if self.word else "XXXX"


def make_plan(counts: dict[str, int], seed: int) -> list[Stimulus]:
    """Balance each condition's color/pair combinations to within one trial."""
    if set(counts) != set(CONDITIONS):
        raise ValueError("Задайте количество для всех трёх типов стимулов.")
    if any(type(n) is not int or not 0 <= n <= 10000 for n in counts.values()):
        raise ValueError("Количество проб должно быть целым числом от 0 до 10000.")
    if not sum(counts.values()):
        raise ValueError("Нужна хотя бы одна проба.")
    rng = random.Random(seed)
    plan = []
    for condition, count in counts.items():
        variants = [
            Stimulus(condition, ink.key, word.key if word else None)
            for ink in COLORS
            for word in ([None] if condition == "neutral" else COLORS)
            if condition == "neutral"
            or ((word.key == ink.key) == (condition == "congruent"))
        ]
        trials = []
        while len(trials) < count:
            rng.shuffle(variants)
            trials.extend(variants[:count - len(trials)])
        plan.extend(trials)
    rng.shuffle(plan)
    return plan


class AudioTimeline:
    """Map Vosk's cumulative sample timeline to actual ADC buffer timestamps.

    Using each buffer separately avoids assuming that an arbitrarily delayed
    callback happened at the time its samples were recorded.
    """

    def __init__(self, sample_rate: float):
        self.rate = sample_rate
        self.starts: list[int] = []
        self.capture_times: list[float] = []
        self.frames = 0
        self.last_capture_end: Optional[float] = None

    def append(self, frames: int, captured_at: float) -> None:
        if frames <= 0 or not math.isfinite(captured_at):
            raise ValueError("Некорректная временная метка аудиобуфера.")
        if self.last_capture_end is not None:
            # A gap means sample indices no longer represent uninterrupted audio.
            if abs(captured_at - self.last_capture_end) > 0.05:
                raise ValueError("Разрыв временной шкалы микрофона более 50 мс.")
        self.starts.append(self.frames)
        self.capture_times.append(captured_at)
        self.frames += frames
        self.last_capture_end = captured_at + frames / self.rate

    def at(self, seconds: float) -> float:
        sample = seconds * self.rate
        if not math.isfinite(sample) or sample < 0 or sample > self.frames + 1:
            raise ValueError("Метка слова выходит за пределы записанного аудио.")
        if not self.starts:
            raise ValueError("Нет аудиобуферов для привязки времени.")
        index = max(0, bisect_right(self.starts, sample) - 1)
        return self.capture_times[index] + (sample - self.starts[index]) / self.rate


@dataclass(frozen=True)
class SpokenWord:
    text: str
    start: float
    end: float
    confidence: Optional[float] = None


@dataclass(frozen=True)
class Recognition:
    text: str
    words: tuple[SpokenWord, ...]
    received_at: float


def decode_result(result: dict, timeline: AudioTimeline, received_at: float) -> Recognition:
    words = tuple(
        SpokenWord(str(item["word"]), timeline.at(float(item["start"])),
                   timeline.at(float(item["end"])), item.get("conf"))
        for item in result.get("result", [])
    )
    return Recognition(str(result.get("text", "")), words, received_at)


@dataclass
class TrialRecord:
    number: int
    stimulus: Stimulus
    presented_at: float
    answer: Optional[SpokenWord] = None
    recognized_at: Optional[float] = None
    transcript: str = ""
    next_presented_at: Optional[float] = None
    ignored: list[dict] = field(default_factory=list)
    interrupted: bool = False

    @property
    def correct(self) -> Optional[bool]:
        return normalize(self.answer.text) == self.stimulus.ink if self.answer else None

    def ms(self, timestamp: Optional[float]) -> Optional[float]:
        return (timestamp - self.presented_at) * 1000 if timestamp is not None else None


class Session:
    def __init__(self, plan: list[Stimulus]):
        self.plan = plan
        self.records: list[TrialRecord] = []

    @property
    def current(self) -> Optional[TrialRecord]:
        return self.records[-1] if self.records else None

    @property
    def next_stimulus(self) -> Optional[Stimulus]:
        return self.plan[len(self.records)] if len(self.records) < len(self.plan) else None

    def present(self, at: float) -> TrialRecord:
        if self.current and self.current.answer is None:
            raise ValueError("Текущая проба ещё не завершена.")
        stimulus = self.next_stimulus
        if stimulus is None:
            raise ValueError("Все стимулы уже предъявлены.")
        if self.current:
            if at < self.current.recognized_at:
                raise ValueError("Следующий стимул предъявлен раньше принятого ответа.")
            self.current.next_presented_at = at
        record = TrialRecord(len(self.records) + 1, stimulus, at)
        self.records.append(record)
        return record

    def accept(self, result: Recognition) -> bool:
        record = self.current
        if record is None or record.answer is not None or record.interrupted:
            return False
        # Consume at most one answer from a final result. Remaining words cannot
        # become responses to a stimulus that did not exist when they were spoken.
        for word in result.words:
            if (normalize(word.text) in COLOR_BY_KEY
                    and all(math.isfinite(t) for t in (word.start, word.end, result.received_at))
                    and record.presented_at <= word.start <= word.end <= result.received_at):
                record.answer = word
                record.recognized_at = result.received_at
                record.transcript = result.text
                return True
        if result.text.strip() and result.received_at >= record.presented_at:
            record.ignored.append({"text": result.text,
                                   "received_ms": record.ms(result.received_at)})
        return False
