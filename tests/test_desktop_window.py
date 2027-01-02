"""Exercise the native desktop event loop in a disposable process per test."""
import importlib.util
import os
import platform
import subprocess
import sys
import tempfile
import textwrap

import pytest


pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None, reason="requires the desktop extra"
)

_SETUP = """
import os, sys, types
from threading import Event

def no_keyring(name):
    raise AssertionError(f"Unexpected keyring access: {name}")
sys.modules["keyring"] = types.ModuleType("keyring")
sys.modules["keyring"].__getattr__ = no_keyring

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtWidgets import QApplication

from wattracker import desktop

errors = []
desktop.QMessageBox.critical = lambda parent, title, msg: errors.append(msg)

class Backend:
    ready = Event()
    stopped = Event()
    shutdown = False
    def stop(self):
        self.shutdown = True
    def sync_unfinished(self):
        return frozenset()
    def sync_failed(self, user_ids):
        return False
"""

_SYNCING = """
steps = []

class Syncing(Backend):
    unfinished = frozenset({1})
    failed = frozenset()
    trigger = staticmethod(QApplication.closeAllWindows)
    def start(self):
        QTimer.singleShot(20, self.trigger)
        # Timers need the QApplication, which exists only from here on.
        for ms, step in steps:
            QTimer.singleShot(ms, step)
    def sync_unfinished(self):
        return self.unfinished
    def sync_failed(self, user_ids):
        return not self.failed.isdisjoint(user_ids)

def window():
    return next(w for w in QApplication.topLevelWidgets()
                if isinstance(w, desktop._Window))

def prompt():
    wait = window().sync_wait
    assert wait is not None and wait.isVisible()
    return wait

def later(ms, action):
    # An exception inside a Qt slot is only printed, so record it here.
    def run():
        try:
            action()
        except Exception as exc:
            errors.append(repr(exc))
            QApplication.exit(3)
    steps.append((ms, run))
"""


