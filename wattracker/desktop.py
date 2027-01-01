"""Desktop-only Qt entry point. Headless launches never import Qt."""
from __future__ import annotations

import hashlib
from pathlib import Path
import signal
import sys
import time

from PySide6.QtCore import QLockFile, QSettings, QStandardPaths, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeySequence
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QLabel, QMainWindow, QMessageBox,
)

from . import config
from .desktop_backend import DesktopBackend


# A first sync of a long history can take minutes. Past this the window closes
# anyway: everything is saved locally and the next launch resumes the sync.
SYNC_WAIT_LIMIT_S = 300
# How long the "could not finish" notice stays up before the window closes.
SYNC_NOTICE_S = 15


def _web_url(url: QUrl) -> bool:
    return bool(url.isValid() and url.scheme() in ("http", "https")
                and url.host() and not url.userInfo())


class _Page(QWebEnginePage):
    """Keep the session inside the server we started. No native JS bridge."""

    def __init__(self, origin, profile, view, window):
        super().__init__(profile, view)
        self.origin = origin
        self.window = window
        self._previous_window_state = None
        self.newWindowRequested.connect(self._popup)
        self.fullScreenRequested.connect(self._full_screen_requested)
        self.settings().setAttribute(
            QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True
        )

    def _full_screen_requested(self, request):
        if not self.local(request.origin()):
            request.reject()
            return
        request.accept()
        if request.toggleOn():
            if not self.window.isFullScreen():
                self._previous_window_state = self.window.windowState()
                self.window.showFullScreen()
        elif self.window.isFullScreen():
            previous_state = self._previous_window_state or Qt.WindowState.WindowNoState
            if previous_state & Qt.WindowState.WindowMaximized:
                self.window.showMaximized()
            else:
                self.window.showNormal()
            self._previous_window_state = None

    def local(self, url):
        return (_web_url(url) and url.scheme() == self.origin.scheme()
                and url.host() == self.origin.host() and url.port() == self.origin.port())

    def _popup(self, request):
        url = request.requestedUrl()
        if request.isUserInitiated() and _web_url(url):
            if self.local(url):
                self.load(url)
            else:
                QDesktopServices.openUrl(url)

    def acceptNavigationRequest(self, url, kind, main_frame):
        if self.local(url):
            return True
        if (main_frame and kind == self.NavigationType.NavigationTypeLinkClicked
                and _web_url(url)):
            QDesktopServices.openUrl(url)
        return False


class _SyncWait(QMessageBox):
    """Hold a closing window open until its cloud sync ends.

    ``finished_waiting`` fires once the window should close: the sync ended,
    the rider chose to quit anyway, or the time limit passed. Cancelling
    leaves the window open.
    """

    finished_waiting = Signal()

    def __init__(self, backend, window, unfinished):
        super().__init__(window)
        self.backend = backend
        # Every rider waited for, so only their failures are reported.
        self._waited_for = set(unfinished)
        # A native macOS alert cannot change its text once it is shown.
        self.setOption(QMessageBox.Option.DontUseNativeDialog)
        self.setIcon(QMessageBox.Icon.Information)
        self.setWindowTitle("Wattracker")
        self.setText("Cloud sync is still finishing.")
        self.setInformativeText(
            "Wattracker will close by itself when it is done. If you quit now, "
            "your rides stay saved on this computer and the sync continues the "
            "next time you open Wattracker."
        )
        self.quit_button = self.addButton(
            "Quit Anyway", QMessageBox.ButtonRole.DestructiveRole
        )
        self.cancel_button = self.addButton(
            "Keep Open", QMessageBox.ButtonRole.RejectRole
        )
        self.setEscapeButton(self.cancel_button)
        self.setDefaultButton(self.cancel_button)
        # Unlike buttonClicked, this also fires when the dialog is closed.
        self.finished.connect(self._answered)
        self._deadline = time.monotonic() + SYNC_WAIT_LIMIT_S
        self._notice = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._check)
        self.timer.start(500)

    def _answered(self, _result):
        self.timer.stop()
        if self.clickedButton() == self.quit_button:
            self.finished_waiting.emit()

    def _check(self):
        if time.monotonic() >= self._deadline:
            self._finish()
            return
        if self._notice:
            return
        unfinished = self.backend.sync_unfinished()
        self._waited_for.update(unfinished)
        if unfinished:
            return
        if not self.backend.sync_failed(self._waited_for):
            self._finish()
            return
        self._notice = True
        self._deadline = time.monotonic() + SYNC_NOTICE_S
        self.setText("Cloud sync could not finish.")
        self.setInformativeText(
            "Your rides are saved on this computer. Wattracker will try "
            "again the next time you open it, and is closing now."
        )
        self.quit_button.setText("Quit")

    def _finish(self):
        self.timer.stop()
        self.hide()
        self.finished_waiting.emit()


