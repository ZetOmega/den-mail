"""Summaries through the assistant (#68): a conversation, or a sender's newest message.

On demand only. A summary is cached in the SQLite cache under a key with a
fingerprint of the message ids it covers, so a second look costs nothing and
a new reply invalidates it. The prompts strip quoted history and cap the
text, newest messages first, so a long thread still fits a small model.

Attachments go along: every one is named with its type and size, the common
document types are read as text (attachtext.py), and images are sent as
images when the model reads them. They are downloaded only for a summary
that is not cached, into the same cache the attachment chips use, within
caps on count, bytes and characters so the prompt stays bounded.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gi.repository import GLib

from . import attachtext
from .html.body import assemble_body
from .html.totext import html_to_text, split_quoted_text
from .llm import Image, LLMError

log = logging.getLogger(__name__)

MAX_CHARS = 12000          # of message text in one prompt; older messages are cut first
MESSAGE_MIN = 600          # what an older message keeps when the thread is cut down

ATTACH_READ_MAX = 8                  # attachments downloaded and read per summary; the rest are named
ATTACH_CHARS = 4000                  # of one attachment's text
ATTACH_TOTAL_CHARS = 10000           # of all attachments' text in one prompt, newest message first
ATTACH_MIN_CHARS = 300               # less room than this left: the next document is only named
ATTACH_DOWNLOAD_MAX = 10_000_000     # bytes; a bigger attachment is named, never downloaded
ATTACH_TOTAL_DOWNLOAD = 25_000_000   # bytes downloaded for one summary
IMAGES_MAX = 4                       # images sent to a model that reads them
ATTACH_VERSION = "1"                 # in the fingerprint: raise it when what is read changes

THREAD_SYSTEM = (
    "You summarise an email conversation for the person who owns the mailbox. Answer in the language the "
    "messages are written in. Write three to five short lines of plain text: what it is about, what was "
    "decided or asked, and what the reader has to do, with dates and amounts when there are any. No "
    "greeting, no preamble, no headings, no markdown. Attachments follow the message they came with; take "
    "what they say into account and name the ones that matter."
)
SENDER_SYSTEM = (
    "You describe one email in a single line of at most twenty words, in the language it is written in, so "
    "the reader can decide without opening it whether mail from this sender is worth keeping. Say what it "
    "offers or announces; no preamble, no quotation marks."
)

PROMPT_KEY = "summary_prompt"   # the config key of a custom conversation prompt; blank = THREAD_SYSTEM
PROMPT_MAX = 4000               # characters; the prompt is sent with every summary


def check_prompt(text: str) -> str:
    """Why a custom prompt cannot be used, or "" when it can. The conversation itself is
    sent apart from the prompt and the answer is shown as it comes, so there is no
    placeholder or format to keep; the prompt only has to say something, briefly."""
    text = (text or "").strip()
    if not text:
        return "The prompt is empty; use Reset to default to go back to the built-in one"
    if len(text) > PROMPT_MAX:
        return f"The prompt is {len(text)} characters long; at most {PROMPT_MAX} are sent"
    return ""


def custom_prompt(config) -> str:
    """The user's own conversation prompt, or "" for the built-in one (also when the saved
    one is unusable, so a broken config cannot break summaries)."""
    text = str((config.get(PROMPT_KEY) if config is not None else "") or "").strip()
    return "" if not text or text == THREAD_SYSTEM or check_prompt(text) else text


def thread_system(config) -> str:
    return custom_prompt(config) or THREAD_SYSTEM


def save_prompt(config, text: str) -> str:
    """Keep `text` as the conversation prompt; the built-in text is saved as blank. Returns
    the problem from check_prompt, and saves nothing then."""
    text = (text or "").strip()
    problem = check_prompt(text)
    if not problem:
        config.set(PROMPT_KEY, "" if text == THREAD_SYSTEM else text)
    return problem


@dataclass(frozen=True)
class Summary:
    text: str
    fingerprint: str
    model: str
    cached: bool


# ----------------------------------------------------------------- the text

def message_text(full: dict) -> str:
    """A message's own words: the text part, else the HTML as text, with the quoted history dropped."""
    content = assemble_body(full)
    text = content.text or (html_to_text(content.html, link_targets=False) if content.html else "")
    own, _quoted = split_quoted_text(text or "")
    return own.strip() or (full.get("preview") or "").strip()


