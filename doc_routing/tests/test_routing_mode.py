"""
Tests for how a store's document-routing mode is decided (doc_routing/config.py
mode_for): the store's own setting, then DOC_ROUTING_DEFAULT, then automatic —
on when the store has Store Info pages or uploaded documents.

SQLite stands in for the store's Postgres database.

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest doc_routing/tests/test_routing_mode.py
"""

import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest

from doc_routing import config
from store_docs import storage, uploads
from store_docs.tests.test_store_uploads import WARRANTY, _Registry


class _Tenant:
    def __init__(self, features=None):
        self.db_name = "store_test"
        self.license_id = "L1"
        self.features = features or {}


@pytest.fixture()
def store(monkeypatch):
    from sqlalchemy import create_engine
    import store_registry
    engine = create_engine("sqlite://")
    monkeypatch.setattr(store_registry, "get_engine_registry", lambda: _Registry(engine))
    monkeypatch.setattr(config, "DEFAULT_MODE", None)          # .env without DOC_ROUTING_DEFAULT
    for mod in (storage, uploads):
        mod._ensured.discard("store_test")
    yield _Tenant()
    for mod in (storage, uploads):
        mod._ensured.discard("store_test")


def _add_page(tenant, kind="returns"):
    storage.replace_documents(tenant, [{
        "kind": kind, "page_id": 7, "url": "https://shop.test/returns", "title": "Returns",
        "modified_gmt": "2026-12-01T10:00:00", "sections": [{"title": "Returns", "heading": "Returns",
                                                             "paragraphs": ["30 days."]}], "faq": [],
    }])


def test_no_documents_is_off(store):
    assert config.mode_for(store) == "off"


def test_a_picked_page_switches_it_on(store):
    _add_page(store)
    assert config.mode_for(store) == "on"


def test_an_upload_switches_it_on(store):
    uploads.add_upload(store, "warranty.docx", WARRANTY)
    assert config.mode_for(store) == "on"


def test_removing_everything_switches_it_off_again(store):
    _add_page(store)
    saved = uploads.add_upload(store, "warranty.docx", WARRANTY)
    storage.replace_documents(store, [])
    assert config.mode_for(store) == "on"                       # the upload is still there
    uploads.delete_upload(store, saved["id"])
    assert config.mode_for(store) == "off"


@pytest.mark.parametrize("own,expected", [("off", "off"), ("shadow", "shadow"), ("on", "on"), ("bogus", "off")])
def test_the_stores_own_setting_wins(store, own, expected):
    _add_page(store)                                            # has documents…
    store.features = {"doc_routing": own}                       # …but the override decides
    assert config.mode_for(store) == expected


def test_own_setting_on_without_documents(store):
    store.features = {"doc_routing": "on"}
    assert config.mode_for(store) == "on"


def test_env_default_applies_instead_of_automatic(store, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_MODE", "off")
    _add_page(store)
    assert config.mode_for(store) == "off"
    monkeypatch.setattr(config, "DEFAULT_MODE", "shadow")
    assert config.mode_for(_Tenant()) == "shadow"


def test_features_dict_plus_tenant(store):
    """route.py passes the request's features dict and the tenant separately."""
    _add_page(store)
    assert config.mode_for({}, store) == "on"
    assert config.mode_for({"doc_routing": "off"}, store) == "off"
    assert config.mode_for({}) == "off"                         # no tenant: can't tell, so off


def test_database_trouble_means_off(store, monkeypatch):
    monkeypatch.setattr(storage, "signature", lambda t: (_ for _ in ()).throw(OSError("db down")))
    assert config.mode_for(store) == "off"
