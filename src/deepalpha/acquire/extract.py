"""Decode bounded responses and extract text, HTML, JSON or local PDF output."""
import codecs
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
import zlib
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .transport import TransportError

PDF_TIMEOUT = 60
BLOCK = set("p div section article main header footer nav aside ul ol table tr blockquote pre figure figcaption dl dt dd h1 h2 h3 h4 h5 h6 li".split())
SKIP = set("script style noscript template svg iframe head".split())


def decode_body(response, limit):
    if response.oversize or len(response.body) > limit:
        raise TransportError("acquire_too_large")
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding == "identity":
        return response.body
    if encoding != "gzip":
        raise TransportError("acquire_type_unsupported")
    decoder = zlib.decompressobj(31)
    out = bytearray()
    try:
        for start in range(0, len(response.body), 65536):
            data = response.body[start:start + 65536]
            while True:
                chunk = decoder.decompress(data, min(65536, limit + 1 - len(out)))
                out.extend(chunk)
                if len(out) > limit:
                    raise TransportError("acquire_too_large")
                if decoder.unused_data:
                    raise TransportError("acquire_decode_failed")
                data = decoder.unconsumed_tail
                if not data and not chunk:
                    break
    except zlib.error as exc:
        raise TransportError("acquire_decode_failed") from exc
    if not decoder.eof:
        raise TransportError("acquire_decode_failed")
    return bytes(out)


def charset_parameter(content_type):
    msg = Message()
    msg["Content-Type"] = content_type
    return msg.get_param("charset")


class MetaCharset(HTMLParser):
    encoding = None

    def handle_starttag(self, tag, attrs):
        if tag == "meta" and not self.encoding:
            attrs = dict(attrs)
            self.encoding = attrs.get("charset")
            if not self.encoding and (attrs.get("http-equiv") or "").lower() == "content-type":
                self.encoding = charset_parameter(attrs.get("content") or "")


class TextLimit:
    def __init__(self, limit):
        self.left = limit
        self.bytes_left = 1800000
        self.parts = []
        self.truncated = False

    def append(self, value):
        if not value or self.truncated:
            return
        data = value[:self.left].encode("utf-8")
        piece = data[:self.bytes_left].decode("utf-8", "ignore")
        self.truncated = len(piece) < len(value)
        self.parts.append(piece)
        self.left -= len(piece)
        self.bytes_left -= len(piece.encode("utf-8"))


class HtmlText(HTMLParser):
    def __init__(self, url, output):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.output = output
        self.hidden = []
        self.title = None
        self.collect_title = False
        self.pre = False
        self.started = False
        self.pending = ""
        self.link = None
        self.link_text = False
        self.cells = 0

    def emit(self, value):
        if value:
            self.output.append(self.pending)
            self.pending = ""
            self.output.append(value)
            self.started = True

    def handle_data(self, data):
        if self.collect_title:
            self.title = re.sub(r"\s+", " ", self.title + data)[:201]
        if self.hidden or self.collect_title:
            return
        if self.link and data.strip():
            self.link_text = True
        if self.pre:
            self.emit(data)
            return
        value = re.sub(r"\s+", " ", data)
        if value.startswith(" ") and self.started and not self.pending:
            self.pending = " "
        self.emit(value.strip(" "))
        if value.endswith(" ") and self.started and not self.pending:
            self.pending = " "

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and (attrs.get("type") or "").lower() == "password":
            raise TransportError("acquire_login_required")
        if tag == "title" and self.title is None:
            self.title = ""
            self.collect_title = True
        if tag in SKIP:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag in BLOCK and self.started:
            self.pending = "\n\n"
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.emit("#" * int(tag[1]))
            self.pending = " "
        elif tag == "li":
            self.emit("-")
            self.pending = " "
        elif tag == "br" and self.started:
            self.pending = "\n\n" if "\n" in self.pending else "\n"
        elif tag == "tr":
            self.cells = 0
        elif tag in ("th", "td"):
            if self.cells:
                self.pending = " "
                self.emit("|")
                self.pending = " "
            self.cells += 1
        elif tag == "pre":
            self.pre = True
        elif tag == "a" and "href" in attrs:
            try:
                link = urljoin(self.url, attrs["href"])
                if urlsplit(link).scheme in ("http", "https"):
                    self.link, self.link_text = link, False
                    self.emit("[")
            except ValueError:
                pass

    def handle_endtag(self, tag):
        if tag == "title":
            self.collect_title = False
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "a" and self.link:
            if not self.link_text:
                self.emit(self.link)
            self.emit("](" + self.link + ")")
            self.link = None
        if tag == "pre":
            self.pre = False
        if tag in BLOCK and self.started:
            self.pending = "\n\n"


def pdf_text(body, command, limit):
    if command is None:
        raise TransportError("acquire_type_unsupported")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory).resolve() / "input.pdf"
        path.write_bytes(body)
        args = [str(path) if item == "{input}" else item for item in command]
        process = subprocess.Popen(args, cwd=directory, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   env={"PATH": os.defpath, "LANG": "C.UTF-8"},
                                   start_new_session=True)
        deadline = time.monotonic() + PDF_TIMEOUT
        output = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline:
                    if not selector.select(max(0, deadline - time.monotonic())):
                        break
                    chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
                    if not chunk:
                        if process.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                            return output.decode("utf-8", "replace").replace("\f", "\n\n")
                        break
                    output.extend(chunk)
                    if len(output) > limit:
                        break
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.stdout.close()
            process.wait()
    raise TransportError("acquire_extract_failed")


def extract(body, content_type, url, limit, command):
    media = content_type.partition(";")[0].strip().lower()
    html = media in ("text/html", "application/xhtml+xml")
    output = TextLimit(limit)
    charset = title = None
    try:
        if html or media in ("text/plain", "text/markdown", "text/csv"):
            charset = charset_parameter(content_type)
            if not charset and html:
                meta = MetaCharset()
                meta.feed(body[:4096].decode("latin-1"))
                charset = meta.encoding
            try:
                decoder = codecs.getincrementaldecoder(charset or "utf-8")("replace")
                if not isinstance(decoder.decode(b""), str):
                    raise LookupError
                b"".decode(charset or "utf-8")
            except (LookupError, ValueError, TypeError, AssertionError):
                charset = "utf-8"
            charset = charset or "utf-8"
            value = body.decode(charset, "replace").replace("\r\n", "\n").replace("\r", "\n")
            kind = "html" if html else "text"
            if html:
                parser = HtmlText(url, output)
                parser.feed(value)
                parser.close()
                if parser.started:
                    output.append("\n")
                title = parser.title.strip()[:200] if parser.title is not None else None
            else:
                output.append(value)
        elif media == "application/json":
            kind = "json"
            for piece in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(json.loads(body)):
                output.append(piece)
        elif media == "application/pdf":
            kind = "pdf"
            value = pdf_text(body, command, limit * 4)
            output.append(value.replace("\r\n", "\n").replace("\r", "\n"))
        else:
            raise TransportError("acquire_type_unsupported")
    except (ValueError, RecursionError, OSError, subprocess.TimeoutExpired, AssertionError,
            UnicodeError) as exc:
        raise TransportError("acquire_extract_failed") from exc
    text = "".join(output.parts)
    if not text.strip():
        raise TransportError("acquire_empty")
    return kind, charset, title, text, output.truncated
