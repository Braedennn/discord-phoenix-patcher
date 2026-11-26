from __future__ import annotations

import sys


def main() -> None:
    arguments = sys.argv[1:]
    if arguments:
        from .cli import run

        raise SystemExit(run(arguments))
    from .gui import run

    run()


if __name__ == "__main__":
    main()
