#!/bin/bash
# Scripted two-round dynamic workflow on the running stack (test mode only).
# Lumilake's driver.api calls fake-planner.py on loopback; round 1 finds the
# largest company, round 2 reads that company's income through a cross-round
# param. The parent and child records, both round results, the planner's
# requests and the lumilake.log window are saved under logs/dynamic-smoke/,
# which cleanup archives; dynamic-check.py then checks them.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/stack-env.sh"

log() { echo "[dynamic-smoke] $*"; }
die() { echo "[dynamic-smoke] ERROR: $*" >&2; exit 1; }

timeout_seconds="${STACK_DYNAMIC_SMOKE_TIMEOUT_SECONDS:-900}"
deadline=$(($(date +%s) + timeout_seconds))
smoke_dir="$STACK_ROOT/logs/dynamic-smoke"
mkdir -p "$smoke_dir/planner"
chmod 700 "$smoke_dir" "$smoke_dir/planner"
api_base="http://127.0.0.1:$STACK_LUMILAKE_PORT/api/v1"

minio_app_mc() {
    env -i "HOME=$HOME" "PATH=$PATH" "MC_CONFIG_DIR=$MC_CONFIG_DIR" \
        "MC_HOST_${STACK_MINIO_ALIAS}=$STACK_MINIO_APP_MC_URL" \
        mc "$@"
}

# Usage: lumilake_api METHOD PATH OUTFILE [curl args...]; prints the HTTP code.
lumilake_api() {
    local method="$1" path="$2" out="$3"
    shift 3
    curl --connect-timeout 2 --max-time 30 -sS -X "$method" \
        --config "$STACK_LUMILAKE_CURL_CONFIG" -o "$out" -w '%{http_code}' \
        "$@" "$api_base$path"
}

json_field() {
    python3 - "$1" "$2" <<'PY'
import json
import sys

value = json.load(open(sys.argv[1], encoding="utf-8"))
for key in sys.argv[2].split("."):
    value = value[key]
print(" ".join(value) if isinstance(value, list) else value)
PY
}

safe_job_id() {
    case "$1" in ''|*[!A-Za-z0-9_.-]*) return 1 ;; esac
}

planner_pid=""
stop_planner() {
    if [ -n "$planner_pid" ]; then
        kill "$planner_pid" 2>/dev/null || true
        wait "$planner_pid" 2>/dev/null || true
        planner_pid=""
    fi
}
trap stop_planner EXIT

# Fake planner on an OS-assigned loopback port --------------------------------
port_file="$STACK_RUNTIME_DIR/fake-planner.$$.port"
python3 "$SCRIPT_DIR/fake-planner.py" --port-file "$port_file" \
    --log-dir "$smoke_dir/planner" >"$smoke_dir/fake-planner.log" 2>&1 &
planner_pid=$!
for _ in $(seq 1 50); do
    [ -s "$port_file" ] && break
    kill -0 "$planner_pid" 2>/dev/null || die "fake planner exited; see $smoke_dir/fake-planner.log"
    sleep 0.2
done
planner_port="$(cat "$port_file" 2>/dev/null || true)"
case "$planner_port" in ''|*[!0-9]*) die "fake planner reported no port" ;; esac
log "fake planner on 127.0.0.1:$planner_port"

# Submit ---------------------------------------------------------------------
sed "s/__PLANNER_PORT__/$planner_port/" "$SCRIPT_DIR/dyn-two-round.yaml" >"$smoke_dir/workflow.yaml"
python3 - "$smoke_dir/workflow.yaml" "$smoke_dir/submit-request.json" <<'PY'
import json
import sys

body = {
    "data": [
        {
            "name": "dyn-stack1",
            "workflow": open(sys.argv[1], encoding="utf-8").read(),
            "inputs": {"Symbols": ["NVDA"]},
            "output_location": {"type": "s3", "prefix": "dyn-stack1/"},
        }
    ]
}
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump(body, handle)
PY
code="$(lumilake_api POST /jobs "$smoke_dir/submit-response.json" \
    -H 'Content-Type: application/json' -H 'Workflow-Format: yaml' \
    --data-binary @"$smoke_dir/submit-request.json")" || die "submit request failed (HTTP ${code:-none})"
[ "$code" = 200 ] || die "submit returned HTTP $code: $(head -c 2000 "$smoke_dir/submit-response.json")"
parent_id="$(json_field "$smoke_dir/submit-response.json" data.job_id)"
safe_job_id "$parent_id" || die "unexpected parent job id"
log "submitted dynamic parent job $parent_id"

# Wait for the parent ----------------------------------------------------------
parent_status=""
while :; do
    code="$(lumilake_api GET "/jobs/$parent_id" "$smoke_dir/parent-record.json")" || code=000
    if [ "$code" = 200 ]; then
        parent_status="$(json_field "$smoke_dir/parent-record.json" data.status)"
        case "$parent_status" in completed|failed|cancelled) break ;; esac
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
        log "parent $parent_id not finished after ${timeout_seconds}s (status ${parent_status:-unknown}, HTTP $code)"
        break
    fi
    sleep 5
done
log "parent $parent_id status ${parent_status:-unknown}"
stop_planner

# Save the evidence ------------------------------------------------------------
lumilake_api GET "/jobs/$parent_id/result" "$smoke_dir/parent-result.json" >/dev/null || true
lumilake_api GET "/jobs/$parent_id/progress" "$smoke_dir/parent-progress.json" >/dev/null || true
index=0
for child_id in $(json_field "$smoke_dir/parent-record.json" data.child_job_ids 2>/dev/null || true); do
    safe_job_id "$child_id" || die "unexpected child job id"
    index=$((index + 1))
    lumilake_api GET "/jobs/$child_id" "$smoke_dir/child-$index-record.json" >/dev/null || true
    lumilake_api GET "/jobs/$child_id/result" "$smoke_dir/child-$index-result.json" >/dev/null || true
done
minio_app_mc ls --recursive "$STACK_MINIO_ALIAS/$STACK_S3_BUCKET/" \
    >"$smoke_dir/s3-private-objects.txt" 2>&1 || true

start_offset="$(cat "$STACK_RUNTIME_DIR/lumilake-log-start-offset" 2>/dev/null || echo 0)"
case "$start_offset" in ''|*[!0-9]*) start_offset=0 ;; esac
python3 - "$STACK_ROOT/logs/lumilake.log" "$start_offset" "$smoke_dir/lumilake-window.log" <<'PY'
import sys

with open(sys.argv[1], "rb") as source:
    source.seek(int(sys.argv[2]))
    window = source.read()
with open(sys.argv[3], "wb") as target:
    target.write(window)
PY

# Check ------------------------------------------------------------------------
python3 "$SCRIPT_DIR/dynamic-check.py" "$smoke_dir" --flowmesh-port "$STACK_FLOWMESH_PORT"
