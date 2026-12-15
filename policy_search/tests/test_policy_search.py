"""
Tests for reading documents into passages and picking the quote
(policy_search/: source.py, document.py, match.py, and import_policy.py).
Finding WHICH passage answers a question is doc_routing's job (embeddings);
see doc_routing/tests.

Self-contained: they run against fixtures/sample_policy.html — placeholder
text with the same structure as the real policy (15 numbered sections,
subsections, one unnumbered subheading, header/footer clutter). The repo's
conftest.py loads a live store for every test, so run these with:

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest policy_search/tests
"""

import json
import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest
from flask import Flask

from policy_search import document, match
from policy_search import source as import_policy  # the parsing lives in the package now

HERE = os.path.dirname(__file__)
SAMPLE_HTML = os.path.join(HERE, "fixtures", "sample_policy.html")
SAMPLE_URL = "https://example.com/privacy/"


@pytest.fixture(scope="module")
def policy_json(tmp_path_factory):
    with open(SAMPLE_HTML, encoding="utf-8") as f:
        blocks, full = import_policy.blocks_from_html(f.read())
    policy = import_policy.build_policy(blocks, full, SAMPLE_URL)
    assert import_policy.check(policy) == []
    path = tmp_path_factory.mktemp("policy") / "privacy_policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path, policy


@pytest.fixture()
def doc(policy_json, monkeypatch):
    monkeypatch.setenv("POLICY_DOC_PATH", str(policy_json[0]))
    monkeypatch.delenv("POLICY_SOURCE_FILE", raising=False)
    document.reset_cache()
    d = document.get_policy()
    assert d is not None
    yield d
    document.reset_cache()


# ── importer ─────────────────────────────────────────────────────────────────

def test_import_structure(policy_json):
    _, p = policy_json
    ids = [s["id"] for s in p["sections"]]
    assert ids[:4] == ["1", "1-two-categories-of-data-and-our-different-roles", "2",
                       "2-information-you-provide"] and ids[-1] == "18"
    ai = next(s for s in p["sections"] if s["id"] == "3-ai-providers-and-model-training")
    assert ai["parent"] == "3" and ai["number"] is None
    assert p["last_updated"] == "26 October 2026"
    assert p["contact_email"] == "privacy@example.com"
    assert p["sections"][0]["anchor"] == "introduction"
    text = json.dumps(p)
    for junk in ("Quick links", "All rights reserved", "Get in touch", "Call us today", "Home"):
        assert junk not in text
    assert not any(s["title"] == "Services" for s in p["sections"])  # the "1. Services" menu item
    retention = next(s for s in p["sections"] if s["id"] == "7")
    assert "- Chat history – 30 days" in retention["paragraphs"][1]


def test_import_refuses_empty_page():
    blocks, full = import_policy.blocks_from_html("<main></main>")
    assert import_policy.check(import_policy.build_policy(blocks, full, SAMPLE_URL))


def test_unnumbered_document_uses_its_headings():
    text = "Shipping guide\n\nWe ship daily.\n\n# Charges\nFree over 500.\n\n# Areas\nAll of India."
    blocks, full = import_policy.blocks_from_text(text)
    p = import_policy.build_policy(blocks, full, "", default_title="Shipping guide")
    assert import_policy.check(p) == []
    titles = [s["title"] for s in p["sections"]]
    assert titles[-2:] == ["Charges", "Areas"]
    assert len({s["id"] for s in p["sections"]}) == len(p["sections"])   # ids unique


def test_import_text_format():
    text = "MiraQ Privacy\n\n1. Introduction\nWe run it.\n\n2. Data\n- one\n- two\n\n# Extra notes\nMore."
    blocks, full = import_policy.blocks_from_text(text)
    p = import_policy.build_policy(blocks, full, SAMPLE_URL)
    assert [s["id"] for s in p["sections"]] == ["1", "2"]
    assert p["sections"][1]["paragraphs"] == ["- one\n- two"]


def test_loader_fails_safe(tmp_path, monkeypatch):
    monkeypatch.delenv("POLICY_SOURCE_FILE", raising=False)
    bad = tmp_path / "bad.json"
    bad.write_text('{"url": "http://insecure", "sections": []}')
    monkeypatch.setenv("POLICY_DOC_PATH", str(bad))
    document.reset_cache()
    assert document.get_policy() is None
    monkeypatch.setenv("POLICY_DOC_PATH", str(tmp_path / "missing.json"))
    document.reset_cache()
    assert document.get_policy() is None
    document.reset_cache()


