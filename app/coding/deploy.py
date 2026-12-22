"""Shipping Aura's code: GitHub's main is protected, so every change lands there through a pull request first.

Two changes ship this way. Aura's own pull requests: Claude merges one once she approves and CI passed, and
``watch_main`` queues the deploy of GitHub's main once CI passed on that commit too. A reviewed coding
job's approved commit: the worker fetches it into the live repo, checks it fast-forwards ``main`` and runs
the full suite on that exact commit as aura-coder, then hands off; the unit lands it through a pull request.

A deploy waits queued on disk (``RUNS_DIR/<task>``). One launcher, ``next_deploy``, run by the reconciler's
``watch_main`` every minute and by the hand-off, starts the detached root unit (``ops/coding_deploy.py``) of the
next queued run, only when no deploy unit runs, nothing holds the code-reload lock and no user task is active.
The unit first checks that the run still applies (GitHub's main is not live yet, or a reviewed job's base is still the
live main), then blocks a change whose readiness-hashed host files or Claude Code pin are not installed on the host,
then does its slow work (a reviewed run's land and CI wait, the venv of the head's lock files when they changed, and
a copy of OpenClaw's dist when its patches changed), then holds the code-reload lock, replays the running workflows
on the head's code, refuses mirrors edited by hand and, holding the host canary lock from right before the strict
idle count until the units started, stops the affected units, the API first with a second count; it points the live
venv link at the new venv, fast-forwards the live ``main`` to GitHub's, reconciles the mirrors in full, applies
OpenClaw's model policy and dist patches when they changed and starts the units again, then checks health, readiness
(like with like: only a check that passed before can fail it) and a canary.
Before the units stop, it brings rmp_db to the head's schema with the head's migrations (``app.db.migrate``), under the
lock, after the final idle count; a migration that cannot run now makes the run wait, and one that fails is an error
before the change. When the head adds or edits revision files this run has not applied, the run waits, before it takes
the lock and before it builds or copies a venv, out the backup window, for a backup newer than 28 h without problems,
and, for a data revision, for one newer than 4 h; a head that only deletes revision files waits for none of these. An
approved change of Aura's that touches the revisions or the tools that apply and judge them is blocked before it lands.
Every result but deployed and rolled_back, which have their own sentence, says where a step of this run moved rmp_db.
It never installs a unit file; the result names the changed ones. On failure it reverts the live ``main`` the same
way at once, the tree first and the venv after, then OpenClaw's dist and policy, lands the revert on GitHub as a pull
request of its own whatever that window did, then checks health again. Each phase is written to the run's state as
it happens, so a killed unit's run resumes from its phase. It records the result under the code-reload lock: Kirill's
note for Aura's own first, retried, then the event; a reviewed job's workflow then replies on the new code.
"""
from __future__ import annotations

import ast
import asyncio
import fcntl
import filecmp
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import asdict
from datetime import datetime, time as clock_time, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union

from app.coding import deploy_checks, github, venvs, verify, workspace
from app.coding.units import CLAUDE_BIN, CODE_ROOT, CODER_USER, JOBS_DIR, MANAGED_SETTINGS, RUNS_DIR
from app.config import OPENCLAW_HOME, _read_settings_file
from app.db import revision_kind
from app.production import backup_manifest, coding_readiness

logger = logging.getLogger(__name__)

LIVE_REPO = Path(OPENCLAW_HOME) / "rmp"
BUNDLES_DIR = CODE_ROOT / "bundles"
CODE_RELOAD_LOCK = Path("/run/rmp-code-reload.lock")
# The host canary lock, which ops/canary.sh and ops/canary_slack_memory.sh hold while their task runs. The forward
# switch holds it from right before the final idle count until the units started, so no canary task runs across the
# switch; it waits for it as long as an hourly canary that started before the deploy took the code-reload lock polls
# its task.
CANARY_LOCK = Path("/run/rmp-canary.lock")
CANARY_LOCK_WAIT_SEC = 420
# How long a run waits before a launcher pass that finds Aura busy launches it to record ``postponed``.
IDLE_WAIT_SEC = 2 * 3600
# How long a deploy unit waits for the code-reload lock before it ends, leaving its run queued, and how often it tries.
LOCK_WAIT_SEC = 300
LOCK_POLL_SEC = 5
DEPLOY_UNIT_MAX_SEC = 3 * 3600
# The unit starts the change only while this much of its time is left: the window, the checks and a rollback.
APPLY_RESERVE_SEC = 90 * 60
# The run's phases from ``applying`` on: the host may be mid-change, so such a run is resumed, never started over.
CHANGING = ("applying", "merged", "restarted", "reverting")
# Errors before the change a run survives: the last of them ends it ``failed``.
MAX_ATTEMPTS = 3
# The replay of the running workflows on the head's code, then on the live code, each at most this long.
REPLAY_TIMEOUT_SEC = 300
# The replay's error for a running workflow whose type the head no longer registers.
UNREGISTERED = "type not registered at head"
# The step that brings rmp_db to the head's schema before the change (``_migrate``) runs the head's own wrapper,
# app/db/migrate.py, at most this long. A head that has ``MIGRATIONS_ENV`` has the wrapper; ``MIGRATE_NOT_NOW`` is its
# exit code when it may not write now (a ``pg_dump``, the backup window, another run), which the deploy waits out.
MIGRATE_TIMEOUT_SEC = 1800
MIGRATIONS_ENV = "app/db/migrations/env.py"
MIGRATE_NOT_NOW = 75
# The wrapper's lines a run's position of rmp_db is read from (``_step_answer``): the database's state with its revision
# or ``none``, each revision as it commits (or the baseline's stamp), and last the result as JSON.
MIGRATE_STATE = re.compile(r"^migrate: state (\S+) (\S+)(?: \(under the lock\))?\n", re.MULTILINE)
MIGRATE_COMMITTED = re.compile(r"^migrate: committed (\S+) \((?:stamp|(\d+(?:\.\d+)?) s)\)$", re.MULTILINE)
MIGRATE_RESULT = "migrate-result: "
# A head that adds or edits a file here has a revision for the step to write, unless this run's steps wrote it already.
REVISIONS = "app/db/migrations/versions/"
# When the nightly backup runs; the step writes nothing meanwhile.
BACKUP_WINDOW_UTC = (clock_time(3, 0), clock_time(3, 45))
# How old the newest backup may be before the lock for a head with revisions to write, and for one with a data revision
# among them (``_write_wait``): two hours inside the 30 h and 6 h the step itself asks for. Between this check and the
# step lie the venv build, the copies of the web backends' venv and of OpenClaw's dist, the wait for the code-reload
# lock, the readiness baseline, the replays and the wait for the canary lock: the step starts at most
# DEPLOY_UNIT_MAX_SEC - APPLY_RESERVE_SEC + CANARY_LOCK_WAIT_SEC (97 min) after its unit did.
BACKUP_PRECHECK_MAX_AGE_H = 28
DATA_PRECHECK_MAX_AGE_H = 4
# The revisions and the tools that apply and judge them, which no approved change of Aura's may touch
# (``_schema_files``), and the runbook that says how a schema change ships and how a wait for a backup ends.
SCHEMA_SOURCES = ("app/db/migrations", "app/db/migrate.py", "app/db/revision_kind.py", "app/db/fingerprint.py",
                  "app/db/fingerprint.sql")
SCHEMA_RUNBOOK = "docs/runbooks/schema-migrations.md"
# (path or directory prefix, services restarted when it changes); docs, tests and ops restart nothing.
SERVICE_PATHS = (
    ("app/", ("rmp-api", "rmp-worker")),
    ("worker.py", ("rmp-api", "rmp-worker")),
    ("requirements.txt", ("rmp-api", "rmp-worker")),
    ("requirements-dev.txt", ("rmp-api", "rmp-worker")),
    ("plugins/", ("openclaw-gateway",)),
    ("patch_openclaw.sh", ("openclaw-gateway",)),
    ("ops/openclaw_patch_audit.py", ("openclaw-gateway",)),
    ("web-stack/", ("aura-web-backends",)),
)
# RMP's venvs, one per lock, under the venvs root (``venvs.VENVS_ROOT``); the live checkout's ``venv`` links to one.
VENV_KIND = "rmp"
# Repo directories with a live copy elsewhere on the host.
PLUGINS_MIRROR = Path(OPENCLAW_HOME) / "plugins"
WEB_STACK_MIRROR = Path(OPENCLAW_HOME) / "web-stack"
CURSOR_RULES_MIRROR = Path("/root/.cursor/rules")
# The web backends' venv, untracked in their mirror, and the requirements installed into it in place when they change.
WEB_VENV = WEB_STACK_MIRROR / "backends" / ".venv"
WEB_REQUIREMENTS = "web-stack/backends/requirements.txt"
# OpenClaw's side of a change, run in the window once the tree moved, and again (or undone) by a revert: the model
# policy, which the gateway reads from openclaw.json live, and the patches of OpenClaw's dist, which the gateway loads at
# its start. The dist is the one patch_openclaw.sh patches; a run copies it first, and its revert restores that copy.
POLICY_SOURCE = "app/llm/model_policy.py"
POLICY_COMMAND = ("import json; from app.llm.model_policy import apply_openclaw_policy; "
                  "print(json.dumps(apply_openclaw_policy()['changed']))")
POLICY_TIMEOUT_SEC = 300
PATCH_SOURCES = ("patch_openclaw.sh", "ops/openclaw_patch_audit.py")
OPENCLAW_DIST = Path(os.environ.get("OPENCLAW_DIST_DIR", "/usr/lib/node_modules/openclaw/dist"))
PATCH_TIMEOUT_SEC = 900
AUDIT_TIMEOUT_SEC = 300
MIRRORS = (
    ("plugins/", PLUGINS_MIRROR),
    ("web-stack/", WEB_STACK_MIRROR),
    (".cursor/rules/", CURSOR_RULES_MIRROR),
)
# The tracked unit files and where systemd reads them. No deploy writes there: an operator installs them.
UNIT_DIR = "ops/systemd/"
UNIT_TARGET = Path("/etc/systemd/system")
UNIT_SUFFIXES = (".service", ".timer", ".path", ".socket")
# The units of this host that are RMP's, by name; an installed one the repo does not track is host-only.
RMP_UNIT_PREFIXES = ("rmp-", "aura-", "openclaw-", "temporal.", "temporal-")
# Marks a tracked unit file with no installed copy, and one whose installed path is not a regular file: a symlink, such
# as a mask's link to /dev/null, anything else that no install writes over, or a path in a <unit>.d/ that is a symlink
# or no directory.
MISSING = " (missing)"
NOT_REGULAR = " (not a regular file)"
# The readiness-hashed host files, as (repo copy, installed copy). Rule 18 installs a changed one before its merge; a
# deploy whose head changes one waits, blocked, until the installed copy holds the head's bytes.
HOST_INSTALLED = (
    ("ops/claude_host/managed-settings.json", coding_readiness.HOST_POLICY),
    ("ops/aura_github.sh", coding_readiness.GITHUB_WRAPPER),
    ("ops/aura_coder/managed-settings.json", MANAGED_SETTINGS),
)
# Where the Claude Code pin is set: these keys of DEFAULT_CODING, unless settings.json's own ``coding`` sets them.
CLAUDE_PIN_SOURCE = "app/config.py"
CLAUDE_PIN_DICT = "DEFAULT_CODING"
CLAUDE_PIN_KEYS = ("claude_version", "claude_sha256")
# The methods that change a dict in place: one called on DEFAULT_CODING makes its pin unreadable.
DICT_MUTATORS = ("update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__", "__ior__")


class Interrupted(BaseException):
    """The deploy unit was told to stop (``SIGTERM``). A ``BaseException``, so no ``except Exception`` of the deploy
    swallows it: it passes through the switch window, which starts the units it stopped, to the unit's ``main``."""


def restarts_for(paths: Iterable[str]) -> List[str]:
    """The services a deploy restarts: the API and worker for app code, the gateway for plugins, the web backends for
    the web stack. A unit file restarts nothing: the deploy never installs one."""
    services = set()
    for path in paths:
        for prefix, units in SERVICE_PATHS:
            if path == prefix or (prefix.endswith("/") and path.startswith(prefix)):
                services.update(units)
    return sorted(services)


def _git(repo: Path, *args: str, env: Optional[Dict[str, str]] = None) -> str:
    return workspace.git(*args, cwd=repo, env=env)


def _git_bytes(repo: Path, *args: str, stdin: bytes = b"") -> bytes:
    """``_git`` with bytes in and out; it fails as ``workspace.git`` does, after 900 s at most and with git's reason."""
    run = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, input=stdin, capture_output=True,
                         timeout=900)
    if run.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {run.stderr.decode(errors='replace').strip()[-400:]}")
    return run.stdout


def changes(repo: Path, old: str, new: str) -> List[Tuple[str, str]]:
    out = _git(repo, "diff", "--name-status", "--no-renames", old, new)
    return [tuple(line.split("\t", 1)) for line in out.splitlines()]


def tracked_files(repo: Path, commit: str, prefix: str) -> List[Tuple[str, str, str]]:
    """Every file under ``prefix`` at ``commit`` as (mode, blob, path), from one ``ls-tree``."""
    files = []
    for entry in _git(repo, "ls-tree", "-r", "-z", commit, "--", prefix).split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split()
            files.append((mode, blob, path))
    return files


def blob_ids(repo: Path, files: List[Path]) -> List[str]:
    """The blob id of each file's bytes as they are (no filters), from one ``hash-object``."""
    if not files:
        return []
    return _git_bytes(repo, "hash-object", "--no-filters", "--stdin-paths",
                      stdin=b"".join(os.fsencode(path) + b"\n" for path in files)).decode().split()


def drifted(repo: Path, old: str, prefix: str, target: Path) -> List[str]:
    """Tracked files of a mirror whose live copy matches no committed version: someone edited the live copy.

    A live copy that is missing or merely behind (an earlier committed version) is not drift; the reconcile writes it.
    """
    files = [(blob, path, target / path[len(prefix):]) for _, blob, path in tracked_files(repo, old, prefix)]
    present = [(blob, path, live) for blob, path, live in files if live.is_file()]
    found = []
    for (blob, path, _), now in zip(present, blob_ids(repo, [live for _, _, live in present])):
        if now != blob and now not in _git(repo, "log", "--format=", "--raw", "--no-abbrev", old, "--", path).split():
            found.append(path)
    return found


def _live_mode(mode: str) -> int:
    """The permission bits of a live copy of a file committed with ``mode``."""
    return 0o755 if mode == "100755" else 0o644


def _out_of_date(repo: Path, commit: str, prefix: str, target: Path) -> List[Tuple[str, str, str, Path]]:
    """Tracked files under ``prefix`` at ``commit`` whose live copy under ``target`` is missing or has other bytes or
    permission bits, as (mode, blob, path, live copy)."""
    files = [(mode, blob, path, target / path[len(prefix):])
             for mode, blob, path in tracked_files(repo, commit, prefix)]
    present = [dest for _, _, _, dest in files if dest.is_file()]
    current = dict(zip(present, blob_ids(repo, present)))
    return [(mode, blob, path, dest) for mode, blob, path, dest in files
            if current.get(dest) != blob or stat.S_IMODE(dest.stat().st_mode) != _live_mode(mode)]


