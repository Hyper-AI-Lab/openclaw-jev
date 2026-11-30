import asyncio
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.llm import quota_broker as qb


def test_an_unreadable_env_file_reads_as_no_keys(monkeypatch):
    """Coding units hide /etc/openclaw; Path.is_file() raises PermissionError on a hidden path."""
    class Hidden:
        def read_text(self, encoding=None):
            raise PermissionError(13, "Permission denied", "/etc/openclaw/openclaw.env")

    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", Hidden())
    for name in [n for n in os.environ if n.startswith("NVIDIA_API_KEY")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("NVIDIA_API_KEY_2", "nvapi-from-env")
    assert [pid for pid, _ in qb._load_env_keys()] == ["nvidia:key2"]
    assert qb._read_env_value("MISSING_NAME") == ""


def test_is_rate_limit_message():
    assert qb.is_rate_limit_message("429 status code (no body)")
    assert qb.is_rate_limit_message("Rate limit exceeded")
    assert not qb.is_rate_limit_message("ok")
    assert not qb.is_rate_limit_message("HTTP 410 Gone: model retired")
    assert qb.is_gone_message("HTTP 410 Gone: model retired")


def test_cooldown_steps_are_short(monkeypatch, tmp_path):
    state_file = tmp_path / "llm_quota.json"
    auth_file = tmp_path / "auth-profiles.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=test-key-1\nNVIDIA_API_KEY_2=test-key-2\n")
    auth_file.write_text(json.dumps({"version": 1, "profiles": {}, "usageStats": {}}))

    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "AUTH_PROFILES_PATH", auth_file)
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)

    wait1 = qb.record_rate_limit("nvidia:default", settings={"llm_quota": {}})
    assert wait1 == 15
    wait2 = qb.record_rate_limit("nvidia:default", settings={"llm_quota": {}})
    assert wait2 == 30

    state = json.loads(state_file.read_text())
    until = state["keys"]["nvidia:default"]["cooldown_until_ms"]
    assert until > time.time() * 1000


def test_pick_key_skips_cooling_profile(monkeypatch, tmp_path):
    state_file = tmp_path / "llm_quota.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\nNVIDIA_API_KEY_2=k2\n")
    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "_today_usage_by_profile", lambda: {})

    now_ms = time.time() * 1000
    state = {
        "keys": {
            "nvidia:default": {"cooldown_until_ms": now_ms + 60000},
            "nvidia:key2": {"cooldown_until_ms": 0, "last_used_ms": 0},
        },
        "global": {"last_dispatch_ms": 0},
    }
    picked = qb._pick_key(state, ["nvidia:default", "nvidia:key2"], now_ms)
    assert picked == "nvidia:key2"


def test_pick_key_balanced_prefers_lower_usage(monkeypatch, tmp_path):
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\nNVIDIA_API_KEY_2=k2\n")
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(
        qb,
        "_today_usage_by_profile",
        lambda: {
            "nvidia:default": {
                "requests": 100,
                "total_tokens": 500_000,
                "input_tokens": 0,
                "output_tokens": 0,
                "rate_limits": 0,
            },
            "nvidia:key2": {
                "requests": 5,
                "total_tokens": 10_000,
                "input_tokens": 0,
                "output_tokens": 0,
                "rate_limits": 0,
            },
        },
    )
    now_ms = time.time() * 1000
    state = {
        "keys": {
            "nvidia:default": {"cooldown_until_ms": 0, "last_used_ms": 0},
            "nvidia:key2": {"cooldown_until_ms": 0, "last_used_ms": 0},
        },
        "global": {},
    }
    picked = qb._pick_key(
        state, ["nvidia:default", "nvidia:key2"], now_ms, rotation_mode="balanced"
    )
    assert picked == "nvidia:key2"