# ── quoting ──────────────────────────────────────────────────────────────────

def test_long_paragraph_is_searched_and_cut_at_sentences():
    text = ("This sentence is about data. " * 60).strip()
    pieces = match.split_pieces([text])
    assert len(pieces) > 1 and {p.kind for p in pieces} == {"part"}
    assert " ".join(p.text for p in pieces) == text                 # nothing dropped or reworded
    assert all(p.text.endswith(".") for p in pieces)
    chunks = match.quote_chunks(pieces, 0, len(pieces) - 1, budget=500, max_len=500)
    assert len(chunks) > 1 and all(len(c) <= 500 and c.endswith(".") for c in chunks)
    middle = match.quote_chunks(pieces, 1, 1)[0]
    assert middle.startswith("… ") and middle.endswith(" …")         # part of a paragraph is marked


# ── Word (.docx) source and build-if-missing ─────────────────────────────────

import zipfile  # noqa: E402

_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
# Heading 1 has a French style id and its numbering on the style (the common
# Word setup); Heading 2 is numbered per paragraph.
_STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles {_NS}>
 <w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
 <w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/></w:style>
 <w:style w:type="paragraph" w:styleId="Titre1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>
   <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr><w:outlineLvl w:val="0"/></w:pPr></w:style>
 <w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/></w:style>
 <w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/></w:style>
</w:styles>"""


def _xml_escape(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _p(text, style=None, num=None):
    ppr = ""
    if style or num is not None:
        st = f'<w:pStyle w:val="{style}"/>' if style else ""
        nm = f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num}"/></w:numPr>' if num is not None else ""
        ppr = f"<w:pPr>{st}{nm}</w:pPr>"
    return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>'


def _write_docx(path, body_xml):
    doc = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {_NS}><w:body>{body_xml}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", _STYLES)


def _docx_from_policy(policy, path, typed_numbers=False):
    """The sample policy written the way Word stores it."""
    parts = [_p(policy["title"], "Title"), _p("Last updated: 26 October 2026")]
    for s in policy["sections"]:
        if s["number"] and "." not in s["number"]:
            text = s["heading"] if typed_numbers else s["title"]
            parts.append(_p(text, "Titre1", 0 if typed_numbers else None))
        elif s["number"]:
            parts.append(_p(s["heading"] if typed_numbers else s["title"], "Heading2",
                            None if typed_numbers else 9))
        else:
            parts.append(_p(s["title"], "Heading2"))          # unnumbered subheading
        for para in s["paragraphs"]:
            if para.startswith("- "):
                for line in para.split("\n"):
                    parts.append(_p(line[2:], "ListParagraph", 3))
            else:
                parts.append(_p(para))
    _write_docx(path, "".join(parts))


@pytest.mark.parametrize("typed", [False, True], ids=["word-auto-numbering", "typed-numbers"])
def test_docx_reads_like_the_page(policy_json, tmp_path, typed):
    _, from_html = policy_json
    path = tmp_path / "policy.docx"
    _docx_from_policy(from_html, path, typed_numbers=typed)
    from_docx = import_policy.load_source(str(path), SAMPLE_URL)
    assert import_policy.check(from_docx) == []
    strip = lambda p: [(s["id"], s["heading"], s["parent"], s["paragraphs"]) for s in p["sections"]]
    assert strip(from_docx) == strip(from_html)
    assert from_docx["last_updated"] == "26 October 2026"
    assert from_docx["contact_email"] == "privacy@example.com"
    assert from_docx["title"] == "MiraQ Shopper Agent Privacy Policy"


def test_docx_table_becomes_list(tmp_path):
    table = ('<w:tbl><w:tr><w:tc>' + _p("Chat history") + '</w:tc><w:tc>' + _p("1 month")
             + '</w:tc></w:tr><w:tr><w:tc>' + _p("Logs") + '</w:tc><w:tc>' + _p("30 days")
             + '</w:tc></w:tr></w:tbl>')
    path = tmp_path / "t.docx"
    _write_docx(path, _p("Retention", "Titre1") + _p("How long:") + table)
    p = import_policy.load_source(str(path), SAMPLE_URL)
    assert p["sections"][0]["heading"] == "1. Retention"
    assert p["sections"][0]["paragraphs"] == ["How long:", "- Chat history – 1 month\n- Logs – 30 days"]


def test_unsupported_and_broken_sources(tmp_path):
    pdf = tmp_path / "p.pdf"
    pdf.write_bytes(b"%PDF")
    with pytest.raises(ValueError):
        import_policy.load_source(str(pdf), SAMPLE_URL)
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"not a zip")
    with pytest.raises(zipfile.BadZipFile):
        import_policy.load_source(str(bad), SAMPLE_URL)


@pytest.fixture()
def build_env(policy_json, tmp_path, monkeypatch):
    """A Word source file and a JSON path that doesn't exist yet."""
    src = tmp_path / "miraq_privacy_policy.docx"
    _docx_from_policy(policy_json[1], src)
    out = tmp_path / "app" / "privacy_policy.json"
    out.parent.mkdir()
    monkeypatch.setenv("POLICY_SOURCE_FILE", str(src))
    monkeypatch.setenv("POLICY_DOC_PATH", str(out))
    monkeypatch.setenv("POLICY_PUBLIC_URL", SAMPLE_URL)
    document.reset_cache()
    yield src, out
    document.reset_cache()


