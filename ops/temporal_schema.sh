#!/usr/bin/env bash
# Bring the schema of Temporal's two databases, temporal and temporal_visibility, to the one a server version needs:
#   ops/temporal_schema.sh <server version>
# An operator runs it, before the server itself changes: docs/runbooks/temporal-schema.md has the command, a transient
# unit that takes TEMPORAL_POSTGRES_PWD from /etc/openclaw/openclaw.env, and the steps around it. It restarts nothing.
#
# It runs temporal-sql-tool as the databases' owner, and only its update-schema, which applies the versions above the
# one a database records and writes nothing when there are none. The tool's other commands create, reset or drop a
# database, and its --quiet turns an error into exit 0, so the second database would follow a failed first one.
#
# docker takes the password's value from this script's environment: a command line, which any local user can read,
# holds only the variable's name.
set -euo pipefail

# A server version's schema files are in the admin-tools image of that same version. The PR that plans an upgrade adds
# the version's line here.
declare -A ADMIN_TOOLS=(
  [1.30.1]="temporalio/admin-tools:1.30.1@sha256:4db77a7fd8a7663dfabce417d861117ad82ab88edc1bb8667d3b317d50d42cd3"
)

# The empty version is refused before the lookup, where bash would stop on an empty subscript with an error of its own.
if [[ $# -ne 1 || -z "$1" || -z "${ADMIN_TOOLS[$1]:-}" ]]; then
  echo "usage: ops/temporal_schema.sh <Temporal server version>, one of: ${!ADMIN_TOOLS[*]}" >&2
  exit 2
fi
if [[ -z "${TEMPORAL_POSTGRES_PWD:-}" ]]; then
  echo "refused: TEMPORAL_POSTGRES_PWD is not set; run the command in docs/runbooks/temporal-schema.md" >&2
  exit 2
fi
VERSION="$1"
IMAGE="${ADMIN_TOOLS[${VERSION}]}"
export SQL_PASSWORD="${TEMPORAL_POSTGRES_PWD}"

update_schema() {
  local db="$1" dir="$2"
  # The tool's log names the schema directory, never the database.
  echo "${db}: updating to the schema of Temporal ${VERSION}"
  docker run --rm --network host -e SQL_PASSWORD "${IMAGE}" \
    temporal-sql-tool --plugin postgres12 --endpoint 127.0.0.1 --port 5432 --user temporal --database "${db}" \
    update-schema --schema-dir "${dir}"
}

update_schema temporal /etc/temporal/schema/postgresql/v12/temporal/versioned
update_schema temporal_visibility /etc/temporal/schema/postgresql/v12/visibility/versioned
