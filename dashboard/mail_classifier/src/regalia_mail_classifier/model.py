"""GPU model: frozen sentence encoder + a small multi-label head.

The encoder embeds each email once (cached under artifacts/embeddings/); the
head is trained on Jev's probabilities as soft targets, so its outputs can be
read with the same 0.7/0.3 thresholds and truth table (mail_jev.importance).
"""

from __future__ import annotations

import hashlib
import json
import time

import numpy as np
import torch
from torch import nn

from . import metrics
from .dataset import (ARTIFACTS, LABELS, OUTPUTS, load_labeled, load_messages, load_training,
                      mail_dataset, mail_jev, text_of)

DEFAULT_ENCODER = "BAAI/bge-base-en-v1.5"
MAX_TOKENS = 512
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
MODEL_PATH = ARTIFACTS / "model.pt"
LABEL_SOURCE = mail_dataset.LOCAL_SOURCE


# ── Embeddings (cached per encoder, keyed by training_id + text hash) ─────────

def _cache_path(encoder: str):
    return ARTIFACTS / "embeddings" / (encoder.replace("/", "__") + ".npz")


def _text_key(training_id: str, text: str) -> str:
    return training_id + ":" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def embed(encoder: str, ids: list[str], texts: list[str]) -> np.ndarray:
    """(n, d) float32 embeddings; only texts missing from the cache are encoded."""
    path = _cache_path(encoder)
    cache: dict[str, np.ndarray] = {}
    if path.is_file():
        data = np.load(path)
        cache = dict(zip(data["keys"].tolist(), data["vecs"]))
    keys = [_text_key(i, t) for i, t in zip(ids, texts)]
    todo = [(k, t) for k, t in zip(keys, texts) if k not in cache]
    if todo:
        from sentence_transformers import SentenceTransformer
        st = SentenceTransformer(encoder, device=DEVICE)
        st.max_seq_length = MAX_TOKENS
        t0 = time.monotonic()
        vecs = st.encode([t for _, t in todo], batch_size=64, convert_to_numpy=True,
                         normalize_embeddings=True, show_progress_bar=True)
        print(f"encoded {len(todo)} texts on {DEVICE} in {time.monotonic() - t0:.1f}s")
        cache.update(zip([k for k, _ in todo], vecs.astype(np.float32)))
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(path, keys=np.array(list(cache)), vecs=np.stack(list(cache.values())))
    return np.stack([cache[k] for k in keys])


# ── Head ─────────────────────────────────────────────────────────────────────

class Head(nn.Module):
    def __init__(self, dim: int, outputs: int = len(OUTPUTS), hidden: int = 512,
                 dropout: float = 0.2):
        super().__init__()
        self.net = nn.Sequential(nn.Linear(dim, hidden), nn.GELU(), nn.Dropout(dropout),
                                 nn.Linear(hidden, outputs))

    def forward(self, x):
        return self.net(x)


def _probs(head: Head, x: np.ndarray) -> np.ndarray:
    head.eval()
    with torch.no_grad():
        return torch.sigmoid(head(torch.from_numpy(x).to(DEVICE))).cpu().numpy()


