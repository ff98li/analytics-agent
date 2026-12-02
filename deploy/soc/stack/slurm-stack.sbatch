#!/bin/bash
#SBATCH --job-name=lumilake-stack
#SBATCH --partition=gpu-long
#SBATCH --gres=gpu:a100-40:1
#SBATCH --cpus-per-task=16
#SBATCH --mem=48G
#SBATCH --time=3-00:00:00
#SBATCH --signal=B:TERM@600
#SBATCH --output=08-lumilake-stack-%j.out
#SBATCH --error=08-lumilake-stack-%j.err

# Single-node stack with authenticated loopback services. Slurm normally shares
# the node network namespace, so loopback alone is never treated as isolation.
#
# One-hour integration jobs can submit this same file with --time=01:00:00 and
# --export=ALL,STACK_TEST_MODE=1. Test mode starts, runs L2 + E2E + an atomic
# checkpoint, then exits cleanly so Slurm records COMPLETED (no scancel needed).
# STACK_DYNAMIC_SMOKE=1 adds the scripted two-round workflow of stack1;
# STACK_CHAIN_RUN=1 adds release chain1 (chain-run.sh).

set -Eeuo pipefail
umask 077
slurm_log_dir="${SLURM_SUBMIT_DIR:-$PWD}"
for slurm_log in \
    "$slurm_log_dir/08-lumilake-stack-${SLURM_JOB_ID}.out" \
    "$slurm_log_dir/08-lumilake-stack-${SLURM_JOB_ID}.err"; do
    [ ! -e "$slurm_log" ] || chmod 600 "$slurm_log"
done
unset slurm_log slurm_log_dir
STACK_DIR="${STACK_DIR:-$HOME/lakehouse/stack}"
# shellcheck disable=SC1090
source "$STACK_DIR/stack-env.sh"

