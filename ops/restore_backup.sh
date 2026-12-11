#!/usr/bin/env bash
# Restore RMP from a backup directory made by ops/backup.sh: the RMP and Temporal databases, Qdrant, artifacts,
# OpenClaw's stores and settings. Runbook: docs/runbooks/backup-restore.md. Exits 1, naming what was not restored, if
# any part fails. Before its prompt it verifies the backup against its manifest, checksums included, and warns when it
# does not verify.
#
# Nothing may write to a store while it is replaced. The restore holds the code-reload lock, which a deploy and a code
# reload take too, refuses while a deploy unit is active, and stops every writer first: the RMP timers and their runs,
# rmp-code-watch, the gateway, rmp-api, rmp-worker and Temporal. rmp-qdrant keeps running for the Qdrant restore.
# After the databases it brings a restored rmp_db to the checkout's schema (python -m app.db.migrate upgrade
# --after-restore, in a transient unit with rmp's environment file), so that nothing starts on an older dump's schema;
# when that step fails, or a signal ends the restore while it runs (systemd-run only starts the unit, so the restore
# stops it), the rmp_db schema is a part not restored.
# It starts what it stopped when every part was restored, or when it ends before its first database step. When a part
# failed, or a signal ended it after that step and before its last, it starts nothing: rmp-api's loops write to rmp_db
# as soon as it starts, so the operator starts the units once the stores are whole.
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 /root/.openclaw/rmp/data/backups/YYYYMMDDTHHMMSSZ"
  exit 1
fi

SRC="$1"
# The names and defaults of ops/backup.sh and ops/reload_runtime_on_code_change.sh. Production sets none of them; the
# tests point them at a tmp tree.
RMP_ROOT="${RMP_ROOT:-/root/.openclaw/rmp}"
RMP_DATA="${RMP_DATA_DIR:-${RMP_ROOT}/data}"
PY="${RMP_PYTHON:-${RMP_ROOT}/venv/bin/python}"
SETTINGS="${RMP_SETTINGS_PATH:-${RMP_ROOT}/settings.json}"
BACKUP_ROOT="${RMP_BACKUP_ROOT:-${RMP_DATA}/backups}"
LOCK_FILE="${RMP_CODE_RELOAD_LOCK:-/run/rmp-code-reload.lock}"
# rmp's environment file, for the schema step's unit: systemd reads it, this script never does.
RMP_ENV_FILE="${RMP_ENV_FILE:-/etc/rmp/rmp.env}"
# The schema step: the checkout's wrapper on rmp_db as the transient unit rmp-restore-migrate. RERUN is the command as
# the operator runs it again.
MIGRATE=(systemd-run --wait --pipe --collect --quiet --unit=rmp-restore-migrate -p WorkingDirectory="${RMP_ROOT}"
  -p Environment=PYTHONPATH="${RMP_ROOT}" -p EnvironmentFile="${RMP_ENV_FILE}"
  "${PY}" -m app.db.migrate upgrade --after-restore)
printf -v RERUN '%q ' "${MIGRATE[@]}"
RERUN="${RERUN% }"
FAILED=()
TIMERS=()               # the active rmp-*.timer units, recorded before anything stops
declare -A TRIGGERS=()  # the service each recorded timer triggers
declare -A STOPPED=()   # every unit this restore stopped
RUNNING=()              # of rmp-code-watch and openclaw-gateway, those that were running
CHANGED=""              # set before the first database step: from then on a failed part leaves every unit stopped
MIGRATING=""            # set while the schema step's unit runs, which a signal that ends the restore does not end
DONE=""                 # set after the last step: an exit before it, by an error or any signal, is a failure

if [[ ! -d "$SRC" ]]; then
  echo "Backup directory not found: $SRC"
  exit 1
