"""mail-classifier CLI (run from dashboard/mail_classifier/):

    uv run mail-classifier info                 # labeled counts per split
    uv run mail-classifier baseline [--split val|test]
    uv run mail-classifier train [--encoder NAME] [--epochs N]
    uv run mail-classifier evaluate [--split val|test]
    uv run mail-classifier predict [--missing]  # write label_source="local"
"""

from __future__ import annotations

import argparse
import collections
import json
import sys

from . import dataset  # first: puts dashboard/ on sys.path ahead of the stdlib


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Regalia local mail classifier")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    b = sub.add_parser("baseline")
    b.add_argument("--split", default="val", choices=["val", "test"])
    t = sub.add_parser("train")
    t.add_argument("--encoder", default=None)
    t.add_argument("--epochs", type=int, default=None)
    e = sub.add_parser("evaluate")
    e.add_argument("--split", default="val", choices=["val", "test"])
    p = sub.add_parser("predict")
    p.add_argument("--missing", action="store_true", help="only messages not scored yet")
    args = ap.parse_args(argv)

    if args.cmd == "info":
        ex = dataset.load_labeled()
        print(f"{len(ex)} labeled under {dataset.mail_jev.RUBRIC_VERSION}:",
              dict(collections.Counter(e.split for e in ex)))
        return 0
    if args.cmd == "baseline":
        from . import baseline, metrics
        rep = baseline.run(dataset.load_labeled(), args.split)
        print(json.dumps(rep, indent=2))
        print("baseline", args.split, "->", metrics.summary_line(rep))
        return 0
    from . import model  # torch import deferred: info/baseline stay light
    if args.cmd == "train":
        model.train(encoder=args.encoder, epochs=args.epochs)
    elif args.cmd == "evaluate":
        model.evaluate(args.split)
    else:
        model.predict(missing=args.missing)
    return 0


if __name__ == "__main__":
    sys.exit(main())
