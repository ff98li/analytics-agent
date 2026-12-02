#!/bin/bash
# Release chain1 on the running stack (test mode only; RELEASE-SPEC-chain1).
#
#   1. restore the four context tables from the demo dump and check them
#      through the gateway (criterion 2);
#   2. run the scripted trajectory through the real adapter and compiler and
#      check it (criteria 3 and 5) -- before vLLM is started;
#   3. start vLLM with A1's command line, then run the four cases with seeds 0
#      and 1, one dynamic job each, within the model budget. Only here the
#      adapter may send a refused step back to the model, at most four times (twice before chain5) inside
#      one planner call (release chain3).
#
# The exit code is decided by 1 and 2 and by whether this script's own two
# services stopped and its secrets could be redacted. vLLM not starting, the
# budget running out or a model trajectory failing are recorded and never
# change it; when 1 or 2 fails the model trajectories still run and the script
# exits 1. Evidence goes to logs/chain; a redacted copy goes to the job's log
# archive after the scripted phase and after every trajectory. This script
# deletes nothing: its scratch files stay in the job's private runtime directory.
#
# Release chain12: STACK_CHAIN_THINKING=1 runs the planner with thinking on;
# unset or empty is exactly commit 2c2c093's run. It is checked here together
# with STACK_CHAIN_THINKING_EFFORT, STACK_CHAIN_THINKING_JSON and
# STACK_CHAIN_THINKING_CONTROL (the matched thinking-off control: the same
# profile, with enable_thinking false and enabled=0 in the log line).
# Release chain8: with STACK_CHAIN_TEXT_NODE=1 the model trajectories run as
# arm A (pass-a and four scripted finals, the final's prompt view as a second
# leaf, then our own text request) and arm B (the same with the engine's text
# node, then our own request again), through a recording proxy; the functions
# are in chain-text-lib.sh. Without the switch the run is chain7's.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { echo "[chain-run] $(date +%H:%M:%S) $*"; }