def test_sync_nvidia_auth_profiles(monkeypatch, tmp_path):
    auth_file = tmp_path / "auth-profiles.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=alpha\nNVIDIA_API_KEY_2=beta\n")
    monkeypatch.setattr(qb, "AUTH_PROFILES_PATH", auth_file)
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "USE_SQLITE_AUTH", False)
    # Host may export NVIDIA_API_KEY_3+; isolate the test to the stub env file only.
    for name in list(os.environ):
        if name.startswith("NVIDIA_API_KEY") or name == "OPENAI_API_KEY":
            monkeypatch.delenv(name, raising=False)

    result = qb.sync_nvidia_auth_profiles()
    assert result["synced"] == 2
    assert result["openai_synced"] is False
    store = json.loads(auth_file.read_text())
    assert store["profiles"]["nvidia:default"]["key"] == "alpha"
    assert store["profiles"]["nvidia:key2"]["key"] == "beta"
    assert store["lastGood"]["nvidia"] == "nvidia:default"


def test_sync_nvidia_auth_profiles_sqlite(monkeypatch, tmp_path):
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=alpha\nNVIDIA_API_KEY_2=beta\n")
    db = tmp_path / "openclaw.sqlite"
    leftover = tmp_path / "auth-profiles.json"
    leftover.write_text(json.dumps({"version": 1, "profiles": {"stale": {"provider": "x"}}}))
    import sqlite3

    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE config_machine_state ("
        "state_key TEXT NOT NULL PRIMARY KEY, value_json TEXT NOT NULL, updated_at_ms INTEGER NOT NULL)"
    )
    con.execute(
        "INSERT INTO config_machine_state VALUES (?,?,?)",
        ("authProfiles.store", json.dumps({"version": 1, "profiles": {"openai:default": {"provider": "openai"}}}), 1),
    )
    con.execute(
        "INSERT INTO config_machine_state VALUES (?,?,?)",
        ("authProfiles.state", json.dumps({"version": 1, "lastGood": {}, "usageStats": {}}), 1),
    )
    con.commit()
    con.close()

    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "OPENCLAW_STATE_DB", db)
    monkeypatch.setattr(qb, "AUTH_PROFILES_PATH", leftover)
    monkeypatch.setattr(qb, "USE_SQLITE_AUTH", True)
    for name in list(os.environ):
        if name.startswith("NVIDIA_API_KEY") or name == "OPENAI_API_KEY":
            monkeypatch.delenv(name, raising=False)

    result = qb.sync_nvidia_auth_profiles()
    assert result["synced"] == 2
    assert result["openai_synced"] is False
    assert not leftover.is_file()
    blob = qb.load_openclaw_auth_blob()
    assert blob["profiles"]["nvidia:default"]["key"] == "alpha"
    assert blob["profiles"]["openai:default"]["provider"] == "openai"
    assert list(leftover.parent.glob("auth-profiles.json.retired-*"))


def test_sync_openai_and_nvidia_sqlite(monkeypatch, tmp_path):
    env_file = tmp_path / "openclaw.env"
    env_file.write_text(
        "NVIDIA_API_KEY=alpha\nNVIDIA_API_KEY_2=beta\nOPENAI_API_KEY=sk-test-openai\n"
    )
    db = tmp_path / "openclaw.sqlite"
    leftover = tmp_path / "auth-profiles.json"
    leftover.write_text(json.dumps({"version": 1, "profiles": {"stale": {}}}))
    import sqlite3

    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE config_machine_state ("
        "state_key TEXT NOT NULL PRIMARY KEY, value_json TEXT NOT NULL, updated_at_ms INTEGER NOT NULL)"
    )
    con.execute(
        "INSERT INTO config_machine_state VALUES (?,?,?)",
        ("authProfiles.store", json.dumps({"version": 1, "profiles": {}}), 1),
    )
    con.execute(
        "INSERT INTO config_machine_state VALUES (?,?,?)",
        ("authProfiles.state", json.dumps({"version": 1, "lastGood": {}, "usageStats": {}}), 1),
    )
    con.commit()
    con.close()

    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "OPENCLAW_STATE_DB", db)
    monkeypatch.setattr(qb, "AUTH_PROFILES_PATH", leftover)
    monkeypatch.setattr(qb, "USE_SQLITE_AUTH", True)
    for name in list(os.environ):
        if name.startswith("NVIDIA_API_KEY") or name == "OPENAI_API_KEY":
            monkeypatch.delenv(name, raising=False)

    result = qb.sync_llm_auth_profiles()
    assert result["synced"] == 2
    assert result["openai_synced"] is True
    assert "openai:default" in result["profile_ids"]
    assert "sk-test-openai" not in json.dumps(result)
    assert not leftover.is_file()
    blob = qb.load_openclaw_auth_blob()
    assert blob["profiles"]["openai:default"]["key"] == "sk-test-openai"
    assert blob["lastGood"]["openai"] == "openai:default"
    assert blob["profiles"]["nvidia:default"]["key"] == "alpha"
    dumped = json.dumps(result)
    assert "alpha" not in dumped
    assert list(leftover.parent.glob("auth-profiles.json.retired-*"))