def reconcile(repo: Path, commit: str, changed: List[Tuple[str, str]], prefix: str, target: Path) -> List[str]:
    """Make the mirror of ``prefix`` match ``commit``: delete the live copy of each file the range deleted, then write
    every tracked file whose live copy is missing or has other bytes or permission bits. Files the commit does not track
    are never touched. The repo paths deleted or written."""
    done = []
    for status, path in changed:
        if status == "D" and path.startswith(prefix):
            (target / path[len(prefix):]).unlink(missing_ok=True)
            done.append(path)
    for mode, blob, path, dest in _out_of_date(repo, commit, prefix, target):
        data = _git_bytes(repo, "cat-file", "blob", blob)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.aura-deploy")
        tmp.write_bytes(data)
        os.chmod(tmp, _live_mode(mode))
        os.replace(tmp, dest)
        done.append(path)
    return done


def is_unit_file(name: str) -> bool:
    """Whether ``name``, relative to a unit directory, is a unit file: a unit, or a ``.conf`` drop-in in a unit's
    ``<unit>.d/`` directory."""
    parts = name.split("/")
    if len(parts) == 1:
        return name.endswith(UNIT_SUFFIXES)
    return (len(parts) == 2 and parts[0].endswith(tuple(f"{suffix}.d" for suffix in UNIT_SUFFIXES))
            and parts[1].endswith(".conf"))


def _installed_rmp_unit_files(target: Path) -> List[str]:
    """RMP's unit files installed in ``target``, by name relative to it: its units' regular files there, and the
    ``.conf`` files in their ``<unit>.d/`` directories. Symlinks, ``*.wants/`` links and other units are not."""
    names = []
    with os.scandir(target) as entries:
        for entry in entries:
            if entry.is_symlink() or not entry.name.startswith(RMP_UNIT_PREFIXES):
                continue
            if entry.is_file():
                names.append(entry.name)
            elif entry.is_dir():
                with os.scandir(entry.path) as inside:
                    names += [f"{entry.name}/{item.name}" for item in inside if item.is_file(follow_symlinks=False)]
    return sorted(name for name in names if is_unit_file(name))


def _not_regular(path: Path, target: Path) -> bool:
    """Whether the installed path ``path`` under ``target`` is there but is not a regular file, or lies in a
    ``<unit>.d/`` that is there but is a symlink or no directory. Nothing is read or written through such a path."""
    directory = path.parent
    if directory != target and os.path.lexists(directory) and (directory.is_symlink() or not directory.is_dir()):
        return True
    return os.path.lexists(path) and (path.is_symlink() or not path.is_file())


def unit_drift(repo: Path, commit: str, target: Path) -> Dict[str, List[str]]:
    """How the unit files installed in ``target`` differ from ``commit``'s, by name relative to both: ``units``, the
    tracked unit files whose installed copy is missing (marked ``MISSING``), is not a regular file or lies in a
    ``<unit>.d/`` that is not a real directory (marked ``NOT_REGULAR``, and never read through a symlink) or has other
    bytes; ``host_only_units``, RMP's unit files installed there that ``commit`` does not track."""
    tracked = {path[len(UNIT_DIR):]: blob for _, blob, path in tracked_files(repo, commit, UNIT_DIR)
               if is_unit_file(path[len(UNIT_DIR):])}
    names = sorted(tracked)
    other = {name for name in names if _not_regular(target / name, target)}
    present = [name for name in names if name not in other and (target / name).is_file()]
    current = dict(zip(present, blob_ids(repo, [target / name for name in present])))
    units = [f"{name}{NOT_REGULAR}" if name in other else name if name in current else f"{name}{MISSING}"
             for name in names if current.get(name) != tracked[name]]
    host_only = [name for name in _installed_rmp_unit_files(target) if name not in tracked]
    return {"units": units, "host_only_units": host_only}


def host_file_drift(repo: Path, commit: str = "HEAD") -> Dict[str, List[str]]:
    """What this host's files differ from ``commit`` in, by name only: ``unit_drift`` under ``UNIT_TARGET``, and
    ``mirrors``, the tracked mirror files whose live copy is missing or has other bytes or permission bits. The next
    deploy writes the mirror files; ``ops/install_units.py`` installs the unit files."""
    drift = unit_drift(repo, commit, UNIT_TARGET)
    drift["mirrors"] = [path for prefix, target in MIRRORS
                        for _, _, path, _ in _out_of_date(repo, commit, prefix, target)]
    return drift


def _may_change_pin_dict(node: ast.AST, assignments: Set[int]) -> bool:
    """Whether ``node`` may change ``DEFAULT_CODING`` other than as one of its module-level assignments
    (``assignments``, the ids of their targets): another binding of the name, an item assigned or deleted, a method
    that changes a dict in place, or an import of the name."""
    def pin_dict(name: ast.AST) -> bool:
        return isinstance(name, ast.Name) and name.id == CLAUDE_PIN_DICT

    if isinstance(node, ast.Name):
        return pin_dict(node) and not isinstance(node.ctx, ast.Load) and id(node) not in assignments
    if isinstance(node, ast.Subscript):
        return pin_dict(node.value) and not isinstance(node.ctx, ast.Load)
    if isinstance(node, ast.Attribute):
        return pin_dict(node.value) and node.attr in DICT_MUTATORS
    if isinstance(node, ast.alias):
        return CLAUDE_PIN_DICT in (node.name, node.asname)
    return False


def _default_pin(live: Path, commit: str) -> Optional[Dict[str, Any]]:
    """The Claude Code pin in ``commit``'s ``DEFAULT_CODING`` (``CLAUDE_PIN_KEYS``), read from its ``app/config.py``
    with ``ast`` as Python leaves it at import: the last module-level ``DEFAULT_CODING = {...}``. The commit's code is
    never imported. None when it cannot be read that way: no such file, one that does not parse, a last module-level
    assignment that is not a dict literal or spreads another dict into it, no literal string ``claude_version`` in it,
    or one of these forms that may change ``DEFAULT_CODING``: another binding of the name (inside a block or a
    function, an augmented assignment, a ``del``, an import), an item assigned or deleted, or a method that changes a
    dict called on the name itself. Changes through another name are not seen: an alias of the dict, or a call that
    changes the dict it is given."""
    try:
        module = ast.parse(_git_bytes(live, "show", f"{commit}:{CLAUDE_PIN_SOURCE}"))
        last, assignments = None, set()
        for node in module.body:
            targets = (node.targets if isinstance(node, ast.Assign) else
                       [node.target] if isinstance(node, ast.AnnAssign) else [])
            if any(isinstance(target, ast.Name) and target.id == CLAUDE_PIN_DICT for target in targets):
                assignments.update(id(target) for target in targets)
                last = node.value if node.value is not None else last
        if any(_may_change_pin_dict(node, assignments) for node in ast.walk(module)):
            return None
        if not isinstance(last, ast.Dict) or None in last.keys:
            return None
        pin = {key.value: ast.literal_eval(value) for key, value in zip(last.keys, last.values)
               if isinstance(key, ast.Constant) and key.value in CLAUDE_PIN_KEYS}
        return pin if isinstance(pin.get("claude_version"), str) else None
    except Exception:
        return None


def claude_pin(live: Path, commit: str, own: Dict[str, Any]) -> Optional[Tuple[Any, ...]]:
    """The effective Claude Code pin at ``commit``, (version, sha256): each key settings.json's own ``coding`` (``own``)
    sets, else ``commit``'s ``DEFAULT_CODING``, as ``app.config.load_settings`` merges them. None when a key ``own``
    does not set cannot be read from ``commit`` (``_default_pin``)."""
    if all(key in own for key in CLAUDE_PIN_KEYS):
        return tuple(own[key] for key in CLAUDE_PIN_KEYS)
    default = _default_pin(live, commit)
    if default is None:
        return None
    return tuple(own[key] if key in own else default.get(key) for key in CLAUDE_PIN_KEYS)


def install_gaps(live: Path, old: str, head: str, changed: List[Tuple[str, str]], host: "Host", *,
                 log: Callable[[str], None] = logger.info) -> List[str]:
    """What must be installed on this host before ``head`` deploys over ``old`` (rule 18), by name; empty when nothing.

    A readiness-hashed host file whose repo copy the range changes (``changed``) must be installed with the head's
    bytes (a copy the head deletes has nothing to install), and when the range moves the effective Claude Code pin, the
    installed binary must be the head's version with the head's sha256; a pin without a sha256 is checked by its
    version alone, as readiness only warns there. A head pin that cannot be read is logged and is no gap: readiness
    checks it after the deploy. The deploy installs none of them."""
    paths = {path for status, path in changed if status != "D"}
    gaps = []
    for source, installed in HOST_INSTALLED:
        if source in paths and host.installed_sha256(installed) != hashlib.sha256(
                _git_bytes(live, "show", f"{head}:{source}")).hexdigest():
            gaps.append(f"{source} as {installed}")
    if CLAUDE_PIN_SOURCE in paths:
        own = host.coding_settings()
        pin = claude_pin(live, head, own)
        if pin is None:
            log("the Claude Code pin at head could not be read; readiness checks it after the deploy")
        elif pin != claude_pin(live, old, own):
            version, sha256 = host.installed_claude()
            if version != pin[0] or (pin[1] and sha256 != pin[1]):
                gaps.append(f"Claude Code {pin[0]}{f' (sha256 {pin[1]})' if pin[1] else ''} as {CLAUDE_BIN}")
    return gaps


def fetch_approved(job: workspace.Job, head: str, *, live: Path = LIVE_REPO) -> Dict[str, Any]:
    """Bring the approved commit into the live repo; ``needs_rebase`` when it no longer fast-forwards ``main``."""
    _git(live, "fetch", "--quiet", "--no-tags", job.review, f"+{head}:refs/aura/{job.task_id}")
    main = _git(live, "rev-parse", "refs/heads/main").strip()
    try:
        _git(live, "merge-base", "--is-ancestor", main, head)
    except RuntimeError:
        return {"status": "needs_rebase", "main": main}
    return {"status": "ready", "old": main}


def refresh_base(job: workspace.Job, *, live: Path = LIVE_REPO) -> workspace.Job:
    """Give a job today's ``main`` to rebase onto: a bundle aura-coder can read, and the review repository's new base.

    The bundle lives in a root-owned directory, never in the checkout, where a planted symlink could redirect the write.
    """
    main = _git(live, "rev-parse", "refs/heads/main").strip()
    folder = BUNDLES_DIR / job.task_id
    folder.mkdir(parents=True, exist_ok=True)
    for path in (BUNDLES_DIR, folder):
        os.chmod(path, 0o755)
    bundle = folder / "main.bundle"
    _git(live, "bundle", "create", "-q", str(bundle), "refs/heads/main")
    os.chmod(bundle, 0o644)
    workspace.git("--git-dir", job.review, "fetch", "--quiet", "--no-tags", str(live), "+refs/heads/main:refs/aura/base")
    updated = workspace.Job(**{**asdict(job), "base": main})
    workspace.job_file(job.task_id).write_text(json.dumps(asdict(updated), indent=2) + "\n")
    return updated


def exact_commit_suite(job: workspace.Job, head: str, cfg: Dict[str, Any], *, owner: Optional[str] = CODER_USER) -> Dict[str, Any]:
    """The full suite on a clean checkout of exactly the approved commit, as aura-coder in hardened units."""
    checkout = JOBS_DIR / f"{job.task_id}-deploy"
    shutil.rmtree(checkout, ignore_errors=True)
    workspace.git("clone", "--quiet", "--no-hardlinks", "--no-checkout", job.review, str(checkout))
    workspace.git("checkout", "--quiet", "--detach", head, cwd=checkout)
    (checkout / ".aura").mkdir()
    if owner:
        workspace._chown_tree(checkout, owner)
    os.chmod(checkout, 0o700)
    exact = workspace.Job(**{**asdict(job), "checkout": str(checkout)})
    try:
        return verify.run_tests(exact, cfg, attempt="deploy")
    finally:
        shutil.rmtree(checkout, ignore_errors=True)


def spec_file(task_id: str) -> Path:
    return RUNS_DIR / task_id / "deploy.json"


def state_file(task_id: str) -> Path:
    """The run's state. While it exists the run has work to do; the unit removes it once it records the result."""
    return RUNS_DIR / task_id / "deploy-state.json"


def stopped_file(task_id: str) -> Path:
    """The units a switch window holds stopped, one name per line; it exists only while they are stopped."""
    return RUNS_DIR / task_id / "stopped-units"


def stop_post_command(run_dir: Path) -> str:
    """The deploy unit's ``ExecStopPost=``, run after every end of the unit, a kill included: start the units its
    window listed as stopped. The run's literal path (no ``$``, which systemd would expand) and ``systemctl`` by bare
    name; after a normal end the list is gone and it does nothing, and it never fails the unit."""
    listed = run_dir / "stopped-units"
    return f"/bin/sh -c 'test -s {listed} && xargs -r systemctl start --no-block < {listed}; exit 0'"


def run_exists(task_id: str) -> bool:
    """Whether the task's deploy run has work to do: queued, waiting, or killed and not yet resumed."""
    return state_file(task_id).exists()


def write_json(path: Path, data: Dict[str, Any]) -> None:
    """Replace ``path`` atomically: a temporary file in its directory, flushed to disk, then renamed over it."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps(data, indent=2) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def migrate_out(task_id: str) -> Path:
    """What the run's last migration step printed, written as it runs, so it survives any kill of the step or of the
    unit; it stays until a new run of the task is queued."""
    return RUNS_DIR / task_id / "migrate.out"


def _schema_parts(schema: Any) -> Dict[str, Any]:
    """The well-formed parts of ``schema`` in the shape of the wrapper's result: ``state``, ``from``, ``to`` and
    ``error``, each a string or None; ``applied``, its ``[revision, seconds]`` pairs; ``drift``, its lines."""
    schema = schema if isinstance(schema, dict) else {}
    applied, drift = schema.get("applied"), schema.get("drift")
    return {**{key: schema[key] if _text(schema.get(key)) else None for key in ("state", "from", "to", "error")},
            "applied": [pair for pair in applied if isinstance(pair, list) and len(pair) == 2 and _text(pair[0])
                        and isinstance(pair[1], (int, float)) and 0 <= pair[1] <= MIGRATE_TIMEOUT_SEC]
            if isinstance(applied, list) else [],
            "drift": [line for line in drift if _text(line)] if isinstance(drift, list) else []}


def _migrate_result(line: str) -> Optional[Dict[str, Any]]:
    """The wrapper's result in its ``migrate-result:`` line; None when the line is not one JSON object of its shape."""
    try:
        result = json.loads(line.removeprefix(MIGRATE_RESULT))
    except (ValueError, RecursionError):
        return None
    if not isinstance(result, dict) or not {"from", "to", "applied", "drift", "error"} <= result.keys():
        return None
    parts = _schema_parts(result)
    return parts if all(result.get(key) == part for key, part in parts.items()) else None


