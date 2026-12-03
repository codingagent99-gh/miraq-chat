"""
embed_service/embed_server.py — a small text-embedding model as an HTTP service.

Why a separate service: the chat workers must not load a model themselves.
store_loader/__init__.py records why an embedding model was removed from them
before (CPU-bound inference on the request path holding up worker threads, and
a large per-worker memory cost). One process here = one copy of the model,
shared by every MiraQ backend on the server (miraq-multi, staging, shopify).

    GET  /health   -> {"status": "ok", "model": "...", "dim": 384}
    POST /embed    {"texts": ["...", ...], "kind": "query"|"passage"}
                   -> {"model": "...", "dim": 384, "vectors": [[...], ...]}

kind "query" (a shopper's message): the model's own retrieval instruction is
put in front, as the model is trained to expect when a question is matched
against passages. "passage" (default): the text as it is.

Vectors are L2-normalised, so cosine similarity is a plain dot product.

The model is a small ONNX model run by fastembed (onnxruntime) — no torch.
Default BAAI/bge-small-en-v1.5 (English, 384 dimensions). Chats in other
languages are translated to English before the chat backend classifies them.

Env:
    EMBED_MODEL        default BAAI/bge-small-en-v1.5
    EMBED_CACHE_DIR    default <this folder>/models   (downloaded once, kept)
    EMBED_THREADS      onnxruntime threads, default 2
    EMBED_MAX_TEXTS    per request, default 512
    EMBED_MAX_CHARS    per text (longer is cut), default 2000
    EMBED_QUERY_PREFIX instruction put before "query" texts; default: the one
                       the BGE English v1.5 models were trained with, none
                       for other models

Listens on 127.0.0.1 only (embed_service.config.js); nothing outside the
server can reach it.
"""

from __future__ import annotations

import logging
import os
import threading
import time

from flask import Flask, jsonify, request

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_NAME = os.getenv("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
CACHE_DIR = os.getenv("EMBED_CACHE_DIR", os.path.join(HERE, "models"))
THREADS = int(os.getenv("EMBED_THREADS", "2"))
MAX_TEXTS = int(os.getenv("EMBED_MAX_TEXTS", "512"))
MAX_CHARS = int(os.getenv("EMBED_MAX_CHARS", "2000"))
_BGE_EN_PREFIX = "Represent this sentence for searching relevant passages: "
QUERY_PREFIX = os.getenv(
    "EMBED_QUERY_PREFIX",
    _BGE_EN_PREFIX if MODEL_NAME.startswith("BAAI/bge-") and MODEL_NAME.endswith("-en-v1.5") else "",
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s embed: %(message)s")
log = logging.getLogger("embed")

app = Flask(__name__)
_model = None
_dim = None
_lock = threading.Lock()


def _get_model():
    global _model, _dim
    if _model is None:
        with _lock:
            if _model is None:
                from fastembed import TextEmbedding
                t = time.time()
                os.makedirs(CACHE_DIR, exist_ok=True)
                m = TextEmbedding(MODEL_NAME, cache_dir=CACHE_DIR, threads=THREADS)
                _dim = len(next(iter(m.embed(["warm up"]))))
                _model = m
                log.info(f"loaded {MODEL_NAME} (dim={_dim}) in {time.time() - t:.1f}s")
    return _model


def _embed(texts):
    import numpy as np
    model = _get_model()
    vecs = np.asarray(list(model.embed([t[:MAX_CHARS] for t in texts])), dtype="float32")
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return vecs / norms


@app.get("/health")
def health():
    try:
        _get_model()
        return jsonify({"status": "ok", "model": MODEL_NAME, "dim": _dim,
                        "query_prefix": bool(QUERY_PREFIX)})
    except Exception as e:  # model missing / failed to load
        log.error(f"health: model not available: {e}")
        return jsonify({"status": "error", "error": str(e)}), 503


@app.post("/embed")
def embed():
    data = request.get_json(silent=True) or {}
    texts = data.get("texts")
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        return jsonify({"error": "texts must be a non-empty list of strings"}), 400
    if len(texts) > MAX_TEXTS:
        return jsonify({"error": f"at most {MAX_TEXTS} texts per request"}), 400
    if data.get("kind") == "query" and QUERY_PREFIX:
        texts = [QUERY_PREFIX + t for t in texts]
    try:
        vecs = _embed(texts)
    except Exception as e:
        log.error(f"embed failed: {e}")
        return jsonify({"error": "embedding failed"}), 500
    return jsonify({"model": MODEL_NAME, "dim": int(vecs.shape[1]),
                    "vectors": [[round(float(x), 6) for x in v] for v in vecs]})


if os.getenv("EMBED_PRELOAD", "true").lower() == "true":
    try:
        _get_model()
    except Exception as e:  # keep serving /health with the reason
        log.error(f"preload failed: {e}")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("EMBED_PORT", "5022")))