def _who(email: dict) -> str:
    sender = (email.get("from") or [{}])[0]
    name, addr = sender.get("name") or "", sender.get("email") or ""
    return f"{name} <{addr}>" if name and addr else name or addr or "unknown sender"


# ------------------------------------------------------------ attachments

@dataclass
class Attachment:
    """One attachment as the prompt shows it: named always, its text or an image when read,
    else a note on why not."""

    name: str
    ctype: str
    size: int
    text: str = ""
    note: str = ""      # why it was not read, or was cut
    image: int = 0      # its number among the images sent along, 0 for none

    def render(self, n: int) -> str:
        head = f"Attachment {n}: {self.name} ({attachtext.label(self.name, self.ctype)}, " \
               f"{attachtext.human_size(self.size)})"
        if self.image:
            return f"{head}: image {self.image} sent along with this text"
        if self.text:
            cut = f" ({self.note})" if self.note else ""
            return f"{head}, its text{cut}:\n<<<\n{self.text}\n>>>"
        return f"{head}: {self.note}" if self.note else f"{head}: not read"


def attachments_of(body: dict | None) -> list[dict]:
    """A message's attachments as the conversation shows them: inline images of the HTML
    (a part with a Content-ID that is not marked as an attachment) are left out."""
    return [a for a in (body or {}).get("attachments") or []
            if a.get("blobId") and (a.get("disposition") == "attachment" or not a.get("cid"))]


def attachment_key(emails: list[dict], bodies: dict[str, dict | None]) -> str:
    """What the attachments add to a fingerprint: their blob ids, which name the bytes in JMAP
    (another file is another blob), with names, types and sizes; "" when there are none, which
    keeps the summaries cached before attachments were read."""
    parts = [f"{a.get('blobId')}:{a.get('name') or ''}:{a.get('type') or ''}:{a.get('size') or 0}"
             for e in emails for a in attachments_of(bodies.get(e["id"]))]
    if not parts:
        return ""
    return hashlib.sha256(f"v{ATTACH_VERSION}|{'|'.join(parts)}".encode()).hexdigest()[:12]


def read_attachments(emails: list[dict], bodies: dict[str, dict | None],
                     fetch: Callable[[str, str, str | None], Path | None] | None,
                     sees_images: bool = False) -> tuple[dict[str, list[Attachment]], list[Image]]:
    """Every message's attachments, read within the caps, newest message first so the latest
    files win the room; and the images to send along. `fetch(blob id, name, type)` gives the
    cached file (downloading it when needed), or None; with no `fetch` nothing is read."""
    out: dict[str, list[Attachment]] = {}
    images: list[Image] = []
    chars, downloaded, read = ATTACH_TOTAL_CHARS, 0, 0
    for e in reversed(emails):
        for a in attachments_of(bodies.get(e["id"])):
            name = a.get("name") or "unnamed attachment"
            ctype = a.get("type") or "application/octet-stream"
            size = int(a.get("size") or 0)
            item = Attachment(name, ctype, size)
            out.setdefault(e["id"], []).append(item)
            k = attachtext.kind(name, ctype)
            if not k:
                item.note = "not read; Den Mail does not read this type"
                continue
            if fetch is None:
                continue
            if k == "image":
                if not sees_images:
                    item.note = "an image; not sent, the model in use does not read images"
                    continue
                if len(images) >= IMAGES_MAX:
                    item.note = f"an image; not sent, only {IMAGES_MAX} images are sent"
                    continue
            if size > ATTACH_DOWNLOAD_MAX:
                item.note = (f"not read; it is larger than the "
                             f"{attachtext.human_size(ATTACH_DOWNLOAD_MAX)} that is downloaded for a summary")
                continue
            if downloaded + size > ATTACH_TOTAL_DOWNLOAD:
                item.note = "not read; the attachments before it used up what is downloaded for a summary"
                continue
            if k != "image" and chars < ATTACH_MIN_CHARS:
                item.note = "not read; the attachments before it filled the room in this request"
                continue
            if read >= ATTACH_READ_MAX:
                item.note = f"not read; only {ATTACH_READ_MAX} attachments are read"
                continue
            path = fetch(a["blobId"], name, ctype)
            if path is None:
                item.note = "not read; it could not be downloaded"
                continue
            try:
                data = path.read_bytes()[:ATTACH_DOWNLOAD_MAX]
            except OSError:
                item.note = "not read; it could not be downloaded"
                continue
            read += 1
            downloaded += max(size, len(data))
            if k == "image":
                picture = attachtext.image_for_model(data, ctype)
                if picture is None:
                    item.note = "an image; not sent, it could not be prepared for the model"
                    continue
                images.append(Image(*picture))
                item.image = len(images)
                continue
            item.text, item.note = attachtext.read_text(data, name, ctype, min(ATTACH_CHARS, chars))
            if not item.text:
                item.note = f"not read; {item.note}"
            chars -= len(item.text)
    return out, images


