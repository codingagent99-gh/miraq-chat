# models/store_document.py

from datetime import datetime, timezone

from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB

from models.db_models import db


# JSONB on Postgres (production); plain JSON elsewhere so tests can use SQLite.
_JSON = JSON().with_variant(JSONB(), "postgresql")


class StoreDocument(db.Model):
    """
    One of the store's own policy pages, as the chat searches it: Shipping,
    Returns & Refunds or FAQ, picked on the WordPress plugin's Store Info tab.

    Lives in the per-tenant database (like CustomerVisit): it is that store's
    content. One row per kind; a page picked for two kinds is stored under
    both (parsed once, see store_docs/fetch.py).

    sections — [{"title", "heading", "paragraphs": [...]}] in page order
    faq      — [{"question", "answer": [...paragraphs]}] found on the page
    Both are written by store_docs/parse.py; nothing else edits them.
    """
    __tablename__ = "store_documents"

    kind         = db.Column(db.String(20), primary_key=True)    # shipping | returns | faq
    page_id      = db.Column(db.Integer, nullable=False)
    title        = db.Column(db.Text, nullable=False, default="")
    url          = db.Column(db.Text, nullable=False, default="")
    modified_gmt = db.Column(db.String(32), nullable=True)        # the page's last edit, as WordPress reports it
    sections     = db.Column(_JSON, nullable=False, default=list)
    faq          = db.Column(_JSON, nullable=False, default=list)
    fetched_at   = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
