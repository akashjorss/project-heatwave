"""Thin CLI launcher for the Project Heatwave Starlette + SSE control-room server.

Usage:
    .venv/bin/python twin/server.py [port]               # default 8777 on 127.0.0.1
    .venv/bin/python twin/server.py 8777 --data-mode local

Implementation lives in `heatwave/server.py`.
"""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def main() -> None:
    try:
        from heatwave.server import main as run_server
    except ImportError as err:
        sys.stderr.write(
            f"Missing dependency ({err}). Run with the project virtualenv:\n"
            f"    .venv/bin/python twin/server.py {' '.join(sys.argv[1:])}\n"
        )
        raise SystemExit(1) from err
    run_server(sys.argv[1:])


if __name__ == "__main__":
    main()