def test_builds_json_when_missing(build_env):
    src, out = build_env
    d = document.get_policy()
    assert d is not None and out.exists()
    assert d.section("7").paragraphs[0].startswith("Chat history is kept")
    assert json.loads(out.read_text())["url"] == SAMPLE_URL
    assert not [f for f in os.listdir(out.parent) if f.endswith(".tmp")]


def test_existing_json_is_never_rebuilt(build_env):
    src, out = build_env
    document.get_policy()
    first = out.read_text()
    # edit the Word file: a new section 16
    policy = json.loads(first)
    policy["sections"].append({"id": "19", "number": "19", "title": "New", "heading": "19. New",
                               "anchor": None, "parent": None, "paragraphs": ["Brand new text."]})
    _docx_from_policy(policy, src)
    document.reset_cache()                         # = restart
    d = document.get_policy()
    assert out.read_text() == first and d.section("19") is None
    out.unlink()                                   # delete + restart = rebuild
    document.reset_cache()
    assert document.get_policy().section("19").paragraphs == ["Brand new text."]


def test_invalid_json_is_not_rebuilt(build_env):
    src, out = build_env
    out.write_text("{broken")
    assert document.get_policy() is None
    assert out.read_text() == "{broken"


def test_missing_or_unset_source_switches_off(build_env, monkeypatch):
    src, out = build_env
    src.unlink()
    assert document.get_policy() is None and not out.exists()
    monkeypatch.delenv("POLICY_SOURCE_FILE")
    document.reset_cache()
    assert document.get_policy() is None


def test_unnumbered_source_is_read_by_its_headings(build_env):
    src, out = build_env
    _write_docx(src, _p("Meeting notes", "Heading2") + _p("Nothing numbered here."))
    d = document.get_policy()
    assert d is not None and out.exists()
    assert d.sections[0].paragraphs == ["Nothing numbered here."]


def test_unwritable_folder_uses_memory(build_env, monkeypatch):
    src, out = build_env
    monkeypatch.setenv("POLICY_DOC_PATH", str(out.parent / "no-such-dir" / "p.json"))
    d = document.get_policy()
    assert d is not None and d.section("6") is not None


def test_write_new_never_overwrites(tmp_path):
    target = tmp_path / "p.json"
    assert document._write_new(str(target), {"a": 1}) is True
    assert document._write_new(str(target), {"a": 2}) is False
    assert json.loads(target.read_text()) == {"a": 1}


def test_cli_preview_and_no_overwrite(build_env, capsys):
    import import_policy as cli
    src, out = build_env
    assert cli.main(["--dry-run"]) == 0 and not out.exists()
    assert "| Data retention" in capsys.readouterr().out
    assert cli.main([]) == 0 and out.exists()
    out.write_text('{"keep": "me"}')
    assert cli.main([]) == 0 and json.loads(out.read_text()) == {"keep": "me"}
    assert cli.main(["--force"]) == 0 and "sections" in json.loads(out.read_text())


# ── quotes are complete and continuous (regression: "who do you share with") ──

def test_typed_bullets_become_one_list():
    text = ("1. Sharing\nWe share personal information only with:\n\n• Mistral AI: AI help.\n\n"
            "• BigRock: hosting.\n\n• Cloudflare: traffic.\n\nWe may also share with a buyer.")
    blocks, full = import_policy.blocks_from_text(text)
    p = import_policy.build_policy(blocks, full, SAMPLE_URL)
    assert p["sections"][0]["paragraphs"] == [
        "We share personal information only with:",
        "- Mistral AI: AI help.\n- BigRock: hosting.\n- Cloudflare: traffic.",
        "We may also share with a buyer."]


