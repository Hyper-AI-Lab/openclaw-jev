"""ops/canary.sh ends on any terminal status of its task: completed is OK, every other terminal status fails at once,
and only a task still active after the last poll times out and is cancelled. Each caller (the timer, the sentinel's
recovery, the deploy) keys its own task, and for the deploy a task that lost the canary slot is inconclusive. One
canary runs at a time: canary.sh and ops/canary_slack_memory.sh share the host canary lock, here a file under tmp_path
(RMP_CANARY_LOCK), which flock takes for real."""
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "canary.sh"
MEMORY_SCRIPT = SCRIPT.with_name("canary_slack_memory.sh")
TASK_ID = "c0ffee00-0000-4000-8000-000000000001"


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _fakes(tmp_path: Path, answer: dict, failing: str = "", inspected: dict = None) -> dict:
    """A root whose venv's python and a curl and sleep first on PATH are fakes, and a canary lock, all under
    ``tmp_path``; the environment that points a canary script at them, each asserted to resolve there first. Every
    GET answers ``answer`` (the task, and the memory canary's context). The skip checks print 0; each call of the venv's
    python is logged in ``python.log``, and one whose code holds ``failing`` exits 1; write_health_canary_result logs
    the call it was given in ``results.log``; the memory canary's transcript inspection answers ``inspected``; the
    sentinel logs whether it could take the canary lock in ``lock.log``, and so does each GET, at which the canary
    holds it."""
    tmp_path.mkdir(exist_ok=True)
    root, lock, held = tmp_path / "rmp", tmp_path / "canary.lock", tmp_path / "lock.log"
    (root / "venv" / "bin").mkdir(parents=True)
    probe = f"flock -n {lock} true && echo \"$WHO free\" >> {held} || echo \"$WHO held\" >> {held}"
    _executable(root / "venv" / "bin" / "python", f"""
printf '%s\\n' "$*" >> {tmp_path / "python.log"}
if [[ -n '{failing}' && "$2" == *'{failing}'* ]]; then
  exit 1
fi
if [[ "$1" == "-m" ]]; then
  WHO=sentinel; {probe}
elif [[ "$2" == *"write_health_canary_result("* ]]; then
  grep -F 'write_health_canary_result(' <<< "$2" >> {tmp_path / "results.log"}
elif [[ "$2" == *"inspect_memory_canary_transcript("* ]]; then
  cat {tmp_path / "inspected.json"}
else
  echo 0
fi
""")
    fakes = tmp_path / "bin"
    fakes.mkdir()
    reply = tmp_path / "task.json"
    reply.write_text(json.dumps(answer))
    (tmp_path / "inspected.json").write_text(json.dumps(inspected or {}))
    # canary.sh asks for the HTTP code after the body; the memory canary reads the body alone.
    _executable(fakes / "curl", f"""
printf '%s\\n' "$*" >> {tmp_path / "curl.log"}
case "$*" in
  *"-X POST"*/cancel*) ;;
  *"-X POST"*"%{{http_code}}"*|*"%{{http_code}}"*"-X POST"*) printf '{{"task_id": "{TASK_ID}"}}\\n200' ;;
  *"-X POST"*) printf '{{"task_id": "{TASK_ID}"}}' ;;
  *) WHO=poll; {probe}; cat {reply} ;;
esac
""")
    _executable(fakes / "sleep", "exit 0\n")
    env = {
        **os.environ,
        "PATH": f"{fakes}:{os.environ['PATH']}",
        "RMP_ROOT": str(root),
        "RMP_API_KEY": "k",
        "RMP_CANARY_LOCK": str(lock),
    }
    # The script must reach only the fakes, never this host's curl, sleep, RMP venv or canary lock.
    assert shutil.which("curl", path=env["PATH"]) == str(fakes / "curl")
    assert shutil.which("sleep", path=env["PATH"]) == str(fakes / "sleep")
    python = Path(env["RMP_ROOT"]) / "venv" / "bin" / "python"
    assert python.is_file() and python.is_relative_to(tmp_path)
    assert Path(env["RMP_CANARY_LOCK"]).is_relative_to(tmp_path)
    return env


def _logged(tmp_path: Path, name: str):
    log = tmp_path / name
    return log.read_text().splitlines() if log.exists() else []


def _run(tmp_path: Path, answer: dict, *, failing: str = "", **variables: str):
    """Run the canary with every GET /tasks/{id} answering ``answer`` (``_fakes``), and ``variables`` added to its
    environment. Returns (exit code, stdout, curl calls, health results written)."""
    env = {**_fakes(tmp_path, answer, failing), "RMP_CANARY_SKIP_SENTINEL": "1", "RMP_CANARY_MAX_POLLS": "3",
           **variables}
    run = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    return run.returncode, run.stdout, _logged(tmp_path, "curl.log"), _logged(tmp_path, "results.log")


