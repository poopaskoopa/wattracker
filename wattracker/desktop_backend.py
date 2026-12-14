"""The desktop window owns one Uvicorn server and waits for its shutdown."""
from __future__ import annotations

import socket
import threading

import uvicorn

from . import config, rpc


SERVER_OPTIONS = {
    # Never trust X-Forwarded-For from loopback callers.
    "proxy_headers": False,
    # Connector frames carry base64 FIT files larger than Uvicorn's default.
    "ws_max_size": rpc.MAX_FRAME_BYTES,
}


class _DesktopServer(uvicorn.Server):
    ready: threading.Event

    async def main_loop(self) -> None:
        # Uvicorn enters this loop only after lifespan startup and binding.
        self.ready.set()
        await super().main_loop()


class DesktopBackend:
    def __init__(self):
        self.ready = threading.Event()
        self.stopped = threading.Event()
        self.error: str | None = None
        self.url = ""
        self._closing = threading.Event()
        self._server: _DesktopServer | None = None
        self._thread = threading.Thread(target=self._serve, name="wattracker-server")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._closing.set()
        if self._server is not None:
            self._server.should_exit = True
        if self._thread.ident is not None:
            self._thread.join()

    def _serve(self) -> None:
        try:
            host, port = config.server_host(), config.server_port()
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            # Claim the port before touching the DB. A pre-existing service
            # must never be mistaken for this window's backend.
            with socket.create_server((host, port), family=family) as sock:
                address, port = sock.getsockname()[:2]
                address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(address, address)
                self.url = config.browser_url(address, port)
                from . import db

                db.init_db()
                settings = uvicorn.Config(
                    "wattracker.server:app", host=host, port=port,
                    log_config=None, workers=1, timeout_graceful_shutdown=30,
                    **SERVER_OPTIONS,
                )
                self._server = _DesktopServer(settings)
                self._server.ready = self.ready
                if not self._closing.is_set():
                    self._server.run(sockets=[sock])
                if not self._closing.is_set():
                    self.error = "The Wattracker server stopped unexpectedly."
        except SystemExit:
            self.error = "Wattracker could not start its local server."
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        finally:
            self.stopped.set()