def _run(code):
    with tempfile.TemporaryDirectory() as data:
        result = subprocess.run(
            [sys.executable, "-c", _SETUP + textwrap.dedent(code)],
            env={
                **os.environ,
                "QT_QPA_PLATFORM": os.environ.get(
                    "WATTRACKER_TEST_QPA_PLATFORM", "offscreen"
                ),
                "WATTRACKER_DATA_DIR": data,
                "WATTRACKER_DB": os.path.join(data, "test.db"),
                "WATTRACKER_HOST": "127.0.0.1", "WATTRACKER_AUTO_SCAN": "0",
                "WATTRACKER_KEYRING": "0",
                "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
            },
            check=False, capture_output=True, text=True, timeout=90,
        )
        if result.returncode:
            pytest.fail(
                f"desktop child exited with {result.returncode}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        return result


def test_close_while_starting():
    _run("""
        class Starting(Backend):
            def start(self):
                QTimer.singleShot(20, QApplication.closeAllWindows)

        backend = Starting()
        assert desktop.run(backend) == 0, errors
        assert backend.shutdown
    """)


@pytest.mark.parametrize("trigger", ["closeAllWindows", "quit"])
def test_close_waits_for_an_unfinished_sync_then_quits(trigger):
    _run(_SYNCING + textwrap.dedent("""
        backend = Syncing()
        backend.trigger = QApplication.__TRIGGER__
        seen = []
        def still_open():
            assert window().isVisible() and not backend.shutdown
            seen.append(prompt().text())
            backend.unfinished = frozenset()
        later(1200, still_open)
        assert desktop.run(backend) == 0, errors
        assert not errors, errors
        assert seen == ["Cloud sync is still finishing."] and backend.shutdown
    """.replace("__TRIGGER__", trigger)))


def test_close_can_quit_without_waiting_for_the_sync():
    _run(_SYNCING + textwrap.dedent("""
        backend = Syncing()
        clicked = []
        def quit_anyway():
            clicked.append(True)
            prompt().quit_button.click()
        later(300, quit_anyway)
        assert desktop.run(backend) == 0, errors
        assert not errors and clicked and backend.unfinished and backend.shutdown
    """))


@pytest.mark.parametrize("dismiss", ["cancel_button.click", "close"])
def test_close_prompt_can_be_dismissed_to_keep_the_window_open(dismiss):
    _run(_SYNCING + textwrap.dedent("""
        backend = Syncing()
        kept = []
        def dismiss():
            prompt().__DISMISS__()
            backend.unfinished = frozenset()
        def still_open():
            assert window().isVisible() and not window().sync_wait.isVisible()
            kept.append(True)
            window().close()
        later(300, dismiss)
        later(1500, still_open)
        assert desktop.run(backend) == 0, errors
        assert not errors and kept and backend.shutdown
    """.replace("__DISMISS__", dismiss)))


def test_close_reports_a_sync_that_fails_while_waiting_then_quits():
    _run(_SYNCING + textwrap.dedent("""
        desktop.SYNC_NOTICE_S = 1
        backend = Syncing()
        seen = []
        def fail():
            prompt()
            backend.failed, backend.unfinished = {1}, frozenset()
        later(300, fail)
        later(1300, lambda: seen.append(prompt().text()))
        assert desktop.run(backend) == 0, errors
        assert not errors and seen == ["Cloud sync could not finish."]
        assert backend.shutdown
    """))


def test_another_riders_failure_is_not_reported_as_this_syncs():
    _run(_SYNCING + textwrap.dedent("""
        backend = Syncing()
        backend.failed = {2}
        waits = []
        def finish():
            waits.append(prompt())
            backend.unfinished = frozenset()
        later(300, finish)
        assert desktop.run(backend) == 0, errors
        assert not errors and backend.shutdown
        assert waits[0].text() == "Cloud sync is still finishing."
    """))


def test_a_rider_who_starts_syncing_during_the_wait_is_reported():
    _run(_SYNCING + textwrap.dedent("""
        desktop.SYNC_NOTICE_S = 1
        backend = Syncing()
        seen = []
        def second_rider():
            prompt()
            backend.unfinished = frozenset({2})
        def second_fails():
            backend.failed, backend.unfinished = {2}, frozenset()
        later(300, second_rider)
        later(1500, second_fails)
        later(2400, lambda: seen.append(prompt().text()))
        assert desktop.run(backend) == 0, errors
        assert not errors and seen == ["Cloud sync could not finish."]
    """))


def test_waiting_for_a_sync_that_never_ends_is_bounded():
    _run(_SYNCING + textwrap.dedent("""
        desktop.SYNC_WAIT_LIMIT_S = 1
        backend = Syncing()
        assert desktop.run(backend) == 0, errors
        assert backend.unfinished and backend.shutdown
        assert window().sync_wait is not None
    """))


def test_sigterm_does_not_ask_about_an_unfinished_sync():
    _run(_SYNCING + textwrap.dedent("""
        import os, signal
        backend = Syncing()
        backend.trigger = lambda: os.kill(os.getpid(), signal.SIGTERM)
        assert desktop.run(backend) == 0, errors
        assert backend.shutdown and window().sync_wait is None
    """))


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


def _run_active_ride_shutdown(trigger):
    result = _run("""
        import os
        import signal
        import socket
        from PySide6.QtCore import QUrl

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        os.environ["WATTRACKER_PORT"] = str(port)

        # A simulation is never saved, so the ride being shut down has to be a
        # real one: fake the radio under the ordinary Connect path.
        from wattracker.ble import devices as bledevices

        async def fake_connect(*args, **kwargs):
            return {
                "trainer": bledevices.SimulatedTrainer(),
                "power_source": bledevices.SimulatedPowerSource([180]),
                "cadence_source": None, "hr_source": None,
                "clients": [], "names": {"power": "FakePM"},
            }

        bledevices.bluetooth_available = lambda: (True, "ok")
        bledevices.connect_sensors = fake_connect

        class RideWindow(desktop._Window):
            def _open(self, origin):
                super()._open(origin)
                self.view.loadFinished.disconnect(self._first_load)
                self.view.loadFinished.connect(self._drive_ride)
                self.test_origin = origin
                self.register_submitted = False
                self.ride_page_open = False
                self.view.load(QUrl(origin.toString() + "/register"))

            def _drive_ride(self, _ok):
                path = self.view.url().path()
                if path == "/register" and not self.register_submitted:
                    self.register_submitted = True
                    self.view.page().runJavaScript('''
                        const form = document.querySelector('form');
                        form.elements.username.value = 'desktop-rider';
                        form.elements.password.value = 'password123';
                        form.requestSubmit();
                    ''')
                    return
                if not self.ride_page_open and path != "/register":
                    from wattracker import db
                    assert db.complete_onboarding(1)
                    self.ride_page_open = True
                    self.view.load(QUrl(self.test_origin.toString() + "/ride"))
                    return
                if self.ride_page_open and path == "/ride":
                    self.view.loadFinished.disconnect(self._drive_ride)
                    self.view.page().runJavaScript(
                        "document.getElementById('connectBtn').click()"
                    )
                    self.ride_timer = QTimer(self)
                    self.ride_timer.timeout.connect(self._wait_for_running_ride)
                    self.ride_timer.start(100)

            def _wait_for_running_ride(self):
                self.view.page().runJavaScript('''
                    (() => {
                        // Past the start gate: only then is there a ride to save.
                        const text = (id) => document.getElementById(id).textContent;
                        return text('rStatus') === 'running'
                            && text('rElapsed') !== '0:00';
                    })()
                ''', self._ride_started)

            def _ride_started(self, started):
                if started:
                    self.ride_timer.stop()
                    QTimer.singleShot(2000, self._request_shutdown)

            def _request_shutdown(self):
                if "__TRIGGER__" == "APP_QUIT":
                    QApplication.quit()
                elif "__TRIGGER__" == "WINDOW_CLOSE":
                    self.close()
                elif "__TRIGGER__" == "NATIVE_QUIT":
                    import ctypes
                    from ctypes import CFUNCTYPE, c_void_p
                    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
                    objc.objc_getClass.argtypes = [ctypes.c_char_p]
                    objc.objc_getClass.restype = c_void_p
                    objc.sel_registerName.argtypes = [ctypes.c_char_p]
                    objc.sel_registerName.restype = c_void_p
                    message = ctypes.cast(objc.objc_msgSend, c_void_p).value
                    send0 = CFUNCTYPE(c_void_p, c_void_p, c_void_p)(message)
                    send1 = CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_void_p)(message)
                    app = send0(
                        objc.objc_getClass(b"NSApplication"),
                        objc.sel_registerName(b"sharedApplication"),
                    )
                    send1(app, objc.sel_registerName(b"terminate:"), None)
                else:
                    os.kill(os.getpid(), signal.__TRIGGER__)

        desktop._Window = RideWindow
        backend = desktop.DesktopBackend()
        assert desktop.run(backend) == 0, errors
        assert backend.stopped.is_set() and not backend.error
        from wattracker import db
        from PySide6.QtCore import QSettings
        activities = db.list_activities(1)
        assert activities, "the in-progress ride was not saved"
        # Longer than nothing, shorter than the 45-minute workout it cut off.
        assert 0 < activities[0]["duration_s"] < 45 * 60
        settings = QSettings(
            os.path.join(os.path.realpath(os.environ["WATTRACKER_DATA_DIR"]), "desktop.ini"),
            QSettings.Format.IniFormat,
        )
        if os.environ["QT_QPA_PLATFORM"] == "cocoa":
            assert settings.contains("geometry")
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0
        print("DESKTOP_CHILD_ASSERTIONS_PASSED", flush=True)
    """.replace("__TRIGGER__", trigger))
    assert "DESKTOP_CHILD_ASSERTIONS_PASSED" in result.stdout


@pytest.mark.parametrize("trigger", ["SIGTERM", "SIGINT", "APP_QUIT", "WINDOW_CLOSE"])
def test_shutdown_saves_an_active_ride_and_runs_cleanup(trigger):
    _run_active_ride_shutdown(trigger)


def test_cocoa_native_quit_saves_an_active_ride_and_runs_cleanup():
    if os.environ.get("WATTRACKER_TEST_QPA_PLATFORM") != "cocoa":
        pytest.skip("set WATTRACKER_TEST_QPA_PLATFORM=cocoa to run native Cocoa quit")
    if platform.system() != "Darwin":
        pytest.skip("native Cocoa quit requires macOS")
    probe = subprocess.run(
        [sys.executable, "-c", """
from PySide6.QtWidgets import QApplication
app = QApplication([])
print('COCOA_SCREEN_PRESENT' if app.primaryScreen() else 'COCOA_SCREEN_MISSING', flush=True)
"""],
        env={**os.environ, "QT_QPA_PLATFORM": "cocoa"},
        capture_output=True, text=True, timeout=20,
    )
    has_screen = "COCOA_SCREEN_PRESENT" in probe.stdout
    no_screen = "COCOA_SCREEN_MISSING" in probe.stdout
    if probe.returncode or has_screen == no_screen:
        pytest.fail(
            "Cocoa screen probe failed or returned an invalid result: "
            f"exit={probe.returncode}, stdout={probe.stdout!r}, "
            f"stderr={probe.stderr!r}"
        )
    if no_screen:
        pytest.skip(
            "native Cocoa quit requires an available display; "
            "QApplication.primaryScreen() returned None"
        )
    _run_active_ride_shutdown("NATIVE_QUIT")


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
                    from PySide6.QtWebEngineCore import QWebEngineSettings
                    assert self.view.page().settings().testAttribute(
                        QWebEngineSettings.WebAttribute.FullScreenSupportEnabled)
                    self.showMinimized()
                    subprocess.run([sys.executable, "-c",
                        "from wattracker.desktop import run; raise SystemExit(run(None))"],
                        check=True, timeout=15)

            def activate(self):
                super().activate()
                page = self.view.page()
                class FullScreenRequest:
                    def __init__(self, origin, toggle):
                        self.origin_value, self.toggle = origin, toggle
                        self.accepted = self.rejected = False
                    def origin(self): return self.origin_value
                    def toggleOn(self): return self.toggle
                    def accept(self): self.accepted = True
                    def reject(self): self.rejected = True

                enter = FullScreenRequest(QUrl(self.backend.url), True)
                page._full_screen_requested(enter)
                fullscreen_ok = enter.accepted and self.isFullScreen()
                leave = FullScreenRequest(QUrl(self.backend.url), False)
                page._full_screen_requested(leave)
                fullscreen_ok = fullscreen_ok and leave.accepted and not self.isFullScreen()
                foreign = FullScreenRequest(QUrl("https://example.org/"), True)
                page._full_screen_requested(foreign)
                fullscreen_ok = fullscreen_ok and foreign.rejected
                self.backend.activated = (
                    fullscreen_ok and not self.isMinimized()
                    and self.view.url().path() == "/welcome"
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
