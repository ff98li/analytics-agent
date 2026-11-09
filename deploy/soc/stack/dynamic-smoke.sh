#!/bin/bash
# Scripted two-round dynamic workflow on the running stack (test mode only).
# Lumilake's driver.api calls fake-planner.py on loopback; round 1 finds the
# largest company, round 2 reads that company's income through a cross-round
# param. The parent and child records, both round results, the planner's
# requests and the lumilake.log window are saved under logs/dynamic-smoke/,
# which cleanup archives; dynamic-check.py then checks them. slurm-stack.sbatch
# bounds the whole script at 15 minutes; waiting for the parent stops earlier
# so the evidence is still saved and checked.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/stack-env.sh"

log() { echo "[dynamic-smoke] $*"; }
die() { echo "[dynamic-smoke] ERROR: $*" >&2; exit 1; }

poll_seconds="${STACK_DYNAMIC_SMOKE_POLL_SECONDS:-780}"
deadline=$(($(date +%s) + poll_seconds))
smoke_dir="$STACK_ROOT/logs/dynamic-smoke"
mkdir -p "$smoke_dir/planner"
chmod 700 "$smoke_dir" "$smoke_dir/planner"
api_base="http://127.0.0.1:$STACK_LUMILAKE_PORT/api/v1"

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

# The per-run bearer lives in a 0600 file and never goes on a command line. On
# exit every evidence file is rewritten with it replaced by <redacted>.
token_file="$STACK_RUNTIME_DIR/fake-planner.$$.token"
redact_evidence() {
    [ -s "$token_file" ] || return 0
    python3 - "$token_file" "$smoke_dir" <<'PY' || true
import os
import sys

token = open(sys.argv[1], encoding="utf-8").read().strip().encode("utf-8")
for root, _dirs, files in os.walk(sys.argv[2]):
    for name in files:
        path = os.path.join(root, name)
        with open(path, "rb") as handle:
            data = handle.read()
        if token in data:
            with open(path, "wb") as handle:
                handle.write(data.replace(token, b"<redacted>"))
PY
}
on_exit() {
    stop_planner
    redact_evidence
}
trap on_exit EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# Fake planner on an OS-assigned loopback port, answering only this run -------
python3 -c 'import secrets; print(secrets.token_hex(32))' >"$token_file"
chmod 600 "$token_file"
port_file="$STACK_RUNTIME_DIR/fake-planner.$$.port"
python3 "$SCRIPT_DIR/fake-planner.py" --port-file "$port_file" \
    --log-dir "$smoke_dir/planner" --token-file "$token_file" \
    >"$smoke_dir/fake-planner.log" 2>&1 &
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
# The request carries the bearer, so it stays in the private runtime directory;
# the evidence keeps the workflow and the request with the bearer redacted.
request="$STACK_RUNTIME_DIR/dyn-two-round.$$.request.json"
python3 - "$SCRIPT_DIR/dyn-two-round.yaml" "$token_file" "$planner_port" "$request" \
    "$smoke_dir/workflow.yaml" "$smoke_dir/submit-request.json" <<'PY'
import json
import sys

template_path, token_path, port, request_path, workflow_copy, request_copy = sys.argv[1:]
token = open(token_path, encoding="utf-8").read().strip()
workflow = open(template_path, encoding="utf-8").read()
workflow = workflow.replace("__PLANNER_PORT__", port).replace("__PLANNER_TOKEN__", token)
body = {
    "data": [
        {
            "name": "dyn-stack1",
            "workflow": workflow,
            "inputs": {"Symbols": ["NVDA"]},
            "output_location": {"type": "s3", "prefix": "dyn-stack1/"},
        }
    ]
}
with open(request_path, "w", encoding="utf-8") as handle:
    json.dump(body, handle)
with open(workflow_copy, "w", encoding="utf-8") as handle:
    handle.write(workflow.replace(token, "<redacted>"))
with open(request_copy, "w", encoding="utf-8") as handle:
    handle.write(json.dumps(body).replace(token, "<redacted>"))
PY
code="$(lumilake_api POST /jobs "$smoke_dir/submit-response.json" \
    -H 'Content-Type: application/json' -H 'Workflow-Format: yaml' \
    --data-binary @"$request")" || die "submit request failed (HTTP ${code:-none})"
if [ "$code" != 200 ]; then
    redact_evidence
    die "submit returned HTTP $code: $(head -c 2000 "$smoke_dir/submit-response.json")"
fi
parent_id="$(json_field "$smoke_dir/submit-response.json" data.job_id)"
safe_job_id "$parent_id" || die "unexpected parent job id"
log "submitted dynamic parent job $parent_id"

# Wait for the parent ----------------------------------------------------------
# An answer that is not a readable job record is kept apart and retried, so
# parent-record.json always holds the last readable one.
parent_status=""
poll="$smoke_dir/parent-record.poll.json"
while :; do
    code="$(lumilake_api GET "/jobs/$parent_id" "$poll")" || code=000
    if [ "$code" = 200 ] && status="$(json_field "$poll" data.status 2>/dev/null)"; then
        cp "$poll" "$smoke_dir/parent-record.json"
        parent_status="$status"
        case "$parent_status" in completed|failed|cancelled) break ;; esac
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
        log "parent $parent_id not finished after ${poll_seconds}s (status ${parent_status:-unknown}, HTTP $code)"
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
# Object keys in the private bucket, through the gateway's authenticated
# listing (no storage credential on any command line).
curl --connect-timeout 2 --max-time 30 -sS --config "$STACK_GATEWAY_CURL_CONFIG" \
    -o "$smoke_dir/s3-private-objects.json" \
    "http://127.0.0.1:$STACK_GATEWAY_PORT/blobs?limit=10000" || true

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
redact_evidence
python3 "$SCRIPT_DIR/dynamic-check.py" "$smoke_dir" --flowmesh-port "$STACK_FLOWMESH_PORT"
