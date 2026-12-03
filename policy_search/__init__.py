"""
policy_search — turn a .docx into searchable passages, and find the best
paragraphs in a passage. Used by doc_routing/ for every document (ours and
the stores'); nothing in here knows what any document is about.

    source.py     .docx / .html -> sections (headings, paragraphs, lists)
    document.py   PolicyDoc, and the MiraQ privacy policy copy (POLICY_SOURCE_FILE)
    match.py      tokens, BM25, best continuous window of 1–3 paragraphs
"""

from policy_search.document import DEFAULT_POLICY_URL, get_policy

__all__ = ["DEFAULT_POLICY_URL", "get_policy"]
