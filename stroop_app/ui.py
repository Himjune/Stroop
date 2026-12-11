"""Native Qt interface. No browser or speech service is involved."""

from __future__ import annotations

import queue
import random
import statistics
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .audio import AudioWorker, input_devices
from .core import COLORS, COLOR_BY_KEY, CONDITIONS, Session, Stimulus, make_plan
from .model import DEFAULT_MODEL, ROOT, download_model, is_model
from .qt_bootstrap import prepare_qt_plugins
from .storage import SessionWriter


STYLE = """
QMainWindow, QWidget#page { background: #f6f7fb; color: #242637; }
QWidget { font-size: 14px; }
QLabel { color: #242637; }
QLabel#title { font-size: 36px; font-weight: 700; }
QLabel#heading { font-size: 21px; font-weight: 650; }
QLabel#muted { color: #656b80; }
QLabel#brand { font-size: 12px; font-weight: 700; color: #7663a9; }
QFrame#card { background: white; border: 1px solid #e0e3ed; border-radius: 18px; }
QLineEdit, QComboBox, QSpinBox {
    background: white; color: #242637; border: 1px solid #d6dae7;
    border-radius: 8px; padding: 9px; min-height: 22px;
    selection-background-color: #7256bc;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border-color: #8062bf; }
QSpinBox { min-width: 90px; }
QPushButton { background: #eeedf5; color: #433c5b; border: 0;
    border-radius: 8px; padding: 11px 16px; font-weight: 600; }
QPushButton:hover { background: #e2ddf0; }
QPushButton:pressed { background: #d7ceec; }
QPushButton:disabled { background: #eeeef2; color: #979baa; }
QPushButton#primary { background: #6248a3; color: white; min-height: 27px; }
QPushButton#primary:hover { background: #533a91; }
QPushButton#primary:disabled { background: #b7adcc; }
QPushButton#quiet { background: transparent; color: #70647f; }
QProgressBar { background: #e9e9f1; border: none; border-radius: 4px; height: 7px; }
QProgressBar::chunk { background: #9075c8; border-radius: 4px; }
QTableWidget { background: white; color: #242637; border: 1px solid #e0e3ed;
    border-radius: 8px; gridline-color: #eef0f5; alternate-background-color: #f8f6fc;
    selection-background-color: #e8e1f4;
    selection-color: #242637; }
QHeaderView::section { background: #f0edf7; color: #5e526f;
    border: none; padding: 10px 8px; font-weight: 600; }
QScrollArea { border: none; background: transparent; }
QCheckBox { color: #49435b; spacing: 8px; }
"""


def label(text, kind=None, wrap=False):
    widget = QLabel(text)
    if kind:
        widget.setObjectName(kind)
    widget.setWordWrap(wrap)
    return widget


def button(text, callback, kind=None):
    widget = QPushButton(text)
    if kind:
        widget.setObjectName(kind)
    widget.clicked.connect(callback)
    return widget


def card():
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(25, 23, 25, 23)
    layout.setSpacing(15)
    return frame, layout


