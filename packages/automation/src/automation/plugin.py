from shared.plugin import Plugin

from .jobs import JOBS


def _page():
    from .ui import Page

    return Page()


def _settings():
    from PySide6.QtWidgets import QScrollArea

    from .settings import AutomationTab

    scroll = QScrollArea(widgetResizable=True)  # the tab is taller than small windows
    scroll.setWidget(AutomationTab())
    return scroll


plugin = Plugin(
    id="automation", label="Automation", icon="SP_ComputerIcon", order=20, page=_page, settings=_settings, jobs=JOBS
)
