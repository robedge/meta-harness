#!/usr/bin/env bash
# The zero-cost end-to-end check. `make e2e` runs it, and CI runs it on every pull request.
#
# Every step runs the whole current path, the same as `make run` and the demos,
# against the fake HTTP Gateway (src/meta_harness/run_service/fake_gateway.py), which makes no model
# calls. It checks:
#
#   store         Postgres is up and migrated before the first run, so each run's cost is kept
#   run           the task finishes, and pi wrote hello.txt with the fake's text into the workspace
#   cancel        a workflow cancel stops pi and the workflow ends canceled
#   restart       a worker killed mid-run: the next attempt re-attaches to the same per-run sandbox
#   worker-restart  the worker restarts three times as deploys restart it, under three running tasks. Each
#                 run re-attaches to its own per-run sandbox from its last heartbeat, spends none of its tries,
#                 and finishes with one run and no heartbeat timeout
#   spend-limit   the fake refuses turn 2 with 402 and the run ends on its spend limit
#   repo          a repo task against a local bare repo: a fresh clone, pi's change, the branch
#                 mh/<REF> pushed back, and the pull request written to runs/<REF>/pull-request.md
#   fallback      the run loop: tier standard's two candidates get no per-run sandbox, so the
#                 workflow tries each, escalates to tier complex, and its candidate finishes the task
#   task-api      a repo task submitted through the Task API: the meta-harness run service runs it from
#                 its task id, the task ends ready with its branch pushed, and the event service holds
#                 its events from the task service and the run service
#   admission     two tasks on one repo area, submitted through the Task API: the meta-harness scheduler
#                 starts them, the second only after the first's pull request is open
#   planned-goal  a goal with no issue tracker, through the planner: its planning task drafts a plan,
#                 the plan is approved, each of its tasks runs to a pushed branch, and the planner
#                 writes its update on the goal
#   service-restart  a task through the Task API while its agent runs: the gateway restarts, then the events,
#                 tasks, planner and scheduler services, each in deploy order. The task still ends ready with
#                 one run and no failed turn
#   egress      the per-run sandbox network rules (stack.sh egress-check)
#   cleanup       no per-run sandbox container or network is left
#
# The Makefile sets GATEWAY=fake and the fake's port. Each step's output goes
# to e2e-logs/<step>.log. Exits 0 when every step passes.
#
# E2E_STEPS, when set, names the steps to run, such as "run cancel". CI runs the steps in parts side by side
# (.github/workflows/e2e.yml). Store and cleanup always run. Unset, every step runs.

set -uo pipefail
cd "$(dirname "$0")"

# The zero-cost check never reaches a real code host: every repo it uses is a local bare repo,
# and with no GitHub App configured, nothing it starts can clone, push or open a pull request.
unset MH_GITHUB_APPS ANTHROPIC_API_KEY OPENAI_API_KEY GOOGLE_GEMINI_API_KEY GOOGLE_APPLICATION_CREDENTIALS

[ "${GATEWAY:-}" = fake ] || { echo "[e2e] run this through make e2e, which uses the fake gateway"; exit 2; }

# Every step's name, in the order they run.
STEPS="run cancel restart worker-restart spend-limit repo fallback task-api admission planned-goal service-restart egress"
for name in ${E2E_STEPS:-}; do
  [[ " $STEPS " == *" $name "* ]] || { echo "[e2e] e2e.sh has no step $name. Its steps: $STEPS"; exit 2; }
done

LOGS=e2e-logs
STAMP=$(date +%Y%m%d%H%M%S)
mkdir -p "$LOGS"
failures=0

pass() { echo "[e2e] PASS $1"; }
fail() {
  echo "[e2e] FAIL $1. The last lines of $LOGS/$2.log:"
  tail -n 25 "$LOGS/$2.log" | sed 's/^/[e2e]   /'
  failures=$((failures + 1))
}

# wanted NAME: true when this run runs the step NAME (E2E_STEPS above).
wanted() {
  [ -z "${E2E_STEPS:-}" ] || [[ " $E2E_STEPS " == *" $1 "* ]]
}

# step NAME: runs the rest of the line with its output in e2e-logs/NAME.log, and returns its exit code.
step() {
  local name=$1
  shift
  echo "[e2e] $name ..."
  "$@" >"$LOGS/$name.log" 2>&1
}

expected=$(../../.venv/bin/python -c 'from meta_harness.run_service.fake_gateway import EXPECTED_TEXT; print(EXPECTED_TEXT)' 2>/dev/null) \
  || { "$UV" sync --quiet --project ../.. && expected=$(../../.venv/bin/python -c 'from meta_harness.run_service.fake_gateway import EXPECTED_TEXT; print(EXPECTED_TEXT)'); }

