"""The macOS glue (den_mail/macos): Keychain, lock hooks and the WKWebView body."""

from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")


def test_keychain_round_trip():
    from den_mail.macos import keychain

    account = "den-mail-test-suite"
    try:
        assert keychain.store_secret(account, "first", "Den Mail test")
        assert keychain.load_secret(account) == "first"
        assert keychain.store_secret(account, "second", "Den Mail test")  # an update, not a duplicate
        assert keychain.load_secret(account) == "second"
    finally:
        keychain.clear_secret(account)
    assert keychain.load_secret(account) is None


FAKE_HELPER = """#!/bin/sh
# Stands in for Den Mail Keychain: one secret per account, kept as a file.
store="$FAKE_KEYCHAIN"
case "$1" in
  get) [ -f "$store/$2" ] || exit 1; cat "$store/$2" ;;
  set) cat > "$store/$2"; printf '%s' "$3" > "$store/$2.label" ;;
  delete) rm -f "$store/$2" "$store/$2.label" ;;
  *) echo "keychain lookup failed: OSStatus -25293" >&2; exit 2 ;;
esac
"""


def test_the_bundle_goes_through_its_keychain_helper(tmp_path, monkeypatch, caplog):
    from den_mail.macos import keychain

    (tmp_path / "Contents/MacOS").mkdir(parents=True)
    (tmp_path / "Contents/Resources").mkdir()
    helper = tmp_path / "Contents/MacOS" / keychain.HELPER_NAME
    helper.write_text(FAKE_HELPER)
    helper.chmod(0o755)
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("DEN_MAIL_BUNDLE", str(tmp_path / "Contents/Resources"))
    monkeypatch.setenv("FAKE_KEYCHAIN", str(store))
    monkeypatch.delenv("DEN_MAIL_TOKEN", raising=False)

    assert keychain.load_token("work") is None
    assert keychain.store_token("tök€n", "work")
    assert keychain.load_token("work") == "tök€n"
    assert (store / "work.label").read_text() == "Den Mail API token (work)"
    keychain.clear_token("work")
    assert keychain.load_token("work") is None
    assert not caplog.records

    helper.write_text("#!/bin/sh\necho 'answers only to Den Mail' >&2; exit 3\n")
    assert keychain.load_secret("x") is None
    assert "answers only to Den Mail" in caplog.text


def test_secrets_module_uses_the_keychain():
    from den_mail import secrets
    from den_mail.macos import keychain

    assert secrets.load_token is keychain.load_token
    assert secrets.store_secret is keychain.store_secret


def test_lock_offers_the_system_prompt_and_no_keyring():
    from den_mail import lock

    assert lock.policy_installed()
    assert lock.method(_Config({})) == lock.METHOD_SYSTEM
    assert not lock.keyring_available()


