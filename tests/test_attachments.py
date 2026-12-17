"""Attachments in summaries: what is read of each type, the caps, the images for a model that
sees them, the fingerprint, and the providers' image payloads."""

from __future__ import annotations

import pytest

from den_mail import attachtext, summaries
from den_mail.llm import Image, anthropic, ollama, openai

from . import samples
from .test_llm import server  # noqa: F401 - fixture
from .test_summaries import FakeAssistant, body, inline
from .test_views import db, email  # noqa: F401 - fixture and helper

ICS = b"""BEGIN:VCALENDAR\r
METHOD:REQUEST\r
BEGIN:VEVENT\r
SUMMARY:Budget review\\, Q1\r
DTSTART;TZID=Europe/Berlin:20270112T100000\r
DTEND;TZID=Europe/Berlin:20270112T110000\r
LOCATION:Room 4\r
ORGANIZER;CN=Anna Berg:mailto:anna@example.com\r
ATTENDEE;CN=Felix:mailto:felix@example.com\r
DESCRIPTION:Bring the numbers\\nand the sli\r
 des for March.\r
END:VEVENT\r
END:VCALENDAR\r
"""


# ------------------------------------------------------------------ kinds and text

@pytest.mark.parametrize(("name", "ctype", "expected"), [
    ("notes.txt", "text/plain", "text"), ("data.csv", "application/octet-stream", "text"),
    ("README.md", "", "text"), ("page.html", "text/html", "html"), ("invite.ics", "text/calendar", "ics"),
    ("x", "text/calendar; method=REQUEST", "ics"), ("report.pdf", "application/octet-stream", "pdf"),
    ("a.docx", "", "docx"), ("b.xlsx", "", "xlsx"), ("c.pptx", "", "pptx"), ("d.odt", "", "odt"),
    ("photo.JPG", "application/octet-stream", "image"), ("x", "image/png", "image"),
    ("archive.zip", "application/zip", ""), ("card.vcf", "text/vcard", ""), ("letter.rtf", "text/rtf", ""),
])
def test_kind_by_type_and_extension(name, ctype, expected):
    assert attachtext.kind(name, ctype) == expected


def test_plain_text_csv_and_html_are_read():
    assert attachtext.read_text("Grüße\r\naus Köln".encode(), "a.txt", "text/plain", 100) == ("Grüße\naus Köln", "")
    assert attachtext.read_text("Zürich;5".encode("cp1252"), "b.csv", "text/csv", 100)[0] == "Zürich;5"
    text, _ = attachtext.read_text(b"<h1>Agenda</h1><p>Item <b>one</b></p><script>x()</script>", "c.html",
                                   "text/html", 100)
    assert "Agenda" in text and "Item one" in text and "x()" not in text


def test_long_text_is_cut_with_a_note():
    text, note = attachtext.read_text(("word " * 2000).encode(), "long.txt", "text/plain", 500)
    assert len(text) <= 504 and text.endswith("[…]") and "500" in note and "10000" not in note


def test_calendar_invite_becomes_labelled_lines():
    text, _ = attachtext.read_text(ICS, "invite.ics", "text/calendar", 2000)
    assert text.startswith("An invitation")
    assert "Event: Budget review, Q1" in text
    assert "Starts: 2027-01-12 10:00 (Europe/Berlin)" in text
    assert "Organizer: Anna Berg <anna@example.com>" in text and "Attendees: Felix <felix@example.com>" in text
    assert "Description: Bring the numbers\nand the slides for March." in text


def test_office_documents_are_read_without_a_dependency():
    assert attachtext.read_text(samples.docx(["First line", "Second line"]), "a.docx", "", 999)[0] == \
        "First line\nSecond line"   # the PAGE field code is left out
    assert attachtext.read_text(samples.xlsx([["Item", "Cost"], ["Rent", 900]]), "b.xlsx", "", 999)[0] == \
        "Sheet Budget:\nItem\tCost\nRent\t900"
    assert attachtext.read_text(samples.pptx(["Hello", "Bye"]), "c.pptx", "", 999)[0] == \
        "Slide 1:\nHello\n\nSlide 2:\nBye"


