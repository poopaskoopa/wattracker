"""Launch Wattracker in its desktop window or as a standalone server."""
from __future__ import annotations

import argparse
import sys

import uvicorn

from . import config
from .desktop_backend import DesktopBackend, SERVER_OPTIONS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wattracker")
    parser.add_argument("--headless", action="store_true", help="run the server without a window")
    parser.add_argument("--wattracker-managed", help=argparse.SUPPRESS)
    if argv is None:
        argv = sys.argv[1:]
    if sys.platform == "darwin":
        argv = [arg for arg in argv if not arg.startswith("-psn_")]
    args = parser.parse_args(argv)
    if args.headless or not config.open_browser_enabled():
        from . import db

        host, port = config.server_host(), config.server_port()
        db.init_db()
        print(f"wattracker running at {config.browser_url(host, port)}")
        # Windowed PyInstaller builds can have no standard streams.
        options = dict(SERVER_OPTIONS)
        if sys.stderr is None or sys.stdout is None:
            options["log_config"] = None
        uvicorn.run("wattracker.server:app", host=host, port=port, reload=False, **options)
        return 0

    try:
        from .desktop import run
    except ImportError as exc:
        raise SystemExit(
            f"Cannot load the Wattracker desktop window ({exc}). "
            "Install wattracker[desktop] or use --headless for server mode."
        ) from exc
    return run(DesktopBackend())


if __name__ == "__main__":
    raise SystemExit(main())
