"""The two background jobs the Automation page, the monitor and the scheduler can run."""

from dataclasses import replace

from shared.plugin import Job, JobContext

from .core.base import Settings


def _run(kind: str, ctx: JobContext) -> str:
    from .core.runner import build_pipeline  # heavy: only when a job actually runs

    s = Settings.from_env()
    if s.source_files == (s.root / "config/sources.json",):
        return "Add your listing URLs in Settings → Automation first"
    s = replace(s, selected_sources=())  # dashboard tick boxes do not apply here
    if kind == "fetch":
        s = replace(s, http_refresh=True)  # listings must be live
    pipe = build_pipeline(s)
    ctx.on_cancel(pipe.cancel.set)
    ctx.progress_from(lambda: (pipe.progress["done"], pipe.progress["total"]))
    if ctx.cancel.is_set():
        return "Stopped"
    ctx.status("Sources: " + ", ".join(x.id for x in pipe.select(None)))
    limit = s.max_links or None
    if kind == "fetch":
        new = pipe.scrape()
        links = 0 if pipe.cancel.is_set() else pipe.collect_links(limit=limit)
        return f"Fetched {new} item(s), links for {links}"
    ok, failed = pipe.download(limit=limit)
    return f"{ok} downloaded, {failed} failed"


FETCH = Job("automation.fetch", "Fetch Data", lambda ctx: _run("fetch", ctx))
DOWNLOAD = Job("automation.download", "Download Files", lambda ctx: _run("download", ctx))
JOBS = (FETCH, DOWNLOAD)
