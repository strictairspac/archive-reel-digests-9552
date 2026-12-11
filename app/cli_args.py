import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases",
        "walkthrough": "Verify a release transition and persistence in a temporary database", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    ho_seed = commands.add_parser("handover-seed",
                                  help="Seed the 2001/2000 handover completion scenario")
    ho_sheet = commands.add_parser("handover-sheet",
                                   help="Fetch the consistent handover sheet (rates and winner)")
    ho_sheet.add_argument("--round", help="Handover round id; pin with --pin")
    ho_sheet.add_argument("--pin", action="store_true",
                          help="Pin the current snapshot to --round so both terminals read identical values")
    ho_receipt = commands.add_parser("handover-receipt",
                                     help="Confirm a segment completion receipt from a JSON file")
    ho_receipt.add_argument("input")
    ho_receipt.add_argument("--key", help="Optional HTTP-style idempotency key")
    ho_round = commands.add_parser("handover-round",
                                   help="Create or inspect a pinned handover round")
    ho_round.add_argument("--round-id")
    ho_round.add_argument("--label")
    ho_round.add_argument("--pin", action="store_true")
    ho_story = commands.add_parser("handover-story",
                                    help="Run the full shift timeline self-check (1s gap, 2s settle)")
    ho_story.add_argument("--gap", type=float, default=1.0,
                           help="Seconds between the two operators' fetches (default 1.0)")
    ho_story.add_argument("--settle", type=float, default=2.0,
                           help="Seconds to wait after receipt confirmation (default 2.0)")
    ho = commands.add_parser("handover",
                             help="Handover dispatcher: sheet|seed|receipt|round|story")
    ho.add_argument("action", choices=("sheet", "seed", "receipt", "round", "story"))
    ho.add_argument("input", nargs="?", help="Receipt JSON file (use - for stdin)")
    ho.add_argument("--key")
    ho.add_argument("--round")
    ho.add_argument("--round-id")
    ho.add_argument("--label")
    ho.add_argument("--pin", action="store_true")
    ho.add_argument("--gap", type=float, default=1.0)
    ho.add_argument("--settle", type=float, default=2.0)
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