def test_broken_files_are_a_note_not_an_error():
    assert attachtext.read_text(b"not a zip", "a.docx", "", 999) == ("", "could not be read")
    assert attachtext.read_text(b"", "a.txt", "text/plain", 999) == ("", "it is empty")
    assert attachtext.read_text(b"PK", "a.zip", "application/zip", 999) == ("", "its type cannot be read")


def test_pdf_text_from_whatever_extractor_is_there():
    data = samples.text_pdf(["Invoice 2026-12", "Total due: EUR 1,234.00"])
    text = attachtext.pdf_text(data)
    if text is None:
        pytest.skip("no PDF text extractor on this machine")
    assert "Total due: EUR 1,234.00" in text


def test_pdf_without_any_extractor_says_so(monkeypatch):
    for fn in ("_pdf_pypdf", "_pdf_pdfkit", "_pdf_poppler", "_pdf_pdftotext"):
        monkeypatch.setattr(attachtext, fn, lambda _d: None)
    assert attachtext.read_text(b"%PDF-1.4", "a.pdf", "application/pdf", 99) == \
        ("", "no text extractor for PDFs is available here")


def test_images_are_scaled_for_the_model():
    small = samples.png(40, 30)
    assert attachtext.image_for_model(small, "image/png") == ("image/png", small)
    mime, data = attachtext.image_for_model(samples.png(4000, 1000), "image/png")
    assert mime == "image/jpeg" and data[:2] == b"\xff\xd8"
    assert attachtext.image_for_model(b"not an image", "image/png") is None


# ------------------------------------------------------------------ the summary

class FilesEngine:
    """Bodies from the db and blobs from a dict, written to tmp_path as the cache would be."""

    def __init__(self, db, tmp_path, blobs):  # noqa: F811
        self.db, self.tmp, self.blobs, self.downloads = db, tmp_path, blobs, []

    def trash_junk_ids(self):
        return []

    def fetch_body_now(self, email_id):
        return self.db.get_email_body(email_id)

    def fetch_blob_now(self, blob_id, name, ctype):
        self.downloads.append(blob_id)
        if blob_id not in self.blobs:
            return None
        path = self.tmp / blob_id
        path.write_bytes(self.blobs[blob_id])
        return path


class SeeingAssistant(FakeAssistant):
    def __init__(self, sees=True, **kw):
        super().__init__(**kw)
        self.sees, self.images = sees, []

    def sees_images(self):
        return self.sees

    def ask(self, system, user, json_schema=None, images=None):
        self.images.append(images or [])
        return super().ask(system, user, json_schema)


def att(blob, name, ctype, size, disposition="attachment", cid=None):
    return {"blobId": blob, "name": name, "type": ctype, "size": size, "disposition": disposition, "cid": cid}


def thread_with_attachments(db, attachments):  # noqa: F811
    db.upsert_emails([email("a1", "Quarterly numbers", "anna@example.com", "Anna", thread="T",
                            when="2026-12-01T09:00:00Z"),
                      email("a2", "Re: Quarterly numbers", "me@example.com", "Me", thread="T",
                            when="2026-12-02T09:00:00Z")])
    db.set_email_body(body("a1", text="Here are the numbers and a photo of the whiteboard.",
                           attachments=attachments))
    db.set_email_body(body("a2", text="Thanks, I will look."))


