from shared.plugin import Plugin


def _page():
    from .ui import Page

    return Page()


def _settings():
    from .settings import WatchdogTab

    return WatchdogTab()


plugin = Plugin(id="watcher", label="Watchdog", icon="SP_BrowserReload", order=30, page=_page, settings=_settings)
