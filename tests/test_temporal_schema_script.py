"""ops/temporal_schema.sh, which updates the schema of Temporal's two databases, and the parts of its runbook that
depend on code, against a fake docker.

The script's PATH holds the fake docker alone, so no tool it calls by name is the host's. Nothing runs when the script
names docker by a path, and DOCKER_HOST names no daemon: the production guard does not see a child process's own calls.
The fake records each call's argv and the SQL_PASSWORD in its environment, and prints the line temporal-sql-tool ends on.
"""
import json
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.status import IDLE_BLOCKING
from ops import restore_drill as drill

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "temporal_schema.sh"
RUNBOOK = REPO / "docs" / "runbooks" / "temporal-schema.md"
IMAGE = "temporalio/admin-tools:1.30.1@sha256:4db77a7fd8a7663dfabce417d861117ad82ab88edc1bb8667d3b317d50d42cd3"
# A dummy password: docker must get it by name, and nothing may show it.
PASSWORD = "dummy-temporal-password-" + secrets.token_hex(8)

FAKE_DOCKER = f"#!{sys.executable}\n" + r'''
"""docker, as far as the script and the runbook's rehearsal use it. Each call's argv, the SQL_PASSWORD in its
environment (null when unset) and what `exec -i` reads go to ${FAKE_STATE}/docker.log. FAKE_DOCKER_FAIL=<database> ends
the schema tool's run on that database with FAKE_DOCKER_CODE."""
import json, os, sys
argv = sys.argv[1:]
call = {"argv": argv, "password": os.environ.get("SQL_PASSWORD")}
if argv[:2] == ["exec", "-i"]:
    call["stdin"] = sys.stdin.read()
with open(os.path.join(os.environ["FAKE_STATE"], "docker.log"), "a") as log:
    log.write(json.dumps(call) + "\n")
if "temporal-sql-tool" in argv:
    if argv[argv.index("--database") + 1] == os.environ.get("FAKE_DOCKER_FAIL"):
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

    def bash(script, *args, **env):
        """``script`` with ``args``, its output in one stream as an operator sees it."""
        for file in (SCRIPT, script):    # what is pasted runs the script too
            assert not re.search(r"/docker\b", file.read_text()), f"{file} names docker by a path"
        log.unlink(missing_ok=True)
        return subprocess.run([shutil.which("bash"), str(script), *args], cwd=tmp_path, text=True, timeout=60,
                              env={"PATH": str(fake), "FAKE_STATE": str(state),
                                   "DOCKER_HOST": f"unix://{state}/no-daemon.sock", **env},
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def run(*args, password=PASSWORD, fail="", code=1):
        """The script with ``args``; ``password`` None leaves TEMPORAL_POSTGRES_PWD unset, and ``fail`` names the
        database whose run ends with ``code``."""
        env = {} if password is None else {"TEMPORAL_POSTGRES_PWD": password}
        return bash(SCRIPT, *args, FAKE_DOCKER_FAIL=fail, FAKE_DOCKER_CODE=str(code), **env)

    def paste(commands):
        """``commands`` of the runbook, with the plain tools they use beside the fake docker."""
        for tool in ("bash", "ls", "sed", "sleep", "sort", "tail", "timeout"):
            (fake / tool).symlink_to(shutil.which(tool))
        (tmp_path / "pasted.sh").write_text(commands)
        return bash(tmp_path / "pasted.sh")

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return type("Schema", (), {"run": staticmethod(run), "paste": staticmethod(paste), "calls": staticmethod(calls),
                               "argvs": staticmethod(lambda: [call["argv"] for call in calls()])})


def _update(database, schema_dir, network="host"):
    """The one docker command for ``database``, from the image's schema files under ``schema_dir``."""
    return ["run", "--rm", "--network", network, "-e", "SQL_PASSWORD", IMAGE,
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


USAGE = "usage: ops/temporal_schema.sh <Temporal server version>, one of: "


@pytest.mark.parametrize("args, password, reason", [
    pytest.param((), PASSWORD, USAGE, id="no version"),
    pytest.param(("",), PASSWORD, USAGE, id="an empty version"),
    pytest.param(("1.29.0",), PASSWORD, USAGE, id="a version without an image"),
    pytest.param(("1.30",), PASSWORD, USAGE, id="a version without its patch"),
    pytest.param(("@",), PASSWORD, USAGE, id="the subscript for every version"),
    pytest.param(("1.30.1", "1.29.0"), PASSWORD, USAGE, id="two versions"),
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


def _blocks(heading):
    """The shell blocks under the runbook's ``heading``."""
    section = RUNBOOK.read_text(encoding="utf-8").split(f"\n### {heading}\n", 1)[1].split("\n##", 1)[0]
    return re.findall(r"```bash\n(.*?)```", section, re.S)


def test_the_rehearsal_reaches_only_its_own_container(schema, tmp_path):
    """The runbook's rehearsal and its clean-up as an operator pastes them, but for the version and the two paths. It
    runs the script with the container's network put in place of the host's, so docker's options reworded in the script
    alone would send the rehearsal to production's databases."""
    for stamp in ("20261223T031501Z", "20261224T031501Z"):
        (tmp_path / "backups" / stamp).mkdir(parents=True)
        for database in ("temporal", "temporal_visibility"):
            (tmp_path / "backups" / stamp / f"{database}.dump").write_text(f"{database} of {stamp}")
    commands = re.sub(r"^T=.*$", "T=1.30.1", "".join(_blocks("4. Rehearsal")), flags=re.M)
    for ours, here in (("/root/.openclaw/rmp/ops/", f"{REPO}/ops/"),
                       ("/root/.openclaw/rmp/data/backups/", f"{tmp_path}/backups/")):
        assert commands.count(ours) == 1, ours
        commands = commands.replace(ours, here)
    result = schema.paste(commands)
    assert result.returncode == 0 and "ready\n" in result.stdout, result.stdout
    container = "rmp-temporal-rehearsal"
    started, *updates = [argv for argv in schema.argvs() if argv[0] == "run"]
    # No network, no published port, nothing mounted, and production's Postgres version.
    assert started == ["run", "-d", "--name", container, "--network", "none", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
                       "postgres:16.16"]
    assert updates == [_update("temporal", "temporal", network=f"container:{container}"),
                       _update("temporal_visibility", "visibility", network=f"container:{container}")]
    # Between the start and the updates, each database comes from its own dump in the newest backup.
    assert [call.get("stdin") for call in schema.calls() if call["argv"][0] == "run" or "stdin" in call] == [
        None, "temporal of 20261224T031501Z", "temporal_visibility of 20261224T031501Z", None, None]
    assert all(container in " ".join(argv) for argv in schema.argvs())
    assert schema.argvs()[-1] == ["rm", "-f", "-v", container]


def test_the_idle_check_names_every_busy_status_and_coding_unit():
    """A status or a unit that the runbook's check leaves out would let a restart of Temporal end that work."""
    [check] = _blocks("Is Aura idle")
    [statuses] = re.findall(r"status IN \(([^)]*)\)", check)
    assert set(re.findall(r"'(\w+)'", statuses)) == IDLE_BLOCKING
    assert set(re.findall(r"'(aura-[^']*)'", check)) == set(drill.CODING_UNITS)