# -- the model override and the hard stop (release chain11) --------------------
# Release chain11: the planner model's alias, its revision and its snapshot and
# the model phase's hard stop can be given by the job's environment.  With none
# of the STACK_CHAIN_MODEL_* variables set the values are the ones of commit
# 80d9470 and nothing new is printed or written.  The three model values are one
# override: all three or none.  A wrong value stops the run here, with one line
# on standard error: before chain-run.sh sources stack-env.sh, starts the model
# server or the adapter, or writes a file of its own.  In a job the stack is
# already up by now (slurm-stack.sbatch starts it and runs the smoke before it
# calls this script) and the job file takes it down as usual.
chain_model_variables() {
    local alias="${STACK_CHAIN_MODEL_ALIAS:-}"
    local revision="${STACK_CHAIN_MODEL_REVISION:-}"
    local snapshot="${STACK_CHAIN_MODEL_SNAPSHOT:-}"
    local gdn="${STACK_CHAIN_GDN_PREFILL_BACKEND:-}"
    local seconds="" seconds_set=0
    local snapshot_dir parent value
    local thinking="${STACK_CHAIN_THINKING:-}"
    local effort="${STACK_CHAIN_THINKING_EFFORT:-}"
    local thinking_json="${STACK_CHAIN_THINKING_JSON:-}"
    local control="${STACK_CHAIN_THINKING_CONTROL:-}"
    local text_node="${STACK_CHAIN_TEXT_NODE:-}"
    local hard_stop_max=9000
    model_override=0
    hard_stop_override=0
    gdn_override=0
    gdn_prefill_backend_args=()
    # The timestamp below is accepted only in decimal, before any arithmetic.
    case "${STACK_JOB_STARTED_AT+x}" in
        x)
            case "$job_started_at" in
                ''|*[!0-9]*)
                    printf 'chain-run: STACK_JOB_STARTED_AT must be an integer number of epoch seconds when STACK_CHAIN_HARD_STOP_SECONDS is set\n' >&2
                    return 2 ;;
            esac
            ;;
    esac
    while [ "${#job_started_at}" -gt 1 ] && [ "${job_started_at#0}" != "$job_started_at" ]; do
        job_started_at="${job_started_at#0}"
    done
    if [ "${#job_started_at}" -gt 12 ]; then
        printf 'chain-run: STACK_JOB_STARTED_AT must be an integer number of epoch seconds when STACK_CHAIN_HARD_STOP_SECONDS is set\n' >&2
        return 2
    fi
    job_started_at=$((10#$job_started_at))
    thinking_profile=0
    thinking_control=0
    thinking_effort=default
    thinking_json_mode=auto
    max_model_len=16384
    call_deadline_seconds=300
    rewrite_start_limit_seconds=540
    planner_timeout_seconds=900
    vllm_thinking_args=()
    model_thinking_args=()
    # Release chain12: one switch; a value is never printed.  The profile adds
    # only the values the design names.  Refusals are one line, exit 2, here.
    case "$thinking" in
        *$'\n'*|*$'\r'*)
            printf 'chain-run: STACK_CHAIN_THINKING must be 1\n' >&2
            return 2 ;;
    esac
    if [ -n "$thinking" ]; then
        if [ "$thinking" != "1" ]; then
            printf 'chain-run: STACK_CHAIN_THINKING must be 1\n' >&2
            return 2
        fi
        if [ -n "$text_node" ]; then
            printf 'chain-run: STACK_CHAIN_THINKING cannot be combined with STACK_CHAIN_TEXT_NODE\n' >&2
            return 2
        fi
        thinking_profile=1
        hard_stop_max=36000
    fi
    if [ "$thinking_profile" = 1 ]; then
        if [ -n "$effort" ]; then
            case "$effort" in
                *$'\n'*|*$'\r'*)
                    printf 'chain-run: STACK_CHAIN_THINKING_EFFORT must be medium\n' >&2
                    return 2 ;;
            esac
        fi
        if [ -n "$thinking_json" ]; then
            case "$thinking_json" in
                *$'\n'*|*$'\r'*)
                    printf 'chain-run: STACK_CHAIN_THINKING_JSON must be compact\n' >&2
                    return 2 ;;
            esac
        fi
        if [ -n "$effort" ] && ! printf '%s\n' "$effort" | LC_ALL=C grep -Eq '^medium$'; then
            printf 'chain-run: STACK_CHAIN_THINKING_EFFORT must be medium\n' >&2
            return 2
        fi
        if [ -n "$thinking_json" ] && ! printf '%s\n' "$thinking_json" | LC_ALL=C grep -Eq '^compact$'; then
            printf 'chain-run: STACK_CHAIN_THINKING_JSON must be compact\n' >&2
            return 2
        fi
        case "$control" in
            ''|1) ;;
            *) printf 'chain-run: STACK_CHAIN_THINKING_CONTROL must be 1\n' >&2; return 2 ;;
        esac
        [ "$control" != "1" ] || thinking_control=1
        [ "$effort" != "medium" ] || thinking_effort=medium
        [ "$thinking_json" != "compact" ] || thinking_json_mode=compact
        max_model_len=32768
        call_deadline_seconds=1200
        rewrite_start_limit_seconds=2400
        planner_timeout_seconds=3700
        vllm_thinking_args=(--reasoning-parser qwen3)
        if [ "$thinking_effort" = "medium" ]; then
            vllm_thinking_args+=(--default-chat-template-kwargs '{"reasoning_effort": "medium"}')
        fi
        if [ "$thinking_json_mode" = "compact" ]; then
            vllm_thinking_args+=(--structured-outputs-config '{"backend": "xgrammar", "disable_any_whitespace": true}')
        fi
        model_thinking_args=(--thinking --max-tokens 16384)
    else
        if [ -n "$control" ]; then
            printf 'chain-run: STACK_CHAIN_THINKING_CONTROL requires STACK_CHAIN_THINKING=1\n' >&2
            return 2
        fi
        if [ -n "$effort" ]; then
            printf 'chain-run: STACK_CHAIN_THINKING_EFFORT requires STACK_CHAIN_THINKING=1\n' >&2
            return 2
        fi
        if [ -n "$thinking_json" ]; then
            printf 'chain-run: STACK_CHAIN_THINKING_JSON requires STACK_CHAIN_THINKING=1\n' >&2
            return 2
        fi
    fi
    # Release chain11: the 27B jobs on an H100 need vLLM's triton GDN prefill
    # backend; the 8B and 9B jobs on the A100 must not get the flag.  Only that
    # one value is accepted; empty means no switch.  A wrong value (a line feed
    # or a carriage return included) stops the run here, with one line on
    # standard error, like the model values; the value is never printed.  It is
    # checked before the model values so that a bad GDN value always prints this
    # line.
    if [ -n "$gdn" ]; then
        if [ "$gdn" != "triton" ]; then
            printf 'chain-run: STACK_CHAIN_GDN_PREFILL_BACKEND must be triton\n' >&2
            return 2
        fi
        gdn_override=1
        gdn_prefill_backend_args=(--gdn-prefill-backend triton)
    fi
    if [ -n "${STACK_CHAIN_HARD_STOP_SECONDS+x}" ]; then
        seconds_set=1
        seconds="${STACK_CHAIN_HARD_STOP_SECONDS}"
    fi
    # A value is one line: grep -Eq would accept a value whose first line
    # matches and ignore the rest, and $(...) drops a trailing line break.  The
    # rejected value is never printed.
    case "$alias" in
        *$'\n'*|*$'\r'*)
            printf 'chain-run: STACK_CHAIN_MODEL_ALIAS must match ^[a-z0-9][a-z0-9._-]{0,63}$\n' >&2
            return 2 ;;
    esac
    case "$revision" in
        *$'\n'*|*$'\r'*)
            printf 'chain-run: STACK_CHAIN_MODEL_REVISION must be 40 lowercase hexadecimal characters\n' >&2
            return 2 ;;
    esac
    case "$snapshot" in
        *$'\n'*|*$'\r'*)
            printf 'chain-run: STACK_CHAIN_MODEL_SNAPSHOT must be an absolute path to an existing directory holding config.json whose last two components are snapshots/<revision>\n' >&2
            return 2 ;;
    esac
    case "$seconds" in
        *$'\n'*|*$'\r'*)
            printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to %s\n' "$hard_stop_max" >&2
            return 2 ;;
    esac
    if [ -n "$alias" ] || [ -n "$revision" ] || [ -n "$snapshot" ]; then
        if [ -z "$alias" ] || [ -z "$revision" ] || [ -z "$snapshot" ]; then
            printf 'chain-run: STACK_CHAIN_MODEL_ALIAS, STACK_CHAIN_MODEL_REVISION and STACK_CHAIN_MODEL_SNAPSHOT are all or none\n' >&2
            return 2
        fi
        # grep, not [[ =~ ]]: bash's nocasematch option would make the regex case-insensitive.
        if ! printf '%s\n' "$alias" | LC_ALL=C grep -Eq '^[a-z0-9][a-z0-9._-]{0,63}$'; then
            printf 'chain-run: STACK_CHAIN_MODEL_ALIAS must match ^[a-z0-9][a-z0-9._-]{0,63}$\n' >&2
            return 2
        fi
        if ! printf '%s\n' "$revision" | LC_ALL=C grep -Eq '^[0-9a-f]{40}$'; then
            printf 'chain-run: STACK_CHAIN_MODEL_REVISION must be 40 lowercase hexadecimal characters\n' >&2
            return 2
        fi
        case "$snapshot" in
            /*) ;;
            *)
                printf 'chain-run: STACK_CHAIN_MODEL_SNAPSHOT must be an absolute path to an existing directory holding config.json whose last two components are snapshots/<revision>\n' >&2
                return 2 ;;
        esac
        # tr, not ${x//\/\//\/}: bash 3.2 keeps the backslashes of that spelling.
        snapshot_dir="$(printf '%s' "$snapshot" | tr -s '/')"
        while [ "${snapshot_dir%/}" != "$snapshot_dir" ]; do
            snapshot_dir="${snapshot_dir%/}"
        done
        parent="${snapshot_dir%/*}"
        if [ ! -d "$snapshot_dir" ] || [ ! -f "$snapshot_dir/config.json" ] \
                || [ "${snapshot_dir##*/}" != "$revision" ] \
                || [ "${parent##*/}" != "snapshots" ]; then
            printf 'chain-run: STACK_CHAIN_MODEL_SNAPSHOT must be an absolute path to an existing directory holding config.json whose last two components are snapshots/<revision>\n' >&2
            return 2
        fi
        model_alias="$alias"
        model_revision="$revision"
        model_snapshot="$snapshot"
        model_override=1
    else
        model_revision="b968826d9c46dd6066d109eabc6255188de91218"
        model_alias="cp5105-qwen3-8b"
        model_snapshot="$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-8B/snapshots/$model_revision"
    fi
    if [ "$seconds_set" = 1 ]; then
        hard_stop_override=1
        case "$seconds" in
            ''|*[!0-9]*)
                printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to %s\n' "$hard_stop_max" >&2
                return 2 ;;
        esac
        while [ "${seconds#0}" != "$seconds" ]; do
            seconds="${seconds#0}"
        done
        if [ -z "$seconds" ] || [ "${#seconds}" -gt 5 ]; then
            printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to %s\n' "$hard_stop_max" >&2
            return 2
        fi
        value=$((10#$seconds))
        if [ "$value" -lt 600 ] || [ "$value" -gt "$hard_stop_max" ]; then
            printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to %s\n' "$hard_stop_max" >&2
            return 2
        fi
        if [ -n "${SLURM_JOB_END_TIME+x}" ]; then
            case "$SLURM_JOB_END_TIME" in
                *$'\n'*|*$'\r'*)
                    printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS cannot be checked: SLURM_JOB_END_TIME must be an integer number of epoch seconds\n' >&2
                    return 2 ;;
            esac
            if ! printf '%s\n' "$SLURM_JOB_END_TIME" | LC_ALL=C grep -Eq '^[0-9]{1,10}$'; then
                printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS cannot be checked: SLURM_JOB_END_TIME must be an integer number of epoch seconds\n' >&2
                return 2
            fi
            if [ "$((job_started_at + value + 1020))" -gt "$SLURM_JOB_END_TIME" ]; then
                printf 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS does not fit before SLURM_JOB_END_TIME (job_started_at + value + 1020 is after it)\n' >&2
                return 2
            fi
        fi
        hard_stop_seconds="$value"
    else
        hard_stop_seconds=2580
    fi
    return 0
}


