"""What a summary can read of an attachment: plain text for the common types, images for a
model that sees them.

No new dependency: text, CSV, Markdown, HTML and calendar invites are read with the standard
library, Office and OpenDocument files are zip archives of XML read with `zipfile` and a few
regular expressions, and a PDF goes to the first text extractor that is there (pypdf when
installed, PDFKit on macOS, Poppler's GObject bindings or `pdftotext` on Linux). Images are
scaled down with GdkPixbuf, which GTK brings anyway. Everything here runs on a worker thread.
"""

from __future__ import annotations

import base64
import contextlib
import html
import io
import logging
import re
import shutil
import subprocess  # nosec B404 - pdftotext only, fixed argument list, no shell
import sys
import zipfile

log = logging.getLogger(__name__)

PDF_PAGES = 30                    # pages read from a PDF; the rest would not fit anyway
ZIP_MEMBER_MAX = 20_000_000       # bytes one XML part of an Office file may unpack to (zip bombs)
IMAGE_EDGE = 1568                 # longest side sent to a model; what Anthropic recommends
IMAGE_SEND_MAX = 3_500_000        # bytes of one image after scaling (base64 adds a third)
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}   # what every vision API takes

TEXT_TYPES = {"text/plain", "text/csv", "text/tab-separated-values", "text/markdown", "text/x-markdown",
              "application/json", "application/xml", "text/xml", "application/csv"}
OFFICE = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
}
TEXT_EXTENSIONS = {"txt", "text", "csv", "tsv", "md", "markdown", "json", "xml", "log", "yaml", "yml", "ini"}
IMAGE_EXTENSIONS = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
                    "webp": "image/webp", "heic": "image/heic", "tif": "image/tiff", "tiff": "image/tiff"}


def kind(name: str, ctype: str) -> str:
    """What sort of attachment this is, for reading: text, html, ics, pdf, docx, xlsx, pptx,
    odt, ods, odp, image, or "" for one only named. The extension decides when the type is
    the generic application/octet-stream that many mailers send."""
    ctype = (ctype or "").lower().split(";")[0].strip()
    ext = (name or "").rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    if ctype == "text/calendar" or ext in ("ics", "ical", "ifb"):
        return "ics"
    if ctype == "application/pdf" or ext == "pdf":
        return "pdf"
    for key, mime in OFFICE.items():
        if ctype == mime or ext == key:
            return key
    if ctype in ("text/html", "application/xhtml+xml") or ext in ("html", "htm", "xhtml"):
        return "html"
    if ctype.startswith("image/") or ext in IMAGE_EXTENSIONS:
        return "image"
    if ctype in TEXT_TYPES or ext in TEXT_EXTENSIONS:
        return "text"
    if ctype.startswith("text/") and ctype not in ("text/rtf", "text/x-vcard", "text/vcard"):
        return "text"
    return ""


def label(name: str, ctype: str) -> str:
    """A short type for the prompt: the extension in capitals, or the MIME type."""
    ext = (name or "").rsplit(".", 1)[-1] if "." in (name or "") else ""
    return ext.upper() if 0 < len(ext) <= 5 and ext.isalnum() else (ctype or "unknown type")


def human_size(n: int) -> str:
    if n < 1000:
        return f"{n} bytes"
    if n < 1_000_000:
        return f"{n / 1000:.0f} KB"
    return f"{n / 1_000_000:.1f} MB"


# ------------------------------------------------------------------------ text

def read_text(data: bytes, name: str, ctype: str, limit: int) -> tuple[str, str]:
    """(text, note): the readable text of a document cut to `limit` characters, and why it is
    empty or cut ("" when it is whole). Never raises; an unreadable file is a note."""
    k = kind(name, ctype)
    try:
        text = _EXTRACT[k](data) if k in _EXTRACT else None
    except Exception as e:  # noqa: BLE001 - a broken file is the sender's problem, not the summary's
        log.info("could not read %s: %s", name, e)
        return "", "could not be read"
    if text is None:
        return "", "no text extractor for PDFs is available here" if k == "pdf" else "its type cannot be read"
    text = _tidy(text)
    if not text:
        return "", "it has no text (perhaps a scan)" if k == "pdf" else "it is empty"
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0] if " " in text[limit - 200:limit] else text[:limit]
        return cut.rstrip() + " […]", f"cut to its first {limit} characters of {len(text)}"
    return text, ""


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t\u00a0]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def _html(data: bytes) -> str:
    from .html.totext import html_to_text

    return html_to_text(decode(data), link_targets=False)


# -- calendar invites

_ICS_FIELDS = (("SUMMARY", "Event"), ("DTSTART", "Starts"), ("DTEND", "Ends"), ("DURATION", "Duration"),
               ("RRULE", "Repeats"), ("LOCATION", "Location"), ("ORGANIZER", "Organizer"),
               ("STATUS", "Status"), ("DESCRIPTION", "Description"))