def test_user_intake_preempts_canary_slot(monkeypatch, tmp_path):
    state_file = tmp_path / "llm_quota.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\n")
    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "LOCK_PATH", tmp_path / ".llm_quota.lock")
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "_today_usage_by_profile", lambda: {})
    monkeypatch.setattr(qb, "_task_looks_like_canary_sync", lambda _tid: False)

    now_ms = time.time() * 1000
    state_file.write_text(
        json.dumps(
            {
                "keys": {
                    "nvidia:default": {
                        "last_used_ms": 0,
                        "in_flight": 1,
                        "dispatch_count": 1,
                    }
                },
                "global": {
                    "active_slots": {
                        "slot-canary": {
                            "profile_id": "nvidia:default",
                            "started_ms": now_ms,
                            "session_key": "agent:main:rmp_task_canary_health",
                            "kind": "canary",
                        }
                    },
                    "session_slots": {
                        "agent:main:rmp_task_canary_health": "slot-canary"
                    },
                },
            }
        )
    )
    cfg = qb.QuotaConfig(max_concurrent=1, min_interval_sec=0.0)
    result, preempted = qb._mutate_reserve(
        "agent:main:rmp_intake_user_abcd1234",
        ["nvidia:default"],
        cfg,
    )
    assert result is not None
    # The canary's session names no task, so the caller has no task to cancel.
    assert preempted == []
    profile_id, slot_id = result
    assert profile_id == "nvidia:default"
    assert slot_id != "slot-canary"
    state = json.loads(state_file.read_text())
    slots = state["global"]["active_slots"]
    assert "slot-canary" not in slots
    assert any(
        s.get("session_key") == "agent:main:rmp_intake_user_abcd1234"
        for s in slots.values()
    )