class StimulusCanvas(QWidget):
    presented = Signal(int, float)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(420, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.text = ""
        self.ink = "#d2c8e7"
        self.number = 0
        self.pending = False
        self.is_stimulus = False

    def message(self, text):
        self.text, self.ink = text, "#d2c8e7"
        self.pending = self.is_stimulus = False
        self.update()

    def show_stimulus(self, stimulus: Stimulus, number: int):
        self.text = stimulus.text
        self.ink = COLOR_BY_KEY[stimulus.ink].hex
        self.number = number
        self.pending = self.is_stimulus = True
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#181b2a"))
        painter.drawRoundedRect(self.rect(), 18, 18)
        font = QFont("Arial")
        size = min(self.width() / max(len(self.text), 4) * 1.15, self.height() * 0.26, 110)
        font.setPixelSize(max(24, int(size if self.is_stimulus else min(size, 64))))
        font.setBold(self.is_stimulus)
        painter.setFont(font)
        painter.setPen(QColor(self.ink))
        painter.drawText(self.rect().adjusted(20, 20, -20, -20), Qt.AlignmentFlag.AlignCenter, self.text)
        painter.end()
        if self.pending:
            self.pending = False
            # Timestamp drawing once, not every repaint or resize. The queued
            # connection lets paintEvent return before CSV work is performed.
            self.presented.emit(self.number, time.perf_counter())


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Струп · голосовой тест")
        self.resize(1120, 850)
        self.setMinimumSize(900, 650)
        self.worker = None
        self.retired = []
        self.pending_audio = None
        self.mode = "idle"
        self.phase = "idle"
        self.session = None
        self.writer = None
        self.audio_info = {}
        self.pending_results = []
        self.closing = False
        self.download_thread = None
        self.download_cancel = threading.Event()
        self.download_events = queue.Queue()
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self._setup_page()
        self._run_page()
        self._results_page()
        self.countdown_timer = QTimer(self)
        self.countdown_timer.setInterval(1000)
        self.countdown_timer.timeout.connect(self._countdown_tick)
        self.poll_timer = QTimer(self)
        self.poll_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.poll_timer.setInterval(8)
        self.poll_timer.timeout.connect(self._poll)
        self.poll_timer.start()
        self.escape = QShortcut(QKeySequence("Esc"), self)
        self.escape.activated.connect(self._escape)
        self.fullscreen_key = QShortcut(QKeySequence("F11"), self)
        self.fullscreen_key.activated.connect(self._toggle_fullscreen)
        self._refresh_devices()

    def _page(self):
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(32, 24, 32, 24)
        layout.setSpacing(20)
        return page, layout

    def _setup_page(self):
        page, layout = self._page()
        layout.addWidget(label("ЛАБОРАТОРИЯ ВНИМАНИЯ  /  ЛОКАЛЬНЫЙ ТЕСТ", "brand"))
        layout.addWidget(label("Голосовой тест Струпа", "title"))
        layout.addWidget(label("Называйте цвет букв. Распознавание работает на вашем компьютере.", "muted", True))
        columns = QHBoxLayout()
        columns.setSpacing(22)
        settings, form = card()
        form.addWidget(label("Настройка сеанса", "heading"))
        form.addWidget(label("Участник"))
        self.participant = QLineEdit()
        self.participant.setPlaceholderText("Имя или код участника")
        self.participant.setMaxLength(120)
        form.addWidget(self.participant)
        form.addWidget(label("Количество проб каждого типа"))
        counts = QGridLayout()
        self.counts = {}
        for row, (key, title) in enumerate(CONDITIONS.items()):
            counts.addWidget(label(title), row, 0)
            spin = QSpinBox()
            spin.setRange(0, 10000)
            spin.setValue(24)
            spin.valueChanged.connect(self._update_total)
            counts.addWidget(spin, row, 1)
            self.counts[key] = spin
        form.addLayout(counts)
        self.total_label = label("72 пробы · случайный порядок", "muted")
        form.addWidget(self.total_label)
        self.fullscreen = QCheckBox("Полноэкранный режим во время теста")
        form.addWidget(self.fullscreen)
        self.output = QLineEdit(str(ROOT / "results"))
        form.addWidget(label("Папка результатов"))
        output_row = QHBoxLayout()
        output_row.addWidget(self.output)
        output_row.addWidget(button("…", self._choose_output))
        form.addLayout(output_row)
        form.addStretch(1)
        self.start_button = button("Начать тест →", self._start_run, "primary")
        form.addWidget(self.start_button)
        columns.addWidget(settings, 1)

        hardware, right = card()
        right.addWidget(label("Микрофон и модель", "heading"))
        device_row = QHBoxLayout()
        self.devices = QComboBox()
        self.devices.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.devices.setMinimumWidth(140)
        device_row.addWidget(self.devices, 1)
        self.refresh_button = button("Обновить", self._refresh_devices)
        device_row.addWidget(self.refresh_button)
        right.addLayout(device_row)
        self.model_path = QLineEdit(str(DEFAULT_MODEL))
        right.addWidget(label("Папка распакованной модели Vosk"))
        model_row = QHBoxLayout()
        model_row.addWidget(self.model_path)
        self.browse_model = button("…", self._choose_model)
        model_row.addWidget(self.browse_model)
        right.addLayout(model_row)
        right.addWidget(label("Русская компактная модель · vosk-model-small-ru-0.22", "muted", True))
        model_actions = QHBoxLayout()
        self.download_button = button("Скачать модель · 45 МБ", self._download)
        self.check_button = button("Проверить микрофон", self._preview)
        model_actions.addWidget(self.download_button)
        model_actions.addWidget(self.check_button)
        right.addLayout(model_actions)
        self.download_progress = QProgressBar()
        self.download_progress.setTextVisible(False)
        self.download_progress.hide()
        right.addWidget(self.download_progress)
        self.level = QProgressBar()
        self.level.setRange(0, 100)
        self.level.setTextVisible(False)
        right.addWidget(label("Уровень микрофона", "muted"))
        right.addWidget(self.level)
        self.caption = label("Произнесите название одного из четырёх цветов.", "muted", True)
        right.addWidget(self.caption)
        self.setup_status = label(
            "Модель готова. Можно проверить микрофон." if is_model(DEFAULT_MODEL)
            else "Перед первым запуском скачайте модель. Затем интернет не требуется.", "muted", True)
        self.setup_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        right.addWidget(self.setup_status)
        right.addStretch(1)
        right.addWidget(label("Как отвечать", "heading"))
        instructions = label(
            "Называйте только цвет букв: красный, синий, жёлтый или зелёный. "
            "Для XXXX также назовите цвет.\n\n"
            "Любое распознанное название цвета завершает пробу, даже если ответ неверный. "
            "Если в результате распознавания нет цвета, стимул остаётся прежним. "
            "Говорите по одному слову и дожидайтесь следующего стимула.", "muted", True)
        right.addWidget(instructions)
        swatches = QHBoxLayout()
        for color in COLORS:
            swatch = label("● " + color.label)
            swatch.setStyleSheet(f"color: {color.hex}; background: #181b2a; padding: 8px; border-radius: 6px;")
            swatches.addWidget(swatch)
        right.addLayout(swatches)
        columns.addWidget(hardware, 1)
        layout.addLayout(columns, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.setup_page = scroll
        self.stack.addWidget(scroll)

    def _run_page(self):
        page, layout = self._page()
        header = QHBoxLayout()
        header.addWidget(label("НАЗЫВАЙТЕ ЦВЕТ БУКВ", "brand"))
        header.addStretch(1)
        self.progress_label = label("Подготовка", "muted")
        header.addWidget(self.progress_label)
        header.addWidget(button("Остановить · Esc", self._stop_run, "quiet"))
        layout.addLayout(header)
        self.canvas = StimulusCanvas()
        self.canvas.presented.connect(self._presented, Qt.ConnectionType.QueuedConnection)
        layout.addWidget(self.canvas, 1)
        self.run_progress = QProgressBar()
        self.run_progress.setTextVisible(False)
        layout.addWidget(self.run_progress)
        footer = QHBoxLayout()
        self.run_status = label("Подключение микрофона…", "muted")
        footer.addWidget(self.run_status, 1)
        self.run_level = QProgressBar()
        self.run_level.setTextVisible(False)
        self.run_level.setFixedWidth(100)
        footer.addWidget(self.run_level)
        footer.addWidget(label("F11 · полный экран", "muted"))
        layout.addLayout(footer)
        self.run_page = page
        self.stack.addWidget(page)

    def _results_page(self):
        page, layout = self._page()
        layout.addWidget(label("РЕЗУЛЬТАТЫ СЕАНСА", "brand"))
        self.result_title = label("Сеанс завершён", "title")
        layout.addWidget(self.result_title)
        self.summary = label("", "heading", True)
        layout.addWidget(self.summary)
        self.result_message = label("", "muted", True)
        self.result_message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.result_message)
        self.result_table = QTableWidget(0, 10)
        self.result_table.setHorizontalHeaderLabels([
            "№", "Тип", "Стимул", "Цвет букв", "Ответ", "Верно",
            "Начало, мс", "Конец, мс", "Результат, мс", "Следующий, мс",
        ])
        self.result_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.result_table.setAlternatingRowColors(True)
        self.result_table.verticalHeader().hide()
        self.result_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.result_table, 1)
        layout.addWidget(label("Среднее и медиана рассчитаны по началу слова в правильных ответах. "
                               "Времена — относительно отрисовки соответствующего стимула.", "muted", True))
        actions = QHBoxLayout()
        actions.addWidget(button("← Новый сеанс", self._new_session))
        actions.addStretch(1)
        self.folder_button = button("Открыть папку результатов", self._open_output, "primary")
        actions.addWidget(self.folder_button)
        layout.addLayout(actions)
        self.results_page = page
        self.stack.addWidget(page)

    def _update_total(self):
        if hasattr(self, "total_label"):
            self.total_label.setText(f"{sum(spin.value() for spin in self.counts.values())} проб · случайный порядок")

    def _refresh_devices(self):
        previous = self.devices.currentData()
        self.devices.clear()
        self.devices.addItem("Системный микрофон по умолчанию", None)
        try:
            for index, name in input_devices():
                self.devices.addItem(name, index)
            match = self.devices.findData(previous)
            self.devices.setCurrentIndex(max(0, match))
        except Exception as error:
            self.setup_status.setText(f"Не удалось получить список микрофонов: {error}")

    def _choose_model(self):
        path = QFileDialog.getExistingDirectory(self, "Папка распакованной модели", self.model_path.text())
        if path:
            self.model_path.setText(path)

    def _choose_output(self):
        path = QFileDialog.getExistingDirectory(self, "Папка результатов", self.output.text())
        if path:
            self.output.setText(path)

    def _lock_hardware(self, locked):
        for widget in (self.devices, self.refresh_button, self.model_path, self.browse_model):
            widget.setEnabled(not locked)
        self.download_button.setEnabled(not locked and not self.download_thread)

    def _preview(self):
        if self.mode == "preview":
            self._stop_audio()
            self.mode = "idle"
            self.setup_status.setText("Проверка остановлена.")
            return
        self._begin_audio("preview")

    def _begin_audio(self, mode):
        path = Path(self.model_path.text().strip()).expanduser()
        if not is_model(path):
            self.setup_status.setText("Модель не найдена. Скачайте её или выберите распакованную папку модели.")
            return False
        self._stop_audio()
        self.mode = mode
        self.pending_audio = (mode, path, self.devices.currentData())
        self._lock_hardware(True)
        self.check_button.setText("Остановить проверку" if mode == "preview" else "Проверить микрофон")
        self.setup_status.setText("Подключаю микрофон…")
        return True

    def _stop_audio(self):
        self.pending_audio = None
        if self.worker:
            self.worker.stop()
            self.retired.append(self.worker)
            self.worker = None
        self._lock_hardware(False)
        self.check_button.setText("Проверить микрофон")
        self.level.setValue(0)
        self.run_level.setValue(0)

    def _start_run(self):
        self.seed = random.SystemRandom().randrange(2**32)
        try:
            self.plan = make_plan({key: spin.value() for key, spin in self.counts.items()}, self.seed)
            if not self.output.text().strip():
                raise ValueError("Укажите папку результатов.")
        except ValueError as error:
            self.setup_status.setText(str(error))
            return
        if not self._begin_audio("run"):
            return
        self.session = Session(self.plan)
        self.writer = None
        self.phase = "connecting"
        self.pending_results.clear()
        self.canvas.message("Подключаю микрофон…")
        self.progress_label.setText(f"0 / {len(self.plan)}")
        self.run_progress.setRange(0, len(self.plan))
        self.run_progress.setValue(0)
        self.stack.setCurrentWidget(self.run_page)
        if self.fullscreen.isChecked():
            self.showFullScreen()

    def _ready(self, info):
        self.audio_info = info
        if self.mode == "preview":
            self.setup_status.setText("Микрофон слушает. Произнесите цвет или постороннее слово для проверки.")
            return
        if self.mode != "run":
            return
        try:
            self.writer = SessionWriter(Path(self.output.text().strip()).expanduser(),
                                        self.participant.text().strip(), self.plan, self.seed, info)
        except (OSError, ValueError) as error:
            self._finish("error", f"Не удалось создать файл результатов: {error}")
            return
        self.phase = "countdown"
        self.countdown = 3
        self.canvas.message("3")
        self.run_status.setText("Приготовьтесь. Называйте цвет букв.")
        self.countdown_timer.start()

    def _countdown_tick(self):
        if self.mode != "run" or self.phase != "countdown":
            self.countdown_timer.stop()
            return
        self.countdown -= 1
        if self.countdown > 0:
            self.canvas.message(str(self.countdown))
        else:
            self.countdown_timer.stop()
            self._next_stimulus()

    def _next_stimulus(self):
        stimulus = self.session.next_stimulus
        if stimulus is None:
            self._finish("completed")
            return
        self.phase = "presenting"
        self.pending_index = len(self.session.records) + 1
        self.canvas.show_stimulus(stimulus, self.pending_index)

    def _presented(self, number, at):
        if self.mode != "run" or self.phase != "presenting" or number != self.pending_index:
            return
        previous = self.session.current
        self.session.present(at)
        self.phase = "waiting"
        self.progress_label.setText(f"{number} / {len(self.plan)}")
        self.run_progress.setValue(number - 1)
        self.run_status.setText("Микрофон слушает · назовите цвет букв")
        try:
            if previous:
                self.writer.write(previous)
        except OSError as error:
            self._finish("error", f"Не удалось сохранить результаты: {error}")
            return
        pending, self.pending_results = self.pending_results, []
        for result in pending:
            self._handle_result(result)

    def _handle_result(self, result):
        if self.mode == "preview":
            self.caption.setText(result.text or "Тишина / слово не распознано")
            return
        if self.mode != "run":
            return
        if self.phase == "presenting":
            self.pending_results.append(result)
        elif self.phase == "waiting" and self.session.accept(result):
            self._next_stimulus()

    def _poll(self):
        self.retired = [worker for worker in self.retired if worker.is_alive()]
        if self.pending_audio and not self.retired:
            mode, path, device = self.pending_audio
            self.pending_audio = None
            self.worker = AudioWorker(path, device)
            self.worker.start()
        worker = self.worker
        if worker:
            # Keep each GUI turn bounded; all finals are retained in the queue.
            for _ in range(100):
                if self.worker is not worker:
                    break
                try:
                    event = worker.events.get_nowait()
                except queue.Empty:
                    break
                if event.kind == "ready":
                    self._ready(event.value)
                elif event.kind == "level":
                    self.level.setValue(event.value)
                    self.run_level.setValue(event.value)
                elif event.kind == "partial" and self.mode == "preview":
                    if event.value:
                        self.caption.setText("… " + event.value)
                elif event.kind == "result":
                    self._handle_result(event.value)
                elif event.kind == "status":
                    self.setup_status.setText(event.value)
                    self.run_status.setText(event.value)
                elif event.kind == "error":
                    if self.mode == "run":
                        self._finish("error", event.value)
                    else:
                        self._stop_audio()
                        self.mode = "idle"
                        self.setup_status.setText("Ошибка микрофона / модели: " + event.value)
                elif event.kind == "stopped" and self.worker is worker:
                    if self.mode == "run":
                        self._finish("error", "Распознавание неожиданно остановилось.")
                    else:
                        self._stop_audio()
                        self.mode = "idle"
        self._poll_download()
        if self.closing and not self.retired and not (self.download_thread and self.download_thread.is_alive()):
            self.close()

    def _escape(self):
        if self.mode == "run":
            self._stop_run()
        elif self.mode == "preview":
            self._preview()
        elif self.isFullScreen():
            self.showNormal()

    def _toggle_fullscreen(self):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def _stop_run(self):
        if self.mode == "run":
            self._finish("interrupted", "Остановлено пользователем.")

    def _finish(self, status, reason=""):
        self.countdown_timer.stop()
        self._stop_audio()
        self.mode = "idle"
        self.phase = "finished"
        self.pending_results.clear()
        if self.session and self.session.current and self.session.current.answer is None:
            self.session.current.interrupted = True
        save_error = ""
        if self.writer:
            try:
                for record in self.session.records:
                    self.writer.write(record)
            except OSError as error:
                save_error = f"Ошибка сохранения CSV: {error}"
                status = "error"
            try:
                self.writer.close(status, reason or save_error)
            except OSError as error:
                save_error += f" Ошибка сохранения описания сеанса: {error}"
                status = "error"
        if self.isFullScreen():
            self.showNormal()
        self._show_results(status, " ".join(part for part in (reason, save_error) if part))

    def _show_results(self, status, reason):
        records = self.session.records if self.session else []
        answers = [record for record in records if record.answer]
        correct = [record for record in answers if record.correct]
        times = [record.ms(record.answer.start) for record in correct]
        accuracy = len(correct) / len(answers) * 100 if answers else 0
        summary = f"Ответов: {len(answers)} / {len(self.plan)}   ·   Точность: {accuracy:.1f}%"
        if times:
            summary += f"   ·   Среднее: {statistics.mean(times):.0f} мс   ·   Медиана: {statistics.median(times):.0f} мс"
        self.summary.setText(summary)
        self.result_title.setText("Сеанс завершён" if status == "completed" else "Сеанс остановлен")
        path = str(self.writer.path) if self.writer else "Файл результатов не создан."
        self.result_message.setText((reason + "\n" if reason else "") + path)
        self.folder_button.setEnabled(self.writer is not None)
        self.result_table.setRowCount(len(records))
        for row, record in enumerate(records):
            answer = record.answer
            values = [record.number, CONDITIONS[record.stimulus.condition], record.stimulus.text,
                      COLOR_BY_KEY[record.stimulus.ink].label, answer.text if answer else "—",
                      ("Да" if record.correct else "Нет") if answer else "Прервано",
                      record.ms(answer.start) if answer else None,
                      record.ms(answer.end) if answer else None,
                      record.ms(record.recognized_at), record.ms(record.next_presented_at)]
            for col, value in enumerate(values):
                text = "—" if value is None else f"{value:.1f}" if isinstance(value, float) else str(value)
                item = QTableWidgetItem(text)
                self.result_table.setItem(row, col, item)
        self.stack.setCurrentWidget(self.results_page)

    def _new_session(self):
        self.stack.setCurrentWidget(self.setup_page)
        self.setup_status.setText("Можно начать новый сеанс.")

    def _open_output(self):
        if self.writer:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.writer.path.parent.resolve())))

    def _download(self):
        if self.download_thread:
            return
        self.download_cancel.clear()
        self.download_button.setEnabled(False)
        self.download_progress.show()
        self.download_progress.setRange(0, 100)
        self.download_progress.setValue(0)
        self.setup_status.setText("Скачиваю модель с alphacephei.com…")

        def progress(received, total):
            if self.download_cancel.is_set():
                raise InterruptedError("Загрузка отменена.")
            self.download_events.put(("progress", round(received / total * 100) if total else -1))

        def run():
            try:
                path = download_model(progress=progress)
                self.download_events.put(("done", str(path)))
            except Exception as error:
                self.download_events.put(("error", str(error)))

        self.download_thread = threading.Thread(target=run, name="stroop-model-download", daemon=True)
        self.download_thread.start()

    def _poll_download(self):
        while True:
            try:
                kind, value = self.download_events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                self.download_progress.setRange(0, 0 if value < 0 else 100)
                self.download_progress.setValue(max(0, value))
            else:
                self.download_progress.hide()
                if kind == "done":
                    self.model_path.setText(value)
                    self.setup_status.setText("Модель скачана. Проверьте микрофон перед тестом.")
                else:
                    self.setup_status.setText("Не удалось скачать модель: " + value)
        if self.download_thread and not self.download_thread.is_alive():
            self.download_thread = None
            self.download_button.setEnabled(self.mode == "idle")

    def closeEvent(self, event):
        if not self.closing:
            self.closing = True
            self.download_cancel.set()
            if self.mode == "run":
                self._finish("interrupted", "Окно приложения закрыто.")
            else:
                self._stop_audio()
        self.retired = [worker for worker in self.retired if worker.is_alive()]
        if self.retired or (self.download_thread and self.download_thread.is_alive()):
            event.ignore()
            self.setWindowTitle("Завершаю работу…")
        else:
            event.accept()


def main():
    try:
        prepare_qt_plugins()
    except (OSError, RuntimeError) as error:
        print(f"Не удалось подготовить плагины Qt: {error}\n"
              "Проверьте права на файлы PySide6 в .venv.", file=sys.stderr)
        raise SystemExit(1)
    app = QApplication(sys.argv)
    app.setApplicationName("Stroop")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = Window()
    window.show()
    sys.exit(app.exec())