# The store comes first: every step's worker keeps each run's cost in it. A run's cost is $0 only when the store
# says the run never had a grant, so with no store a run that never got one counts its whole spend limit.
PY=../../.venv/bin/python
store_up() {
  "$PY" -c 'import psycopg; from meta_harness import db; psycopg.connect(db.database_url(), connect_timeout=3).close()' 2>/dev/null \
    || docker compose -f ../../compose.yaml up --detach --wait postgres || return 1
  "$PY" -m meta_harness.cli migrate
}
if step store store_up; then
  pass "store: Postgres is up and migrated"
else
  fail "store: expected Postgres to start and migrate" store
fi

if wanted run; then
  ref="e2e-$STAMP-run"
  if step run env REF="$ref" DEMO= ./stack.sh run \
    && grep -q 'status=FINISHED' "$LOGS/run.log" \
    && [ "$(cat "$RUNS_DIR/$ref/run-1/workspace/hello.txt" 2>/dev/null)" = "$expected" ]; then
    pass "run: the task finished and hello.txt holds \"$expected\""
  else
    fail "run: expected status=FINISHED and hello.txt holding \"$expected\"" run
  fi
fi

if wanted cancel; then
  if step cancel env REF="e2e-$STAMP-cancel" DEMO=cancel ./stack.sh run && grep -q 'run CANCELED' "$LOGS/cancel.log"; then
    pass "cancel: POST /cancel stopped pi and the workflow ended canceled"
  else
    fail "cancel" cancel
  fi
fi

if wanted restart; then
  if step restart env REF="e2e-$STAMP-restart" DEMO=restart ./stack.sh run \
    && grep -q 'still running from an earlier attempt' "$LOGS/restart.log" \
    && grep -q 'reattached=True' "$LOGS/restart.log"; then
    pass "restart: attempt 2 found the same per-run sandbox and re-attached"
  else
    fail "restart: expected attempt 2 to re-attach to the running per-run sandbox" restart
  fi
fi

# Each of a run's two turns takes 135 seconds, so every run outlasts three stops of the worker, each of which waits
# 60 seconds (worker.GRACEFUL_STOP), and is still going when the new worker takes it up after the third.
if wanted worker-restart; then
  if step worker-restart env REF="e2e-$STAMP-worker-restart" DEMO=worker-restart FAKE_TURN_SECONDS=135 ./stack.sh run; then
    pass "worker-restart: the worker restarted three times under three running tasks. Each run went on from its last heartbeat, spent none of its tries and finished with one run"
  else
    fail "worker-restart: expected each run to go on from its last heartbeat, spend no try and finish with one run" worker-restart
  fi
fi

if wanted spend-limit; then
  if step spend-limit env REF="e2e-$STAMP-spend" DEMO=spend-limit SPEND_LIMIT=0.001 ./stack.sh run; then
    pass "spend-limit: the run stopped at its \$0.001 spend limit"
  else
    fail "spend-limit" spend-limit
  fi
fi

if wanted repo; then
  ref="e2e-$STAMP-repo"
  if step repo env REF="$ref" DEMO=repo ./stack.sh run \
    && [ "$(git --git-dir "$RUNS_DIR/$ref/origin.git" show "mh/$ref:hello.txt" 2>/dev/null)" = "$expected" ] \
    && grep -q "^head: mh/$ref at " "$RUNS_DIR/$ref/pull-request.md" \
    && grep -qF '`clean`' "$RUNS_DIR/$ref/review-1.md"; then
    pass "repo: the run's change is on branch mh/$ref in the bare repo, with its pull request record and a clean review from another model"
  else
    fail "repo: expected hello.txt on branch mh/$ref and runs/$ref/pull-request.md" repo
  fi
fi

if wanted fallback; then
  if step fallback env REF="e2e-$STAMP-fallback" DEMO=fallback MODELS_ENV=fallback-demo ./stack.sh run \
    && grep -q 'run 1: harness:pi-missing-image/claude:claude-haiku-4-5 (tier standard)  next_candidate' "$LOGS/fallback.log" \
    && grep -q 'run 2: harness:pi-missing-image/openai:gpt-4o-mini (tier standard)  next_candidate' "$LOGS/fallback.log" \
    && grep -q 'run 3: harness:pi-lean/claude:claude-haiku-4-5 (tier complex)  finished' "$LOGS/fallback.log"; then
    pass "fallback: both standard candidates failed to start, and the escalated complex candidate finished"
  else
    fail "fallback: expected runs 1 and 2 to move on and run 3, on tier complex, to finish" fallback
  fi
