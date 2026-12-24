"""ops/temporal_schema.sh, which updates the schema of Temporal's two databases, against a fake docker.

The script's PATH holds the fake docker alone, so no tool it calls by name is the host's, and a script that names docker
by a path is not run at all: the production guard does not see a child process's own calls. The fake records each
call's argv and the SQL_PASSWORD in its environment, and prints the line temporal-sql-tool ends on.
"""
import json
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "temporal_schema.sh"
IMAGE = "temporalio/admin-tools:1.30.1@sha256:4db77a7fd8a7663dfabce417d861117ad82ab88edc1bb8667d3b317d50d42cd3"
# A dummy password: docker must get it by name, and nothing may show it.
PASSWORD = "dummy-temporal-password-" + secrets.token_hex(8)

FAKE_DOCKER = f"#!{sys.executable}\n" + r'''
"""docker, as far as the script uses it. Each call's argv and the SQL_PASSWORD in its environment (null when unset) go
to ${FAKE_STATE}/docker.log. FAKE_DOCKER_FAIL=<database> ends that database's run with FAKE_DOCKER_CODE."""
import json, os, sys
argv = sys.argv[1:]
with open(os.path.join(os.environ["FAKE_STATE"], "docker.log"), "a") as log:
    log.write(json.dumps({"argv": argv, "password": os.environ.get("SQL_PASSWORD")}) + "\n")
if argv[argv.index("--database") + 1] == os.environ["FAKE_DOCKER_FAIL"]:
    print("Unable to update SQL schema.", file=sys.stderr)
    sys.exit(int(os.environ["FAKE_DOCKER_CODE"]))
print("UpdateSchemaTask done", file=sys.stderr)
'''


