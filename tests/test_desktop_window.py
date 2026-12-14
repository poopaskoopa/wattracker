"""Exercise the native desktop event loop in a disposable process per test."""
import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap

import pytest


pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None, reason="requires the desktop extra"
)

_SETUP = """
import sys, types
from threading import Event

def no_keyring(name):
    raise AssertionError(f"Unexpected keyring access: {name}")
sys.modules["keyring"] = types.ModuleType("keyring")
sys.modules["keyring"].__getattr__ = no_keyring

from wattracker import desktop
from PySide6.QtCore import QTimer, QUrl
from PySide6.QtWidgets import QApplication

errors = []
desktop.QMessageBox.critical = lambda parent, title, msg: errors.append(msg)

class Backend:
    ready = Event()
    stopped = Event()
    shutdown = False
    def stop(self):
        self.shutdown = True
"""


def _run(code):
    with tempfile.TemporaryDirectory() as data:
        subprocess.run(
            [sys.executable, "-c", _SETUP + textwrap.dedent(code)],
            env={
                **os.environ, "QT_QPA_PLATFORM": "offscreen",
                "WATTRACKER_DATA_DIR": data,
                "WATTRACKER_DB": os.path.join(data, "test.db"),
                "WATTRACKER_HOST": "127.0.0.1", "WATTRACKER_AUTO_SCAN": "0",
                "WATTRACKER_KEYRING": "0",
                "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
            },
            check=True, timeout=45,
        )


def test_close_while_starting():
    _run("""
        class Starting(Backend):
            def start(self):
                QTimer.singleShot(20, QApplication.closeAllWindows)

        backend = Starting()
        assert desktop.run(backend) == 0, errors
        assert backend.shutdown
    """)


def test_backend_failure_exits_with_error():
    _run("""
        class Failure(Backend):
            def start(self):
                self.error = "Port already in use"
                self.stopped.set()

        backend = Failure()
        assert desktop.run(backend) == 1
        assert errors == [backend.error]
        assert backend.shutdown
    """)


def test_render_activate_and_quit():
    _run("""
        import os
        import socket
        import subprocess

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()
            os.environ["WATTRACKER_PORT"] = str(address[1])

        class Window(desktop._Window):
            def _first_load(self, ok):
                super()._first_load(ok)
                if ok:
                    self.showMinimized()
                    subprocess.run([sys.executable, "-c",
                        "from wattracker.desktop import run; raise SystemExit(run(None))"],
                        check=True, timeout=15)

            def activate(self):
                super().activate()
                page = self.view.page()
                self.backend.activated = (
                    not self.isMinimized() and self.view.url().path() == "/welcome"
                    and "Welcome" in self.view.title()
                    and page.local(QUrl(self.backend.url + "/settings"))
                    and not page.local(QUrl("file:///etc/hosts"))
                    and not page.local(QUrl("http://127.0.0.1:1/"))
                    and not page.local(QUrl("https://example.org/"))
                )
                self.close()

        desktop._Window = Window
        backend = desktop.DesktopBackend()
        assert desktop.run(backend) == 0, errors
        assert backend.activated and backend.stopped.is_set() and not backend.error
        with socket.socket() as probe:
            assert probe.connect_ex(address) != 0
    """)