def test_user_does_not_preempt_other_user_slot(monkeypatch, tmp_path):
    state_file = tmp_path / "llm_quota.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\n")
    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "LOCK_PATH", tmp_path / ".llm_quota.lock")
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "_today_usage_by_profile", lambda: {})
    monkeypatch.setattr(qb, "_task_looks_like_canary_sync", lambda _tid: False)

    now_ms = time.time() * 1000
    state_file.write_text(
        json.dumps(
            {
                "keys": {
                    "nvidia:default": {
                        "last_used_ms": 0,
                        "in_flight": 1,
                        "dispatch_count": 1,
                    }
                },
                "global": {
                    "active_slots": {
                        "slot-user": {
                            "profile_id": "nvidia:default",
                            "started_ms": now_ms,
                            "session_key": "agent:main:rmp_task_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                        }
                    },
                    "session_slots": {
                        "agent:main:rmp_task_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee": "slot-user"
                    },
                },
            }
        )
    )
    cfg = qb.QuotaConfig(max_concurrent=1, min_interval_sec=0.0)
    result, _preempted = qb._mutate_reserve(
        "agent:main:rmp_intake_other_ffff9999",
        ["nvidia:default"],
        cfg,
    )
    assert result is None
    state = json.loads(state_file.read_text())
    assert "slot-user" in state["global"]["active_slots"]


def test_canary_cannot_take_both_user_slots(monkeypatch, tmp_path):
    state_file = tmp_path / "llm_quota.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\n")
    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "LOCK_PATH", tmp_path / ".llm_quota.lock")
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "_today_usage_by_profile", lambda: {})
    monkeypatch.setattr(qb, "_task_looks_like_canary_sync", lambda _tid: False)
    state_file.write_text(json.dumps({"keys": {}, "global": {"active_slots": {}, "session_slots": {}}}))
    cfg = qb.QuotaConfig(max_concurrent=3, min_interval_sec=0.0)
    a, _ = qb._mutate_reserve("agent:main:rmp_task_canary_one", ["nvidia:default"], cfg, kind="canary")
    b, _ = qb._mutate_reserve("agent:main:rmp_task_canary_two", ["nvidia:default"], cfg, kind="canary")
    assert a is not None
    assert b is None
    state = json.loads(state_file.read_text())
    kinds = [s.get("kind") for s in state["global"]["active_slots"].values()]
    assert kinds.count("canary") == 1


def _a_canary_slot_held(monkeypatch, tmp_path):
    """One key, and the one canary slot of a pool of 3 held by another canary's run (its session names no task); the
    broker touches no OpenClaw file. Returns the settings of that pool, whose own wait is 1800 s."""
    state_file = tmp_path / "llm_quota.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\n")
    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "LOCK_PATH", tmp_path / ".llm_quota.lock")
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "_today_usage_by_profile", lambda: {})
    monkeypatch.setattr(qb, "assign_openclaw_session_profile", lambda session_key, profile_id: None)
    monkeypatch.setattr(qb, "_patch_auth_last_good", lambda profile_id: None)
    state_file.write_text(
        json.dumps(
            {
                "keys": {"nvidia:default": {"last_used_ms": 0, "in_flight": 1}},
                "global": {
                    "active_slots": {
                        "slot-c": {
                            "profile_id": "nvidia:default",
                            "started_ms": time.time() * 1000,
                            "session_key": "agent:main:rmp_task_canary_held",
                            "kind": "canary",
                        }
                    },
                    "session_slots": {"agent:main:rmp_task_canary_held": "slot-c"},
                },
            }
        )
    )
    return {"llm_quota": {"max_concurrent": 3, "min_interval_sec": 0, "max_wait_sec": 1800}}


def _slots(tmp_path):
    return json.loads((tmp_path / "llm_quota.json").read_text())["global"]["active_slots"]


async def _reserve_canary(settings):
    return await qb.reserve_profile(session_key="agent:main:rmp_task_canary_second", settings=settings, tags=["canary"],
                                    task_type="canary")