def _polls(calls):
    return [c for c in calls if c.endswith(f"/tasks/{TASK_ID}")]


def _cancels(calls):
    return [c for c in calls if "/cancel" in c]


def _result(status, error=""):
    return f"write_health_canary_result(status='{status}', task_id='{TASK_ID}', error='''{error}''')"


def test_canary_ends_on_a_terminal_status(tmp_path):
    code, out, calls, written = _run(tmp_path / "compensated", {"status": "compensated", "terminal": True})
    assert code == 1 and "CANARY FAIL: task compensated" in out
    assert written == [_result("failed", "task compensated")]
    assert len(_polls(calls)) == 1 and _cancels(calls) == []

    code, out, calls, written = _run(tmp_path / "completed", {"status": "completed", "terminal": True})
    assert code == 0 and "CANARY OK" in out
    assert written == [_result("completed")]
    assert _cancels(calls) == []

    code, out, calls, written = _run(tmp_path / "running", {"status": "running", "terminal": False})
    assert code == 1 and "CANARY TIMEOUT" in out
    assert written == [_result("timeout", "poll timeout")]
    assert len(_polls(calls)) == 3
    assert len(_cancels(calls)) == 1 and _cancels(calls)[0].endswith(f"/tasks/{TASK_ID}/cancel?reason=canary_timeout")


@pytest.mark.parametrize("status", ["cancelled", "stopped_by_user", "failed"])
def test_every_other_terminal_status_fails_at_once(tmp_path, status):
    code, out, calls, written = _run(tmp_path, {"status": status, "terminal": True})
    assert code == 1 and f"CANARY FAIL: task {status}" in out
    assert written == [_result("failed", f"task {status}")]
    assert len(_polls(calls)) == 1 and _cancels(calls) == []


def _python_calls(tmp_path):
    return _logged(tmp_path, "python.log")


@pytest.mark.parametrize("status", ["compensated", "cancelled", "stopped_by_user"])
def test_a_deploy_canary_that_was_compensated_is_inconclusive(tmp_path, status):
    # The sentinel would run here for any other caller; the deploy's inconclusive canary runs none.
    code, out, calls, written = _run(tmp_path, {"status": status, "terminal": True}, RMP_CANARY_CALLER="deploy",
                                     RMP_CANARY_SKIP_SENTINEL="0")
    assert code == 3 and f"CANARY INCONCLUSIVE: task {status}" in out and "CANARY FAIL" not in out
    assert written == [] and len(_polls(calls)) == 1 and _cancels(calls) == []
    assert not [call for call in _python_calls(tmp_path) if "app.production.canary_sentinel --trigger" in call]


def test_a_deploy_canary_whose_task_failed_still_fails(tmp_path):
    code, out, calls, written = _run(tmp_path, {"status": "failed", "terminal": True}, RMP_CANARY_CALLER="deploy")
    assert code == 1 and "CANARY FAIL: task failed" in out and "INCONCLUSIVE" not in out
    assert written == [_result("failed", "task failed")]


@pytest.mark.parametrize("caller, key", [(None, "timer"), ("timer", "timer"), ("recovery", "recovery"),
                                         ("deploy", "deploy")])
def test_each_caller_keys_its_own_task(tmp_path, caller, key):
    variables = {"RMP_CANARY_CALLER": caller} if caller else {}
    code, out, calls, _ = _run(tmp_path, {"status": "completed", "terminal": True}, **variables)
    assert code == 0 and "CANARY OK" in out
    [post] = [call for call in calls if "-X POST" in call]
    assert re.search(r'"idempotency_key": "canary:' + key + r':\d{8}T\d{4}"', post), post


def test_an_unknown_caller_is_refused(tmp_path):
    code, out, calls, written = _run(tmp_path, {"status": "completed", "terminal": True}, RMP_CANARY_CALLER="hourly")
    assert code == 2 and out == "CANARY ERROR: unknown caller hourly\n"
    assert calls == [] and written == [] and _python_calls(tmp_path) == []


@pytest.mark.parametrize("failing, line, reason", [
    ("count_active_user_tasks_sync(strict=True)", "CANARY SKIP: active user tasks unknown", "active_users_unknown"),
    ("_count_kind_slots(", "CANARY SKIP: user LLM slots unknown", "user_llm_slots_unknown")],
    ids=["active user tasks", "user LLM slots"])
