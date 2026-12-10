"""Plain-text, .eml, and .msg extractors, plus the encoding and HTML utilities they share.

All extractors follow the same (raw, vision, suffix) -> str signature as the
rich-format extractors, with vision unused. They are synchronous transforms
wrapped in asyncio.to_thread.
"""
from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Sequence
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path

logger = logging.getLogger(__name__)

_UNNAMED_ATTACHMENT = "(unnamed)"
_CHARSET_SNIFF_BYTES = 4096

# Byte-order marks and the codec each announces.
# UTF-32 LE begins with the UTF-16 LE mark, so longer marks come first.
_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


# ---------------------------------------------------------------------------
# Encoding detection
# ---------------------------------------------------------------------------

def decode_bytes(raw: bytes, declared: str = "") -> str:
    """Bytes → text with no guessing beyond what the bytes prove.

    Priority: BOM (authoritative) → declared charset → strict UTF-8 →
    cp1252 (Windows ANSI) → latin-1 (accepts every byte, so always succeeds).
    BOM-less UTF-16 is intentionally absent: half of all even-length cp1252
    files would decode as CJK.
    """
    encodings = [enc for mark, enc in _BOMS if raw.startswith(mark)][:1]
    encodings += [declared] if declared else []
    encodings += ["utf-8", "cp1252", "latin-1"]
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    raise AssertionError("latin-1 decodes every byte string")  # pragma: no cover


def decode_txt(raw: bytes) -> str:
    return decode_bytes(raw)


# ---------------------------------------------------------------------------
# HTML → plain text (used for HTML email bodies; .html files use html.py)
# ---------------------------------------------------------------------------

class _HtmlText(HTMLParser):
    """Visible text of an HTML page: no scripts or styles, block elements on
    their own lines, table cells separated by tabs."""

    _SKIP = {"script", "style", "noscript", "head", "template", "svg"}
    _BLOCK = {
        "p", "div", "br", "li", "tr", "section", "article", "header", "footer",
        "table", "ul", "ol", "blockquote", "pre", "hr",
        "h1", "h2", "h3", "h4", "h5", "h6",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("\t")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def _html_to_text(markup: str) -> str:
    parser = _HtmlText()
    parser.feed(markup)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r"[ \xa0]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"(?m)^\t+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    title = parser.title.strip()
    return f"{title}\n\n{text}".strip() if title else text


def html_bytes_to_text(raw: bytes) -> str:
    """An .html / .htm file decoded using its own <meta charset>."""
    meta = re.search(rb"charset=[\"']?([\w-]+)", raw[:_CHARSET_SNIFF_BYTES], re.IGNORECASE)
    return _html_to_text(decode_bytes(raw, meta.group(1).decode("ascii") if meta else ""))


# ---------------------------------------------------------------------------
# E-mail helpers
# ---------------------------------------------------------------------------

def _header_lines(pairs: Iterable[tuple[str, object]]) -> list[str]:
    return [f"{label}: {value}" for label, value in pairs if value]


def _message_text(lines: list[str], body: str, attachments: Sequence[str]) -> str:
    if attachments:
        lines = lines + ["Attachments: " + ", ".join(attachments)]
    return "\n".join(lines) + "\n\n" + body.strip()


def _eml_to_text(raw: bytes) -> str:
    """Headers, body, and attachment names of an .eml message."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    lines = _header_lines(
        (name, message[name]) for name in ("From", "To", "Cc", "Date", "Subject")
    )
    body = ""
    part = message.get_body(preferencelist=("plain", "html"))
    if part is not None:
        content = part.get_content()
        body = _html_to_text(content) if part.get_content_type() == "text/html" else content
    attachments = [a.get_filename() or _UNNAMED_ATTACHMENT for a in message.iter_attachments()]
    return _message_text(lines, body, attachments)


def _msg_text(message) -> str:
    """Headers, body, and attachment names from an open extract_msg.Message."""
    lines = _header_lines([
        ("From", message.sender),
        ("To", message.to),
        ("Cc", message.cc),
        ("Date", message.date),
        ("Subject", message.subject),
    ])
    body = message.body or ""
    if not str(body).strip() and message.htmlBody:
        html = message.htmlBody
        body = _html_to_text(html if isinstance(html, str) else decode_bytes(html))
    names = [
        getattr(a, "longFilename", None) or getattr(a, "shortFilename", None) or _UNNAMED_ATTACHMENT
        for a in message.attachments
    ]
    return _message_text(lines, str(body), names)


def _msg_to_text(raw: bytes) -> str:
    """Headers, body, and attachment names of an Outlook .msg message."""
    try:
        import extract_msg
    except ImportError as e:
        raise RuntimeError(
            "Parsing .msg files needs the 'extract-msg' package, which is not installed."
        ) from e
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "message.msg")
        Path(path).write_bytes(raw)
        message = extract_msg.Message(path)
        try:
            return _msg_text(message)
        finally:
            message.close()


# ---------------------------------------------------------------------------
# Async extractors
# ---------------------------------------------------------------------------

async def extract_txt(raw: bytes, vision, suffix: str) -> str:
    return await asyncio.to_thread(decode_txt, raw)


async def extract_eml(raw: bytes, vision, suffix: str) -> str:
    return await asyncio.to_thread(_eml_to_text, raw)


async def extract_msg(raw: bytes, vision, suffix: str) -> str:
    return await asyncio.to_thread(_msg_to_text, raw)
