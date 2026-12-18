"""The Warehouse viewer: what it shows of files, its projects and folders, and who may see them."""

import os
import re
import time
import zipfile
from pathlib import Path

import pytest
from test_security import load_app  # noqa: F401  (fixture)

import DuckLake
import viewer

PLAIN = b"""From sender@example.com Mon Jan  1 10:00:00 2024
From: =?utf-8?q?M=C3=BCller?= <m@example.com>
To: me@example.com
Subject: =?utf-8?b?U2FsYW0g2LPZhNin2YU=?=
Date: Mon, 1 Jan 2024 10:00:00 +0000
Content-Type: text/plain; charset=utf-8

Hello,
the plan is ready.

From sender@example.com Tue Jan  2 10:00:00 2024
From: b@example.com
Subject: Rich
Content-Type: multipart/mixed; boundary="b1"

--b1
Content-Type: text/html; charset=utf-8

<html><head><style>p{}</style><script>alert(1)</script></head><body><p>Seen <b>here</b></p><img src="https://tracker.example/x.png"></body></html>
--b1
Content-Type: application/pdf; name="report.pdf"
Content-Disposition: attachment; filename="report.pdf"
Content-Transfer-Encoding: base64

JVBERi0xLjQK
--b1--
"""


def office(path: Path, members: dict) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, text in members.items():
            z.writestr(name, text)
    return path


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
ODF = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
       'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"')


@pytest.mark.parametrize("name,kind", [
    ("a.MBOX", "mail"), ("x.pdf", "pdf"), ("p.JPG", "image"), ("v.mkv", "video"), ("s.flac", "audio"), ("d.docx", "document"),
    ("t.csv", "table"), ("r.md", "markdown"), ("z.zip", "archive"), ("n.txt", "text"), ("noext", "other"), ("x.bin", "other"),
])
def test_kinds(name, kind):
    assert viewer.kind_of(name) == kind


def test_text_comes_in_parts_that_end_with_a_line(tmp_path, monkeypatch):
    monkeypatch.setattr(viewer, "TEXT_PART", 100)
    f = tmp_path / "a.log"
    lines = [f"line {n} ق" for n in range(40)]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    text, offset = "", 0
    while offset is not None:
        part = viewer.view(f, offset)
        assert part["kind"] == "text" and part["text"].endswith("\n")
        text += part["text"]
        offset = part["next"]
    assert text.splitlines() == lines
    (tmp_path / "b.dat").write_bytes(b"\x00\x01binary")
    assert viewer.view(tmp_path / "b.dat")["kind"] == "binary"
    (tmp_path / "c").write_text("plain words")
    assert viewer.view(tmp_path / "c")["text"] == "plain words"


def test_mail_shows_headers_text_and_attachments(tmp_path):
    box = tmp_path / "2024/01/01/msg_1.mbox"
    box.parent.mkdir(parents=True)
    box.write_bytes(PLAIN)
    (box.parent / "msg_1").mkdir()
    (box.parent / "msg_1" / "report.pdf").write_bytes(b"%PDF")
    (box.parent / "msg_1" / ".hidden").write_text("x")
    shown = viewer.view(box)
    assert shown["kind"] == "mail" and len(shown["messages"]) == 2 and not shown["more_messages"]
    first, second = shown["messages"]
    assert (first["from"], first["subject"]) == ("Müller <m@example.com>", "Salam سلام")
    assert first["text"].strip() == "Hello,\nthe plan is ready." and "html" not in first
    assert second["text"] == "Seen here" and "alert" not in second["text"]
    assert "<script>" in second["html"]  # shown only in a frame where nothing runs
    assert second["attachments"] == [{"name": "report.pdf", "type": "application/pdf", "size": 9}]
    assert shown["attachment_folder"] == "msg_1"
    assert shown["attachment_files"] == [{"name": "report.pdf", "size": 4, "kind": "pdf"}]
    assert viewer.mail_title(box) == {"subject": "Salam سلام", "from": "Müller <m@example.com>", "date": "Mon, 01 Jan 2024 10:00:00 +0000"}

    eml = tmp_path / "one.eml"
    eml.write_bytes(PLAIN.split(b"\n", 1)[1].split(b"\n\nFrom sender")[0])
    assert [m["subject"] for m in viewer.view(eml)["messages"]] == ["Salam سلام"]
    assert viewer.mail_title(eml)["subject"] == "Salam سلام"


def test_broken_mail_is_still_shown(tmp_path):
    f = tmp_path / "bad.eml"
    f.write_bytes(b"Subject: =?unknown-8?q?x?=\nContent-Type: text/plain; charset=nonsense\n\n\xff\xfe text")
    message = viewer.view(f)["messages"][0]
    assert "text" in message["text"]


