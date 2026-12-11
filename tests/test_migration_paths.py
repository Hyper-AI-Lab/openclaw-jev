"""The paths a schema change may take (specs/WP-26.md). Until WP-26 batch 6 lands the schema conventions, ordering
rule 44 freezes rmp_db's schema: the baseline is the only revision, and the instructions Aura's sessions read say so
(WP26-30). Table and index DDL lives in app/db/migrations/ only (WP26-10, D-19)."""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MIGRATIONS = REPO / "app" / "db" / "migrations"
VERSIONS = MIGRATIONS / "versions"
SCHEMA_FREEZE = (
    "Until the schema conventions land (WP-26 batch 6), no PR changes the database schema: no Alembic revision in "
    "`app/db/migrations/versions/`, and no change in `app/db/models.py` to a table, to a column's presence, type, "
    "nullability or server default, to an index or to a constraint (ordering rule 44). Python-side `default=` and "
    "`onupdate=` arguments are not schema and are not frozen.")
# SQL's table and index statements.
DDL = re.compile(rb"ALTER\s+TABLE|CREATE\s+TABLE|CREATE\s+(UNIQUE\s+)?INDEX|DROP\s+(TABLE|INDEX|EXTENSION)",
                 re.IGNORECASE)
# SQLAlchemy's metadata.create_all and drop_all, called or passed on (init_db ran
# conn.run_sync(Base.metadata.create_all)), and every name ending in them, as create_all( and drop_all( would match
# _create_all(engine) or recreate_all(engine). create_all_tables is another name.
METADATA_DDL = re.compile(rb"(create|drop)_all\b", re.IGNORECASE)
# TRANSCRIPT_TABLE is a marker string the preflight looks for in OpenClaw's dist (the gateway's own transcript store),
# not DDL on rmp_db. The file is exempt from the SQL statements only.
NOT_DDL = ("ops/openclaw_preflight.py",)


def test_the_instructions_name_the_schema_freeze():
    for name in ("CLAUDE.md", "CONTRIBUTING.md"):
        assert SCHEMA_FREEZE in " ".join((REPO / name).read_text(encoding="utf-8").split()), name


def test_no_revision_beyond_the_baseline_until_wp26_batch_6():
    # A revision would pass every other test and ship before the deploy has a migration step to run it (WP-26 D-3).
    # A model change without one fails test_the_models_differ_from_head_by_the_known_drift_only where compare_metadata
    # sees it; a server default, a CHECK or an index predicate only the instructions above and review hold until
    # batch 6's models-against-head test. Batch 6, which adds 0002-0005, removes this test.
    assert sorted(path.name for path in VERSIONS.glob("*.py")) == ["0001_baseline.py"]


def test_no_table_or_index_ddl_outside_the_migrations():
    # A DDL path that bypasses Alembic makes drift; the hand-run ops/migrate_task_registry_schema.sh made part of
    # live's, and init_db's create_all and _MIGRATIONS ran at every API start until WP-26 batch 2 (D-19).
    found = []
    for path in sorted(path for root in ("app", "ops") for path in (REPO / root).rglob("*")
                       if path.is_file() and "__pycache__" not in path.parts and MIGRATIONS not in path.parents):
        name = path.relative_to(REPO).as_posix()
        # Its bytes: a file that is not UTF-8 text is searched too, not skipped.
        source = path.read_bytes()
        for pattern in (METADATA_DDL,) if name in NOT_DDL else (DDL, METADATA_DDL):
            for match in pattern.finditer(source):
                line = source.count(b"\n", 0, match.start()) + 1
                found.append(f"{name}:{line}: {match.group(0).decode()}")
    assert found == [], "table or index DDL outside app/db/migrations/:\n" + "\n".join(found)
