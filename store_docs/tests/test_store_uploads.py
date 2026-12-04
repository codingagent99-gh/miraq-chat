"""
Tests for the Word documents a store uploads on the Store Info tab
(store_docs/uploads.py and the docs / docs-upload / docs-delete routes).

The repo's conftest.py loads a live store for every test, so run with:

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest store_docs/tests
"""

import base64
import io
import json
import os
import zipfile

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest
from flask import Flask, g

import site_key
from store_docs import uploads

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="{_W_NS}">
  <w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/></w:style>
  <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>
</w:styles>"""


def _para(text, style=None):
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{ppr}<w:r><w:t xml:space=\"preserve\">{text}</w:t></w:r></w:p>"


def make_docx(paras, *, title=None, doctype=False, styles=True, extra=None) -> bytes:
    body = (_para(title, "Title") if title else "") + "".join(
        _para(t, "Heading1") if h else _para(t) for h, t in paras)
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    if doctype:
        head += '<!DOCTYPE lol [<!ENTITY a "aaaa">]>\n'
    xml = f'{head}<w:document xmlns:w="{_W_NS}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", xml)
        if styles:
            zf.writestr("word/styles.xml", _STYLES)
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


WARRANTY = make_docx([
    (False, "All our tiles come with a manufacturer warranty."),
    (True, "Warranty period"),
    (False, "Porcelain tiles are covered for 10 years from the date of delivery."),
    (True, "What is not covered"),
    (False, "Damage from incorrect installation or harsh cleaning chemicals."),
], title="Tile Warranty")


# ── a store database (SQLite stands in for the store's Postgres DB) ──────────

class _Registry:
    def __init__(self, engine):
        self.engine = engine

    def get_engine(self, db_name):
        return self.engine


class _Tenant:
    def __init__(self):
        self.db_name = "store_test"
        self.license_id = "L1"
        self.ecommerce_backend = "woocommerce"
        self.wp_base_url = "https://shop.test"
        self.features = {}


@pytest.fixture()
def store_db(monkeypatch):
    from sqlalchemy import create_engine
    import store_registry
    engine = create_engine("sqlite://")
    monkeypatch.setattr(store_registry, "get_engine_registry", lambda: _Registry(engine))
    uploads._ensured.discard("store_test")
    yield _Tenant()
    uploads._ensured.discard("store_test")


# ── checking and parsing ─────────────────────────────────────────────────────

def test_parse_title_and_sections():
    title, sections = uploads.parse_docx(WARRANTY, "warranty.docx")
    assert title == "Tile Warranty"
    # text before the first heading is the intro, named after the document
    assert [s["title"] for s in sections] == ["Tile Warranty", "Warranty period", "What is not covered"]
    assert sections[1]["paragraphs"] == ["Porcelain tiles are covered for 10 years from the date of delivery."]


def test_title_falls_back_to_file_name():
    data = make_docx([(False, "Wipe with a damp cloth.")])
    title, _ = uploads.parse_docx(data, "tile_care-guide.docx")
    assert title == "Tile care guide"


@pytest.mark.parametrize("data,needle", [
    (b"", "empty"),
    (b"\xd0\xcf\x11\xe0" + b"\0" * 100, "password-protected"),
    (b"%PDF-1.7 not a docx", "isn't a Word document"),
    (make_docx([(False, "x")], extra={}).replace(b"word/document.xml", b"word/documenX.xml"), "isn't a Word"),
    (make_docx([(False, "hi")], doctype=True), "can't be read"),
    (make_docx([]), "No text"),
])
def test_bad_files_are_refused_with_a_reason(data, needle):
    with pytest.raises(uploads.UploadError) as e:
        uploads.check_docx(data)
        uploads.parse_docx(data, "x.docx")
    assert needle in str(e.value)


def test_unpacked_size_is_capped(monkeypatch):
    monkeypatch.setattr(uploads, "_MAX_UNPACKED_BYTES", 1000)
    big = make_docx([(False, "word " * 2000)])
    with pytest.raises(uploads.UploadError, match="too large"):
        uploads.check_docx(big)


@pytest.mark.parametrize("name", ["notes.pdf", "../../etc/passwd", ".docx", "warranty.doc"])
def test_only_docx_names(name):
    with pytest.raises(uploads.UploadError):
        uploads.clean_filename(name)


def test_path_parts_are_dropped_from_names():
    assert uploads.clean_filename("C:\\Users\\me\\Warranty.docx") == "Warranty.docx"


# ── saving, limits, deleting ─────────────────────────────────────────────────

def test_roundtrip(store_db):
    saved = uploads.add_upload(store_db, "warranty.docx", WARRANTY)
    assert saved["title"] == "Tile Warranty" and saved["sections"] == 3 and not saved["replaced"]
    listed = uploads.list_uploads(store_db)
    assert [d["filename"] for d in listed] == ["warranty.docx"]
    assert listed[0]["size_bytes"] == len(WARRANTY)
    assert uploads.usage(store_db)["files"] == 1

    docs = uploads.load_upload_documents(store_db)
    assert docs[0]["url"] == "" and docs[0]["title"] == "Tile Warranty"
    assert docs[0]["kind"].startswith("upload-")

    assert uploads.delete_upload(store_db, saved["id"]) is True
    assert uploads.delete_upload(store_db, saved["id"]) is False
    assert uploads.list_uploads(store_db) == []


def test_admin_title_wins(store_db):
    saved = uploads.add_upload(store_db, "warranty.docx", WARRANTY, title="  Warranty   terms ")
    assert saved["title"] == "Warranty terms"


def test_same_name_replaces(store_db):
    first = uploads.add_upload(store_db, "Warranty.docx", WARRANTY)
    newer = make_docx([(True, "Warranty period"), (False, "Now 12 years.")], title="Tile Warranty")
    second = uploads.add_upload(store_db, "warranty.DOCX", newer)
    assert second["replaced"] is True
    listed = uploads.list_uploads(store_db)
    assert [d["id"] for d in listed] == [second["id"]] and first["id"] != second["id"]


def test_same_content_under_another_name_is_refused(store_db):
    uploads.add_upload(store_db, "warranty.docx", WARRANTY)
    with pytest.raises(uploads.UploadError, match="already uploaded as warranty.docx"):
        uploads.add_upload(store_db, "copy.docx", WARRANTY)


def test_file_count_limit(store_db, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_FILES", 2)
    for i in range(2):
        uploads.add_upload(store_db, f"d{i}.docx", make_docx([(False, f"text {i}")]))
    with pytest.raises(uploads.UploadError, match="up to 2 documents"):
        uploads.add_upload(store_db, "d2.docx", make_docx([(False, "text 2")]))
    # replacing one still works at the limit
    uploads.add_upload(store_db, "d1.docx", make_docx([(False, "text 1 v2")]))


def test_total_size_limit(store_db, monkeypatch):
    a = make_docx([(False, "first document")])
    b = make_docx([(False, "second document")])
    monkeypatch.setattr(uploads, "MAX_TOTAL_BYTES", len(a) + len(b) - 1)
    uploads.add_upload(store_db, "a.docx", a)
    with pytest.raises(uploads.UploadError, match="Not enough space"):
        uploads.add_upload(store_db, "b.docx", b)
    monkeypatch.setattr(uploads, "MAX_TOTAL_BYTES", 10)
    with pytest.raises(uploads.UploadError, match="up to"):
        uploads.add_upload(store_db, "c.docx", a)


def test_refused_file_changes_nothing(store_db):
    uploads.add_upload(store_db, "warranty.docx", WARRANTY)
    with pytest.raises(uploads.UploadError):
        uploads.add_upload(store_db, "warranty.docx", b"not a docx")
    assert [d["title"] for d in uploads.list_uploads(store_db)] == ["Tile Warranty"]


# ── into document routing ────────────────────────────────────────────────────

def test_uploads_become_passages_without_links(store_db):
    from doc_routing.units import store_units
    uploads.add_upload(store_db, "warranty.docx", WARRANTY)
    units = store_units(uploads.load_upload_documents(store_db))
    by_title = {u.title: u for u in units}
    u = by_title["Warranty period"]
    assert u.source == "store" and u.doc_title == "Tile Warranty"
    assert u.link is None and u.page_url is None
    assert u.paragraphs == ["Porcelain tiles are covered for 10 years from the date of delivery."]


def test_signature_changes_on_upload_and_delete(store_db):
    s0 = uploads.upload_signature(store_db)
    saved = uploads.add_upload(store_db, "warranty.docx", WARRANTY)
    s1 = uploads.upload_signature(store_db)
    uploads.delete_upload(store_db, saved["id"])
    assert s0 == () and s1 and uploads.upload_signature(store_db) == ()


def test_routing_context_reads_uploads(store_db, monkeypatch):
    """get_context() hands Store Info pages AND uploads to the index build."""
    import doc_routing.context as ctx_mod
    from store_docs import storage
    storage._ensured.discard("store_test")
    seen = {}

    def fake_build(key, rows, doc_key, store_loader, catalog_key):
        seen["rows"], seen["doc_key"] = rows, doc_key

    class _Thread:
        def __init__(self, target, args, **kw):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(ctx_mod, "_build", fake_build)
    monkeypatch.setattr(ctx_mod.threading, "Thread", _Thread)
    ctx_mod._contexts.clear()
    uploads.add_upload(store_db, "warranty.docx", WARRANTY)

    class _Loader:
        _last_loaded = 1

    ctx_mod.get_context(store_db, _Loader())
    assert [r["title"] for r in seen["rows"]] == ["Tile Warranty"]
    assert any(part[0] == "upload" for part in seen["doc_key"][0])
    ctx_mod._contexts.clear()
    storage._ensured.discard("store_test")


# ── the plugin's signed routes ───────────────────────────────────────────────

@pytest.fixture()
def client(store_db):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    from routes.webhook_routes import webhook_bp

    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    store_db.features = {"site_key": {"public_key": base64.b64encode(pub).decode()}}

    app = Flask(__name__)
    app.register_blueprint(webhook_bp)

    @app.before_request
    def _tenant():
        g.tenant = store_db

    c = app.test_client()

    def call(method, path, purpose, body=b"", *, sign_with=key):
        headers = {"X-MiraQ-License-Id": "L1", "Content-Type": "application/json"}
        headers.update(site_key.sign_request(sign_with, purpose, body))
        return c.open(f"/webhooks/woocommerce/L1/{path}", method=method, data=body, headers=headers)

    call.key = key
    return call


def _upload_body(name, data, title=""):
    return json.dumps({"filename": name, "title": title,
                       "content_b64": base64.b64encode(data).decode()}).encode()


def test_routes_upload_list_delete(client):
    r = client("POST", "docs-upload", "docs-upload", _upload_body("warranty.docx", WARRANTY))
    assert r.status_code == 200, r.get_json()
    doc = r.get_json()["document"]
    assert doc["title"] == "Tile Warranty" and r.get_json()["usage"]["files"] == 1

    r = client("GET", "docs", "docs-list")
    assert r.status_code == 200
    body = r.get_json()
    assert [d["filename"] for d in body["documents"]] == ["warranty.docx"]
    assert body["usage"]["max_files"] == uploads.MAX_FILES

    r = client("POST", "docs-delete", "docs-delete", json.dumps({"id": doc["id"]}).encode())
    assert r.status_code == 200 and r.get_json()["status"] == "ok"
    assert client("GET", "docs", "docs-list").get_json()["documents"] == []


def test_route_refusal_message_reaches_the_plugin(client):
    r = client("POST", "docs-upload", "docs-upload", _upload_body("notes.pdf", WARRANTY))
    assert r.status_code == 400 and "Only Word documents" in r.get_json()["error"]


def test_routes_need_the_right_signature(client):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    body = _upload_body("warranty.docx", WARRANTY)
    assert client("POST", "docs-upload", "docs-list", body).status_code == 401       # wrong purpose
    assert client("POST", "docs-upload", "docs-upload", body,
                  sign_with=Ed25519PrivateKey.generate()).status_code == 401         # someone else's key
    assert client("GET", "docs", "docs-upload").status_code == 401
    assert client("GET", "docs", "docs-list").get_json()["documents"] == []    # nothing was saved


def test_route_refuses_oversized_body_unread(client, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_TOTAL_BYTES", 100)
    body = _upload_body("warranty.docx", WARRANTY, title="x" * 70_000)   # > limit * 4/3 + 64 KB
    r = client("POST", "docs-upload", "docs-upload", body)
    assert r.status_code == 413


def test_upload_and_delete_rebuild_the_index_at_once(client, monkeypatch):
    import doc_routing.context as ctx_mod
    calls = []
    monkeypatch.setattr(ctx_mod, "refresh", lambda tenant, loader: calls.append(tenant.db_name))
    r = client("POST", "docs-upload", "docs-upload", _upload_body("warranty.docx", WARRANTY))
    doc_id = r.get_json()["document"]["id"]
    assert calls == ["store_test"]
    client("POST", "docs-upload", "docs-upload", _upload_body("notes.pdf", WARRANTY))   # refused
    assert calls == ["store_test"]                                                     # no rebuild
    client("POST", "docs-delete", "docs-delete", json.dumps({"id": doc_id}).encode())
    client("POST", "docs-delete", "docs-delete", json.dumps({"id": doc_id}).encode())   # already gone
    assert calls == ["store_test", "store_test"]
