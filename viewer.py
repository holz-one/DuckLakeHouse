"""
What the Warehouse viewer shows of a file.

Pictures, audio, video and PDFs are shown by the browser from the Warehouse file server. For the rest this
reads what can be shown safely and sends it as JSON: text in parts, mail with its headers and text, and the
text and tables of office documents. Nothing here runs or follows anything in a file: mail and attachments
come from strangers.
"""

import html
import mailbox
import re
import zipfile
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree

# Kinds of files, by extension. The viewer and its filters use the same lists.
KINDS: Dict[str, set] = {
    "mail": {"mbox", "eml"},
    "pdf": {"pdf"},
    "image": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "avif", "ico", "heic", "heif", "tif", "tiff"},
    "video": {"mp4", "m4v", "mov", "webm", "mkv", "avi", "ts", "3gp"},
    "audio": {"mp3", "m4a", "aac", "flac", "ogg", "opus", "wav", "mka", "amr"},
    "document": {"docx", "odt", "xlsx", "xlsm", "ods", "pptx", "pptm", "odp", "doc", "xls", "ppt", "rtf"},
    "table": {"csv", "tsv"},
    "markdown": {"md", "markdown"},
    "archive": {"zip"},
    "text": {
        "txt", "log", "json", "jsonl", "xml", "yaml", "yml", "sql", "ini", "conf", "cfg", "toml", "properties",
        "sh", "bash", "py", "js", "ts", "css", "c", "h", "cpp", "java", "kt", "php", "rb", "go", "rs",
        "html", "htm", "ics", "vcs", "vcf", "srt", "vtt", "svg", "env", "config",
    },
}
# The filters of the viewer: what each one finds
FILTERS: Dict[str, set] = {
    "mail": KINDS["mail"], "pdf": KINDS["pdf"], "image": KINDS["image"], "video": KINDS["video"], "audio": KINDS["audio"],
    "document": KINDS["document"] | KINDS["table"], "text": KINDS["text"] | KINDS["markdown"],
}
SHOWN_BY_BROWSER = {"pdf", "image", "video", "audio"}

TEXT_PART = 512 * 1024
MAIL_MESSAGES = 50  # an .mbox here holds one message; an imported one may hold many
MAIL_TEXT = 512 * 1024
MAIL_HTML = 2 * 1024 * 1024
MEMBER_BYTES = 32 * 1024 * 1024  # of one part of an office file, unpacked
TABLE_ROWS = 500
TABLE_COLUMNS = 60
ARCHIVE_ENTRIES = 1000
ATTACHMENTS_LISTED = 500


