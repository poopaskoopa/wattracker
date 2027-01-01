#!/usr/bin/env bash
# Build on the oldest Linux distribution targeted by this archive.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $(uname -s) == Linux ]] || { echo 'Build this archive on Linux.' >&2; exit 1; }
venv=build/linux-build-venv
"${WATTRACKER_BUILD_PYTHON:-python3}" -m venv "$venv"
"$venv/bin/python" -m pip install '.[ble,desktop,package]'
"$venv/bin/python" -m PyInstaller --clean --noconfirm packaging/wattracker.spec
install -m 755 packaging/install-linux-menu.py dist/wattracker/install-menu
mkdir -p release
archive="wattracker-linux-$(uname -m).tar.gz"
tar -C dist -czf "release/$archive" wattracker
(cd release && sha256sum "$archive" > "$archive.sha256")
if command -v dpkg-deb >/dev/null; then
    packaging/build-deb.sh dist/wattracker "$("$venv/bin/python" packaging/_version.py)" release
fi