@pytest.mark.asyncio
async def test_canary_reserve_does_not_wait_1800s(monkeypatch, tmp_path):
    settings = _a_canary_slot_held(monkeypatch, tmp_path)
    now, slept = [time.time()], []

    async def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    # The broker's clock and sleeps are a fake that a sleep moves on; only the broker module sees the change.
    monkeypatch.setattr(qb, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
    monkeypatch.setattr(qb, "time", SimpleNamespace(time=lambda: now[0]))
    with pytest.raises(TimeoutError, match="canary/heartbeat slot unavailable"):
        await _reserve_canary(settings)
    # The canary waits for its slot, bounded by CANARY_MAX_WAIT_SEC, never by the pool's 1800 s.
    assert slept and sum(slept) == pytest.approx(qb.CANARY_MAX_WAIT_SEC)


@pytest.mark.asyncio
async def test_a_canary_waits_for_the_canary_slot(monkeypatch, tmp_path):
    settings = _a_canary_slot_held(monkeypatch, tmp_path)
    waiting = asyncio.create_task(_reserve_canary(settings))
    await asyncio.sleep(0.2)
    # The other canary's run ends: its slot is released, and the waiting canary takes the canary slot.
    assert not waiting.done() and qb.release_profile_sync(slot_id="slot-c")
    profile_id, slot_id = await asyncio.wait_for(waiting, 5)
    assert profile_id == "nvidia:default" and slot_id != "slot-c"
    assert {key: slot["kind"] for key, slot in _slots(tmp_path).items()} == {slot_id: "canary"}


@pytest.mark.asyncio
async def test_a_canary_gives_up_after_its_wait(monkeypatch, tmp_path):
    settings = _a_canary_slot_held(monkeypatch, tmp_path)
    monkeypatch.setattr(qb, "CANARY_MAX_WAIT_SEC", 0.3)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match=r"^LLM quota: canary/heartbeat slot unavailable \(user work has priority"):
        await _reserve_canary(settings)
    assert time.monotonic() - started >= 0.3
    assert list(_slots(tmp_path)) == ["slot-c"]


@pytest.mark.asyncio
async def test_a_user_reservation_is_not_delayed_by_a_waiting_canary(monkeypatch, tmp_path):
    settings = _a_canary_slot_held(monkeypatch, tmp_path)
    waiting = asyncio.create_task(_reserve_canary(settings))
    await asyncio.sleep(0.1)
    # A waiting canary holds no slot, so a user reservation takes one at once and preempts nothing.
    started = time.monotonic()
    _, user_slot = await qb.reserve_profile(session_key="agent:main:main", settings=settings, kind="user")
    assert time.monotonic() - started < 1 and not waiting.done()
    assert {key: slot["kind"] for key, slot in _slots(tmp_path).items()} == {"slot-c": "canary", user_slot: "user"}
    assert qb.release_profile_sync(slot_id="slot-c")
    _, canary_slot = await asyncio.wait_for(waiting, 5)
    assert {key: slot["kind"] for key, slot in _slots(tmp_path).items()} == {user_slot: "user", canary_slot: "canary"}


CANARY_TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _one_key_held_by_a_canary(monkeypatch, tmp_path):
    """One key and one slot, held by the run of canary task CANARY_TID; the broker touches no OpenClaw file. Returns
    the settings of that one-slot pool."""
    state_file = tmp_path / "llm_quota.json"
    env_file = tmp_path / "openclaw.env"
    env_file.write_text("NVIDIA_API_KEY=k1\n")
    monkeypatch.setattr(qb, "STATE_PATH", state_file)
    monkeypatch.setattr(qb, "LOCK_PATH", tmp_path / ".llm_quota.lock")
    monkeypatch.setattr(qb, "OPENCLAW_ENV_PATH", env_file)
    monkeypatch.setattr(qb, "_today_usage_by_profile", lambda: {})
    monkeypatch.setattr(qb, "assign_openclaw_session_profile", lambda session_key, profile_id: None)
    monkeypatch.setattr(qb, "_patch_auth_last_good", lambda profile_id: None)
    now_ms = time.time() * 1000
    state_file.write_text(
        json.dumps(
            {
                "keys": {"nvidia:default": {"last_used_ms": 0, "in_flight": 1}},
                "global": {
                    "active_slots": {
                        "slot-c": {
                            "profile_id": "nvidia:default",
                            "started_ms": now_ms,
                            "session_key": f"agent:main:rmp_task_{CANARY_TID}",
                            "kind": "canary",
                        }
                    },
                    "session_slots": {
                        f"agent:main:rmp_task_{CANARY_TID}": "slot-c"
                    },
                },
            }
        )
    )
    return {"llm_quota": {"max_concurrent": 1, "min_interval_sec": 0}}