fi
# The backup's own check, checksums included (app/production/backup_manifest.py), run from the checkout on the backup's
# absolute path. A disaster may leave only a damaged backup, so one that does not verify is a warning, not a refusal:
# the operator decides at the prompt. A check that fails without naming a problem could not run, and says so.
if ! problems="$(src="$(realpath -- "${SRC}")" && cd "${RMP_ROOT}" \
    && "${PY}" -m app.production.backup_manifest verify "${src}")"; then
  echo "WARNING: this backup does not verify:"
  printf '%s\n' "${problems:-the check itself could not run (its error is on stderr)}"
fi

echo "=== RMP Restore from $SRC ==="
read -r -p "This will overwrite live data. Continue? [y/N] " confirm
[[ "$confirm" == "y" || "$confirm" == "Y" ]] || exit 0

# Held until the restore exits: a deploy waits for it, a code reload skips.
exec 8>"${LOCK_FILE}"
if ! flock -n 8; then
  echo "refused: a deploy or code reload holds ${LOCK_FILE}; run the restore again when it ends" >&2
  exit 1
fi

# The first active or activating deploy unit. Once it has the lock, a deploy restarts rmp-api and rmp-worker, so none
# may outlive the restore. Only rmp-worker's coding activity and rmp-api's reconciler launch one.
deploy_unit() {
  local listed
  listed="$(systemctl list-units --plain --no-legend --state=active,activating 'aura-deploy-*')" || return 1
  awk 'NF {print $1; exit}' <<<"${listed}"
}
unit="$(deploy_unit)" || { echo "refused: systemctl could not list the deploy units" >&2; exit 1; }
if [[ -n "${unit}" ]]; then
  echo "refused: ${unit} is active; run the restore again when it ends" >&2
  exit 1
fi

# Active, or activating: starting, or waiting to restart.
running() {
  case "$(systemctl is-active "$1" || true)" in
    active|activating) return 0 ;;
    *) return 1 ;;
  esac
}

listed="$(systemctl list-units --type=timer --state=active --plain --no-legend 'rmp-*.timer')" \
  || { echo "refused: systemctl could not list the RMP timers" >&2; exit 1; }
mapfile -t TIMERS < <(awk 'NF {print $1}' <<<"${listed}")
for unit in rmp-code-watch openclaw-gateway; do
  if running "${unit}"; then
    RUNNING+=("${unit}")
  fi
done

# WP02-19's timer check: "next: <timer>" for an armed RMP timer, "NO NEXT: <timer>" for one without a next elapse.
timer_check() {
  systemctl list-timers 'rmp-*' --all --no-pager --no-legend \
    | awk '{print ($1 == "-" ? "NO NEXT: " : "next: ") $(NF-1)}'
}

# Every RMP timer must be armed again. A timer started after its OnUnitActiveSec= passed, or after a missed
# OnCalendar= elapse (Persistent=true), runs its service at once and shows no next elapse until that run ends: wait for
# the run (every 10 s, 15 min at most), then check once more.
check_timers() {
  local lines timer service waits line status=0
  local -A overran=()
  lines="$(timer_check)" || { echo "the timer check failed: systemctl list-timers" >&2; return 1; }
  if grep -q '^NO NEXT: ' <<<"${lines}"; then
    for timer in $(sed -n 's/^NO NEXT: //p' <<<"${lines}"); do
      service="${TRIGGERS[${timer}]:-}"
      [[ -n "${service}" ]] || continue
      waits=0
      while running "${service}"; do
        if (( waits == 90 )); then
          overran[${timer}]=1
          break
        fi
        sleep 10
        waits=$((waits + 1))
      done
    done
    lines="$(timer_check)" || { echo "the timer check failed: systemctl list-timers" >&2; return 1; }
  fi
  while IFS= read -r line; do
    [[ -n "${line}" ]] || continue
    if [[ "${line}" == "NO NEXT: "* ]]; then
      status=1
      timer="${line#NO NEXT: }"
      [[ -z "${overran[${timer}]:-}" ]] || line+=" (${TRIGGERS[${timer}]} still running after 15 min)"
    fi
    echo "${line}"
  done <<<"${lines}"
  if (( status )); then
    echo "A timer has no next elapse: wait for its run to end, or re-arm it (docs/runbooks/backup-restore.md)" >&2
  fi
  return "${status}"
}

