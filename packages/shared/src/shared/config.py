"""User settings stored in the project ``.env`` file (single source of truth).

Every setting is read from and written to ``<repo>/.env`` directly. There is no
other settings store and no precedence chain; the file is gitignored.
"""

import json
from dotenv import dotenv_values

from shared import envfile
from shared.paths import ROOT



ENV_FILE = ROOT / ".env"


def get(key: str, default: str = "") -> str:
    return dotenv_values(ENV_FILE).get(key) or default


def set(key: str, value: str) -> None:
    envfile.update(ROOT, {key: str(value)})


def get_flag(key: str, default: bool = False) -> bool:
    value = dotenv_values(ENV_FILE).get(key)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def set_flag(key: str, enabled: bool) -> None:
    set(key, "true" if enabled else "false")


def get_json(key: str, default=None):
    """Read a JSON-encoded setting, returning `default` when missing or invalid."""
    raw = get(key)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def set_json(key: str, value) -> None:
    set(key, json.dumps(value))
