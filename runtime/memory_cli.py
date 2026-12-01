"""Command-line access to workspace memory."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys


def run_memory_cli(workspace: str, arguments: list[str]) -> int:
    from runtime.memory import MemoryStore

    parser = argparse.ArgumentParser(prog="terse memory")
    actions = parser.add_subparsers(dest="action", required=True)

    search = actions.add_parser("search", help="Recall matching workspace records")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--limit", type=int, default=8)
    search.add_argument("--kind")
    search.add_argument("--full", action="store_true", help="Include full text and evidence")
    show = actions.add_parser("show", help="Fetch details for selected memory IDs")
    show.add_argument("ids", nargs="+")
    timeline = actions.add_parser("timeline", help="Preview nearby memories in creation order")
    timeline.add_argument("anchor")
    timeline.add_argument("--before", type=int, default=3)
    timeline.add_argument("--after", type=int, default=3)

    add = actions.add_parser("add", help="Record a verified fact or note")
    add.add_argument("text")
    add.add_argument("--kind", default="note")
    add.add_argument("--evidence", default="")

    edit = actions.add_parser("edit", help="Update a stored record")
    edit.add_argument("id")
    edit.add_argument("text")
    edit.add_argument("--evidence")
    remove = actions.add_parser("delete", help="Remove a workspace record")
    remove.add_argument("id")
    actions.add_parser("export", help="Print workspace records as JSON")
    actions.add_parser("repair", help="Check and rebuild the search index")

    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        return int(exc.code)

    try:
        store = MemoryStore(workspace)
        if args.action == "search":
            result = store.recall(args.query, limit=args.limit, kind=args.kind)
            if not args.full:
                result = [store.preview(record) for record in result]
        elif args.action == "show":
            records = store.details(args.ids)
            found = {record["id"] for record in records}
            result = {"records": records, "missing": list(dict.fromkeys(i for i in args.ids if i not in found))}
        elif args.action == "timeline":
            result = store.timeline(args.anchor, before=args.before, after=args.after)
        elif args.action == "add":
            result = store.capture(args.text, kind=args.kind, evidence=args.evidence)
        elif args.action == "edit":
            result = store.edit(args.id, args.text, evidence=args.evidence)
        elif args.action == "delete":
            result = store.delete(args.id)
        elif args.action == "repair":
            result = store.repair()
        else:
            result = store.export()
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Memory operation failed. {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=True, indent=2))
    return int(result is None or result is False or (args.action == "repair" and not result.get("ok")))
