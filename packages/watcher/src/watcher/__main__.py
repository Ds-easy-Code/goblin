"""Run the folder watcher on its own:  uv run watcher   (or  python -m watcher)"""

import sys


def main() -> int:
    from shared.standalone import run

    from .plugin import plugin

    return run(plugin)


if __name__ == "__main__":
    sys.exit(main())