def kind_of(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    return next((kind for kind, exts in KINDS.items() if ext in exts), "other")


def view(path: Path, offset: int = 0) -> Dict[str, Any]:
    """What to show of a file: its kind and size, and for what the browser can't show by itself, its content."""
    kind, size = kind_of(path.name), path.stat().st_size
    answer: Dict[str, Any] = {"kind": kind, "size": size}
    if kind in SHOWN_BY_BROWSER:
        return answer
    if kind == "mail":
        return {**answer, **read_mail(path)}
    if kind == "document":
        return {**answer, **read_document(path)}
    if kind == "archive":
        return {**answer, **read_archive(path)}
    return {**answer, **read_text(path, offset)}


def read_text(path: Path, offset: int = 0) -> Dict[str, Any]:
    """A part of a text file, from offset, ending at a line's end. `next` is where the next part starts."""
    size = path.stat().st_size
    offset = min(max(0, offset), size)
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(TEXT_PART)
    if offset == 0 and _looks_binary(data):
        return {"kind": "binary"}
    end = offset + len(data)
    if end < size:
        cut = data.rfind(b"\n")
        if cut > 0:
            data = data[:cut + 1]
            end = offset + len(data)
    return {"text": data.decode("utf-8", errors="replace"), "offset": offset, "next": end if end < size else None}


def _looks_binary(data: bytes) -> bool:
    if data.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in data[:8192]


# ------------------------------------------------------------------------------------------------ mail
def mail_title(path: Path) -> Optional[Dict[str, str]]:
    """Subject, sender and date of the first message, for lists. Reads only the start of the file."""
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
    except OSError:
        return None
    if head.startswith(b"From "):
        head = head.partition(b"\n")[2]
    head = head.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    msg = BytesParser(policy=policy.default).parsebytes(head, headersonly=True)
    found = {name: _header(msg, name) for name in ("subject", "from", "date")}
    return found if any(found.values()) else None


def read_mail(path: Path) -> Dict[str, Any]:
    """The messages of an .mbox or .eml file, and the attachments that were taken out of it, if any."""
    messages: List[Dict[str, Any]] = []
    more = False
    if path.suffix.lower() == ".eml":
        with open(path, "rb") as f:
            messages.append(_message(f.read()))
    else:
        box = mailbox.mbox(str(path), create=False)
        try:
            for n, key in enumerate(box.iterkeys()):
                if n == MAIL_MESSAGES:
                    more = True
                    break
                messages.append(_message(box.get_bytes(key)))
        finally:
            box.close()
    answer: Dict[str, Any] = {"messages": messages, "more_messages": more}
    # Mail imports put a message's attachments in a folder named after its file
    folder = path.with_suffix("")
    if folder.is_dir():
        files = sorted((e for e in folder.iterdir() if e.is_file() and not e.name.startswith(".")), key=lambda e: e.name)
        answer["attachment_folder"] = folder.name
        answer["attachment_files"] = [{"name": e.name, "size": e.stat().st_size, "kind": kind_of(e.name)}
                                      for e in files[:ATTACHMENTS_LISTED]]
    return answer


def _header(msg, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:  # a header that can't be decoded: show it as it is
        value = next((v for k, v in msg.raw_items() if k.lower() == name.lower()), None)
    return re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""


def _message(raw: bytes) -> Dict[str, Any]:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    found: Dict[str, Any] = {name: _header(msg, name) for name in ("from", "to", "cc", "date", "subject")}
    plain, rich = _body(msg, "plain"), _body(msg, "html")
    text = _content(plain) if plain is not None else (html_to_text(_content(rich)) if rich is not None else "")
    found["text"] = text[:MAIL_TEXT]
    found["text_cut"] = len(text) > MAIL_TEXT
    if rich is not None:
        markup = _content(rich)
        found["html"] = markup[:MAIL_HTML] if len(markup) <= MAIL_HTML else None  # a cut page would show wrong
    attachments = []
    try:
        for part in msg.iter_attachments():
            data = part.get_payload(decode=True)
            attachments.append({"name": _safe_name(part.get_filename()), "type": part.get_content_type(),
                                "size": len(data) if isinstance(data, bytes) else 0})
    except Exception:
        pass
    found["attachments"] = attachments
    return found


def _body(msg, subtype: str):
    try:
        return msg.get_body(preferencelist=(subtype,))
    except Exception:
        return None


def _content(part) -> str:
    try:
        content = part.get_content()
        return content if isinstance(content, str) else ""
    except Exception:  # an unknown character set, or a broken encoding
        data = part.get_payload(decode=True)
        return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else ""


def _safe_name(name: Optional[str]) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "", name or "").strip() or "(no name)"


class _TextOfHtml(HTMLParser):
    BLOCKS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "hr", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "title"):
            self.skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "title"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _TextOfHtml()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:
        return html.unescape(re.sub(r"<[^>]*>", " ", markup))
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", "".join(parser.parts))
    return re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", text).strip()


# ------------------------------------------------------------------------------------------------ office files
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"
TEXT_NS = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
TABLE_NS = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
DRAW_NS = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"


class TooLarge(Exception):
    pass


def read_document(path: Path) -> Dict[str, Any]:
    """`blocks`: headings, paragraphs, tables and slides. Older formats such as .doc are only for download."""
    ext = path.suffix.lower().lstrip(".")
    readers = {"docx": _docx, "xlsx": _xlsx, "xlsm": _xlsx, "pptx": _pptx, "pptm": _pptx,
               "odt": _odt, "ods": _ods, "odp": _odp}
    if ext not in readers:
        return {"unsupported": True}
    try:
        with zipfile.ZipFile(path) as z:
            blocks, cut = readers[ext](z)
    except TooLarge:
        return {"unsupported": True, "reason": "Its content is too large to show here."}
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, ValueError, OSError):
        return {"unsupported": True, "reason": "The file is damaged, or not what its name says."}
    return {"blocks": blocks, "cut": cut}


