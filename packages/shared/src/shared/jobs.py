"""Runs the jobs packages offer in background threads and keeps a history of the runs.

One manager per process (``manager()``): the monolith's Jobs view and a package's own page
both talk to it, so a run started from one shows up in the other.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication

from shared.plugin import Job, JobContext

log = logging.getLogger("goblin.jobs")
HISTORY = 100
ACTIVE = ("running", "stopping")


@dataclass
class JobRun:
    id: int
    job: Job
    ctx: JobContext
    state: str = "running"  # running, stopping, done, cancelled, failed
    message: str = ""
    done: int = 0
    total: int = 0
    started: datetime = field(default_factory=datetime.now)
    finished: datetime | None = None

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    @property
    def seconds(self) -> float:
        return ((self.finished or datetime.now()) - self.started).total_seconds()


class _Worker(QThread):
    status = Signal(str)

    def __init__(self, run: JobRun, parent: QObject):
        super().__init__(parent)
        self.job_run = run
        run.ctx._on_status = self.status.emit  # emitted from this thread, delivered on the GUI thread
        self.outcome = ("failed", "")

    def run(self) -> None:
        job_run = self.job_run
        try:
            message = job_run.job.run(job_run.ctx) or ""
            self.outcome = ("cancelled" if job_run.ctx.cancel.is_set() else "done", message)
        except Exception as exc:
            log.exception("Job %s failed", job_run.job.id)
            self.outcome = ("failed", f"Error: {exc}")


class JobManager(QObject):
    changed = Signal(object)  # a JobRun whose state, progress or message changed

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._jobs: dict[str, Job] = {}
        self._runs: list[JobRun] = []
        self._workers: dict[int, _Worker] = {}
        self._seq = 0
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._poll)
        if app := QApplication.instance():
            app.aboutToQuit.connect(self.shutdown)

    # -- registry -----------------------------------------------------------------
    def register(self, *jobs: Job) -> None:
        for job in jobs:
            self._jobs[job.id] = job

    def jobs(self) -> list[Job]:
        return list(self._jobs.values())

    def runs(self) -> list[JobRun]:
        """Newest first."""
        return self._runs[::-1]

    def active(self, job_id: str) -> JobRun | None:
        return next((r for r in self._runs if r.job.id == job_id and r.active), None)

    # -- control ------------------------------------------------------------------
    def start(self, job_id: str) -> JobRun | None:
        """Start a job. None if it is unknown or already running (one run per job at a time)."""
        job = self._jobs.get(job_id)
        if job is None or self.active(job_id):
            return None
        self._seq += 1
        run = JobRun(self._seq, job, JobContext())
        worker = _Worker(run, self)
        # Methods of this (GUI-thread) object, never lambdas: a lambda has no thread of its own
        # and would run on the worker thread, touching widgets and timers from there.
        worker.status.connect(self._on_status, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)
        self._runs.append(run)
        self._workers[run.id] = worker
        del self._runs[:-HISTORY]
        log.info("Job %s started (run %d)", job.id, run.id)
        worker.start()
        self._timer.start()
        self.changed.emit(run)
        return run

    def stop(self, run: JobRun) -> None:
        if run.active:
            run.state = "stopping"
            run.ctx.request_cancel()
            self.changed.emit(run)

    def shutdown(self, wait_ms: int = 15_000) -> None:
        for run in self._runs:
            self.stop(run)
        for worker in list(self._workers.values()):
            if not worker.wait(wait_ms):
                worker.terminate()

    # -- internals ----------------------------------------------------------------
    @Slot(str)
    def _on_status(self, text: str) -> None:
        if isinstance(worker := self.sender(), _Worker):
            worker.job_run.message = text
            self.changed.emit(worker.job_run)

    @Slot()
    def _on_finished(self) -> None:
        if isinstance(worker := self.sender(), _Worker):
            self._finish(worker.job_run)

    def _poll(self) -> None:
        running = False
        for run in self._runs:
            if not run.active:
                continue
            running = True
            if run.ctx.progress:
                try:
                    done, total = run.ctx.progress()
                except Exception:
                    continue
                if (done, total) != (run.done, run.total):
                    run.done, run.total = done, total
                    self.changed.emit(run)
        if not running:
            self._timer.stop()

    def _finish(self, run: JobRun) -> None:
        worker = self._workers.pop(run.id, None)
        if worker is None:
            return
        run.state, message = worker.outcome
        run.message = message or run.message
        run.finished = datetime.now()
        if run.ctx.progress:
            try:
                run.done, run.total = run.ctx.progress()
            except Exception:
                pass
        log.info("Job %s %s: %s", run.job.id, run.state, run.message)
        worker.deleteLater()
        self.changed.emit(run)


_manager: JobManager | None = None


def manager() -> JobManager:
    global _manager
    if _manager is None:
        _manager = JobManager()
    return _manager
