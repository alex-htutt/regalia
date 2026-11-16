"""Agreement with Jev, per label and on the panel's importance tier.

These measure how well a model reproduces Jev, not whether either is right;
the human-reviewed evaluation slice from the plan is still the real test.
"""

from __future__ import annotations

import numpy as np
from sklearn.metrics import roc_auc_score

from .dataset import LABELS, mail_jev


def _bucket(p: np.ndarray) -> np.ndarray:
    return np.where(p >= mail_jev.YES, 2, np.where(p <= mail_jev.NO, 0, 1))


def report(pred: np.ndarray, target: np.ndarray) -> dict:
    """pred/target: (n, len(LABELS)) probabilities."""
    out = {}
    for i, name in enumerate(LABELS):
        hard = target[:, i] >= 0.5
        auc = roc_auc_score(hard, pred[:, i]) if 0 < hard.sum() < len(hard) else float("nan")
        out[name] = {
            "positives": int(hard.sum()),
            "auc": round(float(auc), 4),
            "brier": round(float(np.mean((pred[:, i] - target[:, i]) ** 2)), 4),
            "verdict_agree": round(float(np.mean(_bucket(pred[:, i]) == _bucket(target[:, i]))), 4),
        }
    tiers_p = [mail_jev.importance(dict(zip(LABELS, row)))[0] for row in pred]
    tiers_t = [mail_jev.importance(dict(zip(LABELS, row)))[0] for row in target]
    tp, tt = np.array(tiers_p), np.array(tiers_t)
    shown_t, shown_p = tt >= 2, tp >= 2
    out["_tier"] = {
        "agree": round(float(np.mean(tp == tt)), 4),
        # Of the mail Jev puts at high/critical, how much does the model also?
        "high_recall": round(float((shown_p & shown_t).sum() / max(shown_t.sum(), 1)), 4),
        "high_precision": round(float((shown_p & shown_t).sum() / max(shown_p.sum(), 1)), 4),
        "n": int(len(tt)),
    }
    return out


def summary_line(rep: dict) -> str:
    aucs = [rep[k]["auc"] for k in LABELS if rep[k]["auc"] == rep[k]["auc"]]
    t = rep["_tier"]
    return (f"mean AUC {np.mean(aucs):.3f} | tier agree {t['agree']:.3f} | "
            f"high recall {t['high_recall']:.3f} precision {t['high_precision']:.3f} (n={t['n']})")
