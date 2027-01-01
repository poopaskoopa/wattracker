#!/usr/bin/env python3
"""Register the extracted Linux bundle in the current user's application menu."""
import os
from pathlib import Path


def install(executable: Path, data_home: Path) -> Path:
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise SystemExit(f"Missing executable: {executable}")
    # Desktop Entry Exec quoting is applied before string escaping.
    path = str(executable.resolve())
    if any(char in path for char in "\r\n%"):
        raise SystemExit("Move the bundle to a path without newlines or percent signs.")
    quoted = "".join(("\\" if char in '\\"$`' else "") + char for char in path)
    escaped = quoted.replace("\\", "\\\\")
    menu = data_home / "applications" / "wattracker.desktop"
    menu.parent.mkdir(parents=True, exist_ok=True)
    menu.write_text(
        "[Desktop Entry]\nType=Application\nName=Wattracker\n"
        f'Exec="{escaped}"\n'
        "Icon=applications-sports\nTerminal=false\nCategories=Utility;Sports;\n",
        encoding="utf-8",
    )
    return menu


if __name__ == "__main__":
    home = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    print(install(Path(__file__).resolve().with_name("wattracker"), Path(home).expanduser()))
