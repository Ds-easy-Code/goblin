from shared.plugin import Plugin


def _page():
    from .ui import Page

    return Page()


def _settings():
    from .settings import PlayerTab

    return PlayerTab()


plugin = Plugin(id="player", label="Player", icon="SP_MediaPlay", order=10, page=_page, settings=_settings)
