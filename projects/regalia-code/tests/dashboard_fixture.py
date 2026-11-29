"""Real dashboard HTTP server with disposable data and deterministic model workers."""
import json
import os
from pathlib import Path
import sys

scratch = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "dashboard"))
os.environ["REGALIA_UPDATE_CHECK"] = "0"
os.environ["REGALIA_VAULT"] = str(scratch)
os.environ["REGALIA_INSTANCE_DIR"] = str(scratch / "instances")

import shutil
import paths
paths.data_dir = lambda: scratch / "state"
(scratch / "state").mkdir()
# The vault's real project templates, so setup is exercised end to end.
shutil.copytree(Path(__file__).resolve().parents[3] / "templates" / "stacks",
                scratch / "templates" / "stacks")
# A test-only stack whose install step leaves a marker, so the editor test can
# see that an approved install command really ran (and an unticked one did not).
_fixture_stack = scratch / "templates" / "stacks" / "fixture"
(_fixture_stack / "files").mkdir(parents=True)
(_fixture_stack / "files" / "README.md").write_text("# Fixture project\n", encoding="utf-8")
(_fixture_stack / "stack.json").write_text(json.dumps({
    "name": "Fixture", "description": "Editor-test stack",
    "checks": [{"id": "tests", "name": "node --test", "cmd": "node --test", "timeout": 60}],
    "install": [
        {"name": "Write install marker", "cmd": "node -e \"require('fs').writeFileSync('installed.txt','ok')\""},
        {"name": "Write skipped marker", "cmd": "node -e \"require('fs').writeFileSync('skipped.txt','ran')\""},
    ],
    "extensions": [],
}), encoding="utf-8")

import app
from werkzeug.serving import make_server


def forge(qid, *_):
    return app.quests.apply_plan(qid, {
        "title": "Build a parser",
        "stages": [{"quest": "Parse one line", "kind": "learn", "starter": "Read a token",
                    "done_when": "The parser test passes", "checkpoints": ["Parse input", "Run test"],
                    "recall": [{"q": "What is a token?", "a": "A classified input unit."}]}],
        "setup": {"stack": "node",
                  "checks": [{"id": "parser", "name": "Parser test", "cmd": "node --test", "timeout": 60}],
                  "stages": [{"checks": ["parser"], "open": ["parser.test.js"]}],
                  "files": [{"path": "parser.test.js", "purpose": "tests for the parser"}]},
    }, stack_ids=app.stacks.stack_ids(app.VAULT_ROOT))


def probe(aid, *_):
    return app.arcs.apply_probe(aid, {"items": [
        {"q": "Explain lexing", "kind": "recall", "concept": "Lexing", "answer": "Split input into tokens."},
        {"q": "Explain parsing", "kind": "recall", "concept": "Parsing", "answer": "Build structure from tokens."},
        {"q": "Explain a syntax tree", "kind": "recall", "concept": "Trees", "answer": "A structural representation."},
    ]})


def plan(aid, *_):
    return app.arcs.apply_plan(aid, {"concepts": [
        {"id": "lexing", "title": "Lexing", "claim": "Classify tokens", "premises": [], "kind": "learn"},
        {"id": "parsing", "title": "Parsing", "claim": "Build a syntax tree", "premises": ["lexing"], "kind": "do"},
    ]})


def chat_worker(run_id, messages, system, model, attachments, edit_mode,
                tier="claude", research=False, finalize=None):
    """Deterministic stand-in for a model: echoes the turn, runs the real finalize."""
    last = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
    reply = "Fixture guide: " + last.splitlines()[0][:80]
    if finalize is not None:
        reply = finalize(reply, [], "fixture-model")
    with app._CHAT_STREAMS_LOCK:
        run = app._CHAT_STREAMS.get(run_id)
        if run is not None:
            run["steps"].append({"type": "status", "text": "Fixture thinking"})
            run.update(status="done", reply=reply, model="fixture-model")


app.quest_forge_start = forge
app._chat_stream_worker = chat_worker

# One dispatch waiting for review, staged against a vault note, so the editor's
# Review Changes runs on real data. (Nothing here launches or applies it.)
(scratch / "notes.md").write_text("# Notes\nold line\n", encoding="utf-8")
_staged = app.dispatches.create_dispatch({"goal": "Tidy the notes", "priority": "fast"})
app.dispatches.replace_dispatch(_staged["id"], {**_staged, "state": "awaiting_apply", "artifacts": [{
    "kind": "git", "files": ["notes.md"], "has_changes": True,
    "preview": "diff --git a/notes.md b/notes.md\n--- a/notes.md\n+++ b/notes.md\n"
               "@@ -1,2 +1,2 @@\n # Notes\n-old line\n+new line\n",
}]})
# One planned dispatch waiting for launch approval (the test declines it, so no worker runs).
_ready = app.dispatches.create_dispatch({"goal": "Summarise the notes", "priority": "fast", "plan": {
    "workers": [{"id": "w1", "title": "Reader", "objective": "Read notes.md and list its headings"}]}})
app._arc_probe_worker = probe
app._arc_plan_worker = plan
app._arc_start = lambda target, *args: target(*args)
server = make_server("127.0.0.1", 0, app.app, threaded=True)
url = f"http://127.0.0.1:{server.server_port}"
app.dashboard_instances.publish(url, app.VAULT_ROOT)
print(json.dumps({"url": url}), flush=True)
server.serve_forever()
