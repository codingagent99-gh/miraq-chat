"""
doc_routing/calibrate.py — learn, per store, where "document question" ends
and "shopping request" begins, from that store's own data. No hand-written
rules or keyword lists.

Examples come from the indexes themselves:
  document side   every passage title (section headings, FAQ questions)
  shopping side   the store's catalog phrases (categories, tags, attribute
                  values, product names), a sample of up to CAL_SAMPLE

For each example we measure, leaving the example itself out:
  d = best similarity to the document passages
  s = best similarity to the catalog
and x = d - s. Document examples should have high x, shopping examples low x.

Learned:
  threshold   the x that best separates the two (balanced accuracy)
  band        half-width of the "unsure" zone around it: a quarter of the
              distance between the two groups' medians, kept within
              CAL_BAND_MIN..CAL_BAND_MAX
  floor       below this best-similarity, the message is close to nothing
              we have (10th percentile of the examples' own best match)

Recomputed whenever the store's documents or catalog change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from doc_routing import config


@dataclass(frozen=True)
class Calibration:
    threshold: float
    band: float
    floor: float
    accuracy: float     # balanced accuracy on the store's own examples (how separable they are)
    n_doc: int
    n_shop: int


def calibrate(doc_index, catalog_index) -> Optional[Calibration]:
    import numpy as np

    title_rows = doc_index.title_rows()
    n_cat = len(catalog_index.phrases)
    if len(title_rows) < config.CAL_MIN_EXAMPLES or n_cat < config.CAL_MIN_EXAMPLES:
        return None

    D = doc_index.vectors                    # (R, dim)
    C = catalog_index.vectors                # (Ccount, dim)
    row_unit = np.array([u for u, _ in doc_index.rows])

    # document examples: passage titles, scored without their own passage
    T = D[title_rows]
    sims_dd = T @ D.T                        # (T, R)
    own = row_unit[np.array(title_rows)][:, None] == row_unit[None, :]
    sims_dd[own] = -1.0
    d_doc = sims_dd.max(axis=1)
    s_doc = (T @ C.T).max(axis=1)

    # shopping examples: a spread-out sample of catalog phrases, scored without themselves
    k = min(config.CAL_SAMPLE, n_cat)
    pick = np.linspace(0, n_cat - 1, k).astype(int)
    S = C[pick]
    sims_cc = S @ C.T
    sims_cc[np.arange(k), pick] = -1.0
    s_shop = sims_cc.max(axis=1)
    d_shop = (S @ D.T).max(axis=1)

    x_doc = d_doc - s_doc
    x_shop = d_shop - s_shop

    candidates = np.unique(np.concatenate([x_doc, x_shop]))
    best_t, best_acc = 0.0, -1.0
    for t in candidates:
        acc = ((x_doc > t).mean() + (x_shop <= t).mean()) / 2
        if acc > best_acc:
            best_acc, best_t = float(acc), float(t)

    gap = float(np.median(x_doc) - np.median(x_shop))
    band = min(max(0.25 * gap, config.CAL_BAND_MIN), config.CAL_BAND_MAX) if gap > 0 else config.CAL_BAND_MAX
    floor = float(min(np.percentile(np.maximum(d_doc, s_doc), 10),
                      np.percentile(np.maximum(d_shop, s_shop), 10)))
    return Calibration(threshold=best_t, band=float(band), floor=floor, accuracy=best_acc,
                       n_doc=len(title_rows), n_shop=k)
