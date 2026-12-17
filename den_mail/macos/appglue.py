"""What a Mac expects of an application beyond its windows.

* ``mailto:`` links: Launch Services sends a GetURL Apple Event; it goes to the same
  code as a ``mailto:`` URI on Linux (``FastmailApp._open_mailto``).
* A click on the Dock icon while the window is hidden ("keep running" closed it)
  brings the window back, as GApplication's activate does on Linux.
* The application menu's Preferences… (⌘,) opens Preferences.
"""

from __future__ import annotations

import logging

import AppKit
import Foundation
from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

K_INTERNET_EVENT_CLASS = int.from_bytes(b"GURL", "big")
K_AE_GET_URL = int.from_bytes(b"GURL", "big")
K_CORE_EVENT_CLASS = int.from_bytes(b"aevt", "big")
K_AE_REOPEN = int.from_bytes(b"rapp", "big")
KEY_DIRECT_OBJECT = int.from_bytes(b"----", "big")

_handler = None


class _DenAppleEventHandler(Foundation.NSObject):
    def handleGetURL_withReply_(self, event, _reply):
        url = event.paramDescriptorForKeyword_(KEY_DIRECT_OBJECT)
        uri = str(url.stringValue()) if url is not None else ""
        app = self.app
        GLib.idle_add(lambda: (app.open_uri_from_system(uri), False)[1])

    def handleReopen_withReply_(self, _event, _reply):
        app = self.app
        GLib.idle_add(lambda: (app.activate(), False)[1])


def install(app) -> None:
    """Register the Apple Event handlers and the app menu's Preferences for `app`."""
    global _handler
    _handler = _DenAppleEventHandler.alloc().init()
    _handler.app = app
    manager = Foundation.NSAppleEventManager.sharedAppleEventManager()
    manager.setEventHandler_andSelector_forEventClass_andEventID_(
        _handler, b"handleGetURL:withReply:", K_INTERNET_EVENT_CLASS, K_AE_GET_URL)
    manager.setEventHandler_andSelector_forEventClass_andEventID_(
        _handler, b"handleReopen:withReply:", K_CORE_EVENT_CLASS, K_AE_REOPEN)
    if app.lookup_action("preferences") is None:
        prefs = Gio.SimpleAction.new("preferences", None)
        prefs.connect("activate", lambda *_: app.window and app.window.activate_action("win.preferences", None))
        app.add_action(prefs)
    AppKit.NSApplication.sharedApplication()  # make sure NSApp exists before events arrive
