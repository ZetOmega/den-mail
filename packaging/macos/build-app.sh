#!/bin/sh
# Build "Den Mail.app" from this checkout on macOS (Apple silicon or Intel, Homebrew).
#
#   brew install gtk4 libadwaita pygobject3 librsvg adwaita-icon-theme python
#   packaging/macos/build-app.sh [destination-dir]      # default: dist/
#
# The bundle holds a copy of the den_mail package and a virtual environment with
# PyObjC (WebKit, notifications) on top of Homebrew's Python, GTK and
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

# Signed with a self-signed certificate made once on this Mac and reused by every build, so
# the designated requirement ("this identifier, signed by that certificate") stays the same
# from one build to the next. The Keychain remembers an "Always Allow" by that requirement:
# with an ad-hoc signature it named the build's code hash, so every rebuild asked again for
# the login password. The certificate lives in a keychain of its own, with a random password
# kept beside it, so signing never needs the login password or a click; it signs nothing but
# local builds of Den Mail. DEN_MAIL_SIGNING_DIR moves it; delete the directory to start over.
SIGNING_DIR=${DEN_MAIL_SIGNING_DIR:-"$HOME/Library/Application Support/Den Mail Signing"}
SIGNING_KC="$SIGNING_DIR/signing.keychain-db"
SIGNING_NAME="Den Mail Local Signing"
if [ ! -f "$SIGNING_KC" ]; then
    echo "Making the signing certificate \"$SIGNING_NAME\" in $SIGNING_DIR (once)"
    mkdir -p "$SIGNING_DIR" && chmod 700 "$SIGNING_DIR"
    TMPCERT=$(mktemp -d)
    (umask 077 && /usr/bin/openssl rand -hex 24 > "$SIGNING_DIR/keychain-password")
    printf '%s\n' "[req]" "distinguished_name = dn" "prompt = no" "x509_extensions = ext" \
        "[dn]" "CN = $SIGNING_NAME" "[ext]" "basicConstraints = critical, CA:false" \
        "keyUsage = critical, digitalSignature" "extendedKeyUsage = critical, codeSigning" \
        > "$TMPCERT/cert.cnf"
    /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 7300 -config "$TMPCERT/cert.cnf" \
        -keyout "$TMPCERT/key.pem" -out "$TMPCERT/cert.pem" 2>/dev/null
    /usr/bin/openssl pkcs12 -export -inkey "$TMPCERT/key.pem" -in "$TMPCERT/cert.pem" \
        -name "$SIGNING_NAME" -passout pass:den-mail -out "$TMPCERT/identity.p12"
    security create-keychain -p "$(cat "$SIGNING_DIR/keychain-password")" "$SIGNING_KC"
    security set-keychain-settings "$SIGNING_KC"            # no auto-lock
    security import "$TMPCERT/identity.p12" -k "$SIGNING_KC" -P den-mail -T /usr/bin/codesign >/dev/null
    security set-key-partition-list -S apple-tool:,apple: -k "$(cat "$SIGNING_DIR/keychain-password")" \
        "$SIGNING_KC" >/dev/null
    rm -rf "$TMPCERT"
fi
security unlock-keychain -p "$(cat "$SIGNING_DIR/keychain-password")" "$SIGNING_KC"

# The Keychain also lists the code allowed in by its hash, and the app's hash changes with
# every build. So the Keychain is only ever used through a small helper (keychain-helper.c),
# compiled and signed once per version of its source and copied unchanged into every build:
# its hash, and so the "Always Allow" given to it, stays.
HELPER_SRC="$ROOT/packaging/macos/keychain-helper.c"
HELPER_CACHE="$SIGNING_DIR/keychain-helper-$(shasum -a 256 "$HELPER_SRC" | cut -c1-16)"
if [ ! -f "$HELPER_CACHE" ]; then
    cc -O2 -o "$HELPER_CACHE.tmp" "$HELPER_SRC" -framework Security -framework CoreFoundation
    codesign --force --keychain "$SIGNING_KC" --sign "$SIGNING_NAME" \
        --identifier io.github.felsenuboot.DenMail.keychain "$HELPER_CACHE.tmp"
    mv "$HELPER_CACHE.tmp" "$HELPER_CACHE"
fi
cp -p "$HELPER_CACHE" "$APP/Contents/MacOS/Den Mail Keychain"

# Not --deep: that would sign the helper again; the bundle's seal takes it as it is.
codesign --force --keychain "$SIGNING_KC" --sign "$SIGNING_NAME" "$APP"
codesign --verify --deep --strict "$APP" || echo "warning: the bundle's signature does not verify strictly" >&2
echo "Done. Move it to /Applications or open it from here: open \"$APP\""
