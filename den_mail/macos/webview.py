"""HTML mail on macOS: a WKWebView laid over a GTK widget.

WebKitGTK has no macOS build, so the reading pane uses the system's own WebKit,
the engine WebKitGTK is built from. The page is rendered by a real WKWebView,
added as a subview of the GTK window's content view and kept exactly over a
placeholder widget (`MacWebView`) that takes part in GTK's layout like the
WebKitGTK view did. That keeps the rendering identical to Linux (same engine,
same sanitised document, same CSS) while GTK stays in charge of everything
around it.

How the two worlds meet:

* Layout. After every frame GTK paints, the placeholder's position, clipped to
  the scrolled windows it sits in, is copied to the native view, so it follows
  scrolling, resizing and card animations in the same frame. Unmapped (a
  hidden stack page, the lock screen, a collapsed card) means hidden.
* Input. GTK's macOS backend takes every event in its window for itself, so the
  native view never sees one. The placeholder handles them instead: scrolling
  stays GTK's, a click on a link opens it in the browser, and text selection,
  double- and triple-click and Copy run in the page through
  `evaluateJavaScript`, which works while the page's own scripts are disabled.
* Stacking. GTK draws libadwaita dialogs and toasts into the same window, below
  any subview. While a dialog is open the page is replaced by a snapshot drawn
  by GTK (so the dialog's dimming covers it); toasts are cut out of the view.
* Security. The same model as on Linux: the sanitised document, page scripts
  off, a non-persistent website data store, inline images through the private
  `fmcid:` scheme, every navigation but the initial load cancelled (links go to
  the browser) and, as a second line behind the sanitiser, a content rule list
  that blocks every remote load until the user allows remote content.
"""

from __future__ import annotations

import json
import logging
import weakref
from collections.abc import Callable
from typing import ClassVar
from urllib.parse import unquote

import gi

gi.require_version("GdkMacos", "4.0")
import AppKit
import Foundation
import objc
import Quartz
import WebKit
from gi.repository import Gdk, GdkMacos, GLib, Graphene, Gtk

log = logging.getLogger(__name__)

CID_SCHEME = "fmcid"
RULE_LIST_ID = "io.github.felsenuboot.DenMail.block-remote"
BLOCK_REMOTE_RULES = json.dumps([
    {"trigger": {"url-filter": "^[a-z][a-z0-9+.-]*://"}, "action": {"type": "block"}},
    {"trigger": {"url-filter": "^fmcid:"}, "action": {"type": "ignore-previous-rules"}},
    {"trigger": {"url-filter": "^about:"}, "action": {"type": "ignore-previous-rules"}},
    {"trigger": {"url-filter": "^data:"}, "action": {"type": "ignore-previous-rules"}},
])

# (email_id, cid, done(bytes | None, mime | None)); set through message_body.set_cid_resolver
resolver: Callable | None = None


def open_uri(uri: str, parent: Gtk.Window | None) -> None:
    """Replaced by den_mail.ui.widgets.open_uri when message_body imports this module."""


_configuration = None
_rule_list = None
_process_pool = None
_keep: set = set()  # Objective-C helpers that must outlive the call that made them

# ------------------------------------------------------------- the page side

