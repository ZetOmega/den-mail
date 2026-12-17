"""Desktop notifications on macOS through the UserNotifications framework.

GLib's Cocoa backend for GNotification still uses NSUserNotificationCenter, which
macOS no longer shows. UNUserNotificationCenter only exists for a process that is
an application bundle, so this works when Den Mail runs from Den Mail.app (see
packaging/macos) and quietly does nothing from a terminal. A click on a
notification opens the message, as `app.open-mail` does on Linux.

macOS asks the user once per bundle ID ("Den Mail would like to send notifications");
the request is made when the switch in Preferences is turned on and at start-up while
it is on, never only when the first mail arrives. Once the user has said no, macOS
never asks again: Preferences then shows the state and a way to System Settings.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import Foundation
from gi.repository import GLib

log = logging.getLogger(__name__)

BUNDLE_ID = "io.github.felsenuboot.DenMail"
SETTINGS_URL = f"x-apple.systempreferences:com.apple.Notifications-Settings.extension?id={BUNDLE_ID}"
# UNAuthorizationStatus, as the words Preferences works with.
STATUSES = {0: "not-determined", 1: "denied", 2: "allowed", 3: "allowed", 4: "allowed"}
_center = None
_delegate = None
_app = None


def available() -> bool:
    bundle = Foundation.NSBundle.mainBundle()
    return bundle is not None and bundle.bundleIdentifier() == BUNDLE_ID


class _DenNotificationDelegate(Foundation.NSObject):
    def userNotificationCenter_willPresentNotification_withCompletionHandler_(self, _c, _n, handler):
        import UserNotifications as UN

        handler(UN.UNNotificationPresentationOptionBanner | UN.UNNotificationPresentationOptionList
                | UN.UNNotificationPresentationOptionSound)

    def userNotificationCenter_didReceiveNotificationResponse_withCompletionHandler_(self, _c, response, handler):
        info = response.notification().request().content().userInfo() or {}
        email_id = info.get("email_id")

        def route() -> bool:
            if _app is None:
                return False
            if email_id:
                _app.activate_action("open-mail", GLib.Variant("s", str(email_id)))
            else:
                _app.activate()
            return False

        GLib.idle_add(route)
        handler()


def setup(app) -> bool:
    """Route notification clicks to `app`. False when not running as a bundle."""
    global _center, _delegate, _app
    if _center is not None:
        _app = app
        return True
    if not available():
        log.info("not running from Den Mail.app: no macOS notifications")
        return False
    import UserNotifications as UN

    _app = app
    _center = UN.UNUserNotificationCenter.currentNotificationCenter()
    _delegate = _DenNotificationDelegate.alloc().init()
    _center.setDelegate_(_delegate)
    return True


def request(app, done: Callable[[str], None] | None = None) -> bool:
    """Ask macOS for permission; the first time it shows its prompt. `done(status)` runs
    on the main loop with "allowed", "denied" or "not-determined". False when not a bundle."""
    if not setup(app):
        return False
    import UserNotifications as UN

    def answered(ok, error) -> None:
        if not ok:
            log.info("notifications not allowed: %s", error)
        else:
            log.info("notifications allowed")
        if done is not None:
            status(app, done)   # the answer itself says nothing about "asked before"

    _center.requestAuthorizationWithOptions_completionHandler_(
        UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound | UN.UNAuthorizationOptionBadge, answered)
    return True


def status(app, done: Callable[[str], None]) -> bool:
    """What macOS allows now; `done(status)` runs on the main loop. False when not a bundle."""
    if not setup(app):
        return False

    def got(settings) -> None:
        word = STATUSES.get(int(settings.authorizationStatus()), "not-determined")
        GLib.idle_add(lambda: (done(word), False)[1])

    _center.getNotificationSettingsWithCompletionHandler_(got)
    return True


def open_settings() -> None:
    """System Settings → Notifications, at Den Mail where macOS can go that far."""
    import AppKit

    url = Foundation.NSURL.URLWithString_(SETTINGS_URL)
    if not AppKit.NSWorkspace.sharedWorkspace().openURL_(url):
        AppKit.NSWorkspace.sharedWorkspace().openURL_(
            Foundation.NSURL.URLWithString_("x-apple.systempreferences:com.apple.Notifications-Settings.extension"))


def send(app, ident: str, title: str, body: str | None = None, icon: Path | None = None,
         email_id: str | None = None) -> bool:
    """Show a notification; False when this process cannot (the caller falls back to GLib)."""
    if not setup(app):
        return False
    import UserNotifications as UN

    content = UN.UNMutableNotificationContent.alloc().init()
    content.setTitle_(title)
    if body:
        content.setBody_(body)
    content.setSound_(UN.UNNotificationSound.defaultSound())
    content.setUserInfo_({"email_id": email_id} if email_id else {})
    if icon is not None and Path(icon).exists():
        # The attachment is moved into the notification store, so hand it a copy.
        import shutil
        import tempfile

        copy = Path(tempfile.mkdtemp(prefix="den-mail-notify-")) / Path(icon).name
        shutil.copyfile(icon, copy)
        attachment, error = UN.UNNotificationAttachment.attachmentWithIdentifier_URL_options_error_(
            "logo", Foundation.NSURL.fileURLWithPath_(str(copy)), None, None)
        if attachment is not None:
            content.setAttachments_([attachment])
        else:
            log.debug("notification logo not attached: %s", error)
    request = UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(ident, content, None)

    def added(error) -> None:
        if error is not None:
            log.warning("notification not shown: %s", error)
        else:
            log.info("notification %s handed to the notification centre", ident)

    _center.addNotificationRequest_withCompletionHandler_(request, added)
    return True