# Release chain12: with STACK_CHAIN_THINKING=1 the timeout around chain-run.sh
# can be raised from 4800 to 40000 seconds; the value is refused without the
# switch, one line on stderr and exit 2 before chain-run.sh starts.
chain_run_timeout=4800
chain_run_timeout_variables() {
    local value stripped
    if [ -n "${STACK_CHAIN_RUN_TIMEOUT_SECONDS+x}" ]; then
        if [ "${STACK_CHAIN_THINKING:-}" != "1" ]; then
            printf 'chain-run: STACK_CHAIN_RUN_TIMEOUT_SECONDS requires STACK_CHAIN_THINKING=1\n' >&2
            return 2
        fi
        value="${STACK_CHAIN_RUN_TIMEOUT_SECONDS}"
        case "$value" in
            ''|*[!0-9]*)
                printf 'chain-run: STACK_CHAIN_RUN_TIMEOUT_SECONDS must be an integer from 4800 to 40000\n' >&2
                return 2 ;;
        esac
        stripped="$value"
        while [ "${stripped#0}" != "$stripped" ]; do
            stripped="${stripped#0}"
        done
        if [ -z "$stripped" ] || [ "${#stripped}" -gt 5 ]; then
            printf 'chain-run: STACK_CHAIN_RUN_TIMEOUT_SECONDS must be an integer from 4800 to 40000\n' >&2
            return 2
        fi
        value=$((10#$stripped))
        if [ "$value" -lt 4800 ] || [ "$value" -gt 40000 ]; then
            printf 'chain-run: STACK_CHAIN_RUN_TIMEOUT_SECONDS must be an integer from 4800 to 40000\n' >&2
            return 2
        fi
        chain_run_timeout="$value"
    fi
    return 0
}
chain_run_timeout_variables || exit 2
# shellcheck disable=SC1090
source "$STACK_DIR/process-lib.sh"
# shellcheck disable=SC1090
source "$STACK_DIR/checkpoint.sh"

# This copy of the stack runs a different Lumilake against a fresh database.
# It must never restore from, write to, or prune the August checkpoints, so the
# checkpoint root must be an absolute path without . or .. components that,
# with symlinks resolved, neither is nor lies inside the August root.
august_checkpoint_root="$HOME/lakehouse-checkpoints"
refuse_checkpoint_root() {
    echo "refusing to start: STACK_CHECKPOINT_ROOT=$STACK_CHECKPOINT_ROOT $1 (August checkpoint root $august_checkpoint_root)" >&2
    exit 2
}
physical_path() {
    # The deepest existing ancestor resolved through symlinks, plus the rest.
    local path="${1%/}" rest=""
    while [ -n "$path" ] && [ ! -d "$path" ]; do
        rest="/${path##*/}$rest"
        path="${path%/*}"
    done
    printf '%s%s\n' "$(cd "${path:-/}" && pwd -P)" "$rest"
}
case "$STACK_CHECKPOINT_ROOT" in
    /*) ;;
    *) refuse_checkpoint_root "is not an absolute path" ;;
esac
case "/$STACK_CHECKPOINT_ROOT/" in
    */./*|*/../*) refuse_checkpoint_root "has a . or .. component" ;;
esac
case "$(physical_path "$STACK_CHECKPOINT_ROOT")/" in
    "$(physical_path "$august_checkpoint_root")"/*)
        refuse_checkpoint_root "is or lies inside the August checkpoint root" ;;
esac

mkdir -p "$STACK_CHECKPOINT_ROOT" "$STACK_LOG_ARCHIVE_ROOT"
if [ -e "$august_checkpoint_root" ] && [ "$STACK_CHECKPOINT_ROOT" -ef "$august_checkpoint_root" ]; then
    refuse_checkpoint_root "resolves to the August checkpoint root after creation"
fi
unset -f refuse_checkpoint_root physical_path
unset august_checkpoint_root
chmod 700 "$STACK_CHECKPOINT_ROOT" "$STACK_LOG_ARCHIVE_ROOT"

cleanup_started=0
cleanup() {
    local original_rc="$1" cleanup_rc=0 archive
    if [ "$cleanup_started" -eq 1 ]; then
        exit "$original_rc"
    fi
    cleanup_started=1
    trap - EXIT TERM INT
    set +e

    echo "=== cleanup deployment=$STACK_DEPLOYMENT_ID rc=$original_rc $(date -Iseconds) ==="

    # Quiesce all writers first. If this cannot be confirmed, do not advertise
    # a potentially racing final checkpoint as last-good.
    if ! bash "$STACK_DIR/stack-down.sh" --writers-only; then
        cleanup_rc=1
    elif pg_ctl -D "$STACK_PGDATA" status >/dev/null 2>&1 && tracked_process_alive minio; then
        checkpoint_create final || cleanup_rc=1
    else
        echo "[cleanup] stores unavailable; final checkpoint skipped" >&2
        cleanup_rc=1
    fi

    bash "$STACK_DIR/stack-down.sh" --stores-only || cleanup_rc=1

    # The text node's bearer is the stack's control-plane key and rides in task
    # specs; whatever a service wrote of it, or of the chain's two other
    # secrets, into a log is replaced before the logs are archived. This never
    # changes the exit code.
    if [ "${STACK_CHAIN_TEXT_NODE:-0}" = 1 ]; then
        python3 "$STACK_DIR/chain-redact-logs.py" "$STACK_ROOT/logs" "$STACK_RUNTIME_DIR/chain-text-bearer.token" "$STACK_RUNTIME_DIR/chain-vllm.key" "$STACK_RUNTIME_DIR/chain-adapter.token" || echo "[cleanup] the log redaction did not finish" >&2
    fi

    archive="$STACK_LOG_ARCHIVE_ROOT/stack-logs-${SLURM_JOB_ID:-manual}-$(hostname)"
    mkdir -p "$archive"
    chmod 700 "$archive"
    cp -a "$STACK_ROOT/logs/." "$archive/" || cleanup_rc=1
    printf '%s\n' \
        "deployment=$STACK_DEPLOYMENT_ID" \
        "slurm_job_id=${SLURM_JOB_ID:-manual}" \
        "original_exit_code=$original_rc" \
        "cleanup_exit_code=$cleanup_rc" >"$archive/cleanup-summary.txt"
    chmod 600 "$archive/cleanup-summary.txt"

    # Preserve any original failure. A cleanup/checkpoint failure turns an
    # otherwise-successful run into failure instead of being swallowed.
    if [ "$original_rc" -ne 0 ]; then
        exit "$original_rc"
    fi
    exit "$cleanup_rc"
}

on_signal() {
    local signal_name="$1" signal_rc="$2"
    echo "=== received $signal_name; beginning early cleanup ===" >&2
    trap - TERM INT
    exit "$signal_rc"
}

trap 'cleanup "$?"' EXIT
trap 'on_signal TERM 143' TERM
trap 'on_signal INT 130' INT

export STACK_JOB_STARTED_AT="$(date +%s)"
bash "$STACK_DIR/stack-up.sh"
if [ "${STACK_DYNAMIC_SMOKE:-0}" = "1" ]; then
    # Byte offset of lumilake.log at STACK_UP_OK; the dynamic smoke keeps the
    # log from here to its own end as the window it reports on.
    wc -c <"$STACK_ROOT/logs/lumilake.log" | tr -d ' ' >"$STACK_RUNTIME_DIR/lumilake-log-start-offset"
fi
bash "$STACK_DIR/health.sh" --level 2

if [ "${STACK_TEST_MODE:-${STACK_ONESHOT:-0}}" = "1" ]; then
    echo "=== STACK_TEST_MODE: running state-changing smoke ==="
    bash "$STACK_DIR/e2e-smoke.sh"
    if [ "${STACK_DYNAMIC_SMOKE:-0}" = "1" ]; then
        echo "=== STACK_TEST_MODE: scripted two-round dynamic workflow ==="
        # The whole smoke is limited to 15 minutes; a timeout (exit 124) fails
        # the job and the EXIT trap cleans up as usual.
        timeout --signal=TERM --kill-after=30 900 bash "$STACK_DIR/dynamic-smoke.sh"
    fi
    if [ "${STACK_CHAIN_RUN:-0}" = "1" ]; then
        echo "=== STACK_TEST_MODE: release chain1 (data, scripted trajectory, model trajectories) ==="
        # chain-run.sh bounds its own phases and
        # ends its last step 73 minutes after the job started; this limit only
        # guards against a hang, and leaves it time to stop its services. Its exit
        # code is decided by the data and the scripted trajectory (and by its
        # own services stopping), and a non-zero one fails the job after the
        # usual EXIT cleanup.
        timeout --signal=TERM --kill-after=180 "$chain_run_timeout" bash "$STACK_DIR/chain-run.sh"
    fi
    if [ "${STACK_TEST_RESTORE:-1}" = "1" ]; then
        echo "=== STACK_TEST_MODE: quiesced checkpoint + in-allocation restore rehearsal ==="
        bash "$STACK_DIR/stack-down.sh" --writers-only
        checkpoint_create test
        checkpoint_validate_latest
        bash "$STACK_DIR/stack-down.sh" --stores-only
        rm -f "$STACK_RUNTIME_DIR/database.ready" "$STACK_RUNTIME_DIR/restore.complete"
        bash "$STACK_DIR/stack-up.sh"
        bash "$STACK_DIR/health.sh" --level 2
        bash "$STACK_DIR/e2e-smoke.sh"
    else
        checkpoint_create test-best-effort
        checkpoint_validate_latest
    fi
    echo "=== STACK_TEST_MODE_OK; normal EXIT cleanup will test final checkpoint + teardown ==="
    exit 0
fi

echo "=== stack up; entering monitored keepalive loop ==="
last_checkpoint="$(date +%s)"
last_deep_health="$last_checkpoint"
consecutive_health_failures=0

while true; do
    sleep 60
    now="$(date +%s)"

    if ! required_stack_processes_alive; then
        echo "required stack process lost; exiting" >&2
        exit 1
    fi

    if [ $((now - last_deep_health)) -ge 300 ]; then
        if bash "$STACK_DIR/health.sh" --level 2; then
            consecutive_health_failures=0
        else
            consecutive_health_failures=$((consecutive_health_failures + 1))
            echo "deep health failure $consecutive_health_failures/3" >&2
            if [ "$consecutive_health_failures" -ge 3 ]; then
                exit 1
            fi
        fi
        last_deep_health="$now"
    fi

    if [ $((now - last_checkpoint)) -ge 3600 ]; then
        if checkpoint_create periodic; then
            last_checkpoint="$now"
        else
            # Keep the old last-good and retry next minute; three health failures
            # still terminate the allocation if dependencies are unhealthy.
            echo "periodic checkpoint failed; last-good unchanged" >&2
        fi
    fi
done