def _step_answer(text: str, error: Optional[str], log: Optional[Callable[[str], None]]) -> Dict[str, Any]:
    """What one step's output ``text`` says of rmp_db: the wrapper's result when it reads. Otherwise (a kill cut its
    line off, or a later wrapper prints another shape; one ``log`` line names it) what the ``migrate: state`` and
    ``migrate: committed`` lines say, without ``drift``, and with ``error`` only when it is given."""
    states = [(state, None if revision == "none" else revision) for state, revision in MIGRATE_STATE.findall(text)]
    state = states[-1][0] if states else None
    line = next((line for line in reversed(text.splitlines()) if line.startswith(MIGRATE_RESULT)), None)
    result = _migrate_result(line) if line else None
    if result:
        return {**result, "state": result["state"] or state}
    if line and log:
        log(f"ignored a result line of the migration step that does not read: {line[:100]}")
    start, committed = states[0][1] if states else None, MIGRATE_COMMITTED.findall(text)
    return {"state": state, "from": start, "to": committed[-1][0] if committed else start,
            "applied": [[revision, float(seconds)] for revision, seconds in committed if seconds],
            **({"error": error} if error else {})}


def _fold(schema: Any, text: str, error: Optional[str] = None,
          log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """The run's position of rmp_db: ``schema``, the saved one, with what a step's output ``text`` says
    (``_step_answer``) folded in. The text comes from the head's wrapper and this reader is the live tree's, so no
    line is trusted and nothing here raises.

    The first known ``from`` is kept and no null replaces a known ``to``, so neither a step that finds the database at
    head nor one that fails before its state line erases a move; ``state``, ``drift`` and ``error`` are the newest
    said, a result's null error included; each revision counts once, so folding a text again changes nothing."""
    saved, step = _schema_parts(schema), _step_answer(text, error, log)
    applied = dict(saved["applied"])
    for revision, seconds in step["applied"]:
        applied.setdefault(revision, seconds)
    return {"state": step["state"] or saved["state"], "from": saved["from"] or step["from"],
            "to": step["to"] or saved["to"], "applied": [[revision, seconds] for revision, seconds in applied.items()],
            "drift": step.get("drift", saved["drift"]), "error": step.get("error", saved["error"])}


def _position(task_id: str, run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Where this run's migration steps left rmp_db, read only: its saved ``schema`` with ``migrate.out`` folded in,
    which a launch that died without a word never did; None when no step ran. It never raises, since every ending of a
    run reads it: a file that cannot be read means no more than the saved ``schema`` is known."""
    saved, out = run.get("schema"), migrate_out(task_id)
    try:
        return _fold(saved, out.read_text(encoding="utf-8", errors="replace"), log=logger.warning)
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.warning("Reading %s failed, so only the run's saved schema position is known: %s", out, exc)
    return _schema_parts(saved) if isinstance(saved, dict) else None


def _moved(position: Optional[Dict[str, Any]]) -> Optional[Tuple[str, str]]:
    """``position``'s (from, to) when both are known and differ, else None."""
    start, end = (position["from"], position["to"]) if position else (None, None)
    return (start, end) if start and end and start != end else None


def schema_move(task_id: str, run: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The revisions (from, to) this run's migration steps moved rmp_db between; None when no move is known."""
    return _moved(_position(task_id, run))


def schema_note(task_id: str, run: Dict[str, Any]) -> str:
    """The sentence that names this run's schema move in a summary without one of its own; "" when none is known."""
    move = schema_move(task_id, run)
    if move is None:
        return ""
    return f" rmp_db moved from {move[0]} to {move[1]} during this run and stays there (ordering rule 17)."


def record_attempt(task_id: str, error: str) -> Optional[Dict[str, Any]]:
    """Count an error before the change (an exception or ``SIGTERM`` before ``applying``, when nothing on the host has
    changed but rmp_db, by a migration step): the attempt and its error go into the run's state, quietly, and the
    launcher relaunches the run through the gate. The ``MAX_ATTEMPTS``-th ends the run: its ``failed`` result, which
    names a move of rmp_db. None while the run is retried, or when it has no state."""
    path = state_file(task_id)
    run = _read_json(path)
    if run is None:
        return None
    attempt = run.get("attempt", 0) + 1
    # The launch is marked ended in the same write that counts it, so a kill right after cannot count it twice.
    write_json(path, {**run, "attempt": attempt, "last_error": error[:300],
                      "ended": run.get("started", run.get("launches", 0))})
    if attempt < MAX_ATTEMPTS:
        return None
    # A step that ran may have changed the database, also when it failed: a revision can commit part of what it does.
    position = _position(task_id, run)
    summary = (f"The deploy failed {attempt} times before changing {'anything' if position is None else 'the code'} "
               f"(last: {error[:300]}); main is unchanged.")
    move = _moved(position)
    if move:
        summary += f" rmp_db moved from {move[0]} to {move[1]} before the failure."
    if run.get("phase") == "landed":
        summary += " GitHub's main has the change; it goes live with GitHub's main."
    return {"status": "failed", "summary": summary}


def queue(spec: Dict[str, Any]) -> str:
    """Queue a deploy run, its spec and its state ``queued``, for the launcher; the run's unit name.

    A spec whose head is stored already is not written again, so a retried activity does not deploy twice; for
    GitHub's main, which the watcher queues again after a ``postponed`` result, that holds while its run is queued. A
    different head replaces a run still queued; a run past that is kept, and the call raises. The replacing run starts
    where the replaced one's migration steps left rmp_db: it keeps that run's ``schema`` and ``migrate.out``. Any other
    new run starts without the file, since the run that left it ended with a result that named the move.
    """
    task = spec["task_id"]
    path, state = spec_file(task), state_file(task)
    stored, run = _read_json(path), _read_json(state)
    if stored and stored.get("head") == spec["head"] and (run is not None or spec.get("source") != "github"):
        return f"aura-deploy-{task}"
    if run is not None and run.get("phase") != "queued":
        raise RuntimeError(f"a deploy of {task} is in progress")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if run is None:
        with suppress(OSError):
            migrate_out(task).unlink()
    write_json(path, spec)
    write_json(state, {"phase": "queued", "queued_at": datetime.now(timezone.utc).isoformat(), "attempt": 0,
                       "launches": 0, "started": 0, "escapes": 0,
                       **({"schema": run["schema"]} if run and run.get("schema") else {})})
    return f"aura-deploy-{task}"


def mark_started(task_id: str) -> bool:
    """The unit checks in, first thing on every launch: the run's ``started`` becomes its ``launches``. False when
    the run has no state: it was ended, or aborted by hand."""
    path = state_file(task_id)
    run = _read_json(path)
    if run is None:
        return False
    write_json(path, {**run, "started": run.get("launches", 0)})
    return True


def mark_ended(task_id: str) -> None:
    """The unit's launch returned (waiting, an attempt, an escape, a result): ``ended`` becomes ``started``. Nothing
    when the run has no state, as after its result. A launch that never gets here, killed or ended by an exception it
    did not catch, is counted by the next launch (``_deaths``)."""
    path = state_file(task_id)
    run = _read_json(path)
    if run is not None:
        write_json(path, {**run, "ended": run.get("started", run.get("launches", 0))})


def _deaths(run: Dict[str, Any]) -> Tuple[int, int, int]:
    """How the run's launches ended badly, as (launches that never checked in, attempts, escapes).

    A launch that checked in and never ended (``ended`` below ``started``; a missing ``ended`` reads as ``started``)
    died without a word: ``SIGKILL``, the OOM killer, the stop timeout's ``SIGKILL``, or an exception the unit did not
    catch. Until ``launch`` folds it into the state, it counts here as one more escape from ``applying`` on, and one
    more attempt before. A state from before ``started`` (batch 1's) counts every launch as checked in."""
    launches = run.get("launches", 0)
    started = run.get("started", launches)
    silent = run.get("ended", started) < started
    changing = run.get("phase") in CHANGING
    return (launches - started, run.get("attempt", 0) + int(silent and not changing),
            run.get("escapes", 0) + int(silent and changing))


def _dead(run: Dict[str, Any]) -> bool:
    """Whether the run's units keep dying: ``MAX_ATTEMPTS`` launches never checked in, ``MAX_ATTEMPTS`` attempts
    before the change, or ``MAX_ATTEMPTS`` escapes from ``applying`` on (``_deaths``). Only once no deploy unit is
    active: until a launched unit has ended, a launch may still check in or end. A third attempt the unit records
    itself ends the run, so only deaths without a word leave a state that dies by its attempts."""
    return max(_deaths(run)) >= MAX_ATTEMPTS


def queued_runs() -> List[Tuple[str, Dict[str, Any]]]:
    """The runs with work to do, as (task, state), in launch order: runs past ``landed``, to resume, then reviewed
    runs by when they were queued, then GitHub's main."""
    runs = []
    for path in RUNS_DIR.glob("*/deploy-state.json"):
        run = _read_json(path)
        if run is not None:
            runs.append((path.parent.name, run))
    return sorted(runs, key=lambda item: (item[1].get("phase") not in CHANGING, item[0] == MAIN,
                                          item[1].get("queued_at", "")))


def gate(host: "Host") -> Optional[Tuple[str, bool]]:
    """Why no deploy unit may start now and whether Aura is busy, or None when the gate is open: no deploy unit runs,
    nothing holds the code-reload lock and no user task is active, by the strict count. Only active user tasks make
    Aura busy; a count that fails closes the gate too, but usually means the database is down."""
    if host.deploy_units():
        return "a deploy unit is running", False
    if host.reload_lock_held():
        return "the code-reload lock is held", False
    try:
        active = host.active_user_tasks()
    except Exception as exc:
        return f"the idle count failed: {exc}", False
    if active > 0:
        return f"{active} active user task(s)", True
    return None


def launch(task: str, *, postpone: bool = False, live: Path) -> str:
    """Start the run's detached root unit, which outlives worker restarts, including its own; the unit started.

    The launch is counted in the run's state first; a failed start puts the state back, so the run stays queued. A
    run keeps one log: the launcher empties it before the run's first launch, and every launch appends to it. The
    unit never empties it itself: systemd opens the unit's output again for its ``ExecStopPost=``, which would wipe
    the log at the unit's end. Whatever ends the unit, its ``ExecStopPost=`` starts the units its window left stopped
    (``stop_post_command``). The unit runs on the venv the live link resolves to now, so its own imports never follow
    the link's switch, with one exception: at the first switch the resolved path is production's real venv directory
    itself, which the exchange renames, so the unit's later lazy imports come from the new venv. That is harmless,
    because the first lock pins production's own versions.
    """
    path, state = spec_file(task), state_file(task)
    run = json.loads(state.read_text())
    unit = f"aura-deploy-{task}"
    log = path.with_name("deploy.log")
    props = [f"RuntimeMaxSec={DEPLOY_UNIT_MAX_SEC}", f"StandardOutput=append:{log}", "StandardError=inherit",
             f"Environment=PYTHONPATH={live}", "EnvironmentFile=-/etc/rmp/rmp.env",
             "EnvironmentFile=-/etc/openclaw/openclaw.env", f"ExecStopPost={stop_post_command(path.parent)}"]
    argv = ["systemd-run", f"--unit={unit}", f"--working-directory={live}", "--collect", "--quiet",
            *[f"--property={prop}" for prop in props], "--",
            os.path.join(os.path.realpath(live / "venv"), "bin", "python"), str(live / "ops" / "coding_deploy.py"),
            str(path),
            *(["--postpone"] if postpone else [])]
    if not run.get("launches"):
        # A new run starts its log empty, 0600 even when an earlier run's unit created it (systemd makes it 0644).
        with open(log, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as empty:
            os.fchmod(empty.fileno(), 0o600)
    # A state from before ``started`` gets it here, in the write that counts the launch, so its later launches count;
    # a launch that died without a word after it checked in is folded in as an attempt or an escape (``_deaths``).
    started = run.get("started", run.get("launches", 0))
    _, attempt, escapes = _deaths(run)
    write_json(state, {**run, "launches": run.get("launches", 0) + 1, "started": started, "ended": started,
                       "attempt": attempt, "escapes": escapes})
    try:
        subprocess.run(argv, check=True, capture_output=True, timeout=60)
    except Exception:
        write_json(state, run)
        raise
    return unit


def next_deploy(host: "Host") -> Optional[str]:
    """The launcher: start the unit of the first queued run when the gate is open; the unit started, or None.

    It runs under ``RUNS_DIR/.launch.lock``, so the worker's hand-off and the API's reconciler never launch two units
    at once: when the other holds it, the reconciler's next pass launches. Dead runs (``_dead``) are skipped, and a
    dead run in a phase from ``applying`` on launches nothing at all: the host may be mid-change. A run still
    ``queued`` or ``landed`` ``IDLE_WAIT_SEC`` after it was queued is launched to record ``postponed``, only when Aura
    is busy; one waiting behind another deploy unit, the code-reload lock or a failed count waits on. A host without
    ``RUNS_DIR`` yet has no queued run: None.
    """
    if not RUNS_DIR.is_dir():
        return None
    fd = os.open(RUNS_DIR / ".launch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if host.deploy_units():
            return None
        runs = queued_runs()
        stuck = [task for task, run in runs if _dead(run) and run.get("phase") in CHANGING]
        if stuck:
            logger.debug("Nothing deploys while the run of %s is dead mid-change", stuck[0])
            return None
        runs = [(task, run) for task, run in runs if not _dead(run)]
        if not runs:
            return None
        task, run = runs[0]
        closed = gate(host)
        if closed is None:
            return launch(task, live=host.live)
        reason, busy = closed
        waited = datetime.now(timezone.utc) - datetime.fromisoformat(run["queued_at"])
        if busy and run["phase"] in ("queued", "landed") and waited.total_seconds() >= IDLE_WAIT_SEC:
            return launch(task, postpone=True, live=host.live)
        logger.debug("The deploy of %s waits: %s", task, reason)
        return None
    finally:
        os.close(fd)


def end_dead_runs(host: "Host") -> List[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
    """End the dead runs, under the launch lock and only while no deploy unit runs; (task, spec, result) for each
    to report, nothing when the lock is held or a unit runs.

    A dead run still ``queued`` or ``landed`` changed nothing but rmp_db, if a migration step of it ran: it ends
    ``failed`` (its unit ended before it started, or before it finished), with ``result.json`` written and its state
    removed. One in a phase from ``applying`` on may have left the host mid-change, and its state holds the only record
    of ``old``: it is kept, with ``dead_noted``, and reported ``stuck`` once; nothing else deploys until it is resumed
    by hand (specs/WP-09.md §0), and whoever does that removes its state. Either summary names a move of rmp_db."""
    if not RUNS_DIR.is_dir():
        return []
    fd = os.open(RUNS_DIR / ".launch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        if host.deploy_units():
            return []
        ended = []
        for task, run in queued_runs():
            if not _dead(run) or run.get("dead_noted"):
                continue
            spec = _read_json(spec_file(task)) or {}
            source, log = _source(task, spec), spec_file(task).with_name("deploy.log")
            if run.get("phase") in CHANGING:
                now = _git(host.live, "rev-parse", "refs/heads/main").strip()
                result = {"status": "stuck", "source": source, "head": spec.get("head"),
                          "summary": f"The deploy unit ended {MAX_ATTEMPTS} times in phase {run['phase']} with the "
                          f"live main at {now[:12]}, moved from {run['old'][:12]} and not verified (see {log}); "
                          "nothing else deploys until it is resumed by hand (specs/WP-09.md §0)."
                          + schema_note(task, run)}
                write_json(state_file(task), {**run, "dead_noted": True})
            else:
                how = "started" if _deaths(run)[0] >= MAX_ATTEMPTS else "finished"
                summary = (f"The deploy unit ended {MAX_ATTEMPTS} times before it {how} (see {log}), so nothing was "
                           "deployed; main is unchanged.")
                if run.get("phase") == "landed":
                    summary += " GitHub's main has the change; it goes live with GitHub's main."
                result = {"status": "failed", "source": source, "head": spec.get("head"), "ci": spec.get("ci"),
                          "summary": summary + schema_note(task, run)}
                write_json(spec_file(task).with_name("result.json"), result)
                state_file(task).unlink()
                drop_web_venv_copy(task)
                drop_dist_copy(task)
            logger.error("The deploy run of %s is dead: %s", task, result["summary"])
            ended.append((task, spec, result))
        return ended
    finally:
        os.close(fd)


def abort_run(task_id: str) -> str:
    """Abort a deploy run by hand, as root:
    ``cd /root/.openclaw/rmp && venv/bin/python -c 'from app.coding import deploy; print(deploy.abort_run("<task>"))'``.

    Under the launch lock, taken blocking so it waits out a launch, it stops the run's unit, then reads its phase. A
    run still ``queued`` or ``landed`` has changed nothing but rmp_db, if a migration step of it ran: it ends
    ``failed`` in ``result.json``, which names that move, and its state is removed; for GitHub's main, ``NOT_RETRIED``
    then keeps the watcher from queueing that head again. A run past ``landed`` keeps its state, and the next idle pass
    resumes it. What it did, in a sentence."""
    if not RUNS_DIR.is_dir():
        return f"There is no deploy run of {task_id}; nothing was done."
    fd = os.open(RUNS_DIR / ".launch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        before = _read_json(state_file(task_id))
        # A unit that is not loaded makes systemctl fail; there is nothing to stop then.
        subprocess.run(["systemctl", "stop", f"aura-deploy-{task_id}"], capture_output=True, timeout=300)
        run = _read_json(state_file(task_id))
        if run is None and before is not None:
            # The unit's own end on the stop's SIGTERM recorded a result (its last attempt).
            ended = _read_json(spec_file(task_id).with_name("result.json")) or {}
            return (f"Stopped aura-deploy-{task_id}; the stop ended the run: {ended.get('status')}: "
                    f"{ended.get('summary')}")
        if run is None:
            return f"The deploy of {task_id} has no run with work to do; nothing else was done."
        phase = run.get("phase")
        if phase in CHANGING:
            return (f"The deploy of {task_id} is in phase {phase}, past the change, so its state is kept; the next "
                    "idle pass resumes it.")
        spec = _read_json(spec_file(task_id)) or {}
        summary = "Aborted by hand; nothing was deployed; main is unchanged."
        if phase == "landed":
            summary += " GitHub's main has the change; it goes live with GitHub's main."
        write_json(spec_file(task_id).with_name("result.json"),
                   {"status": "failed", "source": _source(task_id, spec), "head": spec.get("head"),
                    "summary": summary + schema_note(task_id, run)})
        state_file(task_id).unlink()
        drop_web_venv_copy(task_id)
        drop_dist_copy(task_id)
        return f"Aborted the deploy of {task_id} in phase {phase}: it is recorded failed, and its state is removed."
    finally:
        os.close(fd)


def _source(task_id: str, spec: Dict[str, Any]) -> str:
    """Where the run's change comes from, also for a spec that cannot be read."""
    return spec.get("source") or ("github" if task_id == MAIN else "reviewed")


def hand_off(spec: Dict[str, Any], *, live: Path = LIVE_REPO) -> str:
    """Queue a reviewed job's deploy and launch the next run through the gate; the run's unit name.

    Once the run is queued, a launch that fails is logged, not raised: the run stays queued and the reconciler's next
    pass launches it. Raising would fail the activity while the queued run stays on disk.
    """
    unit = queue(spec)
    try:
        next_deploy(Host(live))
    except Exception as exc:
        logger.warning("Launching a deploy after queueing %s failed; the reconciler's next pass launches it: %s",
                       spec["task_id"], exc)
    return unit


MAIN = "main"
# A head whose deploy ended this way waits for a later commit instead of being tried again; one blocked until host
# files are installed (``needs_install``) is queued again once they are.
NOT_RETRIED = ("blocked", "failed", "rolled_back")
# Kirill's note is tried at once and again after each of these pauses while it is not delivered: about 2.5 minutes.
NOTE_RETRY_SEC = (30, 120)


def watch_main(host: Optional["Host"] = None) -> Optional[str]:
    """The reconciler's pass, every minute: queue GitHub's main once it moved past the live main and CI's test check
    passed on that commit, then launch the next queued run through the gate. The unit started, or None.

    The launcher runs even when GitHub's main cannot be read, so queued runs launch and postpone whatever GitHub
    does; that error is raised after it, for the reconciler's log."""
    host = host or Host()
    try:
        _queue_main(host)
    finally:
        started = next_deploy(host)
    return started


def _queue_main(host: "Host") -> None:
    """Queue GitHub's main unless its deploy unit runs (``Host.deploy_units``: a unit still stopping runs too) or its
    run is past ``queued``, which is never replaced."""
    if f"aura-deploy-{MAIN}.service" in host.deploy_units():
        return
    run = _read_json(state_file(MAIN))
    if run is not None and run.get("phase") != "queued":
        return
    head = host.fetch_main()
    old = _git(host.live, "rev-parse", "refs/heads/main").strip()
    if head == old or not _is_ancestor(host.live, old, head):
        return
    last = _read_json(spec_file(MAIN).with_name("result.json"))
    if last and last.get("head") == head and last.get("status") in NOT_RETRIED:
        if not last.get("needs_install") or install_gaps(host.live, old, head, changes(host.live, old, head), host):
            return
    if github.check(head, host.repo) != "success":
        return
    queue({"task_id": MAIN, "source": "github", "head": head, "ci": "success"})


def pending_main(repo: str, *, live: Path = LIVE_REPO) -> Optional[Dict[str, Any]]:
    """GitHub's main when it is not live yet: its commit and how many hours ago it was committed."""
    head = github.main_sha(repo)
    if head == _git(live, "rev-parse", "refs/heads/main").strip():
        return None
    committed = github.api("GET", f"repos/{repo}/commits/{head}")["commit"]["committer"]["date"]
    age = datetime.now(timezone.utc) - datetime.fromisoformat(committed.replace("Z", "+00:00"))
    return {"head": head, "age_hours": round(age.total_seconds() / 3600, 1)}


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


def _is_ancestor_on_github(commit: str, repo: str) -> bool:
    """Whether GitHub's main contains ``commit``; a commit GitHub has never seen is not."""
    try:
        compare = github.api("GET", f"repos/{repo}/compare/{commit}...main")
    except github.GitHubError:
        return False
    return compare.get("status") in ("identical", "ahead")


def deploy_note(result: Dict[str, Any], repo: str) -> str:
    """Kirill's note after a deploy of Aura's own pull requests."""
    def linked(subject: str) -> str:
        found = re.search(r"\(#(\d+)\)\s*$", subject)
        return f"{subject} https://github.com/{repo}/pull/{found.group(1)}" if found else subject

    headline = {"deployed": "Aura's change is live.", "unchanged": "Aura's change was already live.",
                "rolled_back": "Aura's change failed its checks and was rolled back."}.get(
        result["status"], f"Aura's deploy: {result['status']}.")
    commits = "\n".join(f"• {linked(s)}" for s in result.get("commits") or [])
    return "\n".join(part for part in (headline, commits, result.get("summary", "")) if part)


async def send_note(note: str, incident_id: str, notify: Callable[..., Awaitable[bool]],
                    log: Callable[[str], None]) -> bool:
    """Send Kirill ``note`` through ``notify`` (``notify_ops_slack``), on its own: a try that is not delivered (False,
    as for a transient Slack error, or an error) is tried again after each ``NOTE_RETRY_SEC`` pause. Whether a try
    delivered it; the log says "told Kirill" only then."""
    for pause in (0, *NOTE_RETRY_SEC):
        if pause:
            await asyncio.sleep(pause)
        try:
            if await notify(note, incident_id=incident_id):
                log("told Kirill")
                return True
        except Exception as exc:
            log(f"a try of the note to Kirill failed ({str(exc)[:300]})")
    log(f"the note to Kirill was not delivered after {len(NOTE_RETRY_SEC) + 1} tries")
    return False


def open_pull_request(job: workspace.Job, head: str, entry: Dict[str, Any], title: str, body: str,
                      *, gh: str = "gh") -> Dict[str, Any]:
    """Push the approved commit as the job's branch and open a PR; the token is read only by these commands."""
    with workspace.github_auth() as env:
        workspace.git("--git-dir", job.review, "push", "--quiet", workspace.remote_url(entry["remote"]),
                      f"{head}:refs/heads/{job.branch}", env=env)
    token = workspace.TOKEN_FILE.read_text().strip()
    run = subprocess.run([gh, "pr", "create", "--repo", entry["remote"], "--head", job.branch, "--base", entry["branch"],
                          "--title", title, "--body", body], capture_output=True, text=True, timeout=120,
                         env={**os.environ, "GH_TOKEN": token})
    url = next((line.strip() for line in reversed(run.stdout.splitlines()) if line.strip().startswith("https://")), "")
    if run.returncode != 0 or not url:
        detail = (run.stderr or run.stdout).strip()[-300:]
        return {"status": "failed", "summary": f"The branch {job.branch} was pushed, but opening the pull request failed: {detail}"}
    return {"status": "pr_opened", "url": url, "branch": job.branch, "head": head,
            "summary": f"Opened {url} from branch {job.branch} ({head[:12]})."}


class Host:
    """What a self-deploy does to this machine; tests replace it.

    ``checks`` returns ``{"failure": None or what failed, "canary": "ok" or "skipped"}``, and once they passed,
    ``new_failing``: the readiness checks failing now that were absent or a warning in the baseline, and for a skipped
    canary ``canary_reason``: "Aura was busy", or "inconclusive: <its line>".
    """

    def __init__(self, live: Path = LIVE_REPO, repo: Optional[str] = None):
        from app.config import get_coding_config

        self.live = live
        self.repo = repo or get_coding_config()["repositories"]["rmp"]["remote"]
        self.born = time.monotonic()
        # The lock files ``keeping`` keeps, each with its descriptor once a hold took it.
        self._kept: Dict[Path, Optional[int]] = {}

    def elapsed(self) -> float:
        """Seconds since this host was made, at the deploy unit's start."""
        return time.monotonic() - self.born

    def active_user_tasks(self) -> int:
        from app.production.canary_sentinel import count_active_user_tasks_sync

        return count_active_user_tasks_sync(strict=True)

    def deploy_units(self) -> List[str]:
        """The deploy units running now: active, starting, or stopping (a unit in its ``SIGTERM`` handler or its
        ``ExecStopPost=`` still runs, and its run is left alone until it has ended)."""
        out = subprocess.run(["systemctl", "list-units", "--plain", "--no-legend",
                              "--state=active,activating,deactivating", "aura-deploy-*"],
                             check=True, capture_output=True, text=True, timeout=60).stdout
        return [line.split()[0] for line in out.splitlines() if line.strip()]

    def reload_lock_held(self) -> bool:
        """Whether another process holds the code-reload lock: a non-blocking probe, released at once."""
        fd = os.open(CODE_RELOAD_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    @contextmanager
    def keeping(self, lock: Path) -> Iterator[None]:
        """Within this block, a hold of the lock file ``lock`` that was taken stays held past its own ``with`` block,
        until this block ends, and a later hold of it is taken at once: the deploy unit records a result reached under
        the code-reload lock without letting go of the lock in between."""
        self._kept[lock] = None
        try:
            yield
        finally:
            fd = self._kept.pop(lock)
            if fd is not None:
                os.close(fd)

    @contextmanager
    def hold(self, lock: Path, wait_sec: float) -> Iterator[bool]:
        """Hold the lock file ``lock`` for the ``with`` block, trying every ``LOCK_POLL_SEC`` for up to ``wait_sec``
        (at 0, once: ``LOCK_NB``); whether it was taken. Inside ``keeping(lock)``, see there."""
        if self._kept.get(lock) is not None:
            yield True
            return
        fd: Optional[int] = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            deadline = time.monotonic() + wait_sec
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        yield False
                        return
                    time.sleep(min(LOCK_POLL_SEC, left))
            if lock in self._kept:
                self._kept[lock], fd = fd, None
            yield True
        finally:
            if fd is not None:
                os.close(fd)

    def systemctl(self, *args: str) -> None:
        subprocess.run(["systemctl", *args], check=True, capture_output=True, timeout=300)

    def build_venv(self, target: Path, lock: Path) -> Path:
        """The venv of the lock files in ``lock`` at ``target``; one stamped for them already is kept as it is."""
        return venvs.build(target, lock)

    def switch_venv(self, link: Path, target: Path, kind_root: Path, adopt: Optional[str] = None) -> None:
        venvs.switch(link, target, kind_root, adopt)

    def prune(self, kind_root: Path, keep: Iterable[str]) -> List[str]:
        return venvs.prune(kind_root, keep)

    def install_web_stack(self) -> None:
        """The live web stack's requirements, installed into the web backends' venv in place."""
        venvs.run([str(WEB_VENV / "bin" / "python"), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                   str(self.live / WEB_REQUIREMENTS)], timeout=venvs.INSTALL_TIMEOUT_SEC)

    def fetch_main(self) -> str:
        """GitHub's main, fetched into the live repo; its commit."""
        with workspace.github_auth() as env:
            _git(self.live, "fetch", "--quiet", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main", env=env)
        return _git(self.live, "rev-parse", "refs/remotes/origin/main").strip()

    def land(self, commit: str, branch: str, title: str, body: str, method: str) -> Dict[str, Any]:
        return github.land(self.live, commit, branch, title, body, repo=self.repo, method=method)

    def merged_pull(self, commit: str, branch: str) -> Optional[Dict[str, Any]]:
        """The pull request from ``branch`` that merged ``commit`` on GitHub, with its merge commit; None if none
        did."""
        return github.merged_pull(branch, commit, self.repo)

    def wait_check(self, sha: str) -> str:
        """CI's test check on ``sha`` once it finished, or its state when the wait ran out."""
        return github.wait_check(sha, self.repo)

    def replay(self, tree: Path, *, venv: Path) -> Dict[str, Any]:
        """The running workflows replayed on ``tree``'s code, by its ``ops/replay_live.py`` on ``venv``'s python:
        ``{"replayed": [ids], "failed": {id: error}, "unregistered": {id: type}}``, the last naming the running
        workflows of types the tree does not register, or ``{"error": why the replay could not run}``."""
        tool = tree / "ops" / "replay_live.py"
        if not tool.is_file():
            return {"error": f"{tree} has no ops/replay_live.py"}
        try:
            run = subprocess.run([str(venv / "bin" / "python"), str(tool)], cwd=tree, capture_output=True,
                                 env={**os.environ, "PYTHONPATH": str(tree)}, timeout=REPLAY_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            return {"error": f"it did not finish within {REPLAY_TIMEOUT_SEC} s"}
        except OSError as exc:
            return {"error": str(exc)[:300]}
        try:
            lines = run.stdout.decode().strip().splitlines()
        except UnicodeDecodeError as exc:
            return {"error": f"its output is not UTF-8 ({str(exc)[:300]})"}
        try:
            result = json.loads(lines[-1]) if lines else None
        except ValueError:
            result = None
        if not isinstance(result, dict):
            return {"error": f"exit {run.returncode}: {run.stderr.decode(errors='replace').strip()[-300:]}"}
        if run.returncode != 0 or "error" in result:
            return {"error": result.get("error") or f"exit {run.returncode}"}
        return result

    def migrate(self, tree: Path, python: Path, out: Path) -> int:
        """Bring rmp_db to ``tree``'s schema with its own wrapper (``app.db.migrate``) on ``python``; the wrapper's
        exit code. What it prints goes to ``out`` as it runs, so a kill of the step or of this unit leaves it there;
        after ``MIGRATE_TIMEOUT_SEC`` the wrapper is killed. The database is this unit's own ``DATABASE_URL``. No flag
        that lifts one of the wrapper's guards is ever passed: a deploy writes only over a recent backup, and an rmp_db
        without tables is an incomplete restore or a wrong URL here, never one to build."""
        with open(out, "wb", opener=lambda name, flags: os.open(name, flags, 0o600)) as printed:
            return subprocess.run([str(python), "-m", "app.db.migrate", "upgrade", "--json"], cwd=tree,
                                  env={**os.environ, "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"},
                                  stdout=printed, stderr=subprocess.STDOUT, timeout=MIGRATE_TIMEOUT_SEC).returncode

    def _openclaw_step(self, argv: List[str], timeout: float, failure: str) -> str:
        """Run one of OpenClaw's steps from the live tree, which is the change's (or the revert's) by now: its output,
        or ``failure`` with the end of what it printed when it exits non-zero."""
        run = subprocess.run(argv, cwd=self.live, capture_output=True, text=True, timeout=timeout,
                             env={**os.environ, "PYTHONPATH": str(self.live), "OPENCLAW_DIST_DIR": str(OPENCLAW_DIST)})
        if run.returncode != 0:
            raise RuntimeError(f"{failure}: {(run.stdout + run.stderr).strip()[-300:]}")
        return run.stdout

    def apply_openclaw_policy(self) -> str:
        """OpenClaw's model policy as the live tree writes it into openclaw.json, in a process of its own on the live
        venv: this unit's modules are from before the change. The keys it changed, as JSON."""
        python = str(self.live / "venv" / "bin" / "python")
        return self._openclaw_step([python, "-c", POLICY_COMMAND], POLICY_TIMEOUT_SEC,
                                   "applying OpenClaw's model policy failed").strip()

    def patch_openclaw(self) -> None:
        """The live tree's patches of OpenClaw's dist, then its audit of them, while the gateway is stopped."""
        python = str(self.live / "venv" / "bin" / "python")
        self._openclaw_step(["bash", str(self.live / "patch_openclaw.sh")], PATCH_TIMEOUT_SEC, "patching OpenClaw failed")
        self._openclaw_step([python, str(self.live / "ops" / "openclaw_patch_audit.py"), str(OPENCLAW_DIST)],
                            AUDIT_TIMEOUT_SEC, "patching OpenClaw failed")

    def installed_sha256(self, path: Path) -> Optional[str]:
        """The sha256 of the host file ``path`` as installed, or None when it is not a file."""
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None

    def coding_settings(self) -> Dict[str, Any]:
        """settings.json's own ``coding`` section, without the defaults of the code running here."""
        return _read_settings_file().get("coding") or {}

    def installed_claude(self) -> Tuple[Optional[str], Optional[str]]:
        """The installed Claude Code: its version and the sha256 of its binary, as readiness reads them."""
        return coding_readiness.installed_version(), coding_readiness.binary_sha256(CLAUDE_BIN)

    def readiness_report(self) -> Dict[str, str]:
        from app.coding import deploy_checks

        return deploy_checks.readiness_report()

    def checks(self, restarted: List[str], baseline: Union[Dict[str, str], List[str]], *,
               ignore: Iterable[str] = ()) -> Dict[str, Any]:
        from app.coding import deploy_checks

        return deploy_checks.run(self.live, restarted, baseline, ignore=ignore)


def _idle(host: Host, log: Callable[[str], None]) -> bool:
    """Whether no user task is active by the strict count; a count above 0, or one that fails, is logged as waiting."""
    try:
        active = host.active_user_tasks()
    except Exception as exc:
        log(f"waiting: the idle count failed ({str(exc)[:300]})")
        return False
    if active > 0:
        log(f"waiting: {active} active user task(s)")
        return False
    return True


def _affected(live: Path, head: str, changed: List[Tuple[str, str]]) -> List[str]:
    """The units a switch to ``head`` stops and starts: those of the changed paths and of the mirror files the
    reconcile will write, found before anything is written."""
    stale = [path for prefix, target in MIRRORS for _, _, path, _ in _out_of_date(live, head, prefix, target)]
    return restarts_for([path for _, path in changed] + stale)


def _list_stopped(task: str, units: List[str]) -> None:
    """Write the units a window is about to stop, atomically, for the unit's ``ExecStopPost=``."""
    path = stopped_file(task)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text("".join(f"{unit}\n" for unit in units))
    os.replace(tmp, path)


def _start_again(host: Host, task: str, units: List[str], log: Callable[[str], None]) -> None:
    """Start units a window stopped, outside its normal course; once they started the list of stopped units goes. A
    failure here is logged, so the failure that brought the run here is the one handled, and the list stays for the
    unit's ``ExecStopPost=``."""
    if not units:
        return
    try:
        host.systemctl("start", *units)
    except Exception as exc:
        log(f"starting {', '.join(units)} again failed: {exc}")
        return
    log(f"started {', '.join(units)} again")
    stopped_file(task).unlink(missing_ok=True)


def _save(task: str, run: Dict[str, Any], **fields: Any) -> None:
    """Update the run with ``fields`` and write its state, atomically, while the state exists. Before the unit records
    its result, its run's state is only ever removed by hand: ``end_dead_runs`` acts only once no deploy unit runs, and
    ``abort_run`` stops the unit first. A missing state therefore means someone ended the run, and it is never
    recreated: a recreated state would make the launcher relaunch it. A deploy called without a queued run (a test's
    direct call) keeps its state in memory only."""
    run.update(fields)
    path = state_file(task)
    if path.exists():
        write_json(path, run)


def _before_applying(run: Dict[str, Any]) -> str:
    """The phase a run had before ``applying``: a reviewed run had landed its pull request."""
    return "landed" if run.get("merge") else "queued"


def _venv_root() -> Path:
    return venvs.VENVS_ROOT / VENV_KIND


def _lock_at(live: Path, commit: str, folder: Path) -> Path:
    """The lock files present at ``commit``, written into ``folder``, emptied first; a file ``commit`` lacks is not
    written."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True, mode=0o700)
    for name in venvs.LOCK_NAMES:
        try:
            _git_bytes(live, "cat-file", "-e", f"{commit}:{name}")
        except RuntimeError:
            continue
        (folder / name).write_bytes(_git_bytes(live, "show", f"{commit}:{name}"))
    return folder


def _build_venv(host: Host, task: str, head: str, changed: List[Tuple[str, str]],
                log: Callable[[str], None]) -> Optional[Path]:
    """Before the change, when the range added, changed or deleted a lock file: the venv of the head's lock files
    (``RUNS_DIR/<task>/lock``), built under the venvs root unless one is stamped for them already, as the venv a
    revert of the first lock finds; None when no lock file changed."""
    if not any(path in venvs.LOCK_NAMES for _, path in changed):
        return None
    lock = _lock_at(host.live, head, RUNS_DIR / task / "lock")
    target = _venv_root() / venvs.lock_hash(lock)[:16]
    log(f"building the venv {target}")
    host.build_venv(target, lock)
    log(f"the venv {target} is ready")
    return target


def _text(word: Any) -> bool:
    """Whether ``word`` is a string the deploy's log and result can write: a str that encodes as UTF-8, so one with no
    lone surrogate, which JSON can carry."""
    if not isinstance(word, str):
        return False
    try:
        word.encode()
    except UnicodeEncodeError:
        return False
    return True


def _replay_answer(answer: Any, mappings: Tuple[str, ...] = ("failed",)) -> Dict[str, Any]:
    """A replay's answer as ``_replay_live`` reads it: ``{"error": ...}`` as it is, else ``replayed``, a list of ids,
    and ``mappings``, each a dict: ``failed``, ids with their errors, and from the head's tree ``unregistered``, the
    running workflows of types it does not register, checked the same way wherever an answer has it. Every id, error and
    type, and an error answer's error, must be a string the log can write (``_text``). Any other answer could not come
    from a replay that ran: it is an error."""
    if isinstance(answer, dict) and "error" in answer:
        if _text(answer["error"]):
            return answer
        return {"error": f"the replay's error is not a string ({str(answer)[:100]})"}
    # The live tree's answer names its unregistered workflows too, and the log writes them.
    if isinstance(answer, dict) and "unregistered" in answer and "unregistered" not in mappings:
        mappings = (*mappings, "unregistered")
    if not (isinstance(answer, dict) and isinstance(answer.get("replayed"), list) and all(
            isinstance(answer.get(key), dict) for key in mappings)):
        return {"error": f"the replay's answer lacks one of {', '.join(('replayed', *mappings))} ({str(answer)[:100]})"}
    words = [*answer["replayed"], *(word for key in mappings for pair in answer[key].items() for word in pair)]
    if not all(_text(word) for word in words):
        return {"error": f"the replay's answer holds an id, error or type that is not a string ({str(answer)[:100]})"}
    return answer


def _replay_line(code: str, answer: Dict[str, Any]) -> str:
    """The deploy log's line for the replay on ``code``: why it could not run, or its counts with their ids (each
    failure with its error, each workflow of a type the tree does not register with its type)."""
    if "error" in answer:
        return f"live-history replay on {code}: could not run ({answer['error']})"

    def counted(what: str, ids: List[str]) -> str:
        return f"{what} {len(ids)}" + (f" ({'; '.join(ids)})" if ids else "")

    parts = [counted("replayed", answer["replayed"]),
             counted("failed", [f"{workflow}: {error}" for workflow, error in answer["failed"].items()])]
    if "unregistered" in answer:
        parts.append(counted("not registered",
                             [f"{workflow}: {kind}" for workflow, kind in answer["unregistered"].items()]))
    return f"live-history replay on {code}: {', '.join(parts)}"


def _replay_live(host: Host, task: str, run: Dict[str, Any], head: str, target: Optional[Path],
                 log: Callable[[str], None]) -> Optional[Dict[str, Any]]:
    """Before the change, under the lock: the running workflows replayed on the head's code (its tree from
    ``git archive`` in ``RUNS_DIR/<task>/tree``, on the head's venv: the one built for it, else the live one), then on
    the live code. A workflow that replays on the live code and fails on the head's, or whose type the head's listing
    names as one it no longer registers, would wedge on the new code: the blocked result. One that fails on both was
    broken already and blocks nothing; one that started after the head's listing is in neither of its lists, and
    blocks nothing either. A replay that could not run is noted in the run (``replay``, for the result's summary) and
    blocks nothing either, so an outage of the replay never stops every deploy, the fix included: a head whose tree
    cannot be built (``git archive``, or an extraction the ``data`` filter refuses, such as an absolute or escaping
    symlink) and an answer without the expected keys count as such. The tree is deleted after; the log gives both
    trees' counts and ids first (``_replay_line``)."""
    tree = RUNS_DIR / task / "tree"
    try:
        try:
            shutil.rmtree(tree, ignore_errors=True)
            tree.mkdir(parents=True, mode=0o700)
            with tarfile.open(fileobj=io.BytesIO(_git_bytes(host.live, "archive", "--format=tar", head))) as archive:
                archive.extractall(tree, filter="data")
        except Exception as exc:
            new: Dict[str, Any] = {"error": f"the head's tree could not be built ({str(exc)[:300]})"}
        else:
            new = _replay_answer(host.replay(tree, venv=target or host.live / "venv"), ("failed", "unregistered"))
        old = _replay_answer(host.replay(host.live, venv=host.live / "venv"))
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    # Both trees' answers go to the log first, so the head's failures are on record also when the live one failed.
    log(_replay_line("the head's code", new))
    log(_replay_line("the live code", old))
    failure = new.get("error") or old.get("error")
    run["replay"] = f"The live-history replay could not run ({failure})." if failure else None
    if failure:
        log(f"the live-history replay could not run: {failure}")
        return None
    broken = {workflow: error for workflow, error in new["failed"].items() if workflow in old["replayed"]}
    broken.update((workflow, UNREGISTERED) for workflow in new["unregistered"] if workflow in old["replayed"])
    if not broken:
        return None
    summary = (f"The new code cannot replay running workflow(s) {', '.join(broken)} ({next(iter(broken.values()))}), "
               "so nothing was deployed; main is unchanged. A workflow change needs workflow.patched.")
    if run.get("merge"):
        summary += " GitHub's main has the change; it goes live with GitHub's main."
    return {"status": "blocked", **({"pr": run["pr"]} if run.get("pr") else {}), "summary": summary}


def _wait(task: str, run: Dict[str, Any], reason: str, log: Callable[[str], None]) -> None:
    """Log what the run waits for and keep it in its state (``waiting``), for the note of a run that is postponed."""
    log(f"waiting: {reason}")
    _save(task, run, waiting=reason)


def _utcnow() -> datetime:
    """The clock of the check before the lock, for the backup window and the backups' ages alike."""
    return datetime.now(timezone.utc)


def _revision_files(changed: List[Tuple[str, str]], task: str, run: Dict[str, Any]) -> List[str]:
    """The revision files the range adds or edits, all present at its head, less those of the revisions this run's
    steps have committed (a file's stem is its revision's id). One the range deletes is not among them: the step leaves
    a database ahead of its head as it is, so the revert of a revision waits for nothing."""
    applied = {revision for revision, _ in (_position(task, run) or {"applied": []})["applied"]}
    return [path for status, path in changed
            if status in ("A", "M") and path.startswith(REVISIONS) and Path(path).stem not in applied]


def _newest_backup(now: datetime) -> Tuple[Optional[float], str]:
    """The age in hours of the newest backup when it is usable, one without problems (its files' sizes checked, not
    their checksums); None when it is not or there is none. With it, the words a wait's reason says of it."""
    root = backup_manifest.default_root()
    try:
        newest = backup_manifest.newest(root, now=now)
        if newest is None:
            return None, f"there is none under {root}"
        age_h = (now - backup_manifest.stamped(newest.name)).total_seconds() / 3600
        problems = backup_manifest.problems(newest, hashes=False)
    except OSError as exc:
        return None, f"{root} does not read ({exc.strerror or type(exc).__name__})"
    except ValueError:
        return None, f"the newest under {root} is {newest.name}, whose stamp is no time"
    found = f"the newest under {root} is {newest.name}, {age_h:.1f} h old"
    return (None, f"{found}, with problems: {'; '.join(problems)}") if problems else (age_h, found)


def _write_wait(live: Path, head: str, files: List[str]) -> Optional[str]:
    """Why the step may not write the revisions of ``files`` now, or None: the backup window, a newest backup that is
    not usable or is too old, or one too old for the data revision among them, whose kind the wrapper's own reader gives
    (a file without a kind is left to the wrapper, which refuses it)."""
    now, (start, end) = _utcnow(), BACKUP_WINDOW_UTC
    if start <= now.time() < end:
        return f"the head adds or edits revision files and the backup runs {start:%H:%M}-{end:%H:%M} UTC"
    age_h, found = _newest_backup(now)
    if age_h is None or age_h > BACKUP_PRECHECK_MAX_AGE_H:
        return (f"the head adds or edits revision files, which need a backup newer than {BACKUP_PRECHECK_MAX_AGE_H} h "
                f"without problems before the lock (the step needs 30 h); {found}; a fresh verified backup "
                f"({SCHEMA_RUNBOOK}) or the next nightly one without problems ends the wait")
    if age_h > DATA_PRECHECK_MAX_AGE_H:
        for path in files:
            if revision_kind.kind_of(_git(live, "show", f"{head}:{path}")) == "data":
                return (f"the head adds or edits the data revision {path}, which needs a backup newer than "
                        f"{DATA_PRECHECK_MAX_AGE_H} h before the lock (the step needs 6 h); {found}; a fresh verified "
                        f"backup ({SCHEMA_RUNBOOK}) or the nightly one ends the wait")
    return None


def _waits_before_lock(live: Path, task: str, run: Dict[str, Any], head: str, changed: List[Tuple[str, str]],
                       log: Callable[[str], None]) -> bool:
    """Whether the run waits because its head has revisions the step may not write now (``_write_wait``): asked before
    it builds, copies or locks anything, so a wait of hours keeps no canary and no restore from running. Met in the
    step instead, an old or incomplete backup would end the run ``failed`` after three launches. The check reads the
    files, the run and the backups, not the database, so a run whose own steps did not apply a revision may wait for
    one that is applied."""
    files = _revision_files(changed, task, run)
    reason = _write_wait(live, head, files) if files else None
    if reason:
        _wait(task, run, reason, log)
    elif run.get("waiting"):
        _save(task, run, waiting=None)
    return bool(reason)


def _still_waits(live: Path, spec: Dict[str, Any], run: Dict[str, Any], old: str, log: Callable[[str], None]) -> bool:
    """Whether a run that was waiting (``waiting``) must wait before the lock again, by the live repository alone. It
    is asked before any call to GitHub, whose errors would use up the attempts of a run that only waits. A reviewed run
    whose live main moved, and a head that is live already, is not in the live repository or does not continue its
    main, go on instead, to end as they do in any other launch."""
    head = spec["head"] if spec.get("source") == "github" else run.get("merge") if old == spec["old"] else None
    if not (run.get("waiting") and head and head != old and _is_ancestor(live, old, head)):
        return False
    return _waits_before_lock(live, spec["task_id"], run, head, changes(live, old, head), log)


def _schema_files(live: Path, old: str, head: str) -> List[str]:
    """The files of ``SCHEMA_SOURCES`` the range adds, edits or deletes, or whose type it changes; NUL-separated, so
    that a name git would quote is among them."""
    names = _git_bytes(live, "diff", "--name-only", "-z", "--no-renames", old, head, "--", *SCHEMA_SOURCES)
    return [name for name in names.decode(errors="replace").split("\0") if name]


def _step_error(printed: str) -> str:
    """Why a step's wrapper stopped: its result's error, else the last line it printed."""
    lines = [line.strip() for line in printed.splitlines() if line.strip() and not line.startswith(MIGRATE_RESULT)]
    return _step_answer(printed, None, None).get("error") or (lines[-1] if lines else "it printed nothing")


def _migrate(host: Host, task: str, run: Dict[str, Any], log: Callable[[str], None]) -> Optional[str]:
    """The migration step: rmp_db brought to the head's schema by the head's own wrapper, its ``app/`` from ``git
    archive`` in ``RUNS_DIR/<task>/migrate``, on the venv the head will run on (the run's planned target, else the one
    the live link names). It runs before the change, while the old code still serves, which every revision allows
    (ordering rule 17: a revision only adds), so a failure leaves the host as it was; a rollback never runs it. None
    when rmp_db is at the head's schema, or ahead of it, or the head has no migrations; the reason when the wrapper may
    not write now; anything else is raised, an error before the change.

    Whatever ends the wrapper, what it printed is logged and folded into the run's ``schema``, on disk, before anything
    else happens, so no relaunch and no kill loses a move of rmp_db (``_fold``)."""
    live, head = host.live, run["head"]
    if not tracked_files(live, head, MIGRATIONS_ENV):
        return None
    tree, out, plan = RUNS_DIR / task / "migrate", migrate_out(task), run.get("venv")
    if out.exists():
        # An earlier launch's, which a kill may have kept from reading it, and the wrapper's start empties it.
        _save(task, run, schema=_position(task, run))
    venv = plan["target"] if plan else os.path.realpath(live / "venv")
    code: Optional[int] = None
    error: Optional[str] = None
    try:
        shutil.rmtree(tree, ignore_errors=True)
        tree.mkdir(parents=True, mode=0o700)
        with tarfile.open(fileobj=io.BytesIO(_git_bytes(live, "archive", "--format=tar", head, "app"))) as archive:
            archive.extractall(tree, filter="data")
        log(f"bringing rmp_db to the schema of {head[:12]} (its app.db.migrate upgrade, on {venv})")
        try:
            code = host.migrate(tree, Path(venv) / "bin" / "python", out)
        except subprocess.TimeoutExpired:
            error = f"the step was killed after {MIGRATE_TIMEOUT_SEC} s"
        except Interrupted:
            error = "the step was interrupted"
            raise
        finally:
            # Without the file the step never started, and the error that says why is the one raised.
            printed = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
            for line in printed.splitlines():
                log(line)
            _save(task, run, schema=_fold(run.get("schema"), printed, error, log))
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    if error:
        raise RuntimeError(f"the migration step was killed after {MIGRATE_TIMEOUT_SEC} s; rmp_db at "
                           f"{run['schema']['to'] or 'an unknown revision'}")
    if code == MIGRATE_NOT_NOW:
        return _step_error(printed)
    if code != 0:
        raise RuntimeError(f"the migration step failed (exit {code}): {_step_error(printed)}")
    if run.get("waiting"):
        _save(task, run, waiting=None)
    return None


def _canonical(link: Path, path: Union[str, Path]) -> str:
    """``path`` as the link ``link`` would name it, absolute and normalised: a relative path is joined to the link's
    directory, then ``normpath`` drops ``.``, ``..`` and trailing slashes."""
    return os.path.normpath(os.path.join(os.path.abspath(link.parent), path))


def _venv_plan(host: Host, task: str, old: str, target: Path) -> Dict[str, Optional[str]]:
    """The run's venv plan, recorded with ``applying``: the ``target`` the link goes to, and ``previous``, the venv it
    serves now, which a revert switches back to: the link's target, or, while the link is still a real directory, the
    path ``venvs.switch`` moves that directory to, named by ``adopt``, the lock hash of ``old``'s lock files
    (``RUNS_DIR/<task>/lock-old``). Both paths are stored in their canonical form (``_canonical``), so a link made by
    hand, relative or with a trailing slash, is the same venv."""
    link = host.live / "venv"
    if link.is_symlink():
        return {"target": _canonical(link, target), "previous": _canonical(link, os.readlink(link)), "adopt": None}
    if not link.is_dir():
        raise RuntimeError(f"{link} is neither a venv nor a link to one")
    adopt = venvs.lock_hash(_lock_at(host.live, old, RUNS_DIR / task / "lock-old"))
    return {"target": _canonical(link, target), "previous": _canonical(link, _venv_root() / adopt[:16]),
            "adopt": adopt}


def _venv_moved(live: Path, run: Dict[str, Any]) -> bool:
    """Whether the live venv link no longer points at the run's recorded previous venv: switched forward, or missing.
    The link is read and compared with the recorded path, both in their canonical form (``_canonical``), never with a
    recomputed path; a real directory, before the first switch, is the recorded previous. A run without a venv plan
    never moves it."""
    plan = run.get("venv")
    if not plan:
        return False
    link = live / "venv"
    if link.is_symlink():
        return _canonical(link, os.readlink(link)) != _canonical(link, plan["previous"])
    return not link.is_dir()


def _web_venv_copy(task: str) -> Path:
    return WEB_VENV.with_name(f".venv.before-{task}")


def _web_venv_failed(task: str) -> Path:
    return WEB_VENV.with_name(f".venv.failed-{task}")


def drop_web_venv_copy(task_id: str) -> None:
    """Delete the copy of the web backends' venv a run took before its change (``.venv.before-<task>``), so none is
    left behind where it is no longer the way back (``end_web_venv_copy``), and when a launch starts its work before
    the change again, while the venv itself is still the one copied. Never raises."""
    shutil.rmtree(_web_venv_copy(task_id), ignore_errors=True)


def end_web_venv_copy(task_id: str, status: str, phase: Optional[str]) -> None:
    """The copy of the web backends' venv at the run's final result, reached in ``phase``: dropped on ``deployed``,
    ``rolled_back`` and every result reached before ``applying``; kept on any other result reached from ``applying``
    on, where it may be the only way back, and that result's summary names it."""
    if status in ("deployed", "rolled_back") or phase not in CHANGING:
        drop_web_venv_copy(task_id)


def _copy_web_venv(task: str, changed: List[Tuple[str, str]], log: Callable[[str], None]) -> None:
    """Before the change, when the web stack's requirements changed: an exact copy of the web backends' venv next to
    it, on the same filesystem, which a revert renames back. The venv holds what its requirements do not (the heavy
    backends, installed by hand), so the copy, not a rebuild, is the way back."""
    if WEB_REQUIREMENTS not in [path for _, path in changed]:
        return
    copy = _web_venv_copy(task)
    shutil.copytree(WEB_VENV, copy, symlinks=True)
    log(f"copied {WEB_VENV} to {copy}")


def _restore_web_venv(task: str, log: Callable[[str], None]) -> None:
    """The revert of the web stack's install: its venv goes aside as ``.venv.failed-<task>`` and the copy taken before
    the change is renamed back. Nothing once the copy is back, or when none was taken."""
    copy, failed = _web_venv_copy(task), _web_venv_failed(task)
    if not copy.is_dir():
        return
    if os.path.lexists(WEB_VENV):
        shutil.rmtree(failed, ignore_errors=True)
        os.rename(WEB_VENV, failed)
    os.rename(copy, WEB_VENV)
    log(f"renamed {copy} back to {WEB_VENV}")


def _dist_copy(task: str) -> Path:
    return RUNS_DIR / task / "openclaw-dist.before"


def drop_dist_copy(task_id: str) -> None:
    """Delete the copy of OpenClaw's dist a run took before its change, where it is no longer the way back
    (``end_dist_copy``). Never raises."""
    shutil.rmtree(_dist_copy(task_id), ignore_errors=True)


def end_dist_copy(task_id: str, status: str, phase: Optional[str]) -> None:
    """The copy of OpenClaw's dist at the run's final result, reached in ``phase``: dropped on ``deployed``,
    ``rolled_back`` and every result reached before ``applying``; kept on any other result reached from ``applying``
    on, where it may be the only way back, and that result's summary names it."""
    if status in ("deployed", "rolled_back") or phase not in CHANGING:
        drop_dist_copy(task_id)


def _copy_dist(task: str, changed: List[Tuple[str, str]], log: Callable[[str], None]) -> None:
    """Before the change, when OpenClaw's patches or their audit changed: a copy of OpenClaw's dist in the run's
    directory, which a revert restores. Patches are edits in place that nothing else undoes. A copy an earlier launch
    took before it waited is replaced: the dist is still the one it copied."""
    if not any(path in PATCH_SOURCES for _, path in changed):
        return
    copy = _dist_copy(task)
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(OPENCLAW_DIST, copy, symlinks=True)
    log(f"copied {OPENCLAW_DIST} to {copy}")


def _same_entry(one: Path, other: Path) -> bool:
    """Whether two paths hold the same: links with the same target, or regular files with the same bytes."""
    if one.is_symlink() or other.is_symlink():
        return one.is_symlink() and other.is_symlink() and os.readlink(one) == os.readlink(other)
    return one.is_file() and other.is_file() and filecmp.cmp(one, other, shallow=False)


def _is_tree(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def restore_tree(copy: Path, target: Path) -> List[str]:
    """Put ``target`` back as ``copy`` holds it: every file or link the copy lacks is removed (a directory it lacks
    with everything in it), and every one whose content differs from the copy's, or that is missing, is copied back,
    each through a temporary file renamed over it. What is already as in the copy is left alone, so a resumed revert can
    run it again. The paths removed or restored, relative to ``target``."""
    done = []
    for root, dirs, files in os.walk(target):
        for name in [*dirs, *files]:
            path = Path(root) / name
            kept = copy / path.relative_to(target)
            if os.path.lexists(kept) and _is_tree(kept) == _is_tree(path):
                continue
            if _is_tree(path):
                shutil.rmtree(path)
            else:
                path.unlink()
            if name in dirs:
                dirs.remove(name)
            done.append(str(path.relative_to(target)))
    for root, dirs, files in os.walk(copy):
        for name in [*dirs, *files]:
            kept = Path(root) / name
            path = target / kept.relative_to(copy)
            if _is_tree(kept):
                path.mkdir(exist_ok=True)
                continue
            if os.path.lexists(path) and _same_entry(kept, path):
                continue
            tmp = path.with_name(f".{path.name}.aura-restore")
            tmp.unlink(missing_ok=True)
            if kept.is_symlink():
                os.symlink(os.readlink(kept), tmp)
            else:
                shutil.copy2(kept, tmp)
            os.replace(tmp, path)
            done.append(str(path.relative_to(target)))
    return done


def _openclaw_steps(host: Host, task: str, run: Dict[str, Any], paths: List[str], forward: bool,
                    log: Callable[[str], None]) -> None:
    """OpenClaw's side of the window, after the tree and the mirrors: forward, the model policy of the new tree, then
    the patches of the dist and their audit; back, the dist restored from the copy taken before the change, then the
    policy of the reverted tree. Each runs only when the change touched its files; a failure raises, so forward it is
    the deploy's failure, and back it keeps the run reverting (``_reverted``) once the forward steps changed something
    to undo. The run records that (``openclaw_back`` False) as soon as they did: once the policy returned, since it
    writes openclaw.json only at its end, and as the patches start, since they edit the dist in place; and back, once
    both are undone (``openclaw_back`` True)."""
    patches, policy = any(path in PATCH_SOURCES for path in paths), POLICY_SOURCE in paths
    if forward and policy:
        changed = host.apply_openclaw_policy()
        _save(task, run, openclaw_back=False)
        log(f"applied OpenClaw's model policy (changed {changed})")
    if forward and patches:
        _save(task, run, openclaw_back=False)
        host.patch_openclaw()
        log(f"patched and audited {OPENCLAW_DIST}")
    if not forward and patches and _dist_copy(task).is_dir():
        restored = restore_tree(_dist_copy(task), OPENCLAW_DIST)
        log(f"restored {OPENCLAW_DIST} from {_dist_copy(task)} ({len(restored)} path(s))")
    if not forward and policy:
        log(f"applied OpenClaw's model policy again (changed {host.apply_openclaw_policy()})")
    if not forward and run.get("openclaw_back") is False:
        _save(task, run, openclaw_back=True)


def _venv_back(host: Host, run: Dict[str, Any], log: Callable[[str], None]) -> None:
    """Point the venv link back at the run's recorded previous venv on the way out of a window that failed before the
    tree moved. A switch that fails is logged, so the failure that brought the run here is the one handled; the run
    then keeps its phase for its resume."""
    previous = run["venv"]["previous"]
    try:
        host.switch_venv(host.live / "venv", Path(previous), _venv_root())
    except Exception as exc:
        log(f"switching the venv back to {previous} failed: {exc}")
        return
    log(f"switched the venv back to {previous}")


def _switch(host: Host, task: str, run: Dict[str, Any], direction: str, log: Callable[[str], None]) -> Optional[str]:
    """The switch window: the venv, the tree and the mirrors change only while the affected units are stopped.

    Forward, ``rmp-api`` stops first, so its graceful stop finishes the requests in flight against the running worker;
    while the tree is still at ``old``, the strict count is then taken again before the other units stop, and a task
    created while the API drained starts it again, puts the run back in its phase before ``applying`` and returns None
    (waiting). Then, forward, the venv link goes to the run's planned venv before the tree moves to ``head``
    (``merged``); back, the tree moves to the recorded revert commit before the link goes back to the recorded previous
    venv. The web stack's changed requirements are installed into its venv (back: its copy from before the change is
    renamed back), the mirrors are reconciled, OpenClaw's side is applied (back: undone, ``_openclaw_steps``) and the
    units started in one call (``restarted``, forward). Back, both counts are skipped. Every step finds itself done
    when a resumed run repeats it. Whatever raises inside, the units are started before the window is left. While the
    live main, read again then, is still at ``old``, a failure first
    points the venv link back at the recorded previous venv; a kill (``Interrupted``) leaves it where the switch got
    to, which the switch's one exchange keeps at either venv, never at none. Either puts the run back in its phase
    before ``applying`` once the link is at the recorded previous venv, so a run whose venv moved stays ``applying``,
    also when it waits, until its window completes. While units are stopped, ``stopped_file`` lists them, so the
    unit's ``ExecStopPost=`` starts them after a kill that runs no Python. The commit the tree is at.
    """
    live, units, forward = host.live, run["affected"], direction == "forward"
    target = run["head"] if forward else run["revert"]
    plan = run.get("venv")
    try:
        before = _live_main(live)
        if units:
            _list_stopped(task, units)
        if "rmp-api" in units:
            host.systemctl("stop", "rmp-api")
            log("stopped rmp-api")
            if forward and before == run["old"] and not _idle(host, log):
                host.systemctl("start", "rmp-api")
                log("started rmp-api again")
                stopped_file(task).unlink(missing_ok=True)
                if not _venv_moved(live, run):
                    _save(task, run, phase=_before_applying(run))
                return None
        others = [unit for unit in units if unit != "rmp-api"]
        if others:
            host.systemctl("stop", *others)
            log(f"stopped {', '.join(others)}")
        if forward and plan:
            host.switch_venv(live / "venv", Path(plan["target"]), _venv_root(), plan["adopt"])
            log(f"switched the venv to {plan['target']}")
        if before != target:
            _git(live, "merge", "--ff-only", "--quiet", target)
            log(f"main moved {before[:12]}..{target[:12]}")
        if forward:
            _save(task, run, phase="merged")
        elif _venv_moved(live, run):
            host.switch_venv(live / "venv", Path(plan["previous"]), _venv_root())
            log(f"switched the venv back to {plan['previous']}")
        changed = changes(live, run["old"] if forward else run["head"], target)
        if WEB_REQUIREMENTS in [path for _, path in changed]:
            if forward:
                host.install_web_stack()
                log("installed the web stack's requirements")
            else:
                _restore_web_venv(task, log)
        for prefix, mirror in MIRRORS:
            reconcile(live, target, changed, prefix, mirror)
        _openclaw_steps(host, task, run, [path for _, path in changed], forward, log)
        if units:
            host.systemctl("start", *units)
            log(f"started {', '.join(units)}")
            stopped_file(task).unlink(missing_ok=True)
        if forward:
            _save(task, run, phase="restarted")
    except BaseException as exc:
        at_old = forward and _main_at(live, run["old"])
        if at_old and isinstance(exc, Exception) and _venv_moved(live, run):
            _venv_back(host, run, log)
        _start_again(host, task, units, log)
        if at_old and not _venv_moved(live, run):
            _save(task, run, phase=_before_applying(run))
        raise
    return target


def _live_main(live: Path) -> str:
    return _git(live, "rev-parse", "refs/heads/main").strip()


def _main_at(live: Path, commit: str) -> bool:
    """Whether the live main is at ``commit``, read again after a failure, whatever the failure interrupted; False when
    it cannot be read: the run then keeps its phase, and its resume reads the live main."""
    try:
        return _live_main(live) == commit
    except Exception:
        return False


def self_deploy(spec: Dict[str, Any], host: Host, *, log: Callable[[str], None] = print) -> Optional[Dict[str, Any]]:
    """The deploy unit's work (``_self_deploy``): the result to record, or None while the run waits. Whatever ends a
    run whose migration steps moved rmp_db, its summary says so: ``deployed`` and ``rolled_back`` in sentences of their
    own, every other result here (``schema_note``), so that no result added later can leave it out."""
    result = _self_deploy(spec, host, log)
    if result is not None and result["status"] not in ("deployed", "rolled_back"):
        task = spec["task_id"]
        result["summary"] += schema_note(task, _read_json(state_file(task)) or {})
    return result


def _self_deploy(spec: Dict[str, Any], host: Host, log: Callable[[str], None]) -> Optional[Dict[str, Any]]:
    """The deploy unit's work. Returns the result to record, or None while the run waits: its head has revisions that
    may not be written now (``_waits_before_lock``), the code-reload lock stayed held, less than ``APPLY_RESERVE_SEC``
    of the unit's time is left, another canary kept the host canary lock for ``CANARY_LOCK_WAIT_SEC`` (before a first
    window or a resumed one), a user task was active (or the idle count failed) at the final check, or the migration
    step may not write now (``_migrate``); the run then keeps its state, and the launcher's next pass tries again.

    ``source`` "github" deploys the spec's ``head``, a commit of GitHub's main that CI passed: one the live main already
    contains is ``unchanged``, and a live main with commits GitHub's main lacks is ``blocked``. Otherwise the spec's
    approved ``head``, over a live main still at its ``old``, lands through a pull request, the run's state records the
    merge commit (``landed``), and exactly that commit is deployed once CI's test check passed on it; one that touches
    the schema is ``blocked`` before it lands (``_schema_files``). A change to a readiness-hashed host file or to the
    Claude Code pin that is not installed on the host blocks the run (``_install_blocked``): for GitHub's main right
    after those first checks; for a reviewed run before its hand-edit check and its land, and again for its merge
    commit before the CI wait. The slow work, the land and the CI wait, runs without the lock, and so do the build of
    the head's venv when the change moves the lock files (``_build_venv``), the copy of the web backends' venv when
    their requirements change (``_copy_web_venv``) and the copy of OpenClaw's dist when its patches change
    (``_copy_dist``). Then, holding the code-reload lock: the readiness baseline, the replay of the running workflows on
    the head's code and the live code (``_replay_live``), the hand-edit check and, last before the units stop, the host
    canary lock (``_canary_held``), the strict idle count and the migration step (``_migrate``); then ``applying`` with
    the venv plan, the switch window (``_switch``), the checks, and on failure the revert window. A run whose state is
    past ``landed`` was killed during or after its change: it resumes from its phase (``_resume``).
    """
    task, live = spec["task_id"], host.live
    run = _read_json(state_file(task))
    if run is not None and run.get("phase") in CHANGING:
        with host.hold(CODE_RELOAD_LOCK, LOCK_WAIT_SEC) as held:
            if not held:
                log(f"waiting: {CODE_RELOAD_LOCK} stayed held for {LOCK_WAIT_SEC} s; the run keeps its phase")
                return None
            log(f"holding {CODE_RELOAD_LOCK}")
            return _resume(host, task, run, log)
    run = run or {}
    # Before the change the web backends' venv is the one any earlier launch copied: its copy is taken again.
    drop_web_venv_copy(task)
    old = _git(live, "rev-parse", "refs/heads/main").strip()
    if _still_waits(live, spec, run, old, log):
        return None
    if spec.get("source") == "github":
        host.fetch_main()
        head = spec["head"]
        if _is_ancestor(live, head, old):
            return {"status": "unchanged", "old": old, "head": head, "restarted": [], "commits": [],
                    "summary": f"GitHub's main ({head[:12]}) is already live, so nothing was deployed."}
        if not _is_ancestor(live, old, head):
            return {"status": "blocked", "summary": f"The live main ({old[:12]}) has commits GitHub's main lacks, so nothing "
                    "was deployed; main is unchanged."}
        blocked = _install_blocked(host, old, head, run, log)
        if blocked:
            return blocked
    else:
        if old != spec["old"]:
            return {"status": "failed", "summary": "main moved while the deploy waited, so nothing was deployed. Ask me again."}
        # Before the land, so a change whose host files are not installed never reaches GitHub's main.
        blocked = _install_blocked(host, old, spec["head"], run, log) or _drift(live, old)
        if blocked:
            return blocked
        if run.get("phase") != "landed":
            # Once approved, the change would be live within minutes: no time for the fresh backup and the rehearsal a
            # schema change needs before its merge.
            touched = _schema_files(live, old, spec["head"])
            if touched:
                return {"status": "blocked", "summary": "The approved change touches the schema's revisions or the "
                        f"tools that apply and judge them ({', '.join(touched)}); schema changes ship as a pull "
                        f"request through the programme's queue ({SCHEMA_RUNBOOK}), so nothing was deployed; main is "
                        "unchanged."}
            # A try before may have merged the pull request and lost GitHub's answer: that land is found, not repeated.
            landed = host.merged_pull(spec["head"], spec["branch"]) if run.get("attempt", 0) > 0 else None
            if landed:
                log(f"{landed['pr']['url']} was merged by an earlier try")
            else:
                landed = host.land(spec["head"], spec["branch"], spec["title"], spec["body"], "squash")
                if landed["status"] != "merged":
                    return {"status": "blocked", "pr": landed["pr"], "summary": f"CI's test check on "
                            f"{landed['pr']['url']} is {landed['check']}, so nothing was deployed; main is unchanged."}
            _save(task, run, phase="landed", pr=landed["pr"], merge=landed["merge"])
        head = run["merge"]
        log(f"landed {run['pr']['url']} as {head[:12]}")
        host.fetch_main()
        # The merge commit is what ships, and it also carries what GitHub's main held beyond the live main.
        blocked = _install_blocked(host, old, head, run, log)
        if blocked:
            return blocked
        check = host.wait_check(head)
        if check != "success":
            return {"status": "blocked", "pr": run["pr"], "summary": f"CI's test check on the merged commit "
                    f"{head[:12]} is {check}, so nothing was deployed here; main is unchanged. GitHub's main has the "
                    "change; it goes live with GitHub's main once CI passes on a later commit."}
    changed = changes(live, old, head)
    if _waits_before_lock(live, task, run, head, changed, log):
        return None
    target = _build_venv(host, task, head, changed, log)
    _copy_web_venv(task, changed, log)
    _copy_dist(task, changed, log)
    with host.hold(CODE_RELOAD_LOCK, LOCK_WAIT_SEC) as held:
        if not held:
            log(f"waiting: {CODE_RELOAD_LOCK} stayed held for {LOCK_WAIT_SEC} s; the run keeps its phase")
            return None
        log(f"holding {CODE_RELOAD_LOCK}")
        baseline = host.readiness_report()
        # After the baseline and the replay, which can take minutes: a hand edit made meanwhile still blocks.
        blocked = _replay_live(host, task, run, head, target, log) or _drift(live, old)
        if blocked:
            return blocked
        # The venv plan is made here, as the run first reaches applying from a phase before it, and is recorded with
        # applying; the window, the revert, the prune and every resume read it from the state.
        run.update(old=old, head=head, affected=_affected(live, head, changed), baseline=baseline,
                   venv=_venv_plan(host, task, old, target) if target else None)
        return _apply_when_idle(host, task, run, log)


@contextmanager
def _canary_held(host: Host, log: Callable[[str], None]) -> Iterator[Optional[ExitStack]]:
    """The host canary lock for a forward switch window, taken within ``CANARY_LOCK_WAIT_SEC``: the stack that holds
    it, ``canary_lock``, which the window closes once the units started (``_change``), so that the checks' own canary
    can take it; None, logged as waiting, when another canary kept it."""
    with ExitStack() as stack:
        if not stack.enter_context(host.hold(CANARY_LOCK, CANARY_LOCK_WAIT_SEC)):
            log(f"waiting: {CANARY_LOCK} stayed held for {CANARY_LOCK_WAIT_SEC} s by another canary")
            yield None
            return
        log(f"holding {CANARY_LOCK}")
        yield stack


def _reserved(host: Host, log: Callable[[str], None]) -> bool:
    """Whether the change may still start in this unit's time (``APPLY_RESERVE_SEC``), logged as waiting when not."""
    if host.elapsed() <= DEPLOY_UNIT_MAX_SEC - APPLY_RESERVE_SEC:
        return True
    log(f"waiting: less than {APPLY_RESERVE_SEC // 60} min of the unit's {DEPLOY_UNIT_MAX_SEC // 3600} h are left "
        "for the change")
    return False


def _back_before_applying(host: Host, task: str, run: Dict[str, Any]) -> None:
    """Put a run resumed at ``applying``, with the live main still at ``old``, back in its phase before it, like a run
    that never reached it, unless its venv link no longer points at its recorded previous venv (killed between the
    switch and the fast-forward): it then stays ``applying`` until its window completes."""
    if run.get("phase") == "applying" and not _venv_moved(host.live, run):
        _save(task, run, phase=_before_applying(run))


def _apply_when_idle(host: Host, task: str, run: Dict[str, Any],
                     log: Callable[[str], None]) -> Optional[Dict[str, Any]]:
    """From the time reserve on: the reserve, the host canary lock (``_canary_held``), the final strict count, the
    migration step (``_migrate``), the reserve again, since the step can run for long, and the count again for a change
    that stops units but not ``rmp-api``, since only a window that stops it counts once more (``_switch``), then
    ``applying`` (with the venv plan, which the log names too) and the change. A resumed run still at ``old`` that
    waits here, or whose step raises, goes back to its phase before ``applying`` (``_back_before_applying``), so a
    failed step is an attempt."""
    reserved = _reserved(host, log)
    with _canary_held(host, log) if reserved else nullcontext() as canary_lock:
        if canary_lock is None or not _idle(host, log):
            _back_before_applying(host, task, run)
            return None
        try:
            not_now = _migrate(host, task, run, log)
        except BaseException:
            _back_before_applying(host, task, run)
            raise
        if not_now:
            _wait(task, run, f"the migration step: {not_now}", log)
        units = run["affected"]
        # Of the windows that stop something, only one that stops rmp-api counts again itself.
        recount = units and "rmp-api" not in units
        if not_now or not _reserved(host, log) or (recount and not _idle(host, log)):
            _back_before_applying(host, task, run)
            return None
        _save(task, run, phase="applying")
        plan = run.get("venv")
        if plan:
            # In the log too, so a plan whose state is lost later is still on record.
            log(f"venv plan: target {plan['target']}, previous {plan['previous']}"
                + (f", adopt {plan['adopt']}" if plan["adopt"] else ""))
        return _change(host, task, run, log, canary_lock)


def _resume(host: Host, task: str, run: Dict[str, Any], log: Callable[[str], None]) -> Optional[Dict[str, Any]]:
    """Continue a run killed during or after its change, from its phase and the live main, with the ``old``,
    ``head``, units and baseline its state recorded. No step before the change runs again but the migration step, when
    the live main is still at ``old``: one that finds rmp_db at head writes nothing."""
    phase, now = run["phase"], _git(host.live, "rev-parse", "refs/heads/main").strip()
    log(f"resuming from phase {phase}, the live main at {now[:12]}")
    if phase == "applying" and now == run["old"]:
        if run["affected"]:
            host.systemctl("start", *run["affected"])
            log(f"started {', '.join(run['affected'])}")
            stopped_file(task).unlink(missing_ok=True)
        return _apply_when_idle(host, task, run, log)
    if phase in ("applying", "merged", "restarted") and now == run["head"]:
        if phase == "restarted":
            return _change(host, task, run, log)
        with _canary_held(host, log) as canary_lock:
            return None if canary_lock is None else _change(host, task, run, log, canary_lock)
    if phase == "reverting" and now in (run["head"], run.get("revert")):
        return _rollback(host, task, run, log)
    _start_again(host, task, run["affected"], log)
    summary = f"The live main is {now[:12]}, which this deploy did not make; please check it."
    # A copy has one place per task, which the task's next run takes over: that run may replace or remove it once it
    # is queued (GitHub's main, by the watcher).
    owner = "GitHub's main" if task == MAIN else f"task {task}"
    until = f"until the next deploy of {owner} is queued"
    if _web_venv_copy(task).is_dir():
        summary += (f" The web backends' venv from before this deploy is kept at {_web_venv_copy(task)} {until}, to be "
                    f"renamed back to {WEB_VENV} by hand before then if it is needed.")
    if _dist_copy(task).is_dir():
        summary += (f" OpenClaw's dist from before this deploy is kept at {_dist_copy(task)} {until}, to be put back "
                    f"over {OPENCLAW_DIST} by hand (deploy.restore_tree) before then if it is needed.")
    return {"status": "failed", "summary": summary}


def _change(host: Host, task: str, run: Dict[str, Any], log: Callable[[str], None],
            canary_lock: Optional[ExitStack] = None) -> Optional[Dict[str, Any]]:
    """The switch window (unless the run restarted its units already), then the checks: the result, or None while the
    API's drain found a task. ``canary_lock`` holds the host canary lock for the window and is closed once the window
    is left, before the checks run their own canary. A failure once the tree moved is a rollback; one before it is
    raised."""
    try:
        if run["phase"] != "restarted":
            try:
                moved = _switch(host, task, run, "forward", log)
            finally:
                if canary_lock is not None:
                    canary_lock.close()
            if moved is None:
                return None
        checked = host.checks(run["affected"], run["baseline"])
    except Exception as exc:
        # A rollback only once the tree moved, by the live main; a main that cannot be read raises, and the run's
        # resume reads it.
        if run["phase"] not in CHANGING or _live_main(host.live) == run["old"]:
            raise
        checked = {"failure": f"applying the change failed ({str(exc)[:300]})", "canary": None}
    failure = checked["failure"]
    if failure is not None:
        log(f"verification failed: {failure}; reverting")
        _save(task, run, phase="reverting", failure=failure)
        return _rollback(host, task, run, log)
    old, head, restarted = run["old"], run["head"], run["affected"]
    _prune_venvs(host, run, log)
    drop_web_venv_copy(task)
    # A skipped canary never fails the deploy: Aura was busy, or it was inconclusive (its task lost the canary slot,
    # or another canary held the canary lock), as its reason says.
    reason = checked.get("canary_reason")
    if checked["canary"] == "ok":
        canary = "the canary passed"
    elif reason and reason.startswith(deploy_checks.INCONCLUSIVE):
        canary = f"the canary was inconclusive ({reason.removeprefix(deploy_checks.INCONCLUSIVE)})"
    else:
        canary = "the canary was skipped because Aura was busy"
    new_failing = checked.get("new_failing") or []
    tightened = (f" New or tightened readiness checks fail on this host: {', '.join(new_failing)}; they did not count "
                 "against the deploy." if new_failing else "")
    units = sorted(path[len(UNIT_DIR):] for _, path in changes(host.live, old, head) if path.startswith(UNIT_DIR))
    installs = (f" Files under {UNIT_DIR} changed ({', '.join(units)}): the deploy does not install them; an "
                "operator reviews them, runs ops/install_units.py, then --apply --head with the sha it printed, in "
                "an idle window." if units else "")
    return {"status": "deployed", **_shipped(host, run), "canary": checked["canary"],
            **({"canary_reason": reason} if reason else {}), "units": units, "new_failing": new_failing,
            "summary": f"Deployed {head[:12]} to main. Restarted {', '.join(restarted) or 'nothing'}; health and "
            f"readiness passed and {canary}.{_schema_sentences(task, run)}{tightened}{_replay_note(run)}{installs}"}


def _schema_sentences(task: str, run: Dict[str, Any]) -> str:
    """What a deployed run's summary says of rmp_db: the move its migration steps made, or that they left a database
    ahead of this tree as it is; and how far it is from the head's fingerprint. "" when none of these holds."""
    position, said = _position(task, run), ""
    if position is None:
        return said
    move, ahead, seconds = _moved(position), position["state"] == "ahead", [took for _, took in position["applied"]]
    if move:
        said = (f" rmp_db moved from {move[0]} to {move[1]} before the switch ({len(seconds)} "
                f"revision{'' if len(seconds) == 1 else 's'}, {sum(seconds):.1f} s)")
        said += f"; this tree does not have {move[1]}." if ahead else "."
    elif ahead:
        said = f" rmp_db is at {position['to']}, which this tree does not have; no revision ran."
    drift = [line for line in position["drift"] if not line.endswith(" (allowed)")]
    if drift:
        said += (f" rmp_db differs from the head's head.json in {len(drift)} way{'' if len(drift) == 1 else 's'} (the "
                 "migrate: drift: lines in deploy.log).")
    return said


def _replay_note(run: Dict[str, Any]) -> str:
    """The result summary's sentence when the run's replay of the running workflows could not run (``_replay_live``)."""
    return f" {run['replay']}" if run.get("replay") else ""


def _prune_venvs(host: Host, run: Dict[str, Any], log: Callable[[str], None]) -> None:
    """Once a run whose venv moved is deployed: every RMP venv but its recorded target and previous is deleted. A
    failure is logged; it never changes the result."""
    plan = run.get("venv")
    if not plan:
        return
    try:
        gone = host.prune(_venv_root(), {plan["target"], plan["previous"]})
    except Exception as exc:
        log(f"deleting the venvs other than {plan['target']} and {plan['previous']} failed: {exc}")
        return
    if gone:
        log(f"deleted the venvs {', '.join(gone)}")


def _shipped(host: Host, run: Dict[str, Any]) -> Dict[str, Any]:
    return {"old": run["old"], "head": run["head"], "restarted": run["affected"], "schema": run.get("schema"),
            "commits": _subjects(host.live, run["old"], run["head"]), **({"pr": run["pr"]} if run.get("pr") else {})}


def _rollback(host: Host, task: str, run: Dict[str, Any], log: Callable[[str], None]) -> Dict[str, Any]:
    """The revert window, the revert's pull request, then the re-check. The revert commit (the tree of ``old`` on top
    of ``head``) is made and recorded before the tree moves to it, so a resumed rollback finds it and moves the tree
    there, or finds the tree moved already. Once it exists, each step runs on its own: one that fails is named in the
    summary and the next still runs, so the revert always reaches GitHub. What the publish did is recorded, so a
    resumed rollback publishes no second time; only a publish that failed with an error is tried again. A revert
    window that raised before the host was back (``_reverted``: the tree at the revert commit, the venv link at the
    recorded previous venv, the web backends' venv copy renamed back, and OpenClaw's dist and policy undone when the
    forward window changed it) is not the end: once the revert is published, its error is raised, so the run keeps
    ``reverting``, the escape is counted, and the next idle pass resumes the window (three such escapes leave the run
    stuck, ``end_dead_runs``). The re-check leaves ``claude_direct`` out while the revert waits on GitHub: its clause
    that GitHub's main contains the live main fails until the revert merges there."""
    live, head, failure, restarted = host.live, run["head"], run["failure"], run["affected"]
    if not run.get("revert"):
        revert = _git(live, "-c", "user.name=RMP deploy", "-c", "user.email=rmp@aura.local", "commit-tree",
                      f"{run['old']}^{{tree}}", "-p", head, "-m",
                      f"Revert {head[:12]}: the deploy's checks failed ({failure[:200]})").strip()
        _save(task, run, revert=revert)
    revert, units = run["revert"], ", ".join(restarted) or "nothing"
    unmoved: Optional[Exception] = None
    try:
        _switch(host, task, run, "back", log)
        reverted = f", so I reverted main ({revert[:12]}) and restarted {units}"
    except Exception as exc:
        log(f"the revert window failed: {exc}")
        reverted = f"; reverting main to {revert[:12]} and restarting {units} failed ({str(exc)[:300]})"
        unmoved = None if _reverted(live, task, run) else exc
    published = run.get("published")
    if published is None or published["status"] == "failed":
        published = _publish_revert(host, revert, head, failure, log)
        _save(task, run, published=published)
    if unmoved is not None:
        log("the revert is not in place yet (the live main, the venv link, the web backends' venv or OpenClaw's dist "
            "and policy); the run keeps reverting, and the next idle pass resumes it")
        raise unmoved
    try:
        still = host.checks(restarted, run["baseline"],
                            ignore=() if published["status"] == "merged" else ("claude_direct",))["failure"]
    except Exception as exc:
        still = f"the checks failed ({str(exc)[:300]})"
    health = "Aura is healthy again" if still is None else f"the checks still fail: {still}"
    if published["status"] == "merged":
        github_now = f"GitHub's main is reverted too ({published['pr']['url']})"
    elif published.get("pr"):
        github_now = f"on GitHub the revert waits in {published['pr']['url']} (its test check is {published['check']})"
    else:
        github_now = f"the revert is not on GitHub yet ({published['error']})"
    move = schema_move(task, run)
    schema = (f" rmp_db stays at {move[1]}, ahead of the reverted code (ordering rule 17); no PR that adds a revision "
              f"merges until the one that re-lands {move[1]}'s revision files (rule 46)." if move else "")
    shutil.rmtree(_web_venv_failed(task), ignore_errors=True)
    drop_web_venv_copy(task)
    return {"status": "rolled_back", **_shipped(host, run), "revert": revert, "revert_pr": published, "error": failure,
            "summary": f"Deploying {head[:12]} failed its checks ({failure}){reverted}; {health}; {github_now}."
            f"{_replay_note(run)}{schema}"}


def _reverted(live: Path, task: str, run: Dict[str, Any]) -> bool:
    """Whether a revert window that raised left the host where the revert puts it: the live main at the revert commit
    (False when it cannot be read), the venv link at the recorded previous venv, the web backends' venv copy from
    before the change renamed back, and OpenClaw's side undone when the forward window changed it (its dist restored
    and the policy applied again, ``openclaw_back``)."""
    return (_main_at(live, run["revert"]) and not _venv_moved(live, run) and not _web_venv_copy(task).exists()
            and run.get("openclaw_back") is not False)


def _install_blocked(host: Host, old: str, head: str, run: Dict[str, Any],
                     log: Callable[[str], None]) -> Optional[Dict[str, Any]]:
    """A blocked result naming what must be installed on the host before ``head`` deploys over ``old``
    (``install_gaps``, in ``needs_install``), or None when nothing must. The watcher queues a head of GitHub's main
    blocked this way again once it is installed."""
    gaps = install_gaps(host.live, old, head, changes(host.live, old, head), host, log=log)
    if not gaps:
        return None
    summary = (f"{', '.join(gaps)} must be installed on the host before this deploy (rule 18), so nothing was "
               "deployed; main is unchanged.")
    if run.get("merge"):
        summary += " GitHub's main has the change; it goes live with GitHub's main once that is installed."
    return {"status": "blocked", **({"pr": run["pr"]} if run.get("pr") else {}), "needs_install": gaps,
            "summary": summary}


def _drift(live: Path, old: str) -> Optional[Dict[str, Any]]:
    """A blocked result when any mirror holds a hand edit, whether or not the change touches that mirror."""
    for prefix, target in MIRRORS:
        drift = drifted(live, old, prefix, target)
        if drift:
            return {"status": "blocked", "summary": f"The live copy of {prefix} was edited by hand ({', '.join(drift[:5])}), "
                    "so nothing was deployed; main is unchanged."}
    return None


def _is_ancestor(live: Path, old: str, head: str) -> bool:
    try:
        _git(live, "merge-base", "--is-ancestor", old, head)
    except RuntimeError:
        return False
    return True


def _subjects(live: Path, old: str, head: str) -> List[str]:
    return _git(live, "log", "--format=%s", f"{old}..{head}").splitlines()[:20]


def _publish_revert(host: Host, revert: str, head: str, failure: str, log: Callable[[str], None]) -> Dict[str, Any]:
    """The live revert onto GitHub's main through a pull request of its own. A merge commit, not a squash, keeps the
    live main an ancestor of GitHub's, so the next deploy fast-forwards."""
    try:
        return host.land(revert, f"aura/revert-{head[:12]}", f"Revert {head[:12]}: the deploy's checks failed",
                         f"RMP deployed {head[:12]}, its checks failed ({failure[:300]}), and RMP reverted the live code at "
                         "once. This brings GitHub's main to the same state.", "merge")
    except Exception as exc:
        log(f"publishing the revert failed: {exc}")
        return {"status": "failed", "error": str(exc)[:300]}