def test_office_documents(tmp_path):
    docx = office(tmp_path / "a.docx", {"word/document.xml": f"""<w:document {W}><w:body>
        <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Plan</w:t></w:r></w:p>
        <w:p><w:r><w:t xml:space="preserve">First </w:t></w:r><w:r><w:t>step</w:t></w:r></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>"""})
    assert viewer.view(docx)["blocks"] == [
        {"type": "heading", "level": 2, "text": "Plan"}, {"type": "paragraph", "text": "First step"},
        {"type": "table", "rows": [["a", "b"]]}]

    xlsx = office(tmp_path / "b.xlsx", {
        "xl/workbook.xml": f'<workbook {S} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                           '<sheets><sheet name="Money" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                      '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/sharedStrings.xml": f"<sst {S}><si><t>Name</t></si><si><r><t>Sum</t></r></si></sst>",
        "xl/worksheets/sheet1.xml": f'<worksheet {S}><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c></row>'
                                    '<row><c r="A2" t="inlineStr"><is><t>x</t></is></c><c r="B2" t="b"><v>1</v></c><c r="C2"><v>4.5</v></c></row>'
                                    "</sheetData></worksheet>"})
    assert viewer.view(xlsx)["blocks"] == [{"type": "table", "name": "Money", "rows": [["Name", "", "Sum"], ["x", "TRUE", "4.5"]]}]

    pptx = office(tmp_path / "c.pptx", {
        f"ppt/slides/slide{n}.xml": f'<p:sld xmlns:p="p" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                                    f"<a:p><a:r><a:t>Slide {n}</a:t></a:r></a:p></p:sld>" for n in (2, 10, 1)})
    assert [b["lines"] for b in viewer.view(pptx)["blocks"]] == [["Slide 1"], ["Slide 2"], ["Slide 10"]]

    odt = office(tmp_path / "d.odt", {"content.xml": f"""<office:document-content {ODF}><office:body><office:text>
        <text:h text:outline-level="1">Title</text:h><text:p>a<text:s text:c="2"/>b<text:span>c</text:span></text:p>
        </office:text></office:body></office:document-content>"""})
    assert viewer.view(odt)["blocks"] == [{"type": "heading", "level": 1, "text": "Title"}, {"type": "paragraph", "text": "a  bc"}]

    ods = office(tmp_path / "e.ods", {"content.xml": f"""<office:document-content {ODF}><office:body><office:spreadsheet>
        <table:table table:name="T"><table:table-row><table:table-cell><text:p>1</text:p></table:table-cell>
        <table:table-cell table:number-columns-repeated="2"><text:p>x</text:p></table:table-cell>
        <table:table-cell table:number-columns-repeated="16000"/></table:table-row>
        <table:table-row table:number-rows-repeated="1048000"><table:table-cell table:number-columns-repeated="16000"/></table:table-row>
        </table:table></office:spreadsheet></office:body></office:document-content>"""})
    assert viewer.view(ods)["blocks"] == [{"type": "table", "name": "T", "rows": [["1", "x", "x"]]}]

    odp = office(tmp_path / "f.odp", {"content.xml": f"""<office:document-content {ODF}><office:body><office:presentation>
        <draw:page><draw:frame><draw:text-box><text:p>One</text:p></draw:text-box></draw:frame></draw:page>
        <draw:page><draw:frame><draw:text-box><text:p>Two</text:p></draw:text-box></draw:frame></draw:page>
        </office:presentation></office:body></office:document-content>"""})
    assert [b["lines"] for b in viewer.view(odp)["blocks"]] == [["One"], ["Two"]]


def test_documents_that_cant_be_shown(tmp_path, monkeypatch):
    (tmp_path / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    assert viewer.view(tmp_path / "old.doc")["unsupported"] is True
    (tmp_path / "broken.docx").write_bytes(b"not a zip")
    assert "damaged" in viewer.view(tmp_path / "broken.docx")["reason"]
    big = office(tmp_path / "big.docx", {"word/document.xml": f"<w:document {W}><w:body>{'<w:p/>' * 1000}</w:body></w:document>"})
    monkeypatch.setattr(viewer, "MEMBER_BYTES", 1000)
    assert "too large" in viewer.view(big)["reason"]
    # An XML bomb is refused by the parser
    bomb = '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">' + "".join(
        f'<!ENTITY {c} "{("&" + p + ";") * 10}">' for p, c in zip("abcdefgh", "bcdefghi")) + "]>"
    office(tmp_path / "bomb.odt", {"content.xml": bomb + "<x>&i;</x>"})
    monkeypatch.setattr(viewer, "MEMBER_BYTES", 32 * 1024 * 1024)
    assert viewer.view(tmp_path / "bomb.odt").get("unsupported") is True


def test_archives_are_listed_not_unpacked(tmp_path):
    z = office(tmp_path / "a.zip", {"dir/": "", "dir/x.txt": "x" * 50})
    assert viewer.view(z)["entries"] == [{"name": "dir/", "size": 0, "folder": True}, {"name": "dir/x.txt", "size": 50, "folder": False}]
    assert not (tmp_path / "dir").exists()


def test_html_to_text():
    assert viewer.html_to_text("<style>x{}</style><p>a&amp;b</p><div>c</div><script>no</script>") == "a&b\n\nc"


# ------------------------------------------------------------------------------------------------ routes
@pytest.fixture
def lake(load_app):  # noqa: F811
    app = load_app()
    app.root = Path(app.ducklake_engine.warehouse_dir)
    return app


def test_viewer_page_is_locked_down(lake):
    r = lake.app.test_client().get("/viewer")
    assert r.status_code == 200
    csp = r.headers["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    assert f'<script nonce="{nonce}">' in r.get_data(as_text=True)
    assert "frame-ancestors 'none'" in csp and "unsafe-inline'" not in csp.split("style-src")[0]
    assert lake.app.test_client().get("/viewer").headers["Content-Security-Policy"] != csp  # a new nonce each time


def test_view_route(lake):
    (lake.root / "default/personal").mkdir(parents=True)
    (lake.root / "default/personal/a.md").write_text("# Hi")
    (lake.root / ".uploads").mkdir()
    (lake.root / ".uploads/x").write_text("unfinished")
    c = lake.app.test_client()
    r = c.get("/warehouse/view?path=default/personal/a.md&store=default")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    assert {k: r.get_json()[k] for k in ("kind", "text", "path", "store", "name", "next")} == {
        "kind": "markdown", "text": "# Hi", "path": "default/personal/a.md", "store": "default", "name": "a.md", "next": None}
    for bad in (".uploads/x", "../test_server.yaml", "default/personal", "a.md", "", "default/personal/a.md&store=nope"):
        assert c.get(f"/warehouse/view?path={bad}").status_code in (404, 400), bad
    assert c.get("/warehouse/view?path=default/personal/a.md&offset=x").status_code == 400


def test_without_postgresql_the_viewer_says_so(lake):
    c = lake.app.test_client()
    for url in ("/warehouse/projects", "/warehouse/browse?project=personal"):
        r = c.get(url)
        assert r.status_code == 503 and "PostgreSQL" in r.get_json()["error"], url
    assert c.get("/warehouse/browse?kind=films").status_code == 400


def test_keys_and_the_viewer(lake):
    (lake.root / "default/personal").mkdir(parents=True)
    (lake.root / "default/personal/a.txt").write_text("x")
    lake.CONFIG["auth"]["require_api_key"] = True
    c = lake.app.test_client()
    url = "/warehouse/view?path=default/personal/a.txt"
    assert c.get(url).status_code == 401
    assert c.get("/viewer").status_code == 200  # the page alone shows nothing
    keys = {name: {"Authorization": "Bearer " + lake.auth_store().create_api_key(name, **options)}
            for name, options in {"phone": {"warehouse_only": True}, "reader": {"read_only": True}}.items()}
    for headers in keys.values():
        assert c.get(url, headers=headers).status_code == 200
    assert c.post("/warehouse/projects", json={"name": "x"}, headers=keys["reader"]).status_code == 403


def test_pdf_is_shown_by_the_file_server(lake):
    import importlib
    import sys

    (lake.root / "a.pdf").write_bytes(b"%PDF-1.4")
    (lake.root / "a.html").write_text("<script>")
    sys.modules.pop("warehouse_server", None)
    files = importlib.import_module("warehouse_server").app.test_client()
    try:
        assert files.get("/warehouse/files/a.pdf").headers["Content-Disposition"].startswith("inline")
        assert files.get("/warehouse/files/a.pdf?download=1").headers["Content-Disposition"].startswith("attachment")
        assert files.get("/warehouse/files/a.html").headers["Content-Disposition"].startswith("attachment")
    finally:
        sys.modules.pop("warehouse_server", None)


# ------------------------------------------------------------------------------------------------ with PostgreSQL
@pytest.fixture
def catalogue(load_app, monkeypatch):  # noqa: F811
    """A server with its own new database, and some files in its Warehouse."""
    psycopg = pytest.importorskip("psycopg")
    info = os.environ.get("TEST_POSTGRES")
    if not info:
        pytest.skip("TEST_POSTGRES is not set")
    monkeypatch.setattr(DuckLake, "psycopg", psycopg)
    pg = dict(part.split("=", 1) for part in info.split())
    name = f"viewer_{time.time_ns()}"
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    # Settings from the environment, as from a .env file, would win over the test's
    for option, value in {"HOST": pg["host"], "PORT": pg["port"], "USER": pg["user"], "PASSWORD": pg.get("password", ""),
                          "DBNAME": name, "SSLMODE": "prefer", "NETWORK_MODE": "trusted_network"}.items():
        monkeypatch.setenv(f"PG_{option}", value)
    for option in ("SSLCERT", "SSLKEY", "SSLROOTCERT"):
        monkeypatch.delenv(f"PG_{option}", raising=False)
    app = load_app(postgres={**pg, "dbname": name, "port": int(pg["port"])}, storage={"project_folders": {"maildata": ["MailBoxData"]}})
    root = Path(app.ducklake_engine.warehouse_dir)
    files = {
        "default/personal/top.txt": b"top", "default/personal/notes/a.md": b"# a", "default/personal/photos/p1.jpg": b"jpg",
        "default/personal/photos/p2.jpg": b"jpg", "MailBoxData/acct/2024/01/02/msg_1.mbox": PLAIN,
        "MailBoxData/acct/2024/01/02/msg_1/report.pdf": b"%PDF", "default/films/x.mkv": b"mkv", "sample.csv": b"a,b",
    }
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    app.ducklake_engine._catalog_changes([root / rel for rel in files])
    app.root = root
    yield app
    DuckLake.close_pg_pool()
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


def test_projects(catalogue):
    c = catalogue.app.test_client()
    projects = c.get("/warehouse/projects").get_json()["projects"]
    found = {p["project_id"]: (p["name"], p["file_count"], p["folder"]) for p in projects}
    assert projects[0]["project_id"] == "personal" and projects[-1]["project_id"] == "default"
    assert found["personal"] == ("Personal", 4, "default/personal")
    assert found["maildata"][1:] == (2, "MailBoxData") and found["films"][1:] == (1, "default/films")
    assert found["default"] == ("Other files", 1, None)

    r = c.post("/warehouse/projects", json={"name": "Holiday 2026"})
    assert r.status_code == 201 and r.get_json()["project"] == {
        "project_id": "holiday_2026", "name": "Holiday 2026", "description": "", "file_count": 0, "size_bytes": 0,
        "folder": "default/holiday_2026"}
    assert (catalogue.root / "default/holiday_2026").is_dir()
    again = c.post("/warehouse/projects", json={"name": "holiday-2026"}).get_json()
    assert again["created"] is False and again["project"]["name"] == "Holiday 2026"  # not renamed
    assert c.post("/warehouse/projects", json={"name": "Personal"}).get_json()["created"] is False
    for bad in ("Default", "", " ", "x" * 65, "a\nb", 5):
        assert c.post("/warehouse/projects", json={"name": bad}).status_code == 400, bad


def test_browse(catalogue):
    c = catalogue.app.test_client()

    def browse(**args):
        r = c.get("/warehouse/browse", query_string=args)
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    top = browse(project="personal")
    assert top["path"] == "default/personal"  # opened by itself
    assert [(f["name"], f["file_count"]) for f in top["folders"]] == [("notes", 1), ("photos", 2)]
    assert [(f["name"], f["kind"], f["store"]) for f in top["files"]] == [("top.txt", "text", "default")]
    assert "file_path" not in top["files"][0]
    photos = browse(project="personal", path="default/personal/photos")
    assert [f["path"] for f in photos["files"]] == ["default/personal/photos/p1.jpg", "default/personal/photos/p2.jpg"]
    assert browse(project="personal", path="default")["folders"][0]["name"] == "personal"  # not opened when asked for

    mail = browse(project="maildata")
    assert mail["path"] == "MailBoxData/acct" and [f["name"] for f in mail["folders"]] == ["2024"]
    found = browse(project="maildata", kind="mail")
    assert [f["name"] for f in found["files"]] == ["msg_1.mbox"] and found["folders"] == []
    assert found["files"][0]["title"]["subject"] == "Salam سلام"
    assert [f["name"] for f in browse(project="maildata", kind="pdf")["files"]] == ["report.pdf"]
    assert [f["name"] for f in browse(project="personal", q="P2")["files"]] == ["p2.jpg"]
    assert browse(project="personal", q="P2", path="default/personal/notes")["files"] == []
    assert browse(project="personal", q="%")["files"] == []  # not a pattern
    assert browse(project="default")["files"][0]["name"] == "sample.csv"

    engine = catalogue.ducklake_engine
    first = engine.browse_warehouse("personal", "default/personal/photos", limit=1)
    second = engine.browse_warehouse("personal", "default/personal/photos", limit=1, offset=1)
    assert (first["total_files"], first["files"][0]["name"], second["files"][0]["name"]) == (2, "p1.jpg", "p2.jpg")
