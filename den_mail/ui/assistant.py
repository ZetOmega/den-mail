"""The Assistant page of Preferences (#69): which language model, where, with what key.

The provider combo says which providers can be used as things stand (a key in the
keyring, Ollama answering). The model combo is filled from the provider
itself on a worker thread: Ollama's pulled models, the OpenAI-compatible and Anthropic
model lists. Where a model takes an effort level, the
effort combo offers the levels it takes. Every row saves as it changes; nothing waits
for Enter, so closing the dialog keeps what was typed.
"""

from __future__ import annotations

import threading

from gi.repository import Adw, GLib, Gtk

from .. import llm
from ..llm.http import host_of
from .preferences import advanced_row

LIMIT_RANGE = (1, 5000, 10)
AUTO_MODES = ["off", "opened", "new"]   # the "Summarise automatically" choice (#115)
SAVE_DELAY_MS = 600                     # typing pauses this long before a text row is saved
EFFORT_TITLES = {"off": "Off", "minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High",
                 "xhigh": "Extra high", "max": "Maximum"}


def effort_choices(models: list[llm.ModelInfo] | None, model_id: str, default_id: str) -> tuple[str, ...]:
    """The effort levels the chosen model takes ("" stands for the provider's default model)."""
    wanted = model_id or default_id
    for m in models or []:
        if m.id == wanted:
            return m.efforts
    return ()


