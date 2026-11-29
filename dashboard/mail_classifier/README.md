# Regalia mail classifier

A local, GPU-trained classifier that learns the labels TypeSafe's Jev assigned to
Regalia's mail dataset (`dashboard/mail_jev.py`). Once trained, mail can be ranked
on-device without calling Jev. This is a separate uv project, so the dashboard never
depends on torch.

- **Data:** `dashboard/.mail_dataset.sqlite3`, read through the dashboard's own
  `mail_dataset` and `mail_jev` modules. The model sees the same text Jev saw, and the
  label order and importance truth table stay defined in one place.
- **Splits:** 80/10/10 by thread. A thread, and any duplicate copies of its messages,
  never crosses a split.
- **Model:** frozen `BAAI/bge-base-en-v1.5` embeddings (cached in
  `artifacts/embeddings/`), plus an MLP head trained on Jev's probabilities as soft
  targets.
- **Your verdicts:** a learned `important` output trains on the important/not-important
  marks from the dashboard (`mail_dataset` `feedback` table). It is anchored to 0.5 on
  Jev's examples, so it only takes a side near mail like what you marked. Marking mail
  retrains in the background (`mail_refresh.schedule_retrain`).
- **Output:** `predict` writes `label_source="local"` labels next to Jev's.
- **Metrics:** these measure agreement with Jev, not ground truth. Keep the `test`
  split for final checks.

```
uv sync                                  # CUDA 13.0 torch, same index as research/
uv run mail-classifier info              # labeled counts per split
uv run mail-classifier baseline          # TF-IDF + logistic regression (CPU)
uv run mail-classifier train             # embed on GPU, train head -> artifacts/model.pt
uv run mail-classifier evaluate --split val
uv run mail-classifier predict           # score every stored message
uv run mail-classifier predict --missing # only messages not scored yet
```

The Important-mail panel reads these labels wherever Jev has none. `dashboard/mail_refresh.py`
runs `predict --missing` in the background when new mail arrives. After retraining, run a
full `predict`, because `--missing` won't rescore mail the same model tag already scored.

`artifacts/` is gitignored: it holds the embeddings and model trained on private mail.