chain_src="${STACK_CHAIN_SRC:-$HOME/src/analytics-agent-chain-v01}"
chain_pack="${STACK_CHAIN_PACK:-$SCRIPT_DIR/chain-pack}"
chain_reference="${STACK_CHAIN_REFERENCE:-$SCRIPT_DIR/chain-reference}"
chain_python="${STACK_CHAIN_PYTHON:-$HOME/src/FlowMesh/.venv/bin/python}"
# The intake directory is matched by its date and suffix, not written out in full.
dump="${STACK_CHAIN_DUMP:-$(printf '%s\n' "$HOME"/slurm/*-intake-r2-20260908.McMobj/demo.dump | head -n 1)}"
dump_sha256="4bf135762f322fd668631262b554978fc99a983442f457a853c9ab44d71d425a"
# The model values and the hard stop are set by chain_model_variables at
# the top of this script (release chain11); without the new variables they are
# the values of commit 80d9470.
model_budget_seconds="${STACK_CHAIN_MODEL_BUDGET_SECONDS:-2400}"
vllm_ready_seconds="${STACK_CHAIN_VLLM_READY_SECONDS:-600}"
# The toolkit FlashInfer compiles vLLM's sampler with. Without CUDA_HOME it takes the first
# nvcc on the node's PATH, which differs between nodes.
vllm_cuda_home="${STACK_CHAIN_CUDA_HOME:-/usr/local/cuda}"
call_deadline_seconds=300
# Release chain3: the model phase's adapter starts no rewrite later than this
# into one planner call. With the deadline of one model call above, the call
# ends below the planner timeout of chain-trajectory.yaml; test-stack-scripts.sh
# checks the sum.
rewrite_start_limit_seconds=540
max_model_len=16384
planner_timeout_seconds=900
# Release chain4: every rewrite is asked with this seed; the first reply of a
# step keeps the trajectory's seed (0 or 1).
rewrite_seed=67
job_started_at="${STACK_JOB_STARTED_AT-$(date +%s)}"
chain_model_variables || exit 2
if [ "$model_override" = 1 ] || [ "$hard_stop_override" = 1 ]; then
    log "CHAIN_MODEL_OVERRIDE alias=$model_alias revision=$model_revision hard_stop_seconds=$hard_stop_seconds"
fi
if [ "${gdn_override:-0}" = 1 ]; then
    log "CHAIN_GDN_PREFILL_BACKEND value=triton"
fi
if [ "$thinking_profile" = 1 ]; then
    log "CHAIN_THINKING enabled=$((1 - thinking_control)) effort=$thinking_effort json=$thinking_json_mode max_model_len=32768 max_tokens=16384 call_deadline_seconds=1200 rewrite_start_limit_seconds=2400 planner_timeout_seconds=3700 reasoning_parser=qwen3"
fi
# The model phase ends hard_stop_seconds after the job started at the latest
# (2580, 43 minutes, unless the environment overrides it); the rest of the hour
# is for collecting records, the checkpoints and the teardown.
hard_stop=$((job_started_at + hard_stop_seconds))

# shellcheck disable=SC1091
source "$SCRIPT_DIR/stack-env.sh"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/process-lib.sh"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/chain-text-lib.sh"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/chain-memory-lib.sh"

# -- thinking profile ----------------------------------------------------------

render_thinking_trajectory() {
    # Release chain12: the template keeps timeout_sec: 900.0; the profile's
    # rendered copy has 3700.0.  Not one occurrence stops the run with one line.
    local count
    count="$(grep -c 'timeout_sec: 900.0' "$SCRIPT_DIR/chain-trajectory.yaml" || true)"
    api_keys="$(grep -c '^  api:$' "$SCRIPT_DIR/chain-trajectory.yaml" || true)"
    if [ "$count" != 1 ] || [ "$api_keys" != 1 ]; then
        printf 'chain-run: chain-trajectory.yaml must hold exactly one timeout_sec: 900.0 (found %s)\n' "$count" >&2
        exit 1
    fi
    sed 's/^    timeout_sec: 900\.0$/    timeout_sec: 3700.0/' \
        "$SCRIPT_DIR/chain-trajectory.yaml" >"$chain_dir/chain-trajectory.thinking.yaml" || exit 1
    api_timeout="$(awk '/^  api:$/ { inside = 1; next }
        inside && /^  [^ ]/ { exit }
        inside && /^    timeout_sec: / { print; exit }' "$chain_dir/chain-trajectory.thinking.yaml")"
    if [ "$api_timeout" != "    timeout_sec: 3700.0" ] ||
            grep -Fq '    timeout_sec: 900.0' "$chain_dir/chain-trajectory.thinking.yaml"; then
        printf 'chain-run: the rendered trajectory yaml has no 3700.0 planner timeout\n' >&2
        exit 1
    fi
    trajectory_template="$chain_dir/chain-trajectory.thinking.yaml"
}

chain_dir="$STACK_ROOT/logs/chain"
archive_dir="$STACK_LOG_ARCHIVE_ROOT/stack-logs-${SLURM_JOB_ID:-manual}-$(hostname)/chain"
api_base="http://127.0.0.1:$STACK_LUMILAKE_PORT/api/v1"
gateway_base="http://127.0.0.1:$STACK_GATEWAY_PORT"
adapter_token_file="$STACK_RUNTIME_DIR/chain-adapter.token"
adapter_port_file=""
current_trajectory=""
stop_failed=0
scratch_count=0
vllm_key_file="$STACK_RUNTIME_DIR/chain-vllm.key"
vllm_curl_config="$STACK_CURL_CONFIG_DIR/chain-vllm.conf"
service_env_dir="$STACK_RUNTIME_DIR/service-env"
mkdir -p "$chain_dir/trajectories" "$chain_dir/vllm" "$service_env_dir"
chmod 700 "$chain_dir" "$chain_dir/trajectories" "$chain_dir/vllm" "$service_env_dir"
trajectory_template="$SCRIPT_DIR/chain-trajectory.yaml"
[ "$thinking_profile" != 1 ] || render_thinking_trajectory
text_vars

# -- helpers -----------------------------------------------------------------

