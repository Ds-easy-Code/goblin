"""Where things live. Qt-free: worker processes import this."""

import os
from pathlib import Path


def _find_root() -> Path:
    """The project root holds .env, config/ and data/. GOBLIN_HOME overrides the search."""
    if env := os.environ.get("GOBLIN_HOME"):
        return Path(env)
    for folder in Path(__file__).resolve().parents:
        marker = folder / "pyproject.toml"
        if marker.is_file() and "[tool.uv.workspace]" in marker.read_text(encoding="utf-8", errors="ignore"):
            return folder
    return Path.cwd()


ROOT = _find_root()
DATA_DIR = ROOT / "data"
LOG_DIR = DATA_DIR / "logs"
OUTPUTS_DIR = DATA_DIR / "outputs"


def output_dir(package: str) -> Path:
    """data/outputs/<package>: what a package produces. The folder is not created here."""
    return OUTPUTS_DIR / package
