"""``hermes worktree reconcile|adopt|disposition|transfer|recover``: the checkout custody commands.

Each prints one JSON document; a refused request prints ``{"version": 1, "error": ...}`` and exits 1.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import asdict
from pathlib import Path


def add_custody_parsers(worktree_subparsers) -> None:
    reconcile = worktree_subparsers.add_parser(
        "reconcile", help="Report lifecycle custody and write a durable reconciliation receipt")
    reconcile.add_argument("--repo", required=True, help="Explicit absolute repository path")
    reconcile.add_argument("--root", action="append", required=True, help="Explicit checkout parent root")
    reconcile.add_argument("--board-root", action="append", default=[], help="Additional native Kanban home")
    reconcile.add_argument("--board-db", action="append", default=[], help="Additional existing board database")
    reconcile.add_argument("--receipt", required=True, help="Durable JSON receipt outside candidate checkouts")
    reconcile.add_argument("--apply", action="store_true", help="Controller: apply explicitly selected eligible candidates")
    reconcile.add_argument("--select", action="append", default=[], help="Exact candidate checkout path")
    reconcile.add_argument("--fingerprint", help="Fingerprint of the saved report")
    reconcile.add_argument("--actor", help="Accountable controller/Ops owner recorded with each intent")

    custody_parsers = {}
    for name, help_text in (
        ("adopt", "Record an existing checkout separately from execution scratch"),
        ("disposition", "Record checkout/source retention or requested retirement"),
        ("transfer", "Explicitly transfer or share checkout ownership with a successor"),
        ("recover", "Verify restored exact custody and retain it in a new revision"),
    ):
        custody = worktree_subparsers.add_parser(name, help=help_text)
        custody.add_argument("--db", required=True, help="Existing owner board DB (absolute path)")
        custody.add_argument("--task", required=True, help="Owner task ID")
        custody_parsers[name] = custody
    custody_parsers["adopt"].add_argument("--path", required=True, help="Actual existing linked checkout")
    for name in ("disposition", "transfer", "recover"):
        custody_parsers[name].add_argument("--revision", required=True, type=int, help="Expected custody revision")
        custody_parsers[name].add_argument("--reason", required=True, help="Concrete accountable reason")
    disposition = custody_parsers["disposition"]
    disposition.add_argument("--physical", required=True, choices=("retain", "trash"))
    disposition.add_argument("--source", required=True, choices=("retain", "retire"))
    disposition.add_argument("--source-hold", help="Omission preserves the source hold; explicit empty clears with reason")
    disposition.add_argument("--physical-hold", help="Omission preserves the physical hold; explicit empty clears with reason")
    disposition.add_argument("--resolve-legacy-hold", help="Explicitly acknowledge the exact owner prose-hold fingerprint from a report")
    transfer = custody_parsers["transfer"]
    transfer.add_argument("--to-db", required=True, help="Existing successor board DB")
    transfer.add_argument("--successor", required=True, help="Successor task ID")
    transfer.add_argument("--share", action="store_true", help="Add a holder while retaining cleanup ownership")


def _existing_board(path: str):
    from agent.delegation_context import explicit_board_intent_is_pinned
    from hermes_cli.kanban_db_connect import connect
    if explicit_board_intent_is_pinned():
        raise PermissionError("Custody CLI requires a controller context; workers use their run-bound native API")
    target = Path(path)
    if not target.is_absolute() or not target.is_file() or target.is_symlink():
        raise ValueError("Custody operations require an existing absolute board DB path")
    return contextlib.closing(connect(target))


def _adopt_checkout(args):
    from hermes_cli.kanban_db_workspace import adopt_checkout
    with _existing_board(args.db) as conn:
        return adopt_checkout(conn, args.task, args.path)


def _disposition_checkout(args):
    from hermes_cli.kanban_db_workspace import set_checkout_disposition
    with _existing_board(args.db) as conn:
        return set_checkout_disposition(conn, args.task, expected_revision=args.revision,
                                        physical=args.physical, source=args.source, reason=args.reason,
                                        source_hold=args.source_hold, physical_hold=args.physical_hold,
                                        resolve_legacy_hold=args.resolve_legacy_hold)


def _transfer_checkout(args):
    from hermes_cli.kanban_db_workspace import transfer_checkout
    with _existing_board(args.db) as conn, _existing_board(args.to_db) as successor:
        return transfer_checkout(conn, args.task, successor, args.successor,
                                 expected_revision=args.revision, reason=args.reason, share=args.share)


def _recover_checkout(args):
    from hermes_cli.kanban_db_workspace import recover_checkout
    with _existing_board(args.db) as conn:
        return recover_checkout(conn, args.task, expected_revision=args.revision, reason=args.reason)


_CUSTODY_ACTIONS = {"adopt": _adopt_checkout, "disposition": _disposition_checkout,
                    "transfer": _transfer_checkout, "recover": _recover_checkout}


def _reconcile(args) -> int:
    from hermes_cli import worktree_reconcile
    scope, receipt = worktree_reconcile.ReconcileScope.from_args(args), Path(args.receipt)
    if args.apply:
        journal = worktree_reconcile.apply_reconcile(
            scope, receipt, selected=args.select, fingerprint=args.fingerprint, actor=args.actor or "")
        print(json.dumps(journal, sort_keys=True, ensure_ascii=True))
        return 1 if any(a["phase"] in {"skip", "failure"} for a in journal["actions"]) else 0
    if args.select or args.fingerprint or args.actor:
        raise ValueError("Selection, fingerprint and actor require --apply")
    report = worktree_reconcile.write_reconcile_report(scope, receipt)
    print(json.dumps(report, sort_keys=True, ensure_ascii=True))
    return 0 if not report["errors"] else 1


def run_custody_command(args) -> int | None:
    """The exit code of a custody subcommand; None when *args* names another ``worktree`` action."""
    action = getattr(args, "worktree_action", None)
    custody = _CUSTODY_ACTIONS.get(action)
    if custody is None and action != "reconcile":
        return None
    try:
        if custody is None:
            return _reconcile(args)
        print(json.dumps(asdict(custody(args)), sort_keys=True, ensure_ascii=True))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"version": 1, "error": str(exc)}))
        return 1