# Selection and links run in the page through evaluateJavaScript (page scripts stay off).
_JS_LINK_AT = """(function(x, y) {
  var e = document.elementFromPoint(x, y);
  var a = e && e.closest('a[href]');
  var t = e && (e.closest('img,hr') ? '' : (window.getComputedStyle(e).cursor || ''));
  return JSON.stringify({href: a ? a.href : '', text: !!(e && e !== document.documentElement && e !== document.body), cursor: t});
})(%f, %f)"""
_JS_SELECT_START = """(function(x, y, n) {
  var s = window.getSelection(), r = document.caretRangeFromPoint(x, y);
  window.__denAnchor = r ? [r.startContainer, r.startOffset] : null;
  if (!r) { s.removeAllRanges(); return; }
  s.setBaseAndExtent(r.startContainer, r.startOffset, r.startContainer, r.startOffset);
  if (n === 2) { s.modify('move', 'backward', 'word'); s.modify('extend', 'forward', 'word'); }
  if (n >= 3) { s.modify('move', 'backward', 'paragraphboundary'); s.modify('extend', 'forward', 'paragraphboundary'); }
  if (n >= 2 && s.rangeCount) { var g = s.getRangeAt(0); window.__denAnchor = [g.startContainer, g.startOffset]; }
})(%f, %f, %d)"""
_JS_SELECT_EXTEND = """(function(x, y) {
  var a = window.__denAnchor, r = document.caretRangeFromPoint(x, y);
  if (a && r) window.getSelection().setBaseAndExtent(a[0], a[1], r.startContainer, r.startOffset);
})(%f, %f)"""
_JS_SELECTION = "window.getSelection().toString()"
_JS_SELECT_ALL = "window.getSelection().selectAllChildren(document.body)"
_JS_CLEAR_SELECTION = "window.getSelection().removeAllRanges()"


class _DenCidSchemeHandler(Foundation.NSObject):
    """Serves fmcid://<email>/<cid> from the message's inline parts (WKURLSchemeHandler)."""

    def init(self):
        self = objc.super(_DenCidSchemeHandler, self).init()
        if self is not None:
            self.stopped = set()
        return self

    def webView_startURLSchemeTask_(self, _view, task):
        url = task.request().URL()
        uri = str(url.absoluteString())
        rest = uri.split("://", 1)[1] if "://" in uri else uri.split(":", 1)[1]
        email_id, _, cid = rest.partition("/")
        cid = unquote(cid)
        key = id(task)

        def fail(message: str) -> None:
            task.didFailWithError_(Foundation.NSError.errorWithDomain_code_userInfo_(
                "DenMail", 1, {Foundation.NSLocalizedDescriptionKey: message}))

        def done(data: bytes | None, mime: str | None) -> None:
            if key in self.stopped:
                self.stopped.discard(key)
                return
            try:
                if data is None:
                    fail(f"inline part {cid} not found")
                    return
                response = Foundation.NSURLResponse.alloc().initWithURL_MIMEType_expectedContentLength_textEncodingName_(
                    url, mime or "application/octet-stream", len(data), None)
                task.didReceiveResponse_(response)
                task.didReceiveData_(Foundation.NSData.dataWithBytes_length_(data, len(data)))
                task.didFinish()
            except Exception as e:  # noqa: BLE001 - the view went away meanwhile (an NSException)
                log.debug("inline part %s not delivered: %s", cid, e)

        if resolver is None or not email_id:
            fail("no resolver")
            return
        resolver(email_id, cid, done)

    def webView_stopURLSchemeTask_(self, _view, task):
        self.stopped.add(id(task))


class _DenWebViewDelegate(Foundation.NSObject):
    """Navigation and UI delegate: only the initial load stays in the view; links go to the browser."""

    def initWithOwner_(self, owner):
        self = objc.super(_DenWebViewDelegate, self).init()
        if self is not None:
            self.owner = weakref.ref(owner)
        return self

    @objc.python_method
    def _open(self, url) -> None:
        uri = str(url.absoluteString()) if url is not None else ""
        owner = self.owner()
        if uri and not uri.startswith((CID_SCHEME, "about:")) and owner is not None:
            root = owner.get_root()
            GLib.idle_add(lambda: (open_uri(uri, root if isinstance(root, Gtk.Window) else None), False)[1])

    def webView_decidePolicyForNavigationAction_decisionHandler_(self, _view, action, handler):
        try:
            url = action.request().URL()
            scheme = str(url.scheme() or "") if url is not None else ""
            initial = action.navigationType() == WebKit.WKNavigationTypeOther and scheme in (CID_SCHEME, "about")
            if initial or not action.targetFrame() or not action.targetFrame().isMainFrame():
                handler(WebKit.WKNavigationActionPolicyAllow if initial else WebKit.WKNavigationActionPolicyCancel)
                return
            handler(WebKit.WKNavigationActionPolicyCancel)
            if action.navigationType() == WebKit.WKNavigationTypeLinkActivated:
                self._open(url)
        except Exception:  # an exception here would leave WebKit waiting forever
            log.exception("navigation policy")
            handler(WebKit.WKNavigationActionPolicyCancel)

    def webView_decidePolicyForNavigationResponse_decisionHandler_(self, _view, response, handler):
        handler(WebKit.WKNavigationResponsePolicyAllow if response.canShowMIMEType()
                else WebKit.WKNavigationResponsePolicyCancel)

    def webView_didFinishNavigation_(self, _view, _nav):
        owner = self.owner()
        if owner is not None:
            owner._on_load_finished()

    def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(self, _view, _conf, action, _f):
        self._open(action.request().URL())

    def webViewWebContentProcessDidTerminate_(self, view):
        owner = self.owner()
        if owner is not None:
            log.warning("the web content process ended; reloading the message")
            owner._reload()


