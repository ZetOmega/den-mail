<div align="center">
  <img src="data/io.github.felsenuboot.DenMail.svg" width="128" alt="">
  <h1>Den Mail</h1>
  <p>A Fastmail client for GNOME</p>
  <a href="https://github.com/felsenuboot/den-mail/actions/workflows/ci.yml"><img src="https://github.com/felsenuboot/den-mail/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/felsenuboot/den-mail/actions/workflows/codeql.yml"><img src="https://github.com/felsenuboot/den-mail/actions/workflows/codeql.yml/badge.svg" alt="CodeQL"></a>
</div>

Den Mail is a Fastmail client built with GTK 4 and libadwaita. It talks JMAP
to Fastmail directly and keeps a local cache, so it opens at once, works
offline and follows changes as they happen.

![The inbox with a newsletter open, dark theme](data/screenshots/inbox-dark.png)

> [!NOTE]
> A personal project, written largely with Claude Code and reviewed by a
> human, not audited. It works on my machine (Arch, Hyprland, a Fastmail
> Premium account). No warranty; not affiliated with Fastmail.

## Features

- 🏷️ **Labels.** Nested, several per message, drag and drop, as in Fastmail.
- 💾 **Offline.** A local cache makes folder switches instant and keeps mail
  readable without a connection; changes arrive by push, and what you do or
  send while offline queues and goes out when the connection is back.
- ↩️ **Undo.** Every action can be taken back from a toast, sending included.
- ⏰ **Send later.** Schedule a message for a preset or any time; cancel it until it goes.
- 🛡️ **Safe HTML.** Sanitised mail, remote content blocked until you allow it,
  dark mode for light-coloured messages.
- 👤 **Identities.** Send from any alias or wildcard address; manage Masked Email.
- ☑️ **Bulk actions.** Select many conversations, group by sender, act on a
  whole sender at once.
- 🚫 **Unsubscribe.** One click per message, or many senders at once in the
  Newsletters dialog.
- 🔍 **Search.** Operators for sender, subject, state, label, folder and date.
- 🗂️ **Categories.** Every message is sorted locally into Primary, Transactions,
  Security, Updates, Newsletters, Lists or Promotions from its headers, sender
  and wording; a chip on the row and a filter in the list header. Correct one
  and the app learns from it.
- 👓 **Views.** Newsletters, Transactions, Security, Updates, Never read and
  Big attachments in the sidebar, answered from the local cache in an instant.
- 🚪 **Screener.** Optionally hold mail from first-time senders outside the
  Inbox until you let them through or screen them out.
- 🧹 **Clean up.** Senders ranked by how pointless their mail looks, with
  bulk archive, delete, mark read and unsubscribe per sender.
- 📐 **Rules.** Always label, archive, read or delete mail from a sender,
  a domain, a list or a category, applied as it arrives.
- 🔒 **Lock.** Hide the mail behind a lock page, on demand, when idle or with
  the session; unlock with the system prompt, the keyring daemon's prompt for a
  Den Mail keyring of its own, or a passphrase or PIN.
- 🔔 **Desktop.** Notifications with the sender's logo, `mailto:` links, keyboard
  shortcuts.

The [tour](docs/TOUR.md) is the short version and the [guide](docs/guide/README.md) has a page per topic with screenshots, and
[docs/BENCHMARK.md](docs/BENCHMARK.md) compares speed and memory with
Fastmail's desktop app and web client.

## Install

