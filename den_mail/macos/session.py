"""The lock's system hooks on macOS: LocalAuthentication for the system prompt (Touch ID,
an Apple Watch or the login password, whatever the Mac offers) instead of polkit, and the
screen-lock notifications instead of logind's Lock and the ScreenSaver's ActiveChanged."""

from __future__ import annotations

import logging
from collections.abc import Callable

import Foundation
import LocalAuthentication
import objc
from gi.repository import GLib

log = logging.getLogger(__name__)

REASON = "unlock Den Mail"
_observers: list = []
_EXTRA_NAMES: tuple[str, ...] = ()  # tests add a name of their own


def can_authenticate() -> bool:
    """Whether the Mac can ask its owner at all (it can unless no password is set)."""
    ok, _err = LocalAuthentication.LAContext.alloc().init().canEvaluatePolicy_error_(
        LocalAuthentication.LAPolicyDeviceOwnerAuthentication, None)
    return bool(ok)


def authenticate(on_result: Callable[[bool, str | None], None]) -> None:
    """Show the system prompt; `on_result(authorized, error)` on the GLib main loop.
    A cancelled prompt reports no error, as a closed polkit dialog does."""
    context = LocalAuthentication.LAContext.alloc().init()

    def reply(success, error) -> None:
        message = None
        if not success and error is not None and error.code() not in (
                LocalAuthentication.LAErrorUserCancel, LocalAuthentication.LAErrorSystemCancel,
                LocalAuthentication.LAErrorAppCancel):
            message = str(error.localizedDescription())
            log.warning("authentication failed: %s", message)
        GLib.idle_add(on_result, bool(success), message)

    _observers.append(context)  # keep the context alive until it answers
    context.evaluatePolicy_localizedReason_reply_(LocalAuthentication.LAPolicyDeviceOwnerAuthentication,
                                                  REASON, reply)


class _DenScreenLockObserver(Foundation.NSObject):
    def initWithCallback_(self, callback):
        self = objc.super(_DenScreenLockObserver, self).init()
        if self is not None:
            self.callback = callback
        return self

    def fire_(self, _note) -> None:
        GLib.idle_add(lambda: (self.callback(), False)[1])


def watch_screen_lock(on_lock: Callable[[], None]) -> list:
    """Call `on_lock` when the screen locks, the screen saver starts, the user switches away
    (fast user switching) or the Mac goes to sleep. Returns tokens for the caller to keep."""
    observer = _DenScreenLockObserver.alloc().initWithCallback_(on_lock)
    distributed = Foundation.NSDistributedNotificationCenter.defaultCenter()
    for name in ("com.apple.screenIsLocked", "com.apple.screensaver.didstart", *_EXTRA_NAMES):
        # AppKit holds distributed notifications back while the app is not active, which is
        # exactly when the screen locks: ask for them at once.
        distributed.addObserver_selector_name_object_suspensionBehavior_(
            observer, b"fire:", name, None, Foundation.NSNotificationSuspensionBehaviorDeliverImmediately)
    try:
        import AppKit

        workspace = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()
        for name in (AppKit.NSWorkspaceSessionDidResignActiveNotification, AppKit.NSWorkspaceWillSleepNotification):
            workspace.addObserver_selector_name_object_(observer, b"fire:", name, None)
    except ImportError:
        pass
    _observers.append(observer)
    global _pump
    if not _pump:
        # GTK's event loop takes the window events from AppKit but never runs the Cocoa run
        # loop's other sources, which is where distributed notifications arrive: give it a
        # turn now and then. A lock that follows a second later is soon enough.
        _pump = GLib.timeout_add_seconds(1, _run_cocoa_sources)
    return [observer]


_pump = 0


def _run_cocoa_sources() -> bool:
    Foundation.NSRunLoop.currentRunLoop().runMode_beforeDate_(Foundation.NSDefaultRunLoopMode,
                                                              Foundation.NSDate.distantPast())
    return True
