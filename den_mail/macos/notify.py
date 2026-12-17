"""Desktop notifications on macOS through the UserNotifications framework.

GLib's Cocoa backend for GNotification still uses NSUserNotificationCenter, which
macOS no longer shows. UNUserNotificationCenter only exists for a process that is
an application bundle, so this works when Den Mail runs from Den Mail.app (see
packaging/macos) and quietly does nothing from a terminal. A click on a
notification opens the message, as `app.open-mail` does on Linux.
"""

from __future__ import annotations

import logging
from pathlib import Path

import Foundation
from gi.repository import GLib

log = logging.getLogger(__name__)

BUNDLE_ID = "io.github.felsenuboot.DenMail"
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
    """Ask for permission once and route clicks to `app`. False when not running as a bundle."""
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

    def granted(ok, error) -> None:
        if not ok:
            log.info("notifications not allowed: %s", error)

    _center.requestAuthorizationWithOptions_completionHandler_(
        UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound | UN.UNAuthorizationOptionBadge, granted)
    return True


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

