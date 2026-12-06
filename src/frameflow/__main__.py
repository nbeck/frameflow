"""Application entry point: python -m frameflow / uv run frameflow.

`frameflow` runs the server. `frameflow admin …` runs an operator command (ADR-0014).
"""

import sys
from collections.abc import Sequence

import uvicorn

from frameflow.config import load_settings


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "admin":
        from frameflow.cli.main import run

        raise SystemExit(run(args[1:]))

    settings = load_settings()
    uvicorn.run("frameflow.api.app:app", host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