def ics_text(data: bytes) -> str:
    """The events of an iCalendar file as a few labelled lines each."""
    lines = re.sub(r"\r?\n[ \t]", "", decode(data)).splitlines()   # unfold continued lines
    out: list[str] = []
    event: dict[str, str] | None = None
    attendees: list[str] = []
    for line in lines:
        key, _, value = line.partition(":")
        name, *params = key.split(";")
        name = name.upper()
        if name == "METHOD" and value.strip():
            out.append({"REQUEST": "An invitation", "CANCEL": "A cancellation",
                        "REPLY": "A reply to an invitation"}.get(value.strip().upper(), f"Method: {value.strip()}"))
        elif name == "BEGIN" and value.upper() == "VEVENT":
            event, attendees = {}, []
        elif name == "END" and value.upper() == "VEVENT" and event is not None:
            out.append("\n".join(f"{title}: {event[f]}" for f, title in _ICS_FIELDS if event.get(f)))
            if attendees:
                out[-1] += "\nAttendees: " + ", ".join(attendees[:20]) + (" …" if len(attendees) > 20 else "")
            event = None
        elif event is not None and name in dict(_ICS_FIELDS):
            event[name] = _ics_value(name, params, value)
        elif event is not None and name == "ATTENDEE":
            attendees.append(_ics_person(params, value))
    return "\n\n".join(p for p in out if p)


def _ics_value(name: str, params: list[str], value: str) -> str:
    if name in ("DTSTART", "DTEND"):
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})\d{2}(Z?))?", value.strip())
        if m:
            y, mo, d, h, mi, z = m.groups()
            text = f"{y}-{mo}-{d}" + (f" {h}:{mi}" if h else "")
            tz = next((p.split("=", 1)[1] for p in params if p.upper().startswith("TZID=")), "")
            return text + (" UTC" if z else f" ({tz})" if tz else "")
    if name == "ORGANIZER":
        return _ics_person(params, value)
    return value.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").strip()


def _ics_person(params: list[str], value: str) -> str:
    addr = re.sub(r"(?i)^mailto:", "", value.strip())
    cn = next((p.split("=", 1)[1].strip('"') for p in params if p.upper().startswith("CN=")), "")
    return f"{cn} <{addr}>" if cn and cn != addr else addr


# -- PDF

def pdf_text(data: bytes) -> str | None:
    """The text of a PDF from the first extractor that is there; None when none is."""
    for extractor in (_pdf_pypdf, _pdf_pdfkit, _pdf_poppler, _pdf_pdftotext):
        try:
            text = extractor(data)
        except ImportError:
            continue
        except Exception as e:  # noqa: BLE001 - any parser error means no text
            log.info("%s could not read a PDF: %s", extractor.__name__, e)
            return ""
        if text is not None:
            return text
    return None


def _pdf_pypdf(data: bytes) -> str | None:
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(data))
    return "\n\n".join((page.extract_text() or "") for page in reader.pages[:PDF_PAGES])


def _pdf_pdfkit(data: bytes) -> str | None:
    if sys.platform != "darwin":
        return None
    import objc
    from Foundation import NSData
    from Quartz import PDFDocument

    with objc.autorelease_pool():
        doc = PDFDocument.alloc().initWithData_(NSData.dataWithBytes_length_(data, len(data)))
        if doc is None:
            raise ValueError("not a PDF")
        pages = [doc.pageAtIndex_(i) for i in range(min(doc.pageCount(), PDF_PAGES))]
        return "\n\n".join(str(p.string() or "") for p in pages if p is not None)


def _pdf_poppler(data: bytes) -> str | None:
    import gi

    try:
        gi.require_version("Poppler", "0.18")
    except ValueError as e:
        raise ImportError(str(e)) from e
    from gi.repository import GLib, Poppler

    doc = Poppler.Document.new_from_bytes(GLib.Bytes.new(data), None)
    return "\n\n".join(doc.get_page(i).get_text() or "" for i in range(min(doc.get_n_pages(), PDF_PAGES)))


def _pdf_pdftotext(data: bytes) -> str | None:
    tool = shutil.which("pdftotext")
    if not tool:
        return None
    run = subprocess.run([tool, "-q", "-l", str(PDF_PAGES), "-enc", "UTF-8", "-", "-"],  # nosec B603
                         input=data, capture_output=True, timeout=30, check=False)
    return run.stdout.decode("utf-8", "replace") if run.returncode == 0 else ""


# -- Office Open XML and OpenDocument: zip archives of XML

def _zip_part(z: zipfile.ZipFile, name: str) -> str:
    info = z.getinfo(name)
    if info.file_size > ZIP_MEMBER_MAX:
        raise ValueError(f"{name} unpacks to {info.file_size} bytes")
    return z.read(info).decode("utf-8", "replace")


def _xml_text(xml: str, paragraph: str, tab: str = "", drop: tuple[str, ...] = ()) -> str:
    """The character data of an XML part: `paragraph` closing tags become line breaks, the
    `drop` elements (field codes, deleted text) go with their content, all other tags vanish."""
    for tag in drop:
        xml = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}>", "", xml, flags=re.DOTALL)
    xml = re.sub(rf"</{paragraph}>", "\n", xml)
    if tab:
        xml = re.sub(rf"<{tab}\s*/>", "\t", xml)
    xml = re.sub(r"<[^>]*/?>", "", xml)
    return html.unescape(xml)


