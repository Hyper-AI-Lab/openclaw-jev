#!/usr/bin/env bash
# Hourly RMP canary — lightweight task proving OpenClaw dispatch path is alive.
# RMP_CANARY_CALLER names who runs it: the hourly timer (the default), the sentinel's recovery or the deploy's checks.
# Each caller keys its own task, so the deploy never shares a task created before its restart. For the deploy, a task
# that was compensated, cancelled or stopped lost the canary slot: that is inconclusive (exit 3), not a failure.
set -euo pipefail

RMP_ROOT="${RMP_ROOT:-/root/.openclaw/rmp}"
SETTINGS="${RMP_ROOT}/settings.json"
CALLER="${RMP_CANARY_CALLER:-timer}"
case "${CALLER}" in
  timer|recovery|deploy) ;;
  *) echo "CANARY ERROR: unknown caller ${CALLER}"; exit 2 ;;
esac
API_KEY="${RMP_API_KEY:-$(python3 -c "import json; print(json.load(open('${SETTINGS}'))['api_key'])")}"
HOUR="$(date -u +%Y%m%dT%H%M)"
KEY="canary:${CALLER}:${HOUR}"
RESULT_FILE="${RMP_ROOT}/data/last_health_canary.json"

# Soft skip: do not compete with live user work (prevents LLM starvation → false timeout). Both counts must read 0: a
# count that fails is unknown, and an unknown count skips too, so the canary never runs under unknown load.
ACTIVE_USERS=$(
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.production.canary_sentinel import count_active_user_tasks_sync
print(count_active_user_tasks_sync(strict=True))
" 2>/dev/null || echo unknown
)
if [[ "${ACTIVE_USERS}" =~ ^[1-9][0-9]*$ ]]; then
  echo "CANARY SKIP: ${ACTIVE_USERS} active user task(s) — deferring hourly canary"
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.production.canary_sentinel import maybe_mark_health_canary_deferred
maybe_mark_health_canary_deferred(reason='active_user_tasks', active_users=int('${ACTIVE_USERS}'))
" || true
  exit 0
fi
if [[ "${ACTIVE_USERS}" != "0" ]]; then
  echo "CANARY SKIP: active user tasks unknown — deferring hourly canary"
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.production.canary_sentinel import maybe_mark_health_canary_deferred
maybe_mark_health_canary_deferred(reason='active_users_unknown', active_users=0)
" || true
  exit 0
fi
USER_SLOTS=$(
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.llm.quota_broker import _count_kind_slots, _read_state
print(_count_kind_slots(_read_state())[0])
" 2>/dev/null || echo unknown
)
if [[ "${USER_SLOTS}" =~ ^[1-9][0-9]*$ ]]; then
  echo "CANARY SKIP: ${USER_SLOTS} user LLM slot(s) in use — deferring hourly canary"
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.production.canary_sentinel import maybe_mark_health_canary_deferred
maybe_mark_health_canary_deferred(reason='user_llm_slots', active_users=int('${USER_SLOTS}'))
" || true
  exit 0
fi
if [[ "${USER_SLOTS}" != "0" ]]; then
  echo "CANARY SKIP: user LLM slots unknown — deferring hourly canary"
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.production.canary_sentinel import maybe_mark_health_canary_deferred
maybe_mark_health_canary_deferred(reason='user_llm_slots_unknown', active_users=0)
" || true
  exit 0
fi

write_result() {
  local status="$1"
  local task_id="${2:-}"
  local error="${3:-}"
  mkdir -p "$(dirname "${RESULT_FILE}")"
  (
    cd "${RMP_ROOT}"
    ./venv/bin/python -c "
from app.production.canary_sentinel import write_health_canary_result
write_health_canary_result(status='${status}', task_id='${task_id}', error='''${error}''')
"
  )
}

run_sentinel() {
  # The canary lock goes first: the sentinel's recovery canary takes it too.
  exec 8>&-
  if [[ "${RMP_CANARY_SKIP_SENTINEL:-0}" == "1" ]]; then
    return 0
  fi
  (
    cd "${RMP_ROOT}"
    ./venv/bin/python -m app.production.canary_sentinel --trigger health_canary
  ) || true
}