def test_an_unknown_count_skips_the_canary(tmp_path, failing, line, reason):
    code, out, calls, written = _run(tmp_path, {"status": "completed", "terminal": True}, failing=failing)
    assert code == 0 and line in out and "CANARY OK" not in out
    # No task is created and no result written; the health result is marked deferred, with the reason.
    assert calls == [] and written == []
    marks = [call for call in _python_calls(tmp_path) if call.startswith("maybe_mark_health_canary_deferred(")]
    assert marks == [f"maybe_mark_health_canary_deferred(reason='{reason}', active_users=0)"]


@contextmanager
def _held(lock: Path):
    """Another canary holds the canary lock ``lock`` for the ``with`` block."""
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@pytest.mark.parametrize("caller", ["timer", "recovery"])
def test_a_timer_canary_skips_while_another_runs(tmp_path, caller):
    with _held(tmp_path / "canary.lock"):
        code, out, calls, written = _run(tmp_path, {"status": "completed", "terminal": True},
                                         RMP_CANARY_CALLER=caller)
    assert code == 0 and "CANARY SKIP: another canary is running" in out
    assert calls == [] and written == []
    marks = [call for call in _python_calls(tmp_path) if call.startswith("maybe_mark_health_canary_deferred(")]
    assert marks == ["maybe_mark_health_canary_deferred(reason='another_canary', active_users=0)"]


def test_a_deploy_canary_waits_then_is_inconclusive(tmp_path):
    started = time.monotonic()
    with _held(tmp_path / "canary.lock"):
        code, out, calls, written = _run(tmp_path, {"status": "completed", "terminal": True},
                                         RMP_CANARY_CALLER="deploy", RMP_CANARY_LOCK_WAIT_SEC="1")
    assert time.monotonic() - started >= 1
    assert code == 3 and out.splitlines()[-1] == "CANARY INCONCLUSIVE: another canary held the canary lock"
    assert calls == [] and written == []


def test_the_lock_is_released_before_the_sentinel(tmp_path):
    code, out, calls, written = _run(tmp_path, {"status": "failed", "terminal": True},
                                     RMP_CANARY_SKIP_SENTINEL="0")
    assert code == 1 and "CANARY FAIL: task failed" in out
    # Held while the canary polled its task; free for the sentinel, whose recovery canary takes it too.
    assert _logged(tmp_path, "lock.log") == ["poll held", "sentinel free"]


def test_the_memory_canary_skips_while_another_canary_runs(tmp_path):
    # The script reads its root from the environment, so it reaches the fakes, never the live checkout.
    assert 'RMP_ROOT="${RMP_ROOT:-/root/.openclaw/rmp}"' in MEMORY_SCRIPT.read_text()
    env = _fakes(tmp_path, {"status": "completed"})
    with _held(tmp_path / "canary.lock"):
        run = subprocess.run(["bash", str(MEMORY_SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0 and "CANARY SKIP: another canary is running" in run.stdout
    assert _logged(tmp_path, "curl.log") == []
    marks = [call for call in _python_calls(tmp_path) if call.startswith("maybe_mark_memory_canary_deferred(")]
    assert marks == ["maybe_mark_memory_canary_deferred(reason='another_canary', active_users=0)"]


@pytest.mark.parametrize("status, inspected, line", [
    ("failed", {}, "CANARY FAIL: task status=failed"),
    ("completed", {"search_bad": 1}, "CANARY FAIL: workspace memory_search dominance"),
    ("completed", {"has_transcript": 0}, "CANARY INCONCLUSIVE: dispatch completed but transcript missing"),
    ("completed", {"has_transcript": 1, "memory_ok": 0, "prompt_ok": 1},
     "CANARY UNPROVEN: completed but memory_ok=0 prompt_ok=1")],
    ids=["not completed", "search dominance", "no transcript", "unproven"])
def test_the_memory_canary_releases_the_lock_before_each_sentinel_call(tmp_path, status, inspected, line):
    # The script reads its root from the environment, so it reaches the fakes, never the live checkout.
    assert 'RMP_ROOT="${RMP_ROOT:-/root/.openclaw/rmp}"' in MEMORY_SCRIPT.read_text()
    env = {**_fakes(tmp_path, {"status": status}, inspected=inspected), "RMP_CANARY_SKIP_SENTINEL": "0"}
    run = subprocess.run(["bash", str(MEMORY_SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 1 and line in run.stdout, run.stdout + run.stderr
    # Held while it polls its task and reads its memory context; free for its sentinel, whose recovery canary takes it.
    assert _logged(tmp_path, "lock.log") == ["poll held", "poll held", "sentinel free"]
