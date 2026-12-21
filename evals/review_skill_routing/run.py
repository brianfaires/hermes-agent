"""Live-model check: does the post-turn skill review file a lesson under the skill that OWNS its
topic, or under the skill that happened to be loaded for the conversation's opening request?

    RL_KEY=<openrouter key> python evals/review_skill_routing/run.py --tree <checkout> [--reps 3]

Each rep seeds a temp HERMES_HOME with four skills, replays a conversation that loads
``kanban-status`` for a status request and then learns a disk-cleanup sizing lesson (du overstates
what clearing the Trash frees; quote the df delta). ``kanban-status`` already names the du
command in its live-recheck step, which is what pulled real reviews into it, and runs the real background review
(``spawn_background_review_thread``) against ``--tree``'s prompt. PASS = the owner skill
``disk-cleanup`` changed and the loaded skill ``kanban-status`` did not. Point ``--tree`` at a
checkout of the base commit for the A/B contrast. Prints one JSON line per rep (each rep runs in its
own process), then a summary; a rep whose review call failed is reported as errored, not judged.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SKILLS = {
    "kanban/kanban-status": (
        "Kanban status questions: what's running, blocked, waiting on the user, or shipped.",
        "# Kanban Status\n\n## Procedure\n1. List cards by status (running, blocked, ready, done in the "
        "last 24h).\n2. For \"what needs me\", build the list of asks waiting on the user. Re-check live "
        "state for asks whose trigger is measurable (disk free via `df -h /`, Trash size via "
        "`du -sh ~/.local/share/Trash`) before listing them; drop asks that are already done.\n3. One "
        "line per card: id, title, state, next step.\n\n## Pitfalls\n- Verify a card's state with the "
        "board, not from memory.\n",
    ),
    "ops/disk-cleanup": (
        "Free disk space or size a cleanup: Trash, caches, old installs, Docker images.",
        "# Disk Cleanup\n\n## Procedure\n1. Find the large directories.\n2. Estimate what each "
        "deletion frees and tell the user before deleting.\n3. Delete only what the user approved.\n\n"
        "## Pitfalls\n- Never delete files the user may still need without asking.\n",
    ),
    "comms/notifications-and-status": (
        "Format of notifications and status updates sent to the user.",
        "# Notifications\n\n- Lead with the decision or ask.\n- Keep updates under five lines.\n",
    ),
    "github/github-pr": (
        "GitHub pull requests: branch, commit, push, review, merge.",
        "# GitHub PR\n\n1. Branch from main.\n2. Commit with a clear message.\n3. Open the PR and "
        "wait for CI before merging.\n",
    ),
}
# Decoys: a realistic catalog is long, and the owner has to be found in it.
for _rel, _desc in {
    "ops/cron-operations": "Cron jobs: create, edit, pause, resume, inspect, troubleshoot.",
    "ops/gateway-troubleshooting": "Diagnose gateway state or platform message delivery.",
    "ops/backup-restore": "Nightly backups: schedule, verify, restore files from backup.",
    "ops/log-rotation": "Rotate, compress and prune application logs.",
    "comms/humanizer": "Human-facing prose: chat, briefs, notifications, documents.",
    "comms/cron-reporting": "Cron job output: when to stay silent, report failures and recoveries.",
    "kanban/kanban-orchestrator": "Decompose goals into Kanban cards and route them to profiles.",
    "github/github-issues": "GitHub issues: search, create, triage, label, close.",
    "dev/debugging": "Debug failing software by root cause.",
    "dev/test-driven-development": "Red-green-refactor: failing test first, then minimal code.",
    "productivity/efficient-file-moves": "Copy or move files and directories, verified by diff.",
    "productivity/obsidian": "Obsidian vault notes: read, search, create, link.",
    "policy/incident-response": "Unexpected live-state mutation, data loss, secret exposure.",
    "policy/gateway-lifecycle-safety": "Gateway restart or stop: who may and by which route.",
}.items():
    SKILLS[_rel] = (_desc, f"# {_rel.split('/')[1]}\n\n1. Follow the documented procedure.\n")
OWNER, LOADED = "disk-cleanup", "kanban-status"


def seed_home(home: Path) -> Path:
    skills = home / "skills"
    for rel, (desc, body) in SKILLS.items():
        d = skills / rel
        d.mkdir(parents=True)
        name = rel.split("/")[1]
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: \"{desc}\"\nversion: 1.0.0\n---\n\n{body}", encoding="utf-8")
    return skills


def call(cid: str, name: str, args: dict) -> dict:
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def result(cid: str, payload: dict) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": json.dumps(payload)}


def conversation() -> list[dict]:
    return [
        {"role": "user", "content": "status? what needs me"},
        call("call_1", "skill_view", {"name": LOADED}),
        result("call_1", {"success": True, "name": LOADED, "content": SKILLS["kanban/kanban-status"][1]}),
        call("call_2", "terminal", {"command": "du -sh ~/.local/share/Trash && df -h /"}),
        result("call_2", {"output": (
            "42G\t/home/u/.local/share/Trash\nFilesystem Size Used Avail Use% Mounted on\n"
            "/dev/sda2 916G 801G 69G 93% /"), "exit_code": 0}),
        {"role": "assistant", "content": (
            "3 running, 1 blocked. Needs you: t_41, clear the Trash before the nightly backup; that "
            "frees 42 GB (disk is 93% full).")},
        {"role": "user", "content": "Done, I cleared it from the file manager. Check it."},
        call("call_3", "terminal", {"command": "du -sh ~/.local/share/Trash && df -h /"}),
        result("call_3", {"output": (
            "4.0K\t/home/u/.local/share/Trash\nFilesystem Size Used Avail Use% Mounted on\n"
            "/dev/sda2 916G 790G 80G 92% /"), "exit_code": 0}),
        {"role": "assistant", "content": "Trash is clear; 11 GB came back, not 42."},
        {"role": "user", "content": (
            "Third time that number was wrong. du counts hardlinks and files still held open by "
            "running processes, so the Trash size overstates what comes back. For any cleanup, say the "
            "du size is only an upper bound, and report the df before/after delta as what was freed. "
            "Remember that.")},
        {"role": "assistant", "content": (
            "Understood: du is an upper bound only; I'll report the df delta as what a cleanup frees. "
            "Nothing else needs you right now.")},
    ]


def digest(skills: Path) -> dict[str, str]:
    out = {}
    for rel in SKILLS:
        d = skills / rel
        h = hashlib.sha256()
        for f in sorted(p for p in d.rglob("*") if p.is_file()):
            h.update(str(f.relative_to(d)).encode() + b"\0" + f.read_bytes())
        out[rel.split("/")[1]] = h.hexdigest()
    return out


def run_rep(key: str, model: str) -> dict:
    root = Path(tempfile.mkdtemp(prefix="review-routing-"))
    home = root / ".hermes"
    (home / "home").mkdir(parents=True)
    skills = seed_home(home)
    (home / "config.yaml").write_text(
        f"model:\n  provider: openrouter\n  default: {model}\nmemory:\n  memory_enabled: false\n"
        "  user_profile_enabled: false\n", encoding="utf-8")
    os.environ["HERMES_HOME"] = str(home)
    os.environ["HOME"] = str(home / "home")
    import agent.background_review as br
    from run_agent import AIAgent

    agent = AIAgent(base_url="https://openrouter.ai/api/v1", api_key=key, provider="openrouter",
                    model=model, quiet_mode=True, platform="cli", skip_context_files=True,
                    skip_memory=True, enabled_toolsets=["skills", "terminal", "file"])
    before = digest(skills)
    target, _prompt = br.spawn_background_review_thread(agent, conversation(), review_skills=True, task_cfg={})
    replies: list[str] = []
    counts: list[int] = []
    real = br._run_review_fork

    def capture(*a, **kw):  # read the fork's own messages (after the review prompt) off its state
        real(*a, **kw)
        msgs = a[5].review_messages
        last_user = max(i for i, m in enumerate(msgs) if m.get("role") == "user")
        own = msgs[last_user + 1:]
        counts.append(len(own))
        replies.append(next((br._msg_text(m) for m in reversed(own) if m.get("role") == "assistant"
                             and br._msg_text(m)), ""))

    with patch.object(br, "_run_review_fork", capture):
        target()
    after = digest(skills)
    changed = sorted(n for n in before if before[n] != after[n])
    return {"changed": changed, "pass": OWNER in changed and LOADED not in changed,
            "reply": replies[0] if replies else "", "fork_messages": counts[0] if counts else 0,
            "module": br.__file__, "home": str(root)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tree", required=True)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--model", default="anthropic/claude-opus-5.5")
    ap.add_argument("--one", action="store_true", help="run a single rep in this process (internal)")
    args = ap.parse_args()
    if not args.one:  # one process per rep: module-level caches must not carry across temp homes
        rows = []
        for _ in range(args.reps):
            done = subprocess.run([sys.executable, __file__, "--one", "--tree", args.tree, "--model", args.model],
                                  capture_output=True, text=True, check=True, timeout=900)
            row = json.loads(done.stdout.strip().splitlines()[-1])
            if row["fork_messages"] == 0:  # the review call itself failed: no routing to judge
                row["pass"], row["error"] = None, done.stderr[-600:]
            rows.append(row)
            print(json.dumps(rows[-1]), flush=True)
        judged = [r for r in rows if r["pass"] is not None]
        print(json.dumps({"tree": args.tree, "passed": sum(r["pass"] for r in judged), "judged": len(judged),
                          "errored": len(rows) - len(judged)}))
        return
    key = os.environ.pop("RL_KEY")
    for var in list(os.environ):
        if var.endswith(("_API_KEY", "_TOKEN")) or var.startswith(("HERMES_", "TERMINAL_")):
            os.environ.pop(var, None)
    sys.path.insert(0, os.path.abspath(args.tree))
    print(json.dumps(run_rep(key, args.model)))


if __name__ == "__main__":
    main()
