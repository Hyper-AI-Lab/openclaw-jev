# Schema Migrations Runbook

`rmp_db`'s schema is one chain of Alembic revisions, `app/db/migrations/versions/`, run only through `python -m app.db.migrate`. Every deploy runs it for its head, and a full restore for the checkout. Everything a person does to the schema by hand is on this page.

- **Revisions only add** (ordering rule 17), so the code that serves now also runs on the new schema, and a rollback leaves the schema where it is. Nothing downgrades `rmp_db`.
- **A revision that committed on `rmp_db` is never edited.** Its fix is a new revision.
- **Until WP-26 batch 6 is deployed, no PR changes the schema** (ordering rule 44).
- **An idle window**, below, is a time with no active user task and no coding job, outside 03:00-03:45 UTC, when the nightly backup runs.
- **`<task>`** in a path is `main` for a deploy of GitHub's `main`, and the coding task's id for a reviewed job.

## The deploy's migration step

Once Aura is idle and the deploy holds the code-reload lock, before it stops any unit, it runs the head's own `python -m app.db.migrate upgrade` on the venv the head will run on. The old code still serves meanwhile. At head, the step writes nothing and takes a few seconds. A rollback never runs it.

What it prints is in `/srv/aura-code/runs/<task>/deploy.log`:

| Line | Meaning |
|---|---|
| `migrate: state <state> <revision>` | Where `rmp_db` is. `at_head`: nothing to write. `behind`: revisions to write. `ahead`: at a revision the head does not have ([below](#rmp_db-ahead-of-main)). `pre_alembic`: tables but no revision, as in a dump taken before production was stamped (2026-12-02). `empty`: no table. The revision is `none` for the last two |
| `migrate: preflight: …` | What a write would meet: the backup root, its newest backup with its age and problems, open `pg_dump` sessions, holders of the advisory lock 7052310001, and the clock against the backup window. Every run prints them; they stop only a run that has something to write |
| `migrate: committed <revision> (<seconds> s)` | The revision is in `rmp_db` for good, whatever follows: each commits in a transaction of its own. `(stamp)` instead of the seconds: the baseline's stamp, which writes only that revision's id |
| `migrate: at head <revision>` | Every revision of the head is in `rmp_db` |
| `migrate: drift: …` | One difference from the head's `head.json`: `+` only in `rmp_db`, `-` only in `head.json`, `~` different in the two. `(allowed)` marks an expected one. Without any: `migrate: no drift from head.json` |
| `migrate: <revision> failed: …` | The revision's error, with the sessions that blocked it (`migrate: blocker:`) and the indexes that are INVALID (`migrate: invalid indexes:`). After a lock timeout or a deadlock it is tried up to three more times (`migrate: retrying`) |
| `migrate-result: {…}` | The last line: `state`, `from`, `to`, `applied`, `drift` and `error` as JSON |

**Drift never fails a deploy.** A line without `(allowed)` adds a sentence to the summary of a `deployed` result, which reaches Kirill only when that result sends him a note for another reason. So read the lines after every deploy that changed the schema. While `rmp_db` is ahead, they show what the newer revisions added.

**The result's `schema`:** a `deployed` or `rolled_back` result carries it, in `/srv/aura-code/runs/<task>/result.json` and in the `coding.deploy` event. It covers every launch of the run: `from` is where `rmp_db` was before the run's first step, `to` where it is now, and `applied` lists each revision the run wrote, with its seconds. The summary of every result names a move, `failed`, `blocked` and `postponed` included.

**How the step ends:**

| Exit code | Why | What the deploy does |
|---|---|---|
| 0 | `rmp_db` is at head, or ahead of it and lacks nothing the head needs | It goes on |
| 75 | Not now: the backup window, a `pg_dump` session, another run that holds the advisory lock, or a data revision without a backup newer than 6 h | The run waits and tries again at the launcher's next pass. No attempt is counted |
| 1 | An error: a revision failed, there is no backup newer than 30 h without problems, `rmp_db` has no tables, or it is ahead and lacks something the head needs (`migrate: lacking:`) | An attempt is counted, and the next idle pass tries again. The third ends the run `failed`, with a note to Kirill when it was GitHub's `main` |
| 3 | The gate refused the stamp: an `rmp_db` without a revision differs from `baseline.json` (`migrate: gate:`) | As for 1 |

A step that is killed, after 30 minutes or with its unit, counts as an attempt too. After any of these, no unit has stopped and the live code has not moved, but the revisions that committed stay, and the `failed` summary says how far they moved `rmp_db`.

**After a unit died without a word** (`SIGKILL`, the OOM killer), `/srv/aura-code/runs/<task>/migrate.out` holds what its step printed until then. The next launch reads it before it runs a step of its own, so the result still names the move. The file stays until a new run of the task is queued:

```bash
grep -E '^migrate: (state|committed) |^migrate-result: ' /srv/aura-code/runs/main/migrate.out
```

## A run that waits before the lock

A head that adds or edits revision files which the run's own steps have not applied waits before it takes the code-reload lock and before it builds or copies anything:

- out the backup window, 03:00-03:45 UTC;
- until the newest backup is newer than 28 h and has no problems (the step itself needs 30 h);
- when one of the files is a data revision (`KIND = "data"`), until the newest backup is newer than 4 h (the step needs 6 h).

A head that only deletes revision files, such as a revert, waits for none of these: its step has nothing to write.

While Aura is idle, the launcher starts a waiting run again about once a minute, and each launch checks again. A wait counts no attempt. Its reason is the `waiting:` line in `deploy.log`, and `waiting` in the run's state. This names every run that waits (`No such file` means that no run is queued):

```bash
jq -r 'select(.waiting) | "\(input_filename): \(.waiting)"' /srv/aura-code/runs/*/deploy-state.json
```

A run that is still queued after 2 hours ends `postponed` the next time Aura is busy, and its note ends with what it was waiting for; the watcher then queues GitHub's `main` again. After 3 hours the `main_deployed` check fails too. It names no cause: look at `waiting`.

**A fresh verified backup ends both waits for a backup.** The next launch finds it:

```bash
systemctl start rmp-backup.service    # returns once the backup is made
cd /root/.openclaw/rmp && NEWEST="$(ls -1d data/backups/2*/ | sort | tail -1)" && echo "$NEWEST"
jq -c .failures "${NEWEST}manifest.json"                              # []
venv/bin/python -m app.production.backup_manifest verify "$NEWEST"    # prints nothing and exits 0
```

**When no backup without problems can be made,** the wait has no end of its own: a failure of any component counts, not only `rmp_db`'s. Either repair the component that fails ([backup-restore.md](backup-restore.md)) and take a fresh verified backup, or revert the PR whose revision waits. The revert itself waits for nothing, but the launcher starts a reviewed job's run before GitHub's `main`, and that run waits too when its merge carries the revision. So when the command above also names a coding task, abort its run; its change is on GitHub's `main` already and goes live with the revert:

```bash
cd /root/.openclaw/rmp && venv/bin/python -c 'from app.coding import deploy; print(deploy.abort_run("<task>"))'
```

The job's task then closes itself within about 4 hours, with a note that its deploy never reported back.

**A revision that is applied already can be waited for again,** because a new run does not know what an earlier run applied. That happens to a head that is queued again after `postponed`, and to the PR that re-lands the files of a rolled-back revision PR. Both meet the window and both backup waits; the window's end, or a fresh verified backup, ends them.

**Before a revision PR merges,** take the fresh verified backup in an idle window and merge within 2 hours of it. When its data revision is not applied 4 hours after that backup, take another.

**An approved coding job never ships a schema change.** One whose range touches anything in `app/db/migrations/`, or `app/db/migrate.py`, `app/db/revision_kind.py`, `app/db/fingerprint.py` or `app/db/fingerprint.sql`, ends `blocked` before it lands: it would be live before anyone could take the backup above. The change comes back as a pull request through the programme's queue.

## Read-only checks

Look at the live schema only in this form: `psql` as `postgres`, in a session that cannot write. No Python process is started with `/etc/rmp/rmp.env` for a read, which rules out the wrapper's own `check` and `current` here.

**The revision:**

```bash
sudo -u postgres psql -d rmp_db -X -A -c "SET default_transaction_read_only=on" -c "SELECT version_num FROM alembic_version"
```

**The schema against the deployed tree's `head.json`:** run the fingerprint's query, save what it prints, and compare it offline, without a database or an environment file:

```bash
cd /root/.openclaw/rmp
sudo -u postgres psql -d rmp_db -X -A -c "SET default_transaction_read_only=on" -c "$(cat app/db/fingerprint.sql)" > /root/.cache/rmp_db.fingerprint
env -i PATH=/usr/bin:/bin venv/bin/python -m app.db.fingerprint --compare app/db/migrations/head.json \
  --from-file /root/.cache/rmp_db.fingerprint --allow-extension vector
```

It prints one line per difference, like the step's drift lines, and exits 0 when each is `(allowed)`, 3 when one is not. `+ extension vector (allowed)` is the one expected line while production still has that unused extension.

## Hand DDL

A statement that a person runs on `rmp_db` (a rollback, a revision's recorded undo, an incident step) runs only in the hand-DDL form, in an idle window:

```bash
flock -w 600 /run/rmp-code-reload.lock sudo -n -u postgres psql -d rmp_db -X -v ON_ERROR_STOP=1 \
  -c "SET lock_timeout = '5s'" -c "<statement>"
```

- **The lock** keeps a deploy, a code reload and a restore from running meanwhile.
- **After a `55P03`** (`lock_not_available`), nothing changed: run it again by hand. Never leave the `lock_timeout` out: a statement that waits behind a long transaction (a reconciler pass holds `tasks` across its Temporal calls) stalls every reader and writer of the table that comes after it.
- **`CREATE INDEX CONCURRENTLY` and `DROP INDEX CONCURRENTLY`** let reads and writes through, and a lock timeout would leave an INVALID index. They run with `-c "SET statement_timeout = '10min'"` in place of the `lock_timeout`.
- **An INVALID index** that a failed one leaves is dropped first, with `DROP INDEX CONCURRENTLY IF EXISTS <index>` in the same form, before the build runs again.

Then run the read-only checks above.

## `upgrade` by hand

`python -m app.db.migrate upgrade` is the one command on this page that connects to `rmp_db` with RMP's own credentials. It runs as a transient unit, for which systemd reads `/etc/rmp/rmp.env` (you never do), under the code-reload lock. For the deployed tree:

```bash
flock -w 600 /run/rmp-code-reload.lock systemd-run --wait --pipe --collect --unit=rmp-manual-migrate \
  -p WorkingDirectory=/root/.openclaw/rmp -p Environment=PYTHONPATH=/root/.openclaw/rmp -p EnvironmentFile=/etc/rmp/rmp.env \
  /root/.openclaw/rmp/venv/bin/python -m app.db.migrate upgrade
```

It prints the lines and exits with the codes above. It writes only outside the backup window and over a backup newer than 30 h without problems (6 h for a data revision).

**The manual ship** (specs/WP-09.md §0) moves the live tree without the deploy unit, so nothing runs the head's revisions for it. When its head has pending revisions, run the head's own wrapper after the fetch and before the fast-forward:

```bash
H=<sha>; T=/root/.cache/rmp-manual-migrate/$H; rm -rf "$T" && mkdir -p "$T"
git -C /root/.openclaw/rmp archive "$H" app | tar -x -C "$T"
flock -w 600 /run/rmp-code-reload.lock systemd-run --wait --pipe --collect --unit=rmp-manual-migrate \
  -p WorkingDirectory="$T" -p Environment=PYTHONPATH="$T" -p EnvironmentFile=/etc/rmp/rmp.env \
  <the venv the head will run on>/bin/python -m app.db.migrate upgrade
```

That venv is the one `readlink -f /root/.openclaw/rmp/venv` names, unless the head changes `requirements.txt` or `requirements-dev.txt`. Fast-forward only after exit 0. After any other exit the live tree has not moved: wait out a 75, and fix the cause of a 1 or a 3 first.

**A database without tables** is built only by `python -m app.db.migrate upgrade --allow-empty`, for a new install (`README.md`). In production, an `rmp_db` without tables is an incomplete restore or a wrong URL, so the deploy's step and the restore refuse it. Never pass `--allow-empty` to get past that.

## After a restore

`ops/restore_backup.sh` runs `python -m app.db.migrate upgrade --after-restore` itself, as the unit `rmp-restore-migrate`, before it starts anything ([backup-restore.md](backup-restore.md)). `--after-restore` leaves out only the backup window and the backup checks: the database is the backup it has just verified.

- **A dump taken before the stamp** (`pre_alembic`) must equal `baseline.json`, but for the `vector` extension. It is then stamped `0001_baseline` and gets every later revision. Otherwise each difference is a `migrate: gate:` line, and nothing is written.
- **A dump at an older revision** gets the ones it lacks.
- **A dump at a revision the checkout does not have** is left as it is, or refused when the checkout needs a table, a column, a unique index, a foreign key or a CHECK that it lacks (`migrate: lacking:`).

A failure leaves every unit stopped. Once its cause is fixed, run the command the restore printed again, and only then the `systemctl start` command it printed.

## rmp_db ahead of main

After a rollback or a revert of a PR that carried revisions, `rmp_db` stays at a revision `main` does not have. Every later deploy's step then writes nothing and says so in its summary: `rmp_db is at <revision>, which this tree does not have; no revision ran.`

- **No PR that adds a revision merges meanwhile** (ordering rule 46), except the one that re-lands the reverted revision files byte for byte: the same names and the same contents, since `rmp_db` has run them. New revisions chain after them. Another revision would never run on `rmp_db`, and the step refuses a head that needs what `rmp_db` lacks.
- **A foreign key or a CHECK that was dropped by hand** makes the step refuse every head but that re-land, for as long as it is missing: the reverted tree's `head.json` has it too. Put it back in the form of [Hand DDL](#hand-ddl), before the re-land or with it: first `ALTER TABLE <table> ADD CONSTRAINT <name> <definition> NOT VALID`, then `ALTER TABLE <table> VALIDATE CONSTRAINT <name>`.

## A step that fails on every deploy

A revision that fails once usually fails again: rows violate its constraint, or a helper refuses. Every later head of GitHub's `main` carries it, Aura's changes included, so nothing deploys until a PR clears it.

1. Read the error in Kirill's `failed` note, then the `migrate:` lines before it in `/srv/aura-code/runs/main/deploy.log`.
2. Clear it one of two ways:
   - **Revert the PR** that carries the revision. The revision never committed on `rmp_db`, so the revert's step finds the database at the revision before it, or ahead when others of that PR committed, and goes on. The revert waits for no backup.
   - **Fix forward:** edit the revision, which is allowed only because it never committed on `rmp_db`, or fix its cause. A change to rows is Kirill's decision.
3. An INVALID index the step named is dropped by the revision's next attempt. To drop it sooner, run `DROP INDEX CONCURRENTLY IF EXISTS <index>` in the form of [Hand DDL](#hand-ddl), with Kirill's OK.

**When the step itself is broken,** and not a revision, `deploy.log` has no `migrate: state` line for the launch:

- **No `migrate:` line and no output of the wrapper at all:** the fault is in the deployed `app/coding/deploy.py`, whose step runs for every head, a revert's and a fix's included. No PR can deploy its way out, so the fix ships through the manual ship (above).
- **The wrapper printed something and stopped before its `migrate: state` line** (an import error, say): the wrapper is the head's own. A PR whose head has a working one deploys through the step; a revert does only when the tree it goes back to has one. Otherwise the fix ships through the manual ship.

**While the deployed `deploy.py` has no migration step** (after a revert of WP-26 batch 4), no PR that adds a revision merges until the step is back (ordering rule 46): the new code would start on a schema without its tables and columns. The one exception is a PR that ships through the manual ship with the command above.