def _xml(z: zipfile.ZipFile, name: str) -> ElementTree.Element:
    info = z.getinfo(name)
    if info.file_size > MEMBER_BYTES:
        raise TooLarge(name)
    with z.open(info) as f:
        data = f.read(MEMBER_BYTES + 1)
    if len(data) > MEMBER_BYTES:
        raise TooLarge(name)
    return ElementTree.fromstring(data)


def _numbered(names: List[str], pattern: str) -> List[str]:
    found = [(int(m.group(1)), n) for n in names if (m := re.fullmatch(pattern, n))]
    return [n for _, n in sorted(found)]


def _docx(z: zipfile.ZipFile):
    body = _xml(z, "word/document.xml").find(f"{W}body")
    blocks: List[Dict[str, Any]] = []
    for element in list(body) if body is not None else []:
        if element.tag == f"{W}p":
            text = "".join(t.text or "" for t in element.iter(f"{W}t"))
            style = element.find(f"{W}pPr/{W}pStyle")
            name = (style.get(f"{W}val") or "") if style is not None else ""
            level = re.fullmatch(r"(?i)heading(\d)|title", name)
            if level:
                blocks.append({"type": "heading", "level": int(level.group(1) or 1), "text": text})
            elif text.strip():
                blocks.append({"type": "paragraph", "text": text})
        elif element.tag == f"{W}tbl":
            rows = [[" ".join("".join(t.text or "" for t in p.iter(f"{W}t")) for p in cell.iter(f"{W}p"))
                     for cell in row.findall(f"{W}tc")][:TABLE_COLUMNS]
                    for row in element.findall(f"{W}tr")[:TABLE_ROWS]]
            blocks.append({"type": "table", "rows": rows})
    return blocks, False


def _column(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]*", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return max(n - 1, 0)


def _xlsx(z: zipfile.ZipFile):
    names = z.namelist()
    shared = []
    if "xl/sharedStrings.xml" in names:
        shared = ["".join(t.text or "" for t in si.iter(f"{S}t")) for si in _xml(z, "xl/sharedStrings.xml").findall(f"{S}si")]
    targets = {}
    if "xl/_rels/workbook.xml.rels" in names:
        for rel in _xml(z, "xl/_rels/workbook.xml.rels").findall(f"{PR}Relationship"):
            target = rel.get("Target", "")
            targets[rel.get("Id")] = target.lstrip("/") if target.startswith("/") else "xl/" + target
    sheets = [(s.get("name") or "Sheet", targets.get(s.get(f"{R}id"))) for s in _xml(z, "xl/workbook.xml").iter(f"{S}sheet")]
    if not all(t in names for _, t in sheets):
        sheets = [(Path(n).stem, n) for n in _numbered(names, r"xl/worksheets/sheet(\d+)\.xml")]
    blocks, cut = [], False
    for title, target in sheets:
        rows: List[List[str]] = []
        for row in _xml(z, target).iter(f"{S}row"):
            if len(rows) == TABLE_ROWS:
                cut = True
                break
            values: List[str] = []
            for cell in row.findall(f"{S}c"):
                column = _column(cell.get("r", "")) if cell.get("r") else len(values)
                if column >= TABLE_COLUMNS:
                    cut = True
                    continue
                kind, v = cell.get("t"), cell.find(f"{S}v")
                if kind == "inlineStr":
                    value = "".join(t.text or "" for t in cell.iter(f"{S}t"))
                elif kind == "s" and v is not None and (v.text or "").isdigit() and int(v.text) < len(shared):
                    value = shared[int(v.text)]
                elif kind == "b" and v is not None:
                    value = "TRUE" if v.text == "1" else "FALSE"
                else:
                    value = v.text or "" if v is not None else ""
                values.extend([""] * (column - len(values)))
                values.append(value)
            rows.append(values)
        blocks.append({"type": "table", "name": title, "rows": rows})
    return blocks, cut


