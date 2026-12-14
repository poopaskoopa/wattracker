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
