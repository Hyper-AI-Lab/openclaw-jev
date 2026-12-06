"""Checks after a self-deploy restarts services: RMP's health, the gateway, the web backends, readiness and a canary."""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

RMP = "http://127.0.0.1:8000"
GATEWAY_READY = "http://127.0.0.1:18789/readyz"
WEB_HEALTH = "http://127.0.0.1:8791/health"
CANARY_TRIES = 5
CANARY_WAIT_SEC = 30
CANARY_TIMEOUT_SEC = 600
# How the reason of a skipped canary begins when its last try was inconclusive.
INCONCLUSIVE = "inconclusive: "
# A try whose task was compensated: inconclusive on its own, a failure when every try ends this way.
COMPENSATED = "CANARY INCONCLUSIVE: task compensated"


def _status(url: str, timeout: float = 10) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return 0


def _wait_ok(url: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _status(url) == 200:
            return True
        time.sleep(2)
    return False


def readiness_report() -> Dict[str, str]:
    """Every readiness check by name, with its status: "pass", "warn" or "fail"."""
    from app.config import get_api_key

    request = urllib.request.Request(f"{RMP}/api/production/readiness", headers={"X-RMP-API-Key": get_api_key() or ""})
    with urllib.request.urlopen(request, timeout=90) as response:
        report = json.load(response)
    return {check.get("name"): check.get("status") for check in report.get("checks") or []}


def canary(live: Path) -> Tuple[str, Optional[str]]:
    """The canary as the deploy's caller, as (outcome, reason): ("ok", None); ("skipped", why) when no try ran it to
    the end, by the last try: "Aura was busy" while user tasks kept it from running, or "inconclusive: <its line>" when
    its task lost the canary slot or another canary held the canary lock; or (the failure line, None). A skipped or
    inconclusive try is tried again. A task compensated on every try is a failure: with the other canaries kept off the
    host and a canary waiting up to a minute for its slot, that is a head whose tasks all raise, not a lost slot. It
    runs without the sentinel, whose recovery canary would outlast ``CANARY_TIMEOUT_SEC``; a canary that does not finish
    within it, or cannot start, is a "CANARY ERROR" line."""
    endings: List[Optional[str]] = []
    for _ in range(CANARY_TRIES):
        try:
            run = subprocess.run(["bash", str(live / "ops" / "canary.sh")], cwd=live, capture_output=True, text=True,
                                 timeout=CANARY_TIMEOUT_SEC,
                                 env={**os.environ, "RMP_CANARY_SKIP_SENTINEL": "1", "RMP_CANARY_CALLER": "deploy"})
        except (subprocess.TimeoutExpired, OSError) as exc:
            return f"CANARY ERROR: the canary did not finish ({type(exc).__name__}: {exc})", None
        if "CANARY OK" in run.stdout:
            return "ok", None
        lines = [line for line in run.stdout.splitlines() if line.startswith("CANARY")]
        inconclusive = next((line for line in lines if line.startswith("CANARY INCONCLUSIVE")), None)
        if inconclusive is None and "CANARY SKIP" not in run.stdout:
            return next(iter(lines), f"the canary exited {run.returncode}"), None
        # The try's inconclusive line, or None for a skip.
        endings.append(inconclusive)
        time.sleep(CANARY_WAIT_SEC)
    if endings == [COMPENSATED] * CANARY_TRIES:
        return f"CANARY FAIL: the canary's task was compensated on all {CANARY_TRIES} tries", None
    return "skipped", f"{INCONCLUSIVE}{endings[-1]}" if endings[-1] else "Aura was busy"


def run(live: Path, restarted: Iterable[str], baseline: Union[Dict[str, str], List[str]], *,
        ignore: Iterable[str] = ()) -> Dict[str, Any]:
    """``failure`` is None when everything passed, and a canary skipped then (``canary``) gives its
    ``canary_reason``. Readiness is compared like with like with ``baseline``, the report taken before the change: a
    check that passed then and fails now fails the deploy; one that fails now and was absent or a warning then (a check
    the change adds or tightens) is listed in ``new_failing`` and never fails it; one that failed then too is ignored,
    and so is every name in ``ignore``.

    A run's state from the deploy code before this one holds the names failing then as a list; every other check counts
    as passed then, as that code compared. It never raises: an error is a failure."""
    try:
        if not _wait_ok(f"{RMP}/health", 120):
            return {"failure": "RMP's /health did not answer within 2 minutes", "canary": None}
        if "openclaw-gateway" in restarted and not _wait_ok(GATEWAY_READY, 300):
            return {"failure": "the gateway was not ready within 5 minutes", "canary": None}
        if "aura-web-backends" in restarted and not _wait_ok(WEB_HEALTH, 60):
            return {"failure": "the web backends did not answer /health within 60 s", "canary": None}
        try:
            now = readiness_report()
        except Exception as exc:
            return {"failure": f"the readiness report failed ({exc})", "canary": None}
        if isinstance(baseline, list):
            baseline = {name: "fail" if name in baseline else "pass" for name in now}
        ignored = set(ignore)
        failing = sorted(name for name, status in now.items() if status == "fail" and name not in ignored)
        regressions = [name for name in failing if baseline.get(name) == "pass"]
        if regressions:
            return {"failure": f"readiness checks failed: {', '.join(regressions)}", "canary": None}
        outcome, reason = canary(live)
        if outcome not in ("ok", "skipped"):
            return {"failure": outcome, "canary": None}
        return {"failure": None, "canary": outcome, **({"canary_reason": reason} if reason else {}),
                "new_failing": [name for name in failing if baseline.get(name, "warn") == "warn"]}
    except Exception as exc:
        return {"failure": f"the checks failed ({exc})", "canary": None}