@pytest.fixture
def schema(tmp_path):
    fake, state = tmp_path / "bin", tmp_path / "state"
    for directory in (fake, state):
        directory.mkdir()
    (fake / "docker").write_text(FAKE_DOCKER)
    (fake / "docker").chmod(0o755)
    log = state / "docker.log"

    def run(*args, password=PASSWORD, fail="", code=1):
        """The script with ``args``, its output in one stream as an operator sees it; ``password`` None leaves
        TEMPORAL_POSTGRES_PWD unset, and ``fail`` names the database whose run ends with ``code``."""
        assert not re.search(r"/docker\b", SCRIPT.read_text()), f"{SCRIPT} names docker by a path"
        log.unlink(missing_ok=True)
        env = {"PATH": str(fake), "FAKE_STATE": str(state), "FAKE_DOCKER_FAIL": fail, "FAKE_DOCKER_CODE": str(code)}
        if password is not None:
            env["TEMPORAL_POSTGRES_PWD"] = password
        return subprocess.run([shutil.which("bash"), str(SCRIPT), *args], env=env, cwd=tmp_path, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return type("Schema", (), {"run": staticmethod(run), "calls": staticmethod(calls),
                               "argvs": staticmethod(lambda: [call["argv"] for call in calls()])})


def _update(database, schema_dir):
    """The one docker command for ``database``, from the image's schema files under ``schema_dir``."""
    return ["run", "--rm", "--network", "host", "-e", "SQL_PASSWORD", IMAGE,
            "temporal-sql-tool", "--plugin", "postgres12", "--endpoint", "127.0.0.1", "--port", "5432",
            "--user", "temporal", "--database", database,
            "update-schema", "--schema-dir", f"/etc/temporal/schema/postgresql/v12/{schema_dir}/versioned"]


def test_both_databases_are_updated_with_the_pinned_image(schema):
    result = schema.run("1.30.1")
    assert result.returncode == 0, result.stdout
    assert schema.argvs() == [_update("temporal", "temporal"), _update("temporal_visibility", "visibility")]
    # The tool's lines name no database, so the script's own line before each run does.
    assert result.stdout.splitlines() == [
        "temporal: updating to the schema of Temporal 1.30.1", "UpdateSchemaTask done",
        "temporal_visibility: updating to the schema of Temporal 1.30.1", "UpdateSchemaTask done"]


@pytest.mark.parametrize("fail", ["", "temporal", "temporal_visibility"])
def test_the_password_goes_by_name_only(schema, fail):
    result = schema.run("1.30.1", fail=fail)
    assert PASSWORD not in result.stdout
    assert schema.calls()
    for call in schema.calls():
        argv = call["argv"]
        assert argv[argv.index("-e") + 1] == "SQL_PASSWORD" and call["password"] == PASSWORD
        assert [word for word in argv if PASSWORD in word or re.match(r"SQL_PASSWORD=|--?(pw|password)\b", word)] == []


def test_no_destructive_subcommand_or_quiet_flag(schema):
    """temporal-sql-tool's other commands (setup-schema, create-database, drop-database), what makes them overwrite or
    not ask, and the flag that hides an error, by their long and short names."""
    assert schema.run("1.30.1").returncode == 0
    forbidden = {"setup-schema", "setup", "create-database", "create", "drop-database", "drop", "--overwrite", "-o",
                 "--force", "-f", "--quiet", "-q"}
    assert len(schema.argvs()) == 2 and not [argv for argv in schema.argvs() if forbidden & set(argv)]
    # Nor in a branch that this run did not take.
    code = "\n".join(line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
    assert code.count("update-schema") == 1
    assert re.findall(r"\b(?:setup|create|drop|overwrite|force|quiet)\b", code) == []


@pytest.mark.parametrize("args, password, reason", [
    pytest.param((), PASSWORD, "usage: ", id="no version"),
    pytest.param(("",), PASSWORD, "usage: ", id="an empty version"),
    pytest.param(("1.31.0",), PASSWORD, "one of: 1.30.1", id="a version without an image"),
    pytest.param(("1.30",), PASSWORD, "one of: 1.30.1", id="a version without its patch"),
    pytest.param(("@",), PASSWORD, "one of: 1.30.1", id="the subscript for every version"),
    pytest.param(("1.30.1", "1.31.0"), PASSWORD, "usage: ", id="two versions"),
    pytest.param(("1.30.1",), None, "refused: TEMPORAL_POSTGRES_PWD is not set", id="no password"),
    pytest.param(("1.30.1",), "", "refused: TEMPORAL_POSTGRES_PWD is not set", id="an empty password"),
])
def test_an_unknown_version_or_a_missing_password_runs_nothing(schema, args, password, reason):
    result = schema.run(*args, password=password)
    assert result.returncode == 2 and reason in result.stdout and PASSWORD not in result.stdout
    assert schema.calls() == []


@pytest.mark.parametrize("code", [1, 125], ids=["the tool fails", "docker fails"])
def test_a_failure_on_the_first_database_stops(schema, code):
    result = schema.run("1.30.1", fail="temporal", code=code)
    assert result.returncode == code and schema.argvs() == [_update("temporal", "temporal")]


def test_a_failure_on_the_second_database_fails_the_run(schema):
    assert schema.run("1.30.1", fail="temporal_visibility").returncode == 1
    assert [argv[argv.index("--database") + 1] for argv in schema.argvs()] == ["temporal", "temporal_visibility"]


def test_each_version_runs_its_own_image_by_digest():
    """A hand adds a line per upgrade. The tag must be the line's own version, since the image holds that version's
    schema files, and docker takes the image by its digest. The version the unit runs always has a line."""
    pins = SCRIPT.read_text().split("\ndeclare -A ADMIN_TOOLS=(\n", 1)[1].split("\n)\n", 1)[0].splitlines()
    versions = [re.fullmatch(r'  \[([\d.]+)\]="temporalio/admin-tools:\1@sha256:[0-9a-f]{64}"', pin) for pin in pins]
    assert all(versions), pins
    unit = (REPO / "ops" / "systemd" / "temporal.service").read_text()
    assert re.search(r"\btemporalio/server:([\d.]+)", unit).group(1) in [version.group(1) for version in versions]
