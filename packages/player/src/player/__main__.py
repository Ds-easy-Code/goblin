"""Run the player on its own:  uv run player   (or  python -m player)

Kept tiny on purpose: worker processes (spawn) re-import this module, so the GUI imports
stay inside main().
"""

import sys


def main() -> int:
    from shared.standalone import run

    from .plugin import plugin

    return run(plugin)


if __name__ == "__main__":
    sys.exit(main())