class _DenNativeWebView(WebKit.WKWebView):
    """Never the target of an event: GTK delivers them to the placeholder (and would anyway)."""

    def hitTest_(self, _point):
        return None

    def acceptsFirstResponder(self):
        return False


class _DenWebViewClip(AppKit.NSView):
    """Clips the web view to the visible part of the placeholder; flipped like GTK's view."""

    def isFlipped(self):
        return True

    def hitTest_(self, _point):
        return None


def _get_configuration():
    global _configuration, _process_pool
    if _configuration is None:
        conf = WebKit.WKWebViewConfiguration.alloc().init()
        conf.setWebsiteDataStore_(WebKit.WKWebsiteDataStore.nonPersistentDataStore())
        # One web content process for every message view, as the related views do on Linux.
        if hasattr(WebKit, "WKProcessPool"):
            _process_pool = WebKit.WKProcessPool.alloc().init()
            conf.setProcessPool_(_process_pool)
        conf.defaultWebpagePreferences().setAllowsContentJavaScript_(False)
        prefs = conf.preferences()
        prefs.setJavaScriptCanOpenWindowsAutomatically_(False)
        if hasattr(prefs, "setFraudulentWebsiteWarningEnabled_"):
            prefs.setFraudulentWebsiteWarningEnabled_(False)  # no lookups for links in a mail
        if hasattr(prefs, "setElementFullscreenEnabled_"):
            prefs.setElementFullscreenEnabled_(False)
        conf.setMediaTypesRequiringUserActionForPlayback_(WebKit.WKAudiovisualMediaTypeAll)
        handler = _DenCidSchemeHandler.alloc().init()
        _keep.add(handler)
        conf.setURLSchemeHandler_forURLScheme_(handler, CID_SCHEME)
        _configuration = conf
    return _configuration


def _compile_rules() -> None:
    def done(rule_list, error):
        global _rule_list
        if error is not None:
            log.warning("could not compile the remote content rules: %s", error)
            return
        _rule_list = rule_list
        for view in list(MacWebView.instances):
            view._apply_rules()

    store = WebKit.WKContentRuleListStore.defaultStore()
    store.compileContentRuleListForIdentifier_encodedContentRuleList_completionHandler_(
        RULE_LIST_ID, BLOCK_REMOTE_RULES, done)


def warm_up() -> None:
    """Start the web content process and compile the content rules before the first message."""
    if _rule_list is None:
        _compile_rules()
    view = _DenNativeWebView.alloc().initWithFrame_configuration_(((0, 0), (10, 10)), _get_configuration())
    view.loadHTMLString_baseURL_("<!DOCTYPE html><html><body></body></html>", None)
    _keep.add(view)


def _ns_window(widget: Gtk.Widget):
    native = widget.get_native()
    surface = native.get_surface() if native is not None else None
    if surface is None or not isinstance(surface, GdkMacos.MacosSurface):
        return None
    ptr = surface.get_native_window()
    return objc.objc_object(c_void_p=ptr) if ptr else None


def _rect_in(widget: Gtk.Widget, target: Gtk.Widget) -> tuple[float, float, float, float] | None:
    ok, bounds = widget.compute_bounds(target)
    if not ok:
        return None
    return bounds.get_x(), bounds.get_y(), bounds.get_width(), bounds.get_height()


