"""Exercise the menu installer with a relocated, extracted Linux bundle."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != "posix", reason="Linux executable permissions")
def test_linux_menu_installer(tmp_path):
    bundle = tmp_path / "Local Apps"
    bundle.mkdir()
    menu = tmp_path / "xdg/applications/wattracker.desktop"
    source = Path(__file__).resolve().parents[1] / "packaging/install-linux-menu.py"
    launcher = shutil.copy(source, bundle / "install-menu")
    env = dict(os.environ, XDG_DATA_HOME=str(tmp_path / "xdg"))
    command = [sys.executable, launcher]
    assert subprocess.run(command, env=env).returncode != 0
    assert not menu.exists()
    executable = bundle / "wattracker"
    executable.touch(mode=0o755)
    subprocess.run(command, env=env, check=True)
    lines = menu.read_text().splitlines()
    assert f'Exec="{executable.resolve()}"' in lines
    assert "Terminal=false" in lines


@pytest.mark.skipif(os.name != "posix", reason="Linux package staging")
def test_deb_stages_desktop_and_frozen_tree(tmp_path):
    source = Path(__file__).resolve().parents[1] / "packaging/build-deb.sh"
    bundle = tmp_path / "Frozen Application"
    output = tmp_path / "release"
    internal = bundle / "_internal"
    internal.mkdir(parents=True)
    (internal / "library").touch()
    (internal / "link").symlink_to("library")
    (bundle / "install-menu").touch()
    # Capture the actual staging tree even on hosts without Debian tools.
    tools = tmp_path / "bin"
    tools.mkdir()
    scripts = {
        "dpkg": 'if [ "$1" = --print-architecture ]; then echo amd64; fi',
        "dpkg-deb": 'cp -R "$5" "$CAPTURE"; touch "$6"',
        "sha256sum": 'test -f "$1" && echo "checksum  $1"',
    }
    for name, body in scripts.items():
        command = tools / name
        command.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        command.chmod(0o755)
    stage = tmp_path / "stage"
    env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", CAPTURE=str(stage))
    build = [str(source), str(bundle), "1.2.3.dev42", str(output)]
    assert subprocess.run(build, env=env).returncode != 0
    (bundle / "wattracker").touch(mode=0o755)
    subprocess.run(build, env=env, check=True)
    assert (output / "wattracker_1.2.3~dev42_amd64.deb.sha256").is_file()
    metadata = (stage / "DEBIAN/control").read_text()
    assert "Version: 1.2.3~dev42" in metadata
    assert "Architecture: amd64" in metadata
    assert "libxcb-cursor0" in metadata
    entry = (stage / "usr/share/applications/wattracker.desktop").read_text()
    assert "Exec=/opt/wattracker/wattracker\n" in entry
    assert "Terminal=false" in entry
    installed = stage / "opt/wattracker"
    assert os.access(installed / "wattracker", os.X_OK)
    assert (installed / "_internal/link").is_symlink()
    assert not (installed / "install-menu").exists()
