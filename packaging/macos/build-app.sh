#!/bin/sh
# Build "Den Mail.app" from this checkout on macOS (Apple silicon or Intel, Homebrew).
#
#   brew install gtk4 libadwaita pygobject3 librsvg adwaita-icon-theme python
#   packaging/macos/build-app.sh [destination-dir]      # default: dist/
#
# The bundle holds a copy of the den_mail package and a virtual environment with
# PyObjC (WebKit, Keychain, notifications) on top of Homebrew's Python, GTK and
# libadwaita, which it keeps using from /opt/homebrew. Rebuild after `git pull`.
set -eu

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DEST=${1:-"$ROOT/dist"}
BREW=$(brew --prefix)
PY="$BREW/bin/python3"
PYVER=$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
VERSION=$("$PY" -c "import re; print(re.search(r'VERSION = \"(.+)\"', open('$ROOT/den_mail/__init__.py').read())[1])")
APP="$DEST/Den Mail.app"
RES="$APP/Contents/Resources"

"$PY" -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")' || {
    echo "GTK 4 / libadwaita for $PY missing: brew install gtk4 libadwaita pygobject3" >&2; exit 1; }

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$RES"

echo "Python $PYVER, Den Mail $VERSION -> $APP"
"$PY" -m venv --system-site-packages "$RES/venv"
"$RES/venv/bin/pip" install --quiet --disable-pip-version-check \
    pyobjc-framework-WebKit pyobjc-framework-Security pyobjc-framework-LocalAuthentication \
    pyobjc-framework-UserNotifications pyobjc-framework-Quartz setproctitle

# The venv's python links to Homebrew, outside the bundle; a link that leaves the bundle
# breaks its seal (codesign --verify --strict), and macOS's notification centre then has no
# trustworthy identity to ask the user about. A copy of the small launcher binary does not.
PYLINK="$RES/venv/bin/python$PYVER"
if [ -L "$PYLINK" ]; then
    cp "$(readlink -f "$PYLINK")" "$PYLINK.copy" && mv -f "$PYLINK.copy" "$PYLINK"
fi

cp -R "$ROOT/den_mail" "$RES/den_mail"
find "$RES/den_mail" -name __pycache__ -prune -exec rm -rf {} +
"$RES/venv/bin/python3" -m compileall -q "$RES/den_mail"

sed -e "s/@VERSION@/$VERSION/g" -e "s|@BREW_LIB@|$BREW/lib|g" "$ROOT/packaging/macos/Info.plist" > "$APP/Contents/Info.plist"

# The executable: a small C program embedding the interpreter (see launcher.c).
cc -O2 -DBREW_LIB="\"$BREW/lib\"" -o "$APP/Contents/MacOS/Den Mail" "$ROOT/packaging/macos/launcher.c" \
    $("$BREW/bin/python3-config" --cflags --embed | sed 's/-arch [a-z0-9_]*//g') \
    $("$BREW/bin/python3-config" --ldflags --embed)

rm -rf "$APP/Contents/MacOS/Den Mail.dSYM"

# The icon, from the same SVG the Linux desktop uses.
ICONSET=$(mktemp -d)/DenMail.iconset
mkdir -p "$ICONSET"
for size in 16 32 128 256 512; do
    rsvg-convert -w $size -h $size "$ROOT/data/io.github.felsenuboot.DenMail.svg" -o "$ICONSET/icon_${size}x${size}.png"
    rsvg-convert -w $((size * 2)) -h $((size * 2)) "$ROOT/data/io.github.felsenuboot.DenMail.svg" \
        -o "$ICONSET/icon_${size}x${size}@2x.png"
done
iconutil -c icns "$ICONSET" -o "$RES/DenMail.icns"

# Ad-hoc signature, so the Keychain and the notification centre recognise the app across launches.
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP" || echo "warning: the bundle's signature does not verify strictly" >&2
echo "Done. Move it to /Applications or open it from here: open \"$APP\""