def thread_prompt(emails: list[dict], bodies: dict[str, dict | None], limit: int = MAX_CHARS,
                  attachments: dict[str, list[Attachment]] | None = None) -> str:
    """The conversation as text, oldest first; when it is too long, older messages are cut to a
    stub so the newest ones stay whole. Each message's attachments follow it: those in
    `attachments` as read, else by name, type and size only."""
    if attachments is None:
        attachments, _ = read_attachments(emails, bodies, None)
    parts = []
    for e in emails:
        body = bodies.get(e["id"])
        text = message_text(body) if body else (e.get("preview") or "").strip()
        parts.append((f"From: {_who(e)}\nDate: {e.get('receivedAt') or ''}\n", text))
    total = sum(len(h) + len(t) for h, t in parts)
    for i in range(len(parts) - 1):     # never cut the newest message
        if total <= limit:
            break
        head, text = parts[i]
        if len(text) > MESSAGE_MIN:
            cut = text[:MESSAGE_MIN].rstrip() + " […]"
            total -= len(text) - len(cut)
            parts[i] = (head, cut)
    subject = next((e.get("subject") for e in reversed(emails) if e.get("subject")), "") or "(no subject)"
    out = [f"Subject: {subject}", f"Messages: {len(parts)}"]
    if any(attachments.values()):
        out.append("Attachments follow the message they came with; their text was taken from the files "
                   "and may be cut.")
    for n, ((head, text), e) in enumerate(zip(parts, emails, strict=True), 1):
        out.append(f"\n--- Message {n} of {len(parts)} ---\n{head}\n{text or '(empty message)'}")
        for i, att in enumerate(attachments.get(e["id"]) or [], 1):
            out.append("\n" + att.render(i))
    return "\n".join(out)


def sender_prompt(email: dict, body: dict | None) -> str:
    text = message_text(body) if body else (email.get("preview") or "").strip()
    return f"From: {_who(email)}\nSubject: {email.get('subject') or '(no subject)'}\n\n{text[:MAX_CHARS // 2]}"


def fingerprint(ids: list[str], prompt: str = "", attachments: str = "") -> str:
    """What a cached summary covers: its message ids, a custom prompt's hash, so a summary
    made with another prompt is not taken for a current one, and the attachments' key
    (attachment_key). The built-in prompt and no attachments add nothing, which keeps the
    summaries cached before prompts could be changed or attachments were read."""
    fp = ",".join(ids)
    if prompt:
        fp += "|prompt:" + hashlib.sha256(prompt.encode()).hexdigest()[:12]
    if attachments:
        fp += "|att:" + attachments
    return fp


AUTO_MIN_MESSAGES = 2      # a thread this long is worth an automatic summary (#115) ...
AUTO_MIN_SIZE = 6000       # ... or a single message this big (bytes on the server, roughly the text)
AUTO_NEW_MAIL_CAP = 10     # new messages per sync batch that may start a summary


def worth_summarising(emails: list[dict]) -> bool:
    """Whether an automatic summary is worth a request: more than one message, or one long one.
    A two-line reply does not need a model to read it."""
    if not emails:
        return False
    return len(emails) >= AUTO_MIN_MESSAGES or int(emails[-1].get("size") or 0) >= AUTO_MIN_SIZE


# ------------------------------------------------------------- the requests