def assistant_page(dialog: Adw.PreferencesDialog, config, assistant: llm.Assistant) -> Adw.PreferencesPage:
    page = Adw.PreferencesPage(title="Assistant", icon_name="fm-assistant-symbolic", name="assistant")
    keys = list(llm.PROVIDERS)

    group = Adw.PreferencesGroup(
        title="Language model",
        description="Summaries and other features ask a language model, only when you use them.")
    page.add(group)

    enable = Adw.SwitchRow(title="Use an assistant", active=config.get("assistant_enabled", False))
    group.add(enable)

    # -- provider, with whether it can be used right now

    avail: dict[str, tuple[bool, str]] = {k: (False, "") for k in keys}
    avail_labels: dict[str, Gtk.Label] = {}

    provider = Adw.ComboRow(title="Provider", model=Gtk.StringList.new([llm.PROVIDERS[k].title for k in keys]))
    provider.set_list_factory(_provider_factory(keys, avail, avail_labels))
    current = str(config.get("assistant_provider") or llm.DEFAULT_PROVIDER)
    provider.set_selected(keys.index(current) if current in keys else 0)
    group.add(provider)

    url = Adw.EntryRow(title="Server URL", text=config.get("assistant_url") or "")
    group.add(url)
    key = Adw.PasswordEntryRow(title="API key", show_apply_button=True)
    group.add(key)

    # -- model and effort, from the provider's own list

    model = Adw.ComboRow(title="Model", model=Gtk.StringList.new([]))
    model.set_use_subtitle(False)
    spinner = Adw.Spinner(valign=Gtk.Align.CENTER, visible=False)
    reload_btn = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text="Ask the provider for its models again")
    reload_btn.add_css_class("flat")
    model.add_suffix(spinner)
    model.add_suffix(reload_btn)
    group.add(model)
    typed_model = Adw.EntryRow(title="Model name", text=config.get("assistant_model") or "")
    group.add(typed_model)

    effort = Adw.ComboRow(title="Effort", model=Gtk.StringList.new([]),
                          subtitle="How long the model may think before it answers; more costs more")
    group.add(effort)

    auto = Adw.ComboRow(title="Summarise automatically", model=Gtk.StringList.new(
        ["Never", "The conversations I open", "Also new mail as it arrives"]))
    auto.set_subtitle("Short threads are skipped; the daily limit applies; the cache is never summarised as a whole")
    auto.set_selected(AUTO_MODES.index(config.get("auto_summarise", "off")) if config.get("auto_summarise") in AUTO_MODES else 0)
    auto.connect("notify::selected", lambda r, _p: config.set("auto_summarise", AUTO_MODES[r.get_selected()]))
    group.add(auto)

    prompt_row = Adw.ActionRow(title="Summary prompt", activatable=True)
    prompt_row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
    prompt_row.connect("activated", lambda _r: edit_summary_prompt(dialog, config, prompt_row))
    _show_prompt_state(prompt_row, config)
    group.add(prompt_row)

    limit = Adw.SpinRow.new_with_range(*LIMIT_RANGE)
    limit.set_title("Requests per day")
    limit.set_subtitle("All features together; the status bar counts them")
    limit.set_value(assistant.limit)
    group.add(advanced_row(limit))

    where = Adw.ActionRow(title="Where the mail text and attachments go")
    where_icon = Gtk.Image()
    where.add_prefix(where_icon)
    group.add(where)

    connection = Adw.ActionRow(title="Connection", subtitle="Not tested yet")
    test = Gtk.Button(label="Test", valign=Gtk.Align.CENTER)
    connection.add_suffix(test)
    group.add(connection)

    today = Adw.PreferencesGroup(title="Today")
    usage = Adw.ActionRow(title="Requests", subtitle=assistant.describe())
    today.add(usage)
    page.add(today)

    # -- state shared by the handlers below

    state = {"models": None, "model_ids": [], "efforts": (), "generation": 0, "quiet": False,
             "url_timer": 0, "model_timer": 0}

    def spec() -> llm.Spec:
        return llm.PROVIDERS[keys[provider.get_selected()]]

    def set_availability(k: str, ok: bool, text: str) -> None:
        avail[k] = (ok, text)
        label = avail_labels.get(k)
        if label is not None:
            _show_availability(label, ok, text)
        if k == spec().key:
            provider.set_subtitle(text)

    def check_availability() -> None:
        _s, u, _m = llm.settings(config)
        for k in keys:
            s = llm.PROVIDERS[k]
            set_availability(k, *llm.availability(s, u if k == spec().key else _remembered_url(config, k)))
        ollama = llm.PROVIDERS["ollama"]
        ollama_url = u if spec().key == "ollama" else (_remembered_url(config, "ollama") or ollama.default_url)

        def probe():   # whether Ollama answers says more than "on this machine"
            try:
                found = ollama.factory(ollama_url, "", None).models()
                verdict = (True, f"Running, {len(found)} models" if found else "Running, no models pulled yet")
            except llm.LLMError:
                verdict = (False, "Not running")
            GLib.idle_add(lambda: (set_availability("ollama", *verdict), False)[1])

        threading.Thread(target=probe, name="assistant-ollama-probe", daemon=True).start()

    # -- the rows follow the chosen provider

    def refresh() -> None:
        s, u, _m = llm.settings(config)
        url.set_tooltip_text(f"Blank: {s.default_url}")
        typed_model.set_tooltip_text(f"Blank: {s.default_model}")
        key.set_visible(s.needs_key)
        stored = bool(llm.load_key(s.key)) if s.needs_key else False
        key.set_title("API key (stored; type to replace)" if stored else "API key (kept in the keyring)")
        if llm.is_local(u):
            where.set_subtitle(f"Mail text and attachments stay on this machine: {u} is local")
            where_icon.set_from_icon_name("fm-shield-symbolic")
        else:
            where.set_subtitle(f"Mail text and attachments leave this machine for {host_of(u)}")
            where_icon.set_from_icon_name("dialog-warning-symbolic")
        usage.set_subtitle(assistant.describe())
        provider.set_subtitle(avail.get(s.key, (False, ""))[1])
        assistant.reset()

    # -- the model list, fetched on a thread

    def show_models(models: list[llm.ModelInfo] | None, note: str, failed: bool = False) -> None:
        s, _u, _m = llm.settings(config)
        chosen = str(config.get("assistant_model") or "").strip()
        state["models"] = models
        state["quiet"] = True
        try:
            ids = [""] + [mi.id for mi in models or []]
            titles = [f"Default ({s.default_model})"]
            titles += [mi.title for mi in models or []]
            if chosen and chosen not in ids:          # keep a typed or no longer listed model choosable
                ids.append(chosen)
                titles.append(f"{chosen} (not listed)")
            state["model_ids"] = ids
            model.set_model(Gtk.StringList.new(titles))
            model.set_selected(ids.index(chosen) if chosen in ids else 0)
        finally:
            state["quiet"] = False
        model.set_subtitle(note)
        model.remove_css_class("error")
        if failed:
            model.add_css_class("error")
        # The list is what to pick from; when there is none, the model can still be typed.
        typed_model.set_visible(not models)
        if typed_model.get_text().strip() != chosen:
            typed_model.set_text(chosen)
        show_efforts()

    def load_models(*_a) -> None:
        state["generation"] += 1
        generation = state["generation"]
        s, _u, _m = llm.settings(config)
        if s.needs_key and not llm.is_local(llm.settings(config)[1]) and not llm.load_key(s.key):
            show_models(None, "Add an API key to see the models")
            return
        spinner.set_visible(True)
        reload_btn.set_sensitive(False)
        model.set_subtitle("Loading the models…")

        def run():
            try:
                found = llm.build(config).models()
                result = (found, f"{len(found)} models from {s.title}" if found else
                          f"{s.title} lists no models; type the name below", not found)
            except llm.LLMError as e:
                result = (None, f"Could not list the models: {e}", True)
            GLib.idle_add(done, result)

        def done(result) -> bool:
            if generation == state["generation"]:   # a newer request supersedes this one
                spinner.set_visible(False)
                reload_btn.set_sensitive(True)
                show_models(*result)
            return False

        threading.Thread(target=run, name="assistant-models", daemon=True).start()

    def on_model(_r, _p) -> None:
        if state["quiet"]:
            return
        i = model.get_selected()
        if 0 <= i < len(state["model_ids"]):
            chosen = state["model_ids"][i]
            config.set("assistant_model", chosen)
            typed_model.set_text(chosen)
            # An effort level the new model does not take would make every request fail.
            levels = effort_choices(state["models"], chosen, spec().default_model)
            if llm.effort(config) and llm.effort(config) not in levels:
                config.set("assistant_effort", "")
            show_efforts()
            refresh()

    # -- effort

    def show_efforts() -> None:
        s, _u, _m = llm.settings(config)
        levels = effort_choices(state["models"], str(config.get("assistant_model") or "").strip(), s.default_model)
        chosen = llm.effort(config)
        if chosen and chosen not in levels and state["models"] is None:
            levels = (chosen,)    # the list is not there (yet): keep showing what was chosen
        state["efforts"] = levels
        state["quiet"] = True
        try:
            effort.set_model(Gtk.StringList.new(["Default"] + [EFFORT_TITLES.get(lv, lv) for lv in levels]))
            effort.set_selected(levels.index(chosen) + 1 if chosen in levels else 0)
        finally:
            state["quiet"] = False
        effort.set_visible(bool(levels))

    def on_effort(_r, _p) -> None:
        if state["quiet"]:
            return
        i = effort.get_selected()
        config.set("assistant_effort", state["efforts"][i - 1] if 0 < i <= len(state["efforts"]) else "")
        refresh()

    # -- saving as the user types

    def later(name: str, fn) -> None:
        if state[name]:
            GLib.source_remove(state[name])

        def fire() -> bool:
            state[name] = 0
            fn()
            return False

        state[name] = GLib.timeout_add(SAVE_DELAY_MS, fire)

    def save_url(reload: bool = True) -> None:
        text = url.get_text().strip()
        if text != (config.get("assistant_url") or ""):
            config.set("assistant_url", text)
            refresh()
            check_availability()
            if reload:
                load_models()

    def save_typed_model() -> None:
        text = typed_model.get_text().strip()
        if text != (config.get("assistant_model") or ""):
            config.set("assistant_model", text)
            show_efforts()
            refresh()

    def save_key(row, toast: bool = True) -> None:
        text = row.get_text().strip()
        if text:
            # The provider in the config, which is still the old one while switching away.
            ok = llm.store_key(llm.settings(config)[0].key, text)
            if toast:
                dialog.add_toast(Adw.Toast(title="Key stored in the keyring" if ok else "The keyring refused the key"))
            row.set_text("")
            refresh()
            check_availability()
            load_models()

    def on_key_apply(row) -> None:
        if row.get_text().strip():
            save_key(row)
        else:
            llm.clear_key(llm.settings(config)[0].key)
            dialog.add_toast(Adw.Toast(title="Key removed from the keyring"))
            refresh()
            check_availability()
            load_models()

    def on_focus_leave(fn) -> Gtk.EventControllerFocus:
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda _c: fn())
        return focus

    def flush() -> None:
        """The dialog closes: whatever is still typed is kept."""
        for name in ("url_timer", "model_timer"):
            if state[name]:
                GLib.source_remove(state[name])
                state[name] = 0
        save_url(reload=False)
        save_typed_model()
        save_key(key, toast=False)

    def on_provider(_r, _p):
        flush()
        llm.switch_provider(config, spec().key)
        url.set_text(config.get("assistant_url") or "")
        typed_model.set_text(config.get("assistant_model") or "")
        state["models"] = None
        refresh()
        check_availability()
        load_models()

    enable.connect("notify::active", lambda r, _p: (config.set("assistant_enabled", r.get_active()), refresh()))
    provider.connect("notify::selected", on_provider)
    url.connect("changed", lambda _r: later("url_timer", save_url))
    url.connect("apply", lambda _r: save_url())
    url.connect("entry-activated", lambda _r: save_url())
    url.add_controller(on_focus_leave(save_url))
    typed_model.connect("changed", lambda _r: later("model_timer", save_typed_model))
    typed_model.connect("entry-activated", lambda _r: save_typed_model())
    typed_model.add_controller(on_focus_leave(save_typed_model))
    model.connect("notify::selected", on_model)
    reload_btn.connect("clicked", load_models)
    effort.connect("notify::selected", on_effort)
    limit.connect("notify::value", lambda r, _p: (config.set("assistant_daily_limit", int(r.get_value())), refresh()))
    key.connect("apply", on_key_apply)
    key.connect("entry-activated", on_key_apply)
    key.add_controller(on_focus_leave(lambda: save_key(key)))
    dialog.connect("closed", lambda _d: flush())

    # -- the Test button: reach the server on a thread, report on the row

    def on_test(_b):
        flush()
        test.set_sensitive(False)
        connection.set_subtitle("Testing…")

        def run():
            try:
                verdict = llm.build(config).check()
                ok = True
            except llm.LLMError as e:
                verdict, ok = str(e), False
            GLib.idle_add(done, verdict, ok)

        def done(verdict: str, ok: bool) -> bool:
            connection.set_subtitle(verdict)
            connection.remove_css_class("error")
            if not ok:
                connection.add_css_class("error")
            test.set_sensitive(True)
            return False

        threading.Thread(target=run, name="assistant-test", daemon=True).start()

    test.connect("clicked", on_test)
    show_models(None, "")
    refresh()
    check_availability()
    load_models()
    return page


