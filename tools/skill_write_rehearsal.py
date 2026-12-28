"""Try a skill write on a scratch copy before asking the user to approve it (fork).

``unappliable_error`` runs the real ``skill_manage`` action handlers with every skill they touch copied
into a temporary directory, so an edit that would fail once approved fails now, for the same reason. The
real skills, the ledger and the usage records are not touched.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Optional, Sequence

from tools.skill_manager_batch import _op_shape_error
from tools.skill_manager_guards import _refusal

logger = logging.getLogger(__name__)


@dataclass
class _Rehearsal:
    root: Path
    copies: dict[Path, Path] = field(default_factory=dict)  # real path -> its scratch copy
    created: dict[str, Path] = field(default_factory=dict)  # name a later op may use -> real dir


_active: ContextVar[Optional[_Rehearsal]] = ContextVar("skill_write_rehearsal", default=None)


def rehearsing() -> bool:
    return _active.get() is not None


def write_dir(skill_dir: Path, creating: bool = False) -> Path:
    """Where the handlers write *skill_dir*: itself, or its scratch copy during a rehearsal."""
    if (run := _active.get()) is None:
        return skill_dir
    real = skill_dir.resolve()
    if creating:
        from tools.skill_manager_tool import _skills_dir  # health: allow PLC0415 -- it imports this module
        if not next(p for p in skill_dir.parents if p.exists()).is_dir():
            raise NotADirectoryError(f"{skill_dir.parent} is not a directory")
        run.created[skill_dir.name] = skill_dir
        if skill_dir.is_relative_to(root := _skills_dir()):
            run.created[skill_dir.relative_to(root).as_posix()] = skill_dir
    if real not in run.copies:
        copy = run.root / str(len(run.copies)) / skill_dir.name
        run.copies |= _copy_skill(real, copy)
    elif not (run.copies[real] / "SKILL.md").exists():  # the replay could no longer find the skill
        raise FileNotFoundError(f"an earlier operation removed the SKILL.md of '{skill_dir.name}'")
    return run.copies[real]


def created_dir(name: str) -> Optional[Path]:
    """The real directory of the skill an earlier op of this rehearsal created as *name*."""
    run = _active.get()
    return run.created.get(name) if run else None


def outside_scratch(target: Path) -> Optional[dict[str, Any]]:
    """Refusal when a rehearsed write would leave the scratch copy; None otherwise and outside rehearsals."""
    run = _active.get()
    if run is None or target.resolve().is_relative_to(run.root):
        return None
    return _refusal(f"'{target.name}' is a link to a file outside the skill.")


def _copy_skill(real: Path, copy: Path) -> dict[Path, Path]:
    """Copy *real*; returns real path -> copy. A link inside the skill points into the copy, and a SKILL.md
    linked from elsewhere (the one file written through such a link) links to a copy of that file, so no
    write reaches the original."""
    copies = {real: copy}
    copy.parent.mkdir(parents=True)
    if not real.is_dir():
        if real.exists():
            shutil.copy2(real, copy)
        return copies
    shutil.copytree(real, copy, symlinks=True)
    for folder, dirs, files in os.walk(copy):
        for link in (Path(folder, entry) for entry in (*dirs, *files)):
            if not link.is_symlink():
                continue
            goal = (real / link.relative_to(copy)).resolve()
            new_goal = copy / goal.relative_to(real) if goal.is_relative_to(real) else goal
            if link == copy / "SKILL.md" and new_goal == goal and goal.is_file():
                new_goal = copies[goal] = copy.with_name(f"linked-{copy.name}") / goal.name
                new_goal.parent.mkdir()
                shutil.copy2(goal, new_goal)
            link.unlink()
            link.symlink_to(new_goal)
    return copies


def unappliable_error(ops: Sequence[dict]) -> Optional[dict[str, Any]]:
    """The error result that applying *ops* (each with its own name) would end in; None when they apply."""
    with tempfile.TemporaryDirectory(prefix="skill_rehearsal_", ignore_cleanup_errors=True) as tmp:
        run = _Rehearsal(Path(tmp).resolve())
        token = _active.set(run)
        try:
            for i, op in enumerate(ops):
                if (failed := _rehearse_op(op)) is None:
                    continue
                where = f"operations[{i}] ({op['action']} on '{op['name']}'): " if len(ops) > 1 else ""
                why = str(failed.get("error") or "unknown error").rstrip(".")
                for real, copy in run.copies.items():
                    why = why.replace(str(copy), str(real))
                return {**failed, "error": f"{where}{why}. Nothing was staged and the user was not asked: fix "
                                           "the edit and send it again."}
            return None
        finally:
            _active.reset(token)


def _rehearse_op(op: dict) -> Optional[dict[str, Any]]:
    from tools import skill_manager_tool as _smt  # health: allow PLC0415 -- it imports this module
    action, name = op["action"], op["name"]
    args = {key: op.get(key) for key in ("content", "category", "file_path", "file_content", "old_string",
                                         "new_string", "absorbed_into")}
    if err := _op_shape_error(action, args) or _smt._validate_name(name if action == "create" else Path(name).name):
        return _refusal(err)
    try:
        result = _smt._ACTION_HANDLERS[action]({"name": name, "replace_all": op.get("replace_all", False), **args})
    except Exception as exc:  # what raises here raises on the replay too
        logger.info("rehearsing %s on %s raised", action, name, exc_info=True)
        return _refusal(f"{type(exc).__name__}: {exc}")
    if isinstance(result, str):
        result = json.loads(result)
    return None if result.get("success") else result