def _window(paragraphs, query, max_pieces=match.MAX_PIECES):
    pieces = match.split_pieces(paragraphs)
    scores = match.BM25([p.text for p in pieces]).scores(query)
    span = match.expand(pieces, *match.pick_window(pieces, scores, max_pieces=max_pieces))
    return match.quote_chunks(pieces, *span)[0]


SHARING = ["We share personal information only as needed to run MiraQ:",
           "- Mistral AI: AI help.\n- BigRock: hosts our servers.\n- Cloudflare: delivers traffic.",
           "We may also share information with a buyer if our business is sold."]


def test_part_of_a_list_keeps_its_intro_and_is_marked():
    """One item may be quoted on its own, but never so it reads as the whole
    list: the line introducing the list comes too, and "…" marks what's left out."""
    pieces = match.split_pieces(SHARING)
    k = next(i for i, p in enumerate(pieces) if "BigRock" in p.text)
    out = match.quote_chunks(pieces, *match.expand(pieces, k, k))[0]
    assert out == ("We share personal information only as needed to run MiraQ:\n\n…\n\n"
                   "- BigRock: hosts our servers.\n\n…")


def test_long_intro_keeps_only_the_sentence_that_introduces_the_list():
    intro = ('When we use the term "personal information," we mean information that identifies you or '
             "can reasonably be linked to you or another person. Personal information does not include "
             "information that is collected anonymously or that has been de-identified, so that it cannot "
             "identify or be reasonably linked to you. We may collect or process the following categories "
             "of personal information, depending on how you interact with the Services:")
    pieces = match.split_pieces([intro, "- Contact details: your name.\n- Financial information: card numbers."])
    out = match.quote_chunks(pieces, *match.expand(pieces, 2, 2))[0]
    assert out.startswith("… We may collect or process the following categories")
    assert "anonymously" not in out and "Financial information: card numbers." in out
    whole = match.quote_chunks(pieces, *match.expand(pieces, 0, 2))[0]       # the whole list: the whole intro
    assert whole.startswith(intro) and "…" not in whole
    short = match.split_pieces(["We share data with these partners. They include:", "- A: x\n- B: y"])
    assert match.quote_chunks(short, *match.expand(short, 2, 2))[0].startswith("We share data with these partners.")


def test_whole_list_from_its_intro_has_no_marks():
    pieces = match.split_pieces(SHARING)
    out = match.quote_chunks(pieces, *match.expand(pieces, 0, 0))[0]
    assert out == SHARING[0] + "\n\n" + SHARING[1] and "…" not in out     # ":" brings the whole list


def test_quote_reaches_back_to_the_list_above_the_best_hit():
    paras = ["- Chats: deleted after 30 days.\n- Logs: deleted after 30 days.",
             "We may keep information longer where the law requires it."]
    assert _window(paras, "how long do you keep my chats") == "\n\n".join(paras)


def test_quote_is_one_continuous_run_within_budget():
    paras = [f"Paragraph {i} about topic {'retention' if i in (3, 5) else 'other'}." for i in range(8)]
    pieces = match.split_pieces(paras)
    scores = match.BM25(paras).scores("retention")
    first, last = match.pick_window(pieces, scores)
    assert 3 <= first <= last <= 5 and last - first < 3


def test_scores_run_over_several_items_quotes_the_whole_list():
    """Without the LLM, a run over 2+ items of a list (a "what types" question)
    quotes the whole list with its intro; a run on one item stays one item."""
    pieces = match.split_pieces(["We collect these categories:",
                                 "- Contact details\n- Financial information\n- Account information\n"
                                 "- Transaction information\n- Device information",
                                 "We keep them for as long as the law requires."])
    first, last = match.whole_lists(pieces, 3, 5)
    assert (first, last) == (1, 5)
    out = match.quote_chunks(pieces, *match.expand(pieces, first, last))[0]
    assert out.startswith("We collect these categories:\n\n- Contact details") and "…" not in out
    assert out.endswith("- Device information") and "law requires" not in out
    assert match.whole_lists(pieces, 2, 2) == (2, 2)                   # one item stays one item
    assert match.whole_lists(pieces, 5, 6) == (5, 6)                   # one item + prose: still one item
    assert match.whole_lists(pieces, 6, 6) == (6, 6)                   # prose alone is left alone


