"""automation                 desktop window (the Automation page on its own)
automation web [...]       local dashboard
automation <command> ...   pipeline CLI (automation --help)
"""

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()
    args = sys.argv[1:]
    if not args:
        from shared.standalone import run

        from .plugin import plugin

        return run(plugin)
    if args[0] == "web":
        sys.argv = ["automation web", *args[1:]]
        from .web.server import main as web

        return web()
    if args[0] == "import-bluerock" and len(args) == 2:
        from .core.import_bluerock import run

        print(run(args[1]))
        return 0
    from .core.runner import main as cli

    return cli(args)


if __name__ == "__main__":
    sys.exit(main())
