"""Jobs: start and stop what the packages offer, and watch the runs."""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from monolith.scheduler import Scheduler
from shared.jobs import JobManager, JobRun

COLUMNS = ("#", "Job", "State", "Progress", "Started", "Elapsed", "Message")


def elapsed_text(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class JobMonitor(QWidget):
    def __init__(self, manager: JobManager, scheduler: Scheduler):
        super().__init__()
        self.manager = manager
        layout = QVBoxLayout(self)
        buttons = QHBoxLayout()
        for job in manager.jobs():
            button = QPushButton(f"Run: {job.label}")
            button.setToolTip(job.id)
            button.clicked.connect(lambda _=False, j=job.id: manager.start(j))
            buttons.addWidget(button)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self._stop)
        buttons.addWidget(self.stop_btn)
        buttons.addStretch()
        layout.addLayout(buttons)
        note = QLabel(scheduler.describe())
        note.setEnabled(False)
        layout.addWidget(note)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)

        manager.changed.connect(lambda _run: self.refresh())
        self.clock = QTimer(self)  # keeps "Elapsed" ticking while something runs
        self.clock.timeout.connect(lambda: self.refresh() if any(r.active for r in manager.runs()) else None)
        self.clock.start(1000)
        self.refresh()

    def selected_run(self) -> JobRun | None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        run_id = self.table.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        return next((r for r in self.manager.runs() if r.id == run_id), None)

    def _stop(self) -> None:
        if (run := self.selected_run()) and run.active:
            self.manager.stop(run)
            return
        for run in self.manager.runs():
            self.manager.stop(run)  # nothing (active) selected: stop everything running

    def refresh(self) -> None:
        keep = (run.id if (run := self.selected_run()) else None)
        runs = self.manager.runs()
        self.table.setRowCount(len(runs))
        for row, run in enumerate(runs):
            progress = f"{run.done}/{run.total}" if run.total else ""
            cells = (str(run.id), run.job.label, run.state, progress, run.started.strftime("%H:%M:%S"),
                     elapsed_text(run.seconds), run.message)
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, run.id)
                self.table.setItem(row, col, item)
            if run.id == keep:
                self.table.selectRow(row)
        self.stop_btn.setEnabled(any(r.active for r in runs))