def _pptx(z: zipfile.ZipFile):
    blocks = []
    for n, name in enumerate(_numbered(z.namelist(), r"ppt/slides/slide(\d+)\.xml"), 1):
        lines = ["".join(t.text or "" for t in p.iter(f"{A}t")) for p in _xml(z, name).iter(f"{A}p")]
        blocks.append({"type": "slide", "number": n, "lines": [line for line in lines if line.strip()]})
    return blocks, False


def _odf_text(element) -> str:
    """The text of an OpenDocument paragraph, with its spaces, tabs and line breaks."""
    parts = [element.text or ""]
    for child in element:
        if child.tag == f"{TEXT_NS}s":
            parts.append(" " * int(child.get(f"{TEXT_NS}c", "1") or 1))
        elif child.tag == f"{TEXT_NS}tab":
            parts.append("\t")
        elif child.tag == f"{TEXT_NS}line-break":
            parts.append("\n")
        else:
            parts.append(_odf_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _odt(z: zipfile.ZipFile):
    blocks: List[Dict[str, Any]] = []

    def walk(element):
        for child in element:
            if child.tag == f"{TEXT_NS}h":
                blocks.append({"type": "heading", "level": int(child.get(f"{TEXT_NS}outline-level", "1") or 1),
                               "text": _odf_text(child)})
            elif child.tag == f"{TEXT_NS}p":
                text = _odf_text(child)
                if text.strip():
                    blocks.append({"type": "paragraph", "text": text})
            elif child.tag == f"{TABLE_NS}table":
                rows = [["\n".join(_odf_text(p) for p in cell.iter(f"{TEXT_NS}p"))
                         for cell in row if cell.tag == f"{TABLE_NS}table-cell"][:TABLE_COLUMNS]
                        for row in child.iter(f"{TABLE_NS}table-row")][:TABLE_ROWS]
                blocks.append({"type": "table", "rows": rows})
            else:  # sections, lists and frames hold paragraphs too
                walk(child)

    walk(_xml(z, "content.xml"))
    return blocks, False


def _ods(z: zipfile.ZipFile):
    blocks, cut = [], False
    for table in _xml(z, "content.xml").iter(f"{TABLE_NS}table"):
        rows: List[List[str]] = []
        for row in table.iter(f"{TABLE_NS}table-row"):
            values: List[str] = []
            for cell in row:
                if cell.tag not in (f"{TABLE_NS}table-cell", f"{TABLE_NS}covered-table-cell"):
                    continue
                text = "\n".join(_odf_text(p) for p in cell.findall(f"{TEXT_NS}p"))
                repeat = min(int(cell.get(f"{TABLE_NS}number-columns-repeated", "1") or 1), TABLE_COLUMNS)
                values.extend([text] * repeat)
            while values and not values[-1]:  # empty cells repeated to the sheet's edge
                values.pop()
            if len(values) > TABLE_COLUMNS:
                values, cut = values[:TABLE_COLUMNS], True
            repeat = min(int(row.get(f"{TABLE_NS}number-rows-repeated", "1") or 1), TABLE_ROWS)
            rows.extend([values] * (repeat if values else 1))
            if len(rows) >= TABLE_ROWS:
                rows, cut = rows[:TABLE_ROWS], True
                break
        while rows and not rows[-1]:
            rows.pop()
        blocks.append({"type": "table", "name": table.get(f"{TABLE_NS}name") or "Sheet", "rows": rows})
    return blocks, cut


def _odp(z: zipfile.ZipFile):
    blocks = []
    for n, page in enumerate(_xml(z, "content.xml").iter(f"{DRAW_NS}page"), 1):
        lines = [_odf_text(p) for p in page.iter() if p.tag in (f"{TEXT_NS}p", f"{TEXT_NS}h")]
        blocks.append({"type": "slide", "number": n, "lines": [line for line in lines if line.strip()]})
    return blocks, False


def read_archive(path: Path) -> Dict[str, Any]:
    """What a zip file holds. Nothing is unpacked."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
    except (zipfile.BadZipFile, OSError):
        return {"unsupported": True, "reason": "The file is damaged, or not what its name says."}
    return {"entries": [{"name": i.filename, "size": i.file_size, "folder": i.is_dir()} for i in infos[:ARCHIVE_ENTRIES]],
            "entry_count": len(infos)}