lumilake_api() {
    # Usage: lumilake_api METHOD PATH OUTFILE [curl args...]; prints the HTTP code.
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

set_state() {
    # Usage: set_state TRAJECTORY STATE [KEY VALUE]...
    python3 - "$run_dir/run-state.json" "$@" <<'PY'
import json
import os
import sys
import time

path, trajectory, state = sys.argv[1:4]
try:
    data = json.load(open(path, encoding="utf-8"))
except (OSError, ValueError):
    data = {}
entry = data.setdefault(trajectory, {})
entry["state"] = state
entry[state + "_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
extra = sys.argv[4:]
entry.update(dict(zip(extra[0::2], extra[1::2])))
with open(path + ".tmp", "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2, sort_keys=True)
os.replace(path + ".tmp", path)
PY
}

redact_copy() {
    # Usage: redact_copy in-place|archive. Every secret (the adapter token, the
    # vLLM key and, in chain8, the proxy's bearer) is replaced by
    # <redacted>. "archive" writes a redacted copy of logs/chain into the job's
    # log archive and leaves the evidence untouched, so it is safe while the
    # services still append to their logs; "in-place" rewrites the evidence
    # itself and is used once, after both services have stopped, because the
    # job's cleanup copies the whole logs directory. A secret file that exists
    # but cannot be read, or any file that cannot be handled, fails the call.
    python3 - "$1" "$chain_dir" "$archive_dir" "$adapter_token_file" "$vllm_key_file" \
        "$text_bearer_file" <<'PY'
import os
import sys

mode, source, target = sys.argv[1:4]
secrets = []
for path in sys.argv[4:]:
    if not os.path.exists(path):
        continue  # not generated yet
    value = open(path, encoding="utf-8").read().strip().encode("utf-8")
    if len(value) < 32:
        sys.exit("secret file %s is too short to redact safely" % os.path.basename(path))
    secrets.append(value)
for root, _dirs, files in os.walk(source):
    relative = os.path.relpath(root, source)
    out_dir = target if relative == "." else os.path.join(target, relative)
    if mode == "archive":
        os.makedirs(out_dir, mode=0o700, exist_ok=True)
    for name in files:
        path = os.path.join(root, name)
        with open(path, "rb") as handle:
            data = handle.read()
        cleaned = data
        for secret in secrets:
            cleaned = cleaned.replace(secret, b"<redacted>")
        if mode == "archive":
            partial = os.path.join(out_dir, name + ".partial")
            with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
                handle.write(cleaned)
            os.replace(partial, os.path.join(out_dir, name))
        elif cleaned != data:
            with open(path, "wb") as handle:
                handle.write(cleaned)
PY
}

archive_copy() {
    # Evidence must survive a job that is killed later.
    mkdir -p "$archive_dir" && chmod 700 "$archive_dir" && redact_copy archive || \
        log "CHAIN_ARCHIVE_COPY_FAILED"
}

write_env_file() {
    # Usage: write_env_file NAME VAR=VALUE...; sets SERVICE_ENV_FILE (0600).
    local name="$1" pair
    shift
    SERVICE_ENV_FILE="$service_env_dir/$name.env"
    : >"$SERVICE_ENV_FILE"
    chmod 600 "$SERVICE_ENV_FILE"
    for pair in "$@"; do
        printf 'export %s=%q\n' "${pair%%=*}" "${pair#*=}" >>"$SERVICE_ENV_FILE"
    done
}

start_clean_service() {
    # Usage: start_clean_service [--supervise-child] NAME LOGFILE ENVFILE WORKDIR command...
    # --supervise-child keeps run-service.sh's shell as the tracked process, as
    # stack-up.sh does for Redis: vLLM sets its own process title, which wipes
    # the deployment marker the tracker reads from /proc/<pid>/environ.
    local supervise=()
    if [ "$1" = "--supervise-child" ]; then
        supervise=(--supervise-child)
        shift
    fi
    local name="$1" logfile="$2" env_file="$3" workdir="$4"
    shift 4
    start_tracked_service "$name" "$logfile" \
        env -i "HOME=$HOME" "PATH=$PATH" \
        "STACK_DEPLOYMENT_ID=$STACK_DEPLOYMENT_ID" "STACK_RUNTIME_DIR=$STACK_RUNTIME_DIR" \
        bash "$SCRIPT_DIR/run-service.sh" ${supervise[@]+"${supervise[@]}"} \
        "$env_file" "$workdir" "$@"
}

stop_adapter() {
    stop_tracked_service chain-adapter 20 || { log "could not confirm the adapter stopped"; stop_failed=1; }
}
stop_vllm() {
    stop_tracked_service chain-vllm 60 || { log "could not confirm vLLM stopped"; stop_failed=1; }
}

finish_evidence() {
    # Both services are stopped by now. A trajectory a signal cut short is
    # closed as interrupted; then the evidence itself is redacted, because the
    # job's cleanup copies the whole logs directory into the archive.
    if [ -n "$current_trajectory" ]; then
        set_state "$current_trajectory" interrupted
        current_trajectory=""
    fi
    if ! redact_copy in-place; then
        log "CHAIN_REDACTION_FAILED"
        return 1
    fi
    archive_copy
}

on_exit() {
    local rc=$?
    stop_adapter
    stop_text_proxy
    stop_vllm
    secret_scan
    finish_evidence || rc=1
    [ "$stop_failed" -eq 0 ] || { log "CHAIN_SERVICE_STOP_FAILED"; rc=1; }
    exit "$rc"
}
trap on_exit EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

gateway_rows() {
    # Usage: gateway_rows SQL OUTFILE; rows as JSON lines, through /retrieve.
    local sql="$1" out="$2" response uri
    scratch_count=$((scratch_count + 1))
    response="$STACK_RUNTIME_DIR/chain-retrieve.$$.$scratch_count.json"
    python3 -c 'import json, sys; print(json.dumps({"sql": sys.argv[1], "output_format": "jsonl"}))' \
        "$sql" >"$response.request" || return 1
    curl --connect-timeout 2 --max-time 60 -fsS --config "$STACK_GATEWAY_CURL_CONFIG" \
        -H 'Content-Type: application/json' --data-binary @"$response.request" \
        "$gateway_base/retrieve" >"$response" || return 1
    uri="$(json_field "$response" materialized_uri)" || return 1
    case "$uri" in /materialized/*) ;; *) return 1 ;; esac
    curl --connect-timeout 2 --max-time 60 -fsS --config "$STACK_GATEWAY_CURL_CONFIG" \
        "$gateway_base$uri" >"$out" || return 1
}

# -- 1. data -----------------------------------------------------------------

restore_data() {
    local actual
    [ -r "$dump" ] || { log "dump not readable: $dump"; return 1; }
    actual="$(sha256sum "$dump" | cut -d' ' -f1)"
    [ "$actual" = "$dump_sha256" ] || { log "dump SHA-256 is $actual, expected $dump_sha256"; return 1; }
    log "dump verified; restoring the four context tables into schema demo"
    PGPASSWORD="$STACK_PGADMIN_PASSWORD" psql \
        -h 127.0.0.1 -p "$STACK_PG_PORT" -U "$STACK_PGADMIN" -d "$STACK_PGDB" \
        -v ON_ERROR_STOP=1 -qc 'CREATE SCHEMA demo' >>"$chain_dir/restore.log" 2>&1 || return 1
    PGPASSWORD="$STACK_PGADMIN_PASSWORD" pg_restore \
        -h 127.0.0.1 -p "$STACK_PG_PORT" -U "$STACK_PGADMIN" -d "$STACK_PGDB" \
        --no-owner --no-privileges --single-transaction --exit-on-error -n demo \
        -t 'fact_news-metadata' -t fact_ohlc_10m \
        -t fact_financials_std_fmp__fmp_income_statement \
        -t fact_financials_std_fmp__fmp_flow_statement \
        "$dump" >>"$chain_dir/restore.log" 2>&1 || return 1
    {
        printf 'GRANT USAGE ON SCHEMA demo TO "%s";\n' "$STACK_PGUSER"
        printf 'GRANT SELECT ON ALL TABLES IN SCHEMA demo TO "%s";\n' "$STACK_PGUSER"
        printf 'ALTER ROLE "%s" SET statement_timeout = '\''15s'\'';\n' "$STACK_PGUSER"
        printf 'ALTER ROLE "%s" SET timezone = '\''UTC'\'';\n' "$STACK_PGUSER"
    } | PGPASSWORD="$STACK_PGADMIN_PASSWORD" psql \
        -h 127.0.0.1 -p "$STACK_PG_PORT" -U "$STACK_PGADMIN" -d "$STACK_PGDB" \
        -v ON_ERROR_STOP=1 >>"$chain_dir/restore.log" 2>&1 || return 1
}

check_data() {
    # Through the gateway, as the runtime role the worker's queries run as.
    local work="$STACK_RUNTIME_DIR/chain-data-check.$$"
    mkdir -p "$work"
    gateway_rows "SELECT 'demo.fact_ohlc_10m' AS t, count(*) AS n FROM demo.fact_ohlc_10m UNION ALL SELECT 'demo.\"fact_news-metadata\"', count(*) FROM demo.\"fact_news-metadata\" UNION ALL SELECT 'demo.fact_financials_std_fmp__fmp_income_statement', count(*) FROM demo.fact_financials_std_fmp__fmp_income_statement UNION ALL SELECT 'demo.fact_financials_std_fmp__fmp_flow_statement', count(*) FROM demo.fact_financials_std_fmp__fmp_flow_statement" "$work/counts.jsonl" || return 1
    gateway_rows "SHOW timezone" "$work/timezone.jsonl" || return 1
    gateway_rows "SHOW statement_timeout" "$work/timeout.jsonl" || return 1
    gateway_rows "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'demo' ORDER BY table_name, column_name" "$work/columns.jsonl" || return 1
    python3 - "$work" "$chain_pack/physical-binding.json" "$chain_dir/data-check.json" <<'PY'
import json
import sys

work, binding_path, out = sys.argv[1:]
EXPECTED = {
    "demo.fact_ohlc_10m": 2059508,
    'demo."fact_news-metadata"': 756,
    "demo.fact_financials_std_fmp__fmp_income_statement": 14564,
    "demo.fact_financials_std_fmp__fmp_flow_statement": 13598,
}


def rows(name):
    with open("%s/%s.jsonl" % (work, name), encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


counts = {row["t"]: row["n"] for row in rows("counts")}
timezone = list(rows("timezone")[0].values())[0]
timeout = list(rows("timeout")[0].values())[0]
actual = {(row["table_name"], row["column_name"]): row["data_type"] for row in rows("columns")}
binding = json.load(open(binding_path, encoding="utf-8"))
mismatches = []
for logical, table in binding["tables"].items():
    for column, physical in table["columns"].items():
        seen = actual.get((table["name"], column))
        if seen != physical:
            mismatches.append({"table": logical, "column": column,
                               "expected": physical, "actual": seen})
result = {
    "counts": counts,
    "expected_counts": EXPECTED,
    "timezone": timezone,
    "statement_timeout": timeout,
    "type_mismatches": mismatches,
}
result["ok"] = (counts == EXPECTED and timezone == "UTC" and timeout == "15s"
                and not mismatches)
with open(out, "w", encoding="utf-8") as handle:
    json.dump(result, handle, indent=2, sort_keys=True)
print("[chain-run] data check: counts %s, timezone %s, statement_timeout %s, "
      "type mismatches %d" % (counts, timezone, timeout, len(mismatches)))
sys.exit(0 if result["ok"] else 1)
PY
}

# -- adapter and trajectories --------------------------------------------------

write_plans() {
    python3 - "$chain_pack" "$chain_dir" <<'PY'
import json
import sys

pack, out = sys.argv[1:]
cases = [case["case_id"] for case in json.load(open(pack + "/cases.json", encoding="utf-8"))["cases"]]
scripted = [{"id": "scripted", "case_id": "chain-scripted-aapl-feb", "seed": 0,
             "mode": "scripted", "replies": pack + "/scripted-replies.json"}]
model = []
for seed in (0, 1):
    for case_id in cases:
        short = case_id[len("dev-v02-"):] if case_id.startswith("dev-v02-") else case_id
        model.append({"id": "%s-s%d" % (short, seed), "case_id": case_id, "seed": seed,
                      "mode": "model"})
for name, items in (("plan-scripted", scripted), ("plan-model", model),
                    ("run-plan", scripted + model)):
    with open("%s/%s.json" % (out, name), "w", encoding="utf-8") as handle:
        json.dump({"trajectories": items}, handle, indent=2)
with open(out + "/run-state.json", "w", encoding="utf-8") as handle:
    json.dump({item["id"]: {"state": "not_started"} for item in scripted + model},
              handle, indent=2, sort_keys=True)
print(" ".join(item["id"] for item in model))
PY
}

start_adapter() {
    # Usage: start_adapter PLAN_FILE [transport args...]; sets adapter_port.
    local plan="$1" tries
    shift
    # One port file per start, so a stale one is never read and none is deleted.
    # The pass tag keeps the names of chain8's later passes apart.
    adapter_port_file="$STACK_RUNTIME_DIR/chain-adapter.${pass_tag}$(basename "$plan" .json).port"
    [ ! -e "$adapter_port_file" ] || { log "port file already exists: $adapter_port_file"; return 1; }
    start_clean_service chain-adapter "$run_dir/adapter.log" "$adapter_env" "$chain_src" \
        "$chain_python" -m analytics_agent.chain.adapter \
        --pack-dir "$chain_pack" --trajectories "$plan" \
        --record-dir "$run_dir/adapter" --token-file "$adapter_token_file" \
        --port-file "$adapter_port_file" "$@" || return 1
    for tries in $(seq 1 240); do
        [ -s "$adapter_port_file" ] && break
        tracked_process_alive chain-adapter || { log "adapter exited; see adapter.log"; return 1; }
        sleep 0.5
    done
    adapter_port="$(cat "$adapter_port_file" 2>/dev/null || true)"
    case "$adapter_port" in ''|*[!0-9]*) log "adapter reported no port"; return 1 ;; esac
    log "adapter on 127.0.0.1:$adapter_port for $(basename "$plan")"
}

run_trajectory() {
    # Usage: run_trajectory ID DEADLINE_EPOCH; returns 0 when the parent job
    # reached a terminal status before the deadline.
    local id="$1" deadline="$2" base="$run_dir/trajectories/$1" request code parent_id \
        parent_status="" status index child_id started started_local
    mkdir -p "$base"
    started="$(date +%s)"
    started_local="$(date '+%m-%d %H:%M:%S')"
    current_trajectory="$id"
    request="$STACK_RUNTIME_DIR/chain-${pass_tag}$id.$$.request.json"
    python3 - "$trajectory_template" "$adapter_token_file" "$adapter_port" "$id" \
        "$request" "$base/workflow.yaml" "$base/submit-request.json" <<'PY' || { log "$id: could not build the request"; current_trajectory=""; return 1; }
import json
import sys

template, token_path, port, trajectory, request_path, workflow_copy, request_copy = sys.argv[1:]
token = open(token_path, encoding="utf-8").read().strip()
workflow = (open(template, encoding="utf-8").read()
            .replace("__ADAPTER_PORT__", port).replace("__ADAPTER_TOKEN__", token)
            .replace("__TRAJECTORY__", trajectory))
prefix = "chain-v01/%s/" % trajectory
body = {"data": [{"name": "chain-%s" % trajectory, "workflow": workflow,
                  "inputs": {"Symbols": ["chain"]},
                  "output_location": {"type": "s3", "prefix": prefix}}]}
with open(request_path, "w", encoding="utf-8") as handle:
    json.dump(body, handle)
with open(workflow_copy, "w", encoding="utf-8") as handle:
    handle.write(workflow.replace(token, "<redacted>"))
with open(request_copy, "w", encoding="utf-8") as handle:
    handle.write(json.dumps(body).replace(token, "<redacted>"))
PY
    chmod 600 "$request"
    set_state "$id" running
    code="$(lumilake_api POST /jobs "$base/submit-response.json" \
        -H 'Content-Type: application/json' -H 'Workflow-Format: yaml' \
        --data-binary @"$request")" || code=000
    if [ "$code" != 200 ]; then
        log "$id: submit returned HTTP $code"
        set_state "$id" finished submit_http "$code"
        current_trajectory=""
        return 1
    fi
    parent_id="$(json_field "$base/submit-response.json" data.job_id 2>/dev/null)"
    safe_job_id "$parent_id" || {
        log "$id: unexpected parent job id"; set_state "$id" finished; current_trajectory=""; return 1; }
    set_state "$id" running parent_id "$parent_id"
    while :; do
        code="$(lumilake_api GET "/jobs/$parent_id" "$base/parent-record.poll.json")" || code=000
        if [ "$code" = 200 ] && status="$(json_field "$base/parent-record.poll.json" data.status 2>/dev/null)"; then
            cp "$base/parent-record.poll.json" "$base/parent-record.json"
            parent_status="$status"
            case "$parent_status" in completed|failed|cancelled) break ;; esac
        fi
        [ "$(date +%s)" -ge "$deadline" ] && break
        sleep 2
    done
    lumilake_api GET "/jobs/$parent_id/result" "$base/parent-result.json" >/dev/null || true
    lumilake_api GET "/jobs/$parent_id/progress" "$base/parent-progress.json" >/dev/null || true
    index=0
    for child_id in $(json_field "$base/parent-record.json" data.child_job_ids 2>/dev/null || true); do
        safe_job_id "$child_id" || continue
        index=$((index + 1))
        lumilake_api GET "/jobs/$child_id" "$base/child-$index-record.json" >/dev/null || true
        lumilake_api GET "/jobs/$child_id/result" "$base/child-$index-result.json" >/dev/null || true
    done
    printf '{"started": %s, "ended": %s, "started_local": "%s", "ended_local": "%s"}\n' \
        "$started" "$(date +%s)" "$started_local" "$(date '+%m-%d %H:%M:%S')" >"$base/timing.json"
    current_trajectory=""
    case "$parent_status" in
        completed|failed|cancelled)
            set_state "$id" finished parent_status "$parent_status"
            log "$id: parent $parent_id $parent_status, $index child job(s), $(( $(date +%s) - started ))s"
            return 0 ;;
    esac
    set_state "$id" interrupted parent_status "${parent_status:-unknown}"
    log "$id: not finished at the deadline (status ${parent_status:-unknown})"
    return 1
}

# -- vLLM ----------------------------------------------------------------------

start_vllm() {
    local venv_bin tries code started
    [ "${memory_strict_stop:-0}" != 1 ] || return 1
    if [ "${hard_stop_override:-0}" = 1 ] && [ "$(date +%s)" -ge "$hard_stop" ]; then
        log "CHAIN_MODEL_HARD_STOP the model phase's hard stop passed before the model server started"
        return 1
    fi
    venv_bin="$(dirname "$chain_python")"
    vllm_port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')" || return 1
    python3 -c 'import secrets; print(secrets.token_hex(32))' >"$vllm_key_file" || return 1
    chmod 600 "$vllm_key_file"
    printf 'header = "Authorization: Bearer %s"\n' "$(cat "$vllm_key_file")" >"$vllm_curl_config"
    chmod 600 "$vllm_curl_config"
    {
        echo "nvcc on PATH: $(command -v nvcc 2>/dev/null || echo none)"
        echo "CUDA_HOME for vLLM: $vllm_cuda_home"
        "$vllm_cuda_home/bin/nvcc" --version 2>&1 | tail -n 2
    } >"$chain_dir/vllm/toolkit.txt" 2>&1
    [ -x "$vllm_cuda_home/bin/nvcc" ] || {
        log "no nvcc under $vllm_cuda_home; vLLM is not started"; return 1; }
    write_env_file chain-vllm "PATH=$venv_bin:$PATH" "HOME=$HOME" "CUDA_HOME=$vllm_cuda_home" \
        "LANG=${LANG:-C.UTF-8}" "LC_ALL=${LC_ALL:-C.UTF-8}" \
        "PYTHONDONTWRITEBYTECODE=1" "HF_HUB_OFFLINE=1" "TRANSFORMERS_OFFLINE=1" \
        "VLLM_NO_USAGE_STATS=1" "HF_HUB_DISABLE_TELEMETRY=1" "DO_NOT_TRACK=1" \
        "CUDA_VISIBLE_DEVICES=$STACK_SLURM_GPU_TOKENS" "VLLM_API_KEY=$(cat "$vllm_key_file")"
    started="$(date +%s)"
    start_clean_service --supervise-child chain-vllm "$chain_dir/vllm/vllm.log" \
        "$SERVICE_ENV_FILE" "$STACK_ROOT" \
        "$chain_python" -m vllm.entrypoints.openai.api_server \
        --model "$model_snapshot" --served-model-name "$model_alias" \
        --host 127.0.0.1 --port "$vllm_port" --dtype bfloat16 --max-model-len "$max_model_len" \
        --max-num-seqs 1 --gpu-memory-utilization 0.85 --enforce-eager --seed 0 \
        --enable-log-requests --generation-config vllm \
        --override-generation-config '{"temperature": 0.7, "top_p": 0.8, "top_k": 20}' \
        ${gdn_prefill_backend_args[@]+"${gdn_prefill_backend_args[@]}"} \
        ${vllm_thinking_args[@]+"${vllm_thinking_args[@]}"} || return 1
    log "vLLM starting on 127.0.0.1:$vllm_port"
    for tries in $(seq 1 "$vllm_ready_seconds"); do
        tracked_process_alive chain-vllm || { log "vLLM exited; see vllm/vllm.log"; return 1; }
        [ "$(date +%s)" -ge "$model_deadline" ] && { log "model budget ended while vLLM was loading"; return 1; }
        code="$(curl --connect-timeout 2 --max-time 5 -sS -o /dev/null -w '%{http_code}' \
            "http://127.0.0.1:$vllm_port/health" 2>/dev/null)" || code=000
        if [ "$code" = 200 ]; then
            curl --connect-timeout 2 --max-time 10 -sS --config "$vllm_curl_config" \
                -o "$chain_dir/vllm/models.json" "http://127.0.0.1:$vllm_port/v1/models" || true
            if python3 - "$chain_dir/vllm/models.json" "$model_alias" <<'PY'
import json
import sys

try:
    ids = [item.get("id") for item in json.load(open(sys.argv[1], encoding="utf-8"))["data"]]
except Exception:
    sys.exit(1)
sys.exit(0 if sys.argv[2] in ids else 1)
PY
            then
                printf '{"ready": true, "seconds": %s, "alias": "%s"}\n' \
                    "$(( $(date +%s) - started ))" "$model_alias" >"$chain_dir/vllm/ready.json"
                nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv \
                    >"$chain_dir/vllm/gpu-after-ready.txt" 2>&1 || true
                log "vLLM ready after $(( $(date +%s) - started ))s"
                return 0
            fi
        fi
        sleep 1
    done
    log "vLLM not ready after ${vllm_ready_seconds}s"
    return 1
}

write_transport_config() {
    python3 - "$chain_dir/vllm" "$vllm_port" "$model_alias" "$model_snapshot" "$model_revision" \
        "$call_deadline_seconds" "${SLURM_JOB_ID:-manual}" "$thinking_profile" "$thinking_control" <<'PY'
import json
import sys
import time

out, port, alias, snapshot, revision, deadline, job, thinking, control = sys.argv[1:]
config = {
    "host": "127.0.0.1", "port": int(port), "path": "/v1/chat/completions",
    "expected_server_alias": alias, "model_artifact": snapshot,
    "model_revision": revision, "api_key_env": "CP5105_SOC_LOCAL_KEY",
    "socket_timeout_seconds": float(deadline), "total_deadline_seconds": float(deadline),
    "max_response_bytes": 1048576,
    "enable_thinking": bool(int(thinking)) and not bool(int(control)),
}
manifest = {
    "expected_server_alias": alias, "model_artifact": snapshot, "model_revision": revision,
    "origin": "http://127.0.0.1:%s" % port, "runtime": "vllm openai api_server",
    "lifecycle_owner": "slurm-chain1-%s" % job, "resource_owner": "slurm-chain1-%s" % job,
    "reviewed_by": "release chain1 run script (no human review)",
    "reviewed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
for name, payload in (("local-http.json", config), ("serving-manifest.json", manifest)):
    with open("%s/%s" % (out, name), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
PY
}

run_model_pass() {
    # Usage: run_model_pass PLAN_PATH DEADLINE; the model trajectories on one
    # adapter (chain7's phase 3 loop). The caller stops the adapter. text_args
    # is empty except in chain8's pass-a and pass-b.
    local choices_line="" choices_rc=0
    if start_adapter "$1" \
        --local-http-config "$chain_dir/vllm/local-http.json" \
        --serving-manifest "$chain_dir/vllm/serving-manifest.json" \
        ${text_args[@]+"${text_args[@]}"} \
        $(memory_args) \
        ${model_thinking_args[@]+"${model_thinking_args[@]}"} \
        --max-rewrites 4 --rewrite-start-limit "$rewrite_start_limit_seconds" \
        --rewrite-seed "$rewrite_seed"; then
        [ "${STACK_CHAIN_MEMORY:-}" != 1 ] || [ "${memory_ready:-0}" != 1 ] || log "CHAIN9_MEMORY_ADAPTER $(python3 -c 'import json, sys; record = json.load(open(sys.argv[1], encoding="utf-8")); choices = record["choices"]; print("chosen=%d trajectories=%d store_status=%s" % (len([1 for item in choices.values() if item["status"] == "chosen"]), len(choices), record["store_status"]))' "$run_dir/adapter/memory.json" 2>/dev/null || echo record_missing)"
        if [ "${memory_strict_choices:-0}" = 1 ]; then
            choices_line="$(timeout 120 "$chain_python" "$SCRIPT_DIR/chain-memory.py" check-expected \
                --agent-src "$chain_src/src" --start "$run_dir/adapter/memory.json" \
                --plan "$1" --expected "${memory_expected:-}" 2>&1)" && choices_rc=0 \
                || choices_rc=$?
            if [ "$choices_rc" = 124 ]; then
                log "CHAIN10_MEMORY_STOP choices timeout"
                pipeline_rc=1
                return 0
            elif [ "$choices_rc" = 0 ]; then
                log "CHAIN10_MEMORY_EXPECTED choices ${choices_line#MEMORY_EXPECTED_OK }"
            else
                log "CHAIN10_MEMORY_STOP choices ${choices_line#MEMORY_EXPECTED_FAIL }"
                pipeline_rc=1
                return 0
            fi
        fi
        for id in $model_ids; do
            if [ "$(date +%s)" -ge "$2" ]; then
                log "model budget used up; $id and the rest stay not_started"
                break
            fi
            run_trajectory "$id" "$2" || true
            archive_copy
        done
    else
        log "adapter did not start for the model trajectories"
    fi
}

# -- run -----------------------------------------------------------------------

pipeline_rc=0
# Part B: the strict state belongs to this run, never to the environment.
memory_strict_stop=0
memory_strict_setup=0
memory_strict_choices=0
memory_expected=""
python3 -c 'import secrets; print(secrets.token_hex(32))' >"$adapter_token_file"
chmod 600 "$adapter_token_file"
model_ids="$(write_plans)" || { log "could not write the run plan"; exit 1; }
wc -c <"$STACK_ROOT/logs/lumilake.log" | tr -d ' ' >"$chain_dir/lumilake-log-start-offset" 2>/dev/null || true
if [ "$text_node" = 1 ]; then
    text_setup || text_ready=0
fi

log "phase 1: data"
if restore_data && check_data; then
    log "CHAIN_DATA_OK"
else
    log "CHAIN_DATA_FAILED (see restore.log and data-check.json)"
    pipeline_rc=1
fi

log "phase 2: scripted trajectory"
write_env_file chain-adapter "PATH=$PATH" "HOME=$HOME" "PYTHONPATH=$chain_src/src" \
    "PYTHONDONTWRITEBYTECODE=1" "LANG=${LANG:-C.UTF-8}" "LC_ALL=${LC_ALL:-C.UTF-8}"
adapter_env="$SERVICE_ENV_FILE"
scripted_rc=1
if start_adapter "$chain_dir/plan-scripted.json"; then
    run_trajectory scripted "$(( $(date +%s) + 600 ))" || true
    stop_adapter
    "$chain_python" "$SCRIPT_DIR/chain-summary.py" "$chain_dir" --check-scripted \
        --reference "$chain_reference" >"$chain_dir/scripted-check.txt" 2>&1
    scripted_rc=$?
    cat "$chain_dir/scripted-check.txt"
else
    stop_adapter
fi
[ "$scripted_rc" -eq 0 ] || pipeline_rc=1
archive_copy

log "phase 3: model trajectories"
model_deadline=$(( $(date +%s) + model_budget_seconds ))
[ "$model_deadline" -le "$hard_stop" ] || model_deadline="$hard_stop"
[ "${STACK_CHAIN_MEMORY:-}" != 1 ] || memory_setup
# Part B: the expected examples of the strict pool, before vLLM starts. The
# check is under the same timeout as every chain-memory.py call.
if [ "${memory_strict_setup:-0}" = 1 ]; then
    expected_line="$(timeout 120 "$chain_python" "$SCRIPT_DIR/chain-memory.py" check-expected \
        --agent-src "$chain_src/src" --record "$chain_dir/memory/pool.json" \
        --expected "${memory_expected:-}" --pack-dir "$chain_pack" 2>&1)" && expected_rc=0 \
        || expected_rc=$?
    if [ "$expected_rc" = 124 ]; then
        log "CHAIN10_MEMORY_STOP setup timeout"
        memory_strict_stop=1
    elif [ "$expected_rc" = 0 ]; then
        log "CHAIN10_MEMORY_EXPECTED setup ${expected_line#MEMORY_EXPECTED_OK }"
    else
        log "CHAIN10_MEMORY_STOP setup ${expected_line#MEMORY_EXPECTED_FAIL }"
        memory_strict_stop=1
    fi
fi
[ "${memory_strict_stop:-0}" != 1 ] || pipeline_rc=1
if start_vllm; then
    write_transport_config
    write_env_file chain-adapter "PATH=$PATH" "HOME=$HOME" "PYTHONPATH=$chain_src/src" \
        "PYTHONDONTWRITEBYTECODE=1" "LANG=${LANG:-C.UTF-8}" "LC_ALL=${LC_ALL:-C.UTF-8}" \
        "CP5105_SOC_LOCAL_KEY=$(cat "$vllm_key_file")"
    adapter_env="$SERVICE_ENV_FILE"
    # chain8 phase 4 (after adapter_env is taken: the proxy writes its own env file).
    if [ "$text_ready" = 1 ]; then
        text_preflight
        if ! start_text_proxy; then
            text_ready=0
            [ -n "$text_skip_reason" ] || text_skip_reason=proxy
        fi
    fi
    # The two paths are decided here, once: with text_pass_a=0 the rest is chain7's.
    if [ "$text_ready" = 1 ]; then
        text_pass_a=1
    elif [ -n "$text_skip_reason" ]; then
        log "CHAIN8_TEXT_SKIPPED $text_skip_reason"
    fi
    if [ "$text_pass_a" = 1 ]; then
        run_dir="$chain_dir"
        pass_tag=""
        mark_offset pass-a-start
        set_text_args view
    fi
    run_model_pass "$chain_dir/plan-model.json" "$model_deadline"
    stop_adapter
    [ "$text_pass_a" != 1 ] || mark_offset pass-a-end
    [ "${STACK_CHAIN_MEMORY:-}" != 1 ] || memory_archive
else
    if [ "$text_ready" = 1 ]; then
        text_ready=0
        [ -n "$text_skip_reason" ] || text_skip_reason=vllm
    fi
    printf '{"ready": false}\n' >"$chain_dir/vllm/ready.json"
    log "CHAIN_VLLM_NOT_READY; question 2 has no answer in this run"
    [ -z "$text_skip_reason" ] || log "CHAIN8_TEXT_SKIPPED $text_skip_reason"
fi

if [ "$text_pass_a" = 1 ]; then
    # finals-a: the four scripted finals in view mode, no model request.
    if [ "$stop_failed" -ne 0 ]; then
        finals_a_skip=adapter
    elif [ "$(date +%s)" -ge "$start_limit_finals_a" ]; then
        finals_a_skip=time
    else
        run_dir="$finals_a_dir"
        pass_tag=finals-a.
        set_text_args view
        run_finals finals-a "$finals_a_dir" "$hard_stop_finals_a"
    fi
    [ -z "$finals_a_skip" ] || log "CHAIN8_FINALS_A_SKIPPED $finals_a_skip"
    mark_offset finals-a-end

    # Our own text request for arm A: the first send of every prompt.
    run_own_step pass-a "$chain_dir" "$hard_stop_own_a"
    run_own_step finals-a "$finals_a_dir" "$hard_stop_own_a"
    mark_offset own-a-end

    close_arm_a

    # pass-b: the model trajectories again, the engine sends the text request.
    mark_offset pass-b-start
    if ! proxy_alive; then
        pass_b_skip=proxy
    elif [ "$stop_failed" -ne 0 ]; then
        pass_b_skip=adapter
    elif [ "$(date +%s)" -ge "$start_limit_b" ]; then
        pass_b_skip=time
    else
        run_dir="$passb_dir"
        pass_tag=pass-b.
        set_text_args engine pass-b
        deadline_b=$(( $(date +%s) + 2400 ))
        [ "$deadline_b" -le "$hard_stop_b" ] || deadline_b="$hard_stop_b"
        run_model_pass "$passb_dir/plan-model.json" "$deadline_b"
        stop_adapter
    fi
    [ -z "$pass_b_skip" ] || log "CHAIN8_PASS_B_SKIPPED $pass_b_skip"
    mark_offset pass-b-end

    run_own_step pass-b "$passb_dir" "$hard_stop_own_b1"
    mark_offset own-b1-end

    # finals-b: the four scripted finals, the engine sends the text request.
    if ! proxy_alive; then
        finals_b_skip=proxy
    elif [ "$stop_failed" -ne 0 ]; then
        finals_b_skip=adapter
    elif [ "$(date +%s)" -ge "$start_limit_finals_b" ]; then
        finals_b_skip=time
    else
        run_dir="$finals_b_dir"
        pass_tag=finals-b.
        set_text_args engine finals-b
        run_finals finals-b "$finals_b_dir" "$hard_stop_finals_b"
    fi
    [ -z "$finals_b_skip" ] || log "CHAIN8_FINALS_B_SKIPPED $finals_b_skip"
    mark_offset finals-b-end

    run_own_step finals-b "$finals_b_dir" "$hard_stop_own_b2"
    mark_offset own-b2-end

    close_arm_b

    stop_text_proxy
    stop_vllm
    "$chain_python" "$SCRIPT_DIR/chain-text-summary.py" "$chain_dir" \
        --json "$chain_dir/text-summary.json" >"$chain_dir/text-summary.txt" 2>&1 || true
    cat "$chain_dir/text-summary.txt"
else
    stop_text_proxy
    stop_vllm

    start_offset="$(cat "$chain_dir/lumilake-log-start-offset" 2>/dev/null || echo 0)"
    case "$start_offset" in ''|*[!0-9]*) start_offset=0 ;; esac
    tail -c "+$((start_offset + 1))" "$STACK_ROOT/logs/lumilake.log" >"$chain_dir/lumilake-window.log" 2>/dev/null || true
    "$chain_python" "$SCRIPT_DIR/chain-summary.py" "$chain_dir" --json "$chain_dir/summary.json" \
        >"$chain_dir/summary.txt" 2>&1 || true
    cat "$chain_dir/summary.txt"
fi
if [ "$pipeline_rc" -eq 0 ]; then
    log "CHAIN_PIPELINE_OK"
else
    log "CHAIN_PIPELINE_FAILED"
fi
# The EXIT trap stops nothing more (both services are down), closes the
# evidence and turns a failed stop or a failed redaction into exit code 1.
exit "$pipeline_rc"