# One canary at a time on the host: the lock is held from here to the last poll, and released before the sentinel runs.
# The timer and the recovery skip while another canary holds it; the deploy waits for it, then is inconclusive.
LOCK="${RMP_CANARY_LOCK:-/run/rmp-canary.lock}"
exec 8>"${LOCK}"
if [[ "${CALLER}" == deploy ]]; then
  if ! flock -w "${RMP_CANARY_LOCK_WAIT_SEC:-120}" 8; then
    echo "CANARY INCONCLUSIVE: another canary held the canary lock"
    exit 3
  fi
elif ! flock -n 8; then
  echo "CANARY SKIP: another canary is running — deferring hourly canary"
  cd "${RMP_ROOT}" && ./venv/bin/python -c "
from app.production.canary_sentinel import maybe_mark_health_canary_deferred
maybe_mark_health_canary_deferred(reason='another_canary', active_users=0)
" || true
  exit 0
fi

RESP=$(curl -sS -w "\n%{http_code}" -X POST "http://127.0.0.1:8000/tasks" \
  -H "Content-Type: application/json" \
  -H "X-RMP-API-Key: ${API_KEY}" \
  -d "$(python3 -c "
import json
print(json.dumps({
  'intent': 'RMP CANARY: Reply with exactly CANARY_OK on its own line. No tools.',
  'session_key': 'agent:main:main',
  'idempotency_key': '${KEY}',
  'tags': ['canary', 'system'],
}))
")" || true)
HTTP_CODE=$(printf '%s' "$RESP" | tail -n1)
BODY=$(printf '%s' "$RESP" | sed '$d')
if [[ -z "$HTTP_CODE" || "$HTTP_CODE" != "200" || -z "$BODY" ]]; then
  err="task create failed http=${HTTP_CODE:-none} body=${BODY:0:200}"
  echo "CANARY FAIL: ${err}"
  write_result failed "" "${err}"
  run_sentinel
  exit 1
fi
RESP="$BODY"

TASK_ID=$(echo "$RESP" | python3 -c "import json,sys; print(json.load(sys.stdin).get('task_id',''))")
echo "Canary task created: ${TASK_ID}"

# Poll up to 6 minutes (canary workflow includes dispatch + validation)
MAX_POLLS="${RMP_CANARY_MAX_POLLS:-36}"
for i in $(seq 1 "${MAX_POLLS}"); do
  sleep 10
  BODY=$(curl -sf -H "X-RMP-API-Key: ${API_KEY}" "http://127.0.0.1:8000/tasks/${TASK_ID}" || true)
  if [[ -z "${BODY}" ]]; then
    echo "  poll ${i}: empty response"
    continue
  fi
  # "<status>|yes" when the API says the status is terminal, "<status>|no" otherwise.
  PARSED=$(printf '%s' "${BODY}" | python3 -c "import json,sys
try:
    task = json.load(sys.stdin)
    print(task.get('status',''), 'yes' if task.get('terminal') is True else 'no', sep='|')
except Exception:
    print('|no')" || true)
  IFS='|' read -r STATUS TERMINAL <<< "${PARSED}"
  echo "  poll ${i}: ${STATUS:-unparsed}"
  if [[ "$STATUS" == "completed" ]]; then
    write_result completed "${TASK_ID}"
    echo "CANARY OK"
    exit 0
  fi
  # Any other terminal status (failed, compensated, cancelled, stopped_by_user) ends the canary now: nothing is left
  # to wait for or to cancel. The deploy's task that did not fail lost the canary slot: inconclusive, nothing recorded.
  if [[ "$TERMINAL" == "yes" ]]; then
    if [[ "${CALLER}" == deploy && "$STATUS" =~ ^(compensated|cancelled|stopped_by_user)$ ]]; then
      echo "CANARY INCONCLUSIVE: task ${STATUS}"
      exit 3
    fi
    write_result failed "${TASK_ID}" "task ${STATUS}"
    echo "CANARY FAIL: task ${STATUS}"
    run_sentinel
    exit 1
  fi
done

write_result timeout "${TASK_ID}" "poll timeout"
echo "CANARY TIMEOUT"
# Cancel the stuck canary task so it cannot pin LLM slots / starve user work.
if [[ -n "${TASK_ID}" ]]; then
  curl -sf -X POST -H "X-RMP-API-Key: ${API_KEY}" \
    "http://127.0.0.1:8000/tasks/${TASK_ID}/cancel?reason=canary_timeout" >/dev/null 2>&1 || true
fi
run_sentinel
exit 1
