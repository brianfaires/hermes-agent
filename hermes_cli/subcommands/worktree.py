"""``hermes worktree`` subcommand parser."""

from __future__ import annotations


def build_worktree_parser(subparsers) -> None:
    """Attach the ``worktree`` subcommand to ``subparsers``."""
    worktree_parser = subparsers.add_parser(
        "worktree", help="Audit and reclaim accumulated git worktrees and merged branches",
        description="Audit, reclaim and restore the .worktrees/ trees Hermes sessions "
            "accumulate. Idle trees with uncommitted changes or unpushed commits are "
            "archived to refs/hermes/archive/<tree> before removal "
            "(worktrees.archive_dirty); `restore` brings one back. In-use trees are "
            "never touched. See: "
            "https://hermes-agent.nousresearch.com/docs/user-guide/git-worktrees")
    worktree_subparsers = worktree_parser.add_subparsers(dest="worktree_action")
    worktree_list = worktree_subparsers.add_parser(
        "list", aliases=["ls", "audit"],
        help="Classify every tree: age, size, verdict, reason (default action)")
    worktree_list.add_argument("--repo", help="Repo root (default: current repo)")
    worktree_list.add_argument(
        "--json", action="store_true",
        help="Machine-readable audit output (trees, external trees, branches)")
    worktree_list.add_argument(
        "--older-than", type=float, metavar="DAYS", dest="older_than",
        help="Treat reapable trees younger than DAYS as keep")
    worktree_prune = worktree_subparsers.add_parser(
        "prune", help="Remove safe trees and delete fully-merged local branches")
    worktree_prune.add_argument("--repo", help="Repo root (default: current repo)")
    worktree_prune.add_argument(
        "--json", action="store_true",
        help="Machine-readable result (actions taken/planned, preserved trees)")
    worktree_prune.add_argument(
        "--older-than", type=float, metavar="DAYS", dest="older_than",
        help="Only reap trees idle for at least DAYS days (safety gates still apply)")
    worktree_prune.add_argument(
        "--dry-run", action="store_true", help="Show the plan without changing anything")
    worktree_prune.add_argument(
        "--trees-only", action="store_true",
        help="Only remove worktrees; leave local branches alone")
    worktree_prune.add_argument(
        "--branches-only", action="store_true",
        help="Only delete merged local branches; leave worktrees alone")
    worktree_prune.add_argument(
        "--emergency", action="store_true",
        help="Disk full: in every repo with Hermes worktrees, delete reinstallable dependency "
             "folders (node_modules, .venv, caches) from idle trees, then prune trees (no --json)")

    worktree_restore = worktree_subparsers.add_parser(
        "restore", help="Recreate an archived worktree (tracked, staged and untracked files)")
    worktree_restore.add_argument("name", help="Archive name or tree name (see `hermes worktree list`)")
    worktree_restore.add_argument("--path", help="Restore here instead of the original path")
    worktree_restore.add_argument("--repo", help="Repo root (default: current repo)")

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

    def _dispatch_worktree(_args):
        from hermes_cli.worktree_cmd import cmd_worktree

        # argparse aliases set dest to the literal typed string ("ls"/"audit").
        action = getattr(_args, "worktree_action", None)
        if action in ("ls", "audit"):
            _args.worktree_action = "list"
        return cmd_worktree(_args)

    worktree_parser.set_defaults(func=_dispatch_worktree)