def _intersect(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1))


def _texture_from_image(image) -> Gdk.Texture | None:
    tiff = image.TIFFRepresentation()
    rep = AppKit.NSBitmapImageRep.imageRepWithData_(tiff) if tiff is not None else None
    png = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {}) if rep is not None else None
    if png is None:
        return None
    try:
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(bytes(png)))
    except GLib.Error as e:
        log.debug("snapshot texture: %s", e.message)
        return None


class MacWebView(Gtk.Widget):
    """The placeholder in GTK's layout and the owner of the native WKWebView above it.

    Offers what MessageBody uses of WebKitGTK's view: load_html, set_background_color,
    show_quotes with apply_quotes, and the height that follows the content."""

    __gtype_name__ = "DenMailMacWebView"
    instances: ClassVar[weakref.WeakSet] = weakref.WeakSet()

    def __init__(self):
        super().__init__(focusable=True, vexpand=False, hexpand=True)
        MacWebView.instances.add(self)
        self.show_quotes = False
        self.remote_allowed = False
        self._dark = False
        self._background = (1.0, 1.0, 1.0, 1.0)
        self._html: str | None = None
        self._base: str | None = None
        self._clock = None
        self._clock_handler = 0
        self._adjustment_handlers: list = []
        self._frozen: Gdk.Texture | None = None
        self._frozen_at = (0.0, 0.0, 0.0, 0.0)
        self._freezing = False
        self._last_frame = None
        self._last_width = 0
        self._pending = 0
        self._hover_busy = False
        self._hover_next: tuple[float, float] | None = None
        self._drag_from: tuple[float, float] | None = None
        self._dragged = False
        self._rules_on = False

        # Its own content controller: the remote-content rules are per message, and a copied
        # configuration would otherwise share the controller with every other view.
        conf = _get_configuration().copy()
        conf.setUserContentController_(WebKit.WKUserContentController.alloc().init())
        self._web = _DenNativeWebView.alloc().initWithFrame_configuration_(((0, 0), (100, 100)), conf)
        self._delegate = _DenWebViewDelegate.alloc().initWithOwner_(self)
        self._web.setNavigationDelegate_(self._delegate)
        self._web.setUIDelegate_(self._delegate)
        self._web.setAllowsBackForwardNavigationGestures_(False)
        self._web.setAllowsMagnification_(False)
        if hasattr(self._web, "setInspectable_"):
            self._web.setInspectable_(False)
        self._web.setValue_forKey_(False, "drawsBackground")  # GTK's card shows through, as on Linux
        self._clip = _DenWebViewClip.alloc().initWithFrame_(((0, 0), (0, 0)))
        self._clip.setWantsLayer_(True)
        self._clip.layer().setMasksToBounds_(True)
        self._clip.addSubview_(self._web)
        self._clip.setHidden_(True)
        self._apply_rules()

        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("pressed", self._on_pressed)
        click.connect("released", self._on_released)
        self.add_controller(click)
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.connect("drag-update", self._on_drag_update)
        self.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: self._hover(x, y))
        motion.connect("leave", lambda *_: self.set_cursor(None))
        self.add_controller(motion)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("map", lambda *_: self._attach())
        self.connect("unmap", lambda *_: self._detach())
        self.connect("unrealize", lambda *_: self._clip.removeFromSuperview())

    # ------------------------------------------------------- WebKitGTK subset

    def load_html(self, html: str, base_uri: str) -> None:
        self._html, self._base = html, base_uri
        self._apply_rules()
        self._web.setAppearance_(AppKit.NSAppearance.appearanceNamed_(
            AppKit.NSAppearanceNameDarkAqua if self._dark else AppKit.NSAppearanceNameAqua))
        self._web.loadHTMLString_baseURL_(html, Foundation.NSURL.URLWithString_(base_uri))

    def set_background_color(self, rgba: Gdk.RGBA) -> None:
        self._background = (rgba.red, rgba.green, rgba.blue, rgba.alpha)
        self._dark = (rgba.red + rgba.green + rgba.blue) / 3 < 0.5
        color = Quartz.CGColorCreateSRGB(*self._background)
        self._clip.layer().setBackgroundColor_(color)
        self.queue_draw()

    def apply_quotes(self) -> None:
        self._eval(f"document.body && document.body.classList.toggle('den-show-quotes', "
                   f"{'true' if self.show_quotes else 'false'})")
        self._schedule_measure()

    def evaluate(self, script: str, callback: Callable | None = None) -> None:
        self._eval(script, callback)

    # ---------------------------------------------------------------- page

    def _eval(self, script: str, callback: Callable | None = None) -> None:
        def done(result, error):
            if callback is not None:
                callback(None if error is not None else result)

        self._web.evaluateJavaScript_completionHandler_(script, done)

    def _apply_rules(self) -> None:
        if _rule_list is None:
            return
        controller = self._web.configuration().userContentController()
        want = not self.remote_allowed
        if want and not self._rules_on:
            controller.addContentRuleList_(_rule_list)
        elif not want and self._rules_on:
            controller.removeContentRuleList_(_rule_list)
        self._rules_on = want

    def _reload(self) -> None:
        if self._html is not None and self._base is not None:
            self.load_html(self._html, self._base)

    def _on_load_finished(self) -> None:
        from .. import timing

        timing.mark("open-painted")
        self.apply_quotes()
        self._schedule_measure()
        GLib.timeout_add(400, lambda: (self._measure(), False)[1])
        GLib.timeout_add(1500, lambda: (self._measure(), False)[1])

    def _schedule_measure(self) -> None:
        if not self._pending:
            self._pending = GLib.timeout_add(60, self._measure_cb)

    def _measure_cb(self) -> bool:
        self._pending = 0
        self._measure()
        return False

    def _measure(self) -> None:
        if not self.get_mapped():
            return

        def done(value) -> None:
            try:
                height = int(float(value))
            except (TypeError, ValueError):
                return
            if height > 0 and abs(height - self.get_size_request()[1]) > 2:
                self.set_size_request(-1, min(height + 4, 20000))

        self._eval("Math.max(document.documentElement.offsetHeight, document.body ? document.body.scrollHeight : 0)",
                   done)

    # ----------------------------------------------------------- GTK side

    def do_measure(self, orientation, for_size):
        return 0, 0, -1, -1

    def do_size_allocate(self, width, height, baseline):
        if width != self._last_width:
            self._last_width = width
            self._schedule_measure()
        self._sync()

    def do_snapshot(self, snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        if self._frozen is not None:
            x, y, w, h = self._frozen_at
            rect = Graphene.Rect().init(x, y, w, h)
            snapshot.append_texture(self._frozen, rect)
        elif self._clip.isHidden() and width and height and self._html is not None:
            # Between attaching and the first sync: the background the page will have.
            rgba = Gdk.RGBA()
            rgba.red, rgba.green, rgba.blue, rgba.alpha = self._background
            snapshot.append_color(rgba, Graphene.Rect().init(0, 0, width, height))

    def _attach(self) -> None:
        window = _ns_window(self)
        if window is None:
            return
        content = window.contentView()
        if self._clip.superview() is not content:
            self._clip.removeFromSuperview()
            content.addSubview_(self._clip)
        self._clock = self.get_frame_clock()
        if self._clock is not None and not self._clock_handler:
            # After each painted frame layout is final: move the native view to match.
            self._clock_handler = self._clock.connect("after-paint", lambda *_: self._sync())
        w = self.get_parent()
        while w is not None:
            if isinstance(w, Gtk.ScrolledWindow):
                for adj in (w.get_vadjustment(), w.get_hadjustment()):
                    self._adjustment_handlers.append((adj, adj.connect("value-changed", lambda *_: self._sync())))
            w = w.get_parent()
        self._sync()

    def _detach(self) -> None:
        if self._clock is not None and self._clock_handler:
            self._clock.disconnect(self._clock_handler)
        self._clock, self._clock_handler = None, 0
        for adj, handler in self._adjustment_handlers:
            adj.disconnect(handler)
        self._adjustment_handlers = []
        self._last_frame = None
        self._clip.setHidden_(True)

    def _occluders(self, root: Gtk.Widget) -> list[tuple[float, float, float, float]]:
        """Toasts above this view: GTK draws them into the window, under any subview."""
        from gi.repository import Adw

        rects = []
        w = self.get_parent()
        while w is not None:
            if isinstance(w, Adw.ToastOverlay):
                child = w.get_first_child()
                while child is not None:
                    if child is not w.get_child() and child.get_mapped():
                        rect = _rect_in(child, root)
                        if rect:
                            rects.append(rect)
                    child = child.get_next_sibling()
            w = w.get_parent()
        return rects

    def _sync(self) -> None:
        """Place the native view over this widget's visible part, or hide it."""
        root = self.get_root()
        if not self.get_mapped() or root is None or self._html is None:
            self._set_frame(None)
            return
        dialog = root.get_visible_dialog() if hasattr(root, "get_visible_dialog") else None
        if dialog is not None:
            self._freeze()
            return
        if self._frozen is not None or self._freezing:
            self._thaw()
        rect = _rect_in(self, root)
        if rect is None:
            self._set_frame(None)
            return
        visible = rect
        w = self.get_parent()
        while w is not None and w is not root:
            if isinstance(w, (Gtk.ScrolledWindow, Gtk.Viewport, Gtk.Revealer)) or w.get_overflow() == Gtk.Overflow.HIDDEN:
                bounds = _rect_in(w, root)
                if bounds is not None:
                    visible = _intersect(visible, bounds)
            w = w.get_parent()
        if visible[2] < 1 or visible[3] < 1:
            self._set_frame(None)
            return
        sx, sy = self.get_native().get_surface_transform()
        holes = tuple(r for r in self._occluders(root) if _intersect(r, visible)[2] > 0 and _intersect(r, visible)[3] > 0)
        self._set_frame((visible[0] + sx, visible[1] + sy, visible[2], visible[3],
                         rect[0] - visible[0], rect[1] - visible[1], rect[2], rect[3],
                         tuple((h[0] - visible[0], h[1] - visible[1], h[2], h[3]) for h in holes)))

    def _set_frame(self, frame) -> None:
        if frame == self._last_frame:
            return
        self._last_frame = frame
        Quartz.CATransaction.begin()
        Quartz.CATransaction.setDisableActions_(True)
        try:
            if frame is None:
                self._clip.setHidden_(True)
                return
            x, y, w, h, ox, oy, fw, fh, holes = frame
            if self._clip.superview() is None:
                self._attach()
            self._clip.setFrame_(((x, y), (w, h)))
            self._web.setFrame_(((ox, oy), (fw, fh)))
            if holes:
                path = Quartz.CGPathCreateMutable()
                Quartz.CGPathAddRect(path, None, ((0, 0), (w, h)))
                for hx, hy, hw, hh in holes:
                    Quartz.CGPathAddRect(path, None, ((hx, hy), (hw, hh)))
                mask = Quartz.CAShapeLayer.layer()
                mask.setFillRule_(Quartz.kCAFillRuleEvenOdd)
                mask.setPath_(path)
                self._clip.layer().setMask_(mask)
            else:
                self._clip.layer().setMask_(None)
            if self._clip.isHidden():
                self._clip.setHidden_(False)
                self.queue_draw()
        finally:
            Quartz.CATransaction.commit()

    def _freeze(self) -> None:
        """A dialog is up: show a snapshot drawn by GTK, so the dialog and its dimming cover it."""
        if self._frozen is not None or self._freezing:
            return
        frame = self._last_frame
        if frame is None:
            return
        self._freezing = True
        _x, _y, w, h, ox, oy, _fw, _fh, _holes = frame
        config = WebKit.WKSnapshotConfiguration.alloc().init()
        config.setRect_(((-ox, -oy), (w, h)))
        config.setAfterScreenUpdates_(False)

        def done(image, error) -> None:
            if not self._freezing:
                return
            self._freezing = False
            texture = _texture_from_image(image) if image is not None and error is None else None
            self._frozen = texture
            self._frozen_at = (-ox, -oy, w, h)
            self._set_frame(None)
            self.queue_draw()

        self._web.takeSnapshotWithConfiguration_completionHandler_(config, done)

    def snapshot_visible(self, root: Gtk.Widget, callback: Callable) -> None:
        """`callback(texture | None, (x, y, w, h))`: the visible part of the page, in `root`'s
        coordinates (for the autopilot's screenshots)."""
        frame = self._last_frame
        rect = _rect_in(self, root)
        if frame is None or rect is None:
            callback(None, (0, 0, 0, 0))
            return
        _x, _y, w, h, ox, oy, _fw, _fh, _holes = frame
        config = WebKit.WKSnapshotConfiguration.alloc().init()
        config.setRect_(((-ox, -oy), (w, h)))

        def done(image, error) -> None:
            texture = _texture_from_image(image) if image is not None and error is None else None
            callback(texture, (rect[0] - ox, rect[1] - oy, w, h))

        self._web.takeSnapshotWithConfiguration_completionHandler_(config, done)

    def _thaw(self) -> None:
        self._freezing = False
        if self._frozen is not None:
            self._frozen = None
            self.queue_draw()

    # ---------------------------------------------------------------- input

    def _on_pressed(self, gesture, n_press, x, y) -> None:
        log.debug("pressed %s %s %s", n_press, x, y)
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)  # the card behind must not toggle
        self.grab_focus()
        self._drag_from = (x, y)
        self._dragged = False
        self._eval(_JS_SELECT_START % (x, y, n_press))

    def _on_drag_update(self, _gesture, dx, dy) -> None:
        if self._drag_from is None or (not self._dragged and abs(dx) + abs(dy) < 4):
            return
        self._dragged = True
        self._eval(_JS_SELECT_EXTEND % (self._drag_from[0] + dx, self._drag_from[1] + dy))

    def _on_released(self, _gesture, n_press, x, y) -> None:
        log.debug("released %s %s %s dragged=%s", n_press, x, y, self._dragged)
        if self._dragged or n_press != 1:
            return

        def done(value) -> None:
            try:
                info = json.loads(str(value)) if value is not None else {}
            except ValueError:
                return
            href = info.get("href") or ""
            if href and not href.startswith((CID_SCHEME, "about:")):
                self._eval(_JS_CLEAR_SELECTION)
                root = self.get_root()
                open_uri(href, root if isinstance(root, Gtk.Window) else None)

        self._eval(_JS_LINK_AT % (x, y), done)

    def _hover(self, x: float, y: float) -> None:
        """The pointer and tooltip over links (the URL, as WebKitGTK's status would show it)."""
        if self._hover_busy:
            self._hover_next = (x, y)
            return
        self._hover_busy = True

        def done(value) -> None:
            self._hover_busy = False
            try:
                info = json.loads(str(value)) if value is not None else {}
            except ValueError:
                info = {}
            href = info.get("href") or ""
            self.set_cursor_from_name("pointer" if href else ("text" if info.get("text") else None))
            self.set_tooltip_text(href if href and not href.startswith(CID_SCHEME) else None)
            if self._hover_next is not None:
                nxt, self._hover_next = self._hover_next, None
                self._hover(*nxt)

        self._eval(_JS_LINK_AT % (x, y), done)

    def _on_key(self, _ctrl, keyval, _keycode, state) -> bool:
        primary = state & (Gdk.ModifierType.META_MASK | Gdk.ModifierType.CONTROL_MASK)
        if not primary:
            return False
        name = Gdk.keyval_name(Gdk.keyval_to_lower(keyval))
        if name == "c":
            self.copy_selection()
            return True
        if name == "a":
            self._eval(_JS_SELECT_ALL)
            return True
        return False

    def copy_selection(self) -> None:
        def done(value) -> None:
            text = str(value) if value is not None else ""
            if text:
                self.get_clipboard().set(text)

        self._eval(_JS_SELECTION, done)