**Flatpak, any distribution.** Every [release](https://github.com/felsenuboot/den-mail/releases)
carries a single-file bundle built on the GNOME runtime:

```
flatpak install --user den-mail.flatpak
```

Den Mail is not on Flathub (Flathub does not take submissions made with AI
assistance, and this one was), so updates are a new bundle from the next
release. To build the bundle yourself: `flatpak-builder --user --install
--force-clean build packaging/flatpak/io.github.felsenuboot.DenMail.yml` in
a checkout.

**Arch Linux.** `packaging/aur/PKGBUILD` builds a package from the release
tarball: `cd packaging/aur && makepkg -si`.

**From a checkout, any distribution.** Python 3.12+, PyGObject, GTK 4,
libadwaita 1.5+, libsecret and WebKitGTK 6.0; setproctitle is optional (the
process is listed as `den-mail` instead of `python3`).

| Distribution | Packages |
| --- | --- |
| Arch | `python-gobject gtk4 libadwaita libsecret webkitgtk-6.0 python-setproctitle` |
| Fedora | `python3-gobject gtk4 libadwaita libsecret webkitgtk6.0 python3-setproctitle` |
| Debian, Ubuntu | `python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-secret-1 gir1.2-webkit-6.0 python3-setproctitle` |
| openSUSE | `python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 typelib-1_0-Secret-1 typelib-1_0-WebKit-6_0 python3-setproctitle` |

```
git clone https://github.com/felsenuboot/den-mail.git
cd den-mail
./install.sh
```

This adds a launcher, desktop entry, icons and the AppStream metadata for
your user. The launcher runs from the checkout, so `./update.sh` (a pull plus
the same install step) is the whole update. `./bin/den-mail` runs it without
installing anything. Where the GObject stack is installed system-wide,
`pipx install --system-site-packages .` gives a `den-mail` command instead.

On first start the app asks for a Fastmail API token: create one under
*Settings → Privacy & Security → API tokens* with the Mail, Submission and
Masked Email scopes; add Contacts and the address book completes recipients
and shows contact photos. It is kept in your keyring and only ever sent to
Fastmail.

Something off? See [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

### macOS

The same GTK app runs natively on a Mac (Apple silicon or Intel) with
Homebrew's GTK 4 and libadwaita. HTML mail is shown by the system's WebKit
(the engine WebKitGTK is built from), the token lives in the login Keychain,
the lock unlocks with Touch ID or the login password, and new mail is
announced in Notification Centre.

![Den Mail on macOS, dark theme](docs/macos/inbox-dark.png)

```
brew install gtk4 libadwaita pygobject3 librsvg adwaita-icon-theme python
git clone https://github.com/felsenuboot/den-mail.git
cd den-mail
packaging/macos/build-app.sh            # makes dist/Den Mail.app
cp -R "dist/Den Mail.app" /Applications/
```

Open *Den Mail* from Launchpad or the Applications folder. To update, pull
and run `build-app.sh` again. The bundle carries a copy of the app and a
small Python environment with PyObjC, and uses Homebrew's GTK, libadwaita
and Python from `/opt/homebrew`; after `brew upgrade` changes the Python
minor version, rebuild it. The first build makes a self-signed certificate
that only signs local builds of Den Mail (in a keychain of its own under
`~/Library/Application Support/Den Mail Signing`) and every later build is
signed with it, so the bundle runs on the Mac that built it. macOS asks once
whether it may show notifications. The Keychain is only used through a small
helper inside the bundle, `Den Mail Keychain`, which stays the same from one
build to the next. So the first time it reads a token saved by an older build,
macOS asks for the login password once: enter it and click *Always Allow*.
Rebuilds don't ask again. To make it the default mail app (for `mailto:`
links), choose it in *Mail → Settings → General → Default email reader*.

Without the bundle, from the checkout:

```
python3 -m venv --system-site-packages .venv
.venv/bin/pip install pyobjc-framework-WebKit pyobjc-framework-Security \
    pyobjc-framework-LocalAuthentication pyobjc-framework-UserNotifications \
    pyobjc-framework-Quartz setproctitle
.venv/bin/python -m den_mail
```

Run that way, the process is Python's (its name and icon in the Dock) and
macOS shows no notifications; everything else works. Shortcuts use ⌘ where
Linux uses Ctrl (⌘N, ⌘F, ⌘,, ⌘Q); the single-key ones are the same.
Settings, the cache and the database are in `~/.config/den-mail`,
`~/.local/share/den-mail` and `~/.cache/den-mail`, as on Linux.
[docs/MACOS.md](docs/MACOS.md#the-gtk-app-on-macos) has the details.

## Privacy

The token lives in the system keyring. Remote images stay blocked until you
allow them or trust the sender, attachments download on request, and sender
logos come from the sender's domain (BIMI or favicon), which says nothing about
a particular message; Preferences can route them through DuckDuckGo's icon
service instead, keep to BIMI (a DNS query, no web contact), or turn them off.

## Contributing

Bug reports, ideas and pull requests: the
[issue tracker](https://github.com/felsenuboot/den-mail/issues). The inbox
cleanup roadmap is #15. Developer notes are in
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md), the design in
[ARCHITECTURE.md](ARCHITECTURE.md).

## Name, credits, licence

伝 (*den*) is the Japanese character for passing something on, which is what
mail does; the name follows [Zen Browser](https://zen-browser.app/)'s pattern.
The project started as *fastmail-gtk*, and settings from that name migrate on
their own.

Some symbolic icons are from the
[Adwaita icon theme](https://gitlab.gnome.org/GNOME/adwaita-icon-theme)
(CC BY-SA 3.0 / LGPL); the 伝 calligraphy in the tour is set in
[Yuji Syuku](https://github.com/Kinutafontfactory/Yuji) (OFL).
MIT licence, see [LICENSE](LICENSE).