class Summariser:
    """Asks the assistant on a thread and delivers on the main loop; results go to the cache.

    `spawn` and `deliver` exist for the tests, which run both inline.
    """

    def __init__(self, db, engine, assistant, spawn: Callable[[Callable[[], None]], None] | None = None,
                 deliver: Callable[[Callable[[], None]], None] | None = None) -> None:
        self.db = db
        self.engine = engine
        self.assistant = assistant
        self._spawn = spawn or (lambda fn: threading.Thread(target=fn, name="summarise", daemon=True).start())
        self._deliver = deliver or (lambda fn: GLib.idle_add(lambda: (fn(), False)[1]))

    @property
    def available(self) -> bool:
        return bool(self.assistant) and self.assistant.enabled

    # -- cache lookups that cost nothing

    def cached_thread(self, thread_id: str) -> Summary | None:
        ids = self.db.thread_email_ids(thread_id)
        bodies = {i: self.db.get_email_body(i) for i in ids}
        atts = attachment_key([{"id": i} for i in ids], bodies)
        return self._cached(f"thread:{thread_id}", fingerprint(ids, self._custom_prompt(), atts))

    def cached_sender(self, address: str) -> Summary | None:
        email = self._newest_of(address)
        return self._cached(f"sender:{address.lower()}", email["id"]) if email else None

    def _cached(self, key: str, fp: str) -> Summary | None:
        row = self.db.get_summary(key)
        if row and row["fingerprint"] == fp:
            return Summary(row["text"], fp, row.get("model") or "", cached=True)
        return None

    # -- the two summaries

    def thread(self, thread_id: str, on_done: Callable[[Summary], None], on_error: Callable[[str], None],
               force: bool = False) -> None:
        emails = self.db.thread_emails(thread_id)
        if not emails:
            on_error("Nothing to summarise")
            return
        ids = [e["id"] for e in emails]
        custom = self._custom_prompt()
        key = f"thread:{thread_id}"
        cached = {i: self.db.get_email_body(i) for i in ids}
        if not force and (hit := self._cached(key, fingerprint(ids, custom, attachment_key(emails, cached)))):
            on_done(hit)
            return

        def work() -> None:
            bodies = {e["id"]: self.engine.fetch_body_now(e["id"]) for e in emails}
            fp = fingerprint(ids, custom, attachment_key(emails, bodies))
            if not force and (hit := self._cached(key, fp)):    # bodies that were missing are in now
                self._deliver(lambda: on_done(hit))
                return
            attachments, images = self._read_attachments(emails, bodies)
            self._ask(key, fp, custom or THREAD_SYSTEM, thread_prompt(emails, bodies, attachments=attachments),
                      on_done, on_error, images)

        self._spawn(work)

    def sender(self, address: str, on_done: Callable[[Summary], None], on_error: Callable[[str], None],
               force: bool = False) -> None:
        email = self._newest_of(address)
        if not email:
            on_error("No message from this sender in the cache")
            return
        key, fp = f"sender:{address.lower()}", email["id"]
        if not force and (hit := self._cached(key, fp)):
            on_done(hit)
            return

        def work() -> None:
            body = self.engine.fetch_body_now(email["id"])
            self._ask(key, fp, SENDER_SYSTEM, sender_prompt(email, body), on_done, on_error)

        self._spawn(work)

    # -- plumbing

    def _read_attachments(self, emails: list[dict], bodies: dict[str, dict | None]):
        if not any(attachments_of(b) for b in bodies.values()):
            return {}, []
        fetch = getattr(self.engine, "fetch_blob_now", None)
        sees = getattr(self.assistant, "sees_images", None)
        try:
            return read_attachments(emails, bodies, fetch, bool(sees and sees()))
        except Exception:  # attachments are extra; the summary goes on without them
            log.exception("attachments not read")
            return read_attachments(emails, bodies, None)

    def _custom_prompt(self) -> str:
        return custom_prompt(getattr(self.assistant, "config", None))

    def _newest_of(self, address: str) -> dict | None:
        from . import senders

        rows = senders.messages_of(self.db, address, self.engine.trash_junk_ids(), limit=1)
        return self.db.get_email(rows[0]["id"]) if rows else None

    def _ask(self, key: str, fp: str, system: str, user: str, on_done, on_error,
             images: list[Image] | None = None) -> None:
        try:
            text = (self.assistant.ask(system, user, images=images) if images
                    else self.assistant.ask(system, user)).strip()
        except LLMError as e:
            message = str(e)
            self._deliver(lambda: on_error(message))
            return
        except Exception as e:
            log.exception("summary failed")
            message = f"Summary failed: {e}"
            self._deliver(lambda: on_error(message))
            return
        model = getattr(self.assistant, "model_name", "") or ""
        self.db.set_summary(key, text, fp, model)
        self._deliver(lambda: on_done(Summary(text, fp, model, cached=False)))
