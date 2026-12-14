# Quick start

Open **Wattracker** from Applications on macOS, Start on Windows, or the
application menu on Linux. The window contains the full training UI. Minimize
to keep running. Close the window (including the red button on macOS) or
choose Quit to stop the local server, phone access, scans and sync.

If upgrading from a background server, stop it once using its original
launcher before opening the desktop app. Your database and settings stay in
the same data directory. An existing browser login does not transfer.

1. Sign in or register a local account.
2. Select your Zwift Activities folder or upload FIT files.
3. Choose an estimated or manual FTP.

## Desktop builds

There is not yet a public notarized macOS DMG or signed Windows installer.
For local builds see [macOS packaging](macos-packaging.md) and the Windows
installer definition in `packaging/wattracker.iss`.

On Linux, run `packaging/build-linux.sh` from a checkout on the target
distribution. Extract the archive from `release/` to a permanent location,
then run the included `wattracker/install-menu` once with Python 3.
The launcher points to the extracted executable. Repeat after moving it.
The bundle includes Python and Qt WebEngine. A graphical desktop with Qt's
system libraries is required.

## Running from source

Install Python 3.12 or newer and Git. This setup does not use `sudo`.

```sh
git clone https://github.com/poopaskoopa/wattracker.git
cd wattracker
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[desktop,ble]'
.venv/bin/python -m wattracker
```

On Windows use `py` for the first Python command and
`.venv\Scripts\python.exe` for the last two.

## Running without a window

For a dedicated server use `python -m wattracker --headless` or keep the
existing macOS/Linux background scripts (`./start.sh` and `./stop.sh`).
`WATTRACKER_OPEN_BROWSER=0` also selects headless mode.
See [Server and connector](../README.md#server-and-connector) and
[access from other devices](../README.md#reaching-the-server-from-other-devices).