def test_summary_reads_documents_and_sends_images(db, tmp_path):  # noqa: F811
    pdf = samples.text_pdf(["Q4 revenue: 1.2 million"])
    picture = samples.png(64, 48)
    thread_with_attachments(db, [
        att("B1", "numbers.pdf", "application/pdf", len(pdf)),
        att("B2", "whiteboard.png", "image/png", len(picture)),
        att("B3", "logo.png", "image/png", 70, disposition="inline", cid="logo@x"),   # part of the HTML
        att("B4", "backup.zip", "application/zip", 5000),
    ])
    engine = FilesEngine(db, tmp_path, {"B1": pdf, "B2": picture})
    assistant = SeeingAssistant()
    got = []
    summaries.Summariser(db, engine, assistant, spawn=inline, deliver=inline).thread("T", got.append, pytest.fail)
    system, user = assistant.calls[0]
    assert "Attachments follow the message" in system
    assert "Attachment 1: numbers.pdf (PDF," in user
    if attachtext.pdf_text(pdf) is not None:
        assert "Q4 revenue: 1.2 million" in user
    assert "Attachment 2: whiteboard.png (PNG, 1" in user and "image 1 sent along" in user
    assert "backup.zip (ZIP, 5 KB): not read; Den Mail does not read this type" in user
    assert "logo.png" not in user and "B3" not in engine.downloads and "B4" not in engine.downloads
    assert assistant.images[0] == [Image("image/png", picture)]
    assert user.index("numbers.pdf") < user.index("--- Message 2 of 2")   # after the message it came with
    assert got[0].fingerprint.startswith("a1,a2|att:")
    # a second look is cached; it does not download again
    engine.downloads.clear()
    summaries.Summariser(db, engine, assistant, spawn=inline, deliver=inline).thread("T", got.append, pytest.fail)
    assert got[1].cached and not engine.downloads and len(assistant.calls) == 1


def test_a_model_without_eyes_only_hears_of_the_image(db, tmp_path):  # noqa: F811
    thread_with_attachments(db, [att("B2", "whiteboard.png", "image/png", 100)])
    engine = FilesEngine(db, tmp_path, {"B2": samples.png(4, 4)})
    assistant = SeeingAssistant(sees=False)
    summaries.Summariser(db, engine, assistant, spawn=inline, deliver=inline).thread("T", lambda s: None,
                                                                                    pytest.fail)
    assert "whiteboard.png (PNG, 100 bytes): an image; not sent, the model in use does not read images" \
        in assistant.calls[0][1]
    assert assistant.images == [[]] and not engine.downloads


def test_caps_keep_the_prompt_bounded(db, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(summaries, "ATTACH_TOTAL_CHARS", 1500)
    monkeypatch.setattr(summaries, "ATTACH_CHARS", 1000)
    texts = {f"T{i}": (f"file{i} " * 400).encode() for i in range(3)}
    thread_with_attachments(db, [
        *(att(b, f"{b}.txt", "text/plain", len(d)) for b, d in texts.items()),
        att("BIG", "scan.pdf", "application/pdf", 50_000_000),
    ])
    engine = FilesEngine(db, tmp_path, texts)
    assistant = SeeingAssistant()
    summaries.Summariser(db, engine, assistant, spawn=inline, deliver=inline).thread("T", lambda s: None,
                                                                                    pytest.fail)
    user = assistant.calls[0][1]
    assert user.count("file0") == user.count("file0 ") and "cut to its first 1000 characters" in user
    assert "T2.txt (TXT, 2 KB): not read; the attachments before it filled the room" in user
    assert "scan.pdf (PDF, 50.0 MB): not read; it is larger than the 10.0 MB" in user
    assert "BIG" not in engine.downloads and "T2" not in engine.downloads
    assert len(user) < 1500 + 2000


def test_a_failed_download_is_named(db, tmp_path):  # noqa: F811
    thread_with_attachments(db, [att("GONE", "minutes.docx", "", 1000)])
    assistant = SeeingAssistant()
    summaries.Summariser(db, FilesEngine(db, tmp_path, {}), assistant, spawn=inline, deliver=inline).thread(
        "T", lambda s: None, pytest.fail)
    assert "minutes.docx (DOCX, 1 KB): not read; it could not be downloaded" in assistant.calls[0][1]


def test_names_are_given_without_downloading_when_nothing_can_fetch():
    emails = [email("e1", "Hi", "a@example.com", "A")]
    bodies = {"e1": body("e1", text="See attached.", attachments=[att("B", "plan.pdf", "application/pdf", 2048)])}
    prompt = summaries.thread_prompt(emails, bodies)
    assert "Attachment 1: plan.pdf (PDF, 2 KB): not read" in prompt


def test_fingerprint_follows_the_attachments(db, tmp_path):  # noqa: F811
    assert summaries.attachment_key([{"id": "x"}], {"x": body("x", text="no attachments")}) == ""
    assert summaries.fingerprint(["a"], "", "") == "a"
    thread_with_attachments(db, [att("B1", "a.txt", "text/plain", 3)])
    engine = FilesEngine(db, tmp_path, {"B1": b"one", "B9": b"two"})
    assistant = SeeingAssistant()
    s = summaries.Summariser(db, engine, assistant, spawn=inline, deliver=inline)
    s.thread("T", lambda _s: None, pytest.fail)
    assert s.cached_thread("T") is not None
    # the same message, now with another file (a server that rewrote the part, a re-sync …)
    db.set_email_body(body("a1", text="Here are the numbers", attachments=[att("B9", "a.txt", "text/plain", 3)]))
    assert s.cached_thread("T") is None
    s.thread("T", lambda _s: None, pytest.fail)
    assert len(assistant.calls) == 2 and "two" in assistant.calls[1][1]


# ------------------------------------------------------------------ providers

PIC = Image("image/png", b"\x89PNGdata")


def test_anthropic_sends_image_blocks_before_the_text(server):  # noqa: F811
    server.answers["/v1/messages"] = (200, {"content": [{"type": "text", "text": "ok"}]})
    p = anthropic.Anthropic(server.url, "claude-haiku-4-5", "k")
    assert p.sees_images() and not anthropic.Anthropic(server.url, "claude-2.1").sees_images()
    p.complete("sys", "the thread", images=[PIC])
    content = server.requests[-1]["body"]["messages"][0]["content"]
    assert content[0] == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                      "data": PIC.base64}}
    assert content[1] == {"type": "text", "text": "the thread"}
    p.complete("sys", "plain")
    assert server.requests[-1]["body"]["messages"][0]["content"] == "plain"