class _Config(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def _serve():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "image/gif")
            self.end_headers()
            self.wfile.write(b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00"
                             b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")

        def log_message(self, *_a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, hits


def _render(html: str, allow_remote: bool, script: str):
    """Load `html` in a MacWebView inside a window, return the result of `script`."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

    from den_mail.macos import webview

    Gtk.init()
    webview.warm_up()
    loop = GLib.MainLoop()
    result = {}
    win = Gtk.Window(default_width=400, default_height=300)
    view = webview.MacWebView()
    view.remote_allowed = allow_remote
    win.set_child(view)
    win.present()

    def finished():
        GLib.timeout_add(1200, lambda: (view.evaluate(script, lambda v: (result.setdefault("v", v), loop.quit())),
                                       False)[1])

    view._on_load_finished = finished

    def start():
        if webview._rule_list is None:
            return True  # the rules compile asynchronously
        view._apply_rules()
        view.load_html(html, "fmcid://test/")
        return False

    GLib.timeout_add(50, start)
    GLib.timeout_add_seconds(15, loop.quit)
    loop.run()
    win.destroy()
    return result.get("v"), view


@pytest.mark.parametrize("allowed", [False, True])
def test_remote_loads_are_blocked_until_allowed(allowed):
    server, hits = _serve()
    try:
        url = f"http://127.0.0.1:{server.server_port}/pixel.gif"
        value, _view = _render(f'<img id="i" src="{url}">', allowed,
                               "document.getElementById('i').naturalWidth")
        assert value is not None
        assert (int(value) == 1) is allowed
        assert bool(hits) is allowed
    finally:
        server.shutdown()


def test_page_scripts_do_not_run():
    value, _view = _render("<body><script>document.body.dataset.ran = 'yes'</script></body>", False,
                           "document.body.dataset.ran || 'no'")
    assert value == "no"


def test_selection_and_links_through_the_placeholder():
    """GTK delivers the clicks; the placeholder selects text and finds links in the page."""
    from den_mail.macos import webview

    html = ('<body style="margin:0;font:16px/20px sans-serif"><p style="margin:0">alpha beta gamma</p>'
            '<p style="margin:0"><a href="https://example.com/x">a link</a></p></body>')
    js = "(" + (webview._JS_SELECT_START % (60, 10, 2)) + ", window.getSelection().toString())"
    value, _view = _render(html, False, js)
    assert str(value).strip() == "beta"
    js = "(" + (webview._JS_SELECT_START % (1, 10, 1)) + ", " + (webview._JS_SELECT_EXTEND % (300, 10)) \
        + ", window.getSelection().toString())"
    value, _view = _render(html, False, js)
    assert str(value).strip() == "alpha beta gamma"
    at_link = webview._JS_LINK_AT.replace(
        "(%f, %f)", "(document.querySelector('a').getBoundingClientRect().left + 2, "
                    "document.querySelector('a').getBoundingClientRect().top + 5)")
    value, _view = _render(html, False, at_link)
    assert '"href":"https://example.com/x"' in str(value)
    value, _view = _render(html, False, webview._JS_LINK_AT % (300, 10))
    assert '"href":""' in str(value)


def test_screen_lock_notification_reaches_the_gtk_main_loop(monkeypatch):
    """Distributed notifications arrive although GTK, not Cocoa, runs the main loop."""
    import subprocess

    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

    from den_mail.macos import session

    name = "io.github.felsenuboot.DenMail.test-lock"
    monkeypatch.setattr(session, "_EXTRA_NAMES", (name,))
    Gtk.init()
    loop = GLib.MainLoop()
    fired = []
    session.watch_screen_lock(lambda: (fired.append(True), loop.quit()))
    post = ("import Foundation; Foundation.NSDistributedNotificationCenter.defaultCenter()"
            f".postNotificationName_object_userInfo_deliverImmediately_({name!r}, None, None, True)")
    GLib.timeout_add(300, lambda: (subprocess.run([sys.executable, "-c", post], check=True), False)[1])
    GLib.timeout_add_seconds(8, loop.quit)
    loop.run()
    assert fired


class _FakeCenter:
    """UNUserNotificationCenter's two calls Preferences uses, answering at once."""

    def __init__(self, status: int, grant: bool):
        self.status, self.grant, self.requests = status, grant, 0

    def requestAuthorizationWithOptions_completionHandler_(self, _options, handler):
        self.requests += 1
        if self.status == 0:     # the prompt: the user answers
            self.status = 2 if self.grant else 1
        handler(self.status == 2, None)

    def getNotificationSettingsWithCompletionHandler_(self, handler):
        status = self.status

        class Settings:
            def authorizationStatus(self):
                return status

        handler(Settings())


@pytest.mark.parametrize(("start", "grant", "expected"), [
    (0, True, "allowed"),       # first time: the prompt, then allowed
    (0, False, "denied"),       # first time: the user says no
    (1, True, "denied"),        # said no before: macOS does not ask again
    (2, False, "allowed"),
])
def test_notification_permission_is_asked_and_reported(monkeypatch, start, grant, expected):
    from gi.repository import GLib

    from den_mail.macos import notify

    center = _FakeCenter(start, grant)
    monkeypatch.setattr(notify, "_center", center)   # set up already, as in Den Mail.app
    monkeypatch.setattr(notify, "setup", lambda _app: True)
    seen: list[str] = []
    assert notify.request(object(), seen.append)
    ctx = GLib.MainContext.default()
    while not seen and ctx.iteration(False):
        pass
    assert seen == [expected] and center.requests == 1
    seen.clear()
    assert notify.status(object(), seen.append)
    while not seen and ctx.iteration(False):
        pass
    assert seen == [expected]


def test_notifications_need_the_bundle(monkeypatch):
    from den_mail.macos import notify

    monkeypatch.setattr(notify, "_center", None)
    monkeypatch.setattr(notify, "available", lambda: False)
    assert not notify.request(object()) and not notify.status(object(), lambda _s: None)
    assert notify.SETTINGS_URL.endswith("id=io.github.felsenuboot.DenMail")