class _Window(QMainWindow):
    def __init__(self, backend, data):
        super().__init__()
        self.backend = backend
        self.data = data
        self.settings = QSettings(str(data / "desktop.ini"), QSettings.Format.IniFormat)
        self.setWindowTitle("Wattracker")
        self.resize(1200, 820)
        if self.settings.contains("geometry"):
            self.restoreGeometry(self.settings.value("geometry"))
        status = QLabel("Starting Wattracker…")
        status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCentralWidget(status)
        file_menu = self.menuBar().addMenu("&File")
        file_menu.addAction("&Close", QKeySequence.StandardKey.Close, self.close)
        file_menu.addAction("&Quit", QKeySequence("Ctrl+Q"), self.close)
        self.view = None
        self.sync_wait = None
        self._quit_confirmed = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(100)

    def activate(self):
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        unfinished = () if self._quit_confirmed else self.backend.sync_unfinished()
        if unfinished:
            # Refuse this close and ask from the normal event loop. A nested
            # modal loop here would run inside NSApplication.terminate: on
            # macOS; refusing the event cancels that termination cleanly.
            event.ignore()
            self._wait_for_sync(unfinished)
            return
        self.save_geometry()
        self.timer.stop()
        super().closeEvent(event)
        # Do not call QApplication.quit() here. On macOS that re-enters
        # NSApplication.terminate: while it is already closing this window,
        # which can exit the process before run() reaches its cleanup.
        QApplication.exit(0)

    def _wait_for_sync(self, unfinished):
        if self.sync_wait is not None and self.sync_wait.isVisible():
            self.sync_wait.raise_()
            return
        self.activate()
        self.sync_wait = _SyncWait(self.backend, self, unfinished)
        self.sync_wait.finished_waiting.connect(self._quit_after_sync)
        self.sync_wait.open()

    def _quit_after_sync(self):
        self._quit_confirmed = True
        # Let the dialog finish closing before its parent does.
        QTimer.singleShot(0, self.close)

    def save_geometry(self):
        self.settings.setValue("geometry", self.saveGeometry())

    def _poll(self):
        if self.backend.stopped.is_set():
            self._fail(self.backend.error or "The local server stopped unexpectedly.")
        elif self.view is None and self.backend.ready.is_set():
            try:
                self._open(QUrl(self.backend.url))
            except Exception as exc:
                self._fail(str(exc))

    def _fail(self, message):
        self.timer.stop()
        QMessageBox.critical(self, "Wattracker", message)
        QApplication.exit(1)

    def _open(self, origin):
        if not _web_url(origin):
            raise ValueError("Invalid Wattracker server address.")
        self.view = QWebEngineView(self)
        self.setCentralWidget(self.view)
        # A named profile keeps login and ride preferences between launches.
        # Store them alongside this installation's private application data.
        profile = QWebEngineProfile("wattracker", self)
        profile.setPersistentStoragePath(str(self.data / "web"))
        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.MemoryHttpCache)
        profile.downloadRequested.connect(self._download)
        self.view.setPage(_Page(origin, profile, self.view, self))
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        edit = self.menuBar().addMenu("&Edit")
        for action in ("Undo", "Redo", "Cut", "Copy", "Paste", "SelectAll"):
            edit.addAction(self.view.pageAction(getattr(QWebEnginePage.WebAction, action)))
        menu = self.menuBar().addMenu("&View")
        for label, shortcut, action in (
            ("Back", QKeySequence.StandardKey.Back, self.view.back),
            ("Forward", QKeySequence.StandardKey.Forward, self.view.forward),
            ("Reload", QKeySequence.StandardKey.Refresh, self.view.reload),
        ):
            menu.addAction(label, shortcut, action)
        self.view.loadFinished.connect(self._first_load)
        self.view.load(origin)
        self.view.setFocus()

    def _first_load(self, ok):
        self.view.loadFinished.disconnect(self._first_load)
        if not ok:
            self._fail("Could not load the local Wattracker page. Check the server settings.")

    def _download(self, request):
        if not self.view.page().local(request.url()):
            request.cancel()
            return
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        name = Path(request.suggestedFileName()).name
        path, _ = QFileDialog.getSaveFileName(self, "Save export", str(Path(directory) / name))
        if not path:
            request.cancel()
            return
        request.setDownloadDirectory(str(Path(path).parent))
        request.setDownloadFileName(Path(path).name)
        request.accept()


def _activate_existing(name):
    # A concurrent first launch may still be setting up its listener.
    for _ in range(20):
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(100):
            socket.disconnectFromServer()
            return True
        time.sleep(0.05)
    return False


def run(backend: DesktopBackend) -> int:
    app = QApplication([sys.argv[0]])
    app.setApplicationName("Wattracker")
    try:
        data = Path(config.app_data_dir()).resolve()
        name = "wattracker-" + hashlib.sha256(str(data).encode()).hexdigest()[:20]
        lock = QLockFile(str(data / "desktop.lock"))
        lock.setStaleLockTime(0)  # Never expire a long-running ride by age.
        if not lock.tryLock(0):
            if lock.error() == QLockFile.LockError.LockFailedError and _activate_existing(name):
                return 0
            raise RuntimeError("Cannot acquire the desktop lock. Check the data folder "
                               "permissions or wait for the previous window to finish closing.")
        listener = QLocalServer()
        listener.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        # Only the lock holder can remove a stale socket left by a crash.
        QLocalServer.removeServer(name)
        if not listener.listen(name):
            raise RuntimeError(listener.errorString())
        window = _Window(backend, data)
        app.aboutToQuit.connect(window.save_geometry)

        def activate():
            # A connection can only request focus. Never read a URL or command.
            while listener.hasPendingConnections():
                listener.nextPendingConnection().deleteLater()
            window.activate()

        listener.newConnection.connect(activate)
        window.show()
        shutdown_requested = False

        def request_shutdown(_signum, _frame):
            nonlocal shutdown_requested
            shutdown_requested = True

        signal_timer = QTimer(app)

        def poll_shutdown_request():
            if shutdown_requested:
                window.save_geometry()
                QApplication.exit(0)

        signal_timer.timeout.connect(poll_shutdown_request)
        signal_timer.start(50)
        previous_handlers = {
            sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)
        }
        for sig in previous_handlers:
            signal.signal(sig, request_shutdown)
        try:
            backend.start()
            return app.exec()
        finally:
            signal_timer.stop()
            listener.close()
            backend.stop()
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
            lock.unlock()
    except Exception as exc:
        QMessageBox.critical(None, "Cannot start Wattracker", str(exc))
        return 1