fi

# The control plane for the task-api step: the event service and task service, on the store above.
# It stops only what it started, so services from your own `make serve` keep running.
export MH_TASK_API_KEYS=${MH_TASK_API_KEYS:-local:local-task-key}
export MH_SERVICE_KEYS=${MH_SERVICE_KEYS:-local-service:local-service-key}
export MH_TASK_API_KEY=${MH_TASK_API_KEY:-local-task-key}
export MH_SERVICE_KEY=${MH_SERVICE_KEY:-local-service-key}
# Every repo these steps use is a local bare repo under RUNS_DIR, so the Task API takes a path there.
export MH_LOCAL_REPO_ROOTS=${MH_LOCAL_REPO_ROOTS:-$RUNS_DIR}
# The planner's repo registry for the planned-goal step: one local bare repo, which that step makes.
# It is set before the planner starts, and the planner looks at its goals often, so the step does not
# wait a minute for each move.
PLANNED_ORIGIN="$RUNS_DIR/e2e-$STAMP-planned-registry/origin.git"
mkdir -p "$(dirname "$PLANNED_ORIGIN")"
printf '{"repos": {"%s": {"tracker": "mh", "default_checks": []}}}\n' "$PLANNED_ORIGIN" >"$(dirname "$PLANNED_ORIGIN")/repos.json"
export MH_REPOS_CONFIG="$(dirname "$PLANNED_ORIGIN")/repos.json"
export MH_PLANNER_SWEEP_SECONDS=${MH_PLANNER_SWEEP_SECONDS:-5}
started_services=
control_plane_up() {
  if ! ../../scripts/services.sh status | grep -q 'tasks: running'; then started_services=1; fi
  ../../scripts/services.sh start
}

if { wanted task-api || wanted admission || wanted planned-goal || wanted service-restart; } \
  && ! step control-plane control_plane_up; then
  fail "control-plane: expected the event, task and planner services and the scheduler to start" control-plane
fi
if wanted task-api; then
  if step task-api env REF="e2e-$STAMP-task-api" DEMO=task-api ./stack.sh run; then
    pass "task-api: a task submitted through the Task API ran, became ready with its branch, and every event reached the event service"
  else
    fail "task-api: expected the task to end ready, its branch, and its events" task-api
  fi
fi

if wanted admission; then
  if step admission env REF="e2e-$STAMP-admission" DEMO=admission ./stack.sh run; then
    pass "admission: the scheduler ran two tasks on one repo area in turn, the second once the first's pull request closed"
  else
    fail "admission: expected the scheduler to hold the second task while the first's pull request was open, then run it" admission
  fi
fi
if wanted planned-goal; then
  if step planned-goal env REF="e2e-$STAMP-planned-goal" DEMO=planned-goal ORIGIN="$PLANNED_ORIGIN" ./stack.sh run; then
    pass "planned-goal: a goal with no issue tracker was planned, approved and run, and the planner wrote its update"
  else
    fail "planned-goal: expected a plan, its two tasks ready with their branches, and the planner's update" planned-goal
  fi
fi
if wanted service-restart; then
  if step service-restart env REF="e2e-$STAMP-service-restart" DEMO=service-restart FAKE_TURN_SECONDS=8 ./stack.sh run; then
    pass "service-restart: the gateway and each control-plane service restarted during a running task, which finished with one run and no failed turn"
  else
    fail "service-restart: expected the task to finish with one run, no failed turn and a ready status" service-restart
  fi
fi
[ -z "$started_services" ] || ../../scripts/services.sh stop >/dev/null

if wanted egress; then
  if step egress ./stack.sh egress-check; then
    pass "egress: every per-run sandbox network rule held"
  else
    fail "egress" egress
  fi
fi

containers=$(docker ps --all --quiet --filter label=meta-harness.sample=1 | wc -l | tr -d ' ')
networks=$(docker network ls --quiet --filter label=meta-harness.sample=1 | wc -l | tr -d ' ')
if [ "$containers" = 0 ] && [ "$networks" = 0 ]; then
  pass "cleanup: no per-run sandbox container or network left"
else
  echo "[e2e] FAIL cleanup: $containers containers and $networks networks left"
  docker ps --all --filter label=meta-harness.sample=1
  failures=$((failures + 1))
fi

if [ "$failures" -eq 0 ]; then
  echo "[e2e] all steps passed, with no model calls. Logs: $PWD/$LOGS"
  exit 0
fi
echo "[e2e] $failures step(s) failed. Logs: $PWD/$LOGS"
exit 1