def _show_prompt_state(row: Adw.ActionRow, config) -> None:
    from .. import summaries

    row.set_subtitle("Your own" if summaries.custom_prompt(config) else "Built in")


def edit_summary_prompt(parent: Gtk.Widget, config, row: Adw.ActionRow | None = None) -> Adw.AlertDialog:
    """A multi-line editor for the conversation summary prompt, with Save and Reset to
    default. The conversation is sent apart from it, so any wording works; an empty or
    overlong prompt is refused with the reason under the text."""
    from .. import summaries

    buffer = Gtk.TextBuffer()
    buffer.set_text(summaries.thread_system(config))
    view = Gtk.TextView(buffer=buffer, wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8,
                        left_margin=8, right_margin=8, accepts_tab=False)
    view.update_property([Gtk.AccessibleProperty.LABEL], ["Summary prompt"])
    scroller = Gtk.ScrolledWindow(child=view, min_content_height=220, min_content_width=420,
                                  hscrollbar_policy=Gtk.PolicyType.NEVER)
    scroller.add_css_class("card")
    problem = Gtk.Label(xalign=0, wrap=True, visible=False, css_classes=["error", "caption"])
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.append(scroller)
    box.append(problem)

    dlg = Adw.AlertDialog(heading="Summary prompt", body=(
        "Tells the model how to summarise a conversation. The messages are sent after it "
        "on their own, so it needs no placeholders. Summaries made with another prompt "
        "are made again when asked for."))
    dlg.set_extra_child(box)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("reset", "Reset to Default")
    dlg.add_response("save", "Save")
    dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_close_response("cancel")
    dlg.set_prefer_wide_layout(True)

    def text() -> str:
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)

    def on_response(_d, response: str) -> None:
        if response == "reset":
            config.set(summaries.PROMPT_KEY, "")
        elif response == "save" and (message := summaries.save_prompt(config, text())):
            problem.set_label(message)
            problem.set_visible(True)
            dlg.present(parent)   # keep the text and say why, rather than closing
            view.grab_focus()
            return
        if row is not None:
            _show_prompt_state(row, config)

    buffer.connect("changed", lambda _b: problem.set_visible(False))
    dlg.connect("response", on_response)
    dlg.present(parent)
    return dlg


