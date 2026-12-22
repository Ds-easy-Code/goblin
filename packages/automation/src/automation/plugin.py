from shared.plugin import Plugin

from .jobs import JOBS


def _page():
    from .ui import Page

    return Page()


def _settings():
    from .settings import AutomationTab

    return AutomationTab()


plugin = Plugin(
    id="automation", label="Automation", icon="SP_ComputerIcon", order=20, page=_page, settings=_settings, jobs=JOBS
)