def train(encoder: str | None = None, epochs: int | None = None, patience: int = 10) -> dict:
    encoder = encoder or DEFAULT_ENCODER
    epochs = epochs or 200
    ex = load_training()
    x = embed(encoder, [e.training_id for e in ex], [e.text for e in ex])
    y = np.array([e.target for e in ex], dtype=np.float32)
    w = np.array([e.weight for e in ex], dtype=np.float32)
    tr = np.array([e.split == "train" for e in ex])
    va = np.array([e.split == "val" for e in ex])
    t = lambda a: torch.from_numpy(a).to(DEVICE)  # noqa: E731
    xt, yt, wt = t(x[tr]), t(y[tr]), t(w[tr])
    xv, yv, wv = t(x[va]), t(y[va]), t(w[va])

    torch.manual_seed(0)
    head = Head(x.shape[1]).to(DEVICE)
    opt = torch.optim.AdamW(head.parameters(), lr=1e-3, weight_decay=1e-2)
    bce = nn.BCEWithLogitsLoss(reduction="none")   # soft targets: Jev's probabilities

    def loss_fn(logits, target, weight):           # weight 0 = no label for that output
        return (bce(logits, target) * weight).sum() / weight.sum().clamp(min=1e-6)

    best, best_state, stale = float("inf"), None, 0
    for epoch in range(epochs):
        head.train()
        perm = torch.randperm(len(xt), device=DEVICE)
        for i in range(0, len(xt), 256):
            idx = perm[i:i + 256]
            opt.zero_grad()
            loss_fn(head(xt[idx]), yt[idx], wt[idx]).backward()
            opt.step()
        head.eval()
        with torch.no_grad():
            val = loss_fn(head(xv), yv, wv).item()
        if val < best - 1e-5:
            best, stale = val, 0
            best_state = {k: v.detach().clone() for k, v in head.state_dict().items()}
        else:
            stale += 1
            if stale >= patience:
                break
    head.load_state_dict(best_state)
    jev_va = va & (w[:, 0] > 0)
    rep = metrics.report(_probs(head, x[jev_va])[:, :len(LABELS)], y[jev_va][:, :len(LABELS)])
    marked = np.array([e.verdict is not None for e in ex])
    if marked.any():   # fit on your verdicts (all in train, so this is fit, not held-out)
        p = _probs(head, x[marked])[:, -1]
        v = np.array([e.verdict for e in ex if e.verdict is not None])
        rep["_learned"] = {"verdicts": int(marked.sum()),
                           "agree": round(float(np.mean((p >= 0.5) == v)), 4),
                           "past_threshold": round(float(np.mean(
                               np.where(v, p >= mail_jev.YES, p <= mail_jev.NO))), 4)}
    tag = f"{LABEL_SOURCE}:{encoder.split('/')[-1]}:{mail_jev.RUBRIC_VERSION}"
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    torch.save({"state_dict": best_state, "encoder": encoder, "labels": OUTPUTS,
                "dim": int(x.shape[1]), "rubric": mail_jev.RUBRIC_VERSION, "tag": tag,
                "trained_on": int(tr.sum()), "val": rep}, MODEL_PATH)
    print(json.dumps(rep, indent=2))
    print(f"head stopped at epoch {epoch + 1}, val loss {best:.4f}; saved {MODEL_PATH.name} ({tag})")
    print("model val ->", metrics.summary_line(rep))
    return rep


def _load():
    """The saved head. Models from before the learned output (Jev labels only)
    still load; they just write no `important` score."""
    ckpt = torch.load(MODEL_PATH, map_location=DEVICE)
    if ckpt["labels"][:len(LABELS)] != LABELS:
        raise SystemExit("Saved model's labels differ from mail_jev.QUESTIONS — retrain.")
    head = Head(ckpt["dim"], outputs=len(ckpt["labels"])).to(DEVICE)
    head.load_state_dict(ckpt["state_dict"])
    return ckpt, head


def evaluate(split: str = "val") -> dict:
    ckpt, head = _load()
    ex = [e for e in load_labeled() if e.split == split]
    x = embed(ckpt["encoder"], [e.training_id for e in ex], [e.text for e in ex])
    rep = metrics.report(_probs(head, x)[:, :len(LABELS)], np.array([e.target for e in ex]))
    print(json.dumps(rep, indent=2))
    print(f"model {split} ->", metrics.summary_line(rep))
    return rep


def predict(missing: bool = False) -> int:
    """Score stored messages and write label_source="local" labels: all of them,
    or with `missing` only those this model hasn't scored yet."""
    ckpt, head = _load()
    msgs = mail_dataset.unlabeled(LABEL_SOURCE, ckpt["tag"]) if missing else load_messages()
    if not msgs:
        print(f"nothing to score ({ckpt['tag']})")
        return 0
    texts = [text_of(m) for m in msgs]
    x = embed(ckpt["encoder"], [m["training_id"] for m in msgs], texts)
    probs = _probs(head, x)
    rows = [(m["training_id"], dict(zip(ckpt["labels"], map(float, p))),
             hashlib.sha256(t.encode("utf-8")).hexdigest()) for m, t, p in zip(msgs, texts, probs)]
    mail_dataset.save_labels(rows, LABEL_SOURCE, ckpt["tag"], ckpt["encoder"])
    print(f"wrote {len(rows)} local labels ({ckpt['tag']})")
    return len(rows)
