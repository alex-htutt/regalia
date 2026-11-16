"""CPU baseline: TF-IDF + one logistic regression per label.

The bar the GPU model has to clear. Targets are Jev's hard verdicts (p >= 0.5);
preprocessing is fit on the train split only.
"""

from __future__ import annotations

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from . import metrics
from .dataset import LABELS, Example


def run(examples: list[Example], split: str = "val") -> dict:
    train = [e for e in examples if e.split == "train"]
    held = [e for e in examples if e.split == split]
    vec = TfidfVectorizer(ngram_range=(1, 2), min_df=2, max_features=200_000,
                          sublinear_tf=True)
    x_tr = vec.fit_transform([e.text for e in train])
    x_ho = vec.transform([e.text for e in held])
    y_tr = np.array([e.target for e in train])
    pred = np.zeros((len(held), len(LABELS)))
    for i in range(len(LABELS)):
        hard = y_tr[:, i] >= 0.5
        if hard.all() or not hard.any():   # e.g. life_altering: no positives yet
            pred[:, i] = float(hard.mean())
            continue
        clf = LogisticRegression(max_iter=2000, C=4.0, class_weight="balanced")
        clf.fit(x_tr, hard)
        pred[:, i] = clf.predict_proba(x_ho)[:, 1]
    return metrics.report(pred, np.array([e.target for e in held]))
