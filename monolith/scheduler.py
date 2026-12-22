"""Starts jobs on a timer. Configure in .env:  GOBLIN_SCHEDULE=automation.fetch=60,automation.download=180

Each entry is ``<job id>=<minutes>``. A job that is still running when its timer fires is skipped.
"""

import logging

from PySide6.QtCore import QObject, QTimer

from shared import config
from shared.jobs import JobManager

log = logging.getLogger("goblin.scheduler")


def parse_schedule(raw: str) -> dict[str, int]:
    """'a.b=60, c.d=5' -> {'a.b': 60, 'c.d': 5}. Bad entries are logged and skipped."""
    out: dict[str, int] = {}
    for chunk in filter(None, (c.strip() for c in raw.split(","))):
        job_id, _, minutes = chunk.partition("=")
        try:
            value = int(minutes)
            if not job_id.strip() or value < 1:
                raise ValueError
        except ValueError:
            log.warning("Ignoring schedule entry %r (expected <job id>=<minutes>, minutes >= 1)", chunk)
            continue
        out[job_id.strip()] = value
    return out


class Scheduler(QObject):
    def __init__(self, manager: JobManager, raw: str | None = None, parent: QObject | None = None):
        super().__init__(parent)
        self.manager = manager
        self.entries = parse_schedule(config.get("GOBLIN_SCHEDULE") if raw is None else raw)
        known = {job.id for job in manager.jobs()}
        self._timers: list[QTimer] = []
        for job_id, minutes in self.entries.items():
            if job_id not in known:
                log.warning("Schedule names unknown job %r", job_id)
                continue
            timer = QTimer(self)
            timer.setInterval(minutes * 60_000)
            timer.timeout.connect(lambda j=job_id: self.fire(j))
            timer.start()
            self._timers.append(timer)
            log.info("Scheduled %s every %d min", job_id, minutes)

    def fire(self, job_id: str) -> bool:
        started = self.manager.start(job_id) is not None
        if not started:
            log.info("Scheduled job %s skipped (already running)", job_id)
        return started

    def describe(self) -> str:
        if not self.entries:
            return "No schedule. Set GOBLIN_SCHEDULE in .env, e.g. automation.fetch=60 (minutes)."
        return "Schedule: " + ", ".join(f"{job} every {m} min" for job, m in self.entries.items())
