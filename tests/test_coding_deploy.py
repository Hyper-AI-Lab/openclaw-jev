"""Shipping approved changes against hermetic repos: the live repo, its GitHub remote, the review repository, mirrors.

git runs for real; the host's systemctl, checks and the gate's probes are a recording fake, and so is the launcher's
systemd-run. The live repo's venv is a real directory, as before the first switch; the venvs are built and switched on
tmp_path, with the venv creation and pip a recording fake.
"""
import asyncio
import fcntl
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic.script import ScriptDirectory

from app.coding import deploy, units, venvs, verify, workspace
from app.db import migrate
from app.production import backup_manifest, canary_sentinel
from tests.backup_fixture import NOON, make_backup

# The end-to-end tests of the migration step, at the end, run on its throwaway server.
pytest_plugins = ["tests.postgres_fixture"]

ROOT = Path(__file__).resolve().parents[1]
BASE = {"app/a.py": "A = 1\n", "worker.py": "W = 1\n", "requirements.txt": "x==1\n", "plugins/p/index.js": "v1\n",
        "plugins/p/old.js": "gone soon\n", "web-stack/backends/w.py": "W = 1\n",
        "ops/systemd/aura-x.service": "[Service]\n", ".cursor/rules/r.mdc": "rule v1\n", "docs/d.md": "docs\n"}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def write(root: Path, files: dict, deletes=()):
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for path in deletes:
        (root / path).unlink()


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    live, origin, review, scratch = tmp_path / "live", tmp_path / "origin.git", tmp_path / "review.git", tmp_path / "scratch"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(live))
    # The live checkout's venv: a real directory, untracked, as production's before the first switch.
    (live / ".git" / "info").mkdir(exist_ok=True)
    with open(live / ".git" / "info" / "exclude", "a") as exclude:
        exclude.write("venv\nvenv.tmp\n")
    write(live, {"venv/bin/python": "production's\n"})
    write(live, BASE)
    old = commit(live, "base")
    git(live, "remote", "add", "origin", str(origin))
    git(live, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", "--bare", str(live), str(review))
    mirrors = []
    for prefix in ("plugins/", "web-stack/", ".cursor/rules/"):
        target = tmp_path / "mirror" / prefix.strip("/").replace("/", "_")
        for path, text in BASE.items():
            if path.startswith(prefix):
                write(target, {path[len(prefix):]: text})
                # The committed mode, whatever the umask: RMP's own test runs use 0077.
                (target / path[len(prefix):]).chmod(0o644)
        mirrors.append((prefix, target))
    monkeypatch.setattr(deploy, "MIRRORS", tuple(mirrors))
    monkeypatch.setattr(deploy, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(deploy, "CODE_RELOAD_LOCK", tmp_path / "code-reload.lock")
    monkeypatch.setattr(deploy, "CANARY_LOCK", tmp_path / "canary.lock")
    monkeypatch.setattr(venvs, "VENVS_ROOT", tmp_path / "venvs")
    # OpenClaw's dist, which a change of its patches copies, patches and restores (absent until a test makes it).
    monkeypatch.setattr(deploy, "OPENCLAW_DIST", tmp_path / "openclaw" / "dist")
    # The host files the deploy compares with their repo copies, installed on tmp_path (none installed yet).
    monkeypatch.setattr(deploy, "HOST_INSTALLED", tuple(
        (source, tmp_path / "host" / str(installed).lstrip("/")) for source, installed in deploy.HOST_INSTALLED))
    # Noon and a backup an hour old, so that a head with revision files waits only where a test sets the wait up.
    monkeypatch.setattr(deploy, "_utcnow", lambda: NOON)
    monkeypatch.setenv("RMP_BACKUP_ROOT", str(tmp_path / "backups"))
    make_backup(tmp_path / "backups", age_h=1)
    venv_runs = []

    def run(argv, *, cwd=None, timeout):
        # The venv creation makes its python; the install and pip check do nothing.
        venv_runs.append(argv)
        if argv[:3] == ["python3", "-m", "venv"]:
            write(Path(argv[3]), {"bin/python": "built\n"})

    monkeypatch.setattr(venvs, "run", run)

    def change(files: dict, deletes=(), on=None) -> str:
        if scratch.exists():
            subprocess.run(["rm", "-rf", str(scratch)], check=True)
        git(tmp_path, "clone", "-q", str(live), str(scratch))
        git(scratch, "checkout", "-q", on or "main")
        write(scratch, files, deletes)
        head = commit(scratch, "the approved change")
        git(scratch, "push", "-q", str(review), f"{head}:refs/aura/head")
        git(live, "fetch", "-q", str(review), f"+{head}:refs/aura/t1")
        return head

    job = workspace.Job(task_id="t1", repo="rmp", branch="aura/t1-x", base=old, source=str(live), checkout=str(tmp_path / "job"),
                        review=str(review), created_at="2026-10-02T00:00:00+00:00")
    return SimpleNamespace(live=live, origin=origin, review=review, old=old, change=change, job=job,
                           mirror=dict(mirrors), tmp=tmp_path, link=live / "venv", kinds=tmp_path / "venvs" / "rmp",
                           venv_runs=venv_runs, backups=tmp_path / "backups")


def step_output(state, start, *revisions, drift=(), error=None, result=True):
    """What the wrapper (app/db/migrate.py) prints when it finds rmp_db in ``state`` at ``start`` and commits
    ``revisions``, 0.1 s each: its state line, a line for each commit, ``error`` and, unless ``result`` is False (a
    kill came first), the result."""
    end = revisions[-1] if revisions else start
    lines = [f"migrate: state {state} {start or 'none'}", "migrate: preflight: pg_dump sessions: none",
             *(f"migrate: committed {revision} (0.1 s)" for revision in revisions)]
    if error:
        lines.append(f"migrate: {error}")
    if result:
        lines.append("migrate-result: " + json.dumps({
            "state": state, "from": start, "to": end, "applied": [[revision, 0.1] for revision in revisions],
            "drift": list(drift), "error": error}))
    return "".join(f"{line}\n" for line in lines)


class FakeHost(deploy.Host):
    """GitHub is the origin repo: a pull request that merges is pushed onto its main as it is.

    The gate's probes answer from ``units`` (the deploy units running), ``held`` (the code-reload lock) and ``busy``
    (the idle counts in turn, then 0; an exception in it is raised); each count is recorded. CI's check on a commit
    answers from ``ci``, by commit, else "success". ``kill_at`` (a systemctl verb, or "switch_venv", and n) kills the
    unit at its n-th call of that kind: ``deploy.Interrupted`` is raised there, once, before the call is made.
    ``merged`` is GitHub's record of the pull requests that merged, by branch, which a land adds to; hosts can share
    it. The venv steps run ``venvs`` for real on tmp_path (``repos``) and are recorded: a build with the lock files
    it was given, a switch with the live main it saw, a prune with what it keeps. The installed host files are read
    for real on tmp_path (``repos``) and recorded; the installed Claude Code is ``claude``, (version, sha256), and
    settings.json's own ``coding`` is ``settings``. The replay of the running workflows answers from ``replays``, a
    result for each call in turn (the head's tree, then the live one), then nothing running; each call is recorded
    with its venv and the tree's ``app/a.py``. The migration step answers from ``steps``, for each call in turn
    (its exit code, or the exception that ends it, and what its wrapper printed first), then finds rmp_db at head;
    each call is recorded with its interpreter and the tree's ``app/a.py``. OpenClaw's policy step and its patch step
    are recorded with the live main they saw; the patch step edits ``deploy.OPENCLAW_DIST`` (``patch``, a function of
    the dist), then raises ``patch_failure`` when one is given."""

    def __init__(self, live, *, busy=(), checks=(), lands=(), units=(), held=False, ci=None, kill_at=None,
                 merged=None, claude=(None, None), settings=None, replays=(), steps=(), patch=None,
                 patch_failure=None):
        super().__init__(live, repo="Hyper-AI-Lab/openclaw-jev")
        self.calls, self.busy, self.results, self.lands = [], list(busy), list(checks), list(lands)
        self.units, self.held, self.ci = list(units), held, dict(ci or {})
        self.kill_at = list(kill_at) if kill_at else None
        self.merged = {} if merged is None else merged
        self.claude, self.settings, self.replays = claude, dict(settings or {}), list(replays)
        self.steps = list(steps)
        self.patch, self.patch_failure = patch, patch_failure

    def active_user_tasks(self):
        count = self.busy.pop(0) if self.busy else 0
        self.calls.append(("count", count))
        if isinstance(count, Exception):
            raise count
        return count

    def deploy_units(self):
        return list(self.units)

    def reload_lock_held(self):
        return self.held

    def die(self, kind, *args):
        if self.kill_at and kind == self.kill_at[0]:
            self.kill_at[1] -= 1
            if self.kill_at[1] == 0:
                self.kill_at = None
                raise deploy.Interrupted(f"killed at {' '.join(map(str, args))}")

    def systemctl(self, *args):
        self.die(args[0], "systemctl", *args)
        self.calls.append(("systemctl", *args))

    def build_venv(self, target, lock):
        self.calls.append(("build_venv", str(target), sorted(path.name for path in lock.iterdir())))
        return super().build_venv(target, lock)

    def switch_venv(self, link, target, kind_root, adopt=None):
        self.die("switch_venv", "switch_venv", target)
        self.calls.append(("switch_venv", str(target), git(self.live, "rev-parse", "main")))
        super().switch_venv(link, target, kind_root, adopt)

    def prune(self, kind_root, keep):
        self.calls.append(("prune", tuple(sorted(keep))))
        return super().prune(kind_root, keep)

    def install_web_stack(self):
        self.calls.append(("install_web_stack",))

    def land(self, commit, branch, title, body, method):
        self.calls.append(("land", branch, method))
        pr = {"number": len(self.calls), "url": f"https://github.com/Hyper-AI-Lab/openclaw-jev/pull/{len(self.calls)}"}
        outcome = self.lands.pop(0) if self.lands else "merged"
        if isinstance(outcome, Exception):
            raise outcome
        if outcome != "merged":
            return {"status": "blocked", "pr": pr, "check": outcome}
        git(self.live, "push", "-q", "origin", f"{commit}:refs/heads/main")
        self.merged[branch] = {"commit": commit, "pr": pr, "merge": commit}
        return {"status": "merged", "pr": pr, "merge": commit}

    def merged_pull(self, commit, branch):
        self.calls.append(("merged_pull", branch))
        found = self.merged.get(branch)
        return {"pr": found["pr"], "merge": found["merge"]} if found and found["commit"] == commit else None

    def wait_check(self, sha):
        self.calls.append(("wait_check", sha))
        return self.ci.get(sha, "success")

    def readiness_report(self):
        return {"telemetry": "fail"}

    def checks(self, restarted, baseline, *, ignore=()):
        self.calls.append(("checks", tuple(restarted), tuple(baseline), *([tuple(ignore)] if ignore else [])))
        return self.results.pop(0) if self.results else {"failure": None, "canary": "ok"}

    def installed_sha256(self, path):
        self.calls.append(("installed", str(path)))
        return super().installed_sha256(path)

    def coding_settings(self):
        return dict(self.settings)

    def installed_claude(self):
        self.calls.append(("installed_claude",))
        return self.claude

    def apply_openclaw_policy(self):
        self.calls.append(("apply_policy", git(self.live, "rev-parse", "main")))
        return '["agents.defaults.model.primary"]'

    def patch_openclaw(self):
        self.calls.append(("patch_openclaw", git(self.live, "rev-parse", "main")))
        if self.patch:
            self.patch(deploy.OPENCLAW_DIST)
        if self.patch_failure:
            raise self.patch_failure

    def replay(self, tree, *, venv):
        which = "live" if tree == self.live else "head"
        self.calls.append(("replay", which, str(venv), (tree / "app" / "a.py").read_text()))
        return self.replays.pop(0) if self.replays else {"replayed": [], "failed": {}, "unregistered": {}}

    def migrate(self, tree, python, out):
        self.calls.append(("migrate", str(python), (tree / "app" / "a.py").read_text()))
        ended, printed = self.steps.pop(0) if self.steps else (0, step_output("at_head", "0001_baseline"))
        out.write_text(printed)
        if isinstance(ended, BaseException):
            raise ended
        return ended


def spec(repos, head):
    return {"task_id": "t1", "old": repos.old, "head": head, "branch": "aura/t1-x", "title": "The approved change",
            "body": "Body"}


def switched(*units):
    """The systemctl calls of a switch window over ``units``: rmp-api stops first, then the others, then all start."""
    others = [unit for unit in units if unit != "rmp-api"]
    return [*([("systemctl", "stop", "rmp-api")] if "rmp-api" in units else []),
            *([("systemctl", "stop", *others)] if others else []), ("systemctl", "start", *units)]


def test_a_reviewed_change_lands_through_a_pull_request_then_syncs_and_restarts_only_what_changed(repos):
    head = repos.change({"app/a.py": "A = 2\n", "plugins/p/index.js": "v2\n", "web-stack/backends/w.py": "W = 2\n",
                         ".cursor/rules/r.mdc": "rule v2\n", "docs/d.md": "more docs\n"}, deletes=["plugins/p/old.js"])
    host = FakeHost(repos.live)
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)

    assert result["status"] == "deployed" and result["pr"]["url"].startswith("https://github.com/")
    assert "health and readiness passed and the canary passed" in result["summary"]
    assert ("land", "aura/t1-x", "squash") in host.calls and result["commits"] == ["the approved change"]
    assert git(repos.live, "rev-parse", "main") == head == git(repos.origin, "rev-parse", "main")
    plugins, web, rules = repos.mirror["plugins/"], repos.mirror["web-stack/"], repos.mirror[".cursor/rules/"]
    assert (plugins / "p" / "index.js").read_text() == "v2\n" and not (plugins / "p" / "old.js").exists()
    assert (web / "backends" / "w.py").read_text() == "W = 2\n" and (rules / "r.mdc").read_text() == "rule v2\n"
    services = ("aura-web-backends", "openclaw-gateway", "rmp-api", "rmp-worker")
    assert [c for c in host.calls if c[0] in ("systemctl", "pip")] == switched(*services)
    assert ("checks", services, ("telemetry",)) in host.calls


def built_venv(task="t1") -> Path:
    """The venv a run's lock files name: under the venvs root, the first 16 hex of their lock hash."""
    return venvs.VENVS_ROOT / "rmp" / venvs.lock_hash(deploy.RUNS_DIR / task / "lock")[:16]


def test_requirements_are_installed_before_the_restart_and_unit_files_are_not(repos):
    head = repos.change({"requirements.txt": "x==2\n", "ops/systemd/aura-x.service": "[Service]\nNice=5\n"})
    host = FakeHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    # The head's requirements are built into a venv of their own before anything stops, and the live venv link is
    # switched to it while the units are stopped.
    target = built_venv()
    assert [c[:2] for c in host.calls if c[0] in ("systemctl", "build_venv", "switch_venv")] == [
        ("build_venv", str(target)), ("systemctl", "stop"), ("systemctl", "stop"), ("switch_venv", str(target)),
        ("systemctl", "start")]
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("rmp-api", "rmp-worker")
    assert os.readlink(repos.link) == str(target)
    assert (deploy.RUNS_DIR / "t1" / "lock" / "requirements.txt").read_text() == "x==2\n"
    assert deploy.restarts_for(["requirements-dev.txt"]) == ["rmp-api", "rmp-worker"]


def test_a_unit_file_change_is_never_installed_or_restarted(repos, monkeypatch):
    target = repos.tmp / "etc-systemd-system"
    target.mkdir()
    monkeypatch.setattr(deploy, "UNIT_TARGET", target)
    head = repos.change({"ops/systemd/aura-x.service": "[Service]\nNice=5\n", "systemd/aura-y.service": "[Service]\n"})
    host = FakeHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    assert list(target.iterdir()) == []
    assert not [c for c in host.calls if c[0] == "systemctl"]


def test_a_deploy_that_changes_a_unit_file_names_it(repos):
    head = repos.change({"ops/systemd/aura-x.service": "[Service]\nNice=5\n"})
    result = deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "deployed" and result["units"] == ["aura-x.service"]
    assert result["summary"].endswith("Files under ops/systemd/ changed (aura-x.service): the deploy does not "
                                      "install them; an operator reviews them, runs ops/install_units.py, then "
                                      "--apply --head with the sha it printed, in an idle window.")

    repos.old = head
    head = repos.change({"ops/systemd/enabled-units.txt": "aura-x.service\n"})
    result = deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "deployed" and result["units"] == ["enabled-units.txt"]
    assert "(enabled-units.txt)" in result["summary"]

    repos.old = head
    head = repos.change({"ops/systemd/z.service": "[Service]\n", "ops/systemd/a.service.d/10-x.conf": "[Service]\n"},
                        deletes=["ops/systemd/aura-x.service"])
    result = deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "deployed"
    assert result["units"] == ["a.service.d/10-x.conf", "aura-x.service", "z.service"]

    repos.old = head
    head = repos.change({"ops/systemd/aura-x.service": "[Service]\nNice=10\n"})
    host = FakeHost(repos.live, checks=[{"failure": "health failed", "canary": None},
                                        {"failure": None, "canary": "ok"}])
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and "units" not in result and "ops/systemd/" not in result["summary"]


def test_a_hand_edited_mirror_blocks_the_deploy_before_main_moves(repos):
    (repos.mirror["plugins/"] / "p" / "index.js").write_text("patched by hand\n")
    head = repos.change({"plugins/p/index.js": "v2\n"})
    host = FakeHost(repos.live)
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)

    assert result["status"] == "blocked" and "plugins/p/index.js" in result["summary"]
    assert git(repos.live, "rev-parse", "main") == repos.old == git(repos.origin, "rev-parse", "main")
    assert not [c for c in host.calls if c[0] in ("systemctl", "land")]


def test_a_mirror_that_is_only_behind_is_updated(repos):
    write(repos.live, {"web-stack/backends/w.py": "W = 2\n"})
    repos.old = commit(repos.live, "a change the mirror never got")
    head = repos.change({"web-stack/backends/w.py": "W = 3\n"})
    result = deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "deployed" and (repos.mirror["web-stack/"] / "backends" / "w.py").read_text() == "W = 3\n"


def test_a_full_reconcile_converges_a_stale_mirror_file_outside_the_change(repos):
    write(repos.live, {"web-stack/backends/w.py": "W = 2\n"})
    repos.old = commit(repos.live, "a change the mirror never got")
    head = repos.change({"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live)
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert result["status"] == "deployed"
    assert (repos.mirror["web-stack/"] / "backends" / "w.py").read_text() == "W = 2\n"
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("aura-web-backends", "rmp-api", "rmp-worker")


def test_a_hand_edit_in_a_mirror_the_change_does_not_touch_blocks_the_deploy(repos):
    (repos.mirror[".cursor/rules/"] / "r.mdc").write_text("edited by hand\n")
    head = repos.change({"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live)
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert result["status"] == "blocked" and ".cursor/rules/r.mdc" in result["summary"]
    assert git(repos.live, "rev-parse", "main") == repos.old == git(repos.origin, "rev-parse", "main")
    assert not [c for c in host.calls if c[0] in ("systemctl", "land")]


def test_a_reconcile_restores_a_mirror_files_mode(repos):
    index = repos.mirror["plugins/"] / "p" / "index.js"
    index.chmod(0o600)
    head = repos.change({"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    assert oct(index.stat().st_mode & 0o777) == oct(0o644) and index.read_text() == "v1\n"
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("openclaw-gateway", "rmp-api", "rmp-worker")


def test_an_executable_mirror_file_lands_at_0755_and_is_then_left_alone(repos):
    write(repos.live, {"web-stack/run-local.sh": "#!/bin/sh\n"})
    (repos.live / "web-stack" / "run-local.sh").chmod(0o755)
    repos.old = commit(repos.live, "an executable the mirror never got")
    head = repos.change({"app/a.py": "A = 2\n"})
    assert deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)["status"] == "deployed"
    script = repos.mirror["web-stack/"] / "run-local.sh"
    assert oct(script.stat().st_mode & 0o777) == oct(0o755) and script.read_text() == "#!/bin/sh\n"

    repos.old = head
    head = repos.change({"app/a.py": "A = 3\n"})
    host = FakeHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    assert oct(script.stat().st_mode & 0o777) == oct(0o755)
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("rmp-api", "rmp-worker")


def test_a_missing_mirror_file_is_restored_not_refused(repos):
    index = repos.mirror["plugins/"] / "p" / "index.js"
    index.unlink()
    (repos.mirror["plugins/"] / "p" / "notes.txt").write_text("the host's own file\n")
    head = repos.change({"plugins/p/old.js": "still here\n"})
    result = deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "deployed" and index.read_text() == "v1\n"
    assert (repos.mirror["plugins/"] / "p" / "old.js").read_text() == "still here\n"
    assert (repos.mirror["plugins/"] / "p" / "notes.txt").read_text() == "the host's own file\n"


def test_a_live_copy_git_cannot_read_fails_with_gits_reason(repos):
    with pytest.raises(RuntimeError, match="^git hash-object --no-filters failed: .*absent"):
        deploy.blob_ids(repos.live, [repos.tmp / "absent"])


def test_failed_checks_revert_main_at_once_restore_the_mirrors_restart_and_land_the_revert_by_merge_commit(repos):
    head = repos.change({"app/a.py": "A = 2\n", "plugins/p/index.js": "v2\n"}, deletes=["plugins/p/old.js"])
    host = FakeHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}, {"failure": None, "canary": "ok"}])
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)

    revert = git(repos.live, "rev-parse", "main")
    assert result["status"] == "rolled_back" and result["revert"] == revert and "Aura is healthy again" in result["summary"]
    assert "GitHub's main is reverted too" in result["summary"] and result["revert_pr"]["status"] == "merged"
    assert ("land", f"aura/revert-{head[:12]}", "merge") in host.calls
    assert git(repos.live, "rev-parse", f"{revert}^{{tree}}") == git(repos.live, "rev-parse", f"{repos.old}^{{tree}}")
    assert git(repos.origin, "rev-parse", "main") == revert
    plugins = repos.mirror["plugins/"]
    assert (plugins / "p" / "index.js").read_text() == "v1\n" and (plugins / "p" / "old.js").read_text() == "gone soon\n"
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("openclaw-gateway", "rmp-api", "rmp-worker") * 2


def test_main_moving_while_the_deploy_waited_deploys_nothing(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    write(repos.live, {"docs/d.md": "another deploy\n"})
    moved = commit(repos.live, "another deploy")
    result = deploy.self_deploy(spec(repos, head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "failed" and "main moved" in result["summary"] and git(repos.live, "rev-parse", "main") == moved


def main_spec(head):
    return {"task_id": deploy.MAIN, "source": "github", "head": head, "ci": "success"}


def test_a_deploy_of_githubs_main_ships_the_commit_ci_passed_and_then_finds_nothing_new(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    host = FakeHost(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "deployed" and result["commits"] == ["the approved change"] and "pr" not in result
    assert result["units"] == [] and "ops/systemd/" not in result["summary"]
    assert git(repos.live, "rev-parse", "main") == head and not [c for c in host.calls if c[0] == "land"]
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("rmp-api", "rmp-worker")

    again = deploy.self_deploy(main_spec(head), FakeHost(repos.live), log=lambda m: None)
    assert again["status"] == "unchanged" and "already live" in again["summary"] and again["restarted"] == []


def test_a_live_main_with_commits_github_lacks_is_never_deployed_over(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    write(repos.live, {"docs/d.md": "edited on the server\n"})
    local = commit(repos.live, "a commit only the live repo has")
    result = deploy.self_deploy(main_spec(head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "blocked" and "lacks" in result["summary"] and git(repos.live, "rev-parse", "main") == local


def test_a_hand_edit_in_any_mirror_blocks_a_deploy_of_githubs_main(repos):
    rule = repos.mirror[".cursor/rules/"] / "r.mdc"
    rule.write_text("edited by hand\n")
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    host = FakeHost(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "blocked" and ".cursor/rules/r.mdc" in result["summary"]
    assert git(repos.live, "rev-parse", "main") == repos.old and rule.read_text() == "edited by hand\n"
    assert not [c for c in host.calls if c[0] == "systemctl"]


def test_a_reviewed_change_whose_pull_request_fails_ci_deploys_nothing(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live, lands=["failure"])
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert result["status"] == "blocked" and "is failure" in result["summary"] and result["pr"]["url"]
    assert git(repos.live, "rev-parse", "main") == repos.old == git(repos.origin, "rev-parse", "main")
    assert not [c for c in host.calls if c[0] == "systemctl"]


def test_a_rollback_whose_revert_cannot_reach_github_says_so(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live, checks=[{"failure": "health failed", "canary": None}, {"failure": None, "canary": "ok"}],
                    lands=["merged", RuntimeError("GitHub is down")])
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and "the revert is not on GitHub yet (GitHub is down)" in result["summary"]
    assert git(repos.origin, "rev-parse", "main") == head != git(repos.live, "rev-parse", "main")


def test_the_approved_commit_must_fast_forward_main(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    assert deploy.fetch_approved(repos.job, head, live=repos.live) == {"status": "ready", "old": repos.old}
    assert git(repos.live, "rev-parse", "refs/aura/t1") == head
    write(repos.live, {"docs/d.md": "another deploy\n"})
    moved = commit(repos.live, "another deploy")
    assert deploy.fetch_approved(repos.job, head, live=repos.live) == {"status": "needs_rebase", "main": moved}


def test_a_rebase_gets_todays_main_in_a_bundle_and_as_the_review_base(repos, monkeypatch):
    monkeypatch.setattr(deploy, "BUNDLES_DIR", repos.tmp / "bundles")
    monkeypatch.setattr(workspace, "RUNS_DIR", repos.tmp / "runs")
    workspace.job_file("t1").parent.mkdir(parents=True)
    write(repos.live, {"docs/d.md": "another deploy\n"})
    moved = commit(repos.live, "another deploy")

    job = deploy.refresh_base(repos.job, live=repos.live)
    bundle = repos.tmp / "bundles" / "t1" / "main.bundle"
    assert job.base == moved and json.loads(workspace.job_file("t1").read_text())["base"] == moved
    assert moved in git(repos.tmp, "bundle", "list-heads", str(bundle)) and oct(bundle.stat().st_mode)[-3:] == "644"
    assert git(repos.review, "rev-parse", "refs/aura/base") == moved


def test_a_pull_request_pushes_the_branch_and_opens_the_pr_with_the_token(repos, monkeypatch):
    github = repos.tmp / "github.git"
    git(repos.tmp, "init", "-q", "--bare", str(github))
    token = repos.tmp / "github_pat"
    token.write_text("fake-token\n")
    seen = repos.tmp / "gh.json"
    gh = repos.tmp / "gh"
    gh.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                  f"json.dump({{'argv': sys.argv[1:], 'token': os.environ.get('GH_TOKEN')}}, open({str(seen)!r}, 'w'))\n"
                  "print('https://github.com/Hyper-AI-Lab/agentic-design/pull/7')\n")
    gh.chmod(0o755)
    monkeypatch.setattr(workspace, "remote_url", lambda remote: str(github))
    monkeypatch.setattr(workspace, "TOKEN_FILE", token)
    head = repos.change({"app/a.py": "A = 2\n"})
    entry = {"remote": "Hyper-AI-Lab/agentic-design", "branch": "main"}

    result = deploy.open_pull_request(repos.job, head, entry, "Fix the greeting", "Body", gh=str(gh))
    assert result["status"] == "pr_opened" and result["url"].endswith("/pull/7")
    assert git(github, "rev-parse", "refs/heads/aura/t1-x") == head
    called = json.loads(seen.read_text())
    assert called["token"] == "fake-token"
    assert called["argv"][:2] == ["pr", "create"] and ["--head", "aura/t1-x"] == called["argv"][4:6]

    gh.write_text("#!/bin/sh\necho 'a pull request for branch aura/t1-x already exists' >&2\nexit 1\n")
    failed = deploy.open_pull_request(repos.job, head, entry, "Fix the greeting", "Body", gh=str(gh))
    assert failed["status"] == "failed" and "already exists" in failed["summary"]


@pytest.fixture
def systemd_run(monkeypatch):
    """systemd-run and systemctl's unit list and stop as the launcher and an abort call them: each start's argv is
    recorded, or raises while ``fail`` is set, ``units`` are the deploy units, listed when the list asks for their
    state (a name is active; a (name, state) pair has that state), and each unit stopped is recorded in ``stopped``,
    after which ``on_stop`` runs (the unit's own end on the stop's SIGTERM). Every other command runs for real."""
    real, state = subprocess.run, SimpleNamespace(argvs=[], fail=False, units=[], stopped=[], on_stop=None)

    def run(argv, **kwargs):
        if argv[:2] == ["systemctl", "list-units"]:
            wanted = next(arg for arg in argv if arg.startswith("--state=")).split("=", 1)[1].split(",")
            units = [(unit, "active") if isinstance(unit, str) else unit for unit in state.units]
            return SimpleNamespace(returncode=0, stderr="", stdout="".join(
                f"{unit} loaded {active} running Deploy\n" for unit, active in units if active in wanted))
        if argv[:2] == ["systemctl", "stop"]:
            state.stopped += argv[2:]
            if state.on_stop:
                state.on_stop()
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[:1] != ["systemd-run"]:
            return real(argv, **kwargs)
        if state.fail:
            raise subprocess.CalledProcessError(1, argv)
        state.argvs.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(deploy.subprocess, "run", run)
    return state


def test_the_hand_off_queues_once_and_launches_when_the_gate_is_open(repos, systemd_run, monkeypatch):
    lock = repos.tmp / "code-reload.lock"
    monkeypatch.setattr(deploy, "CODE_RELOAD_LOCK", lock)
    counts = []
    monkeypatch.setattr(canary_sentinel, "count_active_user_tasks_sync", lambda *, strict=False: counts.append(strict) or 0)
    the_spec = {"task_id": "t1", "old": repos.old, "head": "c" * 40}
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert deploy.hand_off(the_spec, live=repos.live) == "aura-deploy-t1"
    assert systemd_run.argvs == [] and counts == []
    assert deploy.hand_off(the_spec, live=repos.live) == "aura-deploy-t1" and counts == [True]
    systemd_run.units = ["aura-deploy-t1.service"]
    assert deploy.hand_off(the_spec, live=repos.live) == "aura-deploy-t1" and len(systemd_run.argvs) == 1
    argv = systemd_run.argvs[0]
    assert argv[:2] == ["systemd-run", "--unit=aura-deploy-t1"] and not any(a.startswith("--uid") for a in argv)
    assert "--property=RuntimeMaxSec=10800" in argv
    assert "--property=EnvironmentFile=-/etc/rmp/rmp.env" in argv and argv[-2:] == [
        str(repos.live / "ops" / "coding_deploy.py"), str(deploy.spec_file("t1"))]
    assert json.loads(deploy.spec_file("t1").read_text())["head"] == "c" * 40
    run = json.loads(deploy.state_file("t1").read_text())
    assert {key: run[key] for key in ("phase", "attempt", "launches")} == {"phase": "queued", "attempt": 0, "launches": 1}
    assert oct(deploy.spec_file("t1").parent.stat().st_mode & 0o777) == oct(0o700)


def test_a_failed_launch_from_the_hand_off_leaves_the_run_queued(repos, systemd_run, monkeypatch):
    host = FakeHost(repos.live)
    monkeypatch.setattr(deploy, "Host", lambda live: host)
    systemd_run.fail = True
    assert deploy.hand_off({"task_id": "t1", "old": repos.old, "head": "c" * 40}, live=repos.live) == "aura-deploy-t1"
    run = json.loads(deploy.state_file("t1").read_text())
    assert run["phase"] == "queued" and run["launches"] == 0 and systemd_run.argvs == []
    systemd_run.fail = False
    assert deploy.next_deploy(host) == "aura-deploy-t1" and len(systemd_run.argvs) == 1
    assert json.loads(deploy.state_file("t1").read_text())["launches"] == 1


def test_a_queued_run_takes_a_new_head_and_a_run_past_queued_keeps_its_own(repos):
    deploy.queue({"task_id": "t1", "old": repos.old, "head": "c" * 40})
    queued = deploy.state_file("t1").read_text()
    assert deploy.queue({"task_id": "t1", "old": repos.old, "head": "c" * 40}) == "aura-deploy-t1"
    assert deploy.state_file("t1").read_text() == queued
    deploy.queue({"task_id": "t1", "old": repos.old, "head": "d" * 40})
    assert json.loads(deploy.spec_file("t1").read_text())["head"] == "d" * 40
    run = json.loads(deploy.state_file("t1").read_text())
    deploy.write_json(deploy.state_file("t1"), {**run, "phase": "landed"})
    with pytest.raises(RuntimeError, match="^a deploy of t1 is in progress$"):
        deploy.queue({"task_id": "t1", "old": repos.old, "head": "e" * 40})
    assert deploy.queue({"task_id": "t1", "old": repos.old, "head": "d" * 40}) == "aura-deploy-t1"
    assert json.loads(deploy.spec_file("t1").read_text())["head"] == "d" * 40

    deploy.state_file("t1").unlink()
    assert deploy.queue({"task_id": "t1", "old": repos.old, "head": "d" * 40}) == "aura-deploy-t1"
    assert not deploy.state_file("t1").exists()


def test_a_deploy_of_githubs_main_starts_once_while_one_is_waiting(repos, github_ci, systemd_run):
    first = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live)
    assert deploy.watch_main(host) == "aura-deploy-main"
    host.units = ["aura-deploy-main.service"]
    later = repos.change({"app/a.py": "A = 3\n"}, on=first)
    git(repos.live, "push", "-q", "origin", f"{later}:refs/heads/main")
    assert deploy.watch_main(host) is None and len(systemd_run.argvs) == 1
    host.units = []
    assert deploy.watch_main(host) == "aura-deploy-main" and len(systemd_run.argvs) == 2
    assert json.loads(deploy.spec_file(deploy.MAIN).read_text())["head"] == later


def test_the_exact_commit_suite_runs_on_a_clean_checkout_of_the_head(repos, monkeypatch):
    monkeypatch.setattr(deploy, "JOBS_DIR", repos.tmp / "jobs")
    (repos.tmp / "jobs").mkdir()
    head = repos.change({"app/a.py": "A = 2\n"})
    seen = {}

    def run_tests(job, cfg, *, attempt):
        checkout = Path(job.checkout)
        seen.update(head=git(checkout, "rev-parse", "HEAD"), a=(checkout / "app" / "a.py").read_text(), attempt=attempt,
                    clean=git(checkout, "status", "--porcelain"))
        return {"ok": True, "commands": []}

    monkeypatch.setattr(verify, "run_tests", run_tests)
    assert deploy.exact_commit_suite(repos.job, head, {}, owner=None) == {"ok": True, "commands": []}
    assert seen == {"head": head, "a": "A = 2\n", "attempt": "deploy", "clean": ""}
    assert not (repos.tmp / "jobs" / "t1-deploy").exists()


def test_the_deploy_unit_holds_the_lock_records_the_result_and_starts_the_reply_run(repos, monkeypatch):
    module_spec = importlib.util.spec_from_file_location("coding_deploy", ROOT / "ops" / "coding_deploy.py")
    unit = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(unit)
    held = []

    class LockProbingHost(FakeHost):
        """Notes, at each systemctl call, whether another process could take the code-reload lock."""

        def systemctl(self, *args):
            with open(deploy.CODE_RELOAD_LOCK, "w") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            super().systemctl(*args)

    monkeypatch.setattr(unit.deploy, "Host", lambda: LockProbingHost(repos.live))
    added, recorded, written = [], [], []
    write_json = deploy.write_json

    def recording_write_json(path, data):
        """Each file written atomically notes whether the run's state was still there."""
        written.append((path.name, deploy.state_file("t1").exists()))
        write_json(path, data)

    monkeypatch.setattr(unit.deploy, "write_json", recording_write_json)

    def add(event):
        # finish runs once the result is recorded and the run's state is gone.
        recorded.append((path.with_name("result.json").exists(), deploy.state_file("t1").exists()))
        added.append(event)

    db = SimpleNamespace(add=add, get=AsyncMock(return_value=SimpleNamespace(supplementary_context={"a": 1})),
                         commit=AsyncMock())
    session = AsyncMock()
    session.__aenter__.return_value = db
    monkeypatch.setattr(unit, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(unit, "engine", SimpleNamespace(dispose=AsyncMock()))
    client = SimpleNamespace(start_workflow=AsyncMock())
    monkeypatch.setattr(unit, "connect_temporal", AsyncMock(return_value=client))
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    path = deploy.spec_file("t1")

    assert unit.main(str(path)) == 0 and held == [True] * 3
    # The result is written atomically while the state is still there, so a unit that dies between the two loses no
    # run.
    assert ("result.json", True) in written and written[-1] == ("result.json", True)
    assert recorded == [(True, False)] and not deploy.state_file("t1").exists()
    assert added[0].event_type == "coding.deploy" and added[0].event_payload["status"] == "deployed"
    name, payload = client.start_workflow.await_args.args
    assert name == "CodingTaskWorkflow" and client.start_workflow.await_args.kwargs["id"] == "workflow-t1"
    assert payload["task_id"] == "t1" and payload["report"]["shipped"]["status"] == "deployed"
    assert db.get.return_value.supplementary_context == {"a": 1, "coding_deploy": payload["report"]["shipped"]}


def deploy_unit(monkeypatch):
    """``ops/coding_deploy.py`` with its database, Slack and Temporal faked: the module, and what it recorded
    (``added``, ``db``), told Kirill (``notes``) and started (``client``)."""
    module_spec = importlib.util.spec_from_file_location("coding_deploy", ROOT / "ops" / "coding_deploy.py")
    unit = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(unit)
    seen = SimpleNamespace(added=[], notes=[], client=SimpleNamespace(start_workflow=AsyncMock()))
    seen.db = SimpleNamespace(add=seen.added.append, get=AsyncMock(return_value=None), commit=AsyncMock())
    session = AsyncMock()
    session.__aenter__.return_value = seen.db
    monkeypatch.setattr(unit, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(unit, "engine", SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(unit, "get_coding_config", lambda: {"repositories": {"rmp": {"remote": "Hyper-AI-Lab/openclaw-jev"}}})

    async def notify(message, *, incident_id):
        seen.notes.append((message, incident_id))
        return True

    monkeypatch.setattr(unit, "notify_ops_slack", notify)
    monkeypatch.setattr(unit, "connect_temporal", AsyncMock(return_value=seen.client))
    return unit, seen


def run_github_unit(tmp_path, monkeypatch, status, **fields):
    """Run the deploy unit for a deploy of GitHub's main that ends in ``status``, with any further result ``fields``;
    what it recorded, said and started."""
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(unit.deploy, "CODE_RELOAD_LOCK", tmp_path / "code-reload.lock")
    monkeypatch.setattr(unit.deploy, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(unit.deploy, "self_deploy", lambda the_spec, host, *, log: {
        "status": status, "head": "c" * 40, "commits": ["Fix the greeting (#12)"], "summary": "Deployed cccccccccccc.",
        **fields})
    monkeypatch.setattr(unit.deploy, "Host", lambda: FakeHost(tmp_path))
    deploy.queue({"task_id": "main", "source": "github", "head": "c" * 40, "ci": "success"})
    path = deploy.spec_file("main")

    code = unit.main(str(path))
    added = seen.added
    assert added[0].event_type == "coding.deploy" and added[0].entity_type == "deploy" and added[0].entity_id == "main"
    assert added[0].event_payload["status"] == status and added[0].event_payload["ci"] == "success"
    assert seen.db.commit.await_count == 1
    assert json.loads(path.with_name("result.json").read_text())["head"] == "c" * 40
    assert not deploy.state_file("main").exists()
    seen.client.start_workflow.assert_not_awaited()
    return code, seen.notes


@pytest.mark.parametrize("status, code, fields", [("deployed", 0, {}), ("deployed", 0, {"units": []}),
                                                  ("unchanged", 1, {})])
def test_a_deploy_of_githubs_main_that_is_live_is_recorded_without_telling_kirill(tmp_path, monkeypatch, status, code,
                                                                                  fields):
    assert run_github_unit(tmp_path, monkeypatch, status, **fields) == (code, [])


def test_a_live_deploy_that_changed_unit_files_still_tells_kirill(tmp_path, monkeypatch):
    summary = ("Deployed cccccccccccc. Files under ops/systemd/ changed (aura-x.service): the deploy does not install "
               "them; an operator reviews them, runs ops/install_units.py, then --apply --head with the sha it "
               "printed, in an idle window.")
    code, notes = run_github_unit(tmp_path, monkeypatch, "deployed", units=["aura-x.service"], summary=summary)
    assert code == 0 and len(notes) == 1
    note, incident = notes[0]
    assert note.startswith("Aura's change is live.") and "aura-x.service" in note
    assert incident == "deploy:main:cccccccccccc"


@pytest.mark.parametrize("status, headline", [
    ("rolled_back", "Aura's change failed its checks and was rolled back."),
    ("blocked", "Aura's deploy: blocked."), ("failed", "Aura's deploy: failed."),
    ("postponed", "Aura's deploy: postponed.")])
def test_a_deploy_of_githubs_main_that_is_not_live_still_tells_kirill(tmp_path, monkeypatch, status, headline):
    code, [(note, incident)] = run_github_unit(tmp_path, monkeypatch, status)
    assert code == 1 and note.startswith(headline) and "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/12" in note
    assert incident == "deploy:main:cccccccccccc"


@pytest.fixture
def github_ci(monkeypatch):
    """CI's test check on GitHub's main (``check``); whether the deploy unit of GitHub's main runs is the host's."""
    state = SimpleNamespace(check="success")
    monkeypatch.setattr(deploy.github, "check", lambda sha, repo: state.check)
    return state


@pytest.fixture
def watching(github_ci, monkeypatch):
    """The watcher with a launcher that records, in ``started``, the spec of GitHub's main whenever its run is queued."""
    github_ci.started = []

    def next_deploy(host):
        if not deploy.state_file(deploy.MAIN).exists():
            return None
        github_ci.started.append(json.loads(deploy.spec_file(deploy.MAIN).read_text()))
        return f"aura-deploy-{deploy.MAIN}"

    monkeypatch.setattr(deploy, "next_deploy", next_deploy)
    return github_ci


def merged_on_github(repos, files):
    head = repos.change(files)
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    return head


def test_the_watcher_deploys_githubs_main_once_ci_passed_on_that_commit(repos, watching):
    host = FakeHost(repos.live)
    assert deploy.watch_main(host) is None and watching.started == []
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    for check in ("missing", "pending", "failure"):
        watching.check = check
        assert deploy.watch_main(host) is None
    watching.check, host.units = "success", ["aura-deploy-main.service"]
    assert deploy.watch_main(host) is None
    host.units = []
    assert deploy.watch_main(host) == "aura-deploy-main"
    assert watching.started == [{"task_id": "main", "source": "github", "head": head, "ci": "success"}]


def test_the_watcher_does_not_retry_a_commit_that_was_blocked_or_rolled_back(repos, watching):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    result = deploy.spec_file(deploy.MAIN).with_name("result.json")
    result.parent.mkdir(parents=True)
    for status in deploy.NOT_RETRIED:
        result.write_text(json.dumps({"head": head, "status": status}))
        assert deploy.watch_main(FakeHost(repos.live)) is None
    result.write_text(json.dumps({"head": head, "status": "postponed"}))
    assert deploy.watch_main(FakeHost(repos.live)) == "aura-deploy-main"


def test_the_watcher_never_deploys_over_a_live_main_with_commits_github_lacks(repos, watching):
    merged_on_github(repos, {"app/a.py": "A = 2\n"})
    write(repos.live, {"docs/d.md": "edited on the server\n"})
    commit(repos.live, "a commit only the live repo has")
    assert deploy.watch_main(FakeHost(repos.live)) is None and watching.started == []


def test_pending_main_says_how_long_githubs_main_has_waited(repos, monkeypatch):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    monkeypatch.setattr(deploy.github, "main_sha", lambda repo: head)
    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(deploy.github, "api", lambda method, path, body=None: {"commit": {"committer": {"date": two_hours_ago}}})
    assert deploy.pending_main("x/y", live=repos.live) == {"head": head, "age_hours": 2.0}
    git(repos.live, "merge", "-q", "--ff-only", head)
    assert deploy.pending_main("x/y", live=repos.live) is None


def test_every_file_of_the_rmp_adapter_plugin_restarts_the_gateway_when_it_changes():
    # The gateway loads plugin code and manifests at start, so a change to any file here (the exec
    # result cap, its manifest contract, index.js) only takes effect after a restart of the gateway.
    plugin_files = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "plugins" / "rmp_adapter").rglob("*")
        if path.is_file() and "node_modules" not in path.parts
    )
    assert "plugins/rmp_adapter/exec_result_cap.js" in plugin_files
    assert "plugins/rmp_adapter/openclaw.plugin.json" in plugin_files
    for file in plugin_files:
        assert deploy.restarts_for([file]) == ["openclaw-gateway"], file
    assert deploy.restarts_for(plugin_files) == ["openclaw-gateway"]


def test_a_deploy_that_only_adds_a_plugin_file_restarts_only_the_gateway(repos):
    head = repos.change({"plugins/p/exec_cap.js": "module.exports = {};\n"})
    host = FakeHost(repos.live)
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)

    assert result["status"] == "deployed"
    assert (repos.mirror["plugins/"] / "p" / "exec_cap.js").read_text() == "module.exports = {};\n"
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("openclaw-gateway")


def reviewed(repos, task="t1", head="c" * 40):
    """A reviewed job's deploy spec with what the unit's reply run needs."""
    context = {"task_id": task, "session_key": "s", "intent": "Fix it", "task_type": "user", "tags": []}
    return {"task_id": task, "old": repos.old, "head": head, "branch": f"aura/{task}-x", "title": "The approved change",
            "body": "Body", "context": context, "report": {"brief": {}, "review": {}, "evidence": {}}}


def queued_for(task, seconds):
    """Move the queued run of ``task`` back by ``seconds``."""
    run = json.loads(deploy.state_file(task).read_text())
    run["queued_at"] = (datetime.fromisoformat(run["queued_at"]) - timedelta(seconds=seconds)).isoformat()
    deploy.write_json(deploy.state_file(task), run)


def test_githubs_main_is_queued_and_launched_only_through_the_gate(repos, github_ci, systemd_run):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live, busy=[1, 1])
    assert deploy.gate(host) == ("1 active user task(s)", True)
    assert deploy.watch_main(host) is None and systemd_run.argvs == []
    assert json.loads(deploy.spec_file(deploy.MAIN).read_text()) == main_spec(head)
    assert json.loads(deploy.state_file(deploy.MAIN).read_text())["phase"] == "queued"

    host.held = True
    assert deploy.gate(host) == ("the code-reload lock is held", False)
    assert deploy.watch_main(host) is None and systemd_run.argvs == []
    host.held, host.units = False, ["aura-deploy-t9.service"]
    assert deploy.gate(host) == ("a deploy unit is running", False)
    assert deploy.watch_main(host) is None and systemd_run.argvs == []
    host.units = []
    assert deploy.watch_main(host) == "aura-deploy-main" and len(systemd_run.argvs) == 1
    assert systemd_run.argvs[0][1] == "--unit=aura-deploy-main"
    assert systemd_run.argvs[0][-1] == str(deploy.spec_file(deploy.MAIN))
    assert json.loads(deploy.state_file(deploy.MAIN).read_text())["launches"] == 1


def test_an_idle_count_that_fails_keeps_the_deploy_queued(repos, github_ci, systemd_run):
    merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live, busy=[RuntimeError("could not connect to server"), RuntimeError("timeout")])
    assert deploy.gate(host) == ("the idle count failed: could not connect to server", False)
    assert deploy.watch_main(host) is None and systemd_run.argvs == []
    assert json.loads(deploy.state_file(deploy.MAIN).read_text())["phase"] == "queued"
    assert deploy.watch_main(host) == "aura-deploy-main" and len(systemd_run.argvs) == 1


def test_a_reviewed_run_launches_before_githubs_main(repos, github_ci, systemd_run):
    deploy.queue(main_spec("a" * 40))
    deploy.queue(reviewed(repos, "t2"))
    deploy.queue(reviewed(repos, "t1"))
    host = FakeHost(repos.live)
    # The reconciler's pass launches queued runs even when GitHub's main has not moved.
    assert deploy.watch_main(host) == "aura-deploy-t2"
    host.units = ["aura-deploy-t2.service"]
    assert deploy.next_deploy(host) is None
    host.units = []
    deploy.state_file("t2").unlink()
    assert deploy.next_deploy(host) == "aura-deploy-t1"
    deploy.state_file("t1").unlink()
    assert deploy.next_deploy(host) == "aura-deploy-main"
    assert [argv[1] for argv in systemd_run.argvs] == [
        "--unit=aura-deploy-t2", "--unit=aura-deploy-t1", "--unit=aura-deploy-main"]


def test_the_reconcilers_pass_launches_queued_runs_while_github_cannot_be_read(repos, github_ci, systemd_run):
    host = FakeHost(repos.live)

    def fetch_main():
        raise RuntimeError("git fetch failed: Could not resolve host: github.com")

    host.fetch_main = fetch_main
    deploy.queue(reviewed(repos))
    with pytest.raises(RuntimeError, match="Could not resolve host"):
        deploy.watch_main(host)
    assert [argv[1] for argv in systemd_run.argvs] == ["--unit=aura-deploy-t1"]

    deploy.state_file("t1").unlink()
    deploy.queue(reviewed(repos, "t2"))
    queued_for("t2", deploy.IDLE_WAIT_SEC)
    host.busy = [1]
    with pytest.raises(RuntimeError, match="Could not resolve host"):
        deploy.watch_main(host)
    assert systemd_run.argvs[-1][1] == "--unit=aura-deploy-t2" and systemd_run.argvs[-1][-1] == "--postpone"


def test_a_run_queued_for_two_hours_is_postponed(repos, github_ci, systemd_run, monkeypatch, capsys):
    unit, seen = deploy_unit(monkeypatch)
    lock = repos.tmp / "code-reload.lock"
    monkeypatch.setattr(deploy, "CODE_RELOAD_LOCK", lock)
    monkeypatch.setattr(deploy, "self_deploy", lambda *args, **kwargs: pytest.fail("a postponed run deployed"))
    busy = FakeHost(repos.live, busy=[1] * 10)

    deploy.queue(reviewed(repos))
    log = deploy.spec_file("t1").with_name("deploy.log")
    log.write_text("an earlier run's log\n")
    queued_for("t1", deploy.IDLE_WAIT_SEC - 60)
    assert deploy.next_deploy(busy) is None and systemd_run.argvs == []
    queued_for("t1", 60)
    # The postponed launch needs a busy gate and never starts while another deploy unit runs.
    busy.units = ["aura-deploy-t9.service"]
    assert deploy.next_deploy(busy) is None and systemd_run.argvs == []
    busy.units = []
    assert log.read_text() == "an earlier run's log\n"
    assert deploy.next_deploy(busy) == "aura-deploy-t1"
    assert systemd_run.argvs[-1][-2:] == [str(deploy.spec_file("t1")), "--postpone"]
    # A postponed first launch is the run's first launch too: it empties the log.
    assert log.read_text() == "" and log.stat().st_mode & 0o777 == 0o600
    capsys.readouterr()
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert unit.main(str(deploy.spec_file("t1")), postpone=True) == 0
    assert capsys.readouterr().out.splitlines()[0].endswith(
        " launch 1 of the deploy of cccccccccccc (phase queued, postpone)")
    assert json.loads(deploy.state_file("t1").read_text())["phase"] == "queued"
    assert not deploy.spec_file("t1").with_name("result.json").exists() and seen.added == []
    assert unit.main(str(deploy.spec_file("t1")), postpone=True) == 1
    result = json.loads(deploy.spec_file("t1").with_name("result.json").read_text())
    assert result["status"] == "postponed" and result["head"] == "c" * 40
    assert result["summary"] == ("Aura was still busy 2 hours after this deploy was queued, so nothing was deployed; "
                                 "main is unchanged.")
    assert not deploy.state_file("t1").exists() and seen.notes == []
    name, payload = seen.client.start_workflow.await_args.args
    assert name == "CodingTaskWorkflow" and payload["report"]["shipped"]["status"] == "postponed"

    deploy.queue(reviewed(repos, "t2"))
    deploy.write_json(deploy.state_file("t2"), {**json.loads(deploy.state_file("t2").read_text()), "phase": "landed"})
    queued_for("t2", deploy.IDLE_WAIT_SEC)
    assert deploy.next_deploy(busy) == "aura-deploy-t2"
    assert unit.main(str(deploy.spec_file("t2")), postpone=True) == 1
    assert json.loads(deploy.spec_file("t2").with_name("result.json").read_text())["summary"] == (
        "Aura was still busy 2 hours after this deploy was queued, so nothing was deployed here; GitHub's main has the "
        "change, and it goes live with GitHub's main once Aura is idle.")

    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    assert deploy.watch_main(busy) is None
    queued_for(deploy.MAIN, deploy.IDLE_WAIT_SEC)
    assert deploy.watch_main(busy) == "aura-deploy-main" and systemd_run.argvs[-1][-1] == "--postpone"
    assert unit.main(str(deploy.spec_file(deploy.MAIN)), postpone=True) == 1
    [(note, incident)] = seen.notes
    assert note.startswith("Aura's deploy: postponed.") and incident == f"deploy:main:{head[:12]}"
    assert not deploy.state_file(deploy.MAIN).exists()
    launches = len(systemd_run.argvs)
    assert deploy.watch_main(busy) is None and len(systemd_run.argvs) == launches
    run = json.loads(deploy.state_file(deploy.MAIN).read_text())
    assert run["phase"] == "queued" and run["launches"] == 0
    assert json.loads(deploy.spec_file(deploy.MAIN).read_text())["head"] == head


def test_a_run_that_waited_behind_another_unit_deploys_when_the_gate_opens(repos, systemd_run):
    deploy.queue(reviewed(repos))
    queued_for("t1", deploy.IDLE_WAIT_SEC)
    host = FakeHost(repos.live, units=["aura-deploy-t9.service"])
    assert deploy.next_deploy(host) is None and systemd_run.argvs == []
    host.units = []
    assert deploy.next_deploy(host) == "aura-deploy-t1"
    assert [argv[-1] for argv in systemd_run.argvs] == [str(deploy.spec_file("t1"))]


def test_a_held_reload_lock_postpones_nothing(repos, systemd_run):
    deploy.queue(reviewed(repos))
    queued_for("t1", deploy.IDLE_WAIT_SEC)
    assert deploy.next_deploy(FakeHost(repos.live, held=True, busy=[1])) is None and systemd_run.argvs == []


def test_a_failed_count_postpones_nothing(repos, systemd_run):
    deploy.queue(reviewed(repos))
    queued_for("t1", deploy.IDLE_WAIT_SEC)
    host = FakeHost(repos.live, busy=[RuntimeError("could not connect to server")])
    assert deploy.next_deploy(host) is None and systemd_run.argvs == []


def test_a_postponed_unit_waits_while_the_reload_lock_is_held(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    lock = repos.tmp / "code-reload.lock"
    monkeypatch.setattr(deploy, "CODE_RELOAD_LOCK", lock)
    deploy.queue(main_spec("c" * 40))
    path = deploy.spec_file(deploy.MAIN)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert unit.main(str(path), postpone=True) == 0
    assert json.loads(deploy.state_file(deploy.MAIN).read_text())["phase"] == "queued"
    assert not path.with_name("result.json").exists() and seen.added == [] and seen.notes == []

    noted = []

    async def notify(message, *, incident_id):
        # The note is the last thing the postponed unit does; it still holds the lock.
        with open(lock, "w") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                noted.append("free")
            except BlockingIOError:
                noted.append("held")
        return True

    monkeypatch.setattr(unit, "notify_ops_slack", notify)
    assert unit.main(str(path), postpone=True) == 1
    assert json.loads(path.with_name("result.json").read_text())["status"] == "postponed" and noted == ["held"]
    assert not deploy.state_file(deploy.MAIN).exists()


def test_a_unit_that_cannot_take_the_lock_leaves_its_run_queued(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "LOCK_WAIT_SEC", 1)
    host = FakeHost(repos.live)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    queued = json.loads(deploy.state_file(deploy.MAIN).read_text())
    with open(deploy.CODE_RELOAD_LOCK, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert unit.main(str(deploy.spec_file(deploy.MAIN))) == 0
    assert json.loads(deploy.state_file(deploy.MAIN).read_text())["phase"] == queued["phase"] == "queued"
    assert not deploy.spec_file(deploy.MAIN).with_name("result.json").exists()
    assert seen.added == [] and seen.notes == [] and seen.client.start_workflow.await_count == 0
    assert not [c for c in host.calls if c[0] in ("systemctl", "count")]
    assert git(repos.live, "rev-parse", "main") == repos.old


def test_a_unit_that_finds_aura_busy_leaves_its_run_queued(repos, monkeypatch):
    head = repos.change({"app/a.py": "A = 2\n"})
    for count in (1, RuntimeError("could not connect to server")):
        host = FakeHost(repos.live, busy=[count])
        assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None) is None
        assert not [c for c in host.calls if c[0] == "systemctl"] and git(repos.live, "rev-parse", "main") == repos.old

    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, busy=[1]))
    deploy.queue(reviewed(repos, head=head))
    assert unit.main(str(deploy.spec_file("t1"))) == 0
    # The pull request landed before the final check, and the run keeps that.
    assert json.loads(deploy.state_file("t1").read_text())["phase"] == "landed"
    assert not deploy.spec_file("t1").with_name("result.json").exists() and seen.added == []
    assert git(repos.live, "rev-parse", "main") == repos.old


def test_a_held_launch_lock_launches_nothing(repos, systemd_run):
    deploy.queue(reviewed(repos))
    with open(deploy.RUNS_DIR / ".launch.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert deploy.next_deploy(FakeHost(repos.live)) is None
    assert systemd_run.argvs == []
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t1" and len(systemd_run.argvs) == 1


def test_a_host_without_a_runs_directory_launches_nothing_and_creates_nothing(repos, github_ci, systemd_run):
    assert not deploy.RUNS_DIR.exists()
    assert deploy.watch_main(FakeHost(repos.live)) is None
    assert systemd_run.argvs == [] and not deploy.RUNS_DIR.exists()


def test_a_run_keeps_one_log_of_its_launches(repos, systemd_run, monkeypatch, capsys):
    log = deploy.spec_file("t1").with_name("deploy.log")
    faked = deploy.subprocess.run

    def run(argv, **kwargs):
        # The unit's output, which systemd appends to the log from the unit's start.
        if argv[:1] == ["systemd-run"]:
            with log.open("a") as out:
                out.write(f"unit {len(systemd_run.argvs) + 1}\n")
        return faked(argv, **kwargs)

    monkeypatch.setattr(deploy.subprocess, "run", run)
    deploy.queue(reviewed(repos))
    log.write_text("an earlier run's log\n")
    log.chmod(0o644)
    host = FakeHost(repos.live)
    assert deploy.next_deploy(host) == "aura-deploy-t1"
    # The run's first launch empties the log before its unit starts.
    assert log.read_text() == "unit 1\n" and log.stat().st_mode & 0o777 == 0o600
    unit, seen = deploy_unit(monkeypatch)
    # The launch waits: its run stays queued.
    monkeypatch.setattr(deploy, "self_deploy", lambda the_spec, host, *, log: None)
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live))
    capsys.readouterr()
    assert unit.main(str(deploy.spec_file("t1"))) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ launch 1 of the deploy of cccccccccccc \(phase queued\)", first)

    # A later launch of the run keeps the log.
    assert deploy.next_deploy(host) == "aura-deploy-t1" and log.read_text() == "unit 1\nunit 2\n"
    deploy.state_file("t1").unlink()
    deploy.queue(reviewed(repos, head="d" * 40))
    assert deploy.next_deploy(host) == "aura-deploy-t1" and log.read_text() == "unit 3\n"
    # A new head that replaces a run still queued, launched once already, is a new run too.
    deploy.queue(reviewed(repos, head="e" * 40))
    assert deploy.next_deploy(host) == "aura-deploy-t1" and log.read_text() == "unit 4\n"
    outputs = [[arg for arg in argv if arg.startswith("--property=StandardOutput=")] for argv in systemd_run.argvs]
    assert outputs == [[f"--property=StandardOutput=append:{log}"]] * 4


def test_a_queued_githubs_main_already_shipped_by_a_reviewed_deploy_is_unchanged(repos, tmp_path, monkeypatch):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", head)
    write(repos.live, {"app/a.py": "A = 3\n"})
    shipped = commit(repos.live, "a reviewed change deployed after GitHub's main was queued")
    git(repos.live, "push", "-q", "origin", "main")
    host = FakeHost(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "unchanged" and result["old"] == shipped and result["restarted"] == []
    assert result["summary"] == f"GitHub's main ({head[:12]}) is already live, so nothing was deployed."
    assert git(repos.live, "rev-parse", "main") == shipped and not [c for c in host.calls if c[0] == "systemctl"]
    assert run_github_unit(tmp_path, monkeypatch, "unchanged", summary=result["summary"]) == (1, [])


def test_a_reviewed_deploy_waits_for_ci_on_the_merge_commit(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live, ci={head: "failure"})
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "blocked" and result["pr"]["url"].startswith("https://github.com/")
    assert result["summary"] == (f"CI's test check on the merged commit {head[:12]} is failure, so nothing was deployed "
                                 "here; main is unchanged. GitHub's main has the change; it goes live with GitHub's "
                                 "main once CI passes on a later commit.")
    assert ("wait_check", head) in host.calls and not [c for c in host.calls if c[0] == "systemctl"]
    assert git(repos.live, "rev-parse", "main") == repos.old and git(repos.origin, "rev-parse", "main") == head
    run = json.loads(deploy.state_file("t1").read_text())
    assert run["phase"] == "landed" and run["merge"] == head and run["pr"] == result["pr"]

    class GitHubSquashesAndMovesOn(FakeHost):
        """GitHub squashes the pull request into a commit of its own, and another pull request merges right after."""

        def land(self, commit_sha, branch, title, body, method):
            self.calls.append(("land", branch, method))
            github = repos.tmp / "github"
            git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(github))
            git(github, "fetch", "-q", str(self.live), "refs/aura/t1")
            git(github, "merge", "-q", "--squash", "FETCH_HEAD")
            merge = commit(github, f"{title} (#7)")
            write(github, {"docs/d.md": "another pull request\n"})
            commit(github, "another pull request")
            git(github, "push", "-q", "origin", "main")
            return {"status": "merged", "pr": {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"},
                    "merge": merge}

    # GitHub's main back at the live main, so the pull request merges anew.
    git(repos.live, "push", "-q", "--force", "origin", f"{repos.old}:refs/heads/main")
    deploy.state_file("t1").unlink()
    host = GitHubSquashesAndMovesOn(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    merge, later = git(repos.origin, "rev-parse", "main~1"), git(repos.origin, "rev-parse", "main")
    assert result["status"] == "deployed" and result["head"] == merge and merge not in (head, later)
    assert git(repos.live, "rev-parse", "main") == merge and ("wait_check", merge) in host.calls
    assert git(repos.live, "rev-parse", "main^{tree}") == git(repos.live, "rev-parse", f"{head}^{{tree}}")
    assert git(repos.live, "rev-parse", "refs/remotes/origin/main") == later


def test_a_relaunched_run_that_landed_deploys_its_merge_commit_without_landing_again(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    deploy.queue(reviewed(repos, head=head))
    pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
    run = json.loads(deploy.state_file("t1").read_text())
    deploy.write_json(deploy.state_file("t1"), {**run, "launches": 1, "phase": "landed", "pr": pr, "merge": head})
    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and result["pr"] == pr and git(repos.live, "rev-parse", "main") == head
    assert not [c for c in host.calls if c[0] == "land"] and ("wait_check", head) in host.calls


def test_what_the_previous_deploy_code_left_launches_nothing_and_the_next_head_queues_over_it(repos, github_ci,
                                                                                              systemd_run):
    """This code ships through the deploy code before it, whose unit writes deploy.json, deploy.log and result.json and
    no run state. While that unit runs nothing is queued or launched, its run directories are never launched, and the
    next head of GitHub's main is queued over its spec with the log started anew."""
    shipped = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", shipped)
    left = {deploy.MAIN: shipped, "t0": "b" * 40}
    for task, head in left.items():
        write(deploy.RUNS_DIR / task, {"deploy.json": json.dumps({"task_id": task, "head": head}) + "\n",
                                       "deploy.log": "the previous code's unit\n"})
    head = repos.change({"app/a.py": "A = 3\n"}, on=shipped)
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    host = FakeHost(repos.live, units=["aura-deploy-main.service"])
    assert deploy.watch_main(host) is None and systemd_run.argvs == [] and deploy.queued_runs() == []

    for task, done in left.items():
        (deploy.RUNS_DIR / task / "result.json").write_text(json.dumps({"status": "deployed", "head": done}) + "\n")
    host.units = []
    assert deploy.watch_main(host) == "aura-deploy-main" and len(systemd_run.argvs) == 1
    assert [task for task, _ in deploy.queued_runs()] == [deploy.MAIN]
    assert json.loads(deploy.spec_file(deploy.MAIN).read_text())["head"] == head
    log = deploy.RUNS_DIR / deploy.MAIN / "deploy.log"
    assert f"--property=StandardOutput=append:{log}" in systemd_run.argvs[0] and log.read_text() == ""


def test_a_dm_during_the_ci_wait_defers_the_restart(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live, busy=[1])
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None) is None
    assert not [c for c in host.calls if c[0] == "systemctl"] and git(repos.live, "rev-parse", "main") == repos.old
    assert json.loads(deploy.state_file("t1").read_text())["phase"] == "landed"
    assert [c for c in host.calls if c[0] in ("land", "wait_check", "count")] == [
        ("land", "aura/t1-x", "squash"), ("wait_check", head), ("count", 1)]

    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert [c for c in host.calls if c[0] == "land"] == [("land", "aura/t1-x", "squash")]


def test_a_task_created_while_the_api_drains_restarts_the_api_and_waits(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live, busy=[0, 1])
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None) is None
    assert [c for c in host.calls if c[0] in ("systemctl", "count")] == [
        ("count", 0), ("systemctl", "stop", "rmp-api"), ("count", 1), ("systemctl", "start", "rmp-api")]
    assert git(repos.live, "rev-parse", "main") == repos.old
    # The run is back in its phase before applying, with nothing stopped, and is launched again as it was.
    assert state()["phase"] == "landed" and state()["attempt"] == 0 and not deploy.stopped_file("t1").exists()


class MainWatchingHost(FakeHost):
    """Records, with each systemctl call, the live main it saw; ``kill_at`` kills it as it does ``FakeHost``."""

    def systemctl(self, *args):
        self.die(args[0], "systemctl", *args)
        self.calls.append(("systemctl", *args, git(self.live, "rev-parse", "main")))


def test_the_units_stop_before_main_moves_and_start_after_the_switch(repos):
    head = repos.change({"app/a.py": "A = 2\n", "plugins/p/index.js": "v2\n"})
    host = MainWatchingHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    old = repos.old
    assert [c for c in host.calls if c[0] in ("systemctl", "count")] == [
        ("count", 0), ("systemctl", "stop", "rmp-api", old), ("count", 0),
        ("systemctl", "stop", "openclaw-gateway", "rmp-worker", old),
        ("systemctl", "start", "openclaw-gateway", "rmp-api", "rmp-worker", head)]


class CanaryLockWatchingHost(FakeHost):
    """Records each lock it holds, in order, and with each count, systemctl call and check whether the host canary
    lock was held then, for another process that tries to take it: ("canary lock at", what, held)."""

    def hold(self, lock, wait_sec):
        self.calls.append(("hold", lock, wait_sec))
        return super().hold(lock, wait_sec)

    def watch(self, what):
        fd = os.open(deploy.CANARY_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = False
        except BlockingIOError:
            held = True
        finally:
            os.close(fd)
        self.calls.append(("canary lock at", what, held))

    def active_user_tasks(self):
        self.watch("count")
        return super().active_user_tasks()

    def systemctl(self, *args):
        self.watch(args[0])
        super().systemctl(*args)

    def checks(self, restarted, baseline, *, ignore=()):
        self.watch("checks")
        return super().checks(restarted, baseline, ignore=ignore)


def test_the_switch_holds_the_canary_lock(repos, monkeypatch):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    # Another canary holds the lock: the run waits, before the final count, with nothing stopped.
    monkeypatch.setattr(deploy, "CANARY_LOCK_WAIT_SEC", 0)
    host, lines = CanaryLockWatchingHost(repos.live), []
    with open(deploy.CANARY_LOCK, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert deploy.self_deploy(reviewed(repos, head=head), host, log=lines.append) is None
    assert f"waiting: {deploy.CANARY_LOCK} stayed held for 0 s by another canary" in lines
    assert not [c for c in host.calls if c[0] in ("count", "systemctl")]
    assert state()["phase"] == "landed" and git(repos.live, "rev-parse", "main") == repos.old

    # Free: taken under the code-reload lock right before the final count and held until the units started, so the
    # checks' own canary can take it.
    monkeypatch.setattr(deploy, "CANARY_LOCK_WAIT_SEC", 420)
    host, lines = CanaryLockWatchingHost(repos.live), []
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lines.append)["status"] == "deployed"
    holds = [(deploy.CODE_RELOAD_LOCK, deploy.LOCK_WAIT_SEC), (deploy.CANARY_LOCK, 420)]
    assert [c[1:] for c in host.calls if c[0] == "hold"] == holds
    assert [c[1:] for c in host.calls if c[0] == "canary lock at"] == [
        ("count", True), ("stop", True), ("count", True), ("stop", True), ("start", True), ("checks", False)]
    assert lines.index(f"holding {deploy.CODE_RELOAD_LOCK}") < lines.index(f"holding {deploy.CANARY_LOCK}")

    # A resumed window holds it too.
    head = merged_on_github(repos, {"app/a.py": "A = 3\n"})
    deploy.queue(main_spec(head))
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(main_spec(head), FakeHost(repos.live, kill_at=("start", 1)), log=lambda m: None)
    assert state(deploy.MAIN)["phase"] == "merged"
    host = CanaryLockWatchingHost(repos.live)
    assert deploy.self_deploy(main_spec(head), host, log=lambda m: None)["status"] == "deployed"
    assert [c[1:] for c in host.calls if c[0] == "hold"] == holds
    assert [c[1:] for c in host.calls if c[0] == "canary lock at"] == [
        ("stop", True), ("stop", True), ("start", True), ("checks", False)]


def test_the_canary_lock_is_free_at_the_rollbacks_checks(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))

    class StartFailingHost(CanaryLockWatchingHost):
        """The forward window's start fails, once, after the tree moved."""

        failed = False

        def systemctl(self, *args):
            super().systemctl(*args)
            if args[0] == "start" and not self.failed:
                self.failed = True
                raise RuntimeError("Job for rmp-api.service failed")

    host = StartFailingHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and git(repos.live, "rev-parse", "main") == result["revert"]
    # Held through the forward window, its failed start and the start again; let go once that window is left, so the
    # revert window and the rollback's checks, whose canary takes the lock, find it free.
    assert [c[1:] for c in host.calls if c[0] == "canary lock at"] == [
        ("count", True), ("stop", True), ("count", True), ("stop", True), ("start", True), ("start", True),
        ("stop", False), ("stop", False), ("start", False), ("checks", False)]


class FailingHost(FakeHost):
    """Raises at the systemctl call ``fail_at`` (its arguments), once, after recording it."""

    def __init__(self, live, *, fail_at=None, **kwargs):
        super().__init__(live, **kwargs)
        self.fail_at = fail_at

    def systemctl(self, *args):
        super().systemctl(*args)
        if args == self.fail_at:
            self.fail_at = None
            raise subprocess.CalledProcessError(1, ["systemctl", *args])


def test_a_failure_inside_the_window_still_starts_the_units(repos):
    head = repos.change({"app/a.py": "A = 2\n", "requirements.txt": "x==2\n"})
    host = FailingHost(repos.live, fail_at=("stop", "rmp-worker"))
    with pytest.raises(subprocess.CalledProcessError):
        deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert [c for c in host.calls if c[0] in ("systemctl", "switch_venv")] == [
        ("systemctl", "stop", "rmp-api"), ("systemctl", "stop", "rmp-worker"),
        ("systemctl", "start", "rmp-api", "rmp-worker")]
    assert git(repos.live, "rev-parse", "main") == repos.old and not repos.link.is_symlink()

    # Once main moved, a failure is a rollback, and both windows start the units.
    host = FailingHost(repos.live, fail_at=("start", "rmp-api", "rmp-worker"))
    result = deploy.self_deploy(spec(repos, head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and "applying the change failed" in result["summary"]
    assert [c for c in host.calls if c[0] == "systemctl"] == [
        ("systemctl", "stop", "rmp-api"), ("systemctl", "stop", "rmp-worker"),
        ("systemctl", "start", "rmp-api", "rmp-worker"), ("systemctl", "start", "rmp-api", "rmp-worker"),
        ("systemctl", "stop", "rmp-api"), ("systemctl", "stop", "rmp-worker"),
        ("systemctl", "start", "rmp-api", "rmp-worker")]


def test_a_change_that_restarts_nothing_moves_main_without_stopping_anything(repos):
    head = repos.change({"docs/d.md": "more docs\n", "ops/tool.sh": "#!/bin/sh\n", "tests/t.py": "T = 1\n"})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and result["restarted"] == [] and "Restarted nothing" in result["summary"]
    assert git(repos.live, "rev-parse", "main") == head
    assert [c for c in host.calls if c[0] in ("systemctl", "count")] == [("count", 0)]
    # Its phases are written all the same, and no list of stopped units is.
    assert state()["phase"] == "restarted" and state()["affected"] == [] and not deploy.stopped_file("t1").exists()


def state(task="t1"):
    return json.loads(deploy.state_file(task).read_text())


@pytest.mark.parametrize("source", ["reviewed", "github"])
def test_a_unit_killed_after_the_fast_forward_resumes_from_its_merged_mark(repos, systemd_run, monkeypatch, source):
    unit, seen = deploy_unit(monkeypatch)
    files = {"app/a.py": "A = 2\n", "plugins/p/index.js": "v2\n"}
    if source == "github":
        head = merged_on_github(repos, files)
        task, the_spec = deploy.MAIN, main_spec(head)
    else:
        head = repos.change(files)
        task, the_spec = "t1", reviewed(repos, head=head)
    deploy.queue(the_spec)
    path = deploy.spec_file(task)
    killed, resumed = FakeHost(repos.live, kill_at=("start", 1)), FakeHost(repos.live)
    hosts = [killed, resumed]
    monkeypatch.setattr(deploy, "Host", lambda: hosts.pop(0))
    units = ("openclaw-gateway", "rmp-api", "rmp-worker")

    assert deploy.next_deploy(FakeHost(repos.live)) == f"aura-deploy-{task}"
    assert unit.main(str(path)) == 1
    run = state(task)
    assert run["phase"] == "merged" and run["old"] == repos.old and run["head"] == head and run["escapes"] == 1
    assert git(repos.live, "rev-parse", "main") == head and not path.with_name("result.json").exists()
    # The window starts what it stopped on its way out.
    assert [c for c in killed.calls if c[0] == "systemctl"][-1] == ("systemctl", "start", *units)
    assert seen.added == [] and seen.notes == [] and seen.client.start_workflow.await_count == 0

    assert deploy.next_deploy(FakeHost(repos.live)) == f"aura-deploy-{task}"
    assert "--postpone" not in systemd_run.argvs[-1]
    assert unit.main(str(path)) == 0
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "deployed" and result["old"] == repos.old and result["restarted"] == list(units)
    # No step before the change runs again: no land, no CI wait, no count, no hand-edit or ancestry check.
    assert [c for c in resumed.calls if c[0] in ("systemctl", "checks", "land", "wait_check", "count")] == [
        *switched(*units), ("checks", units, ("telemetry",))]
    assert [event.event_payload["status"] for event in seen.added] == ["deployed"] and seen.notes == []
    if source == "reviewed":
        assert seen.client.start_workflow.await_args.args[1]["report"]["shipped"]["status"] == "deployed"
    assert (repos.mirror["plugins/"] / "p" / "index.js").read_text() == "v2\n"
    assert not deploy.state_file(task).exists()


def test_a_resumed_run_is_never_postponed(repos, systemd_run, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    queued_for(deploy.MAIN, 3 * 3600)
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, kill_at=("start", 1)))
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    assert unit.main(str(deploy.spec_file(deploy.MAIN))) == 1 and state(deploy.MAIN)["phase"] == "merged"
    launches = len(systemd_run.argvs)

    assert deploy.next_deploy(FakeHost(repos.live, busy=[1])) is None and len(systemd_run.argvs) == launches
    assert state(deploy.MAIN)["phase"] == "merged"
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main" and len(systemd_run.argvs) == launches + 1
    assert systemd_run.argvs[-1][-1] == str(deploy.spec_file(deploy.MAIN))


def test_a_unit_killed_while_reverting_publishes_the_revert_once(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    failed = {"failure": "CANARY FAIL: task failed", "canary": None}
    # Killed in the revert window before its tree moved, and after.
    for kill_at, main_at in ((("stop", 3), "head"), (("start", 2), "revert")):
        git(repos.live, "reset", "-q", "--hard", repos.old)
        git(repos.live, "push", "-q", "--force", "origin", f"{repos.old}:refs/heads/main")
        for path in (deploy.spec_file("t1"), deploy.state_file("t1")):
            path.unlink(missing_ok=True)
        deploy.queue(reviewed(repos, head=head))
        host = FakeHost(repos.live, checks=[failed], kill_at=kill_at)
        with pytest.raises(deploy.Interrupted):
            deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
        run = state()
        assert run["phase"] == "reverting" and run["failure"] == failed["failure"] and run["revert"]
        assert git(repos.live, "rev-parse", "main") == run[main_at]
        assert not [c for c in host.calls if c[1:] == (f"aura/revert-{head[:12]}", "merge")]

        host = FakeHost(repos.live)
        result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
        assert result["status"] == "rolled_back" and result["revert"] == run["revert"]
        assert git(repos.live, "rev-parse", "main") == run["revert"] == git(repos.origin, "rev-parse", "main")
        assert git(repos.live, "rev-parse", f"{run['revert']}^{{tree}}") == git(repos.live, "rev-parse",
                                                                                f"{repos.old}^{{tree}}")
        assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]
        assert [c for c in host.calls if c[0] in ("systemctl", "checks")] == [
            *switched("rmp-api", "rmp-worker"), ("checks", ("rmp-api", "rmp-worker"), ("telemetry",))]


def test_a_run_to_resume_launches_before_the_queued_runs(repos, systemd_run):
    deploy.queue(reviewed(repos, "t1"))
    deploy.queue(main_spec("c" * 40))
    deploy.queue(reviewed(repos, "t2"))
    deploy.write_json(deploy.state_file("t2"), {**state("t2"), "phase": "merged"})
    deploy.write_json(deploy.state_file(deploy.MAIN), {**state(deploy.MAIN), "phase": "restarted"})
    assert [task for task, _ in deploy.queued_runs()] == ["t2", deploy.MAIN, "t1"]
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t2"


def test_the_fast_forward_waits_for_a_full_reserve(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    deploy.queue(main_spec(head))
    host = FakeHost(repos.live)
    host.elapsed = lambda: deploy.DEPLOY_UNIT_MAX_SEC - deploy.APPLY_RESERVE_SEC + 1
    assert deploy.self_deploy(main_spec(head), host, log=lambda m: None) is None
    assert state(deploy.MAIN)["phase"] == "queued" and state(deploy.MAIN)["attempt"] == 0
    assert git(repos.live, "rev-parse", "main") == repos.old
    assert not [c for c in host.calls if c[0] in ("systemctl", "count")]

    host.elapsed = lambda: deploy.DEPLOY_UNIT_MAX_SEC - deploy.APPLY_RESERVE_SEC
    assert deploy.self_deploy(main_spec(head), host, log=lambda m: None)["status"] == "deployed"


def test_a_resume_that_finds_a_foreign_main_fails_and_starts_the_units(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": "merged", "old": repos.old, "head": head,
                                                "affected": ["rmp-api", "rmp-worker"], "baseline": []})
    write(repos.live, {"docs/d.md": "someone else's commit\n"})
    foreign = commit(repos.live, "a commit no deploy made")
    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result == {"status": "failed",
                      "summary": f"The live main is {foreign[:12]}, which this deploy did not make; please check it."}
    assert [c for c in host.calls if c[0] in ("systemctl", "land", "checks")] == [
        ("systemctl", "start", "rmp-api", "rmp-worker")]
    assert git(repos.live, "rev-parse", "main") == foreign


@pytest.mark.parametrize("phase, at", [("applying", "old"), ("applying", "head"), ("merged", "head"),
                                       ("restarted", "head")])
def test_each_phase_of_a_killed_run_resumes_where_it_stopped(repos, phase, at):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": phase, "pr": pr, "merge": head, "old": repos.old,
                                                "head": head, "affected": ["rmp-api", "rmp-worker"], "baseline": []})
    if at == "head":
        git(repos.live, "merge", "-q", "--ff-only", head)
    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and result["pr"] == pr and git(repos.live, "rev-parse", "main") == head
    assert state()["phase"] == "restarted"
    stop_api, stop_worker, start = switched("rmp-api", "rmp-worker")
    calls = [c for c in host.calls if c[0] in ("systemctl", "count", "land", "wait_check")]
    if at == "old":
        # Its units start first (they may be stopped), then the run goes through the final count and the window.
        assert calls == [start, ("count", 0), stop_api, ("count", 0), stop_worker, start]
    else:
        # A run whose tree moved finishes its window without counting, or only runs its checks once restarted.
        assert calls == ([] if phase == "restarted" else [stop_api, stop_worker, start])


def test_sigterm_in_the_window_starts_the_units_and_keeps_the_run(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    host = FakeHost(repos.live)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    real_reconcile = deploy.reconcile

    def reconcile(*args):
        # The first step after the fast-forward; systemd's stop sends SIGTERM.
        signal.raise_signal(signal.SIGTERM)
        return real_reconcile(*args)

    monkeypatch.setattr(deploy, "reconcile", reconcile)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    before = signal.getsignal(signal.SIGTERM)

    assert unit.main(str(deploy.spec_file(deploy.MAIN))) == 1
    assert signal.getsignal(signal.SIGTERM) == before
    assert state(deploy.MAIN)["phase"] == "merged" and git(repos.live, "rev-parse", "main") == head
    assert state(deploy.MAIN)["escapes"] == 1 and state(deploy.MAIN)["attempt"] == 0
    assert [c for c in host.calls if c[0] == "systemctl"] == switched("rmp-api", "rmp-worker")
    assert not deploy.spec_file(deploy.MAIN).with_name("result.json").exists() and seen.added == [] and seen.notes == []
    assert not deploy.stopped_file(deploy.MAIN).exists()


def test_the_window_lists_its_stopped_units_until_they_start(repos, systemd_run):
    class ListWatchingHost(FakeHost):
        """Records, with each systemctl call, the list of stopped units as it was."""

        def systemctl(self, *args):
            listed = deploy.stopped_file("t1")
            self.calls.append(("systemctl", *args, listed.read_text() if listed.exists() else None))

    head = repos.change({"app/a.py": "A = 2\n", "plugins/p/index.js": "v2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = ListWatchingHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "deployed"
    listed = "openclaw-gateway\nrmp-api\nrmp-worker\n"
    window = [("systemctl", "stop", "rmp-api", listed), ("systemctl", "stop", "openclaw-gateway", "rmp-worker", listed),
              ("systemctl", "start", "openclaw-gateway", "rmp-api", "rmp-worker", listed)]
    assert [c for c in host.calls if c[0] == "systemctl"] == window
    assert not deploy.stopped_file("t1").exists()

    # The revert window lists the same units the same way.
    repos.old = head
    head = repos.change({"app/a.py": "A = 3\n", "plugins/p/index.js": "v3\n"}, on=head)
    for path in (deploy.spec_file("t1"), deploy.state_file("t1")):
        path.unlink()
    deploy.queue(reviewed(repos, head=head))
    host = ListWatchingHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "rolled_back"
    assert [c for c in host.calls if c[0] == "systemctl"] == window * 2
    assert not deploy.stopped_file("t1").exists()

    deploy.state_file("t1").unlink()
    deploy.queue(reviewed(repos, "t2"))
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t2"
    listed = deploy.RUNS_DIR / "t2" / "stopped-units"
    assert (f"--property=ExecStopPost=/bin/sh -c 'test -s {listed} && xargs -r systemctl start --no-block < {listed}; "
            "exit 0'") in systemd_run.argvs[-1]


def test_the_stop_post_command_starts_the_listed_units(tmp_path):
    fakes, calls = tmp_path / "bin", tmp_path / "systemctl.log"
    fakes.mkdir()
    fake = fakes / "systemctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}"}
    # xargs runs only in front of the fake systemctl.
    assert shutil.which("systemctl", path=env["PATH"]) == str(fake)
    assert shutil.which("xargs", path=env["PATH"]) and not shutil.which("xargs", path=env["PATH"]).startswith(str(fakes))
    run_dir = tmp_path / "t1"
    run_dir.mkdir()
    command = deploy.stop_post_command(run_dir)

    (run_dir / "stopped-units").write_text("rmp-api\nrmp-worker\n")
    assert subprocess.run(["/bin/sh", "-c", command], env=env, timeout=30).returncode == 0
    assert calls.read_text() == "start --no-block rmp-api rmp-worker\n"

    calls.unlink()
    (run_dir / "stopped-units").unlink()
    assert subprocess.run(["/bin/sh", "-c", command], env=env, timeout=30).returncode == 0
    assert not calls.exists()


class BlippingHost(FakeHost):
    """The readiness baseline (a Postgres blip behind the API) and CI's check on the merged commit (GitHub) raise their
    queued errors in turn, then answer."""

    def __init__(self, live, *, baselines=(), waits=(), **kwargs):
        super().__init__(live, **kwargs)
        self.baselines, self.waits = list(baselines), list(waits)

    def readiness_report(self):
        if self.baselines:
            raise self.baselines.pop(0)
        return super().readiness_report()

    def wait_check(self, sha):
        if self.waits:
            self.calls.append(("wait_check", sha))
            raise self.waits.pop(0)
        return super().wait_check(sha)


def test_a_transient_error_before_the_change_is_retried(repos, monkeypatch, systemd_run):
    unit, seen = deploy_unit(monkeypatch)
    host = BlippingHost(repos.live, baselines=[RuntimeError("could not connect to server")])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    path = deploy.spec_file(deploy.MAIN)

    assert unit.main(str(path)) == 1
    run = state(deploy.MAIN)
    assert run["phase"] == "queued" and run["attempt"] == 1 and run["last_error"] == "could not connect to server"
    assert not path.with_name("result.json").exists() and seen.added == [] and seen.notes == []
    assert git(repos.live, "rev-parse", "main") == repos.old and not [c for c in host.calls if c[0] == "systemctl"]

    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    assert unit.main(str(path)) == 0
    assert json.loads(path.with_name("result.json").read_text())["status"] == "deployed" and seen.notes == []
    assert git(repos.live, "rev-parse", "main") == head and not deploy.state_file(deploy.MAIN).exists()


def test_three_errors_end_the_run_failed(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    host = BlippingHost(repos.live, baselines=[RuntimeError(f"blip {n}") for n in range(1, 4)])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    path = deploy.spec_file(deploy.MAIN)

    assert [unit.main(str(path)) for _ in range(3)] == [1, 1, 1]
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "failed" and result["summary"] == (
        "The deploy failed 3 times before changing anything (last: blip 3); main is unchanged.")
    [(note, incident)] = seen.notes
    assert note.startswith("Aura's deploy: failed.") and incident == f"deploy:main:{head[:12]}"
    assert not deploy.state_file(deploy.MAIN).exists() and git(repos.live, "rev-parse", "main") == repos.old


def test_a_github_error_while_waiting_for_ci_on_the_merge_commit_is_retried(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    head = repos.change({"app/a.py": "A = 2\n"})
    error = deploy.github.GitHubError("GET repos/x/commits/y/check-runs: 502 Bad Gateway")
    host = BlippingHost(repos.live, waits=[error])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    deploy.queue(reviewed(repos, head=head))
    path = deploy.spec_file("t1")

    assert unit.main(str(path)) == 1
    assert state()["phase"] == "landed" and state()["attempt"] == 1 and seen.added == []
    assert unit.main(str(path)) == 0
    shipped = seen.client.start_workflow.await_args.args[1]["report"]["shipped"]
    assert shipped["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert [c for c in host.calls if c[0] == "land"] == [("land", "aura/t1-x", "squash")]

    # Three errors: the run ends, and the change waits on GitHub's main.
    head = repos.change({"app/a.py": "A = 3\n"}, on=head)
    repos.old = git(repos.live, "rev-parse", "main")
    host = BlippingHost(repos.live, waits=[error] * 3)
    path.with_name("result.json").unlink()
    deploy.queue(reviewed(repos, head=head))
    assert [unit.main(str(path)) for _ in range(3)] == [1, 1, 1]
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "failed" and result["summary"] == (
        f"The deploy failed 3 times before changing anything (last: {error}); main is unchanged. GitHub's main has the "
        "change; it goes live with GitHub's main.")
    assert [c for c in host.calls if c[0] == "land"] == [("land", "aura/t1-x", "squash")]
    assert git(repos.live, "rev-parse", "main") == repos.old and not deploy.state_file("t1").exists()


@pytest.fixture
def reporting(repos, monkeypatch):
    """The reconciler's report of ended deploy runs, with the database (``db``), Slack and Temporal faked: the events it
    added (``events``), the notes it sent (``notes``) and the reply runs it started (``client``); ``host`` is the
    deploy host it sees."""
    from app import config, reconciler
    from app.production import ops_notify

    seen = SimpleNamespace(events=[], notes=[], client=SimpleNamespace(start_workflow=AsyncMock()),
                           host=FakeHost(repos.live))
    seen.db = SimpleNamespace(add=seen.events.append, get=AsyncMock(return_value=None), commit=AsyncMock())
    session = AsyncMock()
    session.__aenter__.return_value = seen.db
    monkeypatch.setattr(reconciler, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(reconciler, "connect_temporal", AsyncMock(return_value=seen.client))
    monkeypatch.setattr(config, "is_development_mode", lambda: False)
    monkeypatch.setattr(config, "get_coding_config",
                        lambda: {"repositories": {"rmp": {"remote": "Hyper-AI-Lab/openclaw-jev"}}})

    async def notify(message, *, incident_id):
        seen.notes.append((message, incident_id))
        return True

    monkeypatch.setattr(ops_notify, "notify_ops_slack", notify)
    monkeypatch.setattr(deploy, "Host", lambda *args, **kwargs: seen.host)
    seen.report = reconciler.report_ended_deploys
    return seen


def launched(task, launches, started=None, **fields):
    """Give the run of ``task`` ``launches`` launches, of which ``started`` checked in (all when None)."""
    deploy.write_json(deploy.state_file(task), {**state(task), "launches": launches,
                                                "started": launches if started is None else started, **fields})


async def test_a_run_whose_units_die_before_they_start_ends_failed_once(repos, systemd_run, reporting, monkeypatch):
    log, faked = deploy.RUNS_DIR / "main" / "deploy.log", deploy.subprocess.run

    def run(argv, **kwargs):
        # Each unit's output, appended to the run's log from the unit's start: the import error it dies of.
        if argv[:1] == ["systemd-run"]:
            with log.open("a") as out:
                out.write(f"unit {len(systemd_run.argvs) + 1}: ModuleNotFoundError: No module named 'x'\n")
        return faked(argv, **kwargs)

    monkeypatch.setattr(deploy.subprocess, "run", run)
    deploy.queue(main_spec("c" * 40))
    host = FakeHost(repos.live)
    # Each launch's unit dies before it runs main: it never checks in.
    assert [deploy.next_deploy(host) for _ in range(4)] == ["aura-deploy-main"] * 3 + [None]
    assert len(systemd_run.argvs) == 3 and state(deploy.MAIN)["launches"] == 3 and state(deploy.MAIN)["started"] == 0
    # The launches after the first keep the log, so the note's log holds every unit's error.
    dying = [f"unit {n}: ModuleNotFoundError: No module named 'x'\n" for n in (1, 2, 3)]
    assert log.read_text() == "".join(dying)

    await reporting.report()
    result = {"status": "failed", "source": "github", "head": "c" * 40, "ci": "success",
              "summary": f"The deploy unit ended 3 times before it started (see {log}), so nothing was deployed; "
                         "main is unchanged."}
    assert json.loads(deploy.spec_file(deploy.MAIN).with_name("result.json").read_text()) == result
    assert not deploy.state_file(deploy.MAIN).exists()
    [event] = reporting.events
    assert (event.event_type, event.entity_type, event.entity_id, event.event_payload) == (
        "coding.deploy", "deploy", "main", {**result, "note_delivered": True})
    [(note, incident)] = reporting.notes
    assert note.startswith("Aura's deploy: failed.") and result["summary"] in note
    assert incident == "deploy:main:cccccccccccc"
    reporting.client.start_workflow.assert_not_awaited()

    await reporting.report()
    assert len(reporting.events) == 1 and len(reporting.notes) == 1
    assert log.read_text() == "".join(dying)


def test_a_run_whose_third_launch_is_starting_is_not_ended(repos):
    deploy.queue(reviewed(repos))
    launched("t1", 3, started=0)
    before = deploy.state_file("t1").read_text()
    assert deploy.end_dead_runs(FakeHost(repos.live, units=["aura-deploy-t1.service"])) == []
    assert deploy.state_file("t1").read_text() == before


def test_a_unit_whose_run_has_no_state_does_nothing(repos, monkeypatch, capsys):
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "self_deploy", lambda *args, **kwargs: pytest.fail("a run without a state deployed"))
    deploy.queue(reviewed(repos))
    deploy.state_file("t1").unlink()
    for postpone in (False, True):
        assert unit.main(str(deploy.spec_file("t1")), postpone=postpone) == 0
        assert capsys.readouterr().out.splitlines()[-1].endswith(" the run of t1 has no state; nothing to do")
    assert not deploy.spec_file("t1").with_name("result.json").exists() and not deploy.state_file("t1").exists()
    assert seen.added == [] and seen.notes == [] and seen.client.start_workflow.await_count == 0


async def test_a_dead_reviewed_run_replies_and_lets_githubs_main_deploy(repos, systemd_run, reporting):
    deploy.queue(reviewed(repos))
    launched("t1", 3, started=0)
    deploy.queue(main_spec("c" * 40))
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"

    await reporting.report()
    assert reporting.notes == [] and not deploy.state_file("t1").exists()
    name, payload = reporting.client.start_workflow.await_args.args
    assert name == "CodingTaskWorkflow" and reporting.client.start_workflow.await_args.kwargs["id"] == "workflow-t1"
    assert payload["task_id"] == "t1" and payload["report"]["shipped"]["status"] == "failed"
    assert payload["report"]["shipped"]["source"] == "reviewed"
    [event] = reporting.events
    assert event.entity_type == "task" and event.event_payload == payload["report"]["shipped"]
    assert [argv[1] for argv in systemd_run.argvs] == ["--unit=aura-deploy-main"]


@pytest.mark.parametrize("deaths", [{"started": 0}, {"escapes": 3}])
async def test_a_dead_run_past_applying_keeps_its_state_and_stops_the_queue(repos, systemd_run, reporting, deaths):
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", head)
    deploy.queue(reviewed(repos, head=head))
    launched("t1", 3, phase="merged", old=repos.old, head=head, affected=["rmp-api", "rmp-worker"], baseline=[],
             venv={"target": str(repos.kinds / "fedcba9876543210"),
                   "previous": "/root/.openclaw/venvs/rmp/0123456789abcdef", "adopt": None}, **deaths)
    deploy.queue(main_spec("c" * 40))
    assert deploy.next_deploy(FakeHost(repos.live)) is None

    await reporting.report()
    kept = state()
    assert kept["phase"] == "merged" and kept["dead_noted"] is True
    assert kept["old"] == repos.old and kept["venv"]["previous"] == "/root/.openclaw/venvs/rmp/0123456789abcdef"
    [(note, incident)] = reporting.notes
    log = deploy.RUNS_DIR / "t1" / "deploy.log"
    assert note.startswith("Aura's deploy: stuck.") and (
        f"The deploy unit ended 3 times in phase merged with the live main at {head[:12]}, moved from "
        f"{repos.old[:12]} and not verified (see {log}); nothing else deploys until it is resumed by hand "
        "(specs/WP-09.md §0).") in note
    assert incident == f"deploy:t1:{head[:12]}" and reporting.client.start_workflow.await_count == 0
    assert not deploy.spec_file("t1").with_name("result.json").exists()

    await reporting.report()
    assert len(reporting.notes) == 1 and len(reporting.events) == 1
    assert deploy.next_deploy(FakeHost(repos.live)) is None and systemd_run.argvs == []


async def test_a_dead_run_is_reported_while_github_cannot_be_read(repos, systemd_run, reporting, monkeypatch):
    from app import reconciler

    deploy.queue(main_spec("c" * 40))
    launched(deploy.MAIN, 3, started=0)

    def fetch_main():
        raise RuntimeError("git fetch failed: Could not resolve host: github.com")

    reporting.host.fetch_main = fetch_main
    monkeypatch.setattr(reconciler, "prune_coding_jobs", lambda: [])
    stop = asyncio.Event()

    async def reconcile_once():
        stop.set()
        return {"skipped": True}

    monkeypatch.setattr(reconciler, "reconcile_once", reconcile_once)
    await reconciler.reconciler_loop(stop)
    [(note, incident)] = reporting.notes
    assert "The deploy unit ended 3 times before it started" in note and incident == "deploy:main:cccccccccccc"
    assert not deploy.state_file(deploy.MAIN).exists() and systemd_run.argvs == []


def test_a_unit_that_starts_and_waits_is_not_dead(repos, systemd_run, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, busy=[1]))
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    for launch in range(1, 5):
        assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
        assert unit.main(str(deploy.spec_file(deploy.MAIN))) == 0
        assert state(deploy.MAIN)["started"] == state(deploy.MAIN)["launches"] == launch
    assert deploy.end_dead_runs(FakeHost(repos.live)) == [] and state(deploy.MAIN)["phase"] == "queued"


def test_a_run_queued_by_batch_1_is_not_dead(repos, systemd_run):
    deploy.queue(main_spec("c" * 40))
    # Batch 1's state: no started, no escapes.
    deploy.write_json(deploy.state_file(deploy.MAIN), {"phase": "queued", "queued_at": state(deploy.MAIN)["queued_at"],
                                                       "attempt": 0, "launches": 4})
    assert deploy.end_dead_runs(FakeHost(repos.live)) == []
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    assert state(deploy.MAIN)["launches"] == 5 and state(deploy.MAIN)["started"] == 4
    # With the launch that gave it started, three launches that never check in make it dead.
    assert [deploy.next_deploy(FakeHost(repos.live)) for _ in range(3)] == ["aura-deploy-main"] * 2 + [None]
    [(task, spec, result)] = deploy.end_dead_runs(FakeHost(repos.live))
    assert task == deploy.MAIN and result["status"] == "failed" and spec == main_spec("c" * 40)


def test_aborting_a_queued_run_by_hand_ends_it_and_main_is_not_queued_again(repos, github_ci, systemd_run):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    deploy.write_json(deploy.state_file(deploy.MAIN), {**state(deploy.MAIN), "attempt": 1})
    outcome = []
    # The abort waits out a launch: it takes the launch lock, blocking.
    with open(deploy.RUNS_DIR / ".launch.lock", "w") as launching:
        fcntl.flock(launching, fcntl.LOCK_EX)
        aborting = threading.Thread(target=lambda: outcome.append(deploy.abort_run(deploy.MAIN)))
        aborting.start()
        aborting.join(0.3)
        assert aborting.is_alive() and systemd_run.stopped == []
    aborting.join(10)
    assert outcome == ["Aborted the deploy of main in phase queued: it is recorded failed, and its state is removed."]
    assert systemd_run.stopped == ["aura-deploy-main"] and not deploy.state_file(deploy.MAIN).exists()
    assert json.loads(deploy.spec_file(deploy.MAIN).with_name("result.json").read_text()) == {
        "status": "failed", "source": "github", "head": head,
        "summary": "Aborted by hand; nothing was deployed; main is unchanged."}
    assert deploy.watch_main(FakeHost(repos.live)) is None
    assert not deploy.state_file(deploy.MAIN).exists() and systemd_run.argvs == []

    deploy.queue(reviewed(repos))
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": "landed"})
    deploy.abort_run("t1")
    assert json.loads(deploy.spec_file("t1").with_name("result.json").read_text())["summary"] == (
        "Aborted by hand; nothing was deployed; main is unchanged. GitHub's main has the change; it goes live with "
        "GitHub's main.")


def test_aborting_a_run_past_applying_keeps_it(repos, systemd_run):
    deploy.queue(reviewed(repos))
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": "merged", "old": repos.old, "head": "c" * 40})
    before = deploy.state_file("t1").read_text()
    assert deploy.abort_run("t1") == ("The deploy of t1 is in phase merged, past the change, so its state is kept; "
                                      "the next idle pass resumes it.")
    assert systemd_run.stopped == ["aura-deploy-t1"] and deploy.state_file("t1").read_text() == before
    assert not deploy.spec_file("t1").with_name("result.json").exists()


def batch_1_state(launches, **fields):
    """A run's state as the deploy code before this one writes it: no ``started``, no ``escapes``."""
    queued_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    return {"phase": "queued", "queued_at": queued_at, "attempt": 0, "launches": launches, **fields}


def test_this_code_leaves_a_unit_of_the_previous_deploy_code_alone_while_it_runs(repos, github_ci, systemd_run):
    """This code ships through the deploy code before it: its unit deploys GitHub's main while rmp-api, restarted on
    this code, runs the reconciler's pass. That pass ends nothing and launches nothing while the unit runs, and nothing
    once the unit recorded its result and removed the run's state."""
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    deploy.write_json(deploy.state_file(deploy.MAIN), batch_1_state(1))
    before = deploy.state_file(deploy.MAIN).read_text()
    host = FakeHost(repos.live, units=["aura-deploy-main.service"])
    assert deploy.end_dead_runs(host) == [] and deploy.watch_main(host) is None
    assert deploy.state_file(deploy.MAIN).read_text() == before and systemd_run.argvs == []

    git(repos.live, "merge", "-q", "--ff-only", head)
    deploy.write_json(deploy.spec_file(deploy.MAIN).with_name("result.json"), {"status": "deployed", "head": head})
    deploy.state_file(deploy.MAIN).unlink()
    host.units = []
    assert deploy.end_dead_runs(host) == [] and deploy.watch_main(host) is None and systemd_run.argvs == []


@pytest.mark.parametrize("source", ["reviewed", "github"])
def test_a_run_the_previous_deploy_code_left_is_launched_and_deployed_by_this_code(repos, systemd_run, monkeypatch,
                                                                                  source):
    """A run the previous deploy code queued, or landed and left waiting, is launched by this launcher, which gives
    its state ``started``, and deployed by this unit: a landed run at exactly its recorded merge, without landing
    again."""
    unit, seen = deploy_unit(monkeypatch)
    host = FakeHost(repos.live)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    if source == "github":
        head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
        task, left = deploy.MAIN, batch_1_state(2)
        deploy.queue(main_spec(head))
    else:
        head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
        pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
        task, left = "t1", batch_1_state(2, phase="landed", pr=pr, merge=head)
        deploy.queue(reviewed(repos, head=head))
    deploy.write_json(deploy.state_file(task), left)

    assert deploy.next_deploy(FakeHost(repos.live)) == f"aura-deploy-{task}"
    assert {key: state(task)[key] for key in ("phase", "launches", "started")} == {
        "phase": left["phase"], "launches": 3, "started": 2}
    assert unit.main(str(deploy.spec_file(task))) == 0
    result = json.loads(deploy.spec_file(task).with_name("result.json").read_text())
    assert result["status"] == "deployed" and result["head"] == head and git(repos.live, "rev-parse", "main") == head
    assert not [c for c in host.calls if c[0] == "land"] and not deploy.state_file(task).exists()


def test_a_hand_edit_made_during_the_readiness_baseline_blocks_the_deploy(repos):
    rule = repos.mirror[".cursor/rules/"] / "r.mdc"

    class EditedDuringTheBaseline(FakeHost):
        def readiness_report(self):
            rule.write_text("edited by hand while readiness ran\n")
            return super().readiness_report()

    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = EditedDuringTheBaseline(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "blocked" and ".cursor/rules/r.mdc" in result["summary"]
    assert git(repos.live, "rev-parse", "main") == repos.old and rule.read_text() == "edited by hand while readiness ran\n"
    assert not [c for c in host.calls if c[0] in ("systemctl", "count")]


@pytest.mark.parametrize("failed_reads", [1, 2])
def test_a_failure_reading_the_live_main_in_the_window_is_an_error_before_the_change(repos, monkeypatch,
                                                                                      failed_reads):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    real_git, armed = deploy._git, []

    def git_failing(repo, *args, env=None):
        if armed and args == ("rev-parse", "refs/heads/main"):
            armed.pop()
            raise RuntimeError("git rev-parse failed: unable to read refs")
        return real_git(repo, *args, env=env)

    class ArmedAtTheFinalCount(FakeHost):
        """The next reads of the live main after the final count fail: the window's own, and its read after that."""

        def active_user_tasks(self):
            armed.extend([True] * failed_reads)
            return super().active_user_tasks()

    monkeypatch.setattr(deploy, "_git", git_failing)
    host = ArmedAtTheFinalCount(repos.live)
    with pytest.raises(RuntimeError, match="unable to read refs"):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    # Read again, the main is still at old: an error before the change. Unreadable twice, the run keeps applying,
    # and its resume reads the live main; either way nothing is reverted.
    assert state()["phase"] == ("landed" if failed_reads == 1 else "applying")
    assert git(repos.live, "rev-parse", "main") == repos.old
    assert not [c for c in host.calls if c[0] in ("checks", "pip") or c[1:] == (f"aura/revert-{head[:12]}", "merge")]
    assert git(repos.origin, "rev-parse", "main") == head


@pytest.mark.parametrize("stop", [deploy.Interrupted("SIGTERM"), RuntimeError("the log could not be written")])
def test_a_stop_right_after_the_fast_forward_counts_as_moved(repos, stop):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    stops = [stop]

    def log(message):
        # The first line after git merge returned; the stop comes once.
        if message.startswith("main moved") and stops:
            raise stops.pop()

    host = FakeHost(repos.live)
    if isinstance(stop, deploy.Interrupted):
        with pytest.raises(deploy.Interrupted):
            deploy.self_deploy(reviewed(repos, head=head), host, log=log)
        # Killed after git merge returned and before the phase said so: the run resumes from applying at head.
        assert state()["phase"] == "applying" and git(repos.live, "rev-parse", "main") == head
        assert [c for c in host.calls if c[0] == "systemctl"][-1] == ("systemctl", "start", "rmp-api", "rmp-worker")
        resumed = deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live), log=lambda m: None)
        assert resumed["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    else:
        result = deploy.self_deploy(reviewed(repos, head=head), host, log=log)
        assert result["status"] == "rolled_back" and "the log could not be written" in result["summary"]
        assert git(repos.live, "rev-parse", f"{result['revert']}^{{tree}}") == git(repos.live, "rev-parse",
                                                                                   f"{repos.old}^{{tree}}")


def window_lines(lines):
    """The log lines of the switch windows: each stop, the move and each start."""
    return [line for line in lines if line.startswith(("stopped ", "started ", "main moved "))]


def test_the_deploy_log_shows_stop_move_start_in_both_windows(repos):
    head = repos.change({"app/a.py": "A = 2\n", "plugins/p/index.js": "v2\n"})
    lines = []
    host = FakeHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    result = deploy.self_deploy(spec(repos, head), host, log=lines.append)
    assert result["status"] == "rolled_back"
    old, revert, units = repos.old[:12], result["revert"][:12], "openclaw-gateway, rmp-api, rmp-worker"
    assert window_lines(lines) == [
        "stopped rmp-api", "stopped openclaw-gateway, rmp-worker", f"main moved {old}..{head[:12]}", f"started {units}",
        "stopped rmp-api", "stopped openclaw-gateway, rmp-worker", f"main moved {head[:12]}..{revert}",
        f"started {units}"]
    # The second count comes between the API's stop and the others'.
    assert lines.index("stopped rmp-api") < lines.index("stopped openclaw-gateway, rmp-worker")

    repos.old = git(repos.live, "rev-parse", "main")
    head = repos.change({"app/a.py": "A = 3\n"}, on=repos.old)
    lines.clear()
    assert deploy.self_deploy(spec(repos, head), FakeHost(repos.live, busy=[0, 1]), log=lines.append) is None
    assert lines[lines.index("stopped rmp-api"):] == ["stopped rmp-api", "waiting: 1 active user task(s)",
                                                       "started rmp-api again"]


@pytest.mark.parametrize("waits_at", ["the reserve", "the final count", "the count after the step"])
def test_a_resumed_run_still_at_old_that_waits_goes_back_to_its_phase(repos, systemd_run, waits_at):
    files, affected = {"app/a.py": "A = 2\n"}, ["rmp-api", "rmp-worker"]
    if waits_at == "the count after the step":  # taken only for a change that stops units but not rmp-api
        files, affected = {"plugins/p/index.js": "v2\n"}, ["openclaw-gateway"]
    head = repos.change(files)
    deploy.queue(reviewed(repos, head=head))
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": "applying", "pr": pr, "merge": head,
                                                "old": repos.old, "head": head, "affected": affected, "baseline": []})
    busy = {"the reserve": [], "the final count": [1], "the count after the step": [0, 1]}[waits_at]
    host = FakeHost(repos.live, busy=busy)
    if waits_at == "the reserve":
        host.elapsed = lambda: deploy.DEPLOY_UNIT_MAX_SEC
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None) is None
    assert state()["phase"] == "landed" and git(repos.live, "rev-parse", "main") == repos.old
    assert [c for c in host.calls if c[0] == "systemctl"] == [("systemctl", "start", *affected)]
    # Before the change again, so a hand abort ends it.
    assert deploy.abort_run("t1").startswith("Aborted the deploy of t1 in phase landed")


def test_a_rollback_over_a_merge_commit_restores_the_old_tree(repos):
    """GitHub's main carries merge commits (a revert pull request merges with one), which git revert cannot take in a
    range; the rollback's revert commit is the old tree itself."""
    work = repos.tmp / "github-work"
    git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(work))
    git(work, "checkout", "-q", "-b", "side")
    write(work, {"docs/d.md": "a side change\n"})
    commit(work, "a side change")
    git(work, "checkout", "-q", "main")
    write(work, {"app/a.py": "A = 2\n"})
    commit(work, "a change on main")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "-m", "Merge the side change", "side")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", "main")
    assert len(git(work, "rev-list", "--parents", "-n", "1", head).split()) == 3

    host = FakeHost(repos.live, checks=[{"failure": "health failed", "canary": None}])
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and git(repos.live, "rev-parse", "main") == result["revert"]
    assert git(repos.live, "rev-parse", "main^{tree}") == git(repos.live, "rev-parse", f"{repos.old}^{{tree}}")
    assert git(repos.live, "rev-parse", "main^") == head
    assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]


def test_aborting_a_run_that_its_stop_ends_says_how_it_ended(repos, systemd_run, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    deploy.queue(main_spec("c" * 40))
    deploy.write_json(deploy.state_file(deploy.MAIN), {**state(deploy.MAIN), "attempt": 2})
    path = deploy.spec_file(deploy.MAIN)

    def the_unit_ends_on_sigterm():
        # The running unit, before the change: the stop's SIGTERM is its third attempt, which it records.
        unit.record(str(path), json.loads(path.read_text()), deploy.record_attempt(deploy.MAIN, "SIGTERM"))

    systemd_run.on_stop = the_unit_ends_on_sigterm
    summary = "The deploy failed 3 times before changing anything (last: SIGTERM); main is unchanged."
    assert deploy.abort_run(deploy.MAIN) == f"Stopped aura-deploy-main; the stop ended the run: failed: {summary}"
    assert json.loads(path.with_name("result.json").read_text())["summary"] == summary
    assert not deploy.state_file(deploy.MAIN).exists() and len(seen.notes) == 1


class KilledWithoutAWord(BaseException):
    """Stands in for SIGKILL or the OOM killer: no handler of the unit sees it, so its main never ends the launch."""


class KillingHost(FakeHost):
    """Killed without a word at its first systemctl call, its readiness baseline or CI's wait, as ``kill_in`` names."""

    def __init__(self, live, *, kill_in, **kwargs):
        super().__init__(live, **kwargs)
        self.kill_in = kill_in

    def die(self, step):
        if self.kill_in == step:
            self.kill_in = None
            raise KilledWithoutAWord(step)

    def systemctl(self, *args):
        self.die("systemctl")
        super().systemctl(*args)

    def readiness_report(self):
        self.die("baseline")
        return super().readiness_report()

    def wait_check(self, sha):
        self.die("wait_check")
        return super().wait_check(sha)


def killed_after_check_in(task, the_spec, host):
    """One launch whose unit checks in, then is killed without a word: its main's own end never runs."""
    assert deploy.mark_started(task)
    with pytest.raises(KilledWithoutAWord):
        deploy.self_deploy(the_spec, host, log=lambda m: None)


@pytest.mark.parametrize("phase", ["merged", "reverting"])
async def test_a_run_killed_without_a_word_three_times_mid_change_is_stuck_once(repos, systemd_run, reporting, phase):
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", head)
    deploy.queue(reviewed(repos, head=head))
    deploy.write_json(deploy.state_file("t1"), {
        **state(), "phase": phase, "old": repos.old, "head": head, "affected": ["rmp-api", "rmp-worker"],
        "baseline": [], **({"failure": "CANARY FAIL: task failed"} if phase == "reverting" else {})})
    deploy.queue(main_spec("c" * 40))
    for _ in range(3):
        assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t1"
        killed_after_check_in("t1", reviewed(repos, head=head), KillingHost(repos.live, kill_in="systemctl"))
    assert deploy.next_deploy(FakeHost(repos.live)) is None and len(systemd_run.argvs) == 3
    assert state()["escapes"] == 2 and state()["attempt"] == 0

    await reporting.report()
    [(note, incident)] = reporting.notes
    assert note.startswith("Aura's deploy: stuck.") and f"ended 3 times in phase {phase}" in note
    assert state()["phase"] == phase and state()["dead_noted"] is True and state()["old"] == repos.old
    await reporting.report()
    assert len(reporting.notes) == 1 and deploy.next_deploy(FakeHost(repos.live)) is None
    assert len(systemd_run.argvs) == 3


@pytest.mark.parametrize("source", ["github", "reviewed"])
async def test_a_run_killed_without_a_word_three_times_before_the_change_ends_failed_once(repos, systemd_run,
                                                                                        reporting, source):
    if source == "github":
        head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
        task, the_spec, step = deploy.MAIN, main_spec(head), "baseline"
    else:
        head = repos.change({"app/a.py": "A = 2\n"})
        task, the_spec, step = "t1", reviewed(repos, head=head), "wait_check"
    deploy.queue(the_spec)
    for _ in range(3):
        assert deploy.next_deploy(FakeHost(repos.live)) == f"aura-deploy-{task}"
        killed_after_check_in(task, the_spec, KillingHost(repos.live, kill_in=step))
    assert deploy.next_deploy(FakeHost(repos.live)) is None and len(systemd_run.argvs) == 3

    await reporting.report()
    log = deploy.RUNS_DIR / task / "deploy.log"
    summary = (f"The deploy unit ended 3 times before it finished (see {log}), so nothing was deployed; main is "
               "unchanged.")
    result = json.loads(deploy.spec_file(task).with_name("result.json").read_text())
    assert result["status"] == "failed" and git(repos.live, "rev-parse", "main") == repos.old
    assert not deploy.state_file(task).exists()
    if source == "github":
        assert result["summary"] == summary
        [(note, incident)] = reporting.notes
        assert note.startswith("Aura's deploy: failed.") and summary in note
        reporting.client.start_workflow.assert_not_awaited()
    else:
        assert result["summary"] == f"{summary} GitHub's main has the change; it goes live with GitHub's main."
        assert reporting.notes == []
        shipped = reporting.client.start_workflow.await_args.args[1]["report"]["shipped"]
        assert shipped == result
    await reporting.report()
    assert len(reporting.events) == 1


@pytest.mark.parametrize("waits_on", ["the code-reload lock", "a busy count"])
def test_a_resumed_launch_that_only_waits_is_not_counted(repos, systemd_run, monkeypatch, waits_on):
    unit, seen = deploy_unit(monkeypatch)
    head = repos.change({"app/a.py": "A = 2\n"})
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    deploy.queue(reviewed(repos, head=head))
    pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
    if waits_on == "the code-reload lock":
        git(repos.live, "merge", "-q", "--ff-only", head)
        phase, busy = "merged", []
    else:
        phase, busy = "applying", [1] * 8
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": phase, "pr": pr, "merge": head, "old": repos.old,
                                                "head": head, "affected": ["rmp-api", "rmp-worker"], "baseline": []})
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, busy=busy))
    monkeypatch.setattr(deploy, "LOCK_WAIT_SEC", 0)
    with open(deploy.CODE_RELOAD_LOCK, "w") as lock:
        if waits_on == "the code-reload lock":
            fcntl.flock(lock, fcntl.LOCK_EX)
        for launch in range(1, 5):
            assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t1"
            assert unit.main(str(deploy.spec_file("t1"))) == 0
            run = state()
            assert run["launches"] == run["started"] == run["ended"] == launch
            assert run["attempt"] == run["escapes"] == 0
    assert deploy.end_dead_runs(FakeHost(repos.live)) == [] and seen.added == []


def test_a_stopping_deploy_unit_counts_as_running(repos, systemd_run):
    class ListingHost(FakeHost):
        """Lists the deploy units the way the host does, through systemctl."""

        deploy_units = deploy.Host.deploy_units

    deploy.queue(reviewed(repos))
    launched("t1", 3, started=0)
    deploy.queue(main_spec("c" * 40))
    before = deploy.state_file("t1").read_text()
    # Its unit is still in its SIGTERM handler or its ExecStopPost=: the run is left alone, and nothing launches.
    systemd_run.units = [("aura-deploy-t1.service", "deactivating")]
    host = ListingHost(repos.live)
    assert host.deploy_units() == ["aura-deploy-t1.service"]
    assert deploy.gate(host) == ("a deploy unit is running", False)
    assert deploy.end_dead_runs(host) == [] and deploy.next_deploy(host) is None
    assert deploy.state_file("t1").read_text() == before and systemd_run.argvs == []

    systemd_run.units = [("aura-deploy-t1.service", "inactive")]
    assert [task for task, _, _ in deploy.end_dead_runs(host)] == ["t1"]
    assert deploy.next_deploy(host) == "aura-deploy-main"


@pytest.mark.parametrize("phase", ["queued", "restarted"])
async def test_an_exception_escaping_the_launch_three_times_ends_the_run(repos, systemd_run, reporting, monkeypatch,
                                                                         phase):
    unit, seen = deploy_unit(monkeypatch)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", head)
    deploy.queue(main_spec(head))
    if phase == "restarted":
        deploy.write_json(deploy.state_file(deploy.MAIN), {**state(deploy.MAIN), "phase": "restarted",
                                                           "old": repos.old, "head": head, "affected": ["rmp-api"],
                                                           "baseline": []})
    # Before the change, GitHub's head is live already (unchanged); restarted, the checks pass (deployed). Either way
    # the result cannot be written, and the error escapes the unit with its state still there.
    real_write_json, full = deploy.write_json, [True]

    def write_json(path, data):
        if full and path.name == "result.json":
            raise OSError(28, "No space left on device")
        real_write_json(path, data)

    monkeypatch.setattr(deploy, "write_json", write_json)
    for _ in range(3):
        assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
        with pytest.raises(OSError, match="No space left"):
            unit.main(str(deploy.spec_file(deploy.MAIN)))
    assert deploy.next_deploy(FakeHost(repos.live)) is None and len(systemd_run.argvs) == 3

    full.clear()
    await reporting.report()
    [(note, incident)] = reporting.notes
    if phase == "queued":
        assert "The deploy unit ended 3 times before it finished" in note and not deploy.state_file(deploy.MAIN).exists()
        assert json.loads(deploy.spec_file(deploy.MAIN).with_name("result.json").read_text())["status"] == "failed"
    else:
        assert note.startswith("Aura's deploy: stuck.") and state(deploy.MAIN)["dead_noted"] is True


@pytest.mark.parametrize("counted", ["escapes", "attempt"])
def test_a_kill_right_after_a_death_is_counted_counts_it_once(repos, systemd_run, monkeypatch, counted):
    unit, seen = deploy_unit(monkeypatch)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    if counted == "escapes":
        git(repos.live, "merge", "-q", "--ff-only", head)
        deploy.write_json(deploy.state_file(deploy.MAIN), {**state(deploy.MAIN), "phase": "merged", "old": repos.old,
                                                           "head": head, "affected": ["rmp-api"], "baseline": []})
        host = FakeHost(repos.live, kill_at=("stop", 1))
    else:
        host = BlippingHost(repos.live, baselines=[RuntimeError("could not connect to server")])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    real_write_json, armed = deploy.write_json, [True]

    def write_json(path, data):
        real_write_json(path, data)
        if armed and path.name == "deploy-state.json" and data.get(counted) == 1:
            armed.clear()
            raise KilledWithoutAWord("right after the death was counted")

    monkeypatch.setattr(deploy, "write_json", write_json)
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    with pytest.raises(KilledWithoutAWord):
        unit.main(str(deploy.spec_file(deploy.MAIN)))
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    assert state(deploy.MAIN)[counted] == 1 and state(deploy.MAIN)["escapes" if counted == "attempt" else "attempt"] == 0


def test_a_removed_run_state_is_never_recreated(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))

    class AbortedWhileLanding(FakeHost):
        """The run's state is removed while the unit lands, as an end or an abort by hand would."""

        def land(self, commit_sha, branch, title, body, method):
            deploy.state_file("t1").unlink()
            return super().land(commit_sha, branch, title, body, method)

    result = deploy.self_deploy(reviewed(repos, head=head), AbortedWhileLanding(repos.live), log=lambda m: None)
    assert result["status"] == "deployed" and not deploy.state_file("t1").exists()


@pytest.fixture
def readiness(monkeypatch):
    """The real checks after a deploy (``deploy_checks.run``), with RMP's health and the gateway answering, readiness
    reporting ``after`` (set by the test) once the change is live, and the canary passing unless ``canaries`` holds
    its failure lines, in turn."""
    from app.coding import deploy_checks

    seen = SimpleNamespace(after={}, canaries=[])
    monkeypatch.setattr(deploy_checks, "_wait_ok", lambda url, seconds: True)
    monkeypatch.setattr(deploy_checks, "readiness_report", lambda: dict(seen.after))
    monkeypatch.setattr(deploy_checks, "canary", lambda live: (seen.canaries.pop(0) if seen.canaries else "ok", None))
    return seen


class ReadinessHost(FakeHost):
    """Takes ``before`` as its readiness baseline and runs the real checks."""

    def __init__(self, live, *, before, **kwargs):
        super().__init__(live, **kwargs)
        self.before = before

    def readiness_report(self):
        return dict(self.before)

    def checks(self, restarted, baseline, *, ignore=()):
        self.calls.append(("checks", tuple(restarted), tuple(baseline), *([tuple(ignore)] if ignore else [])))
        return super(FakeHost, self).checks(restarted, baseline, ignore=ignore)


def ship_main(repos, monkeypatch, host):
    """Deploy a change to app/ on GitHub's main through the deploy unit on ``host``: its exit status, the result it
    recorded, and what it recorded and said (``deploy_unit``)."""
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    deploy.queue(main_spec(merged_on_github(repos, {"app/a.py": "A = 2\n"})))
    path = deploy.spec_file(deploy.MAIN)
    code = unit.main(str(path))
    return code, json.loads(path.with_name("result.json").read_text()), seen


NEW_FAILING = ("New or tightened readiness checks fail on this host: backup_manifest; they did not count against the "
               "deploy.")


def test_a_new_failing_check_is_reported_not_reverted(repos, monkeypatch, readiness):
    readiness.after = {"telemetry": "pass", "backup_manifest": "fail"}
    host = ReadinessHost(repos.live, before={"telemetry": "pass"})
    code, result, seen = ship_main(repos, monkeypatch, host)
    assert code == 0 and result["status"] == "deployed" and result["new_failing"] == ["backup_manifest"]
    assert NEW_FAILING in result["summary"] and git(repos.live, "rev-parse", "main") == result["head"]
    assert not [c for c in host.calls if c[0] == "land"]
    [(note, incident)] = seen.notes
    assert note.startswith("Aura's change is live.") and NEW_FAILING in note
    assert incident == f"deploy:main:{result['head'][:12]}"


def test_a_tightened_check_is_reported_not_reverted(repos, monkeypatch, readiness):
    readiness.after = {"telemetry": "pass", "backup_manifest": "fail"}
    host = ReadinessHost(repos.live, before={"telemetry": "pass", "backup_manifest": "warn"})
    code, result, seen = ship_main(repos, monkeypatch, host)
    assert code == 0 and result["status"] == "deployed" and result["new_failing"] == ["backup_manifest"]
    assert NEW_FAILING in result["summary"] and not [c for c in host.calls if c[0] == "land"]
    [(note, _)] = seen.notes
    assert NEW_FAILING in note


def test_a_passing_check_that_fails_rolls_back(repos, readiness):
    readiness.after = {"telemetry": "pass", "backup_manifest": "fail"}
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = ReadinessHost(repos.live, before={"telemetry": "pass", "backup_manifest": "pass"})
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and result["error"] == "readiness checks failed: backup_manifest"
    assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]
    assert git(repos.live, "rev-parse", "main^{tree}") == git(repos.live, "rev-parse", f"{repos.old}^{{tree}}")


def test_a_check_failing_before_and_after_is_ignored(repos, monkeypatch, readiness):
    readiness.after = {"telemetry": "fail", "slack": "pass"}
    host = ReadinessHost(repos.live, before={"telemetry": "fail", "slack": "pass"})
    code, result, seen = ship_main(repos, monkeypatch, host)
    assert code == 0 and result["status"] == "deployed" and result["new_failing"] == []
    assert "readiness checks fail" not in result["summary"] and seen.notes == []


def test_a_canary_that_times_out_in_both_checks_still_publishes_the_revert(repos):
    class TimingOutHost(FakeHost):
        """Its checks raise the canary's timeout, after the change and again after the revert."""

        def checks(self, restarted, baseline, **kwargs):
            super().checks(restarted, baseline, **kwargs)
            raise subprocess.TimeoutExpired(["bash", "ops/canary.sh"], 600)

    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = TimingOutHost(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and len([c for c in host.calls if c[0] == "checks"]) == 2
    assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]
    timeout = "Command '['bash', 'ops/canary.sh']' timed out after 600 seconds"
    assert f"the checks still fail: the checks failed ({timeout})" in result["summary"]
    assert git(repos.live, "rev-parse", "main") == result["revert"] == git(repos.origin, "rev-parse", "main")


def test_a_lost_canary_slot_neither_rolls_back_nor_opens_a_revert(repos, monkeypatch):
    from app.coding import deploy_checks

    class RealChecksHost(FakeHost):
        """Runs the deploy's own checks on the live tree: their waits, readiness and pauses are the test's fakes, and
        the tree's canary.sh runs for real."""

        def checks(self, restarted, baseline, *, ignore=()):
            self.calls.append(("checks", tuple(restarted)))
            return deploy.Host.checks(self, restarted, baseline, ignore=ignore)

    callers = repos.tmp / "callers.log"
    monkeypatch.setenv("CANARY_CALLERS", str(callers))
    # The head's canary loses the canary slot on four tries, its task compensated, and on the fifth another canary
    # holds the canary lock.
    head = merged_on_github(repos, {"app/a.py": "A = 2\n", "ops/canary.sh": (
        'printf "%s\\n" "$RMP_CANARY_CALLER" >> "$CANARY_CALLERS"\n'
        'if [ "$(wc -l < "$CANARY_CALLERS")" -lt 5 ]; then echo "CANARY INCONCLUSIVE: task compensated"\n'
        'else echo "CANARY INCONCLUSIVE: another canary held the canary lock"; fi\nexit 3\n')})
    monkeypatch.setattr(deploy_checks, "_wait_ok", lambda url, seconds: True)
    monkeypatch.setattr(deploy_checks, "readiness_report", lambda: {"telemetry": "fail"})
    pauses = []
    # The checks' pauses between canary tries are recorded instead of slept; only deploy_checks sees the change.
    monkeypatch.setattr(deploy_checks, "time", SimpleNamespace(sleep=pauses.append))
    host = RealChecksHost(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    # Deployed, its canary recorded skipped with the reason; no revert, no pull request.
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert result["canary"] == "skipped"
    assert result["canary_reason"] == "inconclusive: CANARY INCONCLUSIVE: another canary held the canary lock"
    assert ("health and readiness passed and the canary was inconclusive (CANARY INCONCLUSIVE: another canary held the "
            "canary lock)." in result["summary"])
    assert not [c for c in host.calls if c[0] == "land"] and git(repos.origin, "rev-parse", "main") == head
    # Each of its tries ran as the deploy's caller.
    assert callers.read_text().splitlines() == ["deploy"] * deploy_checks.CANARY_TRIES
    assert pauses == [deploy_checks.CANARY_WAIT_SEC] * deploy_checks.CANARY_TRIES


def test_a_canary_compensated_on_every_try_rolls_back(repos, monkeypatch):
    from app.coding import deploy_checks

    class RealChecksHost(FakeHost):
        """Runs the deploy's own checks on the live tree: their waits, readiness and pauses are the test's fakes, and
        the tree's canary.sh runs for real."""

        def checks(self, restarted, baseline, *, ignore=()):
            self.calls.append(("checks", tuple(restarted)))
            return deploy.Host.checks(self, restarted, baseline, ignore=ignore)

    # The live tree's canary passes. The head's task is compensated on every try, as when each task of the head raises.
    write(repos.live, {"ops/canary.sh": 'echo "CANARY OK"\n'})
    repos.old = commit(repos.live, "a canary that passes")
    git(repos.live, "push", "-q", "origin", "main")
    head = merged_on_github(repos, {"app/a.py": "A = 2\n",
                                    "ops/canary.sh": 'echo "CANARY INCONCLUSIVE: task compensated"\nexit 3\n'})
    monkeypatch.setattr(deploy_checks, "_wait_ok", lambda url, seconds: True)
    monkeypatch.setattr(deploy_checks, "readiness_report", lambda: {"telemetry": "fail"})
    pauses = []
    # The checks' pauses between canary tries are recorded instead of slept; only deploy_checks sees the change.
    monkeypatch.setattr(deploy_checks, "time", SimpleNamespace(sleep=pauses.append))
    host = RealChecksHost(repos.live)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    # A failure, not a lost slot: rolled back, the revert landed on GitHub, and the reverted tree's canary passes.
    assert result["status"] == "rolled_back"
    assert result["error"] == "CANARY FAIL: the canary's task was compensated on all 5 tries"
    assert git(repos.live, "rev-parse", "main") == result["revert"] == git(repos.origin, "rev-parse", "main")
    assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]
    assert "Aura is healthy again" in result["summary"]
    assert pauses == [deploy_checks.CANARY_WAIT_SEC] * deploy_checks.CANARY_TRIES


class FailingBack(FakeHost):
    """The revert window's first ``systemctl`` call ``fail`` (its arguments) fails, once, after it is recorded."""

    def __init__(self, live, *, fail, **kwargs):
        super().__init__(live, **kwargs)
        self.fail = fail

    def systemctl(self, *args):
        super().systemctl(*args)
        reverting = deploy.state_file(deploy.MAIN).exists() and state(deploy.MAIN)["phase"] == "reverting"
        if args == self.fail and reverting:
            self.fail = None
            raise subprocess.CalledProcessError(1, ["systemctl", *args])


def test_a_revert_window_that_fails_still_publishes_the_revert_and_says_so(repos):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    # The units' start fails once the tree moved back; the window starts them again on its way out.
    host = FailingBack(repos.live, fail=("start", "rmp-api", "rmp-worker"),
                       checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and git(repos.live, "rev-parse", "main") == result["revert"]
    assert (f"; reverting main to {result['revert'][:12]} and restarting rmp-api, rmp-worker failed (Command "
            "'['systemctl', 'start', 'rmp-api', 'rmp-worker']' returned non-zero exit status 1.); Aura is healthy "
            "again; GitHub's main is reverted too") in result["summary"]
    # The window started what it stopped; the publish and the re-check still ran.
    assert [c for c in host.calls if c[0] in ("systemctl", "checks", "land")][-4:] == [
        ("systemctl", "start", "rmp-api", "rmp-worker"), ("systemctl", "start", "rmp-api", "rmp-worker"),
        ("land", f"aura/revert-{head[:12]}", "merge"), ("checks", ("rmp-api", "rmp-worker"), ("telemetry",))]
    assert git(repos.origin, "rev-parse", "main") == result["revert"]


def test_a_revert_window_that_fails_before_the_tree_moved_is_resumed_without_publishing_again(repos, monkeypatch,
                                                                                             systemd_run):
    unit, seen = deploy_unit(monkeypatch)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    path = deploy.spec_file(deploy.MAIN)
    # The revert window's stop of rmp-api fails: the live main is still at the failed head.
    host = FailingBack(repos.live, fail=("stop", "rmp-api"), checks=[{"failure": "CANARY FAIL: task failed",
                                                                      "canary": None}])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    assert unit.main(str(path)) == 1
    run = state(deploy.MAIN)
    # Published all the same, and recorded; the run keeps reverting, with the escape counted.
    assert run["phase"] == "reverting" and run["published"]["status"] == "merged" and run["escapes"] == 1
    assert git(repos.live, "rev-parse", "main") == head and git(repos.origin, "rev-parse", "main") == run["revert"]
    assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]
    assert not [c for c in host.calls if c[0] == "checks"][1:] and not path.with_name("result.json").exists()
    assert seen.added == [] and seen.notes == []

    # The next pass resumes the window, and does not publish again.
    host = FakeHost(repos.live)
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
    assert unit.main(str(path)) == 1
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "rolled_back" and result["revert_pr"] == run["published"]
    assert git(repos.live, "rev-parse", "main") == run["revert"] and not deploy.state_file(deploy.MAIN).exists()
    assert not [c for c in host.calls if c[0] == "land"]
    assert [c for c in host.calls if c[0] in ("systemctl", "checks")] == [
        *switched("rmp-api", "rmp-worker"), ("checks", ("rmp-api", "rmp-worker"), ("telemetry",))]
    [(note, _)] = seen.notes
    assert note.startswith("Aura's change failed its checks and was rolled back.")


async def test_a_revert_window_that_keeps_failing_before_the_tree_moved_leaves_the_run_stuck(repos, monkeypatch,
                                                                                             systemd_run, reporting):
    unit, seen = deploy_unit(monkeypatch)
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    path = deploy.spec_file(deploy.MAIN)
    hosts = [FailingBack(repos.live, fail=("stop", "rmp-api"), checks=[{"failure": "CANARY FAIL: task failed",
                                                                        "canary": None}])]
    hosts += [FailingBack(repos.live, fail=("stop", "rmp-api")) for _ in range(2)]
    monkeypatch.setattr(deploy, "Host", lambda: hosts.pop(0))
    for _ in range(3):
        assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-main"
        assert unit.main(str(path)) == 1
    assert state(deploy.MAIN)["escapes"] == 3 and deploy.next_deploy(FakeHost(repos.live)) is None
    monkeypatch.setattr(deploy, "Host", lambda *args, **kwargs: reporting.host)
    await reporting.report()
    [(note, _)] = reporting.notes
    assert note.startswith("Aura's deploy: stuck.") and "ended 3 times in phase reverting" in note
    assert git(repos.live, "rev-parse", "main") == head and state(deploy.MAIN)["published"]["status"] == "merged"
    assert git(repos.origin, "rev-parse", "main") == state(deploy.MAIN)["revert"]


@pytest.mark.parametrize("publish", ["blocked", "failed", "merged"])
def test_a_rollback_reports_healthy_again_when_only_the_github_ancestor_clause_fails(repos, monkeypatch, readiness,
                                                                                     publish):
    from app.coding import deploy_checks

    def report():
        # claude_direct's clause that fails until GitHub's main holds the revert: GitHub's main contains the live main.
        contained = subprocess.run(["git", "merge-base", "--is-ancestor", git(repos.live, "rev-parse", "main"), "main"],
                                   cwd=repos.origin, capture_output=True).returncode == 0
        return {"telemetry": "pass", "claude_direct": "pass" if contained else "fail"}

    monkeypatch.setattr(deploy_checks, "readiness_report", report)
    readiness.canaries = ["CANARY FAIL: task failed"]
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    # The revert's pull request waits for a label, so its test check fails; or GitHub cannot be reached; or it merges.
    lands = {"blocked": ["failure"], "failed": [deploy.github.GitHubError("POST repos/x/pulls: 502 Bad Gateway")],
             "merged": []}[publish]
    host = ReadinessHost(repos.live, before=report(), lands=lands)
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and result["error"] == "CANARY FAIL: task failed"
    calls = [c for c in host.calls if c[0] in ("checks", "land")]
    units = ("rmp-api", "rmp-worker")
    if publish == "blocked":
        url = result["revert_pr"]["pr"]["url"]
        assert f"; Aura is healthy again; on GitHub the revert waits in {url} (its test check is failure)." in (
            result["summary"])
        assert calls == [("checks", units, ("telemetry", "claude_direct")),
                         ("land", f"aura/revert-{head[:12]}", "merge"),
                         ("checks", units, ("telemetry", "claude_direct"), ("claude_direct",))]
    elif publish == "failed":
        assert ("; Aura is healthy again; the revert is not on GitHub yet (POST repos/x/pulls: 502 Bad Gateway)."
                in result["summary"])
        assert calls == [("checks", units, ("telemetry", "claude_direct")),
                         ("land", f"aura/revert-{head[:12]}", "merge"),
                         ("checks", units, ("telemetry", "claude_direct"), ("claude_direct",))]
    else:
        assert "; Aura is healthy again; GitHub's main is reverted too" in result["summary"]
        # The re-check comes after the publish, with nothing left out once the revert merged.
        assert calls == [("checks", units, ("telemetry", "claude_direct")),
                         ("land", f"aura/revert-{head[:12]}", "merge"),
                         ("checks", units, ("telemetry", "claude_direct"))]


class KilledInTheReCheck(FakeHost):
    """Killed in its second checks, the re-check after the revert was published."""

    def checks(self, restarted, baseline, **kwargs):
        result = super().checks(restarted, baseline, **kwargs)
        if len([c for c in self.calls if c[0] == "checks"]) == 2:
            raise deploy.Interrupted("SIGTERM")
        return result


def test_a_rollback_killed_after_its_publish_does_not_publish_again(repos):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = KilledInTheReCheck(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    run = state()
    assert run["phase"] == "reverting" and run["published"]["status"] == "merged"
    assert git(repos.origin, "rev-parse", "main") == run["revert"]

    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and result["revert_pr"] == run["published"]
    assert "Aura is healthy again; GitHub's main is reverted too" in result["summary"]
    assert not [c for c in host.calls if c[0] == "land"]


@pytest.mark.parametrize("first", [deploy.github.GitHubError("POST repos/x/pulls: 502 Bad Gateway"), "failure"],
                         ids=["error", "waiting"])
def test_a_resumed_rollback_publishes_again_only_after_a_publish_that_failed_with_an_error(repos, first):
    head = repos.change({"app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = KilledInTheReCheck(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}],
                              lands=["merged", first])
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    run = state()
    assert run["phase"] == "reverting" and run["published"]["status"] == ("failed" if first != "failure" else "blocked")
    assert git(repos.origin, "rev-parse", "main") == head

    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    lands = [c for c in host.calls if c[0] == "land"]
    if first == "failure":
        # The revert's pull request is on GitHub, waiting: it is not opened again.
        assert lands == [] and result["revert_pr"] == run["published"]
        assert f"on GitHub the revert waits in {run['published']['pr']['url']}" in result["summary"]
    else:
        assert lands == [("land", f"aura/revert-{head[:12]}", "merge")] and result["revert_pr"]["status"] == "merged"
        assert "GitHub's main is reverted too" in result["summary"]
        assert git(repos.origin, "rev-parse", "main") == run["revert"]
    assert result["status"] == "rolled_back"


@pytest.fixture
def pauses(monkeypatch):
    """The pauses between the tries of Kirill's note, recorded instead of slept."""
    seen = []

    async def sleep(seconds):
        seen.append(seconds)

    monkeypatch.setattr(deploy.asyncio, "sleep", sleep)
    return seen


def run_noting_unit(tmp_path, monkeypatch, answers, *, source="github", commit=None):
    """Run the deploy unit for a run that rolls back, whose tries of Kirill's note answer ``answers`` in turn (an
    exception in it is raised) and whose database commit raises ``commit`` when given: the unit's exit status, the
    order of its steps and what it recorded and started (``deploy_unit``)."""
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(unit.deploy, "CODE_RELOAD_LOCK", tmp_path / "code-reload.lock")
    monkeypatch.setattr(unit.deploy, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(unit.deploy, "self_deploy", lambda the_spec, host, *, log: {
        "status": "rolled_back", "head": "c" * 40, "commits": ["Fix the greeting (#12)"], "summary": "Rolled back."})
    host = FakeHost(tmp_path)
    monkeypatch.setattr(unit.deploy, "Host", lambda: host)
    steps, answers = [], list(answers)

    async def notify(message, *, incident_id):
        steps.append("note")
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(unit, "notify_ops_slack", notify)
    seen.db.add = lambda event: steps.append("event") or seen.added.append(event)
    if commit:
        seen.db.commit = AsyncMock(side_effect=commit)
    seen.client.start_workflow = AsyncMock(side_effect=lambda *args, **kwargs: steps.append("reply"))
    the_spec = main_spec("c" * 40) if source == "github" else {
        **reviewed(SimpleNamespace(old="b" * 40)), "context": {"task_id": "t1"}}
    deploy.queue(the_spec)
    code = unit.main(str(deploy.spec_file(the_spec["task_id"])))
    return code, steps, seen


def test_the_note_is_retried_and_logged_as_it_went(tmp_path, monkeypatch, capsys, pauses):
    code, steps, seen = run_noting_unit(tmp_path, monkeypatch, [False, False, True])
    out = capsys.readouterr().out
    # The note goes first; the event is written once it was delivered.
    assert code == 1 and steps == ["note", "note", "note", "event"] and pauses == [30, 120]
    assert out.count("told Kirill") == 1 and "not delivered" not in out
    assert seen.added[0].event_payload["note_delivered"] is True
    assert seen.added[0].event_payload["status"] == "rolled_back"


def test_the_note_goes_out_when_the_event_cannot_be_written(tmp_path, monkeypatch, capsys, pauses):
    code, steps, seen = run_noting_unit(tmp_path, monkeypatch, [True], commit=RuntimeError("could not connect"))
    out = capsys.readouterr().out
    assert code == 1 and steps == ["note", "event"] and pauses == [] and "told Kirill" in out
    assert "recording the result on the task failed (could not connect)" in out
    assert json.loads((tmp_path / "runs" / "main" / "result.json").read_text())["status"] == "rolled_back"

    # A reviewed job's reply run starts all the same; it sends no note of its own.
    code, steps, seen = run_noting_unit(tmp_path, monkeypatch, [], source="reviewed",
                                        commit=RuntimeError("could not connect"))
    assert steps == ["event", "reply"] and seen.added[0].event_payload["status"] == "rolled_back"
    assert "note_delivered" not in seen.added[0].event_payload


def test_a_reply_run_that_cannot_start_is_logged_once_the_result_is_recorded(tmp_path, monkeypatch, capsys, pauses):
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(unit.deploy, "CODE_RELOAD_LOCK", tmp_path / "code-reload.lock")
    monkeypatch.setattr(unit.deploy, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(unit.deploy, "self_deploy", lambda the_spec, host, *, log: {
        "status": "deployed", "head": "c" * 40, "summary": "Deployed cccccccccccc."})
    monkeypatch.setattr(unit.deploy, "Host", lambda: FakeHost(tmp_path))
    monkeypatch.setattr(unit, "connect_temporal", AsyncMock(side_effect=RuntimeError("Temporal is unavailable")))
    the_spec = {**reviewed(SimpleNamespace(old="b" * 40)), "context": {"task_id": "t1"}}
    deploy.queue(the_spec)
    assert unit.main(str(deploy.spec_file("t1"))) == 0
    assert "starting the reply run workflow-t1 failed (Temporal is unavailable)" in capsys.readouterr().out
    assert seen.added[0].event_payload["status"] == "deployed" and not deploy.state_file("t1").exists()


def test_an_undelivered_note_is_logged_as_undelivered(tmp_path, monkeypatch, capsys, pauses):
    code, steps, seen = run_noting_unit(tmp_path, monkeypatch, [False, RuntimeError("Slack is down"), False])
    out = capsys.readouterr().out
    assert steps == ["note", "note", "note", "event"] and pauses == [30, 120]
    assert "told Kirill" not in out and "the note to Kirill was not delivered after 3 tries" in out
    assert "a try of the note to Kirill failed (Slack is down)" in out
    assert seen.added[0].event_payload["note_delivered"] is False


async def test_the_reports_note_goes_first_on_its_own_and_is_retried(repos, systemd_run, reporting, pauses,
                                                                      monkeypatch, caplog):
    from app.production import ops_notify

    deploy.queue(main_spec("c" * 40))
    launched(deploy.MAIN, 3, started=0)
    steps, answers = [], [False, True]

    async def notify(message, *, incident_id):
        steps.append("note")
        return answers.pop(0)

    monkeypatch.setattr(ops_notify, "notify_ops_slack", notify)
    reporting.db.add = lambda event: steps.append("event") or reporting.events.append(event)
    reporting.db.commit = AsyncMock(side_effect=RuntimeError("could not connect"))
    caplog.set_level(logging.INFO, logger="rmp.reconciler")
    await reporting.report()
    assert steps == ["note", "note", "event"] and pauses == [30]
    assert reporting.events[0].event_payload["note_delivered"] is True
    assert "Recording the ended deploy of main failed: could not connect" in caplog.text
    # A delivered note is logged as information, not as a warning.
    told = [r for r in caplog.records if r.getMessage() == "The ended deploy of main: told Kirill"]
    assert [r.levelno for r in told] == [logging.INFO]


async def test_a_report_whose_note_cannot_be_written_records_it_undelivered(repos, systemd_run, reporting,
                                                                         monkeypatch, caplog):
    def unwritable(result, repo):
        raise KeyError("repositories")

    monkeypatch.setattr(deploy, "deploy_note", unwritable)
    deploy.queue(main_spec("c" * 40))
    launched(deploy.MAIN, 3, started=0)
    await reporting.report()
    [event] = reporting.events
    assert reporting.notes == [] and event.event_payload["note_delivered"] is False
    assert event.event_payload["status"] == "failed"
    assert "Telling Kirill about the ended deploy of main failed: 'repositories'" in caplog.text


def reload_lock_held():
    """Whether the code-reload lock is held, here or by another process: a probe through a descriptor of its own."""
    with open(deploy.CODE_RELOAD_LOCK, "w") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


@pytest.mark.parametrize("early, status", [("unchanged", "unchanged"), ("blocked", "blocked"),
                                           ("main moved", "failed"), ("CI on the merge commit", "blocked"),
                                           ("the third attempt", "failed")])
def test_an_early_result_waits_while_a_restore_holds_the_lock(repos, monkeypatch, early, status):
    """A result reached before the deploy takes the code-reload lock is recorded under it, taken at once: while a
    restore holds it, nothing is recorded or sent, and the run keeps its state."""
    unit, seen = deploy_unit(monkeypatch)
    error = deploy.github.GitHubError("GET repos/x/commits/y/check-runs: 502 Bad Gateway")
    if early == "unchanged":
        head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
        git(repos.live, "merge", "-q", "--ff-only", head)
        the_spec, host = main_spec(head), FakeHost(repos.live)
    else:
        head = repos.change({"app/a.py": "A = 2\n"})
        the_spec = reviewed(repos, head=head)
        host = {"blocked": FakeHost(repos.live, lands=["failure", "failure"]), "main moved": FakeHost(repos.live),
                "CI on the merge commit": FakeHost(repos.live, ci={head: "failure"}),
                "the third attempt": BlippingHost(repos.live, waits=[error, error])}[early]
        if early == "main moved":
            write(repos.live, {"docs/d.md": "another deploy\n"})
            commit(repos.live, "another deploy")
    monkeypatch.setattr(deploy, "Host", lambda: host)
    task, path = the_spec["task_id"], deploy.spec_file(the_spec["task_id"])
    deploy.queue(the_spec)
    if early == "the third attempt":
        deploy.write_json(deploy.state_file(task), {**state(task), "attempt": 2})

    with open(deploy.CODE_RELOAD_LOCK, "w") as restore:
        fcntl.flock(restore, fcntl.LOCK_EX)
        assert unit.main(str(path)) == 0
    assert not path.with_name("result.json").exists() and seen.added == [] and seen.notes == []
    assert seen.client.start_workflow.await_count == 0
    # The run keeps its state; a last attempt that found the lock held is not counted.
    kept = state(task)
    assert kept["attempt"] == (2 if early == "the third attempt" else 0)
    assert kept["phase"] == ("landed" if early in ("CI on the merge commit", "the third attempt") else "queued")

    held = []
    seen.db.add = lambda event: held.append(reload_lock_held()) or seen.added.append(event)
    unit.main(str(path))
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == status and held == [True] and not deploy.state_file(task).exists()
    assert not reload_lock_held()


def test_a_result_reached_under_the_lock_is_recorded_without_letting_go_of_it(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live))
    real_self_deploy, returned = deploy.self_deploy, []

    def self_deploy(*args, **kwargs):
        result = real_self_deploy(*args, **kwargs)
        returned.append(reload_lock_held())
        return result

    monkeypatch.setattr(deploy, "self_deploy", self_deploy)
    held = []
    seen.db.add = lambda event: held.append(reload_lock_held()) or seen.added.append(event)
    deploy.queue(main_spec(merged_on_github(repos, {"app/a.py": "A = 2\n"})))
    assert unit.main(str(deploy.spec_file(deploy.MAIN))) == 0
    # Still held when the deploy returned its result, and while it is recorded; free once the unit is done.
    assert returned == [True] and held == [True] and not reload_lock_held()
    assert seen.added[0].event_payload["status"] == "deployed"


def test_a_host_that_cannot_be_made_is_an_error_before_the_change(repos, monkeypatch, capsys):
    """Making the deploy's host reads the coding settings; a failure there is retried like any error before the change,
    and its last attempt is recorded under the code-reload lock, taken at once, or waits while a restore holds it."""
    unit, seen = deploy_unit(monkeypatch)

    def unreadable():
        raise ValueError("settings.json: Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(deploy, "Host", unreadable)
    deploy.queue(main_spec(merged_on_github(repos, {"app/a.py": "A = 2\n"})))
    path = deploy.spec_file(deploy.MAIN)
    assert unit.main(str(path)) == 1 and not path.with_name("result.json").exists() and seen.added == []
    run = state(deploy.MAIN)
    assert run["attempt"] == 1 and run["last_error"].startswith("settings.json: Expecting value")
    assert run["ended"] == run["started"] and "stopped before the change (settings.json" in capsys.readouterr().out

    with open(deploy.CODE_RELOAD_LOCK, "w") as restore:
        fcntl.flock(restore, fcntl.LOCK_EX)
        # An attempt before the last is counted while a restore holds the lock, and records nothing.
        assert unit.main(str(path)) == 1
        assert state(deploy.MAIN)["attempt"] == 2 and not path.with_name("result.json").exists() and seen.added == []
        # The last one waits, uncounted.
        assert unit.main(str(path)) == 0
    assert state(deploy.MAIN)["attempt"] == 2 and not path.with_name("result.json").exists() and seen.added == []

    held = []
    seen.db.add = lambda event: held.append(reload_lock_held()) or seen.added.append(event)
    assert unit.main(str(path)) == 1
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "failed" and "(last: settings.json: Expecting value" in result["summary"]
    assert held == [True] and not deploy.state_file(deploy.MAIN).exists() and not reload_lock_held()


def test_a_land_whose_response_was_lost_is_found_merged_and_not_landed_again(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    github = {}

    class LosesTheLandsAnswer(FakeHost):
        """GitHub merges the pull request, and its answer never arrives."""

        def land(self, commit_sha, branch, title, body, method):
            super().land(commit_sha, branch, title, body, method)
            raise deploy.github.GitHubError("PUT repos/x/pulls/3/merge: connection reset by peer")

    head = repos.change({"app/a.py": "A = 2\n"})
    hosts = [LosesTheLandsAnswer(repos.live, merged=github), FakeHost(repos.live, merged=github)]
    monkeypatch.setattr(deploy, "Host", lambda: hosts.pop(0))
    deploy.queue(reviewed(repos, head=head))
    path = deploy.spec_file("t1")
    first, relaunched = hosts

    assert unit.main(str(path)) == 1
    assert state()["phase"] == "queued" and state()["attempt"] == 1 and git(repos.origin, "rev-parse", "main") == head
    # The first try looks nothing up: it has no earlier try.
    assert [c for c in first.calls if c[0] in ("land", "merged_pull")] == [("land", "aura/t1-x", "squash")]

    assert unit.main(str(path)) == 0
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "deployed" and result["pr"] == github["aura/t1-x"]["pr"] and result["head"] == head
    assert [c for c in relaunched.calls if c[0] in ("land", "merged_pull")] == [("merged_pull", "aura/t1-x")]
    assert git(repos.live, "rev-parse", "main") == head and ("wait_check", head) in relaunched.calls


def test_a_retried_land_that_github_never_merged_lands_again(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    head = repos.change({"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live, lands=[deploy.github.GitHubError("POST repos/x/pulls: 502 Bad Gateway")])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    deploy.queue(reviewed(repos, head=head))
    path = deploy.spec_file("t1")
    assert unit.main(str(path)) == 1 and state()["attempt"] == 1
    assert unit.main(str(path)) == 0
    assert json.loads(path.with_name("result.json").read_text())["status"] == "deployed"
    assert [c for c in host.calls if c[0] in ("land", "merged_pull")] == [
        ("land", "aura/t1-x", "squash"), ("merged_pull", "aura/t1-x"), ("land", "aura/t1-x", "squash")]


def test_the_watcher_leaves_a_stopping_main_unit_its_run(repos, github_ci, systemd_run):
    class ListingHost(FakeHost):
        """Lists the deploy units the way the host does, through systemctl."""

        deploy_units = deploy.Host.deploy_units

    first = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = ListingHost(repos.live)
    assert deploy.watch_main(host) == "aura-deploy-main"
    queued = (deploy.spec_file(deploy.MAIN).read_text(), deploy.state_file(deploy.MAIN).read_text())
    later = repos.change({"app/a.py": "A = 3\n"}, on=first)
    git(repos.live, "push", "-q", "origin", f"{later}:refs/heads/main")
    # Its unit is still in its SIGTERM handler or its ExecStopPost=: the run it may still record is left as it is.
    systemd_run.units = [("aura-deploy-main.service", "deactivating")]
    assert deploy.watch_main(host) is None and len(systemd_run.argvs) == 1
    assert (deploy.spec_file(deploy.MAIN).read_text(), deploy.state_file(deploy.MAIN).read_text()) == queued

    systemd_run.units = [("aura-deploy-main.service", "inactive")]
    assert deploy.watch_main(host) == "aura-deploy-main" and len(systemd_run.argvs) == 2
    assert json.loads(deploy.spec_file(deploy.MAIN).read_text())["head"] == later


def test_a_note_that_cannot_be_written_still_lets_the_result_be_recorded(tmp_path, monkeypatch, capsys, pauses):
    def unwritable(result, repo):
        raise KeyError("repositories")

    monkeypatch.setattr(deploy, "deploy_note", unwritable)
    code, steps, seen = run_noting_unit(tmp_path, monkeypatch, [True])
    out = capsys.readouterr().out
    assert steps == ["event"] and "writing the note to Kirill failed ('repositories')" in out
    assert seen.added[0].event_payload["note_delivered"] is False


@pytest.mark.parametrize("slack, status", [("pass", "deployed"), ("fail", "rolled_back")])
def test_a_run_the_previous_deploy_code_left_compares_its_baseline_as_that_code_did(repos, readiness, slack, status):
    """The deploy code before this one recorded the readiness baseline as the list of the checks failing then. A run
    of it that this code resumes counts every other check as passed then: a check failing now and then is ignored, and
    one failing now only fails the deploy."""
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", head)
    deploy.queue(main_spec(head))
    deploy.write_json(deploy.state_file(deploy.MAIN), {
        **batch_1_state(1, started=1, escapes=1), "phase": "restarted", "old": repos.old, "head": head,
        "affected": ["rmp-api", "rmp-worker"], "baseline": ["telemetry"]})
    readiness.after = {"telemetry": "fail", "slack": slack}
    result = deploy.self_deploy(main_spec(head), ReadinessHost(repos.live, before={}), log=lambda m: None)
    assert result["status"] == status
    if status == "deployed":
        assert result["new_failing"] == [] and git(repos.live, "rev-parse", "main") == head
    else:
        assert result["error"] == "readiness checks failed: slack"


@pytest.mark.parametrize("publish", ["merged", "blocked"])
def test_a_rollback_the_previous_deploy_code_left_is_published_once_and_rechecked_as_that_code_compared(
        repos, readiness, publish):
    """A run the deploy code before this one was killed in while it reverted: the tree moved back to its recorded
    revert, its baseline the list of the checks failing then, and no publish recorded. This code finishes the revert
    window, publishes the revert once, then re-checks, counting every check missing from the list as passed then and
    leaving ``claude_direct`` out while the revert waits on GitHub."""
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    git(repos.live, "merge", "-q", "--ff-only", head)
    revert = git(repos.live, "-c", "user.name=RMP deploy", "-c", "user.email=rmp@aura.local", "commit-tree",
                 f"{repos.old}^{{tree}}", "-p", head, "-m", f"Revert {head[:12]}: the deploy's checks failed")
    git(repos.live, "merge", "-q", "--ff-only", revert)
    deploy.queue(main_spec(head))
    deploy.write_json(deploy.state_file(deploy.MAIN), {
        **batch_1_state(1, started=1, escapes=1), "phase": "reverting", "old": repos.old, "head": head,
        "affected": ["rmp-api", "rmp-worker"], "baseline": ["telemetry"], "failure": "CANARY FAIL: task failed",
        "revert": revert})
    readiness.after = {"telemetry": "fail", "claude_direct": "pass" if publish == "merged" else "fail"}
    host = ReadinessHost(repos.live, before={}, lands=["failure"] if publish == "blocked" else [])
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and result["revert"] == revert and "Aura is healthy again" in (
        result["summary"])
    assert result["revert_pr"]["status"] == publish and git(repos.live, "rev-parse", "main") == revert
    assert [c for c in host.calls if c[0] in ("systemctl", "land", "checks")] == [
        *switched("rmp-api", "rmp-worker"), ("land", f"aura/revert-{head[:12]}", "merge"),
        ("checks", ("rmp-api", "rmp-worker"), ("telemetry",), *([("claude_direct",)] if publish == "blocked" else []))]


# A head's hashed lock files, as from WP-09 batch 5.
LOCKED = {"requirements.txt": "x==2 --hash=sha256:aa\n",
          "requirements-dev.txt": "-r requirements.txt\ny==1 --hash=sha256:bb\n"}


class VenvWatchingHost(FakeHost):
    """Records, with each systemctl call, the live main and where the venv link points (``dir`` while it is the real
    directory), and reads the run's state at the first stop."""

    def __init__(self, live, **kwargs):
        super().__init__(live, **kwargs)
        self.at_first_stop = None

    def systemctl(self, *args):
        if args[0] == "stop" and self.at_first_stop is None and deploy.state_file("t1").exists():
            self.at_first_stop = state()
        super().systemctl(*args)
        link = self.live / "venv"
        self.calls[-1] = (*self.calls[-1], git(self.live, "rev-parse", "main"),
                          os.readlink(link) if link.is_symlink() else "dir")


def test_a_lock_change_builds_before_the_stop_and_switches_before_the_tree_moves(repos):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    host = VenvWatchingHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    target, old = built_venv(), repos.old
    assert [c for c in host.calls if c[0] in ("build_venv", "systemctl", "switch_venv")] == [
        ("build_venv", str(target), ["requirements-dev.txt", "requirements.txt"]),
        ("systemctl", "stop", "rmp-api", old, "dir"), ("systemctl", "stop", "rmp-worker", old, "dir"),
        ("switch_venv", str(target), old),
        ("systemctl", "start", "rmp-api", "rmp-worker", head, str(target))]
    # Built from exactly the head's lock files, with their hashes required, and stamped.
    lock = deploy.RUNS_DIR / "t1" / "lock"
    assert {path.name: path.read_text() for path in lock.iterdir()} == LOCKED
    python = str(target / "bin" / "python")
    assert repos.venv_runs == [
        ["python3", "-m", "venv", str(target)],
        [python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--require-hashes", "-r",
         "requirements-dev.txt"],
        [python, "-m", "pip", "check"]]
    assert venvs.stamp_of(target) == venvs.lock_hash(lock) and os.readlink(repos.link) == str(target)


def test_a_rollback_moves_the_tree_then_switches_the_venv_back(repos):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    host = VenvWatchingHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back"
    target, revert, previous = built_venv(), result["revert"], state()["venv"]["previous"]
    assert [c for c in host.calls if c[0] in ("systemctl", "switch_venv")][-4:] == [
        ("systemctl", "stop", "rmp-api", head, str(target)), ("systemctl", "stop", "rmp-worker", head, str(target)),
        ("switch_venv", previous, revert), ("systemctl", "start", "rmp-api", "rmp-worker", revert, previous)]
    # Back on production's own venv, the directory the first switch moved, with nothing pruned.
    assert os.readlink(repos.link) == previous and (Path(previous) / "bin" / "python").read_text() == "production's\n"
    assert target.is_dir() and not [c for c in host.calls if c[0] == "prune"]


def test_a_deploy_without_a_lock_change_builds_nothing(repos):
    head = repos.change({"app/a.py": "A = 2\n", "requirements.in": "x==2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "deployed"
    assert not [c for c in host.calls if c[0] in ("build_venv", "switch_venv", "prune")] and repos.venv_runs == []
    assert repos.link.is_dir() and not repos.link.is_symlink() and state()["venv"] is None
    assert not (deploy.RUNS_DIR / "t1" / "lock").exists() and not venvs.VENVS_ROOT.exists()


def test_the_unit_runs_on_the_resolved_venv(repos, systemd_run):
    deploy.queue(reviewed(repos))
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t1"
    real = os.path.join(os.path.realpath(repos.link), "bin", "python")
    assert systemd_run.argvs[-1][-3:] == [real, str(repos.live / "ops" / "coding_deploy.py"),
                                          str(deploy.spec_file("t1"))]

    resolved = repos.kinds / "0123456789abcdef"
    (resolved / "bin").mkdir(parents=True)
    shutil.rmtree(repos.link)
    repos.link.symlink_to(resolved)
    deploy.state_file("t1").unlink()
    deploy.queue(reviewed(repos, "t2"))
    assert deploy.next_deploy(FakeHost(repos.live)) == "aura-deploy-t2"
    # The unit's own imports stay in the venv it started on, whatever the link points at later.
    assert systemd_run.argvs[-1][-3] == os.path.join(os.path.realpath(resolved), "bin", "python")


def test_a_venv_link_is_ignored(tmp_path):
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", str(repo))
    shutil.copy(ROOT / ".gitignore", repo / ".gitignore")
    venv = tmp_path / "venvs" / "rmp" / "0123456789abcdef"
    venv.mkdir(parents=True)
    (repo / "venv").symlink_to(venv)
    assert subprocess.run(["git", "check-ignore", "-q", "venv"], cwd=repo).returncode == 0
    assert git(repo, "status", "--porcelain") == "?? .gitignore"


def test_the_first_switch_records_the_moved_directory_as_previous(repos):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    host = VenvWatchingHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "deployed"
    # The lock files the real directory serves are old's: requirements.txt alone.
    adopt = venvs.lock_hash(deploy.RUNS_DIR / "t1" / "lock-old")
    assert sorted(path.name for path in (deploy.RUNS_DIR / "t1" / "lock-old").iterdir()) == ["requirements.txt"]
    moved = repos.kinds / adopt[:16]
    plan = {"target": str(built_venv()), "previous": str(moved), "adopt": adopt}
    assert host.at_first_stop["phase"] == "applying" and host.at_first_stop["venv"] == plan
    assert venvs.stamp_of(moved) == adopt and (moved / "bin" / "python").read_text() == "production's\n"
    # Deployed: every venv but the target and the moved directory goes.
    assert ("prune", tuple(sorted((plan["target"], plan["previous"])))) in host.calls
    assert sorted(os.listdir(repos.kinds)) == sorted((adopt[:16], built_venv().name))


def test_a_revert_of_the_first_lock_reuses_the_moved_venv_and_builds_nothing(repos):
    # The first lock ships: production's directory moves under the lock hash of the requirements.txt it served.
    locked = repos.change({**LOCKED})
    deploy.queue(reviewed(repos, head=locked))
    assert deploy.self_deploy(reviewed(repos, head=locked), FakeHost(repos.live), log=lambda m: None)["status"] == (
        "deployed")
    moved = Path(state()["venv"]["previous"])
    assert venvs.stamp_of(moved) == state()["venv"]["adopt"] and repos.link.is_symlink()
    builds = len(repos.venv_runs)

    # Its revert restores the old requirements.txt and deletes requirements-dev.txt.
    repos.old = locked
    revert = repos.change({"requirements.txt": BASE["requirements.txt"]}, deletes=["requirements-dev.txt"], on=locked)
    for path in (deploy.spec_file("t1"), deploy.state_file("t1")):
        path.unlink()
    deploy.queue(reviewed(repos, head=revert))
    host = FakeHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=revert), host, log=lambda m: None)["status"] == "deployed"
    assert sorted(path.name for path in (deploy.RUNS_DIR / "t1" / "lock").iterdir()) == ["requirements.txt"]
    assert built_venv() == moved and len(repos.venv_runs) == builds
    assert os.readlink(repos.link) == str(moved) and (moved / "bin" / "python").read_text() == "production's\n"


def killed_at_the_fast_forward(monkeypatch, stop):
    """``git merge --ff-only`` raises ``stop`` once, before it runs: the window was killed or failed between its venv
    switch and its fast-forward."""
    real_git, armed = deploy._git, [stop]

    def git_stopping(repo, *args, env=None):
        if armed and args[:2] == ("merge", "--ff-only"):
            raise armed.pop()
        return real_git(repo, *args, env=env)

    monkeypatch.setattr(deploy, "_git", git_stopping)


def test_a_run_killed_between_the_switch_and_the_fast_forward_stays_applying(repos, monkeypatch):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    killed_at_the_fast_forward(monkeypatch, deploy.Interrupted("SIGTERM"))
    host = FakeHost(repos.live)
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    run, target = state(), built_venv()
    assert run["phase"] == "applying" and git(repos.live, "rev-parse", "main") == repos.old
    assert os.readlink(repos.link) == str(target) and run["venv"]["target"] == str(target)
    # The units start on the old tree and the new venv, as the unit's ExecStopPost= would.
    assert [c for c in host.calls if c[0] == "systemctl"][-1] == ("systemctl", "start", "rmp-api", "rmp-worker")

    # Resumed: the API's drain finds a task, and the run stays applying, since its venv moved.
    host = FakeHost(repos.live, busy=[0, 1])
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None) is None
    assert state()["phase"] == "applying" and state()["venv"] == run["venv"]
    assert [c[:3] for c in host.calls if c[0] in ("systemctl", "count")] == [
        ("systemctl", "start", "rmp-api"), ("count", 0), ("systemctl", "stop", "rmp-api"), ("count", 1),
        ("systemctl", "start", "rmp-api")]

    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert state()["venv"] == run["venv"] and os.readlink(repos.link) == str(target)
    assert ("prune", tuple(sorted((run["venv"]["target"], run["venv"]["previous"])))) in host.calls


def test_a_failure_between_the_switch_and_the_fast_forward_switches_the_venv_back(repos, monkeypatch):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    killed_at_the_fast_forward(monkeypatch, RuntimeError("git merge failed: unable to write the index"))
    host = FakeHost(repos.live)
    with pytest.raises(RuntimeError, match="unable to write the index"):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    # An error before the change: the venv link is back at the recorded previous venv before the units start, and
    # the run is back in its phase before applying.
    previous = state()["venv"]["previous"]
    assert state()["phase"] == "landed" and os.readlink(repos.link) == previous
    assert [c[:2] for c in host.calls if c[0] in ("systemctl", "switch_venv")][-3:] == [
        ("switch_venv", str(built_venv())), ("switch_venv", previous), ("systemctl", "start")]

    result = deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "deployed" and os.readlink(repos.link) == str(built_venv())
    assert state()["venv"]["previous"] == previous


@pytest.mark.parametrize("kill, then", [("after", "deployed"), ("after", "rolled_back"), ("before", "deployed")])
def test_a_kill_inside_the_first_switch_leaves_the_link_at_the_new_venv(repos, monkeypatch, kill, then):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    real_exchange, armed = venvs.exchange, [True]

    def exchange(first, second):
        # SIGTERM lands at the first switch's one exchange: just after it, or just before it.
        if armed:
            armed.clear()
            if kill == "after":
                real_exchange(first, second)
            raise deploy.Interrupted("SIGTERM")
        real_exchange(first, second)

    monkeypatch.setattr(venvs, "exchange", exchange)
    host = FakeHost(repos.live)
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    run, target = state(), built_venv()
    previous = Path(run["venv"]["previous"])
    # Either venv, never none: the units start on one of them, on the old tree.
    assert [c for c in host.calls if c[0] == "systemctl"][-1] == ("systemctl", "start", "rmp-api", "rmp-worker")
    assert git(repos.live, "rev-parse", "main") == repos.old
    if kill == "after":
        # The link is at the new venv and production's directory at its recorded place: the run stays applying.
        assert os.readlink(repos.link) == str(target) and run["phase"] == "applying"
        assert previous.is_dir() and not previous.is_symlink() and venvs.stamp_of(previous) == run["venv"]["adopt"]
    else:
        # Nothing moved: production's directory is still the live venv, and the run is back before applying.
        assert repos.link.is_dir() and not repos.link.is_symlink() and run["phase"] == "landed"

    host = FakeHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}]
                    if then == "rolled_back" else [])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == then and state()["venv"] == run["venv"]
    if then == "deployed":
        assert os.readlink(repos.link) == str(target) and git(repos.live, "rev-parse", "main") == head
    else:
        # The revert puts the link at production's own directory, where the exchange put it.
        assert os.readlink(repos.link) == str(previous) and git(repos.live, "rev-parse", "main") == result["revert"]
    assert (previous / "bin" / "python").read_text() == "production's\n" and not previous.is_symlink()


@pytest.mark.parametrize("waits_at", ["the reserve", "the final count", "the drain"])
def test_a_resumed_run_whose_venv_moved_stays_applying_while_it_waits(repos, systemd_run, waits_at):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    target = repos.kinds / "fedcba9876543210"
    (target / "bin").mkdir(parents=True)
    previous = repos.kinds / "0123456789abcdef"
    previous.mkdir()
    shutil.rmtree(repos.link)
    repos.link.symlink_to(target)
    pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
    plan = {"target": str(target), "previous": str(previous), "adopt": None}
    deploy.write_json(deploy.state_file("t1"), {**state(), "phase": "applying", "pr": pr, "merge": head,
                                                "old": repos.old, "head": head, "affected": ["rmp-api", "rmp-worker"],
                                                "baseline": [], "venv": plan})
    host = FakeHost(repos.live, busy={"the reserve": [], "the final count": [1], "the drain": [0, 1]}[waits_at])
    if waits_at == "the reserve":
        host.elapsed = lambda: deploy.DEPLOY_UNIT_MAX_SEC
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None) is None
    assert state()["phase"] == "applying" and state()["venv"] == plan and os.readlink(repos.link) == str(target)
    assert git(repos.live, "rev-parse", "main") == repos.old
    # Not before the change, so a hand abort keeps it.
    assert "past the change, so its state is kept" in deploy.abort_run("t1")


def test_a_run_killed_after_the_venv_switch_rolls_back_to_the_recorded_previous(repos):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live, kill_at=("start", 1)), log=lambda m: None)
    run, target = state(), built_venv()
    assert run["phase"] == "merged" and os.readlink(repos.link) == str(target)

    host = FakeHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back"
    # The link was at target when the run resumed; the revert puts it at the recorded previous, not at target.
    assert [c[:2] for c in host.calls if c[0] == "switch_venv"] == [("switch_venv", str(target)),
                                                                      ("switch_venv", run["venv"]["previous"])]
    assert os.readlink(repos.link) == run["venv"]["previous"] != str(target)


def test_a_resumed_deploy_keeps_the_recorded_previous_venv(repos):
    # Production's venv is a link already, to a venv an earlier lock built; a venv older than that one is left over.
    previous, older = repos.kinds / "0123456789abcdef", repos.kinds / "00000000000000aa"
    for venv in (previous, older):
        (venv / "bin").mkdir(parents=True)
    shutil.rmtree(repos.link)
    repos.link.symlink_to(previous)
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live, kill_at=("start", 1)), log=lambda m: None)
    target = built_venv()
    assert state()["venv"] == {"target": str(target), "previous": str(previous), "adopt": None}

    host = FakeHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "deployed"
    assert ("prune", tuple(sorted((str(target), str(previous))))) in host.calls
    assert sorted(os.listdir(repos.kinds)) == sorted((previous.name, target.name))


def test_a_revert_killed_between_the_tree_and_the_venv_switches_back(repos):
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}],
                    kill_at=("switch_venv", 2))
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    run, target = state(), built_venv()
    assert run["phase"] == "reverting" and git(repos.live, "rev-parse", "main") == run["revert"]
    assert os.readlink(repos.link) == str(target) and not [c for c in host.calls if c[0] == "land" and c[2] == "merge"]

    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and os.readlink(repos.link) == run["venv"]["previous"]
    assert [c[:2] for c in host.calls if c[0] == "switch_venv"] == [("switch_venv", run["venv"]["previous"])]
    assert [c for c in host.calls if c[0] == "land"] == [("land", f"aura/revert-{head[:12]}", "merge")]


@pytest.fixture
def web_venv(repos, monkeypatch):
    """The web backends' venv, untracked in the tmp_path web-stack mirror, with what its requirements do not name."""
    venv = repos.mirror["web-stack/"] / "backends" / ".venv"
    monkeypatch.setattr(deploy, "WEB_VENV", venv)
    write(venv, {"bin/python3": "web's\n", "lib/heavy.py": "installed by hand\n"})
    (venv / "bin" / "python").symlink_to("python3")
    return venv


class WebInstallingHost(MainWatchingHost):
    """Its install of the web stack's requirements writes ``lib/installed.py`` into the venv in place, and records the
    live main and whether the copy from before the change was there."""

    def install_web_stack(self):
        venv = deploy.WEB_VENV
        self.calls.append(("install_web_stack", git(self.live, "rev-parse", "main"),
                           venv.with_name(".venv.before-t1").is_dir()))
        write(venv, {"lib/installed.py": f"{git(self.live, 'rev-parse', 'main')}\n"})


def files_in(tree: Path):
    """Every file and link under ``tree`` with its content or target."""
    return {str(path.relative_to(tree)): os.readlink(path) if path.is_symlink() else path.read_text()
            for path in sorted(tree.rglob("*")) if path.is_symlink() or path.is_file()}


def test_a_web_stack_requirements_change_installs_inside_the_window_and_restores_on_rollback(repos, web_venv):
    before = files_in(web_venv)
    head = repos.change({"web-stack/backends/requirements.txt": "fastapi==1\n", "web-stack/backends/w.py": "W = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = WebInstallingHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "deployed"
    # Copied before anything stopped, installed while the backends were stopped and the tree at head.
    assert [c for c in host.calls if c[0] in ("systemctl", "install_web_stack")] == [
        ("systemctl", "stop", "aura-web-backends", repos.old), ("install_web_stack", head, True),
        ("systemctl", "start", "aura-web-backends", head)]
    assert files_in(web_venv) == {**before, "lib/installed.py": f"{head}\n"}
    # The reconcile wrote the tracked files around the untracked venv; deployed, the copy is gone.
    assert (repos.mirror["web-stack/"] / "backends" / "requirements.txt").read_text() == "fastapi==1\n"
    assert sorted(os.listdir(web_venv.parent)) == [".venv", "requirements.txt", "w.py"]

    repos.old, installed = head, files_in(web_venv)
    head = repos.change({"web-stack/backends/requirements.txt": "fastapi==2\n"}, on=head)
    for path in (deploy.spec_file("t1"), deploy.state_file("t1")):
        path.unlink()
    deploy.queue(reviewed(repos, head=head))
    host = WebInstallingHost(repos.live, checks=[{"failure": "the web backends did not answer /health within 60 s",
                                                  "canary": None}])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and git(repos.live, "rev-parse", "main") == result["revert"]
    # The revert renamed the copy back, links and all, and deleted the venv the failed change installed into.
    assert files_in(web_venv) == installed and (web_venv / "bin" / "python").is_symlink()
    assert sorted(os.listdir(web_venv.parent)) == [".venv", "requirements.txt", "w.py"]
    assert [c[:2] for c in host.calls if c[0] in ("systemctl", "install_web_stack")] == [
        ("systemctl", "stop"), ("install_web_stack", head), ("systemctl", "start"), ("systemctl", "stop"),
        ("systemctl", "start")]


def test_a_web_stack_change_that_keeps_its_requirements_installs_nothing(repos, web_venv):
    head = repos.change({"web-stack/backends/w.py": "W = 2\n"})
    host = FakeHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    assert ("install_web_stack",) not in host.calls and sorted(os.listdir(web_venv.parent)) == [".venv", "w.py"]


def test_a_restarted_web_backend_without_health_fails_the_deploy(repos, readiness, monkeypatch):
    from app.coding import deploy_checks

    waits = []
    monkeypatch.setattr(deploy_checks, "_wait_ok", lambda url, seconds: waits.append((url, seconds)) or (
        url != deploy_checks.WEB_HEALTH))
    head = merged_on_github(repos, {"web-stack/backends/w.py": "W = 2\n"})
    host = ReadinessHost(repos.live, before={"telemetry": "pass"})
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "rolled_back"
    assert result["error"] == "the web backends did not answer /health within 60 s"
    assert ("http://127.0.0.1:8791/health", 60) in waits
    assert git(repos.live, "rev-parse", "main^{tree}") == git(repos.live, "rev-parse", f"{repos.old}^{{tree}}")


@pytest.mark.parametrize("fails", ["the venv switch back", "the web venv restore"])
def test_a_revert_whose_venv_switch_back_fails_is_resumed(repos, web_venv, monkeypatch, fails):
    if fails == "the venv switch back":
        head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    else:
        head = repos.change({"web-stack/backends/requirements.txt": "fastapi==1\n"})
    deploy.queue(reviewed(repos, head=head))
    real_restore, armed = deploy._restore_web_venv, [True]

    class FailingBackHost(FakeHost):
        """The revert window's switch of the venv link back fails, once."""

        def switch_venv(self, link, target, kind_root, adopt=None):
            if armed and fails == "the venv switch back" and str(target) == state()["venv"]["previous"]:
                armed.clear()
                raise OSError(28, "No space left on device")
            super().switch_venv(link, target, kind_root, adopt)

    def restore(task, log):
        if armed and fails == "the web venv restore":
            armed.clear()
            raise OSError(16, "Device or resource busy")
        real_restore(task, log)

    monkeypatch.setattr(deploy, "_restore_web_venv", restore)
    host = FailingBackHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    with pytest.raises(OSError):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    run = state()
    # The tree is back, and the revert published; the venv or the web venv is not, so the run keeps reverting.
    assert run["phase"] == "reverting" and git(repos.live, "rev-parse", "main") == run["revert"]
    assert run["published"]["status"] == "merged" and git(repos.origin, "rev-parse", "main") == run["revert"]
    if fails == "the venv switch back":
        assert os.readlink(repos.link) == run["venv"]["target"]
    else:
        assert web_venv.with_name(".venv.before-t1").is_dir()
    assert not [c for c in host.calls if c[0] == "checks"][1:]

    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and result["revert_pr"] == run["published"]
    assert not [c for c in host.calls if c[0] == "land"]
    if fails == "the venv switch back":
        assert os.readlink(repos.link) == run["venv"]["previous"]
    else:
        assert sorted(os.listdir(web_venv.parent)) == [".venv", "w.py"]


def test_a_web_stack_run_that_waited_is_relaunched_and_deploys(repos, web_venv):
    head = repos.change({"web-stack/backends/requirements.txt": "fastapi==1\n"})
    deploy.queue(reviewed(repos, head=head))
    copy = web_venv.with_name(".venv.before-t1")

    class CopyReadingHost(WebInstallingHost):
        """Records, at the install, what the copy taken before the change holds."""

        def install_web_stack(self):
            self.copied = files_in(copy)
            super().install_web_stack()

    # The final count finds a task: the copy is taken, and the run waits before applying.
    assert deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live, busy=[1]), log=lambda m: None) is None
    assert state()["phase"] == "landed" and copy.is_dir() and "lib/later.py" not in files_in(copy)
    # Meanwhile something is installed by hand: the relaunch drops the earlier copy and takes it again.
    write(web_venv, {"lib/later.py": "installed by hand meanwhile\n"})
    before = files_in(web_venv)
    host = CopyReadingHost(repos.live)
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == "deployed"
    assert host.copied == before and [c[0] for c in host.calls].count("install_web_stack") == 1
    assert not copy.exists() and files_in(web_venv) == {**before, "lib/installed.py": f"{head}\n"}


@pytest.mark.parametrize("ending", ["blocked", "failed", "postponed", "an ended dead run", "an abort"])
def test_the_web_venv_copy_is_removed_when_a_run_ends_before_the_change(repos, web_venv, monkeypatch, systemd_run,
                                                                       ending):
    unit, seen = deploy_unit(monkeypatch)
    head = repos.change({"web-stack/backends/requirements.txt": "fastapi==1\n"})
    deploy.queue(reviewed(repos, head=head))
    copy, path, before = web_venv.with_name(".venv.before-t1"), deploy.spec_file("t1"), files_in(web_venv)
    taken = []

    class CopyWatchingHost(BlippingHost):
        """Notes whether the copy was there when the readiness baseline was taken; a hand edit lands meanwhile."""

        def readiness_report(self):
            taken.append(copy.is_dir())
            if ending == "blocked":
                (repos.mirror[".cursor/rules/"] / "r.mdc").write_text("edited by hand while readiness ran\n")
            return super().readiness_report()

    if ending in ("blocked", "failed"):
        # The launch takes the copy, then ends: a hand edit blocks it, or its last attempt fails.
        monkeypatch.setattr(deploy, "Host", lambda: CopyWatchingHost(
            repos.live, baselines=[RuntimeError("could not connect to server")] if ending == "failed" else []))
        if ending == "failed":
            deploy.write_json(deploy.state_file("t1"), {**state(), "attempt": 2})
        unit.main(str(path))
        assert taken == [True]
    else:
        # A copy an earlier launch took before it waited.
        shutil.copytree(web_venv, copy, symlinks=True)
        if ending == "postponed":
            unit.main(str(path), postpone=True)
        elif ending == "an ended dead run":
            launched("t1", 3, started=0)
            assert [task for task, _, _ in deploy.end_dead_runs(FakeHost(repos.live))] == ["t1"]
        else:
            assert deploy.abort_run("t1").startswith("Aborted the deploy of t1")
    status = json.loads(path.with_name("result.json").read_text())["status"]
    assert status == {"blocked": "blocked", "postponed": "postponed"}.get(ending, "failed")
    assert not copy.exists() and files_in(web_venv) == before and not deploy.state_file("t1").exists()


@pytest.mark.parametrize("live_venv", ["a real directory", "a link"])
def test_the_deploy_log_names_the_venv_plan(repos, live_venv):
    if live_venv == "a link":
        previous = repos.kinds / "0123456789abcdef"
        (previous / "bin").mkdir(parents=True)
        shutil.rmtree(repos.link)
        repos.link.symlink_to(previous)
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    lines = []
    assert deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live), log=lines.append)["status"] == (
        "deployed")
    plan = state()["venv"]
    line = f"venv plan: target {plan['target']}, previous {plan['previous']}"
    if live_venv == "a real directory":
        line += f", adopt {plan['adopt']}"
    # Logged once applying is written, before anything stops.
    assert line in lines and lines.index(line) < lines.index("stopped rmp-api")


def test_a_resumed_rollback_restores_the_installed_web_venv(repos, web_venv):
    before = files_in(web_venv)
    head = repos.change({"web-stack/backends/requirements.txt": "fastapi==1\n"})
    deploy.queue(reviewed(repos, head=head))
    copy = web_venv.with_name(".venv.before-t1")
    # Killed at the start, after the change's install: the venv holds it, and the copy is the only way back.
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), WebInstallingHost(repos.live, kill_at=("start", 1)),
                           log=lambda m: None)
    assert state()["phase"] == "merged" and files_in(web_venv) == {**before, "lib/installed.py": f"{head}\n"}
    assert files_in(copy) == before

    host = WebInstallingHost(repos.live, checks=[{"failure": "the web backends did not answer /health within 60 s",
                                                  "canary": None}])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and git(repos.live, "rev-parse", "main") == result["revert"]
    # The resumed rollback renamed the copy back: the venv is as it was before the change, and no copy is left.
    assert files_in(web_venv) == before and (web_venv / "bin" / "python").is_symlink()
    assert sorted(os.listdir(web_venv.parent)) == [".venv", "w.py"]


def test_a_result_after_applying_keeps_the_web_venv_copy(repos, web_venv, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    before = files_in(web_venv)
    head = repos.change({"web-stack/backends/requirements.txt": "fastapi==1\n"})
    deploy.queue(reviewed(repos, head=head))
    copy = web_venv.with_name(".venv.before-t1")
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(reviewed(repos, head=head), WebInstallingHost(repos.live, kill_at=("start", 1)),
                           log=lambda m: None)
    # The live main moves under the killed run: its resume ends failed, from merged, with the change installed.
    write(repos.live, {"docs/d.md": "someone else's commit\n"})
    commit(repos.live, "a commit no deploy made")
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live))
    assert unit.main(str(deploy.spec_file("t1"))) == 1
    result = json.loads(deploy.spec_file("t1").with_name("result.json").read_text())
    assert result["status"] == "failed" and "which this deploy did not make" in result["summary"]
    # The copy is the only way back to the venv from before the change: it is kept, and the summary names it.
    assert files_in(copy) == before and not deploy.state_file("t1").exists()
    assert (f"The web backends' venv from before this deploy is kept at {copy} until the next deploy of task t1 is "
            f"queued, to be renamed back to {web_venv} by hand before then if it is needed.") in result["summary"]


@pytest.mark.parametrize("then", ["deployed", "rolled_back"])
def test_a_relative_live_link_is_recorded_canonically_and_kept_by_prune(repos, then):
    previous, older = repos.kinds / "0123456789abcdef", repos.kinds / "00000000000000aa"
    for venv in (previous, older):
        (venv / "bin").mkdir(parents=True)
    # Production's link made by hand: relative, with a "." and a trailing slash.
    shutil.rmtree(repos.link)
    os.symlink("../venvs/rmp/./0123456789abcdef/", repos.link)
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    # The API's drain finds a task: the link, read canonically, is still at the recorded previous, so the run goes
    # back before applying.
    assert deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live, busy=[0, 1]), log=lambda m: None) is None
    plan = state()["venv"]
    assert plan == {"target": str(built_venv()), "previous": str(previous), "adopt": None}
    assert state()["phase"] == "landed"

    host = FakeHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}]
                    if then == "rolled_back" else [])
    assert deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)["status"] == then
    if then == "deployed":
        # The prune keeps the venv the relative link served and deletes only the older one.
        assert ("prune", tuple(sorted((plan["target"], plan["previous"])))) in host.calls
        assert sorted(os.listdir(repos.kinds)) == sorted((previous.name, built_venv().name))
    else:
        assert os.readlink(repos.link) == str(previous) and older.is_dir()


def installed(source):
    """The installed copy of the readiness-hashed host file ``source``, on tmp_path (``repos``)."""
    path = dict(deploy.HOST_INSTALLED)[source]
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_a_github_wrapper_change_blocks_until_installed(repos):
    write(repos.live, {"ops/aura_github.sh": "#!/bin/sh\necho v1\n"})
    repos.old = commit(repos.live, "the wrapper as installed")
    wrapper = installed("ops/aura_github.sh")
    wrapper.write_text("#!/bin/sh\necho v1\n")
    head = repos.change({"ops/aura_github.sh": "#!/bin/sh\necho v2\n", "app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    # Installed with the old bytes: blocked before the land, with what to install.
    assert result["status"] == "blocked" and result["needs_install"] == [f"ops/aura_github.sh as {wrapper}"]
    assert result["summary"] == (f"ops/aura_github.sh as {wrapper} must be installed on the host before this deploy "
                                 "(rule 18), so nothing was deployed; main is unchanged.")
    assert ("installed", str(wrapper)) in host.calls
    assert not [c for c in host.calls if c[0] in ("land", "systemctl", "build_venv")]
    assert git(repos.live, "rev-parse", "main") == repos.old and git(repos.origin, "rev-parse", "main") != head

    # Installed with the head's bytes: deployed.
    wrapper.write_text("#!/bin/sh\necho v2\n")
    host = FakeHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert ("land", "aura/t1-x", "squash") in host.calls

    # A change that deletes the repo copy has nothing to install.
    gone = repos.change({}, deletes=["ops/aura_github.sh"], on=head)
    host = FakeHost(repos.live)
    assert deploy.install_gaps(repos.live, head, gone, deploy.changes(repos.live, head, gone), host) == []
    assert not [c for c in host.calls if c[0] == "installed"]


# app/config.py's DEFAULT_CODING with a Claude Code pin.
CONFIG = 'DEFAULT_CODING = {{\n    "enabled": True,\n    "claude_version": "{}",\n    "claude_sha256": "{}",\n}}\n'


def test_a_claude_pin_change_blocks_until_the_binary_matches(repos):
    old_pin, new_pin = ("2.1.288", "a" * 64), ("2.1.300", "b" * 64)
    write(repos.live, {"app/config.py": CONFIG.format(*old_pin)})
    repos.old = commit(repos.live, "the pin as installed")
    head = merged_on_github(repos, {"app/config.py": CONFIG.format(*new_pin)})
    gap = f"Claude Code 2.1.300 (sha256 {'b' * 64}) as {units.CLAUDE_BIN}"
    # The old binary, then the new version with another binary: blocked, with nothing deployed.
    for claude in (old_pin, ("2.1.300", "c" * 64)):
        host = FakeHost(repos.live, claude=claude)
        result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
        assert result["status"] == "blocked" and result["needs_install"] == [gap]
        assert git(repos.live, "rev-parse", "main") == repos.old and not [c for c in host.calls if c[0] == "systemctl"]
    # settings.json's own coding pins Claude Code itself: the effective pin did not move, so nothing is compared.
    host = FakeHost(repos.live, claude=old_pin, settings={"claude_version": "2.1.288", "claude_sha256": "a" * 64})
    changed = deploy.changes(repos.live, repos.old, head)
    assert deploy.install_gaps(repos.live, repos.old, head, changed, host) == []
    assert ("installed_claude",) not in host.calls
    # The binary matches the head's pin: deployed.
    host = FakeHost(repos.live, claude=new_pin)
    assert deploy.self_deploy(main_spec(head), host, log=lambda m: None)["status"] == "deployed"
    assert git(repos.live, "rev-parse", "main") == head


def test_the_watcher_retries_a_head_once_its_files_are_installed(repos, watching):
    head = merged_on_github(repos, {"ops/aura_coder/managed-settings.json": "{\"v\": 2}\n"})
    policy = installed("ops/aura_coder/managed-settings.json")
    result = deploy.spec_file(deploy.MAIN).with_name("result.json")
    result.parent.mkdir(parents=True)
    result.write_text(json.dumps({"head": head, "status": "blocked",
                                  "needs_install": [f"ops/aura_coder/managed-settings.json as {policy}"]}))
    # Not installed yet: the head waits, as any blocked head does.
    assert deploy.watch_main(FakeHost(repos.live)) is None and watching.started == []
    policy.write_text("{\"v\": 1}\n")
    assert deploy.watch_main(FakeHost(repos.live)) is None and watching.started == []
    # Installed: queued again, without a new commit.
    policy.write_text("{\"v\": 2}\n")
    assert deploy.watch_main(FakeHost(repos.live)) == "aura-deploy-main"
    assert watching.started == [main_spec(head)]
    # A head blocked for another reason is still not retried.
    deploy.state_file(deploy.MAIN).unlink()
    result.write_text(json.dumps({"head": head, "status": "blocked"}))
    watching.started.clear()
    assert deploy.watch_main(FakeHost(repos.live)) is None and watching.started == []


def test_a_merge_commit_that_carries_an_uninstalled_host_file_is_blocked_before_ci_is_awaited(repos):
    # GitHub's main holds a commit beyond the live main that changes the host's policy; the reviewed change itself
    # does not touch it, but its squash merge carries that commit.
    head = repos.change({"app/a.py": "A = 2\n"})
    github = repos.tmp / "github"
    git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(github))
    write(github, {"ops/claude_host/managed-settings.json": "{\"v\": 2}\n"})
    commit(github, "Another pull request")
    git(github, "push", "-q", "origin", "HEAD:refs/heads/main")
    write(github, {"app/a.py": "A = 2\n"})
    merge = commit(github, "The approved change (#7)")
    git(github, "push", "-q", str(repos.live), f"{merge}:refs/aura/squash")
    deploy.queue(reviewed(repos, head=head))

    class SquashingHost(FakeHost):
        def land(self, commit, branch, title, body, method):
            self.calls.append(("land", branch, method))
            git(self.live, "push", "-q", "origin", f"{merge}:refs/heads/main")
            return {"status": "merged", "pr": {"number": 7, "url": "https://github.com/x/y/pull/7"}, "merge": merge}

    host = SquashingHost(repos.live)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    policy = dict(deploy.HOST_INSTALLED)["ops/claude_host/managed-settings.json"]
    assert result["status"] == "blocked" and result["needs_install"] == [
        f"ops/claude_host/managed-settings.json as {policy}"]
    assert result["summary"].endswith("GitHub's main has the change; it goes live with GitHub's main once that is "
                                      "installed.") and result["pr"]["number"] == 7
    assert not [c for c in host.calls if c[0] in ("wait_check", "systemctl")]
    assert git(repos.live, "rev-parse", "main") == repos.old


NONDETERMINISM = ("Nondeterminism error: Activity type of scheduled event 'run_openclaw_turn' does not match activity "
                  "type of activity command 'run_turn'")


@pytest.mark.parametrize("source", ["github", "reviewed"])
def test_a_change_that_breaks_a_running_workflow_is_blocked(repos, source):
    if source == "github":
        head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
        task, the_spec = deploy.MAIN, main_spec(head)
    else:
        head = repos.change({"app/a.py": "A = 2\n"})
        task, the_spec = "t1", reviewed(repos, head=head)
        deploy.queue(the_spec)
    host = FakeHost(repos.live, replays=[{"replayed": ["workflow-a"], "failed": {"workflow-b": NONDETERMINISM},
                                          "unregistered": {}},
                                         {"replayed": ["workflow-a", "workflow-b"], "failed": {}}])
    lines = []
    result = deploy.self_deploy(the_spec, host, log=lines.append)
    summary = (f"The new code cannot replay running workflow(s) workflow-b ({NONDETERMINISM}), so nothing was "
               "deployed; main is unchanged. A workflow change needs workflow.patched.")
    if source == "github":
        assert result == {"status": "blocked", "summary": summary}
    else:
        # The reviewed change landed before the replay: GitHub's main has it.
        assert result == {"status": "blocked", "pr": state()["pr"], "summary": f"{summary} GitHub's main has the "
                          "change; it goes live with GitHub's main."}
    # Under the lock, after the baseline: the head's tree on the live venv (the lock did not change), then the live
    # tree; the head's tree is gone after.
    assert [c for c in host.calls if c[0] == "replay"] == [("replay", "head", str(repos.link), "A = 2\n"),
                                                           ("replay", "live", str(repos.link), "A = 1\n")]
    counts = [f"live-history replay on the head's code: replayed 1 (workflow-a), failed 1 (workflow-b: "
              f"{NONDETERMINISM}), not registered 0", "live-history replay on the live code: replayed 2 (workflow-a; "
              "workflow-b), failed 0"]
    assert lines.index(f"holding {deploy.CODE_RELOAD_LOCK}") < lines.index(counts[0]) == lines.index(counts[1]) - 1
    assert not (deploy.RUNS_DIR / task / "tree").exists()
    assert git(repos.live, "rev-parse", "main") == repos.old and not [c for c in host.calls if c[0] == "systemctl"]


def test_a_workflow_broken_before_the_deploy_does_not_block_it(repos):
    # A lock change: the head's code replays on the venv built for it.
    head = repos.change({"app/a.py": "A = 2\n", **LOCKED})
    deploy.queue(reviewed(repos, head=head))
    host = FakeHost(repos.live, replays=[{"replayed": ["workflow-a"], "failed": {"workflow-b": NONDETERMINISM},
                                          "unregistered": {}},
                                         {"replayed": ["workflow-a"], "failed": {"workflow-b": NONDETERMINISM}}])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert "replay" not in result["summary"]
    assert [c[:3] for c in host.calls if c[0] in ("build_venv", "replay")] == [
        ("build_venv", str(built_venv()), ["requirements-dev.txt", "requirements.txt"]),
        ("replay", "head", str(built_venv())), ("replay", "live", str(repos.link))]


@pytest.mark.parametrize("new, old, reason", [
    ({"error": "listing or fetching the running workflows failed: Failed client connect"},
     {"replayed": [], "failed": {}}, "listing or fetching the running workflows failed: Failed client connect"),
    ({"replayed": [], "failed": {}, "unregistered": {}}, {"error": "it did not finish within 300 s"},
     "it did not finish within 300 s"),
    ({"replayed": [], "failed": {"workflow-b": NONDETERMINISM}, "unregistered": {}},
     {"error": "/root/.openclaw/rmp has no ops/replay_live.py"}, "/root/.openclaw/rmp has no ops/replay_live.py")])
def test_a_replay_that_cannot_run_is_reported_not_blocking(repos, new, old, reason):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    lines = []
    result = deploy.self_deploy(main_spec(head), FakeHost(repos.live, replays=[new, old]), log=lines.append)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert result["summary"].endswith(f"The live-history replay could not run ({reason}).")
    assert f"the live-history replay could not run: {reason}" in lines


def test_a_running_workflow_whose_type_the_head_no_longer_registers_is_blocked(repos):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    # The head removed the class of workflow-c, which runs: the head's listing names it as a type it does not register.
    host = FakeHost(repos.live, replays=[{"replayed": ["workflow-a"], "failed": {},
                                          "unregistered": {"workflow-c": "OldWorkflow", "cron-x": "SomeoneElses"}},
                                         {"replayed": ["workflow-a", "workflow-c"], "failed": {}}])
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result == {"status": "blocked", "summary": "The new code cannot replay running workflow(s) workflow-c (type "
                      "not registered at head), so nothing was deployed; main is unchanged. A workflow change needs "
                      "workflow.patched."}
    assert git(repos.live, "rev-parse", "main") == repos.old and not [c for c in host.calls if c[0] == "systemctl"]

    # A workflow that started after the head's listing is in neither of its lists: it blocks nothing.
    host = FakeHost(repos.live, replays=[{"replayed": ["workflow-a"], "failed": {}, "unregistered": {}},
                                         {"replayed": ["workflow-a", "workflow-new"], "failed": {}}])
    assert deploy.self_deploy(main_spec(head), host, log=lambda m: None)["status"] == "deployed"


def merged_with_a_link(repos, target):
    """GitHub's main gains a change and ``docs/link``, a symbolic link to ``target``; its commit."""
    clone = repos.tmp / "linked"
    git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(clone))
    write(clone, {"app/a.py": "A = 2\n"})
    (clone / "docs" / "link").symlink_to(target)
    head = commit(clone, "a change with a link")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    return head


@pytest.mark.parametrize("target", ["/nonexistent-absolute-target", "../../outside-the-tree"])
def test_a_head_whose_tree_cannot_be_built_is_reported_not_blocking(repos, target):
    head = merged_with_a_link(repos, target)
    host = FakeHost(repos.live)
    lines = []
    result = deploy.self_deploy(main_spec(head), host, log=lines.append)
    # The data filter refuses the link: the head's replay could not run, the live one still ran, the deploy went on.
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    reason = re.search(r"The live-history replay could not run \((.*)\)\.$", result["summary"]).group(1)
    assert reason.startswith("the head's tree could not be built (") and "link" in reason
    assert [c[:2] for c in host.calls if c[0] == "replay"] == [("replay", "live")]
    assert f"the live-history replay could not run: {reason}" in lines
    assert not (deploy.RUNS_DIR / deploy.MAIN / "tree").exists()


@pytest.mark.parametrize("answers", ["the head's {}", "the live {}", "a tool printing {}"])
def test_a_replay_answer_without_its_keys_is_reported_not_blocking(repos, tmp_path, answers):
    # Both trees carry the tool, so the host's own replay runs it on its interpreter.
    write(repos.live, {"ops/replay_live.py": "# the tool\n"})
    repos.old = commit(repos.live, "the tool")
    git(repos.live, "push", "-q", "origin", "main")
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    venv = tmp_path / "printing-venv"
    write(venv, {"bin/python": "#!/bin/sh\necho '{}'\n"})
    (venv / "bin" / "python").chmod(0o755)

    class PrintingHost(FakeHost):
        """Runs each tree's tool for real, on an interpreter that prints ``{}``."""

        def replay(self, tree, *, venv=None):
            return deploy.Host.replay(self, tree, venv=tmp_path / "printing-venv")

    nothing = {"replayed": [], "failed": {}, "unregistered": {}}
    host = (PrintingHost(repos.live) if answers == "a tool printing {}" else
            FakeHost(repos.live, replays=[{}, nothing] if answers == "the head's {}" else [nothing, {}]))
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    lacks = "replayed, failed" if answers == "the live {}" else "replayed, failed, unregistered"
    assert result["summary"].endswith(f"The live-history replay could not run (the replay's answer lacks one of "
                                      f"{lacks} ({{}})).")


@pytest.mark.parametrize("answers", ["the head's ids", "the live errors", "a tool printing non-UTF-8",
                                     "the live unregistered", "lone surrogates"])
def test_a_replay_answer_of_the_wrong_types_is_reported_not_blocking(repos, tmp_path, answers):
    # Both trees carry the tool, so the host's own replay runs it on its interpreter.
    write(repos.live, {"ops/replay_live.py": "# the tool\n"})
    repos.old = commit(repos.live, "the tool")
    git(repos.live, "push", "-q", "origin", "main")
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    venv = tmp_path / "printing-venv"
    write(venv, {"bin/python": "#!/bin/sh\nprintf '\\377\\n'\n"})
    (venv / "bin" / "python").chmod(0o755)

    class PrintingHost(FakeHost):
        """Runs each tree's tool for real, on an interpreter that prints a byte that is not UTF-8."""

        def replay(self, tree, *, venv=None):
            return deploy.Host.replay(self, tree, venv=tmp_path / "printing-venv")

    nothing = {"replayed": [], "failed": {}, "unregistered": {}}
    if answers == "a tool printing non-UTF-8":
        host = PrintingHost(repos.live)
        reason = "its output is not UTF-8 ('utf-8' codec can't decode byte 0xff in position 0: invalid start byte)"
    elif answers == "the head's ids":
        answer = {"replayed": [7], "failed": {}, "unregistered": {}}
        host = FakeHost(repos.live, replays=[answer, nothing])
        reason = f"the replay's answer holds an id, error or type that is not a string ({answer})"
    elif answers == "the live errors":
        answer = {"replayed": ["workflow-a"], "failed": {"workflow-b": None}}
        host = FakeHost(repos.live, replays=[nothing, answer])
        reason = f"the replay's answer holds an id, error or type that is not a string ({answer})"
    elif answers == "the live unregistered":
        answer = {"replayed": ["workflow-a"], "failed": {}, "unregistered": []}
        host = FakeHost(repos.live, replays=[nothing, answer])
        reason = f"the replay's answer lacks one of replayed, failed, unregistered ({answer})"
    else:
        # JSON carries a lone surrogate, which does not encode as UTF-8: in the head's error and in a live id.
        error = {"error": "listing the running workflows failed: \ud800"}
        host = FakeHost(repos.live, replays=[error, {"replayed": ["\ud800"], "failed": {}}])
        reason = f"the replay's error is not a string ({error})"
    lines = []

    def log(message):
        # As the unit's log, which writes UTF-8 to its file: a lone surrogate cannot be written.
        message.encode()
        lines.append(message)

    result = deploy.self_deploy(main_spec(head), host, log=log)
    # Like an answer without its keys: noted, not blocking, and the deploy goes on.
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert result["summary"].endswith(f"The live-history replay could not run ({reason}).")
    assert f"the live-history replay could not run: {reason}" in lines


def test_the_hosts_replay_runs_the_tool_on_the_trees_python_and_reads_its_line(tmp_path, monkeypatch):
    tree, venv = tmp_path / "tree", tmp_path / "venv"
    write(tree, {"ops/replay_live.py": "# the tool\n"})
    python = venv / "bin" / "python"
    # A fake interpreter: it records how it was run, prints what OUT holds after a line of noise and exits CODE.
    write(venv, {"bin/python": '#!/bin/sh\necho "$PYTHONPATH $PWD $1" > "$CALLS"\necho noise\ncat "$OUT"\n'
                               'echo "Traceback: it broke" >&2\n[ -n "$SLOW" ] && exec sleep 5\nexit "$CODE"\n'})
    python.chmod(0o755)
    calls, out = tmp_path / "calls", tmp_path / "out"
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("OUT", str(out))
    host = deploy.Host(tmp_path, repo="Hyper-AI-Lab/openclaw-jev")

    def replay(code, printed):
        monkeypatch.setenv("CODE", str(code))
        out.write_text(printed)
        return host.replay(tree, venv=venv)

    found = {"replayed": ["workflow-a"], "failed": {"workflow-b": NONDETERMINISM}}
    assert replay(0, json.dumps(found) + "\n") == found
    assert calls.read_text() == f"{tree} {tree} {tree / 'ops' / 'replay_live.py'}\n"
    assert replay(2, json.dumps({"error": "listing failed"}) + "\n") == {"error": "listing failed"}
    assert replay(1, "") == {"error": "exit 1: Traceback: it broke"}
    assert host.replay(tmp_path / "old-tree", venv=venv) == {"error": f"{tmp_path / 'old-tree'} has no "
                                                                      "ops/replay_live.py"}
    monkeypatch.setattr(deploy, "REPLAY_TIMEOUT_SEC", 0.5)
    monkeypatch.setenv("SLOW", "1")
    assert replay(0, "") == {"error": "it did not finish within 0.5 s"}


def test_a_model_policy_change_applies_the_policy_inside_the_window(repos):
    head = repos.change({"app/llm/model_policy.py": "PRIMARY_MODEL = 'openai/gpt-6-luna'\n"})
    deploy.queue(reviewed(repos, head=head))
    host = MainWatchingHost(repos.live)
    lines = []
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lines.append)
    # On the new tree, while the units are stopped; the gateway reads openclaw.json live, so no unit is added.
    assert result["status"] == "deployed" and result["restarted"] == ["rmp-api", "rmp-worker"]
    assert [c for c in host.calls if c[0] in ("systemctl", "apply_policy")] == [
        ("systemctl", "stop", "rmp-api", repos.old), ("systemctl", "stop", "rmp-worker", repos.old),
        ("apply_policy", head), ("systemctl", "start", "rmp-api", "rmp-worker", head)]
    assert "applied OpenClaw's model policy (changed [\"agents.defaults.model.primary\"])" in lines

    # A rollback runs it again on the reverted tree; a change that leaves the policy alone runs it not at all.
    repos.old = head
    head = repos.change({"app/llm/model_policy.py": "PRIMARY_MODEL = 'openai/gpt-6'\n"}, on=head)
    for path in (deploy.spec_file("t1"), deploy.state_file("t1")):
        path.unlink(missing_ok=True)
    deploy.queue(reviewed(repos, head=head))
    host = MainWatchingHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back"
    assert [c for c in host.calls if c[0] == "apply_policy"] == [("apply_policy", head),
                                                                 ("apply_policy", result["revert"])]
    repos.old = result["revert"]
    head = repos.change({"app/a.py": "A = 3\n"}, on=result["revert"])
    for path in (deploy.spec_file("t1"), deploy.state_file("t1")):
        path.unlink()
    host = FakeHost(repos.live)
    assert deploy.self_deploy(spec(repos, head), host, log=lambda m: None)["status"] == "deployed"
    assert not [c for c in host.calls if c[0] in ("apply_policy", "patch_openclaw")]


@pytest.fixture
def dist(repos):
    """OpenClaw's dist on tmp_path, as installed."""
    write(deploy.OPENCLAW_DIST, {"index.js": "unpatched\n", "chunks/a.mjs": "export const a = 1;\n",
                                 "chunks/b.mjs": "export const b = 2;\n"})
    (deploy.OPENCLAW_DIST / "chunks" / "latest.mjs").symlink_to("a.mjs")
    return deploy.OPENCLAW_DIST


def patching(dist):
    """What patch_openclaw.sh does to the dist, and more: edits in place, a file added, one deleted, a link moved."""
    write(dist, {"index.js": "patched RMP_HOOK_PERSISTENCE\n", "chunks/new.mjs": "added\n", "extra/x.js": "added\n"})
    (dist / "chunks" / "b.mjs").unlink()
    (dist / "chunks" / "latest.mjs").unlink()
    (dist / "chunks" / "latest.mjs").symlink_to("new.mjs")


def test_a_patch_change_copies_the_dist_patches_audits_and_restarts_the_gateway(repos, dist, monkeypatch):
    assert deploy.restarts_for(["patch_openclaw.sh"]) == deploy.restarts_for(["ops/openclaw_patch_audit.py"]) == [
        "openclaw-gateway"]
    unit, seen = deploy_unit(monkeypatch)
    before, copy = files_in(dist), deploy.RUNS_DIR / "t1" / "openclaw-dist.before"

    class CopyWatchingHost(MainWatchingHost):
        """Records, at each stop, what the copy of the dist holds."""

        def systemctl(self, *args):
            if args[0] == "stop":
                self.calls.append(("copy at stop", files_in(copy) if copy.is_dir() else None))
            super().systemctl(*args)

    host = CopyWatchingHost(repos.live, patch=patching)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    head = repos.change({"patch_openclaw.sh": "#!/bin/bash\necho patched\n"})
    deploy.queue(reviewed(repos, head=head))
    assert unit.main(str(deploy.spec_file("t1"))) == 0
    result = json.loads(deploy.spec_file("t1").with_name("result.json").read_text())
    assert result["status"] == "deployed" and result["restarted"] == ["openclaw-gateway"]
    # Copied before the gateway stopped; patched and audited while it was stopped and the tree at the head.
    assert [c for c in host.calls if c[0] in ("copy at stop", "systemctl", "patch_openclaw")] == [
        ("copy at stop", before), ("systemctl", "stop", "openclaw-gateway", repos.old), ("patch_openclaw", head),
        ("systemctl", "start", "openclaw-gateway", head)]
    assert files_in(dist)["index.js"] == "patched RMP_HOOK_PERSISTENCE\n"
    # The copy goes with the result.
    assert not copy.exists() and not deploy.state_file("t1").exists()


def test_a_failing_audit_rolls_back_and_restores_the_dist(repos, dist):
    before = files_in(dist)
    head = repos.change({"ops/openclaw_patch_audit.py": "REQUIRED = ('hook-persistence',)\n"})
    deploy.queue(reviewed(repos, head=head))
    failure = RuntimeError("patching OpenClaw failed: ERROR: required patch missing after apply: hook-persistence")
    host = MainWatchingHost(repos.live, patch=patching, patch_failure=failure)
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lambda m: None)
    assert result["status"] == "rolled_back" and result["error"] == f"applying the change failed ({failure})"
    # The window started the gateway after the failure; the revert window restored the dist from its copy while the
    # gateway was stopped again, and published the revert.
    revert = result["revert"]
    assert [c for c in host.calls if c[0] in ("systemctl", "patch_openclaw", "land")] == [
        ("land", "aura/t1-x", "squash"), ("systemctl", "stop", "openclaw-gateway", repos.old), ("patch_openclaw", head),
        ("systemctl", "start", "openclaw-gateway", head), ("systemctl", "stop", "openclaw-gateway", head),
        ("systemctl", "start", "openclaw-gateway", revert), ("land", f"aura/revert-{head[:12]}", "merge")]
    assert files_in(dist) == before and (dist / "chunks" / "latest.mjs").is_symlink()
    assert git(repos.live, "rev-parse", "main") == revert


def test_restore_tree_puts_back_changed_and_removes_added_files(tmp_path):
    copy, target = tmp_path / "copy", tmp_path / "target"
    write(copy, {"a.js": "a\n", "sub/b.js": "b\n", "sub/deep/c.js": "c\n", "run.sh": "#!/bin/sh\n"})
    (copy / "run.sh").chmod(0o755)
    (copy / "sub" / "link.js").symlink_to("b.js")
    shutil.copytree(copy, target, symlinks=True)
    write(target, {"a.js": "patched\n", "sub/new.js": "added\n", "added/x.js": "added\n", "run.sh": "#!/bin/sh\nx\n"})
    (target / "sub" / "deep" / "c.js").unlink()
    (target / "sub" / "link.js").unlink()
    (target / "sub" / "link.js").symlink_to("new.js")
    (target / "sub" / "b.js").unlink()
    (target / "sub" / "b.js").mkdir()

    done = deploy.restore_tree(copy, target)
    assert files_in(target) == files_in(copy) and (target / "sub" / "link.js").is_symlink()
    assert sorted(os.listdir(target)) == ["a.js", "run.sh", "sub"]
    assert oct((target / "run.sh").stat().st_mode & 0o777) == oct(0o755)
    assert sorted(done) == ["a.js", "added", "run.sh", "sub/b.js", "sub/b.js", "sub/deep/c.js", "sub/link.js",
                            "sub/new.js"]
    # Again: nothing left to do.
    assert deploy.restore_tree(copy, target) == []


def test_the_hosts_policy_step_runs_the_live_trees_writer_on_the_live_venv(tmp_path, monkeypatch):
    live = tmp_path / "live"
    python = live / "venv" / "bin" / "python"
    # A fake interpreter: it records how it was run, prints the changed keys and an error, and exits CODE.
    write(live, {"venv/bin/python": '#!/bin/sh\nprintf "%s\\n" "$PYTHONPATH" "$PWD" "$1" "$2" "$OPENCLAW_DIST_DIR" '
                                    '> "$CALLS"\necho \'["agents.defaults.model.primary"]\'\n'
                                    'echo "Traceback: openclaw.json is not JSON" >&2\nexit "$CODE"\n'})
    python.chmod(0o755)
    calls = tmp_path / "calls"
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("CODE", "0")
    host = deploy.Host(live, repo="Hyper-AI-Lab/openclaw-jev")
    assert host.apply_openclaw_policy() == '["agents.defaults.model.primary"]'
    assert calls.read_text().splitlines() == [str(live), str(live), "-c", deploy.POLICY_COMMAND,
                                              str(deploy.OPENCLAW_DIST)]
    monkeypatch.setenv("CODE", "1")
    with pytest.raises(RuntimeError, match=r"(?s)^applying OpenClaw's model policy failed: .*Traceback: openclaw.json "
                                           "is not JSON$"):
        host.apply_openclaw_policy()


@pytest.mark.parametrize("ending", ["blocked", "an ended dead run", "an abort"])
def test_the_dist_copy_goes_with_the_runs_result(repos, dist, monkeypatch, systemd_run, ending):
    unit, seen = deploy_unit(monkeypatch)
    before, copy = files_in(dist), deploy.RUNS_DIR / "t1" / "openclaw-dist.before"
    head = repos.change({"patch_openclaw.sh": "#!/bin/bash\necho patched\n"})
    deploy.queue(reviewed(repos, head=head))
    if ending == "blocked":
        copied = []

        class CopyReplayingHost(FakeHost):
            """Notes whether the copy was taken by the time of the replay, which blocks the run."""

            def replay(self, tree, *, venv):
                copied.append(files_in(copy) if copy.is_dir() else None)
                return super().replay(tree, venv=venv)

        monkeypatch.setattr(deploy, "Host", lambda: CopyReplayingHost(repos.live, replays=[
            {"replayed": [], "failed": {"workflow-b": NONDETERMINISM}, "unregistered": {}},
            {"replayed": ["workflow-b"], "failed": {}}]))
        assert unit.main(str(deploy.spec_file("t1"))) == 1
        assert copied == [before, before]
    else:
        # A copy an earlier launch took before it waited.
        shutil.copytree(dist, copy, symlinks=True)
        if ending == "an ended dead run":
            launched("t1", 3, started=0)
            assert [task for task, _, _ in deploy.end_dead_runs(FakeHost(repos.live))] == ["t1"]
        else:
            assert deploy.abort_run("t1").startswith("Aborted the deploy of t1")
    status = json.loads(deploy.spec_file("t1").with_name("result.json").read_text())["status"]
    assert status == ("blocked" if ending == "blocked" else "failed")
    assert not copy.exists() and files_in(dist) == before and not deploy.state_file("t1").exists()


@pytest.mark.parametrize("fails", ["the dist restore", "the policy re-apply"])
def test_a_revert_whose_openclaw_undo_fails_keeps_reverting_with_the_dist_copy(repos, dist, monkeypatch, fails):
    unit, seen = deploy_unit(monkeypatch)
    before, copy, path = files_in(dist), deploy.RUNS_DIR / "t1" / "openclaw-dist.before", deploy.spec_file("t1")
    head = repos.change({"patch_openclaw.sh": "#!/bin/bash\necho patched\n", "app/llm/model_policy.py": "P = 2\n"})
    deploy.queue(reviewed(repos, head=head))
    real_restore, armed = deploy.restore_tree, [True]

    class UndoFailingHost(MainWatchingHost):
        """The revert window's policy step fails, once."""

        def apply_openclaw_policy(self):
            if armed and fails == "the policy re-apply" and ("apply_policy", head) in self.calls:
                armed.clear()
                raise RuntimeError("applying OpenClaw's model policy failed: openclaw.json is busy")
            return super().apply_openclaw_policy()

    def restore(copied, target):
        if armed and fails == "the dist restore":
            armed.clear()
            raise OSError(28, "No space left on device")
        return real_restore(copied, target)

    monkeypatch.setattr(deploy, "restore_tree", restore)
    host = UndoFailingHost(repos.live, patch=patching, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert unit.main(str(path)) == 1
    run = state()
    # The tree is back and the revert published, but OpenClaw's side is not undone: the run keeps reverting, an escape
    # is counted, nothing is recorded, and the copy of the dist stays.
    assert run["phase"] == "reverting" and run["openclaw_back"] is False and run["escapes"] == 1
    assert run["published"]["status"] == "merged" and git(repos.live, "rev-parse", "main") == run["revert"]
    assert files_in(copy) == before and not path.with_name("result.json").exists()

    # The next pass resumes the revert window: the dist is restored and the policy applied again, with no new publish.
    host = MainWatchingHost(repos.live)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert unit.main(str(path)) == 1
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "rolled_back" and result["revert_pr"] == run["published"]
    assert ("apply_policy", run["revert"]) in host.calls and not [c for c in host.calls if c[0] == "land"]
    assert files_in(dist) == before and not copy.exists() and not deploy.state_file("t1").exists()


@pytest.mark.parametrize("fails", ["the checks", "the patch"])
def test_a_patch_only_revert_whose_restore_fails_keeps_reverting_with_the_dist_copy(repos, dist, monkeypatch, fails):
    unit, seen = deploy_unit(monkeypatch)
    before, copy, path = files_in(dist), deploy.RUNS_DIR / "t1" / "openclaw-dist.before", deploy.spec_file("t1")
    # Only the patches change: no policy step marks OpenClaw's side, so the patch step's own mark is what counts.
    head = repos.change({"patch_openclaw.sh": "#!/bin/bash\necho patched\n"})
    deploy.queue(reviewed(repos, head=head))
    real_restore, armed = deploy.restore_tree, [True]

    def restore(copied, target):
        if armed:
            armed.clear()
            raise OSError(28, "No space left on device")
        return real_restore(copied, target)

    monkeypatch.setattr(deploy, "restore_tree", restore)
    # The patch edits the dist, then the checks fail, or the patch step itself fails after its edits.
    if fails == "the checks":
        host = MainWatchingHost(repos.live, patch=patching,
                                checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    else:
        host = MainWatchingHost(repos.live, patch=patching, patch_failure=RuntimeError(
            "patching OpenClaw failed: ERROR: required patch missing after apply: hook-persistence"))
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert unit.main(str(path)) == 1
    run = state()
    # The tree is back and the revert published, but the dist is still patched: the run keeps reverting, an escape is
    # counted, nothing is recorded, and the copy of the dist stays.
    assert run["phase"] == "reverting" and run["openclaw_back"] is False and run["escapes"] == 1
    assert run["published"]["status"] == "merged" and git(repos.live, "rev-parse", "main") == run["revert"]
    assert files_in(copy) == before != files_in(dist) and not path.with_name("result.json").exists()

    # The next pass resumes the revert window: the dist is restored, with no new publish.
    host = MainWatchingHost(repos.live)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert unit.main(str(path)) == 1
    result = json.loads(path.with_name("result.json").read_text())
    assert result["status"] == "rolled_back" and result["revert_pr"] == run["published"]
    assert not [c for c in host.calls if c[0] == "land"]
    assert files_in(dist) == before and not copy.exists() and not deploy.state_file("t1").exists()


def test_a_policy_that_never_applied_forward_does_not_keep_the_revert_waiting(repos):
    head = repos.change({"app/llm/model_policy.py": "P = 2\n", "app/a.py": "A = 2\n"})
    deploy.queue(reviewed(repos, head=head))

    class InvalidConfigHost(MainWatchingHost):
        """openclaw.json is not JSON: the policy step fails each time, on the new tree and on the reverted one."""

        def apply_openclaw_policy(self):
            super().apply_openclaw_policy()
            raise RuntimeError("applying OpenClaw's model policy failed: openclaw.json is not JSON")

    host, lines = InvalidConfigHost(repos.live), []
    result = deploy.self_deploy(reviewed(repos, head=head), host, log=lines.append)
    # The forward policy changed nothing, so the revert has nothing of OpenClaw's to undo: its failing re-apply is
    # named, and the run ends rolled back instead of reverting until it is stuck.
    assert result["status"] == "rolled_back" and git(repos.live, "rev-parse", "main") == result["revert"]
    assert [c for c in host.calls if c[0] == "apply_policy"] == [("apply_policy", head),
                                                                 ("apply_policy", result["revert"])]
    assert "openclaw.json is not JSON" in result["error"]
    assert "failed (applying OpenClaw's model policy failed: openclaw.json is not JSON)" in result["summary"]
    assert "openclaw_back" not in state() and ("land", f"aura/revert-{head[:12]}", "merge") in host.calls


def test_the_revert_log_names_openclaws_side_and_the_replay_names_its_unregistered_types(repos):
    head = repos.change({"app/llm/model_policy.py": "P = 2\n"})
    deploy.queue(reviewed(repos, head=head))

    class ReapplyFailingHost(FakeHost):
        """The policy applies forward; applied again on the reverted tree, it fails."""

        def apply_openclaw_policy(self):
            changed = super().apply_openclaw_policy()
            if self.calls[-1] != ("apply_policy", head):
                raise RuntimeError("applying OpenClaw's model policy failed: openclaw.json is busy")
            return changed

    lines = []
    host = ReapplyFailingHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    with pytest.raises(RuntimeError, match="openclaw.json is busy"):
        deploy.self_deploy(reviewed(repos, head=head), host, log=lines.append)
    # Only OpenClaw's side is not back: the log line that keeps the run reverting names it.
    assert state()["phase"] == "reverting" and git(repos.live, "rev-parse", "main") == state()["revert"]
    assert ("the revert is not in place yet (the live main, the venv link, the web backends' venv or OpenClaw's dist "
            "and policy); the run keeps reverting, and the next idle pass resumes it") in lines
    # The host's replay says what the head's tree answers: its unregistered types too.
    assert '"unregistered": {id: type}' in deploy.Host.replay.__doc__


@pytest.mark.parametrize("source", ["reviewed", "github"])
def test_a_result_after_applying_keeps_the_dist_copy(repos, dist, monkeypatch, source):
    unit, seen = deploy_unit(monkeypatch)
    if source == "github":
        head = merged_on_github(repos, {"patch_openclaw.sh": "#!/bin/bash\necho patched\n"})
        task, the_spec, owner = deploy.MAIN, main_spec(head), "GitHub's main"
    else:
        head = repos.change({"patch_openclaw.sh": "#!/bin/bash\necho patched\n"})
        task, the_spec, owner = "t1", reviewed(repos, head=head), "task t1"
    before, copy = files_in(dist), deploy.RUNS_DIR / task / "openclaw-dist.before"
    deploy.queue(the_spec)
    # Killed at the start, after the patch: the dist is patched, and the copy is the only way back.
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(the_spec, FakeHost(repos.live, patch=patching, kill_at=("start", 1)), log=lambda m: None)
    assert state(task)["phase"] == "merged" and files_in(copy) == before != files_in(dist)
    # The live main moves under the killed run: its resume ends failed, from merged.
    write(repos.live, {"docs/d.md": "someone else's commit\n"})
    commit(repos.live, "a commit no deploy made")
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live))
    assert unit.main(str(deploy.spec_file(task))) == 1
    result = json.loads(deploy.spec_file(task).with_name("result.json").read_text())
    assert result["status"] == "failed" and "which this deploy did not make" in result["summary"]
    # Kept, and named in the summary with how long it is kept: the task's next run takes its place over, and for
    # GitHub's main that run comes with its next commit.
    assert files_in(copy) == before and not deploy.state_file(task).exists()
    assert (f"OpenClaw's dist from before this deploy is kept at {copy} until the next deploy of {owner} is queued, "
            f"to be put back over {dist} by hand (deploy.restore_tree) before then if it is needed.") in result["summary"]


@pytest.mark.parametrize("config", [
    'DEFAULT_CODING = dict(claude_version="2.1.300", claude_sha256="{}")\n'.format("b" * 64),
    'CLAUDE = {{"claude_version": "2.1.300", "claude_sha256": "{}"}}\nDEFAULT_CODING = {{"enabled": True}}\n'.format(
        "b" * 64)], ids=["not a dict literal", "the keys moved"])
def test_an_unreadable_claude_pin_at_head_is_logged_and_no_gap(repos, config):
    write(repos.live, {"app/config.py": CONFIG.format("2.1.288", "a" * 64)})
    repos.old = commit(repos.live, "the pin as installed")
    head = merged_on_github(repos, {"app/config.py": config})
    host = FakeHost(repos.live, claude=("2.1.288", "a" * 64))
    lines = []
    result = deploy.self_deploy(main_spec(head), host, log=lines.append)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert "the Claude Code pin at head could not be read; readiness checks it after the deploy" in lines
    assert ("installed_claude",) not in host.calls


PIN_300 = {"claude_version": "2.1.300", "claude_sha256": "b" * 64}


@pytest.mark.parametrize("tail, pin", [
    (CONFIG.format("2.1.300", "b" * 64), PIN_300),
    ('DEFAULT_CODING["claude_version"] = "2.1.300"\n', None),
    ('DEFAULT_CODING.update(claude_version="2.1.300")\n', None),
    ('DEFAULT_CODING |= {"claude_version": "2.1.300"}\n', None),
    ('del DEFAULT_CODING["claude_sha256"]\n', None),
    ('if True:\n    DEFAULT_CODING = {"claude_version": "2.1.300"}\n', None),
    ('def pin():\n    global DEFAULT_CODING\n    DEFAULT_CODING = {}\n', None),
    ('from app.pins import DEFAULT_CODING\n', None),
    ('BASE = {"claude_version": "2.1.300"}\nDEFAULT_CODING = {"enabled": True, **BASE}\n', None),
    # The literal's own pin, which the spread after it may override.
    ('BASE = {"claude_version": "2.1.288"}\nDEFAULT_CODING = {"claude_version": "2.1.300", **BASE}\n', None),
    ('def merged(coding):\n    return {**DEFAULT_CODING, **coding, "x": DEFAULT_CODING.get("x")}\n',
     {"claude_version": "2.1.288", "claude_sha256": "a" * 64})],
    ids=["a second assignment", "an item assigned", "update", "an augmented assignment", "an item deleted",
         "an assignment in a block", "a global", "an import", "a spread", "a spread after the pin", "reads only"])
def test_the_claude_pin_is_read_as_python_leaves_it(repos, tail, pin):
    # The last module-level assignment is the one Python keeps; anything else that may change it is unreadable.
    write(repos.live, {"app/config.py": CONFIG.format("2.1.288", "a" * 64) + tail})
    assert deploy._default_pin(repos.live, commit(repos.live, "a config")) == pin


def test_the_claude_pin_of_this_repos_config_is_read(repos):
    from app import config

    write(repos.live, {"app/config.py": (ROOT / "app" / "config.py").read_text()})
    assert deploy._default_pin(repos.live, commit(repos.live, "this repo's config")) == {
        key: config.DEFAULT_CODING[key] for key in deploy.CLAUDE_PIN_KEYS if key in config.DEFAULT_CODING}


@pytest.mark.parametrize("tail", ['DEFAULT_CODING = {"claude_version": "2.1.300", "claude_sha256": "' + "b" * 64 + '"}\n',
                                  'DEFAULT_CODING["claude_version"] = "2.1.300"\n'],
                         ids=["a second assignment", "an item assigned"])
def test_a_pin_moved_after_the_first_assignment_is_not_missed(repos, tail):
    write(repos.live, {"app/config.py": CONFIG.format("2.1.288", "a" * 64)})
    repos.old = commit(repos.live, "the pin as installed")
    head = merged_on_github(repos, {"app/config.py": CONFIG.format("2.1.288", "a" * 64) + tail})
    lines = []
    result = deploy.self_deploy(main_spec(head), FakeHost(repos.live, claude=("2.1.288", "a" * 64)),
                                log=lines.append)
    if tail.startswith("DEFAULT_CODING ="):
        # Python keeps the second assignment: its pin is not installed, so the run is blocked.
        assert result["status"] == "blocked" and result["needs_install"] == [
            f"Claude Code 2.1.300 (sha256 {'b' * 64}) as {units.CLAUDE_BIN}"]
    else:
        # A pin changed in place cannot be read: logged, and readiness checks it after the deploy.
        assert result["status"] == "deployed"
        assert "the Claude Code pin at head could not be read; readiness checks it after the deploy" in lines


def test_a_version_only_claude_pin_compares_the_version_only(repos):
    write(repos.live, {"app/config.py": CONFIG.format("2.1.288", "a" * 64)})
    repos.old = commit(repos.live, "the pin as installed")
    head = merged_on_github(repos, {"app/config.py": 'DEFAULT_CODING = {\n    "claude_version": "2.1.300",\n}\n'})
    # The old version installed: a gap, named by its version alone.
    result = deploy.self_deploy(main_spec(head), FakeHost(repos.live, claude=("2.1.288", "a" * 64)), log=lambda m: None)
    assert result["status"] == "blocked" and result["needs_install"] == [f"Claude Code 2.1.300 as {units.CLAUDE_BIN}"]
    # The head's version installed, whatever its binary's sha256: deployed.
    result = deploy.self_deploy(main_spec(head), FakeHost(repos.live, claude=("2.1.300", "c" * 64)), log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head


def test_the_heads_replay_is_logged_when_the_live_replay_could_not_run(repos):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    host = FakeHost(repos.live, replays=[{"replayed": ["workflow-a"], "failed": {"workflow-b": NONDETERMINISM},
                                          "unregistered": {"workflow-c": "OldWorkflow"}},
                                         {"error": "it did not finish within 300 s"}])
    lines = []
    result = deploy.self_deploy(main_spec(head), host, log=lines.append)
    assert result["status"] == "deployed"
    # Both answers are on record, the head's counts and ids before the reason nothing was compared.
    head_line = (f"live-history replay on the head's code: replayed 1 (workflow-a), failed 1 (workflow-b: "
                 f"{NONDETERMINISM}), not registered 1 (workflow-c: OldWorkflow)")
    live_line = "live-history replay on the live code: could not run (it did not finish within 300 s)"
    assert lines.index(head_line) < lines.index(live_line) < lines.index(
        "the live-history replay could not run: it did not finish within 300 s")


def test_a_steps_output_gives_the_position_of_rmp_db():
    moved = {"state": "behind", "from": "0001_baseline", "to": "0003_y",
             "applied": [["0002_x", 0.1], ["0003_y", 0.1]], "drift": [], "error": None}
    assert deploy._fold(None, step_output("behind", "0001_baseline", "0002_x", "0003_y")) == moved
    failed = step_output("behind", "0001_baseline", "0002_x", drift=["- index ix_a"], error="0003_y failed: no")
    assert deploy._fold(None, failed) == {**moved, "to": "0002_x", "applied": [["0002_x", 0.1]],
                                          "drift": ["- index ix_a"], "error": "0003_y failed: no"}
    # Killed before its result: the state and committed lines, and what ended it.
    killed = step_output("behind", "0001_baseline", "0002_x", "0003_y", result=False)
    assert deploy._fold(None, killed, "the step was interrupted") == {**moved, "error": "the step was interrupted"}
    # Killed before its first revision, and before it printed anything.
    assert deploy.schema_move("t1", {"schema": deploy._fold(None, step_output("behind", "0001_baseline",
                                                                              result=False))}) is None
    assert deploy._fold(None, "") == {"state": None, "from": None, "to": None, "applied": [], "drift": [],
                                      "error": None}
    # A line a kill cut off is no line of the wrapper's.
    cut = "migrate: state behind 0001_baseline\nmigrate: committed 0002_x (0.1 s)\nmigrate: committed 0003_"
    assert deploy._fold(None, cut)["to"] == "0002_x" and deploy._fold(None, "migrate: state behind 0001_b") == (
        deploy._fold(None, ""))


def test_a_state_read_again_a_stamp_and_a_null_revision_are_read_from_their_lines():
    text = ("migrate: state pre_alembic none\nmigrate: state behind 0001_baseline (under the lock)\n"
            "migrate: committed 0002_x (12 s)\n")
    # Another run stamped it meanwhile: the state is the newest, the revision the first printed, which was none.
    assert deploy._fold(None, text) == {"state": "behind", "from": None, "to": "0002_x", "applied": [["0002_x", 12.0]],
                                        "drift": [], "error": None}
    stamped = "migrate: state pre_alembic none\nmigrate: committed 0001_baseline (stamp)\n"
    assert deploy._fold(None, stamped) == {"state": "pre_alembic", "from": None, "to": "0001_baseline", "applied": [],
                                           "drift": [], "error": None}
    # A result that carries no state of its own takes the line's.
    result = json.dumps({"from": "0005_z", "to": "0005_z", "applied": [], "drift": [], "error": None})
    assert deploy._fold(None, f"migrate: state ahead 0005_z\nmigrate-result: {result}\n")["state"] == "ahead"


def test_folding_a_later_step_keeps_what_earlier_ones_moved():
    first = deploy._fold(None, step_output("behind", "0001_baseline", "0002_x", error="0003_y failed: no"))
    assert deploy._fold(first, step_output("behind", "0001_baseline", "0002_x", error="0003_y failed: no")) == first
    # The next step finds the database at head: the move stays, the state is its own, and its null error clears.
    second = deploy._fold(first, step_output("at_head", "0002_x", drift=["+ extension vector (allowed)"]))
    assert second == {"state": "at_head", "from": "0001_baseline", "to": "0002_x", "applied": [["0002_x", 0.1]],
                      "drift": ["+ extension vector (allowed)"], "error": None}
    # A step that fails before its state line knows no revision, and one that was killed no drift.
    nulls = step_output("behind", None, error="could not connect")
    assert deploy._fold(second, nulls[nulls.index("migrate-result"):]) == {
        **second, "state": "behind", "drift": [], "error": "could not connect"}
    assert deploy._fold({**second, "error": "no"}, step_output("at_head", "0002_x", result=False)) == {
        **second, "error": "no"}
    assert deploy._fold(second, "", "the step was interrupted") == {**second, "error": "the step was interrupted"}


# The wrapper's result line cut off mid-write, and lines of other shapes.
RESULT = {"state": "behind", "from": "0001_baseline", "to": "0002_x", "applied": [["0002_x", 0.1]], "drift": [],
          "error": None}
ODD_RESULTS = [json.dumps(RESULT)[:60], "", "null", "[]", json.dumps({**RESULT, "from": ["0001_baseline"]}),
               json.dumps({**RESULT, "to": 2}), json.dumps({**RESULT, "applied": "0002_x"}),
               json.dumps({**RESULT, "applied": [["0002_x"]]}), json.dumps({**RESULT, "applied": [["0002_x", "0.1"]]}),
               json.dumps({**RESULT, "applied": [["0002_x", float("nan")]]}),
               json.dumps({**RESULT, "applied": [["0002_x", 10 ** 400]]}), json.dumps({**RESULT, "drift": None}),
               json.dumps({**RESULT, "drift": [1]}), json.dumps({**RESULT, "error": {}}),
               json.dumps({**RESULT, "to": "\ud800"}), json.dumps({**RESULT, "state": 1}),
               *(json.dumps({key: value for key, value in RESULT.items() if key != gone})
                 for gone in ("from", "to", "applied", "drift", "error")), "[" * 100_000, "9" * 5000]


@pytest.mark.parametrize("result", ODD_RESULTS, ids=lambda result: result[:40] or "nothing")
def test_a_result_line_of_another_shape_is_ignored_and_named_in_one_line(result):
    lines = []
    text = step_output("behind", "0001_baseline", "0002_x", result=False) + f"migrate-result: {result}\n"
    assert deploy._fold(None, text, log=lines.append) == RESULT
    assert lines == ["ignored a result line of the migration step that does not read: "
                     + f"migrate-result: {result}"[:100]]


def test_the_position_of_a_run_is_read_whatever_its_file_and_state_hold(repos, caplog):
    out = deploy.migrate_out("t1")
    moved = {"schema": RESULT}
    assert deploy._position("t1", {}) is None and deploy._position("t1", moved) == RESULT and caplog.records == []
    # The file of a launch that died before it read it is folded in, and nothing is saved.
    write(deploy.RUNS_DIR / "t1", {"migrate.out": step_output("behind", "0002_x", "0003_y", result=False)})
    run = {"schema": dict(RESULT)}
    assert deploy._position("t1", run)["to"] == "0003_y" and run == {"schema": RESULT}
    assert deploy.schema_move("t1", run) == ("0001_baseline", "0003_y")
    assert deploy.schema_note("t1", run) == (
        " rmp_db moved from 0001_baseline to 0003_y during this run and stays there (ordering rule 17).")
    assert deploy.schema_move("t1", {}) == ("0002_x", "0003_y")
    # Bytes that are not UTF-8, in a line of their own.
    out.write_bytes(b"\xff\xfe\n" + out.read_bytes())
    assert deploy.schema_move("t1", {}) == ("0002_x", "0003_y") and caplog.records == []
    # A saved position of another shape reads as none, or as its well-formed parts.
    for saved in ("0002_x", ["0002_x"], 7, True):
        assert deploy.schema_move("t1", {"schema": saved}) == ("0002_x", "0003_y")
    odd = {"from": "0001_baseline", "to": ["0002_x"], "applied": [["0002_x", 0.1], 3, ["0004_z"]], "drift": "none"}
    assert deploy._position("t1", {"schema": odd})["applied"] == [["0002_x", 0.1], ["0003_y", 0.1]]

    # A directory in its place: only the saved position is known, one warning says why, and nothing raises.
    out.unlink()
    out.mkdir()
    assert deploy._position("t1", {"schema": "0002_x"}) is None and len(caplog.records) == 1
    assert deploy._position("t1", moved) == RESULT and deploy.schema_note("t1", {}) == ""
    assert all(record.levelname == "WARNING" and str(out) in record.getMessage() for record in caplog.records)


def result_of(task):
    """The result a run recorded."""
    return json.loads(deploy.spec_file(task).with_name("result.json").read_text())


# A head whose tree has the migration wrapper: every deploy of one runs the step.
WRAPPER = {"app/db/migrations/env.py": "# Alembic's environment\n"}
LOCK_TIMEOUT = "0002_x failed: 55P03 canceling statement due to lock timeout"


def migrating(repos, files=None, source="github"):
    """A change of ``app/a.py`` and ``files`` whose head has the migration wrapper, queued: its task, spec and head.
    A reviewed one finds the wrapper on main, since an approved change may not touch it."""
    files = {"app/a.py": "A = 2\n", **(files or {})}
    if source == "github":
        head = merged_on_github(repos, {**WRAPPER, **files})
        task, the_spec = deploy.MAIN, main_spec(head)
    else:
        write(repos.live, WRAPPER)
        repos.old = commit(repos.live, "the migrations")
        git(repos.live, "push", "-q", "origin", "main")
        head = repos.change(files)
        task, the_spec = "t1", reviewed(repos, head=head)
    deploy.queue(the_spec)
    return task, the_spec, head


def resumed_at_applying(repos, **fields):
    """A reviewed run whose head has the wrapper, killed in its window before the live main moved: its spec."""
    task, the_spec, head = migrating(repos, source="reviewed")
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    pr = {"number": 7, "url": "https://github.com/Hyper-AI-Lab/openclaw-jev/pull/7"}
    deploy.write_json(deploy.state_file(task), {**state(task), "phase": "applying", "pr": pr, "merge": head,
                                                "old": repos.old, "head": head, "baseline": [],
                                                "affected": ["rmp-api", "rmp-worker"], **fields})
    return the_spec


def moved_venv(repos):
    """The live venv link at the target of a plan, as a kill between the switch and the fast-forward leaves it."""
    target, previous = repos.kinds / "fedcba9876543210", repos.kinds / "0123456789abcdef"
    (target / "bin").mkdir(parents=True)
    previous.mkdir()
    shutil.rmtree(repos.link)
    repos.link.symlink_to(target)
    return {"target": str(target), "previous": str(previous), "adopt": None}


class StepWatchingHost(CanaryLockWatchingHost):
    """Notes, at each migration step, the run's phase, whether another process could take the canary lock, and every
    file of the tree it was given."""

    def migrate(self, tree, python, out):
        self.watch("migrate")
        self.phase, self.tree = state(out.parent.name)["phase"], files_in(tree)
        return super().migrate(tree, python, out)


def test_the_step_runs_after_the_idle_count_and_before_applying(repos):
    task, the_spec, head = migrating(repos, source="reviewed")
    host, lines = StepWatchingHost(repos.live), []
    assert deploy.self_deploy(the_spec, host, log=lines.append)["status"] == "deployed"
    # After the replays, once Aura is idle, and before anything stops; both locks held, the phase before applying.
    calls = [c[:2] for c in host.calls if c[0] in ("replay", "count", "migrate", "systemctl")]
    assert calls[:5] == [("replay", "head"), ("replay", "live"), ("count", 0),
                         ("migrate", str(repos.link / "bin" / "python")), ("systemctl", "stop")]
    assert ("canary lock at", "migrate", True) in host.calls and host.phase == "landed"
    assert lines.index(f"holding {deploy.CANARY_LOCK}") < lines.index("migrate: state at_head 0001_baseline") < (
        lines.index("stopped rmp-api"))
    # Aura busy at the count: no step.
    host = FakeHost(repos.live, busy=[1])
    git(repos.live, "reset", "-q", "--hard", repos.old)
    deploy.write_json(deploy.state_file(task), {**state(task), "phase": "landed"})
    assert deploy.self_deploy(the_spec, host, log=lambda m: None) is None
    assert not [c for c in host.calls if c[0] == "migrate"]


@pytest.mark.parametrize("lock", ["changed", "unchanged"])
def test_the_step_runs_the_heads_tree_on_the_planned_venv(repos, lock):
    # Production's venv is a link, to a venv an earlier lock built.
    served = repos.kinds / "0123456789abcdef"
    (served / "bin").mkdir(parents=True)
    shutil.rmtree(repos.link)
    repos.link.symlink_to(served)
    files = {"app/db/migrate.py": "# the head's wrapper\n", "docs/d.md": "outside app/\n",
             **(LOCKED if lock == "changed" else {})}
    task, the_spec, head = migrating(repos, files)
    # What an earlier launch's kill left there is not part of the head's tree.
    write(deploy.RUNS_DIR / task / "migrate", {"app/db/migrations/versions/0009_left.py": "left behind\n"})
    host = StepWatchingHost(repos.live)
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed"
    venv = built_venv(task) if lock == "changed" else served
    assert [c for c in host.calls if c[0] == "migrate"] == [("migrate", str(venv / "bin" / "python"), "A = 2\n")]
    # The head's app/ and nothing else, removed after the step; the step's output stays.
    assert host.tree == {"app/a.py": "A = 2\n", "app/db/migrate.py": "# the head's wrapper\n", **WRAPPER}
    assert not (deploy.RUNS_DIR / task / "migrate").exists()
    assert deploy.migrate_out(task).read_text() == step_output("at_head", "0001_baseline")


def test_a_head_without_migrations_runs_no_step(repos):
    head = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(head))
    host = FakeHost(repos.live)
    assert deploy.self_deploy(main_spec(head), host, log=lambda m: None)["status"] == "deployed"
    assert not [c for c in host.calls if c[0] == "migrate"] and not deploy.migrate_out(deploy.MAIN).exists()
    assert "schema" not in state(deploy.MAIN)
    # A head git cannot read is an error before the change, never a head without migrations.
    with pytest.raises(RuntimeError, match="^git ls-tree"):
        deploy._migrate(host, deploy.MAIN, {"head": "c" * 40}, lambda m: None)


def test_a_rollback_runs_no_step(repos):
    task, the_spec, head = migrating(repos)
    failed = {"failure": "CANARY FAIL: task failed", "canary": None}
    host = FakeHost(repos.live, checks=[failed], kill_at=("start", 2))
    with pytest.raises(deploy.Interrupted):
        deploy.self_deploy(the_spec, host, log=lambda m: None)
    # The step ran once, before the change; the revert's window and its resume run none.
    assert [c[0] for c in host.calls].count("migrate") == 1 and state(task)["phase"] == "reverting"
    resumed = FakeHost(repos.live)
    assert deploy.self_deploy(the_spec, resumed, log=lambda m: None)["status"] == "rolled_back"
    assert not [c for c in resumed.calls if c[0] == "migrate"]


def test_not_now_waits_without_an_attempt(repos, monkeypatch, capsys):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    not_now = "not now: pg_dump is reading this database (pid 71)"
    host = FakeHost(repos.live, steps=[(75, step_output("behind", "0001_baseline", error=not_now))] * 3)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    for _ in range(3):
        assert unit.main(str(deploy.spec_file(task))) == 0
        run = state(task)
        assert (run["phase"], run["attempt"], run["escapes"]) == ("queued", 0, 0)
        # The state says what the run waits for.
        assert run["waiting"] == f"the migration step: {not_now}"
        assert f" waiting: the migration step: {not_now}" in capsys.readouterr().out
    assert not [c for c in host.calls if c[0] == "systemctl"] and git(repos.live, "rev-parse", "main") == repos.old
    assert not deploy.spec_file(task).with_name("result.json").exists() and seen.notes == []
    # The dump is over: the next launch goes on, and waits for nothing.
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed"
    assert state(task)["waiting"] is None and git(repos.live, "rev-parse", "main") == head


def test_a_failed_step_is_an_attempt_and_changes_nothing(repos, monkeypatch, capsys):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    printed = step_output("behind", "0001_baseline", error=LOCK_TIMEOUT)
    traceback = "Traceback (most recent call last):\nModuleNotFoundError: No module named 'alembic'\n"
    hosts = [FakeHost(repos.live, steps=[(1, printed)]), FakeHost(repos.live, steps=[(1, traceback)])]
    left = list(hosts)
    monkeypatch.setattr(deploy, "Host", lambda: left.pop(0))
    errors = [LOCK_TIMEOUT, "ModuleNotFoundError: No module named 'alembic'"]
    for attempt, (host, error) in enumerate(zip(hosts, errors), 1):
        assert unit.main(str(deploy.spec_file(task))) == 1
        run = state(task)
        assert (run["phase"], run["attempt"], run["escapes"]) == ("queued", attempt, 0)
        assert run["last_error"] == f"the migration step failed (exit 1): {error}"
        assert not [c for c in host.calls if c[0] == "systemctl"] and git(repos.live, "rev-parse", "main") == repos.old
        # Every line the wrapper printed is in the deploy's log.
        out = capsys.readouterr().out
        assert all(f" {line}\n" in out for line in deploy.migrate_out(task).read_text().splitlines())
    assert state(task)["schema"]["error"] == LOCK_TIMEOUT and seen.added == [] and seen.notes == []
    assert not (deploy.RUNS_DIR / task / "migrate").exists()


@pytest.mark.parametrize("code", [2, 3, -9])
def test_every_exit_but_0_and_75_is_a_failure(repos, code):
    task, the_spec, head = migrating(repos)
    host = FakeHost(repos.live, steps=[(code, step_output("pre_alembic", None, error="the gate refused the stamp"))])
    with pytest.raises(RuntimeError, match=rf"^the migration step failed \(exit {code}\): the gate refused the stamp$"):
        deploy.self_deploy(the_spec, host, log=lambda m: None)
    assert not [c for c in host.calls if c[0] == "systemctl"] and git(repos.live, "rev-parse", "main") == repos.old


def test_a_byte_of_the_step_that_is_not_utf_8_stops_nothing(repos):
    task, the_spec, head = migrating(repos)

    class OddStepHost(FakeHost):
        def migrate(self, tree, python, out):
            code = super().migrate(tree, python, out)
            out.write_bytes(b"\xff\n" + out.read_bytes())
            return code

    result = deploy.self_deploy(the_spec, OddStepHost(repos.live, steps=[A_TO_B]), log=lambda m: None)
    assert result["status"] == "deployed" and result["schema"]["to"] == "0002_x"


@pytest.mark.parametrize("ending", ["the time limit", "SIGTERM"])
def test_a_killed_step_keeps_its_committed_position(repos, monkeypatch, ending):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    printed = "migrate: state behind 0001_baseline\nmigrate: committed 0002_x (0.1 s)\n"
    kill, error = {"the time limit": (subprocess.TimeoutExpired("app.db.migrate", deploy.MIGRATE_TIMEOUT_SEC),
                                      "the migration step was killed after 1800 s; rmp_db at 0002_x"),
                   "SIGTERM": (deploy.Interrupted("SIGTERM"), "SIGTERM")}[ending]
    host = FakeHost(repos.live, steps=[(kill, printed)] * 3)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert unit.main(str(deploy.spec_file(task))) == 1
    run = state(task)
    assert (run["phase"], run["attempt"], run["escapes"], run["last_error"]) == ("queued", 1, 0, error)
    assert run["schema"] == {
        "state": "behind", "from": "0001_baseline", "to": "0002_x", "applied": [["0002_x", 0.1]], "drift": [],
        "error": {"the time limit": "the step was killed after 1800 s", "SIGTERM": "the step was interrupted"}[ending]}
    assert not [c for c in host.calls if c[0] == "systemctl"] and not (deploy.RUNS_DIR / task / "migrate").exists()
    # The third such failure ends the run, and its summary names the move.
    assert [unit.main(str(deploy.spec_file(task))) for _ in range(2)] == [1, 1]
    assert result_of(task)["summary"] == (
        f"The deploy failed 3 times before changing the code (last: {error}); main is unchanged. rmp_db moved from "
        "0001_baseline to 0002_x before the failure.")


def test_a_step_killed_before_it_knew_a_revision_says_so(repos):
    task, the_spec, head = migrating(repos)
    host = FakeHost(repos.live, steps=[(subprocess.TimeoutExpired("app.db.migrate", 1800), "")])
    killed = "^the migration step was killed after 1800 s; rmp_db at an unknown revision$"
    with pytest.raises(RuntimeError, match=killed):
        deploy.self_deploy(the_spec, host, log=lambda m: None)
    host = FakeHost(repos.live, steps=[(1, "")])
    with pytest.raises(RuntimeError, match=r"^the migration step failed \(exit 1\): it printed nothing$"):
        deploy.self_deploy(the_spec, host, log=lambda m: None)


def test_a_silent_death_after_a_commit_keeps_the_move(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    # Launch 1 died of a SIGKILL after its step committed a revision: its output is there, the state has no schema.
    write(deploy.RUNS_DIR / task, {"migrate.out": "migrate: state behind 0001_baseline\n"
                                                  "migrate: committed 0002_x (0.1 s)\n"})
    launched(task, 1)
    host = FakeHost(repos.live, steps=[(1, step_output("at_head", "0002_x", error="could not connect")),
                                       (1, ""), (1, "")])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    moved = {"from": "0001_baseline", "to": "0002_x", "applied": [["0002_x", 0.1]]}
    # Launch 2 folds that file before its own step empties it, and fails; launch 3's step prints nothing at all.
    for _ in range(2):
        assert unit.main(str(deploy.spec_file(task))) == 1
        assert {key: state(task)["schema"][key] for key in moved} == moved
    assert deploy.migrate_out(task).read_text() == ""
    assert unit.main(str(deploy.spec_file(task))) == 1 and result_of(task)["summary"].endswith(
        "main is unchanged. rmp_db moved from 0001_baseline to 0002_x before the failure.")


def test_a_dead_launchs_move_is_saved_before_the_step_empties_its_file(repos):
    task, the_spec, head = migrating(repos)
    write(deploy.RUNS_DIR / task, {"migrate.out": step_output("behind", "0001_baseline", "0002_x", result=False)})
    saved = []

    class WatchingHost(FakeHost):
        def migrate(self, tree, python, out):
            saved.append(state(task)["schema"])
            return super().migrate(tree, python, out)

    result = deploy.self_deploy(the_spec, WatchingHost(repos.live, steps=[AT_B]), log=lambda m: None)
    assert result["status"] == "deployed"
    assert [(schema["from"], schema["to"]) for schema in saved] == [("0001_baseline", "0002_x")]


def test_a_failure_before_the_step_names_a_dead_launchs_move(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    write(deploy.RUNS_DIR / task, {"migrate.out": step_output("behind", "0001_baseline", "0002_x", result=False)})
    # No launch gets as far as a step of its own, which would have read that file into the state.
    monkeypatch.setattr(deploy, "Host", lambda: BlippingHost(repos.live, baselines=[RuntimeError("no server")]))
    assert [unit.main(str(deploy.spec_file(task))) for _ in range(3)] == [1, 1, 1]
    assert result_of(task)["summary"] == (
        "The deploy failed 3 times before changing the code (last: no server); main is unchanged. rmp_db moved from "
        "0001_baseline to 0002_x before the failure.")


def test_a_resumed_applying_run_runs_the_step_again(repos):
    the_spec, host = resumed_at_applying(repos), FakeHost(repos.live)
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed"
    stop_api, stop_worker, start = switched("rmp-api", "rmp-worker")
    assert [c if c[0] != "migrate" else c[:1] for c in host.calls if c[0] in ("systemctl", "count", "migrate")] == [
        start, ("count", 0), ("migrate",), stop_api, ("count", 0), stop_worker, start]


@pytest.mark.parametrize("ending", ["an exit", "SIGTERM"])
@pytest.mark.parametrize("venv", ["in place", "moved"])
def test_a_failed_step_in_a_resumed_applying_run_counts_an_attempt(repos, monkeypatch, ending, venv):
    unit, seen = deploy_unit(monkeypatch)
    plan = {"venv": moved_venv(repos)} if venv == "moved" else {}
    resumed_at_applying(repos, **plan)
    step = {"an exit": (1, step_output("behind", "0001_baseline", error=LOCK_TIMEOUT)),
            "SIGTERM": (deploy.Interrupted("SIGTERM"), "")}[ending]
    host = FakeHost(repos.live, steps=[step])
    monkeypatch.setattr(deploy, "Host", lambda: host)
    assert unit.main(str(deploy.spec_file("t1"))) == 1
    run = state()
    if venv == "moved":
        # The venv link is on the new venv already, so the run is past the change until its window completes.
        assert (run["phase"], run["attempt"], run["escapes"]) == ("applying", 0, 1)
        assert [c[1] for c in host.calls if c[0] == "migrate"] == [f"{plan['venv']['target']}/bin/python"]
    else:
        assert (run["phase"], run["attempt"], run["escapes"]) == ("landed", 1, 0)
    assert git(repos.live, "rev-parse", "main") == repos.old
    assert [c for c in host.calls if c[0] == "systemctl"] == [("systemctl", "start", "rmp-api", "rmp-worker")]


@pytest.mark.parametrize("venv", ["in place", "moved"])
def test_a_resumed_applying_run_whose_step_may_not_write_now_waits(repos, venv):
    the_spec = resumed_at_applying(repos, **({"venv": moved_venv(repos)} if venv == "moved" else {}))
    host = FakeHost(repos.live, steps=[(75, step_output("behind", "0001_baseline", error="not now: another run"))])
    assert deploy.self_deploy(the_spec, host, log=lambda m: None) is None
    assert state()["phase"] == {"in place": "landed", "moved": "applying"}[venv]
    assert state()["waiting"] == "the migration step: not now: another run"
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed" and state()["waiting"] is None


def test_the_reserve_is_checked_again_after_the_step(repos):
    task, the_spec, head = migrating(repos)

    class SlowStepHost(FakeHost):
        """Its step takes the rest of the time the change may start in, and a second more."""

        spent = 0

        def elapsed(self):
            return self.spent

        def migrate(self, tree, python, out):
            self.spent = deploy.DEPLOY_UNIT_MAX_SEC - deploy.APPLY_RESERVE_SEC + 1
            return super().migrate(tree, python, out)

    host, lines = SlowStepHost(repos.live, steps=[(0, step_output("behind", "0001_baseline", "0002_x"))]), []
    assert deploy.self_deploy(the_spec, host, log=lines.append) is None
    assert lines[-1] == "waiting: less than 90 min of the unit's 3 h are left for the change"
    assert state(task)["phase"] == "queued" and git(repos.live, "rev-parse", "main") == repos.old
    assert not [c for c in host.calls if c[0] == "systemctl"]
    # The next launch finds rmp_db at head and goes on.
    host = FakeHost(repos.live, steps=[(0, step_output("at_head", "0002_x"))])
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed"
    assert git(repos.live, "rev-parse", "main") == head


@pytest.mark.parametrize("files, unit", [({"plugins/p/index.js": "v2\n"}, "openclaw-gateway"),
                                         ({"web-stack/backends/w.py": "W = 2\n"}, "aura-web-backends")],
                         ids=["a plugin", "the web stack"])
def test_a_task_that_starts_during_the_step_is_counted_before_a_unit_stops(repos, files, unit):
    # A window that leaves rmp-api running has no count of its own, so the one after the step is the last.
    write(repos.live, WRAPPER)
    repos.old = commit(repos.live, "the migrations")
    git(repos.live, "push", "-q", "origin", "main")
    head = merged_on_github(repos, files)
    deploy.queue(main_spec(head))

    def launch(**kwargs):
        host = FakeHost(repos.live, **kwargs)
        result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
        return result, [c if c[0] != "migrate" else c[:1] for c in host.calls
                        if c[0] in ("count", "migrate", "systemctl")]

    assert launch(busy=[0, 1]) == (None, [("count", 0), ("migrate",), ("count", 1)])
    assert (state(deploy.MAIN)["phase"], state(deploy.MAIN)["attempt"]) == ("queued", 0)
    assert git(repos.live, "rev-parse", "main") == repos.old
    result, calls = launch()
    assert result["status"] == "deployed" and calls == [("count", 0), ("migrate",), ("count", 0), *switched(unit)]


def test_the_hosts_step_runs_the_trees_wrapper_and_leaves_its_output(tmp_path, monkeypatch):
    tree, python, out = tmp_path / "tree", tmp_path / "venv" / "bin" / "python", tmp_path / "migrate.out"
    tree.mkdir()
    # A fake interpreter: it records how it was run, prints on both streams and exits CODE.
    write(tmp_path, {"venv/bin/python": '#!/bin/sh\necho "$PYTHONPATH $PWD $PYTHONDONTWRITEBYTECODE $DATABASE_URL" '
                                        '"$@" > "$CALLS"\necho "migrate: state at_head 0001_baseline"\n'
                                        'echo "a warning" >&2\n[ -n "$SLOW" ] && exec sleep 5\nexit "$CODE"\n'})
    python.chmod(0o755)
    calls = tmp_path / "calls"
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("DATABASE_URL", "the unit's own")
    host = deploy.Host(tmp_path, repo="Hyper-AI-Lab/openclaw-jev")
    out.write_text("an earlier launch's output, longer than this one's\n" * 10)
    for code in (0, 1, 75):
        monkeypatch.setenv("CODE", str(code))
        assert host.migrate(tree, python, out) == code
        assert calls.read_text() == f"{tree} {tree} 1 the unit's own -m app.db.migrate upgrade --json\n"
        assert out.read_text() == "migrate: state at_head 0001_baseline\na warning\n"
    out.unlink()
    monkeypatch.setattr(deploy, "MIGRATE_TIMEOUT_SEC", 0.5)
    monkeypatch.setenv("SLOW", "1")
    with pytest.raises(subprocess.TimeoutExpired):
        host.migrate(tree, python, out)
    assert out.read_text() == "migrate: state at_head 0001_baseline\na warning\n"
    # Only root reads it, like the run's log.
    assert out.stat().st_mode & 0o777 == 0o600


def test_the_step_never_skips_the_backup_check(repos, tmp_path, monkeypatch):
    class MigratingHost(FakeHost):
        """Runs its migration step as the host does, on the fake interpreter below."""

        migrate = deploy.Host.migrate

    calls = tmp_path / "calls"
    write(repos.live, {"venv/bin/python": f'#!/bin/sh\necho "$@" >> {calls}\nexit "$CODE"\n'})
    (repos.live / "venv" / "bin" / "python").chmod(0o755)
    monkeypatch.setenv("CODE", "1")
    # A failed step, its retry, a run resumed at applying and a rollback after the step: every call is the same.
    task, the_spec, head = migrating(repos)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="^the migration step failed"):
            deploy.self_deploy(the_spec, MigratingHost(repos.live), log=lambda m: None)
    monkeypatch.setenv("CODE", "0")
    deploy.write_json(deploy.state_file(task), {**state(task), "phase": "applying", "old": repos.old, "head": head,
                                                "affected": ["rmp-api", "rmp-worker"], "baseline": []})
    host = MigratingHost(repos.live, checks=[{"failure": "CANARY FAIL: task failed", "canary": None}])
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "rolled_back"
    assert calls.read_text().splitlines() == ["-m app.db.migrate upgrade --json"] * 3


def revision_files(*revisions, kind="schema"):
    """The files of ``revisions``, each of ``kind``."""
    return {f"app/db/migrations/versions/{revision}.py": f'"""A revision."""\nKIND = "{kind}"\n'
            for revision in revisions}


def at(monkeypatch, hour, minute):
    """The deploy's clock at this time of the pinned day."""
    monkeypatch.setattr(deploy, "_utcnow", lambda: NOON.replace(hour=hour, minute=minute))


def only_backup(repos, age_h, failures=()):
    """The backup root with one backup, ``age_h`` hours old by the deploy's clock: its name."""
    shutil.rmtree(repos.backups)
    return make_backup(repos.backups, age_h=age_h, now=deploy._utcnow(), failures=failures).name


class BeforeTheLockHost(CanaryLockWatchingHost):
    """Records its readiness baseline too."""

    def readiness_report(self):
        self.calls.append(("baseline",))
        return super().readiness_report()


def waits_for(repos, the_spec):
    """What a run waits for, by its state, after a launch that waits before the lock: nothing is locked, replayed,
    built, counted or stopped, no attempt is counted and the run keeps its phase."""
    task, host, lines = the_spec["task_id"], BeforeTheLockHost(repos.live), []
    before = state(task)
    assert deploy.self_deploy(the_spec, host, log=lines.append) is None
    now = state(task)
    assert host.calls == [] and (now["phase"], now["attempt"]) == (before["phase"], 0)
    assert lines == [f"waiting: {now['waiting']}"] and git(repos.live, "rev-parse", "main") == repos.old
    return now["waiting"]


def goes_on(repos, the_spec):
    """Whether a launch passes the check before the lock and waits for nothing there: it ends at its idle count, where
    Aura is busy."""
    host = BeforeTheLockHost(repos.live, busy=[1])
    assert deploy.self_deploy(the_spec, host, log=lambda m: None) is None
    kinds = [c[0] for c in host.calls]
    return "baseline" in kinds and kinds[-1] == "count" and state(the_spec["task_id"]).get("waiting") is None


def backup_reason(found):
    """What a head with revision files waits for while the newest backup is not usable or too old."""
    return ("the head adds or edits revision files, which need a backup newer than 28 h without problems before the "
            f"lock (the step needs {migrate.BACKUP_MAX_AGE_H} h); {found}; a fresh verified backup "
            "(docs/runbooks/schema-migrations.md) or the next nightly one without problems ends the wait")


def data_reason(revision, found):
    """What a head with the data revision ``revision`` waits for while the newest backup is too old for it."""
    return (f"the head adds or edits the data revision app/db/migrations/versions/{revision}.py, which needs a backup "
            f"newer than 4 h before the lock (the step needs {migrate.DATA_BACKUP_MAX_AGE_H} h); {found}; a fresh "
            "verified backup (docs/runbooks/schema-migrations.md) or the nightly one ends the wait")


def test_a_head_with_revisions_waits_out_the_backup_window_before_the_lock(repos, monkeypatch):
    # A head without revision files does not wait, whatever the hour.
    at(monkeypatch, 3, 10)
    first = merged_on_github(repos, {"app/a.py": "A = 2\n"})
    deploy.queue(main_spec(first))
    assert goes_on(repos, main_spec(first))
    head = repos.change({"app/a.py": "A = 3\n", **WRAPPER, **revision_files("0002_x")}, on=first)
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    deploy.queue(main_spec(head))
    for minute in (0, 10, 44):
        at(monkeypatch, 3, minute)
        only_backup(repos, 1)
        assert waits_for(repos, main_spec(head)) == (
            "the head adds or edits revision files and the backup runs 03:00-03:45 UTC")
    for hour, minute in ((2, 59), (3, 45), (3, 50)):
        at(monkeypatch, hour, minute)
        only_backup(repos, 1)
        assert goes_on(repos, main_spec(head))
    assert deploy.self_deploy(main_spec(head), FakeHost(repos.live), log=lambda m: None)["status"] == "deployed"


@pytest.mark.parametrize("status", ["A", "M"])
def test_a_head_with_a_data_revision_waits_for_a_recent_backup_before_the_lock(repos, monkeypatch, status):
    data = revision_files("0003_d", kind="data")
    if status == "M":
        write(repos.live, {path: f"{text}# before\n" for path, text in data.items()})
        repos.old = commit(repos.live, "the data revision, not applied yet")
    task, the_spec, head = migrating(repos, {**revision_files("0002_x"), **data})
    assert (status, next(iter(data))) in deploy.changes(repos.live, repos.old, head)
    # 5 h would do for the step now, but not once the baseline, the replays and the waits for the locks are over.
    for age_h in (7, 5):
        found = f"the newest under {repos.backups} is {only_backup(repos, age_h)}, {age_h}.0 h old"
        assert waits_for(repos, the_spec) == data_reason("0003_d", found)
    # A backup young enough but not complete is no backup.
    found = f"the newest under {repos.backups} is {only_backup(repos, 3, failures=['qdrant'])}, 3.0 h old"
    assert waits_for(repos, the_spec) == backup_reason(f"{found}, with problems: failed: qdrant")
    only_backup(repos, 3)
    assert goes_on(repos, the_spec)
    # A revision this run applied, by its state, needs no backup now, and neither does a schema revision alone.
    only_backup(repos, 7)
    position = {"state": "behind", "from": "0001_baseline", "to": "0003_d",
                "applied": [["0002_x", 0.1], ["0003_d", 0.1]], "drift": [], "error": "0004_y failed: no"}
    deploy.write_json(deploy.state_file(task), {**state(task), "schema": position})
    assert goes_on(repos, the_spec)
    deploy.write_json(deploy.state_file(task), {**state(task), "schema": {**position, "applied": [["0002_x", 0.1]]}})
    assert waits_for(repos, the_spec).startswith("the head adds or edits the data revision")
    # Nor does the revision that the run a later head replaces has applied.
    deploy.write_json(deploy.state_file(task), {**state(task), "schema": position})
    later = repos.change({"app/a.py": "A = 3\n"}, on=head)
    git(repos.live, "push", "-q", "origin", f"{later}:refs/heads/main")
    deploy.queue(main_spec(later))
    assert goes_on(repos, main_spec(later)) and state(task)["attempt"] == 0


def test_a_schema_revision_waits_for_no_recent_backup(repos):
    # Seven hours is too old for a data revision only; a file without a valid KIND line is left to the wrapper.
    task, the_spec, head = migrating(repos, {**revision_files("0002_x"), **revision_files("0003_odd", kind="odd")})
    only_backup(repos, 7)
    assert goes_on(repos, the_spec)


def test_a_revision_a_dead_launch_committed_is_not_waited_for_again(repos):
    # Launch 1 died of a SIGKILL right after its step committed the data revision: the file says so, the state does not.
    task, the_spec, head = migrating(repos, revision_files("0002_d", kind="data"))
    write(deploy.RUNS_DIR / task, {"migrate.out": "migrate: state behind 0001_baseline\n"
                                                  "migrate: committed 0002_d (0.1 s)\n"})
    only_backup(repos, 5)
    host = FakeHost(repos.live, steps=[(0, step_output("at_head", "0002_d"))])
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed"
    assert [c[0] for c in host.calls].count("migrate") == 1 and "waiting" not in state(task)


def test_a_head_with_revisions_waits_for_a_usable_backup_before_the_lock(repos, monkeypatch):
    # A head without revision files needs none: its step at head writes nothing.
    first = merged_on_github(repos, {"app/a.py": "A = 2\n", **WRAPPER})
    deploy.queue(main_spec(first))
    only_backup(repos, 31)
    assert goes_on(repos, main_spec(first))
    head = repos.change({"app/a.py": "A = 3\n", **revision_files("0002_x")}, on=first)
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    the_spec = main_spec(head)
    deploy.queue(the_spec)

    def newest(age_h, **kwargs):
        return f"the newest under {repos.backups} is {only_backup(repos, age_h, **kwargs)}, {age_h}.0 h old"

    # 29 h would do for the step now, but not once what lies between this check and the step is over.
    for age_h in (31, 29):
        reason = backup_reason(newest(age_h))
        assert waits_for(repos, the_spec) == reason
    failed = newest(20, failures=["openclaw-state", "qdrant"])
    assert waits_for(repos, the_spec) == backup_reason(f"{failed}, with problems: failed: openclaw-state, qdrant")
    # A backup stamped ahead of the clock is no real run's, and one whose name is no time has no age.
    shutil.rmtree(repos.backups)
    make_backup(repos.backups, age_h=-3)
    assert waits_for(repos, the_spec) == backup_reason(f"there is none under {repos.backups}")
    (repos.backups / only_backup(repos, 1)).rename(repos.backups / "20261399T000000Z")
    assert waits_for(repos, the_spec) == backup_reason(
        f"the newest under {repos.backups} is 20261399T000000Z, whose stamp is no time")
    with monkeypatch.context() as patched:
        patched.setattr(backup_manifest, "newest", lambda root, *, now: (_ for _ in ()).throw(
            PermissionError(13, "Permission denied")))
        assert waits_for(repos, the_spec) == backup_reason(f"{repos.backups} does not read (Permission denied)")
    shutil.rmtree(repos.backups)
    assert waits_for(repos, the_spec) == backup_reason(f"there is none under {repos.backups}")
    repos.backups.mkdir()
    only_backup(repos, 20)
    assert goes_on(repos, the_spec)
    only_backup(repos, 28)
    assert goes_on(repos, the_spec)


def test_the_check_before_the_lock_reads_no_checksums(repos, monkeypatch):
    # A run that waits is launched about once a minute; the checksums would read the whole backup each time.
    task, the_spec, head = migrating(repos, revision_files("0002_x"))
    asked, problems = [], backup_manifest.problems
    monkeypatch.setattr(backup_manifest, "problems",
                        lambda *args, **kwargs: asked.append(kwargs) or problems(*args, **kwargs))
    assert goes_on(repos, the_spec) and asked == [{"hashes": False}]


@pytest.mark.parametrize("age_h", [7, 31])
def test_a_revert_that_deletes_revision_files_deploys(repos, monkeypatch, age_h):
    # The live main is at the revisions a revert takes back, one of them a data revision, all of them applied.
    gone = {**revision_files("0002_a", "0003_b", "0005_ix_steps_idempotency_key"),
            **revision_files("0004_d", kind="data")}
    write(repos.live, {**WRAPPER, **gone})
    repos.old = commit(repos.live, "the revisions")
    head = repos.change({"app/a.py": "A = 0\n"}, deletes=list(gone))
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    deploy.queue(main_spec(head))
    # Neither the window nor a backup's age holds it back: its step finds the database ahead and writes nothing.
    at(monkeypatch, 3, 10)
    only_backup(repos, age_h)
    asked, real = [], deploy._git

    def recording(repo, *args, **kwargs):
        asked.append(args)
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(deploy, "_git", recording)
    host = BeforeTheLockHost(repos.live, steps=[(0, step_output("ahead", "0005_ix_steps_idempotency_key"))])
    result = deploy.self_deploy(main_spec(head), host, log=lambda m: None)
    assert result["status"] == "deployed" and git(repos.live, "rev-parse", "main") == head
    assert result["summary"] == (
        f"Deployed {head[:12]} to main. Restarted rmp-api, rmp-worker; health and readiness passed and the canary "
        "passed. rmp_db is at 0005_ix_steps_idempotency_key, which this tree does not have; no revision ran.")
    assert ("hold", deploy.CODE_RELOAD_LOCK, deploy.LOCK_WAIT_SEC) in host.calls
    assert [c[0] for c in host.calls].count("migrate") == 1 and state(deploy.MAIN)["attempt"] == 0
    # No file the range deletes was asked of git at the head.
    assert not [args for args in asked if args[0] == "show"]


def test_the_pre_lock_wait_builds_and_copies_nothing(repos, web_venv, dist):
    files = {"requirements.txt": "x==2\n", "web-stack/backends/requirements.txt": "fastapi==2\n",
             "patch_openclaw.sh": "#!/bin/bash\necho patched\n"}
    task, the_spec, head = migrating(repos, {**files, **revision_files("0002_x")})
    only_backup(repos, 31)
    assert waits_for(repos, the_spec).startswith("the head adds or edits revision files, which need a backup")
    assert repos.venv_runs == [] and not (deploy.RUNS_DIR / task / "lock").exists()
    assert not deploy._web_venv_copy(task).exists() and not deploy._dist_copy(task).exists()
    # Past the wait the same launch builds the head's venv and copies both.
    only_backup(repos, 1)
    host = FakeHost(repos.live, busy=[1])
    assert deploy.self_deploy(the_spec, host, log=lambda m: None) is None
    assert [c[0] for c in host.calls].count("build_venv") == 1 and repos.venv_runs
    assert deploy._web_venv_copy(task).is_dir() and deploy._dist_copy(task).is_dir()


VERSIONS = "app/db/migrations/versions"
# What an approved change may not touch, by what it does to it (path, text; None: deleted).
SCHEMA_CHANGES = {
    "an added revision": (f"{VERSIONS}/0006_x.py", 'KIND = "schema"\n'),
    "an edited revision": (f"{VERSIONS}/0002_a.py", 'KIND = "data"\n'),
    "a deleted revision": (f"{VERSIONS}/0002_a.py", None),
    "a revision whose name git quotes": (f"{VERSIONS}/0006_\u00e9.py", 'KIND = "schema"\n'),
    "the environment": ("app/db/migrations/env.py", "# edited\n"),
    "the fingerprints": ("app/db/migrations/head.json", "{}\n"),
    "the wrapper": ("app/db/migrate.py", "# edited\n"),
    "the kind's reader": ("app/db/revision_kind.py", "# edited\n"),
    "the fingerprint's tool": ("app/db/fingerprint.py", "# edited\n"),
    "the fingerprint's query": ("app/db/fingerprint.sql", "-- edited\n"),
}


@pytest.mark.parametrize("change", SCHEMA_CHANGES)
def test_a_reviewed_change_that_adds_a_revision_is_blocked_before_it_lands(repos, change):
    path, text = SCHEMA_CHANGES[change]
    write(repos.live, {**WRAPPER, **revision_files("0002_a")})
    repos.old = commit(repos.live, "a revision")
    git(repos.live, "push", "-q", "origin", "main")
    edited, deleted = ({path: text}, []) if text else ({}, [path])
    head = repos.change({"app/coding/x.py": "X = 1\n", **edited}, deletes=deleted)
    the_spec = reviewed(repos, head=head)
    deploy.queue(the_spec)
    # A try before may have merged it, so even the look-up of that merge would come first.
    deploy.write_json(deploy.state_file("t1"), {**state(), "attempt": 1})
    host = FakeHost(repos.live)
    result = deploy.self_deploy(the_spec, host, log=lambda m: None)
    assert result == {"status": "blocked", "summary": (
        f"The approved change touches the schema's revisions or the tools that apply and judge them ({path}); schema "
        "changes ship as a pull request through the programme's queue (docs/runbooks/schema-migrations.md), so nothing "
        "was deployed; main is unchanged.")}
    assert not [c for c in host.calls if c[0] in ("merged_pull", "land", "systemctl", "migrate")]
    assert git(repos.live, "rev-parse", "main") == repos.old == git(repos.origin, "rev-parse", "main")
    # The same commit on GitHub's main is not blocked: the programme merged it.
    git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
    deploy.queue(main_spec(head))
    assert deploy.self_deploy(main_spec(head), FakeHost(repos.live), log=lambda m: None)["status"] == "deployed"


def test_a_reviewed_change_whose_file_becomes_a_link_or_that_touches_two_files_is_blocked(repos):
    write(repos.live, {**WRAPPER, **revision_files("0002_a", "0003_b")})
    repos.old = commit(repos.live, "two revisions")
    git(repos.live, "push", "-q", "origin", "main")
    clone = repos.tmp / "linked"
    git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(clone))
    (clone / VERSIONS / "0002_a.py").unlink()
    (clone / VERSIONS / "0002_a.py").symlink_to("0003_b.py")
    write(clone, {"app/db/migrate.py": "# edited\n"})
    head = commit(clone, "a link")
    git(repos.live, "fetch", "-q", str(clone), f"+{head}:refs/aura/t1")
    assert ("T", f"{VERSIONS}/0002_a.py") in deploy.changes(repos.live, repos.old, head)
    result = deploy.self_deploy(reviewed(repos, head=head), FakeHost(repos.live), log=lambda m: None)
    assert result["status"] == "blocked" and f"(app/db/migrate.py, {VERSIONS}/0002_a.py)" in result["summary"]


def squashed_with_a_revision(repos, head):
    """The approved change ``head`` squashed onto a GitHub main that holds a revision the live main lacks, and a
    commit before it: the merge commit, in the live repo, and a host whose land makes it."""
    github = repos.tmp / "github"
    git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(github))
    write(github, {"docs/other.md": "another pull request\n"})
    commit(github, "Another pull request")
    write(github, {**WRAPPER, **revision_files("0002_x")})
    commit(github, "The programme's pull request")
    git(github, "push", "-q", "origin", "HEAD:refs/heads/main")
    write(github, {"app/coding/x.py": "X = 1\n"})
    merge = commit(github, "The approved change (#7)")
    git(github, "push", "-q", str(repos.live), f"{merge}:refs/aura/squash")

    class SquashingHost(FakeHost):
        down = None

        def land(self, commit, branch, title, body, method):
            self.calls.append(("land", branch, method))
            git(self.live, "push", "-q", "origin", f"{merge}:refs/heads/main")
            return {"status": "merged", "pr": {"number": 7, "url": "https://github.com/x/y/pull/7"}, "merge": merge}

        def fetch_main(self):
            if self.down == "fetch_main":
                raise RuntimeError("git fetch failed: Could not resolve host: github.com")
            return super().fetch_main()

        def wait_check(self, sha):
            if self.down == "wait_check":
                raise RuntimeError("GET check-runs failed: 502 Bad Gateway")
            return super().wait_check(sha)

    return merge, SquashingHost(repos.live)


def test_only_the_approved_range_is_judged_not_what_its_merge_carries(repos):
    head = repos.change({"app/coding/x.py": "X = 1\n"})
    merge, host = squashed_with_a_revision(repos, head)
    the_spec = reviewed(repos, head=head)
    deploy.queue(the_spec)
    # It lands; the merge commit, which is what ships, then waits for the revision it carries like any head would.
    name = only_backup(repos, 31)
    assert deploy.self_deploy(the_spec, host, log=lambda m: None) is None
    assert state()["phase"] == "landed" and state()["waiting"] == backup_reason(
        f"the newest under {repos.backups} is {name}, 31.0 h old")
    only_backup(repos, 1)
    assert deploy.self_deploy(the_spec, host, log=lambda m: None)["status"] == "deployed"
    assert git(repos.live, "rev-parse", "main") == merge and [c[0] for c in host.calls].count("land") == 1


@pytest.mark.parametrize("source, down", [("github", "fetch_main"), ("reviewed", "fetch_main"),
                                          ("reviewed", "wait_check")])
def test_a_run_that_waits_before_the_lock_asks_github_nothing(repos, monkeypatch, source, down):
    unit, seen = deploy_unit(monkeypatch)
    approved = repos.change({"app/coding/x.py": "X = 1\n"})
    head, host = squashed_with_a_revision(repos, approved)
    task, the_spec, phase = "t1", reviewed(repos, head=approved), "landed"
    if source == "github":
        git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
        task, the_spec, phase = deploy.MAIN, main_spec(head), "queued"
    deploy.queue(the_spec)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    path = str(deploy.spec_file(task))
    name = only_backup(repos, 31)
    waited = backup_reason(f"the newest under {repos.backups} is {name}, 31.0 h old")
    assert unit.main(path) == 0 and (state(task)["phase"], state(task)["waiting"]) == (phase, waited)

    # GitHub is down for the next three launches, which would have been three attempts, the last of them its end.
    host.down, host.calls = down, []
    for _ in range(3):
        assert unit.main(path) == 0
        assert (state(task)["phase"], state(task)["attempt"], state(task)["waiting"]) == (phase, 0, waited)
    assert host.calls == [] and seen.added == []
    # Once the wait is over the launch goes on to GitHub, whose error counts as it always did.
    only_backup(repos, 1)
    assert unit.main(path) == 1 and state(task)["attempt"] == 1 and state(task)["waiting"] is None
    host.down = None
    assert unit.main(path) == 0 and git(repos.live, "rev-parse", "main") == head


def test_a_waiting_run_whose_live_main_moved_ends_at_its_next_launch(repos):
    approved = repos.change({"app/coding/x.py": "X = 1\n"})
    merge, host = squashed_with_a_revision(repos, approved)
    the_spec = reviewed(repos, head=approved)
    deploy.queue(the_spec)
    deploy.queue(main_spec(merge))
    only_backup(repos, 31)
    assert deploy.self_deploy(the_spec, host, log=lambda m: None) is None
    assert deploy.self_deploy(main_spec(merge), host, log=lambda m: None) is None
    assert state()["waiting"].startswith("the head adds or edits")
    assert state(deploy.MAIN)["waiting"] == state()["waiting"]

    def reviewed_run_fails():
        result = deploy.self_deploy(the_spec, host, log=lambda m: None)
        assert result["status"] == "failed" and result["summary"].startswith("main moved while the deploy waited")

    # The live main went part of the way to the merge, which still brings the revision: the reviewed run ends all the
    # same, and GitHub's main waits on.
    git(repos.live, "merge", "-q", "--ff-only", f"{merge}~2")
    reviewed_run_fails()
    assert deploy.self_deploy(main_spec(merge), host, log=lambda m: None) is None
    # A manual ship made the head live: neither run waits on for a backup it does not need.
    git(repos.live, "merge", "-q", "--ff-only", merge)
    assert deploy.self_deploy(main_spec(merge), host, log=lambda m: None)["status"] == "unchanged"
    reviewed_run_fails()
    # A live main beyond GitHub's is blocked, not waited on.
    git(repos.live, "reset", "-q", "--hard", repos.old)
    write(repos.live, {"docs/d.md": "a commit GitHub's main lacks\n"})
    commit(repos.live, "by hand")
    result = deploy.self_deploy(main_spec(merge), host, log=lambda m: None)
    assert result["status"] == "blocked" and "has commits GitHub's main lacks" in result["summary"]


def test_a_waiting_run_whose_head_the_live_repo_lacks_fetches_it(repos):
    # Its next launch, after the live repo lost the commit, takes the ordinary way: it fetches, then waits as before.
    clone = repos.tmp / "github"
    git(repos.tmp, "clone", "-q", "-b", "main", str(repos.origin), str(clone))
    write(clone, {**WRAPPER, **revision_files("0002_x")})
    head = commit(clone, "a revision")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    deploy.queue(main_spec(head))
    deploy.write_json(deploy.state_file(deploy.MAIN), {**state(deploy.MAIN), "waiting": "a backup"})
    with pytest.raises(subprocess.CalledProcessError):
        git(repos.live, "cat-file", "-e", head)
    name = only_backup(repos, 31)
    assert deploy.self_deploy(main_spec(head), FakeHost(repos.live), log=lambda m: None) is None
    assert git(repos.live, "cat-file", "-t", head) == "commit"
    assert state(deploy.MAIN)["waiting"] == backup_reason(f"the newest under {repos.backups} is {name}, 31.0 h old")


def test_aborting_a_waiting_reviewed_run_lets_the_revert_of_its_revision_start(repos, monkeypatch, systemd_run):
    # The runbook's way out when no good backup can be made: the launcher starts reviewed runs before GitHub's main.
    unit, seen = deploy_unit(monkeypatch)
    approved = repos.change({"app/coding/x.py": "X = 1\n"})
    merge, host = squashed_with_a_revision(repos, approved)
    monkeypatch.setattr(deploy, "Host", lambda: host)
    deploy.queue(reviewed(repos, head=approved))
    only_backup(repos, 31)

    def launch():
        started = deploy.next_deploy(host)
        assert unit.main(str(deploy.spec_file(started.removeprefix("aura-deploy-")))) == 0
        return started

    assert launch() == "aura-deploy-t1" and (state()["phase"], bool(state()["waiting"])) == ("landed", True)
    github = repos.tmp / "github"
    write(github, {}, deletes=list(revision_files("0002_x")))
    revert = commit(github, "Revert the programme's pull request")
    git(github, "push", "-q", "origin", "HEAD:refs/heads/main")
    deploy.queue(main_spec(revert))
    assert [launch(), launch()] == ["aura-deploy-t1"] * 2 and state()["waiting"]
    assert deploy.abort_run("t1").startswith("Aborted the deploy of t1 in phase landed")
    assert launch() == "aura-deploy-main" and git(repos.live, "rev-parse", "main") == revert


def test_the_pre_lock_margin_covers_the_time_to_the_step():
    # The latest a step can start after its unit did, which is after the check: past the reserve no change starts.
    latest_h = (deploy.DEPLOY_UNIT_MAX_SEC - deploy.APPLY_RESERVE_SEC + deploy.CANARY_LOCK_WAIT_SEC) / 3600
    assert deploy.BACKUP_PRECHECK_MAX_AGE_H + latest_h < migrate.BACKUP_MAX_AGE_H
    assert deploy.DATA_PRECHECK_MAX_AGE_H + latest_h < migrate.DATA_BACKUP_MAX_AGE_H
    assert deploy.BACKUP_WINDOW_UTC == migrate.BACKUP_WINDOW_UTC and deploy.MIGRATE_NOT_NOW == migrate.NOT_NOW


A_TO_B = (0, step_output("behind", "0001_baseline", "0002_x"))
AT_B = (0, step_output("at_head", "0002_x"))
MOVED_NOTE = " rmp_db moved from 0001_baseline to 0002_x during this run and stays there (ordering rule 17)."
MOVED_BEFORE_THE_SWITCH = " rmp_db moved from 0001_baseline to 0002_x before the switch (1 revision, 0.1 s)."


def test_the_result_and_summary_carry_the_schema_move(repos):
    task, the_spec, head = migrating(repos, revision_files("0002_x", "0003_y"))
    steps = [(0, step_output("behind", "0001_baseline", "0002_x", "0003_y", drift=["+ extension vector (allowed)"]))]
    result = deploy.self_deploy(the_spec, FakeHost(repos.live, steps=steps), log=lambda m: None)
    assert result["status"] == "deployed" and result["summary"] == (
        f"Deployed {head[:12]} to main. Restarted rmp-api, rmp-worker; health and readiness passed and the canary "
        "passed. rmp_db moved from 0001_baseline to 0003_y before the switch (2 revisions, 0.2 s).")
    assert result["schema"] == {
        "state": "behind", "from": "0001_baseline", "to": "0003_y", "applied": [["0002_x", 0.1], ["0003_y", 0.1]],
        "drift": ["+ extension vector (allowed)"], "error": None}
    # A step at head has nothing to say, and its result says where rmp_db is.
    deploy.state_file(task).unlink()
    repos.old = head
    later = repos.change({"app/a.py": "A = 3\n"}, on=head)
    git(repos.live, "push", "-q", "origin", f"{later}:refs/heads/main")
    deploy.queue(main_spec(later))
    result = deploy.self_deploy(main_spec(later), FakeHost(repos.live, steps=[AT_B]), log=lambda m: None)
    assert "rmp_db" not in result["summary"] and result["schema"]["to"] == result["schema"]["from"] == "0002_x"


def test_a_deployed_result_names_drift_that_is_not_allowed(repos):
    task, the_spec, head = migrating(repos)
    allowed, drift = "+ extension vector (allowed)", ["- index ix_a on events", "+ column tasks.note text"]
    results = []
    for lines in ([allowed], [allowed, *drift], drift[:1]):
        git(repos.live, "reset", "-q", "--hard", repos.old)
        deploy.state_file(task).unlink()
        deploy.queue(the_spec)
        steps = [(0, step_output("at_head", "0001_baseline", drift=lines))]
        results.append(deploy.self_deploy(the_spec, FakeHost(repos.live, steps=steps), log=lambda m: None)["summary"])
    assert results[0].endswith("the canary passed.")
    assert results[1].endswith("the canary passed. rmp_db differs from the head's head.json in 2 ways (the migrate: "
                               "drift: lines in deploy.log).")
    assert results[2].endswith(" rmp_db differs from the head's head.json in 1 way (the migrate: drift: lines in "
                               "deploy.log).")


def test_the_third_failed_step_ends_the_run_failed_with_its_error(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    failed = (1, step_output("behind", "0001_baseline", error=LOCK_TIMEOUT))
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, steps=[failed]))
    assert [unit.main(str(deploy.spec_file(task))) for _ in range(3)] == [1, 1, 1]
    result = result_of(task)
    assert result["status"] == "failed" and result["summary"] == (
        "The deploy failed 3 times before changing the code (last: the migration step failed (exit 1): "
        f"{LOCK_TIMEOUT}); main is unchanged.")
    [(note, incident)] = seen.notes
    assert LOCK_TIMEOUT in note and not deploy.state_file(task).exists()
    assert git(repos.live, "rev-parse", "main") == repos.old


def test_a_failure_whose_step_never_ran_says_before_changing_anything(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    monkeypatch.setattr(deploy, "Host", lambda: BlippingHost(repos.live, baselines=[RuntimeError("no server")]))
    assert [unit.main(str(deploy.spec_file(task))) for _ in range(3)] == [1, 1, 1]
    assert result_of(task)["summary"] == (
        "The deploy failed 3 times before changing anything (last: no server); main is unchanged.")


@pytest.mark.parametrize("source", ["github", "reviewed"])
def test_a_failed_step_after_a_committed_revision_names_the_schema_position(repos, monkeypatch, source):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos, source=source)
    # The first launch commits 0002_x before 0003_y fails; the later ones find 0002_x there.
    failed = "0003_y failed: 23503 insert or update violates foreign key constraint"
    steps = [(1, step_output("behind", "0001_baseline", "0002_x", error=failed)),
             (1, step_output("behind", "0002_x", error=failed)), (1, step_output("behind", "0002_x", error=failed))]
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, steps=[steps.pop(0)]))
    assert [unit.main(str(deploy.spec_file(task))) for _ in range(3)] == [1, 1, 1]
    landed = "" if source == "github" else " GitHub's main has the change; it goes live with GitHub's main."
    assert result_of(task)["summary"] == (
        f"The deploy failed 3 times before changing the code (last: the migration step failed (exit 1): {failed}); "
        f"main is unchanged. rmp_db moved from 0001_baseline to 0002_x before the failure.{landed}")


def test_a_rollback_after_the_step_says_where_rmp_db_stays(repos):
    task, the_spec, head = migrating(repos, revision_files("0002_x"))
    failed = {"failure": "CANARY FAIL: task failed", "canary": None}
    result = deploy.self_deploy(the_spec, FakeHost(repos.live, checks=[failed], steps=[A_TO_B]), log=lambda m: None)
    assert result["status"] == "rolled_back" and result["schema"]["to"] == "0002_x"
    assert result["summary"].endswith(
        " rmp_db stays at 0002_x, ahead of the reverted code (ordering rule 17); no PR that adds a revision merges "
        "until the one that re-lands 0002_x's revision files (rule 46).")
    # A rollback whose step moved nothing says nothing of it.
    deploy.state_file(task).unlink()
    git(repos.live, "reset", "-q", "--hard", repos.old)
    git(repos.live, "push", "-q", "--force", "origin", f"{head}:refs/heads/main")
    deploy.queue(the_spec)
    result = deploy.self_deploy(the_spec, FakeHost(repos.live, checks=[failed], steps=[AT_B]), log=lambda m: None)
    assert result["status"] == "rolled_back" and "rmp_db" not in result["summary"]


def test_the_schema_move_survives_a_relaunch(repos):
    task, the_spec, head = migrating(repos, revision_files("0002_x"))
    # Launch 1's step moves rmp_db, then the count after the API stopped finds a task; launch 2's step is at head.
    assert deploy.self_deploy(the_spec, FakeHost(repos.live, busy=[0, 1], steps=[A_TO_B]), log=lambda m: None) is None
    assert (state(task)["phase"], state(task)["attempt"], state(task)["schema"]["to"]) == ("queued", 0, "0002_x")
    result = deploy.self_deploy(the_spec, FakeHost(repos.live, steps=[AT_B]), log=lambda m: None)
    assert result["status"] == "deployed" and result["summary"].endswith(MOVED_BEFORE_THE_SWITCH)
    assert result["schema"] == {"state": "at_head", "from": "0001_baseline", "to": "0002_x",
                                "applied": [["0002_x", 0.1]], "drift": [], "error": None}


def moved_and_sent_back(repos, source="github"):
    """A run whose launch 1 moved rmp_db and was then sent back by the count after the API stopped: its task, spec
    and head."""
    task, the_spec, head = migrating(repos, source=source)
    assert deploy.self_deploy(the_spec, FakeHost(repos.live, busy=[0, 1], steps=[A_TO_B]), log=lambda m: None) is None
    return task, the_spec, head


BLOCKED_AFTER_A_MOVE = {
    "a hand edit": ("github", "blocked", "was edited by hand"),
    "a replay": ("github", "blocked", "cannot replay running workflow(s) workflow-b"),
    "CI on the merge": ("reviewed", "blocked", "is failure, so nothing was deployed here"),
    "a moved live main": ("reviewed", "failed", "main moved while the deploy waited"),
    "a manual ship": ("github", "unchanged", "is already live"),
}


@pytest.mark.parametrize("ending", BLOCKED_AFTER_A_MOVE)
def test_a_blocked_result_after_a_moved_step_names_the_move(repos, ending):
    source, status, words = BLOCKED_AFTER_A_MOVE[ending]
    task, the_spec, head = moved_and_sent_back(repos, source)
    host = FakeHost(repos.live)
    if ending == "a hand edit":
        # Made while the baseline runs, so that the check under the lock finds it.
        host.readiness_report = lambda: write(repos.mirror["plugins/"], {"p/index.js": "by hand\n"}) or {}
    elif ending == "a replay":
        host.replays = [{"replayed": [], "failed": {"workflow-b": NONDETERMINISM}, "unregistered": {}},
                        {"replayed": ["workflow-b"], "failed": {}}]
    elif ending == "CI on the merge":
        host.ci = {head: "failure"}
    elif ending == "a moved live main":
        write(repos.live, {"docs/d.md": "another deploy\n"})
        commit(repos.live, "another deploy")
    else:
        git(repos.live, "merge", "-q", "--ff-only", head)
    result = deploy.self_deploy(the_spec, host, log=lambda m: None)
    assert result["status"] == status and words in result["summary"] and result["summary"].endswith(MOVED_NOTE)
    assert result["summary"].count("rmp_db") == 1 and "schema" not in result


def test_a_deployed_or_rolled_back_result_names_the_move_once(repos):
    task, the_spec, head = moved_and_sent_back(repos)
    failed = {"failure": "CANARY FAIL: task failed", "canary": None}
    for checks, status in ([failed], "rolled_back"), ([], "deployed"):
        result = deploy.self_deploy(the_spec, FakeHost(repos.live, checks=checks, steps=[AT_B]), log=lambda m: None)
        assert result["status"] == status and MOVED_NOTE not in result["summary"]
        assert len(re.findall("rmp_db (?:moved|stays)", result["summary"])) == 1
        # The revert is on GitHub's main now; the next run starts from the live main as it was, at the same head.
        git(repos.live, "reset", "-q", "--hard", repos.old)
        git(repos.live, "push", "-q", "--force", "origin", f"{head}:refs/heads/main")
        deploy.write_json(deploy.state_file(task), {**state(task), "phase": "queued"})


@pytest.mark.parametrize("known", ["schema", "migrate.out"])
@pytest.mark.parametrize("ending", ["dead before the change", "stuck", "aborted", "a live main it did not make"])
def test_every_ending_of_a_moved_run_names_the_move(repos, systemd_run, ending, known):
    task, the_spec, head = migrating(repos)
    if known == "schema":
        deploy.write_json(deploy.state_file(task), {**state(task), "schema": deploy._fold(None, A_TO_B[1])})
    else:
        write(deploy.RUNS_DIR / task, {"migrate.out": step_output("behind", "0001_baseline", "0002_x", result=False)})
    if ending in ("stuck", "a live main it did not make"):
        deploy.write_json(deploy.state_file(task), {**state(task), "phase": "merged", "old": repos.old, "head": head,
                                                    "affected": [], "baseline": []})
    if ending == "aborted":
        assert deploy.abort_run(task).startswith("Aborted the deploy of main in phase queued")
        result = result_of(task)
    elif ending == "a live main it did not make":
        result = deploy.self_deploy(the_spec, FakeHost(repos.live), log=lambda m: None)
        assert "which this deploy did not make" in result["summary"]
    else:
        launched(task, 3, **({"escapes": 3} if ending == "stuck" else {"started": 0}))
        [(_, _, result)] = deploy.end_dead_runs(FakeHost(repos.live))
    assert result["status"] == ("stuck" if ending == "stuck" else "failed")
    assert result["summary"].endswith(MOVED_NOTE) and result["summary"].count("rmp_db") == 1


@pytest.mark.parametrize("known", ["file", "state"])
def test_a_replaced_queued_run_keeps_the_schema_move(repos, known):
    task, the_spec, head = moved_and_sent_back(repos)
    if known == "file":
        # Launch 1 died without a word instead: the move is in its step's output alone.
        deploy.write_json(deploy.state_file(task), {**state(task), "schema": None})
    else:
        # Launch 2's step found rmp_db at head and rewrote the file: the move is in the state alone.
        assert deploy.self_deploy(the_spec, FakeHost(repos.live, busy=[0, 1], steps=[AT_B]), log=lambda m: None) is None
        assert deploy.migrate_out(task).read_text() == AT_B[1]
    deploy.write_json(deploy.state_file(task), {**state(task), "attempt": 1, "waiting": "a backup"})
    replaced, printed = state(task), deploy.migrate_out(task).read_text()
    later = repos.change({"app/a.py": "A = 3\n"}, on=head)
    git(repos.live, "push", "-q", "origin", f"{later}:refs/heads/main")
    deploy.queue(main_spec(later))
    # The replacing run starts at that position, and with nothing else of the replaced one's.
    now = state(task)
    assert deploy.migrate_out(task).read_text() == printed and now.get("schema") == replaced.get("schema")
    assert (now["attempt"], now["launches"]) == (0, 0) and "waiting" not in now
    result = deploy.self_deploy(main_spec(later), FakeHost(repos.live, steps=[AT_B]), log=lambda m: None)
    assert result["status"] == "deployed" and result["summary"].endswith(MOVED_BEFORE_THE_SWITCH)

    # That run ended with a result, which named the move: the next one starts from nothing.
    deploy.state_file(task).unlink()
    assert deploy.migrate_out(task).exists()
    deploy.queue(main_spec(repos.change({"app/a.py": "A = 4\n"}, on=later)))
    assert not deploy.migrate_out(task).exists() and "schema" not in state(task)


def test_a_moved_run_replaced_by_its_revert_names_both(repos):
    # The head that moved rmp_db was reverted on GitHub before it went live: the new tree does not have the revision.
    task, the_spec, head = moved_and_sent_back(repos)
    later = repos.change({"app/a.py": "A = 3\n"}, on=head)
    git(repos.live, "push", "-q", "origin", f"{later}:refs/heads/main")
    deploy.queue(main_spec(later))
    steps = [(0, step_output("ahead", "0002_x", drift=["+ column tasks.note text"]))]
    result = deploy.self_deploy(main_spec(later), FakeHost(repos.live, steps=steps), log=lambda m: None)
    assert result["summary"].endswith(
        " rmp_db moved from 0001_baseline to 0002_x before the switch (1 revision, 0.1 s); this tree does not have "
        "0002_x. rmp_db differs from the head's head.json in 1 way (the migrate: drift: lines in deploy.log).")


def test_a_null_from_or_to_never_replaces_a_known_position(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    # The wrapper's whole output when it fails before its state line: an error and a result that knows no revision.
    refused = "migrate: could not connect\nmigrate-result: " + json.dumps(
        {"state": None, "from": None, "to": None, "applied": [], "drift": [], "error": "could not connect"}) + "\n"
    moved = step_output("behind", "0001_baseline", "0002_x", error="0003_y failed: no")
    steps = [(1, refused), (1, moved), (1, refused)]
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, steps=[steps.pop(0)]))
    positions = []
    for _ in range(2):
        assert unit.main(str(deploy.spec_file(task))) == 1
        positions.append((state(task)["schema"]["from"], state(task)["schema"]["to"]))
    assert positions == [(None, None), ("0001_baseline", "0002_x")]
    # Launch 3 fails before its state line too: the position is kept, on disk and in the last failure's summary.
    kept = []
    record_attempt = deploy.record_attempt
    monkeypatch.setattr(deploy, "record_attempt", lambda task_id, error: kept.append(state(task)["schema"])
                        or record_attempt(task_id, error))
    assert unit.main(str(deploy.spec_file(task))) == 1
    assert [(schema["from"], schema["to"], schema["error"]) for schema in kept] == [
        ("0001_baseline", "0002_x", "could not connect")]
    assert result_of(task)["summary"] == (
        "The deploy failed 3 times before changing the code (last: the migration step failed (exit 1): could not "
        "connect); main is unchanged. rmp_db moved from 0001_baseline to 0002_x before the failure.")


ODD_FILES = {
    "cut off": 'migrate-result: {"state": "behind", "from": "0001_base',
    "another shape": 'migrate-result: {"state": "behind", "from": ["0001_baseline"], "to": "0002_x", "drift": []}\n',
}


@pytest.mark.parametrize("odd", ODD_FILES)
def test_a_malformed_result_line_never_stops_an_ending(repos, monkeypatch, systemd_run, caplog, capsys, odd):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos)
    printed = step_output("behind", "0001_baseline", "0002_x", result=False) + ODD_FILES[odd]
    ignored = "ignored a result line of the migration step that does not read: " + ODD_FILES[odd].strip()[:100]
    # The step itself, and the third failure that ends the run.
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live, steps=[(1, printed)]))
    assert unit.main(str(deploy.spec_file(task))) == 1
    assert (state(task)["schema"]["from"], state(task)["schema"]["to"]) == ("0001_baseline", "0002_x")
    assert capsys.readouterr().out.count(ignored) == 1
    assert [unit.main(str(deploy.spec_file(task))) for _ in range(2)] == [1, 1]
    assert result_of(task)["summary"].endswith(" rmp_db moved from 0001_baseline to 0002_x before the failure.")
    # The endings outside the unit, from the file alone.
    for ending in ("dead", "aborted"):
        deploy.queue({**the_spec, "head": repos.old})
        write(deploy.RUNS_DIR / task, {"migrate.out": printed})
        caplog.clear()
        if ending == "dead":
            launched(task, 3, started=0)
            assert len(deploy.end_dead_runs(FakeHost(repos.live))) == 1
        else:
            assert deploy.abort_run(task).startswith("Aborted the deploy of main")
        assert result_of(task)["summary"].endswith(MOVED_NOTE)
        said = [record.getMessage() for record in caplog.records]
        assert [line for line in said if "migration step" in line] == [ignored]


def test_a_directory_in_place_of_the_steps_output_stops_no_ending(repos, monkeypatch, systemd_run, caplog):
    unit, seen = deploy_unit(monkeypatch)
    monkeypatch.setattr(deploy, "Host", lambda: FakeHost(repos.live))
    task, the_spec, head = migrating(repos)
    unchanged = {"dead": "main is unchanged.", "aborted": "Aborted by hand; nothing was deployed; main is unchanged."}
    for ending in ("failed", "dead", "aborted"):
        # queue() cannot remove it either, and goes on.
        deploy.migrate_out(task).mkdir(exist_ok=True)
        deploy.queue({**the_spec, "head": repos.old if ending != "failed" else head})
        if ending == "failed":
            # The step cannot write its output there: an error before the change that names the path.
            assert [unit.main(str(deploy.spec_file(task))) for _ in range(3)] == [1, 1, 1]
            summary = result_of(task)["summary"]
            assert str(deploy.migrate_out(task)) in summary and summary.endswith("main is unchanged.")
            continue
        if ending == "dead":
            launched(task, 3, started=0)
            assert len(deploy.end_dead_runs(FakeHost(repos.live))) == 1
        else:
            assert deploy.abort_run(task).startswith("Aborted the deploy of main")
        assert result_of(task)["summary"].endswith(unchanged[ending])
    assert git(repos.live, "rev-parse", "main") == repos.old
    assert [record for record in caplog.records if str(deploy.migrate_out(task)) in record.getMessage()]


@pytest.mark.parametrize("source", ["github", "reviewed"])
def test_a_postponed_run_after_the_step_names_the_schema_move(repos, monkeypatch, source):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = moved_and_sent_back(repos, source)
    assert state(task)["phase"] == {"github": "queued", "reviewed": "landed"}[source]
    assert unit.main(str(deploy.spec_file(task)), postpone=True) == 1
    result = result_of(task)
    assert result["status"] == "postponed" and result["summary"].endswith(
        {"github": "main is unchanged.", "reviewed": "once Aura is idle."}[source] + MOVED_NOTE)
    assert "While Aura was idle" not in result["summary"]


def test_a_postponed_run_names_what_it_waited_for(repos, monkeypatch):
    unit, seen = deploy_unit(monkeypatch)
    task, the_spec, head = migrating(repos, revision_files("0002_d", kind="data"))
    name = only_backup(repos, 7)
    waited = waits_for(repos, the_spec)
    assert waited == data_reason("0002_d", f"the newest under {repos.backups} is {name}, 7.0 h old")
    assert unit.main(str(deploy.spec_file(task)), postpone=True) == 1
    [(note, incident)] = seen.notes
    assert result_of(task)["summary"] == (
        "Aura was still busy 2 hours after this deploy was queued, so nothing was deployed; main is unchanged. While "
        f"Aura was idle, the deploy was waiting for: {waited}.") and waited in note
    # A run whose last launch passed the check waited for Aura alone.
    deploy.queue(the_spec)
    assert waits_for(repos, the_spec) == waited
    only_backup(repos, 1)
    assert goes_on(repos, the_spec)
    assert unit.main(str(deploy.spec_file(task)), postpone=True) == 1
    assert result_of(task)["summary"].endswith("so nothing was deployed; main is unchanged.")


HEAD_REVISION = ScriptDirectory(str(ROOT / "app" / "db" / "migrations")).get_current_head()


class RealStepHost(FakeHost):
    """Its migration step is the host's own: the head's wrapper in a process of its own."""

    migrate = deploy.Host.migrate


@pytest.fixture
def real_step(repos, pg_server, pg_database, monkeypatch):
    """The migration step for real, in the deploy unit: this repository's wrapper, on main of the test repository,
    run by this interpreter on a database of its own, which is at the head's revision. ``ships`` queues a change of
    GitHub's main, ``launch`` runs the unit on it, and ``live`` reads the database's revision and the test revisions'
    columns. The wrapper's copy is pinned at NOON, as the deploy's clock is, and to the test database's name: the live
    one's is a name no test server uses."""
    unit, seen = deploy_unit(monkeypatch)
    app = {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8") for path in (ROOT / "app").rglob("*")
           if path.is_file() and "__pycache__" not in path.parts}
    for line, pinned in (('LIVE_DATABASE = "rmp_db"', f'LIVE_DATABASE = "{pg_database.name}"'),
                         ("return datetime.now(timezone.utc)", f'return datetime.fromisoformat("{NOON.isoformat()}")')):
        assert app["app/db/migrate.py"].count(line) == 1
        app["app/db/migrate.py"] = app["app/db/migrate.py"].replace(line, pinned)
    write(repos.live, app)
    commit(repos.live, "the application")
    git(repos.live, "push", "-q", "origin", "main")
    shutil.rmtree(repos.link)
    repos.link.symlink_to(sys.prefix)
    assert migrate.run(pg_database.url, allow_empty=True, log=lambda line: None) == 0
    monkeypatch.setenv("DATABASE_URL", pg_database.async_url)
    monkeypatch.setattr(deploy, "Host", lambda: RealStepHost(repos.live))

    def ships(files, deletes=()):
        head = repos.change(files, deletes)
        git(repos.live, "push", "-q", "origin", f"{head}:refs/heads/main")
        deploy.queue(main_spec(head))

    def live():
        with closing(pg_server.connect(pg_database.name)) as conn, conn.cursor() as cur:
            cur.execute("SELECT version_num FROM alembic_version")
            [(revision,)] = cur.fetchall()
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'tasks' "
                        "AND column_name LIKE 'c900%' ORDER BY 1")
            return revision, [name for name, in cur.fetchall()]

    return SimpleNamespace(ships=ships, live=live, launch=lambda: unit.main(str(deploy.spec_file(deploy.MAIN))))


def real_revision(revision, parent, first=""):
    """The file of a revision that runs ``first``, then adds the column c<revision> to tasks."""
    return {f"{VERSIONS}/{revision}.py": f'''"""A revision of the test's own."""
import os
import signal
import time

import sqlalchemy as sa
from alembic import op

revision = "{revision}"
down_revision = "{parent}"
KIND = "schema"


def upgrade():
    {first}op.add_column("tasks", sa.Column("c{revision}", sa.Integer()))
'''}


def test_a_real_step_brings_a_real_database_to_the_heads_schema(real_step, capsys):
    # At head the wrapper writes nothing, and the deploy has nothing to say of it.
    real_step.ships({"app/a.py": "A = 2\n"})
    assert real_step.launch() == 0
    out, result = capsys.readouterr().out, result_of(deploy.MAIN)
    assert result["schema"] == {"state": "at_head", "from": HEAD_REVISION, "to": HEAD_REVISION, "applied": [],
                                "drift": [], "error": None} and "rmp_db" not in result["summary"]
    for line in (f"migrate: state at_head {HEAD_REVISION}", "migrate: no drift from head.json",
                 "migrate: preflight: newest backup 20261112T110000Z, 1.0 h old, no problems",
                 f"migrate-result: {json.dumps(result['schema'])}"):
        assert f"Z {line}\n" in out

    # A pending revision is written, and the result names the move and the drift from a head.json without it.
    real_step.ships(real_revision("9001_added", HEAD_REVISION))
    assert real_step.launch() == 0
    result = result_of(deploy.MAIN)
    [[_, seconds]] = result["schema"]["applied"]
    assert result["schema"] == {"state": "behind", "from": HEAD_REVISION, "to": "9001_added",
                                "applied": [["9001_added", seconds]],
                                "drift": ["+ column tasks.c9001_added: integer"], "error": None}
    drift = " rmp_db differs from the head's head.json in 1 way (the migrate: drift: lines in deploy.log)."
    assert result["summary"].endswith(f" rmp_db moved from {HEAD_REVISION} to 9001_added before the switch "
                                      f"(1 revision, {seconds:.1f} s).{drift}")
    assert real_step.live() == ("9001_added", ["c9001_added"])

    # Its revert finds the database ahead, and leaves it there.
    real_step.ships({}, deletes=[f"{VERSIONS}/9001_added.py"])
    assert real_step.launch() == 0
    result = result_of(deploy.MAIN)
    assert (result["schema"]["state"], result["schema"]["to"], result["schema"]["applied"]) == ("ahead", "9001_added", [])
    assert result["summary"].endswith(
        f" rmp_db is at 9001_added, which this tree does not have; no revision ran.{drift}")
    assert real_step.live() == ("9001_added", ["c9001_added"])


def test_a_real_step_that_is_killed_is_dead_and_keeps_its_commits(repos, real_step, monkeypatch):
    steps = []

    class Process(subprocess.Popen):
        """Any process; a migration step's is kept in ``steps``."""

        def __init__(self, args, *rest, **options):
            super().__init__(args, *rest, **options)
            if "app.db.migrate" in args:
                steps.append(self)

    def hangs_once(marker, *before):
        """Statements that run ``before`` and hang, the first time only."""
        marker = str(repos.tmp / marker)
        lines = [f"open({marker!r}, 'w').close()", *before, "time.sleep(60)"]
        return "".join([f"if not os.path.exists({marker!r}):\n", *(f"        {line}\n" for line in lines), "    "])

    monkeypatch.setattr(subprocess, "Popen", Process)
    # Each hangs in its own transaction, once the revision before it committed; 9002 has the unit stopped meanwhile.
    real_step.ships({**real_revision("9001_quick", HEAD_REVISION),
                     **real_revision("9002_stopped", "9001_quick",
                                     hangs_once("stopped", "os.kill(os.getppid(), signal.SIGTERM)")),
                     **real_revision("9003_hung", "9002_stopped", hangs_once("hung"))})

    def position():
        run = state(deploy.MAIN)
        return {**{key: run[key] for key in ("phase", "attempt", "last_error")}, "error": run["schema"]["error"],
                "from": run["schema"]["from"], "to": run["schema"]["to"],
                "applied": [revision for revision, _ in run["schema"]["applied"]]}

    started = time.monotonic()
    assert real_step.launch() == 1
    took = time.monotonic() - started
    assert steps[0].returncode == -signal.SIGKILL and position() == {
        "phase": "queued", "attempt": 1, "last_error": "SIGTERM", "error": "the step was interrupted",
        "from": HEAD_REVISION, "to": "9001_quick", "applied": ["9001_quick"]}
    assert real_step.live() == ("9001_quick", ["c9001_quick"])

    # A limit long enough, on a slow host too, to get as far as launch 1 did and commit one revision more.
    limit = math.ceil(3 * took) + 2
    monkeypatch.setattr(deploy, "MIGRATE_TIMEOUT_SEC", limit)
    assert real_step.launch() == 1
    assert steps[1].returncode == -signal.SIGKILL and position() == {
        "phase": "queued", "attempt": 2, "error": f"the step was killed after {limit} s",
        "last_error": f"the migration step was killed after {limit} s; rmp_db at 9002_stopped",
        "from": HEAD_REVISION, "to": "9002_stopped", "applied": ["9001_quick", "9002_stopped"]}
    assert real_step.live() == ("9002_stopped", ["c9001_quick", "c9002_stopped"])

    # Launch 3 writes the rest: neither kill left a lock behind, and the result names the whole move.
    assert real_step.launch() == 0 and steps[2].returncode == 0
    result = result_of(deploy.MAIN)
    assert result["status"] == "deployed" and (
        f" rmp_db moved from {HEAD_REVISION} to 9003_hung before the switch (3 revisions, ") in result["summary"]
    assert (result["schema"]["from"], result["schema"]["to"], result["schema"]["error"]) == (
        HEAD_REVISION, "9003_hung", None)
    assert real_step.live() == ("9003_hung", ["c9001_quick", "c9002_stopped", "c9003_hung"])