# Before the first database step, or with every part restored: start what the restore stopped, in dependency order,
# and check the timers. After a failed part: start nothing, and say what is left stopped.
finish() {
  local rc=$? unit
  # Neither a lost output nor a hang-up may end this before it starts what the restore stopped: a write to a terminal
  # that hung up fails (EIO), one to a `| tee` that died raises SIGPIPE, and the kernel sends a second HUP when the
  # login shell exits. Ctrl-C and a kill still end it, except after an interrupted schema step (below).
  set +e
  trap '' PIPE HUP
  local start=() not_started=()
  # Bash runs this trap with status 0 after a signal it does not trap: an exit before the last step fails either way.
  [[ -n "${DONE}" ]] || (( rc )) || rc=1
  # A signal ended the restore during the schema step: it ended systemd-run, which only started the unit, so the
  # wrapper runs on. Each revision is its own transaction: Postgres rolls back the one the stop cuts short. A second
  # Ctrl-C or a kill would end the restore before its report, the rerun command included, so from here both are
  # ignored, by systemctl too, until it exits: this branch starts nothing and always ends in the failed-part report and
  # exit 1, and the unit's stop timeout bounds the stop.
  if [[ -n "${MIGRATING}" ]]; then
    trap '' INT TERM
    systemctl stop rmp-restore-migrate.service
    FAILED+=("rmp_db schema")
    echo "rmp_db may not be at the checkout's schema: the schema step was stopped. Before starting anything, run it again: ${RERUN}" >&2
  fi
  for unit in temporal rmp-api rmp-worker openclaw-gateway rmp-code-watch "${TIMERS[@]}"; do
    [[ -z "${STOPPED[${unit}]:-}" ]] || start+=("${unit}")
  done
  if [[ -n "${CHANGED}" ]] && (( rc != 0 || ${#FAILED[@]} )); then
    if (( ${#FAILED[@]} )); then
      echo "Restore INCOMPLETE: not restored: ${FAILED[*]}" >&2
      # rmp_db's own restore failed, so its schema step never ran: a restore of it by hand needs that step too, in a
      # checkout that has the step's wrapper.
      if [[ " ${FAILED[*]} " == *" ${PART[rmp_db]} "* ]] && [[ -f "${RMP_ROOT}/app/db/migrate.py" ]]; then
        echo "After rmp_db is restored again, bring it to the checkout's schema before starting anything: ${RERUN}" >&2
      fi
    fi
    if (( rc != 0 )); then
      echo "Restore INCOMPLETE: it ended before its last step (exit ${rc})" >&2
    fi
    echo "Left stopped, because a store may be half restored: ${start[*]}" >&2
    echo "When the stores are whole, start them with: systemctl start ${start[*]}" >&2
    echo "Do not start rmp-api, rmp-worker or openclaw-gateway, run a deploy or reboot before the stores are whole: each starts rmp-api, whose loops write to rmp_db as soon as it starts" >&2
    exit 1
  fi
  (( ${#start[@]} )) || exit "${rc}"
  (( rc == 0 )) || echo "Restore ended before its first database step (exit ${rc}): nothing was restored" >&2
  echo "Starting what the restore stopped: ${start[*]}"
  for unit in "${start[@]}"; do
    systemctl start "${unit}" || not_started+=("${unit}")
  done
  if (( ${#not_started[@]} )); then
    echo "could not start: ${not_started[*]}" >&2
    rc=1
  fi
  check_timers || rc=1
  (( rc )) || echo "Restore complete."
  exit "${rc}"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# A hang-up ignores any further HUP before it exits, so a second one cannot end finish before it starts anything.
trap 'trap "" HUP; exit 129' HUP
# With the output on a pipe (`| tee`), a hang-up also ends the reader: bash's own job notice for a child the HUP
# killed would then raise SIGPIPE and end the shell before finish runs. Writes fail with EPIPE instead.
trap '' PIPE

# Recorded first: a signal during the stop runs the trap before the next command, and the unit may be stopped by then.
stop() {
  STOPPED[$1]=1
  systemctl stop "$1" || { unset "STOPPED[$1]"; echo "systemctl stop $1 failed: nothing was restored" >&2; exit 1; }
}
# Each timer, then the service it triggers: stopping an inactive oneshot does nothing, and a running canary, janitor,
# watchdog or backup run ends. Then the code watch and the gateway, then RMP and Temporal.
for timer in "${TIMERS[@]}"; do
  service="$(systemctl show -p Triggers --value "${timer}")" && [[ -n "${service}" ]] \
    || { echo "systemctl could not name the service ${timer} triggers: nothing was restored" >&2; exit 1; }
  TRIGGERS[${timer}]="${service}"
  stop "${timer}"
  stop "${service}"
done
for unit in "${RUNNING[@]}" rmp-api rmp-worker temporal; do
  stop "${unit}"
done

# A deploy unit that rmp-api or rmp-worker launched since the first check is now waiting for the lock. With both
# stopped, nothing launches another until an operator starts one of them.
unit="$(deploy_unit)" || { echo "systemctl could not list the deploy units: nothing was restored" >&2; exit 1; }
if [[ -n "${unit}" ]]; then
  echo "refused: ${unit} started while the restore stopped the services; run the restore again when it ends" >&2
  exit 1
fi

CHANGED=1
# RMP's ledger, then Temporal's own databases. Each is dropped and recreated as an exact copy of its archive through
# the postgres superuser: the rmp role cannot create a database. A failure is named as in the backup's manifest.
declare -A PART=([rmp_db]=postgres [temporal]=temporal:temporal [temporal_visibility]=temporal:temporal_visibility)
for db in rmp_db temporal temporal_visibility; do
  if [[ -s "${SRC}/${db}.dump" ]]; then
    echo "Restoring the ${db} database..."
    bash "${RMP_ROOT}/ops/restore_pg_database.sh" "${SRC}/${db}.dump" || FAILED+=("${PART[${db}]}")
  fi
done

# rmp_db at the checkout's schema before anything starts: no start of rmp-api brings an older dump up to date. The
# checkout's wrapper runs in a transient unit that reads DATABASE_URL from rmp's environment file; it needs no lock
# besides its own advisory lock, because the restore holds the code-reload lock. --after-restore skips only the backup
# window and the backup checks: the database is the backup verified above, and the backups are stopped.
if [[ -s "${SRC}/rmp_db.dump" && " ${FAILED[*]} " != *" ${PART[rmp_db]} "* ]] \
    && [[ -f "${RMP_ROOT}/app/db/migrate.py" ]]; then
  echo "Bringing rmp_db to the checkout's schema..."
  MIGRATING=1
  code=0
  "${MIGRATE[@]}" || code=$?
  MIGRATING=""
  if (( code )); then
    echo "rmp_db is not at the checkout's schema: the migrate: lines above say why, or, if there are none, journalctl -u rmp-restore-migrate does. Once the cause is fixed, run: ${RERUN}" >&2
    FAILED+=("rmp_db schema")
  fi
fi

# Qdrant: a full snapshot restores collection by collection into the running server.
if [[ -f "${SRC}/qdrant-full.snapshot" ]]; then
  echo "Restoring Qdrant collections..."
  bash "${RMP_ROOT}/ops/restore_qdrant_snapshot.sh" "${SRC}/qdrant-full.snapshot" || FAILED+=("qdrant")
elif [[ -f "${SRC}/qdrant.tar.gz" ]]; then
  # Backups made before 2026-10-08 carry a tar of the legacy embedded directory, which was empty in server mode:
  # it does not restore the Qdrant server (data/qdrant-server). Only embedded-mode backups hold real data in it.
  echo "WARNING: qdrant.tar.gz restores the embedded store only; it does not restore a Qdrant server."
  echo "Restoring embedded Qdrant data..."
  { rm -rf "${RMP_DATA}/qdrant" && tar -xzf "${SRC}/qdrant.tar.gz" -C "${RMP_DATA}"; } || FAILED+=("qdrant")
fi

# Artifacts go back to the configured root, the one ops/backup.sh archives (artifact_store.root_path), which this step
# replaces whole. Nothing validated that setting before, so the step first refuses a root that is not absolute, is /,
# or is or holds the checkout, the data directory, the backup root or this backup, each compared by realpath -m.
# Nothing under a refused root is touched. The archive holds one top-level directory, named as the directory the root
# resolved to when the backup was made: it is extracted beside that directory, on the same filesystem, then put in its
# place, so a symlinked root keeps its link.
restore_artifacts() {
  local root real path reason="" work
  local -a top
  root="$(cd "${RMP_ROOT}" \
    && "${PY}" -c 'from app.config import get_artifact_store_config as c; print(c().get("root_path") or "")')" \
    || { echo "artifacts: could not read the artifact root from settings" >&2; return 1; }
  if [[ "${root}" != /* ]]; then
    reason="it is not an absolute path"
  else
    real="$(realpath -m -- "${root}")"
    if [[ "${real}" == / ]]; then
      reason="it is /"
    else
      for path in "${RMP_ROOT}" "${RMP_DATA}" "${BACKUP_ROOT}" "${SRC}"; do
        if ! path="$(realpath -m -- "${path}")" || [[ "${path}" == "${real}" || "${path}" == "${real}/"* ]]; then
          reason="it is or holds ${path}"
          break
        fi
      done
    fi
  fi
  if [[ -n "${reason}" ]]; then
    echo "artifacts: refusing to replace ${root}: ${reason}; restore artifacts.tar.gz by hand" >&2
    return 1
  fi
  work="$(mktemp -d "$(dirname "${real}")/.$(basename "${real}").restoring.XXXXXX")" || return 1
  if tar -xzf "${SRC}/artifacts.tar.gz" -C "${work}"; then
    mapfile -t top < <(find "${work}" -mindepth 1 -maxdepth 1)
    if (( ${#top[@]} != 1 )) || [[ ! -d "${top[0]}" || -L "${top[0]}" ]]; then
      echo "artifacts: artifacts.tar.gz holds ${#top[@]} top-level entries, not one directory" >&2
    else
      # From here the old root may be gone: a failed step keeps the restored copy, the one the restore has left.
      if ! rm -rf -- "${real}"; then
        echo "artifacts: could not remove ${real}; the restored copy is kept in ${work}" >&2
      elif ! mv -- "${top[0]}" "${real}"; then
        echo "artifacts: could not move the restored copy into ${real}; it is kept in ${work}" >&2
      else
        rmdir -- "${work}"
        return 0
      fi
      return 1
    fi
  fi
  rm -rf -- "${work}"
  return 1
}
if [[ -f "${SRC}/artifacts.tar.gz" ]]; then
  echo "Restoring artifacts..."
  restore_artifacts || FAILED+=("artifacts")
fi

# OpenClaw's stores (sessions, transcripts, auth profiles, cron jobs), with the gateway stopped above. The tool checks
# every copy's checksum and integrity before it replaces anything, and refuses while the gateway runs.
if [[ -f "${SRC}/openclaw-state/manifest.json" ]]; then
  echo "Restoring OpenClaw's stores..."
  "${PY}" "${RMP_ROOT}/ops/backup_openclaw_state.py" restore "${SRC}/openclaw-state" --yes || FAILED+=("openclaw-state")
fi

if [[ -f "${SRC}/settings.json" ]]; then
  cp -a "${SRC}/settings.json" "${SETTINGS}" || FAILED+=("settings")
fi
DONE=1
# finish, the EXIT trap, starts what the restore stopped, or reports what was not restored.
