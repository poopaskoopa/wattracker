#!/usr/bin/env bash
# Package a frozen Linux tree without installing anything on the build host.
set -euo pipefail
bundle=${1:?expected frozen application directory}
version=${2:?expected project version}
output=${3:?expected output directory}
[[ -x "$bundle/wattracker" && -d "$bundle/_internal" ]] || {
    echo "Incomplete frozen application: $bundle" >&2
    exit 1
}
# Debian sorts ~ before a final release. PEP 440's .dev sorts after it.
version=${version/.dev/~dev}
dpkg --validate-version "$version"
arch=$(dpkg --print-architecture)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$output" "$stage/DEBIAN" "$stage/opt/wattracker" "$stage/usr/share/applications"
cp -a "$bundle/wattracker" "$bundle/_internal" "$stage/opt/wattracker/"
cat > "$stage/usr/share/applications/wattracker.desktop" <<'ENTRY'
[Desktop Entry]
Type=Application
Name=Wattracker
Exec=/opt/wattracker/wattracker
Icon=applications-sports
Terminal=false
Categories=Utility;Sports;
ENTRY
cat > "$stage/DEBIAN/control" <<CONTROL
Package: wattracker
Version: $version
Architecture: $arch
Maintainer: Wattracker <wattrackerboss@users.noreply.github.com>
Section: utils
Priority: optional
Installed-Size: $(du -sk "$stage/opt" | cut -f1)
Depends: libc6 (>= 2.39), libstdc++6, libgl1, libegl1, libdbus-1-3, libfontconfig1, libglib2.0-0t64, libnss3, libnspr4, libasound2t64, libx11-6, libx11-xcb1, libxcb1, libxcb-cursor0, libxcb-icccm4, libxcb-image0, libxcb-keysyms1, libxcb-randr0, libxcb-render-util0, libxcb-shape0, libxcb-shm0, libxcb-sync1, libxcb-xfixes0, libxcb-xkb1, libxkbcommon-x11-0, libxcomposite1, libxdamage1, libxfixes3, libxrandr2, libxtst6, libdrm2, libgbm1, libcups2t64
Recommends: bluez, gnome-keyring
Description: Wattracker cycling training desktop application
 Analyze FIT activities, plan workouts and track cycling training locally.
CONTROL
name="wattracker_${version}_${arch}.deb"
dpkg-deb --root-owner-group -Zgzip -z5 --build "$stage" "$output/$name"
(cd "$output" && sha256sum "$name" > "$name.sha256")