def _items(n, size):
    return "\n".join(f"- Item {i}: " + "x" * (size - 10) for i in range(n))


def test_answer_a_little_over_the_target_is_one_reply():
    """Bug 3 (15 Dec): the intro + 7 categories came to just over 1,600 chars
    and the 7th went behind "Show more". Up to QUOTE_MAX it is one reply."""
    pieces = match.split_pieces(["We may collect these categories:", _items(7, 240)])
    total = len(match.quote_chunks(pieces, 0, 7, max_len=10**6)[0])
    assert match.QUOTE_BUDGET < total <= match.QUOTE_MAX
    assert len(match.quote_chunks(pieces, 0, 7)) == 1


def test_no_tiny_last_part():
    pieces = match.split_pieces(["Intro:", _items(10, 300)])        # ~3,100 chars: two parts
    chunks = match.quote_chunks(pieces, 0, 10)
    assert len(chunks) == 2 and all(len(c) <= match.QUOTE_MAX for c in chunks)
    assert len(chunks[-1]) > 300                                       # never one line on its own
    lines = [ln for c in chunks for ln in c.split("\n") if ln.startswith("- ")]
    assert lines == [p.text for p in pieces if p.kind == "item"]       # every item, once, in order
    long = match.split_pieces(["Intro:", _items(20, 300)])            # ~6,100 chars: still split
    assert len(match.quote_chunks(long, 0, 20)) >= 3


def test_paragraph_with_line_breaks_is_split_into_lines():
    """15 Dec 2026: Shopify's refund policy keeps its opening paragraphs in one
    paragraph, joined by line breaks; the contact line at its end couldn't be
    found or quoted on its own."""
    para = ("We have a 30-day return policy.\n"
            "To start a return, contact us at a@b.test.\n"
            "You can always contact us for any return question at a@b.test.")
    pieces = match.split_pieces([para, "Damages and issues.\nPlease inspect your order on arrival."])
    assert [(p.kind, p.para, p.line) for p in pieces] == [("part", 0, 0), ("part", 0, 1), ("part", 0, 2),
                                                          ("part", 1, 0), ("part", 1, 1)]
    one = match.quote_chunks(pieces, *match.expand(pieces, 2, 2))[0]
    assert one == "… You can always contact us for any return question at a@b.test."
    assert match.quote_chunks(pieces, *match.expand(pieces, 0, 2))[0] == para       # line breaks kept
    assert match.quote_chunks(pieces, *match.expand(pieces, 3, 4))[0] == \
        "Damages and issues.\nPlease inspect your order on arrival."
    long = ("This sentence is about data. " * 40).strip()
    pieces = match.split_pieces(["Label\n" + long])                   # a long line: also by sentence
    assert len(pieces) > 2 and {p.line for p in pieces} == {0, 1}
    assert match.quote_chunks(pieces, 0, len(pieces) - 1, max_len=10 ** 6)[0] == "Label\n" + long


def test_table_rows_keep_the_header():
    pieces = match.split_pieces(["Delivery charges by zone:",
                                 "- Zone – Days – Charge\n- Pune – 2 – Free\n- Mumbai – 3 – 200\n- Delhi – 6 – 900"])
    out = match.quote_chunks(pieces, *match.expand(pieces, 4, 4))[0]
    assert out == "Delivery charges by zone:\n\n- Zone – Days – Charge\n\n…\n\n- Delhi – 6 – 900"
    out = match.quote_chunks(pieces, *match.expand(pieces, 2, 2))[0]        # first row: header is right above
    assert out.startswith("Delivery charges by zone:\n\n- Zone – Days – Charge\n- Pune – 2 – Free")


def test_chunks_split_between_pieces_never_inside_one():
    items = "\n".join(f"- Item {i}: " + "words " * 30 for i in range(12))
    pieces = match.split_pieces(["Our list:", items])
    chunks = match.quote_chunks(pieces, 0, len(pieces) - 1, budget=600, max_len=600)
    assert len(chunks) > 1 and all(len(c) <= 600 for c in chunks)
    lines = [ln for c in chunks for ln in c.split("\n") if ln.startswith("- ")]
    assert lines == [p.text for p in pieces if p.kind == "item"]             # every item, whole, in order


def test_bm25_needs_no_stopword_list():
    paras = ["what is the", "cookies are small files"]
    sc = match.BM25(paras).scores("what are cookies")
    assert sc[1] > sc[0]
