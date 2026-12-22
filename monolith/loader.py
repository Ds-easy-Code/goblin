"""Finds the installed packages that offer a plugin.

A package registers itself in its pyproject.toml:

    [project.entry-points."goblin.plugins"]
    player = "player.plugin:plugin"

``GOBLIN_PLUGINS`` in .env (comma separated ids) limits the monolith to some of them; blank = all.
One plugin failing to load never stops the others: the failure is logged and reported.
"""

import logging
from dataclasses import dataclass, field
from importlib.metadata import entry_points

from shared import config
from shared.plugin import Plugin

log = logging.getLogger("goblin.loader")
GROUP = "goblin.plugins"


@dataclass
class Loaded:
    plugins: list[Plugin] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)  # entry-point name -> reason


def load_plugins(only: set[str] | None = None) -> Loaded:
    if only is None:
        only = {x.strip() for x in config.get("GOBLIN_PLUGINS").split(",") if x.strip()}
    result = Loaded()
    seen: set[str] = set()
    for ep in entry_points(group=GROUP):
        if only and ep.name not in only:
            continue
        try:
            plugin = ep.load()
            if not isinstance(plugin, Plugin):
                raise TypeError(f"{ep.value} is not a shared.plugin.Plugin")
            if plugin.id in seen:
                raise ValueError(f"duplicate plugin id {plugin.id!r}")
        except Exception as exc:
            log.exception("Plugin %s failed to load", ep.name)
            result.failures[ep.name] = f"{type(exc).__name__}: {exc}"
            continue
        seen.add(plugin.id)
        result.plugins.append(plugin)
    for name in sorted(only - {p.id for p in result.plugins} - set(result.failures)):
        result.failures[name] = "not installed"
    result.plugins.sort(key=lambda p: (p.order, p.id))
    log.info("Plugins: %s", ", ".join(p.id for p in result.plugins) or "none")
    return result
