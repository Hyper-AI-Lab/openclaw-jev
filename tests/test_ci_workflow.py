"""CI's Postgres and Qdrant: digest-pinned service containers the suite accepts, and a job the deploy can wait for
(specs/WP-26.md WP26-14)."""
import re
from pathlib import Path

import pytest
import yaml

pytest_plugins = ["tests.postgres_fixture"]

REPO = Path(__file__).resolve().parents[1]
TEXT = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
PINNED = re.compile(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}")
URL_PASSWORD = re.compile(r"://[^\s/@:]*:[^\s/@]+@")


@pytest.fixture
def workflow():
    return yaml.safe_load(TEXT)


@pytest.fixture
def job(workflow):
    return workflow["jobs"]["test"]


def test_the_services_are_pinned_by_digest_and_waited_for(job):
    assert set(job["services"]) == {"postgres", "qdrant"}
    for service in job["services"].values():
        assert PINNED.fullmatch(service["image"]), service["image"]
        # Without a health check the runner starts the steps before the service answers.
        assert "--health-cmd" in service["options"]
    # Over TCP: the image's temporary server at initialisation answers on the Unix socket only.
    assert "pg_isready -h 127.0.0.1 " in job["services"]["postgres"]["options"]


def test_ci_runs_productions_qdrant(job):
    """A Qdrant upgrade re-pins ci.yml too, tag and digest (docker pulls by the digest); after WP-16's token swap only
    Kirill can push that half (ordering rule 25)."""
    production = re.search(r'^IMAGE="(.+)"$', (REPO / "ops" / "start_qdrant.sh").read_text(), re.M).group(1)
    assert job["services"]["qdrant"]["image"].split("@")[0] == production


def test_the_postgres_tests_are_required_and_use_the_service(request, job):
    fixture = request.config.pluginmanager.get_plugin("tests.postgres_fixture")
    # Fails the test when the URL names one of this host's service ports, 5432 included, or another machine.
    server = fixture.external_server(job["env"]["RMP_PG_IT_URL"])
    assert job["services"]["postgres"]["ports"] == [f"{server.port}:5432"]
    assert job["env"]["RMP_PG_IT_REQUIRED"] == "1"
    # Set once, for the whole job, with nothing beside them (pytest would obey a PYTEST_ADDOPTS), and read by the step
    # that runs every test.
    assert set(job["env"]) == {"RMP_PG_IT_URL", "RMP_PG_IT_REQUIRED"}
    assert TEXT.count("RMP_PG_IT_URL") == TEXT.count("RMP_PG_IT_REQUIRED") == 1
    assert {"name": "Unit tests", "run": "python -m pytest tests/ -q"} in job["steps"]


def test_only_the_integration_step_reaches_qdrant(job):
    """RMP_QDRANT_IT=1 switches the deep-index stub off and lifts the guard's Qdrant ports for a whole run, so that run
    holds the integration test alone, and its result is the step's."""
    steps = [step for step in job["steps"] if "RMP_QDRANT_IT" in step.get("env", {})]
    assert [step["env"] for step in steps] == [{"RMP_QDRANT_IT": "1"}] and TEXT.count("RMP_QDRANT_IT") == 1
    assert set(steps[0]) == {"name", "env", "run"}
    ready, test = steps[0]["run"].splitlines()
    assert ready.startswith("curl -fsS ") and ready.endswith("/readyz")
    assert test == "python -m pytest tests/test_deep_index_integration.py -q -rs"


def test_the_check_the_deploy_waits_for_is_test_on_main(workflow):
    assert list(workflow["jobs"]) == ["test"]
    # No name, matrix, condition or continue-on-error: the check is called `test` and fails when a step fails.
    assert set(workflow["jobs"]["test"]) == {"runs-on", "services", "env", "steps"}
    # No env or shell for every job either. YAML 1.1 reads the key `on` as true.
    assert set(workflow) == {"name", True, "jobs"}
    assert workflow[True]["push"] == {"branches": ["main"]}


def test_no_url_carries_a_password():
    assert URL_PASSWORD.search("postgresql://rmp:" + "pw@127.0.0.1/rmp")
    assert not URL_PASSWORD.search(TEXT)