def test_openai_sends_data_urls_to_vision_models(server):  # noqa: F811
    server.answers["/chat/completions"] = (200, {"choices": [{"message": {"content": "ok"}}]})
    p = openai.OpenAICompatible(server.url, "gpt-4o-mini", "k")
    p.complete("sys", "the thread", images=[PIC])
    content = server.requests[-1]["body"]["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "the thread"}
    assert content[1]["image_url"]["url"] == f"data:image/png;base64,{PIC.base64}"
    for model, sees in [("gpt-4o-mini", True), ("gpt-4.1", True), ("gpt-5-mini", True), ("o1-mini", False),
                        ("gpt-3.5-turbo", False), ("llama3.2", False), ("qwen2.5-vl-7b-instruct", True),
                        ("llava:13b", True), ("meta-llama/llama-3.2-11b-vision-instruct", True),
                        ("mistral-small-3.1-24b", True), ("gemma-3-27b-it", True), ("mistral-large", False)]:
        assert openai.OpenAICompatible(server.url, model).sees_images() is sees, model


def test_ollama_asks_the_server_whether_the_model_sees(server):  # noqa: F811
    server.answers["/api/show"] = (200, {"capabilities": ["completion", "vision"]})
    server.answers["/api/chat"] = (200, {"message": {"content": "ok"}})
    p = ollama.Ollama(server.url, "gemma3")
    assert p.sees_images() and p.sees_images()
    assert sum(r["path"] == "/api/show" for r in server.requests) == 1   # asked once
    p.complete("sys", "the thread", images=[PIC])
    assert server.requests[-1]["body"]["messages"][1]["images"] == [PIC.base64]
    server.answers["/api/show"] = (200, {"capabilities": ["completion"]})
    assert not ollama.Ollama(server.url, "llava").sees_images()        # the server knows better than the name
    del server.answers["/api/show"]                                     # an old server: the name decides
    assert ollama.Ollama(server.url, "llava:7b").sees_images()
    assert not ollama.Ollama(server.url, "llama3.2").sees_images()
