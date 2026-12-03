"""
store_docs — the store's own Shipping, Returns & Refunds and FAQ pages
(picked on the WordPress plugin's Store Info tab).

    parse.py    page HTML -> sections + FAQ question/answer pairs
    storage.py  store_documents rows in the store's own database
    fetch.py    read miraq/v1/store-docs (docs-push + daily sweep)

Searched together with our own documents by doc_routing/; replies are built
in handlers/document_handler.py.
"""
