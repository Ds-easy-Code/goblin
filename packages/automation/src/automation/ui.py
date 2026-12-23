"""The Automation page: buttons for the two jobs, a progress bar and the last message."""

from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget

from shared import jobs, shortcuts

from .jobs import DOWNLOAD, FETCH, JOBS


class Page(QWidget):
    def __init__(self):
        super().__init__()
        self.jobs = jobs.manager()
        self.jobs.register(*JOBS)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Automation"))
        row = QHBoxLayout()
        self.fetch_btn = QPushButton(FETCH.label)
        self.download_btn = QPushButton(DOWNLOAD.label)
        self.stop_btn = QPushButton("Stop")
        self.fetch_btn.clicked.connect(lambda: self.jobs.start(FETCH.id))
        self.download_btn.clicked.connect(lambda: self.jobs.start(DOWNLOAD.id))
        self.stop_btn.clicked.connect(self._stop)
        for button in (self.fetch_btn, self.download_btn, self.stop_btn):
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.bar = QProgressBar()
        self.status = QLabel("Ready")
        layout.addWidget(self.bar)
        layout.addWidget(self.status)
        layout.addStretch()
        buttons = {"fetch": self.fetch_btn, "download": self.download_btn, "stop": self.stop_btn}
        shortcuts.bind(self, "automation", {a: b.click for a, b in buttons.items()},
                       tips={a: (b, b.text()) for a, b in buttons.items()})
        self.jobs.changed.connect(self._changed)
        self._busy()

    def _current(self):
        return self.jobs.active(FETCH.id) or self.jobs.active(DOWNLOAD.id)

    def _busy(self) -> None:
        busy = self._current() is not None
        self.fetch_btn.setEnabled(not busy)
        self.download_btn.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)

    def _stop(self) -> None:
        if run := self._current():
            self.jobs.stop(run)

    def _changed(self, run) -> None:
        if run.job.id not in (FETCH.id, DOWNLOAD.id):
            return
        self.bar.setRange(0, max(1, run.total))
        self.bar.setValue(run.done)
        self.status.setText(run.message or "Working…")
        self._busy()
