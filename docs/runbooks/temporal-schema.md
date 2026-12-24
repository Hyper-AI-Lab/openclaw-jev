# Temporal Schema Runbook

Temporal keeps its state in two databases on this host's Postgres: `temporal` holds the workflows and their histories, `temporal_visibility` the index behind the workflow lists. Every server version needs a certain schema version in both. Only `ops/temporal_schema.sh` changes that schema, and only an operator runs it, to upgrade Temporal. `rmp_db`'s schema has its own runbook, [schema-migrations.md](schema-migrations.md).

- **The schema first, then the server.** A server refuses to start on a schema older than it needs, and runs on a newer one. So the schema is updated while the old server serves, and if the new server fails, the old one comes back on the new schema.
- **One minor version at a time,** after the newest patch of the minor that runs. Each is an [upgrade](#an-upgrade) of its own.
- **`NUM_HISTORY_SHARDS` stays unset,** in an upgrade and in any rebuild. Temporal fixes the number of history shards at its first start on a database, and these databases have the default, 4.
- **Kirill's OK comes first (K-4)** for every step that stops or restarts Temporal, because Aura is offline meanwhile. Each of those steps says so.
- **An idle window** is a time with no active user task and no coding job, outside 03:00-03:45 UTC, when the nightly backup runs ([how to check](#is-aura-idle)).

## The script

Run it only in this form, in an idle window. systemd reads the password's file (you never do), and while the script runs, the code-reload lock keeps a deploy, a code reload and a restore out:

```bash
T=1.30.1    # a Temporal server version with a line in the script's ADMIN_TOOLS
flock -w 600 /run/rmp-code-reload.lock systemd-run --wait --pipe --collect --unit=rmp-temporal-schema \
  -p EnvironmentFile=/etc/openclaw/openclaw.env /bin/bash /root/.openclaw/rmp/ops/temporal_schema.sh "$T"
```

It runs `temporal-sql-tool update-schema` from that version's own admin-tools image, first on `temporal`, then on `temporal_visibility`, and stops at the first error. It restarts nothing. Never call `temporal-sql-tool` by hand: its other commands create, reset or drop a database.

For each database it prints `<database>: updating to the schema of Temporal <T>`, then the tool's log. How it ends, before the summary that `systemd-run` adds:

| Last lines, exit code | Meaning, and what to do |
|---|---|
| `UpdateSchemaTask done` for both databases, 0 | Both have the schema T needs. The log says what that took: `found zero updates from current version <v>` when nothing was written, `Schema updated from <v> to <w>` for each version applied |
| `Unable to update SQL schema.` or `Unable to connect to SQL database.` with the error, 1 | The tool failed on the database named last: [what to do](#if-the-schema-step-fails) |
| `docker: …`, 125 | Docker did not start the tool for the database named last, for the reason it gives. Fix that, then run the command again |
| `usage: …` or `refused: …`, 2 | Nothing ran. The deployed script has no line for T ([step 1](#1-plan) adds it), or the environment file has no `TEMPORAL_POSTGRES_PWD` |
| Nothing at all, after 10 minutes, 1 | Nothing ran: a deploy, a code reload or a restore held the lock. Run the command again once it has ended |
| `Unit rmp-temporal-schema.service was already loaded …`, 1 | An earlier run is still going. A Ctrl-C ends only the waiting, not the run: `systemctl status rmp-temporal-schema` shows it until it ends, and [the versions](#the-versions) show what it did |

**With the version that runs, it writes nothing,** which proves the script, the image and the password. That run needs only the idle window and last night's backup. For 1.30.1 it prints `found zero updates from current version 1.18`, then `… 1.13`, and [the versions](#the-versions) stay at 1.18 with 20 updates and 1.13 with 15. If it wrote something, stop: the databases did not have the schema their own server needs, and finding out why comes before anything else.

## Checks

Both only read.

### The versions

```bash
for db in temporal temporal_visibility; do
  sudo -u postgres psql -d "$db" -X -A -c "SET default_transaction_read_only=on" \
    -c "SELECT curr_version, (SELECT count(*) FROM schema_update_history) AS updates FROM schema_version"
done
```

With the schema of 1.30.1 the answers are `1.18|20` and `1.13|15`: the schema version, and the number of updates that made it. Each version the script applies adds one.

### Is Aura idle

```bash
date -u +%H:%M    # not between 03:00 and 03:45
sudo -u postgres psql -d rmp_db -X -A -c "SET default_transaction_read_only=on" \
  -c "SELECT id, status, task_type FROM tasks WHERE status IN ('created', 'running', 'pending_user_input')"    # (0 rows)
systemctl list-units --plain --no-legend --state=active,activating \
  'aura-claude-*' 'aura-verify-*' 'aura-collect-*' 'aura-direct-*' 'aura-deploy-*'    # prints nothing
```

A task whose `task_type` is `canary` or `heartbeat` does not count. Anything else is work in progress: wait until it has ended, then check again.

## An upgrade

`T` is the version you upgrade to, 1.31.7 in the examples: set it in every shell you use. Work in `tmux` or `screen`, so that a lost connection does not end a command halfway.

**Where you can stop:** until step 5 nothing in production changes. After step 6 the old server runs on the new schema, for as long as you like. Whenever you stop after step 5, do [step 9](#9-re-arm-the-watchdog) first. After a reboot, do [step 5](#5-quiesce) again before you go on: the watchdog's timer starts with the host.

### 1. Plan

1. Choose T: the newest patch of the minor that runs or, once that runs, the newest patch of the next minor. Read the [release notes](https://github.com/temporalio/temporal/releases) from the running version up to T for what an upgrade must do first, for changes to the server image's environment variables and dynamic config (`ops/systemd/temporal.service`, `ops/temporal/dynamicconfig/`), and for the SDK versions the server supports (`temporalio` in `requirements.in`).
2. Read T's digests from Docker Hub, and the schema versions T needs from its admin-tools image:

   ```bash
   T=1.31.7
   digest() { curl -fsS "https://hub.docker.com/v2/repositories/temporalio/$1/tags/$T" | jq -r .digest; }
   ADMIN_TOOLS="temporalio/admin-tools:$T@$(digest admin-tools)"; SERVER="temporalio/server:$T@$(digest server)"
   echo "$ADMIN_TOOLS"; echo "$SERVER"
   docker run --rm --network none "$ADMIN_TOOLS" sh -c \
     'cd /etc/temporal/schema/postgresql/v12 && grep ^const version.go && ls -d temporal/versioned/* visibility/versioned/*'
   ```

   Both names end in `@sha256:` and 64 hex digits; one that ends in `@` has no such tag. Then come `Version`, the one `temporal` needs, `VisibilityVersion`, the one `temporal_visibility` needs, and the directory of every version.
3. Compare the two with [the versions](#the-versions) of the databases. When they are the same, as between patches of one minor, T brings no new schema: leave out step 4, and step 6 writes nothing. Otherwise read the manifest and the SQL in each directory above the databases' versions; for 1.31.7, from 1.18 and 1.13, that is:

   ```bash
   docker run --rm --network none "$ADMIN_TOOLS" sh -c \
     'cd /etc/temporal/schema/postgresql/v12 && tail -n +1 temporal/versioned/v1.19/* visibility/versioned/v1.14/*'
   ```

   Go on only when all of it is **additive**: new tables, new indexes, and new columns that are nullable, generated or have a default. The old server then works on during step 6, and can come back after it. When something that exists is dropped, renamed or retyped (other than an index that the same file creates again), stop: this runbook does not cover that upgrade.
4. The pull request for T adds its line to `ADMIN_TOOLS` in `ops/temporal_schema.sh`, with the admin-tools name printed above, and gives the server's name and your reading of the SQL in its description. Its deploy restarts nothing.

### 2. Preflight

Everything here only reads. [The versions](#the-versions) are the ones the plan compared, [Aura is idle](#is-aura-idle), and:

```bash
docker inspect --format '{{.Config.Image}}' temporal-server    # the server the plan started from: temporalio/server:1.30.1
grep -F "[$T]=" /root/.openclaw/rmp/ops/temporal_schema.sh     # T's line: step 1's pull request is deployed
```

If anything differs, go back to step 1.

### 3. Backup

Take a fresh verified backup with the block of that name in [schema-migrations.md](schema-migrations.md#a-run-that-waits-before-the-lock), and note its directory. The rehearsal restores its `temporal.dump` and `temporal_visibility.dump`, and they are the [last resort](#last-resort-the-dumps).

### 4. Rehearsal

Update a copy of both databases first: the backup's dumps, in a throwaway Postgres of production's version (`SHOW server_version`: 16.16). The container has no network, so nothing else reaches the copy, and nothing in this block can reach production's Postgres. The script runs as deployed, with that container's network in place of the host's; it insists on a password, but this server asks for none.

```bash
T=1.31.7    # your T, not the example's
B="$(ls -1d /root/.openclaw/rmp/data/backups/2*/ | sort | tail -1)"; echo "$B"    # step 3's backup
docker run -d --name rmp-temporal-rehearsal --network none -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16.16
timeout 60 bash -c 'until docker exec rmp-temporal-rehearsal pg_isready -q -h 127.0.0.1; do sleep 1; done' && echo ready
docker exec rmp-temporal-rehearsal createuser -U postgres temporal
for db in temporal temporal_visibility; do
  docker exec -i rmp-temporal-rehearsal pg_restore -U postgres --create --exit-on-error -d postgres < "$B$db.dump"
done
TEMPORAL_POSTGRES_PWD=rehearsal bash <(sed 's/--network host/--network container:rmp-temporal-rehearsal/' \
  /root/.openclaw/rmp/ops/temporal_schema.sh) "$T"
for db in temporal temporal_visibility; do
  docker exec rmp-temporal-rehearsal psql -U postgres -d "$db" -X -A -c "SELECT curr_version FROM schema_version"
done
```

It prints `ready`, then [the script](#the-script)'s output with a `Schema updated from <v> to <w>` for each new version, then the versions T needs. Step 6 prints the same and takes about as long. If anything fails, nothing in production has changed: without `ready`, `docker logs rmp-temporal-rehearsal` says why; an error of the tool goes back to step 1.

Then remove the container and the copy in it, also before another try:

```bash
docker rm -f -v rmp-temporal-rehearsal
```

### 5. Quiesce

```bash
systemctl stop rmp-temporal-watchdog.timer
systemctl is-active rmp-temporal-watchdog.service    # inactive
```

A watchdog probe that finds Temporal down restarts Temporal and RMP, and its full recovery ends every running workflow. `activating` means that a probe is running: ask again until it says `inactive`. `failed` means that the last one failed: `journalctl -u rmp-temporal-watchdog.service -n 30` says why. Do step 9 then, and go on only once Temporal is healthy.

**The code-reload lock,** `/run/rmp-code-reload.lock`, keeps a deploy, a code reload and a restore out of the steps below. Do not hold it by hand across them: each command that needs it takes it (`flock` waits up to 10 minutes; `ops/install_units.py --apply` and the restore refuse while another holds it), and step 7's pull request cannot deploy while it is held. Merge nothing else before step 9.

### 6. The schema

In the idle window, run [the script](#the-script) with your T, not the example's. Then read [the versions](#the-versions): they are the rehearsal's, with one update more for each version applied. The old server runs on, on the new schema. If the script fails: [what to do](#if-the-schema-step-fails).

### 7. The server

**Kirill's OK first (K-4).** Temporal restarts, and Aura is offline until it answers again.

1. Merge the pull request that puts the server's name from step 1, tag and digest, into `ops/systemd/temporal.service`, and T into the `temporal` row of `ARCHITECTURE.md`. Its deploy installs no unit file. Never merge it before step 6: once the file is installed, Temporal's next start is the new server's, which refuses the old schema.
2. Once it is deployed, pull the image the file names, so that the restart does not wait for the download:

   ```bash
   docker pull "$(grep -o 'temporalio/server:[0-9a-z.:@]*' /root/.openclaw/rmp/ops/systemd/temporal.service)"
   ```
3. Check again that [Aura is idle](#is-aura-idle). If step 3's backup is from an earlier window, take another and note its directory too.
4. Install the unit file as [ARCHITECTURE.md](../../ARCHITECTURE.md#systemd-services) describes. The dry run must list `changed: temporal.service` and no other file. Keep the `rollback:` line that `--apply --head <sha>` prints. From here on any start of Temporal, after a crash or a reboot too, is the new server's: restart it now, or run the `rollback:` line.
5. Restart Temporal, and with it `rmp-worker`, which requires it:

   ```bash
   systemctl reset-failed temporal.service
   flock -w 600 /run/rmp-code-reload.lock systemctl restart temporal.service &&
     bash /root/.openclaw/rmp/ops/wait_temporal.sh && systemctl start rmp-worker.service && echo up
   ```

`up` comes once Temporal answers and the worker runs, within two minutes. Nothing at all after 10 minutes means that a deploy, a code reload or a restore held the lock and nothing was restarted: run the block again once it has ended. Otherwise look at `journalctl -u temporal.service -n 50 --no-pager`. A `version mismatch` there means that a database has a schema older than the server needs: run [the script](#the-script) with T, then this block again. For anything else: [the previous server](#if-the-new-server-does-not-work).

`reset-failed` and the worker's start are for a server that did not come up: after ten starts within 10 minutes, systemd refuses to start Temporal again and leaves `rmp-worker` stopped, even once Temporal is back.

### 8. Verify

```bash
docker inspect --format '{{.Config.Image}}' temporal-server                               # T's image
/root/.temporalio/bin/temporal operator cluster health --address 127.0.0.1:7233           # SERVING
systemctl is-active temporal rmp-worker rmp-api                                           # active, three times
journalctl -u temporal.service --since=-15min --no-pager | grep -c "version mismatch"     # 0
systemctl start rmp-canary.service
journalctl -u rmp-canary.service --since=-15min --no-pager | grep ': CANARY' | tail -1    # this minute's CANARY OK
```

[The versions](#the-versions) are still those of step 6. The canary is the hourly one, run now: a whole task through the API, Temporal and Aura, usually in less than a minute. A `CANARY SKIP` says why it did not run, and an older line, or none, means that a deploy or a code reload held the lock: look again after its next run, 7 minutes past the hour. A `version mismatch` from before you ran the script again does not count. If any other answer differs: [the previous server](#if-the-new-server-does-not-work).

### 9. Re-arm the watchdog

```bash
systemctl start rmp-temporal-watchdog.timer
systemctl list-timers rmp-temporal-watchdog.timer --all --no-pager --no-legend | awk '{print ($1 == "-" ? "NO NEXT: " : "next: ") $(NF-1)}'
```

It prints `next: rmp-temporal-watchdog.timer`. The timer's first probe may start at once, and until it ends the line says `NO NEXT:`: ask again after a minute. If it stays, run `systemctl start rmp-temporal-watchdog.service` once and ask again.

## Rollback

From the least to the most drastic.

### If the schema step fails

The old server runs on: what the step added so far does not disturb it, so nothing has to be undone. The output names the database that failed; if that is `temporal`, `temporal_visibility` was not touched. A database records a version only when all of its statements ran, so [the versions](#the-versions) show where each one is.

Fix the cause and run [the script](#the-script) again. It goes on from the recorded version, and skips what exists already with the warning `Duplicate update, …`. Never edit `schema_version` or `schema_update_history`. If the same error comes back, leave the databases as they are, do [step 9](#9-re-arm-the-watchdog), and take the error back to step 1.

### If the new server does not work

**Kirill's OK first (K-4):** Temporal restarts again. Nothing is lost, because the previous server runs on the new schema. The first line below is the `rollback:` line that step 7's install printed, which puts the previous unit file back; the others are step 7's restart:

```bash
cp -a /var/backups/rmp-units/YYYYMMDDTHHMMSSZ/. /etc/systemd/system/ && systemctl daemon-reload
systemctl reset-failed temporal.service
flock -w 600 /run/rmp-code-reload.lock systemctl restart temporal.service &&
  bash /root/.openclaw/rmp/ops/wait_temporal.sh && systemctl start rmp-worker.service && echo up
```

After `up`, do steps [8](#8-verify), with the previous image, and [9](#9-re-arm-the-watchdog). Then revert step 7's pull request, or the next install of a unit file brings the new server back. The new schema stays. Without `up`, step 7 says where to look.

### Last resort: the dumps

**Kirill's OK first (K-4):** the restore takes Aura offline. It is only for the case that the previous server does not work either. Temporal goes back to the last backup, step 7's if you took one there and step 3's otherwise: **every workflow started since then is lost**, and one that was open then goes on from there, which can repeat what it did since.

First put the previous unit file back, if you have not, with the `rollback:` line as above: the new server refuses the schema in step 3's backup. `ops/restore_backup.sh` restores the parts it finds in the directory it is given, so give it one that holds only Temporal's two dumps:

```bash
B=/root/.openclaw/rmp/data/backups/YYYYMMDDTHHMMSSZ/    # the backup
D="$(mktemp -d)"
systemctl reset-failed temporal.service
cp "$B"temporal.dump "$B"temporal_visibility.dump "$D" && bash /root/.openclaw/rmp/ops/restore_backup.sh "$D"
```

It warns `no readable manifest.json`, because this directory has none (you verified the backup when you took it), and asks before it overwrites anything. Then it stops every writer, restores the two databases and starts what it stopped; [backup-restore.md](backup-restore.md#restore) says what to do when a part fails. While the watchdog's timer is still stopped, it ends with `NO NEXT: rmp-temporal-watchdog.timer` and exit 1 instead of `Restore complete.`: step 9 arms the timer.

Do steps [8](#8-verify), with the previous image and the backup's schema versions, and [9](#9-re-arm-the-watchdog), and `rm -rf "$D"`. Then [look for active tasks](#is-aura-idle) once more: one that started after the backup has lost its workflow. It never ends by itself, and every deploy waits for it. Cancel it, and tell Kirill what was lost:

```bash
curl -sS -X POST "http://127.0.0.1:8000/tasks/<id>/cancel"    # {"status":"cancelled","task_id":"<id>"}
```
