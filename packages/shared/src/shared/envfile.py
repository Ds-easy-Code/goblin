"""The .env file is the single store for settings and paths. Anything the UI changes is written here.

update() edits values in place (comments, blank lines and key order survive), appends keys that are not
in the file yet, and replaces the file atomically. A missing .env is created from .env.example first.
"""

import os
import re
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

_LOCK = threading.Lock()
_KEY_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_UNSAFE = re.compile(r"[\s'\"#$]")  # characters python-dotenv could misread in an unquoted value


def env_path(root: Path) -> Path:
    return Path(root) / ".env"


def quote(value: str) -> str:
    """Render a value so python-dotenv reads back exactly the same string."""
    if "\n" in value or "\r" in value:
        raise ValueError("A setting value cannot contain a line break")
    if not _UNSAFE.search(value):
        return value  # plain: Windows paths keep their single backslashes
    # Single quotes: no ${} expansion, and the only escapes are \\ and \'
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def read(root: Path) -> dict[str, str]:
    path = env_path(root)
    return {k: v for k, v in dotenv_values(path).items() if v is not None} if path.is_file() else {}


def merged_env(root: Path) -> dict[str, str]:
    """Process environment overlaid with .env: the file wins, so what the UI saved is what runs."""
    return {**os.environ, **read(root)}


def ensure(root: Path) -> Path:
    path = env_path(root)
    if not path.exists():
        example = Path(root) / ".env.example"
        path.write_text(example.read_text(encoding="utf-8") if example.is_file() else "", encoding="utf-8")
    return path


def update(root: Path, updates: Mapping[str, str]) -> Path:
    """Set KEY=value for every entry, in place when the key exists."""
    if not updates:
        return env_path(root)
    with _LOCK:
        path = ensure(root)
        lines = path.read_text(encoding="utf-8").splitlines()
        pending = {k: quote(str(v)) for k, v in updates.items()}
        done: set[str] = set()
        for i, line in enumerate(lines):
            m = _KEY_LINE.match(line)
            if m and m.group(1) in pending:   # every occurrence: python-dotenv keeps the last duplicate
                lines[i] = f"{m.group(1)}={pending[m.group(1)]}"
                done.add(m.group(1))
        lines += [f"{k}={v}" for k, v in pending.items() if k not in done]
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines) + "\n")
            for attempt in range(1, 6):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:  # Windows: editor/indexer briefly holds .env
                    if attempt == 5:
                        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                        os.unlink(tmp)
                    else:
                        time.sleep(0.05 * attempt)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return path
