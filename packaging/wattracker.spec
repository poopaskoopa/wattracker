# -*- mode: python ; coding: utf-8 -*-
"""One spec for all desktop platforms.

Analysis (entry point, datas, hidden imports) is shared: a Windows-only and a
macOS-only spec would drift, and the thing most likely to break a frozen build
is a missing hidden import or a missing template/static tree - exactly the parts
that must stay identical. Only what genuinely differs per OS is branched:

* bleak picks its backend at runtime, so each OS needs its own collected - WinRT
  on Windows, CoreBluetooth on macOS and BlueZ on Linux;
* macOS additionally wraps the onedir COLLECT in a BUNDLE so Finder sees a real
  wattracker.app.
"""
import importlib.util
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

root = Path(SPECPATH).parent
IS_WINDOWS = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"


def _load(name):
    """Load a sibling helper by path.

    Never ``import``: this directory is named ``packaging``, and so is a widely
    installed PyPI distribution, so an import would resolve to that one on most
    machines. wattracker-connector.spec loads the same helper the same way.
    """
    path = Path(SPECPATH) / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_wattracker_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _project_version() -> str:
    """Git-derived version, matching the wheel's build metadata."""
    return _load("_version").project_version(root)


def _macos_info_plist(project_version: str, version_helper):
    return {
        "CFBundleShortVersionString": version_helper.macos_short_version(project_version),
        "CFBundleVersion": version_helper.macos_build_version(project_version, root=root),
        "LSUIElement": False,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "13.0",
        "NSBluetoothAlwaysUsageDescription":
            "wattracker connects to your trainer, power meter and heart rate "
            "monitor over Bluetooth during a ride.",
    }


hidden = ["wattracker.server", "PySide6.QtWebEngineWidgets"] + collect_submodules("uvicorn")
# scipy vendors array-api-compat, whose numpy shim pulls two of its own
# submodules through a string-built __import__ so the package stays vendorable:
#
#     __import__(__package__ + ".linalg")
#     __import__(__package__ + ".fft")
#
# PyInstaller's modulegraph is static, so it sees neither. linalg survives by
# accident - a plain `from .linalg import ...` follows two lines later - and fft
# has no such static twin, so it is the one module that goes missing. The build
# still succeeds and the frozen app then dies on first import of scipy.optimize,
# which server.py reaches via races -> metrics.curve. Collect the subpackage.
hidden += collect_submodules("scipy._external.array_api_compat")
# keyring resolves its backend at runtime, so nothing static imports the
# platform vault module. Collecting every backend covers Windows Credential
# Manager (keyring.backends.Windows) and the macOS Keychain
# (keyring.backends.macOS, whose api submodule is ctypes-loaded, not linked).
hidden += collect_submodules("keyring.backends")
# bleak is an optional extra and its backend is resolved at runtime, so nothing
# static imports it. Missing bleak is not a build error: the app feature-detects
# it and the ride page degrades to Simulate.
if IS_WINDOWS or IS_MACOS:
    ble_backend = "bleak.backends.winrt" if IS_WINDOWS else "bleak.backends.corebluetooth"
else:
    ble_backend = "bleak.backends.bluezdbus"
hidden += collect_submodules(ble_backend)

a = Analysis(
    [str(root / "packaging" / "wattracker_entry.py")],
    pathex=[str(root)],
    binaries=[],
    datas=[
        (str(root / "wattracker" / "web" / "templates"), "wattracker/web/templates"),
        (str(root / "wattracker" / "web" / "static"), "wattracker/web/static"),
    ],
    hiddenimports=hidden,
)
# Missing imports only generate warnings. Headless smoke checks cannot
# detect a missing browser helper, so fail the build before shipping it.
if not any(Path(dest).name in ("QtWebEngineProcess", "QtWebEngineProcess.exe")
           for dest, _, _ in a.binaries + a.datas):
    raise RuntimeError("Missing Qt WebEngine helper. Install the desktop extra before freezing.")
if not any(name == "cryptography.hazmat.primitives.asymmetric.ed25519"
           for name, _, _ in a.pure):
    raise RuntimeError("Missing Ed25519 cloud signing support. Install the desktop extra before freezing.")
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="wattracker", console=False)
if IS_WINDOWS:
    restore_exe = EXE(
        pyz, a.scripts, [], exclude_binaries=True,
        name="wattracker-restore", console=True,
    )
    coll = COLLECT(
        exe, restore_exe, a.binaries, a.datas,
        strip=False, upx=False, name="wattracker",
    )
else:
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="wattracker")

if IS_MACOS:
    version_helper = _load("_version")
    project_version = _project_version()
    app = BUNDLE(
        coll,
        name="wattracker.app",
        # Rendered from wattracker/web/static/favicon.svg at 1x and 2x.
        icon=str(Path(SPECPATH) / "wattracker.icns"),
        bundle_identifier="com.wattracker.wattracker",
        version=version_helper.macos_short_version(project_version),
        info_plist=_macos_info_plist(project_version, version_helper),
    )
