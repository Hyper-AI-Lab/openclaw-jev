"""RMP's OpenClaw patcher on the real shapes of 2026.9.1 and 2026.9.7 (tests/fixtures/openclaw_dist)."""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ops import openclaw_patch_audit as audit
from ops import openclaw_preflight as pf

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "openclaw_dist"
# A copy the patcher must reach in each release: the only one in 2026.9.1, the recovery bundle
# and a state-read worker in 2026.9.7.
DUPLICATES = {"2026.9.1": ["builtin-openclaw-zQV8Wwjr.js"],
              "2026.9.7": ["package-update-activation-recovery.mjs", "state/openclaw-state-read.worker.js"]}


def patch(dist, plugins=None):
    env = {**os.environ, "OPENCLAW_DIST_DIR": str(dist), **({"OPENCLAW_PLUGINS_DIR": str(plugins)} if plugins else {})}
    return subprocess.run(["bash", str(REPO / "patch_openclaw.sh")], capture_output=True, text=True, timeout=900, env=env)


def snapshot(dist):
    return {p.relative_to(dist): hashlib.sha256(p.read_bytes()).hexdigest() for p in dist.rglob("*") if p.is_file()}


@pytest.mark.parametrize("version", sorted(DUPLICATES))
def test_every_patch_lands_once_and_a_half_patched_dist_fails(tmp_path, version):
    dist = tmp_path / version
    shutil.copytree(FIXTURES / version, dist)
    assert audit.audit(dist), "the pristine fixtures carry every target"

    first = patch(dist)
    assert first.returncode == 0, first.stdout[-3000:]
    assert f"OK: all {len(audit.PATCHES)} RMP patches in place" in first.stdout
    assert audit.audit(dist) == []

    patched = snapshot(dist)
    second = patch(dist)
    assert second.returncode == 0 and "Already patched (idempotent re-run)." in second.stdout
    assert snapshot(dist) == patched

    for rel in DUPLICATES[version]:
        shutil.copyfile(FIXTURES / version / rel, dist / rel)
        left = [f for f in audit.audit(dist) if f.startswith("unpatched code left for")]
        assert left and all(f.endswith(rel) for f in left), left
        run = subprocess.run([sys.executable, str(REPO / "ops" / "openclaw_patch_audit.py"), str(dist)],
                             capture_output=True, text=True)
        assert run.returncode == 1 and "Do not start an unpatched gateway." in run.stdout
        # Patching again finishes the job.
        assert patch(dist).returncode == 0 and audit.audit(dist) == []


def test_patches_a_release_no_longer_needs_are_not_required():
    texts_97 = audit.dist_texts(FIXTURES / "2026.9.7")
    texts_91 = audit.dist_texts(FIXTURES / "2026.9.1")
    # GPT-6 thinking levels ship upstream in 2026.9.7; its startup placement work was reworked.
    assert any("OPENAI_GPT_6_MODEL_IDS" in t for t in texts_97.values())
    assert not any("function buildOpenAIThinkingProfile(params) {" in t for t in texts_97.values())
    assert not any("cleanedWorkspaceRoots = " in t for t in texts_97.values())
    assert any("cleanedWorkspaceRoots = " in t for t in texts_91.values())


def test_the_pre_flight_rehearses_with_the_same_patcher(tmp_path):
    dist = tmp_path / "dist"
    shutil.copytree(FIXTURES / "2026.9.7", dist)
    applied, detail = pf.patches_apply(dist)
    assert applied, detail
    (tmp_path / "empty").mkdir()
    applied, detail = pf.patches_apply(tmp_path / "empty")
    assert not applied and detail.startswith("ERROR: required patch missing after apply: hook-persistence")


SLACK_CLIENT = (FIXTURES.parent / "openclaw_slack" / "SlackWebSocket.js").read_text(encoding="utf-8")


@pytest.fixture
def dist(tmp_path):
    shutil.copytree(FIXTURES / "2026.9.7", tmp_path / "dist")
    return tmp_path / "dist"


def slack_client(plugins, project, text=SLACK_CLIENT):
    """Slack's Socket Mode client where npm puts it in the Slack plugin's project."""
    path = plugins.joinpath(project, *"node_modules/@openclaw/slack/node_modules/@slack/bolt/node_modules".split("/"),
                            "@slack/socket-mode/dist/src/SlackWebSocket.js")
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_every_installed_slack_client_stops_offering_http2_to_its_websocket(tmp_path, dist):
    plugins = tmp_path / "projects"
    clients = [slack_client(plugins, f"openclaw-slack-{generation}") for generation in ("old", "new")]
    other = clients[0].with_name("SocketModeClient.js")
    other.write_text("buildConnector)({})", encoding="utf-8")

    first = patch(dist, plugins)
    assert first.returncode == 0, first.stdout[-3000:]
    for client in clients:
        assert client.read_text(encoding="utf-8") == SLACK_CLIENT.replace(
            "buildConnector)({});", "buildConnector)({ allowH2: false /* RMP_SLACK_SOCKET_HTTP1 */ });") != SLACK_CLIENT
    assert other.read_text(encoding="utf-8") == "buildConnector)({})"
    assert "Already patched (idempotent re-run)." in patch(dist, plugins).stdout

    # One copy that was missed, as after an update of the plugin alone, fails the audit and is named.
    clients[1].write_text(SLACK_CLIENT, encoding="utf-8")
    run = subprocess.run([sys.executable, str(REPO / "ops" / "openclaw_patch_audit.py"), str(dist), str(plugins)],
                         capture_output=True, text=True)
    assert run.returncode == 1
    assert f"unpatched code left for slack-socket-http1: {clients[1].relative_to(plugins)}\n" in run.stdout
    assert patch(dist, plugins).returncode == 0 and audit.audit_plugins(plugins) == []


def test_a_slack_client_without_that_connector_needs_no_patch(tmp_path, dist):
    later = "const baseConnect = (0, undici_1.buildConnector)({ allowH2: false });\n"
    client = slack_client(tmp_path / "projects", "openclaw-slack-later", later)
    assert patch(dist, tmp_path / "projects").returncode == 0
    assert client.read_text(encoding="utf-8") == later
    assert audit.audit_plugins(tmp_path / "no-plugins") == []


def test_only_the_installed_dist_reaches_the_installed_plugins(dist, monkeypatch, capsys):
    """The pre-flight and the staging copy patch a dist of their own, on the host that runs production's plugins."""
    assert "\nPlugins: none beside this dist\n" in patch(dist).stdout
    asked = []
    monkeypatch.setattr(audit, "audit", lambda dist: [])
    monkeypatch.setattr(audit, "audit_plugins", lambda plugins: asked.append(plugins) or [])
    assert (audit.main([str(dist)]), asked) == (0, [])
    assert (audit.main([]), audit.main([str(audit.DEFAULT_DIST)])) == (0, 0)
    assert asked == [audit.DEFAULT_PLUGINS] * 2
    # The shell script and the audit mean the same two directories.
    script = (REPO / "patch_openclaw.sh").read_text(encoding="utf-8")
    assert f"INSTALLED_DIST={audit.DEFAULT_DIST}\n" in script and f"PLUGINS_DIR={audit.DEFAULT_PLUGINS}\n" in script