def _remembered_url(config, provider_key: str) -> str:
    saved = (config.get(llm.PER_PROVIDER) or {}).get(provider_key) or {}
    return str(saved.get("url") or "")


def _show_availability(label: Gtk.Label, ok: bool, text: str) -> None:
    label.set_label(text or "…")
    label.remove_css_class("success" if not ok else "dim-label")
    label.add_css_class("success" if ok else "dim-label")


def _provider_factory(keys: list[str], avail: dict, labels: dict) -> Gtk.SignalListItemFactory:
    """Two-line rows in the provider popup: the name, and whether it can be used now."""
    factory = Gtk.SignalListItemFactory()

    def setup(_f, item):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        box.title = Gtk.Label(xalign=0)
        box.status = Gtk.Label(xalign=0)
        box.status.add_css_class("caption")
        box.append(box.title)
        box.append(box.status)
        item.set_child(box)

    def bind(_f, item):
        box = item.get_child()
        k = keys[item.get_position()]
        box.title.set_label(item.get_item().get_string())
        labels[k] = box.status
        _show_availability(box.status, *avail.get(k, (False, "")))

    factory.connect("setup", setup)
    factory.connect("bind", bind)
    return factory


__all__ = ["assistant_page", "edit_summary_prompt", "effort_choices"]
