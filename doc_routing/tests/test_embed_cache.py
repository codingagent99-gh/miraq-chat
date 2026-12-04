"""
Tests for utils/embed_cache.py and the cached bulk path in utils/embed_client.py.

SQLite stands in for the control database here; production uses Postgres.

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest doc_routing/tests/test_embed_cache.py
"""

import importlib
import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import numpy as np
import pytest
from sqlalchemy import create_engine

from utils import embed_cache


def _vec(seed, dim=4):
    v = np.random.default_rng(seed).standard_normal(dim).astype("float32")
    return v / np.linalg.norm(v)


@pytest.fixture()
def cache(monkeypatch):
    engine = create_engine("sqlite://")
    embed_cache.reset_for_tests(engine)
    monkeypatch.setattr(embed_cache, "ENABLED", True)
    yield embed_cache
    embed_cache.reset_for_tests(None)


# ── the cache itself ─────────────────────────────────────────────────────────

def test_roundtrip_by_exact_text(cache):
    cache.put_many("m1", "passage", ["Warranty period", "Stains"], [_vec(1), _vec(2)])
    hits = cache.get_many("m1", "passage", ["Stains", "Warranty period", "Warranty  period"])
    assert set(hits) == {0, 1}                                   # one extra space = different text
    assert np.allclose(hits[0], _vec(2)) and np.allclose(hits[1], _vec(1))


def test_model_and_kind_are_part_of_the_key(cache):
    cache.put_many("m1", "passage", ["Stains"], [_vec(1)])
    assert cache.get_many("m2", "passage", ["Stains"]) == {}
    assert cache.get_many("m1", "query", ["Stains"]) == {}


def test_existing_rows_are_left_alone(cache):
    cache.put_many("m1", "passage", ["Stains"], [_vec(1)])
    cache.put_many("m1", "passage", ["Stains", "Stains"], [_vec(9), _vec(9)])   # no error, no overwrite
    assert np.allclose(cache.get_many("m1", "passage", ["Stains"])[0], _vec(1))


def test_off_means_no_reads_or_writes(cache, monkeypatch):
    monkeypatch.setattr(embed_cache, "ENABLED", False)
    cache.put_many("m1", "passage", ["Stains"], [_vec(1)])
    monkeypatch.setattr(embed_cache, "ENABLED", True)
    assert cache.get_many("m1", "passage", ["Stains"]) == {}


def test_database_trouble_is_just_a_miss(monkeypatch):
    class Broken:
        dialect = type("D", (), {"name": "postgresql"})()

        def connect(self):
            raise OSError("db down")

        begin = connect
    embed_cache.reset_for_tests(Broken())
    monkeypatch.setattr(embed_cache, "_ensure", lambda: True)
    monkeypatch.setattr(embed_cache, "ENABLED", True)
    assert embed_cache.get_many("m1", "passage", ["Stains"]) == {}
    embed_cache.put_many("m1", "passage", ["Stains"], [_vec(1)])          # no exception
    embed_cache.reset_for_tests(None)


def test_old_rows_are_pruned(cache):
    from datetime import datetime, timedelta, timezone
    cache.put_many("m1", "passage", ["old", "new"], [_vec(1), _vec(2)])
    with cache._get_engine().begin() as conn:
        conn.execute(cache.table.update().where(cache.table.c.text_hash == cache.text_hash("old"))
                     .values(last_used_at=datetime.now(timezone.utc) - timedelta(days=cache.TTL_DAYS + 1)))
    cache._last_prune = 0.0
    cache.get_many("m1", "passage", ["new"])                       # triggers the hourly prune
    assert set(cache.get_many("m1", "passage", ["old", "new"])) == {1}


def test_clear_and_stats(cache):
    cache.put_many("m1", "passage", ["a", "b"], [_vec(1), _vec(2)])
    cache.put_many("m2", "passage", ["a"], [_vec(3)])
    assert {(r[0], r[2]) for r in cache.stats()} == {("m1", 2), ("m2", 1)}
    assert cache.clear("m1") == 2
    assert cache.clear() == 1


# ── the embedding client uses it for bulk calls only ─────────────────────────

class _Service:
    """Stands in for embed_service: records what it was asked to embed."""

    def __init__(self, model="m1"):
        self.model, self.sent, self.down = model, [], False

    def post(self, url, json, timeout):
        if self.down:
            raise ConnectionError("refused")
        self.sent.append(list(json["texts"]))
        svc = self

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"model": svc.model,
                        "vectors": [_vec(sum(map(ord, t)) + len(svc.model)).tolist() for t in json["texts"]]}
        return R()

    def get(self, url, timeout):
        svc = self

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"model": svc.model}
        return R()


@pytest.fixture()
def client(cache, monkeypatch):
    import utils.embed_client as ec
    ec = importlib.reload(ec)
    svc = _Service()
    monkeypatch.setattr(ec.requests, "post", svc.post)
    monkeypatch.setattr(ec.requests, "get", svc.get)
    ec.reset_for_tests()
    yield ec, svc
    ec.reset_for_tests()


def test_rebuild_only_embeds_new_text(client):
    ec, svc = client
    first = ec.embed(["Warranty", "Stains", "Delivery"], bulk=True)
    assert svc.sent == [["Warranty", "Stains", "Delivery"]]
    again = ec.embed(["Warranty", "Stains", "Delivery", "Returns"], bulk=True)
    assert svc.sent[-1] == ["Returns"]                              # only the new passage
    assert np.allclose(again[:3], first)                            # same vectors, same order
    assert again.shape == (4, 4)


def test_edited_text_is_embedded_fresh(client):
    ec, svc = client
    ec.embed(["Porcelain is covered for 10 years."], bulk=True)
    ec.embed(["Porcelain is covered for 12 years."], bulk=True)
    assert svc.sent[-1] == ["Porcelain is covered for 12 years."]


def test_all_cached_needs_no_service(client):
    ec, svc = client
    ec.embed(["Warranty", "Stains"], bulk=True)
    svc.down = True
    out = ec.embed(["Stains", "Warranty"], bulk=True)
    assert out is not None and out.shape == (2, 4)


def test_model_change_reembeds_everything(client):
    ec, svc = client
    ec.embed(["Warranty", "Stains"], bulk=True)
    svc.model = "m2"                                     # service restarted with another model
    out = ec.embed(["Warranty", "Stains", "Delivery"], bulk=True)
    assert svc.sent[-1] == ["Warranty", "Stains", "Delivery"]
    assert ec.model_name() == "m2" and out.shape == (3, 4)


def test_shopper_messages_skip_the_cache(client):
    ec, svc = client
    ec.embed_query("is my data safe")
    assert embed_cache.get_many("m1", "query", ["is my data safe"]) == {}
