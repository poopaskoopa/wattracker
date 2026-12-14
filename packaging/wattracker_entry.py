"""PyInstaller entry point with offline restore dispatch."""
import sys

_executable_name = sys.executable.replace("\\", "/").rsplit("/", 1)[-1]
_restore_executable = (
    sys.platform == "win32"
    and getattr(sys, "frozen", False)
    and _executable_name.rsplit(".", 1)[0].casefold() == "wattracker-restore"
)
if _restore_executable:
    from wattracker.restore_backup import main

    raise SystemExit(main(sys.argv[1:]))

_restore_command = len(sys.argv) > 1 and sys.argv[1] == "restore"

# The Windows windowed bootloader leaves streams unset. Supply real streams
# for Uvicorn's logging configuration and preserve the offline restore report.
if sys.stderr is None or sys.stdout is None:
    from pathlib import Path
    from wattracker.config import app_data_dir

    log = (Path(app_data_dir()) / "desktop.log").open(
        "a", encoding="utf-8", errors="replace", buffering=1
    )
    if sys.stdout is None:
        sys.stdout = log
    if sys.stderr is None:
        sys.stderr = log

if _restore_command:
    from wattracker.restore_backup import main

    raise SystemExit(main(sys.argv[2:]))

from wattracker import config
from wattracker.__main__ import main


def _windows_desktop():
    # Inno Setup checks AppMutex before updating or removing the application.
    # The handle keeps the object alive through backend shutdown. No ownership
    # is requested, so a second launch can still activate the original window.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateMutexW(None, False, "WattrackerDesktop-63E9478B-5D6D-4D36-9202-E8C7941AD567")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return main()
    finally:
        kernel.CloseHandle(handle)


if sys.platform == "win32" and "--headless" not in sys.argv[1:] and config.open_browser_enabled():
    raise SystemExit(_windows_desktop())
raise SystemExit(main())
