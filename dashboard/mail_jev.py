"""Jev mail labeler — TypeSafe System One over stdlib HTTP.

Jev (TypeSafe's System One model) answers independent Nouls about each stored
email: is it about the recipient's career, a package-shipping update, an
appointment or deadline (time-sensitive), life-altering news, billing, a
LinkedIn network notification, or a job alert. Code — not Jev — turns those probabilities
into an importance tier (`importance()`, the truth table below). Labels are
saved to mail_dataset with label_source="jev": model labels that bootstrap the
local classifier in plans/regalia-mail-classifier.md, kept apart from any
human review.

Everything people audit — question wording, criteria, thresholds, the truth
table, the pinned model — lives in this module. Change any of it, bump
RUBRIC_VERSION, and the next `label` run relabels under the new version.

Privacy: `label` sends each stored email's sender, recipients, subject and
cleaned body to api.typesafe.ai. Nothing else in Regalia calls Jev; the
Important-mail panel only reads labels already in the local dataset.

CLI (from dashboard/):
    python mail_jev.py collect                      # snapshot every inbox locally
    python mail_jev.py label --budget-usd 3 [--limit N]
    python mail_jev.py stats
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import config
import mail_dataset

API_URL = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.14.0"          # pinned, not jev-latest, so labels stay reproducible
RUBRIC_VERSION = "jev-mail-v3"
LABEL_SOURCE = "jev"
USD_PER_MTOK = 0.042          # input tokens; output is free (docs.typesafe.ai/models, 2026-10)
HTTP_TIMEOUT = 60
MAX_RETRIES = 5
WORKERS = 4
CHUNK = 100                   # requests between budget checks / progress lines

YES, NO = 0.7, 0.3            # Noul thresholds; between them is "unsettled"

RECIPIENT = "The inbox owner, a university student who applies for internships."

QUESTIONS = {
    "career": {
        "type": "noul",
        "instructions": "Is `email` about the recipient's own job search or employment?",
        "criteria": {
            "true": "The email deals with an application the recipient submitted, an "
                    "interview, an assessment, an offer, a recruiter writing to them "
                    "personally, or a job they hold.",
            "false": "The email is a mass mailing about careers, such as a job-alert "
                     "digest, a career newsletter, or an ad for a course or job board.",
        },
    },
    "package_shipping": {
        "type": "noul",
        "instructions": "Is `email` an update on a physical package being shipped to or "
                        "from the recipient?",
        "criteria": {
            "true": "The email says an order shipped, gives tracking, or says a package "
                    "is out for delivery, delivered, delayed, or held, or it provides a "
                    "return shipping label.",
            "false": "The email is a store promotion that mentions shipping, such as a "
                     "free-shipping offer.",
        },
    },
    "time_sensitive": {
        "type": "noul",
        "instructions": "Does `email` tell the recipient about an upcoming commitment of "
                        "their own that has a specific date or time?",
        "criteria": {
            "true": "The recipient is personally scheduled for an upcoming appointment, "
                    "interview, meeting, exam, work shift, reservation, or event they signed "
                    "up for, or personally owes a submission, signature, or reply by a stated "
                    "date.",
            "false": "The date belongs to an optional offer or invitation sent to many "
                     "people, such as an application or registration deadline in a marketing "
                     "email or an open shift anyone can pick up, or the email reports "
                     "something that already happened, such as a delivery or a completed "
                     "payment.",
        },
    },
    "billing": {
        "type": "noul",
        "instructions": "Is `email` a billing message about money the recipient paid or "
                        "owes?",
        "criteria": {
            "true": "The email is a receipt, invoice, bill, payment confirmation, payment "
                    "reminder, refund notice, or subscription charge or renewal notice.",
            "false": "The email is an ad or a sale announcement that mentions prices.",
        },
    },
    "linkedin_network": {
        "type": "noul",
        "instructions": "Is `email` a LinkedIn notification about the recipient's network "
                        "or profile?",
        "criteria": {
            "true": "The email is a connection request, an accepted invitation, a "
                    "suggestion of people to connect with, or a notice about profile views "
                    "or search appearances.",
            "false": "The email is a recruiter's message to the recipient about a specific "
                     "role, or a mail from a sender other than LinkedIn.",
        },
    },
    "job_alert": {
        "type": "noul",
        "instructions": "Is `email` an automated alert listing job openings?",
        "criteria": {
            "true": "The email is sent by a job board or alert service and lists or "
                    "recommends one or more openings, such as a LinkedIn job alert.",
            "false": "The email is about an application the recipient submitted, or a "
                     "person wrote it to the recipient about a role.",
        },
    },
    "life_altering": {
        "type": "noul",
        "instructions": "Does `email` tell the recipient something that changes their "
                        "life in a major way?",
        "criteria": {
            "true": "The email reports a death or emergency in the recipient's family, a "
                    "serious medical diagnosis, a legal action against the recipient, or "
                    "the loss of their housing.",
            "false": "The email is routine, including marketing written to sound urgent, "
                     "account and security notifications, newsletters, and scheduling "
                     "messages.",
        },
    },
}

TIER_NAMES = {3: "critical", 2: "high", 1: "low", 0: "routine"}
# Routine by user rule: hidden from the panel even when the keyword heuristic
# would have shown them (e.g. "invoice" is a heuristic keyword).
HIDDEN_REASONS = {"billing", "linkedin network"}
# Extra output of the local classifier, not a Jev question: your important /
# not-important verdicts (mail_dataset.feedback), generalized. It sits at 0.5
# (no opinion) on mail unlike anything you've marked; the panel acts on it only
# past YES / NO.
LEARNED_KEY = "important"


class JevError(Exception):
    """A failed Jev call. Never read as an answer (a failure is not a "no")."""


def verdict(p: float) -> str:
    return "yes" if p >= YES else "no" if p <= NO else "unsettled"


def importance(answers: dict) -> tuple[int, str]:
    """The truth table: Jev's probabilities -> (tier 0-3, reason). First row wins.

        life_altering yes                          -> 3 critical
        billing yes                                -> 0 routine (user rule)
        linkedin_network yes                       -> 0 routine (user rule)
        job_alert yes                              -> 1 low (user rule)
        career yes                                 -> 2 high
        time_sensitive yes                         -> 2 high
        life_altering unsettled                    -> 1 review
        career unsettled                           -> 1 review
        time_sensitive unsettled                   -> 1 review
        package_shipping yes                       -> 1 shipping
        anything else                              -> 0 routine
    """
    life = verdict(answers["life_altering"])
    career = verdict(answers["career"])
    timed = verdict(answers["time_sensitive"])
    ship = verdict(answers["package_shipping"])
    if life == "yes":
        return 3, "life-altering"
    if verdict(answers["billing"]) == "yes":
        return 0, "billing"
    if verdict(answers["linkedin_network"]) == "yes":
        return 0, "linkedin network"
    if verdict(answers["job_alert"]) == "yes":
        return 1, "job alert"
    if career == "yes":
        return 2, "career"
    if timed == "yes":
        return 2, "time-sensitive"
    if life == "unsettled":
        return 1, "review: life-altering?"
    if career == "unsettled":
        return 1, "review: career?"
    if timed == "unsettled":
        return 1, "review: time-sensitive?"
    if ship == "yes":
        return 1, "shipping"
    return 0, "routine"


# ── Request ───────────────────────────────────────────────────────────────────

def build_state(msg: dict) -> dict:
    """What a person would look at: sender, recipients, subject, body."""
    return {
        "recipient": RECIPIENT,
        "email": {
            "from": msg.get("sender", ""),
            "to": (msg.get("recipients", "") or "")[:300],
            "subject": msg.get("subject", ""),
            "body": msg.get("body", "") or msg.get("snippet", ""),
        },
    }


def build_request(msg: dict) -> dict:
    return {"model": MODEL, "state": build_state(msg), "questions": QUESTIONS}


def api_key() -> str:
    return config.secret("typesafe_api_key", "TYPESAFE_API_KEY")


def ask(payload: dict, key: str) -> dict:
    """POST one request; retry 429/5xx with backoff. Returns
    {"model", "answers": {name: p}, "input_tokens"} or raises JevError."""
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(API_URL, data=data, method="POST", headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = json.loads(resp.read())
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = e.headers.get("Retry-After") if e.headers else None
                time.sleep(float(wait) if wait and wait.isdigit() else 2 ** attempt)
                continue
            detail = e.read().decode("utf-8", "ignore")[:300]
            raise JevError(f"Jev HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == MAX_RETRIES - 1:
                raise JevError(f"Couldn't reach Jev: {e}") from None
            time.sleep(2 ** attempt)
    else:
        raise JevError("Jev kept rate-limiting or failing; giving up on this message.")
    answers = {}
    for name in QUESTIONS:
        a = (body.get("answers") or {}).get(name) or {}
        p = a.get("noul")
        if a.get("type") != "noul" or not isinstance(p, (int, float)) or not 0 <= p <= 1:
            raise JevError(f"Malformed answer for '{name}': {a!r}")
        answers[name] = float(p)
    return {"model": body.get("model", MODEL), "answers": answers,
            "input_tokens": int((body.get("usage") or {}).get("input_tokens") or 0)}


# ── Labeling run ──────────────────────────────────────────────────────────────

def _usd(tokens: int) -> float:
    return tokens / 1e6 * USD_PER_MTOK


def label(budget_usd: float, limit: int | None = None, progress=print) -> dict:
    """Label every unlabeled stored message, stopping at the budget.

    The budget is a lifetime cap: it counts tokens already spent on every
    stored Jev label, so rerunning never resets it. Overshoot is bounded by
    one CHUNK of requests.
    """
    key = api_key()
    if not key:
        raise JevError("No TypeSafe key — set TYPESAFE_API_KEY or typesafe_api_key.")
    prior = mail_dataset.spent_tokens(LABEL_SOURCE)
    todo = mail_dataset.unlabeled(LABEL_SOURCE, RUBRIC_VERSION, limit)
    progress(f"{len(todo)} messages to label; ${_usd(prior):.3f} of "
             f"${budget_usd:.2f} cap already spent")
    tokens = done = failed = 0

    def one(msg):
        payload = build_request(msg)
        fp = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        try:
            return msg, fp, ask(payload, key)
        except JevError as e:
            return msg, fp, e

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start in range(0, len(todo), CHUNK):
            if _usd(prior + tokens) >= budget_usd:
                progress("Spending cap reached; stopping. Raise --budget-usd to continue.")
                break
            for msg, fp, res in pool.map(one, todo[start:start + CHUNK]):
                if isinstance(res, JevError):
                    failed += 1
                    if "HTTP 401" in str(res) or "HTTP 403" in str(res):
                        raise res
                    progress(f"  {msg['review_number']}: {res}")
                    continue
                mail_dataset.save_label(msg["training_id"], LABEL_SOURCE, RUBRIC_VERSION,
                                        res["model"], res["answers"], res["input_tokens"], fp)
                tokens += res["input_tokens"]
                done += 1
            progress(f"{done + failed}/{len(todo)} sent, {failed} failed, "
                     f"{tokens:,} tokens ≈ ${_usd(tokens):.3f} "
                     f"(lifetime ${_usd(prior + tokens):.3f})")
    return {"labeled": done, "failed": failed, "input_tokens": tokens,
            "usd": _usd(tokens), "lifetime_usd": _usd(prior + tokens)}


def summarize() -> dict:
    s = mail_dataset.stats(LABEL_SOURCE, RUBRIC_VERSION)
    counts = {name: {"yes": 0, "unsettled": 0, "no": 0} for name in QUESTIONS}
    tiers = {name: 0 for name in TIER_NAMES.values()}
    for a in s["answers"]:
        for name in QUESTIONS:
            counts[name][verdict(a[name])] += 1
        tiers[TIER_NAMES[importance(a)[0]]] += 1
    return {"messages": s["messages"], "labeled": s["labeled"],
            "input_tokens": s["input_tokens"],
            "usd": s["input_tokens"] / 1e6 * USD_PER_MTOK,
            "labels": counts, "importance": tiers}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("collect", help="snapshot received mail from every connected inbox")
    lp = sub.add_parser("label", help="label unlabeled stored mail with Jev")
    lp.add_argument("--budget-usd", type=float, required=True)
    lp.add_argument("--limit", type=int)
    sub.add_parser("stats", help="dataset and label counts")
    args = ap.parse_args(argv)
    if args.cmd == "collect":
        import mailbox
        for a in mailbox.list_accounts():
            print(a["id"], mail_dataset.collect(a["id"]), flush=True)
    elif args.cmd == "label":
        print(label(args.budget_usd, args.limit, lambda s: print(s, flush=True)))
    else:
        print(json.dumps(summarize(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
