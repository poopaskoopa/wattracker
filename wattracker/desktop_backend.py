"""The desktop window owns one Uvicorn server and waits for its shutdown."""
from __future__ import annotations

import errno
import socket
import sys
import threading
from collections.abc import Collection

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

    def sync_unfinished(self) -> frozenset[int]:
        """Riders whose cloud sync closing now would interrupt."""
        sync = self._cloud_sync()
        return sync.sync_unfinished() if sync is not None else frozenset()

    def sync_failed(self, user_ids: Collection[int]) -> bool:
        """Whether any of these riders' latest sync left local data unsent."""
        sync = self._cloud_sync()
        return sync.sync_failed(user_ids) if sync is not None else False

    def _cloud_sync(self):
        # Uvicorn imports the server on its own thread; never import it here.
        if not self.ready.is_set() or self.stopped.is_set():
            return None
        server = sys.modules.get("wattracker.server")
        state = getattr(getattr(server, "app", None), "state", None)
        return getattr(state, "cloud_sync", None)

    def _serve(self) -> None:
        try:
            host, port = config.server_host(), config.server_port()
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            if port and _port_has_listener(port):
                raise RuntimeError(_port_conflict_message(port))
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
            if isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
                self.error = _port_conflict_message(config.server_port())
            else:
                self.error = str(exc) or type(exc).__name__
        finally:
            self.stopped.set()


def _port_has_listener(port: int) -> bool:
    """Catch wildcard-bound listeners that can share a port on macOS."""
    for family, address in (
        (socket.AF_INET, ("127.0.0.1", port)),
        (socket.AF_INET6, ("::1", port)),
    ):
        probe = socket.socket(family, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            if probe.connect_ex(address) == 0:
                return True
        except OSError:
            pass
        finally:
            probe.close()
    return False


def _port_conflict_message(port: int) -> str:
    return (
        f"A local service is already using port {port}. Stop the existing "
        "Wattracker server or other service, then reopen Wattracker."
    )