async def test_user_reserve_cancels_canary_task(monkeypatch, tmp_path):
    from app import temporal_control

    settings = _one_key_held_by_a_canary(monkeypatch, tmp_path)
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(temporal_control, "cancel_task", cancel)
    monkeypatch.setattr(temporal_control, "_background", set())

    result = await qb.reserve_profile(session_key="agent:main:rmp_intake_user_abcd1234", settings=settings,
                                      kind="user")

    assert result is not None
    await asyncio.gather(*temporal_control._background)
    cancel.assert_awaited_once_with(CANARY_TID, reason="user_preempt_canary", actor="quota_broker")


async def test_a_failed_preemption_cancel_is_one_warning(monkeypatch, tmp_path, caplog):
    """The background cancel's failure never reaches the reservation: it is logged once, at WARNING, with the canary
    task's id."""
    from app import temporal_control

    caplog.set_level(logging.WARNING)
    settings = _one_key_held_by_a_canary(monkeypatch, tmp_path)
    monkeypatch.setattr(temporal_control, "cancel_task", AsyncMock(side_effect=ConnectionError("Temporal went away")))
    monkeypatch.setattr(temporal_control, "_background", set())

    result = await qb.reserve_profile(session_key="agent:main:rmp_intake_user_abcd1234", settings=settings,
                                      kind="user")

    assert result is not None
    [cancel] = temporal_control._background
    await asyncio.gather(cancel, return_exceptions=True)
    assert temporal_control._background == set()
    assert [(r.levelname, r.getMessage()) for r in caplog.records if r.levelno >= logging.WARNING] == [
        ("WARNING", f"Cancelling preempted canary task {CANARY_TID[:8]} failed: Temporal went away")]


async def test_preemption_terminates_the_canary_workflow(monkeypatch, tmp_path):
    """R-103: a user reservation that preempts a canary's slot cancels the canary task and terminates its workflow,
    and the reservation is back before that cancel finishes."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from app import temporal_control
    from app.db.models import Base, Event, ProcessRun, Task

    settings = _one_key_held_by_a_canary(monkeypatch, tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rmp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[Task.__table__, ProcessRun.__table__, Event.__table__])
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        db.add_all([Task(id=CANARY_TID, goal="RMP CANARY: Reply with exactly CANARY_OK", task_type="canary",
                         status="running"),
                    ProcessRun(id="r-canary", task_id=CANARY_TID, current_state="running")])
        await db.commit()
    # Temporal answers the terminate only once the test releases it.
    release, terminated, aborted = asyncio.Event(), [], []

    async def terminate(reason):
        await release.wait()
        terminated.append(reason)

    client = MagicMock()
    client.get_workflow_handle.return_value = SimpleNamespace(signal=AsyncMock(), terminate=terminate)
    monkeypatch.setattr(temporal_control, "AsyncSessionLocal", factory)
    monkeypatch.setattr(temporal_control, "connect_temporal", AsyncMock(return_value=client))
    monkeypatch.setattr(temporal_control, "_background", set())
    monkeypatch.setattr("app.openclaw_control.schedule_abort", lambda task_id, *, reason: aborted.append(task_id))
    monkeypatch.setattr("app.task_registry.hooks.index_terminal_task_async", AsyncMock())
    try:
        profile_id, _slot = await qb.reserve_profile(session_key="agent:main:rmp_intake_user_abcd1234",
                                                     settings=settings, kind="user")

        [cancel] = temporal_control._background
        assert profile_id == "nvidia:default" and not cancel.done() and terminated == []
        release.set()
        await cancel
        async with factory() as db:
            task, run = await db.get(Task, CANARY_TID), await db.get(ProcessRun, "r-canary")
        assert task.status == "cancelled" and run.current_state == "canceled"
        client.get_workflow_handle.assert_called_once_with(f"workflow-{CANARY_TID}")
        assert terminated == ["user_preempt_canary"] and aborted == [CANARY_TID]
    finally:
        await engine.dispose()
