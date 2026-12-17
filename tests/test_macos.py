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
        GLib.timeout_add(500, lambda: (view.evaluate(script, lambda v: (result.setdefault("v", v), loop.quit())),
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
