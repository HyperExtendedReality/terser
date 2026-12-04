"""Command-line access to workspace memory."""
from __future__ import annotations

import argparse
import json
import math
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
    search.add_argument("--explain", action="store_true", help="Explain why each result matched")
    search.add_argument("--estimate-expansion", action="store_true", help="Estimate the cost of fetching full records")
    search.add_argument("--cursor", help="Continue a previous paged search (stable, query-bound)")
    search.add_argument("--page-bytes", type=int, help="Serialized byte budget for one page of previews")
    show = actions.add_parser("show", help="Fetch details for selected memory IDs")
    show.add_argument("ids", nargs="+")
    timeline = actions.add_parser("timeline", help="Preview nearby memories in creation order")
    timeline.add_argument("anchor")
    timeline.add_argument("--before", type=int, default=3)
    timeline.add_argument("--after", type=int, default=3)
    timeline.add_argument("--same-session", action="store_true", help="Only include neighbors from the anchor's session")
    timeline.add_argument("--source", help="Only include neighbors with this source; the anchor is always retained")
    timeline.add_argument("--estimate-expansion", action="store_true", help="Estimate the cost of fetching full records")

    add = actions.add_parser("add", help="Record a verified fact or note")
    add.add_argument("text")
    add.add_argument("--kind", default="note")
    add.add_argument("--evidence", default="")
    add.add_argument("--acquisition-tokens", type=int, help="Caller estimate of source evidence tokens (method and upper-bound status are unverified; omit if unknown)")
    add.add_argument("--source-revision", help="Revision (commit, file hash) the fact was observed at")
    add.add_argument("--file", action="append", default=[], help="Workspace file this record concerns (repeatable)")
    consolidate = actions.add_parser("consolidate", help="Opt-in: digest old records by source and week, then prune the sources")
    consolidate.add_argument("--older-than-days", type=float, required=True)
    consolidate.add_argument("--kind", default="episode")
    consolidate.add_argument("--apply", action="store_true", help="Write digests and prune sources; default is preview")
    explain = actions.add_parser("explain", help="Show evidence links, claims, confidence and supersession for a record")
    explain.add_argument("id")

    provenance = actions.add_parser("provenance", help="Inspect, add or remove a structured evidence reference")
    provenance.add_argument("id")
    provenance.add_argument("--type", dest="source_type")
    provenance.add_argument("--reference")
    provenance.add_argument("--remove", action="store_true", help="Remove the specified structured reference")
    claim = actions.add_parser("claim", help="Associate a reviewable topic and value with a memory")
    claim.add_argument("id")
    claim.add_argument("topic")
    claim.add_argument("value")
    claim.add_argument("--remove", action="store_true", help="Remove only if the current value matches")
    conflicts = actions.add_parser("conflicts", help="Find explicitly recorded disagreements for a topic")
    conflicts.add_argument("topic")
    governing = actions.add_parser("governing", help="Retrieve advisory claims by explicit topic")
    governing.add_argument("topics", nargs="+")
    governing.add_argument("--limit", type=int, default=20)
    governing.add_argument("--depth", type=int, default=0, help="Follow explicit dependencies up to 3 levels")
    dependency = actions.add_parser("dependency", help="Link or unlink advisory claim topics to a memory")
    dependency.add_argument("id")
    dependency.add_argument("topic")
    dependency.add_argument("requires")
    dependency.add_argument("--remove", action="store_true")

    auth = actions.add_parser("authority", help="Versioned authority records: declare, promote, correct, revoke, inspect, explain, check, validate, supersede")
    auth.add_argument("verb", choices=["declare", "promote", "correct", "revoke", "inspect", "explain", "check", "validate", "supersede"])
    auth.add_argument("id", nargs="?", default="")
    auth.add_argument("--type", dest="record_type")
    auth.add_argument("--source-type")
    auth.add_argument("--source-ref", default="")
    auth.add_argument("--source-revision")
    auth.add_argument("--actor", default="*")
    auth.add_argument("--resource", default="*")
    auth.add_argument("--action", dest="act", default="*")
    auth.add_argument("--promoted-by")
    auth.add_argument("--reason", default="")
    auth.add_argument("--history", action="store_true")
    auth.add_argument("--verify", action="store_true", help="promote: require a file-backed source to match its recorded revision")
    auth.add_argument("--superseded-by", dest="new_id", default="", help="supersede: id of the replacing record")
    dedupe = actions.add_parser("dedupe-candidates", help="Review possible duplicate memories without changing them")
    dedupe.add_argument("--limit", type=int, default=20)
    history = actions.add_parser("history", help="Show previous revisions of a memory")
    history.add_argument("id")
    restore = actions.add_parser("restore", help="Restore a previous revision of a memory")
    restore.add_argument("id")
    restore.add_argument("revision", type=int)

    edit = actions.add_parser("edit", help="Update a stored record")
    edit.add_argument("id")
    edit.add_argument("text")
    edit.add_argument("--evidence")
    remove = actions.add_parser("delete", help="Remove a workspace record")
    remove.add_argument("id")
    export = actions.add_parser("export", help="Print workspace records as JSON")
    export.add_argument("--with-metadata", action="store_true", help="Include structured provenance and claims")
    actions.add_parser("repair", help="Check and rebuild the search index")
    prune = actions.add_parser("prune", help="Preview or delete old workspace memories")
    prune.add_argument("--older-than-days", type=float, required=True)
    prune.add_argument("--kind")
    prune.add_argument("--apply", action="store_true", help="Delete matching records; default is preview")

    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        return int(exc.code)

    try:
        store = MemoryStore(workspace)
        if args.action == "search":
            if args.cursor or args.page_bytes:
                result = store.recall_page(args.query, limit=args.limit, cursor=args.cursor,
                                           max_bytes=args.page_bytes, kind=args.kind)
                print(json.dumps(result, ensure_ascii=True, indent=2))
                return int(result["status"] != "ok")
            result = store.recall(args.query, limit=args.limit, kind=args.kind, explain=args.explain)
            if not args.full:
                result = [{**store.preview(record), **({"recall_reason": record["recall_reason"]}
                          if "recall_reason" in record else {})} for record in result]
        elif args.action == "show":
            records = store.details(args.ids)
            store.record_use([record["id"] for record in records])  # opt-in; counts only real opens
            found = {record["id"] for record in records}
            result = {"records": records, "missing": list(dict.fromkeys(i for i in args.ids if i not in found))}
        elif args.action == "timeline":
            result = store.timeline(args.anchor, before=args.before, after=args.after,
                                    same_session=args.same_session, source=args.source)
        elif args.action == "add":
            result = store.capture(args.text, kind=args.kind, evidence=args.evidence,
                                   acquisition_tokens=args.acquisition_tokens,
                                   source_revision=args.source_revision, files=args.file or None)
        elif args.action == "consolidate":
            result = store.consolidate(older_than_days=args.older_than_days, kind=args.kind, apply=args.apply)
        elif args.action == "explain":
            from runtime.memory_facts import explain_record
            result = explain_record(store, args.id)
        elif args.action == "provenance":
            if bool(args.source_type) != bool(args.reference):
                raise ValueError("Provide both --type and --reference")
            if args.remove and not args.source_type:
                raise ValueError("Removing provenance requires --type and --reference")
            if args.source_type:
                result = (store.remove_provenance(args.id, args.source_type, args.reference) if args.remove
                          else store.add_provenance(args.id, args.source_type, args.reference))
            else:
                result = store.provenance(args.id)
        elif args.action == "claim":
            result = (store.remove_claim(args.id, args.topic, expected_value=args.value) if args.remove
                      else store.set_claim(args.id, args.topic, args.value))
        elif args.action == "conflicts":
            result = store.conflicts(args.topic)
        elif args.action == "governing":
            result = store.governing_claims(args.topics, limit=args.limit, depth=args.depth)
        elif args.action == "dependency":
            result = store.set_topic_dependency(args.id, args.topic, args.requires, remove=args.remove)
        elif args.action == "authority":
            v = args.verb
            if v == "check":
                result = store.authority("check", actor=args.actor, resource=args.resource, action=args.act)
            elif not args.id:
                raise ValueError("A memory id is required")
            elif v == "declare":
                if not args.record_type or not args.source_type:
                    raise ValueError("declare requires --type and --source-type")
                result = store.authority("declare", args.id, record_type=args.record_type, source_type=args.source_type,
                                         source_ref=args.source_ref, source_revision=args.source_revision,
                                         actor=args.actor, resource=args.resource, action=args.act)
            elif v == "promote":
                result = store.authority("promote", args.id, promoted_by=args.promoted_by or "", verify=args.verify)
            elif v == "revoke":
                result = store.authority("revoke", args.id, reason=args.reason)
            elif v == "correct":
                changes = {k: val for k, val in (("actor", args.actor), ("resource", args.resource), ("action", args.act))
                           if val != "*"}
                result = store.authority("correct", args.id, **changes)
            elif v == "validate":
                result = store.authority("validate", args.id)
            elif v == "supersede":
                if not args.new_id:
                    raise ValueError("supersede requires --superseded-by")
                result = store.authority("supersede", args.id, new_id=args.new_id)
            elif v == "inspect":
                result = store.authority("inspect", args.id, history=args.history)
            else:
                result = store.authority("explain", args.id)
        elif args.action == "dedupe-candidates":
            result = store.dedupe_candidates(limit=args.limit)
        elif args.action == "history":
            result = store.history(args.id)
        elif args.action == "restore":
            result = store.restore(args.id, args.revision)
        elif args.action == "edit":
            result = store.edit(args.id, args.text, evidence=args.evidence)
        elif args.action == "delete":
            result = store.delete(args.id)
        elif args.action == "repair":
            result = store.repair()
        elif args.action == "prune":
            result = store.prune(older_than_days=args.older_than_days, kind=args.kind, apply=args.apply)
        else:
            result = store.export(include_metadata=args.with_metadata)
        if args.action in ("search", "timeline") and args.estimate_expansion:
            # Estimate the actual serialized `show` response, not raw stored text.
            # Fetch again so deleted IDs and updated records are reflected.
            ids = [record["id"] for record in result]
            records = [record for offset in range(0, len(ids), 20)
                       for record in store.details(ids[offset:offset + 20])]
            by_id = {record["id"]: record for record in records}
            for record in result:
                detail = by_id.get(record["id"])
                if detail is not None:
                    payload = json.dumps({"records": [detail], "missing": []}, ensure_ascii=True, indent=2)
                    record["estimated_show_tokens"] = math.ceil(len(payload.encode("utf-8")) / 4)
            batches = [ids[offset:offset + 20] for offset in range(0, len(ids), 20)]
            batch_payloads = [json.dumps({"records": [by_id[i] for i in batch if i in by_id],
                                          "missing": [i for i in batch if i not in by_id]},
                                         ensure_ascii=True, indent=2) for batch in batches]
            result = {"results": result, "expansion_estimate": {
                "estimated_tokens": sum(math.ceil(len(payload.encode("utf-8")) / 4) for payload in batch_payloads),
                "assumption": "Serialized JSON UTF-8 bytes divided by 4; heuristic, not a model tokenizer",
                "missing_ids": [i for i in ids if i not in by_id],
                "note": "Estimates are snapshots and can change when records are edited or deleted",
            }}
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Memory operation failed. {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=True, indent=2))
    return int(result is None or result is False or (args.action == "repair" and not result.get("ok")))
