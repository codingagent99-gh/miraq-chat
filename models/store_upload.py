# models/store_upload.py

from datetime import datetime, timezone

from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB

from models.db_models import db


# JSONB on Postgres (production); plain JSON elsewhere so tests can use SQLite.
_JSON = JSON().with_variant(JSONB(), "postgresql")


class StoreUpload(db.Model):
    """
    A Word (.docx) document the store uploaded on the WordPress plugin's Store
    Info tab (warranty terms, care guide, installation notes…). The chat
    searches it next to the Store Info pages (StoreDocument) and answers by
    quoting it; it has no web page, so answers carry no "read more" link.

    Lives in the per-tenant database: it is that store's content, private to
    that store, and deleted with it. Only the parsed text is kept, never the
    file itself (store_docs/uploads.py).

    sections — [{"id", "title", "heading", "paragraphs": [...]}] in document order
    """
    __tablename__ = "store_uploaded_documents"

    id          = db.Column(db.String(32), primary_key=True)          # uuid4 hex
    filename    = db.Column(db.Text, nullable=False)                  # as uploaded, for the plugin's list
    title       = db.Column(db.Text, nullable=False, default="")      # shown in answers
    size_bytes  = db.Column(db.Integer, nullable=False, default=0)    # the uploaded file's size (limits)
    sha256      = db.Column(db.String(64), nullable=False)
    sections    = db.Column(_JSON, nullable=False, default=list)
    uploaded_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