def _numbered(names: list[str], pattern: str) -> list[str]:
    found = [(int(m.group(1)), n) for n in names if (m := re.fullmatch(pattern, n))]
    return [n for _i, n in sorted(found)]


def docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = _zip_part(z, "word/document.xml")
    xml = re.sub(r"<w:br\s*/>", "\n", xml)
    return _xml_text(xml, "w:p", "w:tab", drop=("w:instrText", "w:delText"))


def pptx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = _numbered(z.namelist(), r"ppt/slides/slide(\d+)\.xml")
        out = []
        for n, name in enumerate(slides, 1):
            text = _tidy(_xml_text(_zip_part(z, name), "a:p"))
            if text:
                out.append(f"Slide {n}:\n{text}")
    return "\n\n".join(out)


def xlsx_text(data: bytes) -> str:
    """Each sheet as rows of tab-separated cells, shared strings resolved."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in re.findall(r"<si>(.*?)</si>", _zip_part(z, "xl/sharedStrings.xml"), re.DOTALL):
                shared.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.DOTALL))))
        titles = []
        if "xl/workbook.xml" in names:
            titles = [html.unescape(t) for t in re.findall(r'<sheet\b[^>]*\bname="([^"]*)"', _zip_part(z, "xl/workbook.xml"))]
        out = []
        for i, name in enumerate(_numbered(names, r"xl/worksheets/sheet(\d+)\.xml")):
            rows = []
            for row in re.findall(r"<row\b[^>]*>(.*?)</row>", _zip_part(z, name), re.DOTALL):
                cells = []
                for attrs, body in re.findall(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", row, re.DOTALL):
                    cells.append(_cell(attrs, body, shared))
                if any(cells):
                    rows.append("\t".join(cells).rstrip("\t"))
            if rows:
                out.append(f"Sheet {titles[i] if i < len(titles) else i + 1}:\n" + "\n".join(rows))
    return "\n\n".join(out)


def _cell(attrs: str, body: str, shared: list[str]) -> str:
    kind_ = re.search(r'\bt="([^"]*)"', attrs)
    if kind_ and kind_.group(1) == "inlineStr":
        return html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", body or "", re.DOTALL)))
    value = re.search(r"<v>(.*?)</v>", body or "", re.DOTALL)
    if not value:
        return ""
    v = html.unescape(value.group(1))
    if kind_ and kind_.group(1) == "s":
        with contextlib.suppress(ValueError, IndexError):
            return shared[int(v)]
    return v


def odf_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = _zip_part(z, "content.xml")
    xml = re.sub(r"</table:table-cell>", "\t", xml)
    xml = re.sub(r"</table:table-row>", "\n", xml)
    xml = re.sub(r"<text:line-break\s*/>", "\n", xml)
    return _xml_text(xml, "text:(?:p|h)", "text:tab")


_EXTRACT = {
    "text": decode, "html": _html, "ics": ics_text, "pdf": pdf_text,
    "docx": docx_text, "xlsx": xlsx_text, "pptx": pptx_text,
    "odt": odf_text, "ods": odf_text, "odp": odf_text,
}


# ---------------------------------------------------------------------- images

def image_for_model(data: bytes, ctype: str) -> tuple[str, bytes] | None:
    """(media type, bytes) of an image a vision model takes: scaled so its longest side is at
    most IMAGE_EDGE, re-encoded when the format is not one every API reads. None when it
    cannot be decoded or stays too big."""
    ctype = (ctype or "").lower().split(";")[0].strip()
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
    except (ImportError, ValueError):
        return (ctype, data) if ctype in IMAGE_TYPES and len(data) <= IMAGE_SEND_MAX else None
    try:
        loader = GdkPixbuf.PixbufLoader()
        loader.write(data)
        loader.close()
        pixbuf = loader.get_pixbuf()
    except Exception as e:  # noqa: BLE001 - GLib.Error for formats GdkPixbuf has no loader for (HEIC …)
        log.info("image not decoded: %s", e)
        return None
    if pixbuf is None:
        return None
    w, h = pixbuf.get_width(), pixbuf.get_height()
    if max(w, h) <= IMAGE_EDGE and ctype in IMAGE_TYPES and len(data) <= IMAGE_SEND_MAX:
        return ctype, data
    if max(w, h) > IMAGE_EDGE:
        scale = IMAGE_EDGE / max(w, h)
        pixbuf = pixbuf.scale_simple(max(1, round(w * scale)), max(1, round(h * scale)),
                                     GdkPixbuf.InterpType.BILINEAR)
    try:
        if pixbuf.get_has_alpha():
            ok, out = pixbuf.save_to_bufferv("png", [], [])
            mime = "image/png"
        else:
            ok, out = pixbuf.save_to_bufferv("jpeg", ["quality"], ["85"])
            mime = "image/jpeg"
    except Exception as e:  # noqa: BLE001 - GLib.Error from the encoder
        log.info("image not encoded: %s", e)
        return None
    return (mime, bytes(out)) if ok and len(out) <= IMAGE_SEND_MAX else None


def data_url(media_type: str, data: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"
