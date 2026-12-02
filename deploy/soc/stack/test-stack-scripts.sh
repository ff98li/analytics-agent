#!/bin/bash
# Offline regression checks; does not contact Slurm or start data services.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
test_root="$(mktemp -d /tmp/cp5105-stack-selftest.XXXXXX)"
test_child_pid=""
cleanup() {
    if [ -n "$test_child_pid" ]; then
        kill "$test_child_pid" 2>/dev/null || true
        wait "$test_child_pid" 2>/dev/null || true
    fi
    case "$test_root" in
        /tmp/cp5105-stack-selftest.*) rm -rf -- "$test_root" ;;
        *) echo "refusing unsafe self-test cleanup target: $test_root" >&2 ;;
    esac
}
trap cleanup EXIT

for file in "$SCRIPT_DIR"/*.sh "$SCRIPT_DIR"/*.sbatch; do
    bash -n "$file"
done

python3 - "$SCRIPT_DIR"/*.py <<'PY'
import ast
import sys

for path in sys.argv[1:]:
    ast.parse(open(path, encoding="utf-8").read(), path)
PY

if grep -En 'set -x|pkill[[:space:]]+-f|auth=trust|devtoken|lumilake_password' \
    "$SCRIPT_DIR/stack-env.sh" "$SCRIPT_DIR/stack-up.sh" \
    "$SCRIPT_DIR/stack-down.sh" "$SCRIPT_DIR/health.sh" \
    "$SCRIPT_DIR/checkpoint.sh" "$SCRIPT_DIR/slurm-stack.sbatch" \
    "$SCRIPT_DIR/dynamic-smoke.sh" "$SCRIPT_DIR/05e-lumilake-v0110.sbatch"; then
    echo "unsafe legacy pattern found" >&2
    exit 1
fi

STACK_ROOT="$test_root/deployment-a"
STACK_DEPLOYMENT_ID=selftest-a
export STACK_ROOT STACK_DEPLOYMENT_ID
# shellcheck disable=SC1091
source "$SCRIPT_DIR/stack-env.sh"
first_pg_password="$STACK_PGPASSWORD"
first_flowmesh_key="$FLOWMESH_API_KEY"
first_lumilake_key="$LUMILAKE_SERVER_API_KEY"
[ -n "$first_pg_password" ]
[ -n "$first_flowmesh_key" ]
[ -n "$first_lumilake_key" ]
[ "$first_flowmesh_key" = "$first_lumilake_key" ]
[ "$MINIO_APP_PASSWORD" != "$MINIO_ROOT_PASSWORD" ]
case "$STACK_REDIS_AUTH_MODE" in acl|password) ;; *) exit 1 ;; esac
case "$REDIS_URL" in redis://*"$STACK_REDIS_PASSWORD"@127.0.0.1:*) ;; *) exit 1 ;; esac
mode="$(if stat -c '%a' "$STACK_SECRETS_FILE" >/dev/null 2>&1; then stat -c '%a' "$STACK_SECRETS_FILE"; else stat -f '%Lp' "$STACK_SECRETS_FILE"; fi)"
[ "$mode" = "600" ]
openssl verify -CAfile "$SERVER_GRPC_TLS_CA_FILE" "$SERVER_GRPC_TLS_CERT_FILE" >/dev/null

# Re-sourcing the same deployment must preserve credentials.
# shellcheck disable=SC1091
source "$SCRIPT_DIR/stack-env.sh"
[ "$STACK_PGPASSWORD" = "$first_pg_password" ]
[ "$FLOWMESH_API_KEY" = "$first_flowmesh_key" ]

# A different deployment must not reuse credentials.
second_pg_password="$(
    env -u STACK_RUNTIME_DIR -u STACK_SECRETS_FILE -u STACK_GRPC_TLS_DIR \
        STACK_ROOT="$test_root/deployment-b" STACK_DEPLOYMENT_ID=selftest-b \
        bash -c 'source "$1/stack-env.sh"; printf %s "$STACK_PGPASSWORD"' _ "$SCRIPT_DIR"
)"
[ "$second_pg_password" != "$first_pg_password" ]

# Auto mode must only select the ACL config when both the server supports the
# channel-pattern rule (Redis 6.2+) and the paired CLI supports --user.
detect_redis_mode() {
    local version="$1" cli_help="$2" case_name="$3"
    env -i "HOME=$HOME" "PATH=$PATH" \
        "STACK_TEST_REDIS_VERSION=$version" \
        "STACK_TEST_REDIS_CLI_HELP=$cli_help" \
        "STACK_ROOT=$test_root/redis-$case_name" \
        "STACK_DEPLOYMENT_ID=redis-$case_name" \
        bash -c '
            redis-server() { printf "Redis server v=%s\n" "$STACK_TEST_REDIS_VERSION"; }
            redis-cli() { printf "%s\n" "$STACK_TEST_REDIS_CLI_HELP"; }
            source "$1/stack-env.sh"
            printf "%s" "$STACK_REDIS_AUTH_MODE"
        ' _ "$SCRIPT_DIR"
}
[ "$(detect_redis_mode 5.0.3 '--user username' 5-0)" = password ]
[ "$(detect_redis_mode 6.1.9 '--user username' 6-1)" = password ]
[ "$(detect_redis_mode 6.2.0 '--user username' 6-2)" = acl ]
[ "$(detect_redis_mode 7.4.0 'redis-cli help' 7-cli-mismatch)" = password ]

grep -Fq 'ON CONFLICT (symbol, date) DO UPDATE' "$SCRIPT_DIR/seed-demo-data.sql"
grep -Fq 'ON CONFLICT (symbol, "timestamp") DO UPDATE' "$SCRIPT_DIR/seed-demo-data.sql"
grep -Fq 'redis_restore_policy=discard_inflight' "$SCRIPT_DIR/checkpoint.sh"
grep -Fq '#SBATCH --signal=B:TERM@600' "$SCRIPT_DIR/slurm-stack.sbatch"
grep -Fq 'STACK_TEST_MODE' "$SCRIPT_DIR/slurm-stack.sbatch"
grep -Fq 'pid record retained' "$SCRIPT_DIR/process-lib.sh"
grep -Fq 'MINIO_APP_USER' "$SCRIPT_DIR/stack-up.sh"
grep -Fq "printf 'requirepass %s\\n'" "$SCRIPT_DIR/stack-up.sh"
grep -Fq "printf 'user default off\\n'" "$SCRIPT_DIR/stack-up.sh"
grep -Fq 'stack_redis_cli_has_user' "$SCRIPT_DIR/stack-env.sh"
grep -Fq 'stack_redis_minor' "$SCRIPT_DIR/stack-env.sh"
grep -Fq 'redis rejects unauthenticated clients' "$SCRIPT_DIR/health.sh"
grep -Fq 'ACL WHOAMI' "$SCRIPT_DIR/health.sh"

# stack-v0110: every Python service starts without syncing; the install job
# pins the lock and checks the tree's own venv; the dynamic smoke is wired into
# test mode under a 15-minute limit; the cross-round param path is the form
# v0.1.10 can forward; the planner bearer is a placeholder in the workflow.
grep -Fq 'STACK_LUMILAKE_SRC="${STACK_LUMILAKE_SRC:-$HOME/src/Lumilake}"' "$SCRIPT_DIR/stack-up.sh"
grep -Fq 'uv run --no-sync python -m lumilake_server' "$SCRIPT_DIR/stack-up.sh"
grep -Fq 'uv run --no-sync python -m server.main' "$SCRIPT_DIR/stack-up.sh"
grep -Fq 'uv run --no-sync uvicorn' "$SCRIPT_DIR/stack-up.sh"
if grep -En 'uv run( |$)' "$SCRIPT_DIR/stack-up.sh" | grep -v -- '--no-sync' | grep -v '^[0-9]*:#'; then
    echo "a service in stack-up.sh starts with a syncing uv run" >&2
    exit 1
fi
grep -Fq 'uv sync --frozen --python 3.12 --group server-runtime --extra cli --extra hook' \
    "$SCRIPT_DIR/05e-lumilake-v0110.sbatch"
grep -Fq 'unset UV_PROJECT_ENVIRONMENT VIRTUAL_ENV' "$SCRIPT_DIR/05e-lumilake-v0110.sbatch"
grep -Fq 'timeout --signal=TERM --kill-after=30 900 bash "$STACK_DIR/dynamic-smoke.sh"' \
    "$SCRIPT_DIR/slurm-stack.sbatch"
grep -Fq 'path: items.table.symbol[0]' "$SCRIPT_DIR/dyn-two-round.yaml"
grep -Fq 'authorization: Bearer __PLANNER_TOKEN__' "$SCRIPT_DIR/dyn-two-round.yaml"
if grep -En 'MC_HOST_' "$SCRIPT_DIR/dynamic-smoke.sh"; then
    echo "dynamic-smoke.sh puts a storage credential on a command line" >&2
    exit 1
fi

# chain1: the chain run is wired into test mode behind its own switch; the
# trajectory workflow carries placeholders, never a bearer, allows three
# executed rounds and never retries the planner; the run script takes the
# model key from a 0600 env file and puts no secret on a command line, checks
# the dump before restoring it, and restores only the four context tables.
grep -Fq 'timeout --signal=TERM --kill-after=180 "$chain_run_timeout" bash "$STACK_DIR/chain-run.sh"' \
    "$SCRIPT_DIR/slurm-stack.sbatch"
grep -Fq 'if [ "${STACK_CHAIN_RUN:-0}" = "1" ]; then' "$SCRIPT_DIR/slurm-stack.sbatch"
grep -Fq 'authorization: Bearer __ADAPTER_TOKEN__' "$SCRIPT_DIR/chain-trajectory.yaml"
grep -Fq 'url: http://127.0.0.1:__ADAPTER_PORT__/t/__TRAJECTORY__/v1/chat/completions' \
    "$SCRIPT_DIR/chain-trajectory.yaml"
grep -Fq 'max_rounds: 4' "$SCRIPT_DIR/chain-trajectory.yaml"
grep -Fq 'retries: 0' "$SCRIPT_DIR/chain-trajectory.yaml"
if grep -En '^library:|poll_interval' "$SCRIPT_DIR/chain-trajectory.yaml"; then
    echo "chain-trajectory.yaml carries a library or a poll interval" >&2
    exit 1
fi
if grep -En -- '--api-key|MC_HOST_|set -x' "$SCRIPT_DIR/chain-run.sh"; then
    echo "chain-run.sh puts a credential on a command line or traces" >&2
    exit 1
fi
if grep -En '(^|[^A-Za-z_])(rm|rmdir|unlink|mv)[[:space:]]' "$SCRIPT_DIR/chain-run.sh" | grep -v '^[0-9]*:[[:space:]]*#'; then
    echo "chain-run.sh removes or moves a file" >&2
    exit 1
fi
grep -Fq -- '--check-scripted \' "$SCRIPT_DIR/chain-run.sh"
grep -Fq 'start_clean_service --supervise-child chain-vllm' "$SCRIPT_DIR/chain-run.sh"

# start_clean_service passes --supervise-child through to run-service.sh, and
# the supervised shell keeps the deployment marker while its child runs.
(
    STACK_ROOT="$test_root/deployment-chain"
    STACK_DEPLOYMENT_ID=selftest-chain
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/stack-env.sh"
    eval "$(sed -n '/^start_clean_service() {$/,/^}$/p' "$SCRIPT_DIR/chain-run.sh")"
    start_tracked_service() { shift 2; printf '%s\n' "$*"; }
    plain="$(start_clean_service a log env dir prog --flag '{"k": 1}')"
    supervised="$(start_clean_service --supervise-child a log env dir prog --flag '{"k": 1}')"
    case "$plain" in *"run-service.sh env dir prog --flag {\"k\": 1}") ;; *) exit 1 ;; esac
    case "$supervised" in
        *"run-service.sh --supervise-child env dir prog --flag {\"k\": 1}") ;;
        *) exit 1 ;;
    esac
)
grep -Fq -- '--reference "$chain_reference"' "$SCRIPT_DIR/chain-run.sh"
grep -Fq 'dump_sha256="4bf135762f322fd668631262b554978fc99a983442f457a853c9ab44d71d425a"' \
    "$SCRIPT_DIR/chain-run.sh"
[ "$(grep -c -- "-t 'fact_news-metadata' -t fact_ohlc_10m" "$SCRIPT_DIR/chain-run.sh")" = 1 ]
[ "$(grep -o -- ' -t ' "$SCRIPT_DIR/chain-run.sh" | wc -l | tr -d ' ')" = 4 ]
grep -Fq -- "--override-generation-config '{\"temperature\": 0.7, \"top_p\": 0.8, \"top_k\": 20}'" \
    "$SCRIPT_DIR/chain-run.sh"
grep -Fq -- '--dtype bfloat16 --max-model-len "$max_model_len"' "$SCRIPT_DIR/chain-run.sh"
grep -Fq -- '--max-num-seqs 1 --gpu-memory-utilization 0.85 --enforce-eager --seed 0' \
    "$SCRIPT_DIR/chain-run.sh"
# vLLM's own start pins the CUDA toolkit and records it.
grep -Fq 'vllm_cuda_home="${STACK_CHAIN_CUDA_HOME:-/usr/local/cuda}"' "$SCRIPT_DIR/chain-run.sh"
grep -Fq '"HOME=$HOME" "CUDA_HOME=$vllm_cuda_home"' "$SCRIPT_DIR/chain-run.sh"
grep -Fq '>"$chain_dir/vllm/toolkit.txt"' "$SCRIPT_DIR/chain-run.sh"
# chain3: only the model phase's adapter may send a refused step back (at most
# twice then, four times since chain5), and a planner call with rewrites still
# ends below the planner timeout:
# the last rewrite starts within the limit and one model call has its deadline.
grep -Fq -- '--max-rewrites 4 --rewrite-start-limit "$rewrite_start_limit_seconds" \' \
    "$SCRIPT_DIR/chain-run.sh"
[ "$(grep -c -- '--max-rewrites' "$SCRIPT_DIR/chain-run.sh")" = 1 ]
[ "$(grep -c -- '--rewrite-start-limit' "$SCRIPT_DIR/chain-run.sh")" = 1 ]
# chain4: the same adapter asks every rewrite with seed 67; the flag stands on
# the line after the two above and nowhere else.
grep -Fq -- '        --rewrite-seed "$rewrite_seed"; then' "$SCRIPT_DIR/chain-run.sh"
[ "$(grep -c -- '--rewrite-seed' "$SCRIPT_DIR/chain-run.sh")" = 1 ]
[ "$(sed -n 's/^rewrite_seed=\([0-9][0-9]*\)$/\1/p' "$SCRIPT_DIR/chain-run.sh")" = 67 ]
grep -Fq 'if start_adapter "$chain_dir/plan-scripted.json"; then' "$SCRIPT_DIR/chain-run.sh"
rewrite_start_limit="$(sed -n 's/^rewrite_start_limit_seconds=\([0-9][0-9]*\)$/\1/p' "$SCRIPT_DIR/chain-run.sh")"
model_call_deadline="$(sed -n 's/^call_deadline_seconds=\([0-9][0-9]*\)$/\1/p' "$SCRIPT_DIR/chain-run.sh")"
planner_timeout="$(sed -n 's/^ *timeout_sec: \([0-9][0-9]*\)\.0$/\1/p' "$SCRIPT_DIR/chain-trajectory.yaml")"
[ "$rewrite_start_limit" = 540 ]
[ "$model_call_deadline" = 300 ]
[ "$planner_timeout" = 900 ]
[ $((rewrite_start_limit + model_call_deadline)) -lt "$planner_timeout" ]

# chain8: the text node's job steps sit behind STACK_CHAIN_TEXT_NODE; the new
# functions live in chain-text-lib.sh, which defines functions only and holds
# no deleting command and no stop that could change the exit code.
pin_failed() { echo "pin failed: $*" >&2; exit 1; }
first_line_with() { grep -nF -- "$1" "$2" | head -n 1 | cut -d: -f1; }
sed -n '/^    write_service_env lumilake/,/lumilake_env="\$SERVICE_ENV_FILE"/p' "$SCRIPT_DIR/stack-up.sh" |
    grep -Fq 'LUMILAKE_API_TRUSTED_ORIGINS' || pin_failed "stack-up.sh: trusted origins outside the Lumilake allowlist"
grep -Fq 'STACK_FLOWMESH_SRC="${STACK_FLOWMESH_SRC:-$HOME/src/FlowMesh}"' "$SCRIPT_DIR/stack-up.sh" ||
    pin_failed "stack-up.sh: STACK_FLOWMESH_SRC default"
grep -Fq 'FLOWMESH_TREE_FALLBACK' "$SCRIPT_DIR/stack-up.sh" || pin_failed "stack-up.sh: FLOWMESH_TREE_FALLBACK"
grep -Fq '"$HOME/src/FlowMesh/.venv/bin/python" -m server.main' "$SCRIPT_DIR/stack-up.sh" ||
    pin_failed "stack-up.sh: the second tree's start with the venv interpreter"
[ "$(grep -c 'redis_cli FLUSHALL' "$SCRIPT_DIR/stack-up.sh")" = 1 ] || pin_failed "stack-up.sh: one Redis flush"
[ "$(first_line_with 'redis_cli FLUSHALL' "$SCRIPT_DIR/stack-up.sh")" -gt \
    "$(first_line_with 'FLOWMESH_TREE_FALLBACK' "$SCRIPT_DIR/stack-up.sh")" ] ||
    pin_failed "stack-up.sh: the Redis flush before the fallback"
for chain8_pin in 'STACK_CHAIN_PROXY_PORT="${STACK_CHAIN_PROXY_PORT:-19180}"' 'LUMILAKE_API_TRUSTED_ORIGINS='; do
    [ "$(grep -cF -- "$chain8_pin" "$SCRIPT_DIR/stack-env.sh")" = 1 ] ||
        pin_failed "stack-env.sh: $chain8_pin not exactly once"
    [ "$(first_line_with "$chain8_pin" "$SCRIPT_DIR/stack-env.sh")" -gt \
        "$(first_line_with 'STACK_CHAIN_TEXT_NODE' "$SCRIPT_DIR/stack-env.sh")" ] ||
        pin_failed "stack-env.sh: $chain8_pin not behind STACK_CHAIN_TEXT_NODE"
done
grep -Fq 'source "$SCRIPT_DIR/chain-text-lib.sh"' "$SCRIPT_DIR/chain-run.sh" || pin_failed "chain-run.sh: sources the lib"
grep -Fq '${text_args[@]+"${text_args[@]}"} \' "$SCRIPT_DIR/chain-run.sh" ||
    pin_failed "chain-run.sh: text flags in run_model_pass"
[ "$(grep -c '^[[:space:]]*text_vars[[:space:]]*$' "$SCRIPT_DIR/chain-run.sh")" = 1 ] ||
    pin_failed "chain-run.sh: text_vars not called exactly once"
[ "$(grep -n '^[[:space:]]*text_vars[[:space:]]*$' "$SCRIPT_DIR/chain-run.sh" | cut -d: -f1)" -gt \
    "$(first_line_with 'chmod 700 "$chain_dir"' "$SCRIPT_DIR/chain-run.sh")" ] ||
    pin_failed "chain-run.sh: text_vars before the chain directory exists"
chain8_lib="$SCRIPT_DIR/chain-text-lib.sh"
for chain8_pin in '--text-mode view' '--text-mode engine'; do
    [ "$(grep -cF -- "$chain8_pin" "$chain8_lib")" = 1 ] || pin_failed "chain-text-lib.sh: $chain8_pin not exactly once"
    sed -n '/^set_text_args() {$/,/^}$/p' "$chain8_lib" | grep -Fq -- "$chain8_pin" ||
        pin_failed "chain-text-lib.sh: $chain8_pin outside set_text_args"
done
for chain8_pin in 'start_clean_service chain-text-proxy' '--upstream-timeout 170' 'chain-own-step.py' \
    'CHAIN8_PROXY_STOP_FAILED'; do
    grep -Fq -- "$chain8_pin" "$chain8_lib" || pin_failed "chain-text-lib.sh: $chain8_pin missing"
done
if grep -n 'stop_failed=1' "$chain8_lib"; then pin_failed "chain-text-lib.sh sets stop_failed"; fi
if grep -En -- '--api-key|set -x' "$chain8_lib"; then
    pin_failed "chain-text-lib.sh puts a credential on a command line or traces"
fi
if grep -En '(^|[^A-Za-z_])(rm|rmdir|unlink|mv)[[:space:]]' "$chain8_lib" | grep -v '^[0-9]*:[[:space:]]*#'; then
    pin_failed "chain-text-lib.sh removes or moves a file"
fi
awk '
    depth == 0 && /^[A-Za-z_][A-Za-z0-9_]*\(\) \{$/ { depth = 1; next }
    depth == 1 && /^\}$/ { depth = 0; next }
    depth == 0 && !/^[[:space:]]*(#.*)?$/ { print FILENAME ":" FNR ": " $0; bad = 1 }
    END { exit bad }
' "$chain8_lib" || pin_failed "chain-text-lib.sh has a line outside a function body"
# chain8: the cleanup redacts the service logs, only on the text node, after
# the stores stop and before the logs are copied, and never changes cleanup_rc.
chain8_sbatch="$SCRIPT_DIR/slurm-stack.sbatch"
[ "$(grep -c 'chain-redact-logs.py' "$chain8_sbatch")" = 1 ] ||
    pin_failed "slurm-stack.sbatch: chain-redact-logs.py not called exactly once"
chain8_redact_line="$(first_line_with 'chain-redact-logs.py' "$chain8_sbatch")"
[ "${chain8_redact_line:-0}" -gt "$(first_line_with '--stores-only' "$chain8_sbatch")" ] ||
    pin_failed "slurm-stack.sbatch: the log redaction before the stores stop"
[ "${chain8_redact_line:-0}" -lt "$(first_line_with 'cp -a "$STACK_ROOT/logs/.' "$chain8_sbatch")" ] ||
    pin_failed "slurm-stack.sbatch: the log redaction after the logs are copied"
if awk -v start="${chain8_redact_line:-0}" '
    NR >= start && going != 2 { statement = statement $0; going = /\\$/ ? 1 : 2 }
    END { exit statement ~ /cleanup_rc/ ? 0 : 1 }
' "$chain8_sbatch"; then
    pin_failed "slurm-stack.sbatch: the log redaction can change cleanup_rc"
fi
awk -v start="${chain8_redact_line:-0}" '
    NR < start && !/^[[:space:]]*(#.*)?$/ { previous = $0 }
    NR == start { exit previous ~ /^[[:space:]]*if \[ "\$\{STACK_CHAIN_TEXT_NODE:-0\}" = 1 \]; then$/ ? 0 : 1 }
' "$chain8_sbatch" || pin_failed "slurm-stack.sbatch: the log redaction not behind a STACK_CHAIN_TEXT_NODE test"

# chain9: the memory steps sit behind STACK_CHAIN_MEMORY=1 in five edits of
# chain-run.sh; chain-memory-lib.sh defines exactly its three functions, each
# returns at once without the switch, and none deletes, moves, exits, stops a
# service or touches the exit code; every chain-memory.py call runs under
# timeout 120.
chain9_run="$SCRIPT_DIR/chain-run.sh"
chain9_lib="$SCRIPT_DIR/chain-memory-lib.sh"
chain9_code() { grep -vE '^[[:space:]]*#' "$1"; }
[ "$(grep -cxF 'source "$SCRIPT_DIR/chain-memory-lib.sh"' "$chain9_run")" = 1 ] ||
    pin_failed "chain-run.sh: does not source chain-memory-lib.sh exactly once"
[ "$(first_line_with 'source "$SCRIPT_DIR/chain-memory-lib.sh"' "$chain9_run")" = \
    "$(( $(first_line_with 'source "$SCRIPT_DIR/chain-text-lib.sh"' "$chain9_run") + 2 ))" ] ||
    pin_failed "chain-run.sh: chain-memory-lib.sh not sourced right after chain-text-lib.sh"
[ "$(grep -c 'memory_args' "$chain9_run")" = 1 ] || pin_failed "chain-run.sh: memory_args not used exactly once"
[ "$(grep -cxF '        $(memory_args) \' "$chain9_run")" = 1 ] || pin_failed "chain-run.sh: the memory_args line"
[ "$(first_line_with '$(memory_args)' "$chain9_run")" = \
    "$(( $(first_line_with '${text_args[@]+"${text_args[@]}"} \' "$chain9_run") + 1 ))" ] ||
    pin_failed "chain-run.sh: memory_args not on the line after text_args"
sed -n '/^run_model_pass() {$/,/^}$/p' "$chain9_run" | grep -Fq '$(memory_args)' ||
    pin_failed "chain-run.sh: memory_args outside run_model_pass"
[ "$(grep -c 'STACK_CHAIN_MEMORY' "$chain9_run")" = 3 ] || pin_failed "chain-run.sh: STACK_CHAIN_MEMORY not named three times"
[ "$(grep -c '^[[:space:]]*\[ "\${STACK_CHAIN_MEMORY:-}" != 1 \] || ' "$chain9_run")" = 3 ] ||
    pin_failed "chain-run.sh: a memory step not behind the switch test"
[ "$(grep -c 'memory_setup' "$chain9_run")" = 1 ] && grep -qxF '[ "${STACK_CHAIN_MEMORY:-}" != 1 ] || memory_setup' "$chain9_run" ||
    pin_failed "chain-run.sh: memory_setup not called once behind the switch"
chain9_setup_line="$(first_line_with '|| memory_setup' "$chain9_run")"
[ "$chain9_setup_line" = "$(( $(first_line_with '[ "$model_deadline" -le "$hard_stop" ] || model_deadline="$hard_stop"' "$chain9_run") + 1 ))" ] ||
    pin_failed "chain-run.sh: memory_setup not right after the model deadline"
[ "$chain9_setup_line" -gt "$(first_line_with '[ "$scripted_rc" -eq 0 ] || pipeline_rc=1' "$chain9_run")" ] &&
    [ "$chain9_setup_line" -lt "$(first_line_with 'if start_vllm; then' "$chain9_run")" ] ||
    pin_failed "chain-run.sh: memory_setup not between the scripted verdict and start_vllm"
[ "$(grep -c 'memory_archive' "$chain9_run")" = 1 ] && grep -qxF '    [ "${STACK_CHAIN_MEMORY:-}" != 1 ] || memory_archive' "$chain9_run" ||
    pin_failed "chain-run.sh: memory_archive not called once behind the switch"
[ "$(first_line_with '|| memory_archive' "$chain9_run")" = \
    "$(( $(first_line_with '[ "$text_pass_a" != 1 ] || mark_offset pass-a-end' "$chain9_run") + 1 ))" ] ||
    pin_failed "chain-run.sh: memory_archive not after the model phase's adapter stop"
[ "$(grep -c 'CHAIN9_' "$chain9_run")" = 1 ] || pin_failed "chain-run.sh: CHAIN9_ named other than once"
sed -n '/^run_model_pass() {$/,/^}$/p' "$chain9_run" |
    grep -Fq '[ "${STACK_CHAIN_MEMORY:-}" != 1 ] || [ "${memory_ready:-0}" != 1 ] || log "CHAIN9_MEMORY_ADAPTER ' ||
    pin_failed "chain-run.sh: the CHAIN9_MEMORY_ADAPTER line not in run_model_pass behind both tests"
awk '
    depth == 0 && /^[A-Za-z_][A-Za-z0-9_]*\(\) \{$/ { depth = 1; next }
    depth == 1 && /^\}$/ { depth = 0; next }
    depth == 0 && !/^[[:space:]]*(#.*)?$/ { print FILENAME ":" FNR ": " $0; bad = 1 }
    END { exit bad }
' "$chain9_lib" || pin_failed "chain-memory-lib.sh has a line outside a function body"
[ "$(grep -E '^[A-Za-z_][A-Za-z0-9_]*\(\) \{$' "$chain9_lib" | tr '\n' ' ')" = 'memory_setup() { memory_args() { memory_archive() { ' ] ||
    pin_failed "chain-memory-lib.sh: not exactly memory_setup, memory_args and memory_archive"
[ "$(grep -cxF '    [ "${STACK_CHAIN_MEMORY:-}" = 1 ] || return 0' "$chain9_lib")" = 3 ] ||
    pin_failed "chain-memory-lib.sh: a function without the switch test"
[ "$(grep -cF -- '--memory on --memory-store' "$chain9_lib")" = 1 ] &&
    sed -n '/^memory_args() {$/,/^}$/p' "$chain9_lib" | grep -Fq -- '--memory on --memory-store' ||
    pin_failed "chain-memory-lib.sh: the adapter options outside memory_args"
[ "$(chain9_code "$chain9_lib" | grep -c 'chain-memory\.py')" = 2 ] &&
    [ "$(grep -c 'timeout 120 "\$chain_python" "\$SCRIPT_DIR/chain-memory\.py" ' "$chain9_lib")" = 2 ] ||
    pin_failed "chain-memory-lib.sh: a chain-memory.py call not under timeout 120"
if chain9_code "$chain9_lib" | grep -En '(stop_failed|pipeline_rc)='; then pin_failed "chain-memory-lib.sh sets stop_failed or pipeline_rc"; fi
if chain9_code "$chain9_lib" | grep -En '(^|[^.A-Za-z_])exit([^A-Za-z_]|$)'; then pin_failed "chain-memory-lib.sh exits"; fi
if chain9_code "$chain9_lib" | grep -En 'start_clean_service|start_tracked_service|stop_tracked_service|kill'; then
    pin_failed "chain-memory-lib.sh starts or stops a process"
fi
if grep -En -- '--api-key|set -x' "$chain9_lib"; then
    pin_failed "chain-memory-lib.sh puts a credential on a command line or traces"
fi
if grep -En '(^|[^A-Za-z_])(rm|rmdir|unlink|mv)[[:space:]]' "$chain9_lib" | grep -v '^[0-9]*:[[:space:]]*#'; then
    pin_failed "chain-memory-lib.sh removes or moves a file"
fi
# chain9 line L: the ranking process's variables are only read from the
# environment, its build arguments are assembled in memory_setup and handed to
# build-pool there, and its adapter arguments are printed in memory_args only.
if chain9_code "$chain9_lib" | grep -En 'STACK_CHAIN_MEMORY_RANKER[A-Z_]*='; then
    pin_failed "chain-memory-lib.sh sets a STACK_CHAIN_MEMORY_RANKER variable"
fi
[ "$(chain9_code "$chain9_lib" | grep -c 'STACK_CHAIN_MEMORY_RANKER')" = 8 ] ||
    pin_failed "chain-memory-lib.sh: the ranker variables not read eight times"
[ "$(chain9_code "$chain9_lib" | grep -c -- '--memory-ranker ')" = 1 ] ||
    pin_failed "chain-memory-lib.sh: the adapter's ranker options not printed once"
sed -n '/^memory_setup() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq 'ranker_args=(--ranker "$ranker" --ranker-python "$ranker_python"' ||
    pin_failed "chain-memory-lib.sh: the build's ranker options not assembled"
sed -n '/^memory_setup() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq -- '--ranker-workdir "$dir/ranker-build"' ||
    pin_failed "chain-memory-lib.sh: the build's ranker workdir not ranker-build"
sed -n '/^memory_setup() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq -- '--ranker-option "$option"' ||
    pin_failed "chain-memory-lib.sh: the build's ranker options not passed"
sed -n '/^memory_setup() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq '"${ranker_args[@]+"${ranker_args[@]}"}"' ||
    pin_failed "chain-memory-lib.sh: build-pool does not get the ranker arguments"
sed -n '/^memory_args() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq -- '--memory-ranker $ranker --memory-ranker-python $ranker_python' ||
    pin_failed "chain-memory-lib.sh: the adapter's ranker options outside memory_args"
sed -n '/^memory_args() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq -- '--memory-ranker-workdir $chain_dir/memory/ranker"' ||
    pin_failed "chain-memory-lib.sh: the adapter's ranker workdir not chain_dir/memory/ranker"
[ "$(chain9_code "$chain9_lib" | grep -c 'for option in \$ranker_options; do')" = 3 ] ||
    pin_failed "chain-memory-lib.sh: the ranker options not split into words three times"
grep -Fq 'mkdir -p "$dir/ranker-build" "$dir/ranker"' "$chain9_lib" ||
    pin_failed "chain-memory-lib.sh: the ranker workdirs not created in memory_setup"

# chain10 Part A and B: the same-structure switch's adapter flag, the explicit
# pool's six variables, the expected choices and the strict stop. The pins of
# the chain9 block above stay as they are; this block adds the new lines and
# runs chain-memory-lib.sh for real against a stub chain-memory.py, so the same
# cases run under bash 5 and bash 3.2.
[ "$(grep -c 'memory_strict' "$chain9_run")" -ge 4 ] ||
    pin_failed "chain-run.sh: the strict state variables are not read"
[ "$(grep -cxF 'memory_strict_stop=0' "$chain9_run")" = 1 ] &&
    [ "$(grep -cxF 'memory_strict_setup=0' "$chain9_run")" = 1 ] &&
    [ "$(grep -cxF 'memory_strict_choices=0' "$chain9_run")" = 1 ] &&
    [ "$(grep -cxF 'memory_expected=""' "$chain9_run")" = 1 ] ||
    pin_failed "chain-run.sh: the strict state is not set by the run itself"
[ "$(first_line_with 'memory_strict_stop=0' "$chain9_run")" -lt \
    "$(first_line_with 'if start_vllm; then' "$chain9_run")" ] ||
    pin_failed "chain-run.sh: the strict state set after phase 3"
[ "$(grep -c 'timeout 120 "\$chain_python" "\$SCRIPT_DIR/chain-memory\.py" ' "$chain9_run")" = 2 ] ||
    pin_failed "chain-run.sh: a check-expected call not under timeout 120"
[ "$(grep -c 'check-expected' "$chain9_run")" = 2 ] ||
    pin_failed "chain-run.sh: check-expected not called exactly twice"
[ "$(grep -c 'CHAIN10_MEMORY_STOP' "$chain9_run")" = 4 ] ||
    pin_failed "chain-run.sh: the four strict stops not named"
[ "$(grep -c 'CHAIN10_MEMORY_EXPECTED' "$chain9_run")" = 2 ] ||
    pin_failed "chain-run.sh: the two expected lines not named"
grep -qxF '[ "${memory_strict_stop:-0}" != 1 ] || pipeline_rc=1' "$chain9_run" ||
    pin_failed "chain-run.sh: a strict stop does not set pipeline_rc"
sed -n '/^start_vllm() {$/,/^}$/p' "$chain9_run" |
    grep -Fq '[ "${memory_strict_stop:-0}" != 1 ] || return 1' ||
    pin_failed "chain-run.sh: start_vllm does not stop on a strict setup stop"
sed -n '/^run_model_pass() {$/,/^}$/p' "$chain9_run" |
    grep -Fq 'local choices_line="" choices_rc=0' ||
    pin_failed "chain-run.sh: the choices check names are not local"
[ "$(sed -n '/^run_model_pass() {$/,/^}$/p' "$chain9_run" | grep -c 'stop_adapter')" = 0 ] ||
    pin_failed "chain-run.sh: run_model_pass stops the adapter twice"
for pattern in \
    'local pack="${STACK_CHAIN_MEMORY_PACK:-$SCRIPT_DIR/chain-memory-pack}"' \
    'local count="${STACK_CHAIN_MEMORY_COUNT:-}" sha="${STACK_CHAIN_MEMORY_SHA256:-}"' \
    'local same_structure="${STACK_CHAIN_MEMORY_SAME_STRUCTURE:-}"' \
    'local expected="${STACK_CHAIN_MEMORY_EXPECTED:-}"' \
    'local strict="${STACK_CHAIN_MEMORY_STRICT:-}"' \
    'memory_strict_setup=1' \
    'log "CHAIN10_MEMORY_STOP setup $reason"' \
    'build_args+=(--same-structure)' \
    'build_args+=(--demonstrations-sha256 "$sha")' \
    'build_args+=(--expect "$count")'; do
    grep -Fq -- "$pattern" "$chain9_lib" ||
        pin_failed "chain-memory-lib.sh: missing $pattern"
done
sed -n '/^memory_args() {$/,/^}$/p' "$chain9_lib" |
    grep -Fq 'printf '"'"'%s\n'"'"' "--memory-same-structure"' ||
    pin_failed "chain-memory-lib.sh: the same-structure adapter flag outside memory_args"
[ "$(chain9_code "$chain9_lib" | grep -c 'memory_strict_stop=1')" = 1 ] ||
    pin_failed "chain-memory-lib.sh: the strict stop not told to chain-run.sh once"
if chain9_code "$chain9_lib" | grep -En '(stop_failed|pipeline_rc)='; then
    pin_failed "chain-memory-lib.sh sets stop_failed or pipeline_rc"
fi

# The behaviour of chain-memory-lib.sh, with a stub chain-memory.py and a stub
# timeout so that no real store is needed. The stub writes what the lib reads:
# a store file and the pool record's demos and content_sha256.
chain10_root="$test_root/chain10"
mkdir -p "$chain10_root/bin" "$chain10_root/script" "$chain10_root/pack" "$chain10_root/other-pack"
cp "$chain9_lib" "$chain10_root/script/chain-memory-lib.sh"
printf '%s\n' '{"demonstrations": []}' >"$chain10_root/pack/demonstrations.json"
printf '%s\n' 'fp  demonstrations.json' >"$chain10_root/pack/FREEZE.txt"
printf '%s\n' '{"demonstrations": []}' >"$chain10_root/other-pack/demonstrations.json"
printf '%s\n' 'fp  demonstrations.json' >"$chain10_root/other-pack/FREEZE.txt"
mkdir -p "$chain10_root/script/chain-memory-pack"
cp "$chain10_root/pack/demonstrations.json" "$chain10_root/script/chain-memory-pack/"
cp "$chain10_root/pack/FREEZE.txt" "$chain10_root/script/chain-memory-pack/"
cat >"$chain10_root/script/chain-memory.py" <<'PY'
#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if os.environ.get("CP5105_STUB_RC"):
    sys.exit(int(os.environ["CP5105_STUB_RC"]))
record = args[args.index("--record") + 1]
store = args[args.index("--store") + 1]
expect = int(args[args.index("--expect") + 1]) if "--expect" in args else 4
with open(store, "w", encoding="utf-8") as handle:
    handle.write("stub\n")
with open(record, "w", encoding="utf-8") as handle:
    json.dump({"ok": True, "demos": expect, "content_sha256": "a" * 64}, handle)
with open(os.environ["CP5105_STUB_ARGS"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\n")
PY
chmod +x "$chain10_root/script/chain-memory.py"
cat >"$chain10_root/bin/timeout" <<'SH'
#!/bin/bash
if [ "${CP5105_STUB_TIMEOUT:-}" = 1 ]; then
    exit 124
fi
shift
exec "$@"
SH
chmod +x "$chain10_root/bin/timeout"
chain10_sha="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$chain10_root/pack/demonstrations.json")"
printf '{"version": "chain10-expected/v1", "choices": {}}\n' >"$chain10_root/expected.json"

chain10_run() {
    # Usage: chain10_run NAME [VAR=VALUE ...]; the lib runs in a subshell.
    local name="$1" dir pair
    shift
    dir="$chain10_root/cases/$name"
    mkdir -p "$dir"
    (
        # chain-run.sh runs without -e; the lib's fail-soft paths are tested as they run.
        set +e
        SCRIPT_DIR="$chain10_root/script"
        chain_dir="$dir/chain"
        chain_python="$(command -v python3)"
        chain_src="$chain10_root"
        chain_pack="$chain10_root/pack"
        text_node=0
        PATH="$chain10_root/bin:$PATH"
        CP5105_STUB_ARGS="$dir/args.txt"
        export SCRIPT_DIR chain_dir chain_python chain_src chain_pack text_node PATH CP5105_STUB_ARGS
        for pair in "$@"; do
            export "$pair"
        done
        log() { printf 'LOG %s\n' "$*"; }
        source "$SCRIPT_DIR/chain-memory-lib.sh"
        memory_setup
        if [ "${STACK_CHAIN_MEMORY:-}" = 1 ]; then
            printf 'STATE ready=%s stop=%s setup=%s choices=%s expected=%s\n' \
                "${memory_ready:-0}" "${memory_strict_stop:-0}" "${memory_strict_setup:-0}" \
                "${memory_strict_choices:-0}" "${memory_expected:-}"
            if [ "${memory_ready:-0}" = 1 ]; then
                memory_args
            fi
        fi
    ) >"$dir/out.txt" 2>&1
}

chain10_run no_switch
[ ! -s "$chain10_root/cases/no_switch/out.txt" ] ||
    pin_failed "chain-memory-lib.sh: prints without the switch"
[ ! -e "$chain10_root/cases/no_switch/args.txt" ] ||
    pin_failed "chain-memory-lib.sh: builds without the switch"

chain10_run baseline STACK_CHAIN_MEMORY=1
grep -Fq 'CHAIN9_MEMORY_SETUP_OK' "$chain10_root/cases/baseline/out.txt" ||
    pin_failed "chain-memory-lib.sh: the baseline build does not pass"
grep -Fq -- '--store ' "$chain10_root/cases/baseline/args.txt" &&
    ! grep -q -- '--expect ' "$chain10_root/cases/baseline/args.txt" &&
    ! grep -q -- '--same-structure' "$chain10_root/cases/baseline/args.txt" &&
    ! grep -q -- '--demonstrations-sha256' "$chain10_root/cases/baseline/args.txt" ||
    pin_failed "chain-memory-lib.sh: the unset variables change the build"
grep -qxF -- "--memory on --memory-store $chain10_root/cases/baseline/chain/memory/pool.sqlite" \
    "$chain10_root/cases/baseline/out.txt" ||
    pin_failed "chain-memory-lib.sh: the baseline adapter options"

chain10_run custom_pack STACK_CHAIN_MEMORY=1 "STACK_CHAIN_MEMORY_PACK=$chain10_root/other-pack"
grep -Fq 'CHAIN9_MEMORY_SETUP_OK' "$chain10_root/cases/custom_pack/out.txt" &&
    grep -Fq -- "--demonstrations $chain10_root/other-pack/demonstrations.json" \
        "$chain10_root/cases/custom_pack/args.txt" ||
    pin_failed "chain-memory-lib.sh: STACK_CHAIN_MEMORY_PACK not handed to the build"

chain10_run count STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_COUNT=3
grep -Fq -- '--expect 3' "$chain10_root/cases/count/args.txt" &&
    grep -Fq 'demos=3' "$chain10_root/cases/count/out.txt" ||
    pin_failed "chain-memory-lib.sh: STACK_CHAIN_MEMORY_COUNT not handed to the build"

chain10_run sha STACK_CHAIN_MEMORY=1 "STACK_CHAIN_MEMORY_SHA256=$chain10_sha"
grep -Fq -- "--demonstrations-sha256 $chain10_sha" "$chain10_root/cases/sha/args.txt" ||
    pin_failed "chain-memory-lib.sh: STACK_CHAIN_MEMORY_SHA256 not handed to the build"

chain10_run same_structure STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_SAME_STRUCTURE=1
grep -Fq -- '--same-structure' "$chain10_root/cases/same_structure/args.txt" &&
    grep -qxF -- '--memory-same-structure' "$chain10_root/cases/same_structure/out.txt" ||
    pin_failed "chain-memory-lib.sh: STACK_CHAIN_MEMORY_SAME_STRUCTURE not used"

chain10_run expected_alone STACK_CHAIN_MEMORY=1 "STACK_CHAIN_MEMORY_EXPECTED=$chain10_root/expected.json"
grep -Fq 'CHAIN9_MEMORY_SETUP_OK' "$chain10_root/cases/expected_alone/out.txt" &&
    grep -Fq 'STATE ready=1 stop=0 setup=0 choices=0' \
        "$chain10_root/cases/expected_alone/out.txt" ||
    pin_failed "chain-memory-lib.sh: the expected file alone does something"

chain10_run bad_count STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_COUNT=0
grep -Fq 'CHAIN9_MEMORY_SKIPPED count' "$chain10_root/cases/bad_count/out.txt" ||
    pin_failed "chain-memory-lib.sh: STACK_CHAIN_MEMORY_COUNT=0 not refused"

chain10_run bad_sha STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_SHA256=xyz
grep -Fq 'CHAIN9_MEMORY_SKIPPED sha256' "$chain10_root/cases/bad_sha/out.txt" ||
    pin_failed "chain-memory-lib.sh: a malformed sha256 not refused"

chain10_run bad_pack STACK_CHAIN_MEMORY=1 "STACK_CHAIN_MEMORY_PACK=$test_root/not-there"
grep -Fq 'CHAIN9_MEMORY_SKIPPED pack_path' "$chain10_root/cases/bad_pack/out.txt" ||
    pin_failed "chain-memory-lib.sh: a missing pack not refused"

chain10_run expected_ignored STACK_CHAIN_MEMORY=1 \
    "STACK_CHAIN_MEMORY_EXPECTED=$test_root/not-there.json"
grep -Fq 'CHAIN9_MEMORY_SETUP_OK' "$chain10_root/cases/expected_ignored/out.txt" &&
    grep -Fq 'STATE ready=1 stop=0 setup=0 choices=0' \
        "$chain10_root/cases/expected_ignored/out.txt" ||
    pin_failed "chain-memory-lib.sh: the expected file alone changes the setup"

chain10_run strict_missing STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1
grep -Fq 'CHAIN10_MEMORY_STOP setup strict_needs_count' \
    "$chain10_root/cases/strict_missing/out.txt" &&
    grep -Fq 'STATE ready=0 stop=1' "$chain10_root/cases/strict_missing/out.txt" ||
    pin_failed "chain-memory-lib.sh: strict without the count"

chain10_run strict_needs_sha STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1 \
    STACK_CHAIN_MEMORY_COUNT=2
grep -Fq 'CHAIN10_MEMORY_STOP setup strict_needs_sha256' \
    "$chain10_root/cases/strict_needs_sha/out.txt" ||
    pin_failed "chain-memory-lib.sh: strict without the sha256"

chain10_run strict_needs_expected STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1 \
    STACK_CHAIN_MEMORY_COUNT=2 "STACK_CHAIN_MEMORY_SHA256=$chain10_sha"
grep -Fq 'CHAIN10_MEMORY_STOP setup strict_needs_expected' \
    "$chain10_root/cases/strict_needs_expected/out.txt" ||
    pin_failed "chain-memory-lib.sh: strict without the expected file"

chain10_run strict_needs_same STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1 \
    STACK_CHAIN_MEMORY_COUNT=2 "STACK_CHAIN_MEMORY_SHA256=$chain10_sha" \
    "STACK_CHAIN_MEMORY_EXPECTED=$chain10_root/expected.json"
grep -Fq 'CHAIN10_MEMORY_STOP setup strict_needs_same_structure' \
    "$chain10_root/cases/strict_needs_same/out.txt" ||
    pin_failed "chain-memory-lib.sh: strict without the same-structure switch"

chain10_run strict_ok STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1 \
    STACK_CHAIN_MEMORY_COUNT=2 STACK_CHAIN_MEMORY_SAME_STRUCTURE=1 \
    "STACK_CHAIN_MEMORY_SHA256=$chain10_sha" \
    "STACK_CHAIN_MEMORY_EXPECTED=$chain10_root/expected.json"
grep -Fq 'CHAIN9_MEMORY_SETUP_OK' "$chain10_root/cases/strict_ok/out.txt" &&
    grep -Fq 'STATE ready=1 stop=0 setup=1 choices=1' \
        "$chain10_root/cases/strict_ok/out.txt" ||
    pin_failed "chain-memory-lib.sh: the complete strict setup does not pass"
grep -Fq -- '--same-structure' "$chain10_root/cases/strict_ok/args.txt" &&
    grep -Fq -- "--demonstrations-sha256 $chain10_sha" \
        "$chain10_root/cases/strict_ok/args.txt" ||
    pin_failed "chain-memory-lib.sh: the strict build arguments"

chain10_run strict_build_failed STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1 \
    STACK_CHAIN_MEMORY_COUNT=2 STACK_CHAIN_MEMORY_SAME_STRUCTURE=1 \
    "STACK_CHAIN_MEMORY_SHA256=$chain10_sha" \
    "STACK_CHAIN_MEMORY_EXPECTED=$chain10_root/expected.json" CP5105_STUB_RC=1
grep -Fq 'CHAIN10_MEMORY_STOP setup build_failed rc=1' \
    "$chain10_root/cases/strict_build_failed/out.txt" ||
    pin_failed "chain-memory-lib.sh: a strict build failure is not a stop"

chain10_run strict_build_timeout STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_STRICT=1 \
    STACK_CHAIN_MEMORY_COUNT=2 STACK_CHAIN_MEMORY_SAME_STRUCTURE=1 \
    "STACK_CHAIN_MEMORY_SHA256=$chain10_sha" \
    "STACK_CHAIN_MEMORY_EXPECTED=$chain10_root/expected.json" CP5105_STUB_TIMEOUT=1
grep -Fq 'CHAIN10_MEMORY_STOP setup build_timeout' \
    "$chain10_root/cases/strict_build_timeout/out.txt" ||
    pin_failed "chain-memory-lib.sh: a strict build timeout is not a stop"

# chain11: the model override and the hard stop. The three model values are all
# or none; with none set the function gives the present values and writes
# nothing to standard output. The function runs before chain-run.sh sources
# stack-env.sh, starts the model server or the adapter, or writes a file of its
# own; in a job the wrapper has already started the stack, which is outside this
# script. The function is evaluated by this file under bash 5 and under
# /bin/bash 3.2.
chain11_run="$SCRIPT_DIR/chain-run.sh"
chain11_root="$test_root/chain11"
chain11_rev="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
chain11_default_revision="b968826d9c46dd6066d109eabc6255188de91218"
chain11_root_snapshot="$chain11_root/home/.cache/huggingface/hub/models--Qwen--Qwen3-8B/snapshots/$chain11_default_revision"
mkdir -p "$chain11_root/cases" "$chain11_root/home"
chain11_snapshot="$chain11_root/snapshot/snapshots/$chain11_rev"
mkdir -p "$chain11_snapshot"
: >"$chain11_snapshot/config.json"
sed -n '/^chain_model_variables() {$/,/^}$/p' "$chain11_run" >"$chain11_root/chain_model_variables.sh"
[ "$(wc -l <"$chain11_root/chain_model_variables.sh" | tr -d ' ')" -ge 90 ] ||
    pin_failed "chain-run.sh: chain_model_variables not found"
cat >"$chain11_root/run.sh" <<'SH'
#!/bin/bash
set -u
set +e
. "$1"
job_started_at="${CHAIN11_JOB_STARTED_AT:-1000000}"
[ "${CHAIN11_NOCASEMATCH:-0}" = 1 ] && shopt -s nocasematch
if [ "${CHAIN12_NOCASEMATCH:-}" = 1 ]; then shopt -s nocasematch; fi
chain_model_variables >"$3" 2>"$2"
rc=$?
printf '%s %s %s %s %s %s %s\n' "$rc" "${model_override:-}" "${hard_stop_override:-}" \
    "${model_alias:-}" "${model_revision:-}" "${model_snapshot:-}" "${hard_stop_seconds:-}"
SH
chain11_case() {
    local name="$1" dir
    shift
    dir="$chain11_root/cases/$name"
    mkdir -p "$dir"
    env -i "HOME=$chain11_root/home" "PATH=$PATH" "CHAIN11_JOB_STARTED_AT=1000000" "$@" \
        "$BASH" "$chain11_root/run.sh" "$chain11_root/chain_model_variables.sh" \
        "$dir/err.txt" "$dir/stdout.txt" >"$dir/out.txt" 2>&1
}
chain11_expect() {
    local name="$1" want="$2" dir
    dir="$chain11_root/cases/$name"
    [ "$(cat "$dir/out.txt")" = "$want" ] ||
        pin_failed "chain-run.sh: $name gives '$(cat "$dir/out.txt")' not '$want'"
    [ ! -s "$dir/err.txt" ] || pin_failed "chain-run.sh: $name prints on standard error"
    [ ! -s "$dir/stdout.txt" ] || pin_failed "chain-run.sh: $name prints on standard output"
}
chain11_refused() {
    local name="$1" pattern="$2" dir
    shift 2
    chain11_case "$name" "$@"
    dir="$chain11_root/cases/$name"
    [ "$(cut -d' ' -f1 "$dir/out.txt")" = 2 ] ||
        pin_failed "chain-run.sh: $name accepted: $(cat "$dir/out.txt")"
    [ "$(wc -l <"$dir/err.txt" | tr -d ' ')" = 1 ] ||
        pin_failed "chain-run.sh: $name does not print exactly one line: $(cat "$dir/err.txt")"
    [ ! -s "$dir/stdout.txt" ] ||
        pin_failed "chain-run.sh: $name prints on standard output when refused"
    grep -Fq -- "$pattern" "$dir/err.txt" ||
        pin_failed "chain-run.sh: $name refused for another reason: $(cat "$dir/err.txt")"
}

# Unset: the values and the hard stop of commit 80d9470, nothing printed.
chain11_case unset
chain11_expect unset "0 0 0 cp5105-qwen3-8b $chain11_default_revision $chain11_root_snapshot 2580"
# All three set: the new values, the model override recorded.
chain11_case all_set "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
chain11_expect all_set "0 1 0 cp5105-test-model $chain11_rev $chain11_snapshot 2580"
# Only the hard stop set, then both overrides.
chain11_case hard_stop_only STACK_CHAIN_HARD_STOP_SECONDS=3000
chain11_expect hard_stop_only "0 0 1 cp5105-qwen3-8b $chain11_default_revision $chain11_root_snapshot 3000"
chain11_case both_overrides "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot" \
    STACK_CHAIN_HARD_STOP_SECONDS=9000
chain11_expect both_overrides "0 1 1 cp5105-test-model $chain11_rev $chain11_snapshot 9000"
# A repeated separator before the revision names the same directory and is accepted.
chain11_separator="$chain11_root/separator/snapshots//$chain11_rev"
mkdir -p "$chain11_root/separator/snapshots/$chain11_rev"
: >"$chain11_root/separator/snapshots/$chain11_rev/config.json"
chain11_case repeated_separator "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_separator"
chain11_expect repeated_separator "0 1 0 cp5105-test-model $chain11_rev $chain11_separator 2580"
# One or two of the three model values: refused.
chain11_refused alias_only "are all or none" "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model"
chain11_refused alias_revision "are all or none" "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev"
chain11_refused snapshot_only "are all or none" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
# Bad values: refused with one line before anything is created.
chain11_refused bad_alias "STACK_CHAIN_MODEL_ALIAS must match" "STACK_CHAIN_MODEL_ALIAS=Bad_Alias" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
# nocasematch would make [[ =~ ]] case-insensitive; the check must not follow it.
chain11_refused bad_alias_nocasematch "STACK_CHAIN_MODEL_ALIAS must match" \
    "CHAIN11_NOCASEMATCH=1" "STACK_CHAIN_MODEL_ALIAS=Bad_Alias" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
chain11_refused bad_revision "STACK_CHAIN_MODEL_REVISION must be 40" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" STACK_CHAIN_MODEL_REVISION=xyz \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
chain11_refused relative_snapshot "must be an absolute path" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=snapshots/$chain11_rev"
chain11_refused missing_snapshot "must be an absolute path" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_root/absent/snapshots/$chain11_rev"
chain11_wrong_end="$chain11_root/wrong-end/$chain11_rev"
mkdir -p "$chain11_wrong_end"
: >"$chain11_wrong_end/config.json"
chain11_refused wrong_snapshot_end "must be an absolute path" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_wrong_end"
chain11_no_config="$chain11_root/no-config/snapshots/$chain11_rev"
mkdir -p "$chain11_no_config"
chain11_refused snapshot_without_config "must be an absolute path" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_no_config"
# The hard stop's own checks, including the explicit-empty and huge forms.
chain11_refused hard_stop_low "600 to 9000" STACK_CHAIN_HARD_STOP_SECONDS=599
chain11_refused hard_stop_high "600 to 9000" STACK_CHAIN_HARD_STOP_SECONDS=9001
chain11_refused hard_stop_not_integer "600 to 9000" STACK_CHAIN_HARD_STOP_SECONDS=12x
chain11_refused hard_stop_empty "600 to 9000" "STACK_CHAIN_HARD_STOP_SECONDS="
chain11_refused hard_stop_wrapped "600 to 9000" \
    STACK_CHAIN_HARD_STOP_SECONDS=18446744073709552216
chain11_case hard_stop_fits STACK_CHAIN_HARD_STOP_SECONDS=2580 SLURM_JOB_END_TIME=1003600
chain11_expect hard_stop_fits "0 0 1 cp5105-qwen3-8b $chain11_default_revision $chain11_root_snapshot 2580"
chain11_refused hard_stop_does_not_fit "does not fit before SLURM_JOB_END_TIME" \
    STACK_CHAIN_HARD_STOP_SECONDS=2580 SLURM_JOB_END_TIME=1003599
chain11_case hard_stop_fits_3000 STACK_CHAIN_HARD_STOP_SECONDS=3000 SLURM_JOB_END_TIME=1004020
chain11_expect hard_stop_fits_3000 "0 0 1 cp5105-qwen3-8b $chain11_default_revision $chain11_root_snapshot 3000"
chain11_refused hard_stop_3000_does_not_fit "does not fit before SLURM_JOB_END_TIME" \
    STACK_CHAIN_HARD_STOP_SECONDS=3000 SLURM_JOB_END_TIME=1004019
chain11_refused end_time_empty "SLURM_JOB_END_TIME must be an integer" \
    STACK_CHAIN_HARD_STOP_SECONDS=600 "SLURM_JOB_END_TIME="
chain11_refused end_time_huge "SLURM_JOB_END_TIME must be an integer" \
    STACK_CHAIN_HARD_STOP_SECONDS=600 SLURM_JOB_END_TIME=123456789012345678901234567890
# A value must be one line; a value with a line feed or a carriage return is
# refused with the variable's message and nothing of the value is printed.
chain11_no_leak() {
    local name="$1" marker="$2" dir
    dir="$chain11_root/cases/$name"
    if grep -Fq -- "$marker" "$dir/out.txt" "$dir/err.txt" "$dir/stdout.txt" 2>/dev/null; then
        pin_failed "chain-run.sh: $name prints part of the rejected value"
    fi
}
chain11_refused alias_line_break "STACK_CHAIN_MODEL_ALIAS must match" \
    "STACK_CHAIN_MODEL_ALIAS=valid-alias"$'\n'"INVALID!" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
chain11_no_leak alias_line_break INVALID!
chain11_refused revision_line_break "STACK_CHAIN_MODEL_REVISION must be 40" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev"$'\n'"secondline" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
chain11_no_leak revision_line_break secondline
chain11_refused snapshot_line_break "must be an absolute path" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"$'\n'"trailingline"
chain11_no_leak snapshot_line_break trailingline
chain11_refused hard_stop_line_break "600 to 9000" \
    "STACK_CHAIN_HARD_STOP_SECONDS=600"$'\n'"1"
[ "$(cat "$chain11_root/cases/hard_stop_line_break/err.txt")" = \
    "chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to 9000" ] ||
    pin_failed "chain-run.sh: hard_stop_line_break prints something besides the rule"
chain11_refused end_time_line_break "SLURM_JOB_END_TIME must be an integer" \
    STACK_CHAIN_HARD_STOP_SECONDS=600 "SLURM_JOB_END_TIME=1003600"$'\n'"1"
chain11_no_leak end_time_line_break 1003600

# The function runs before stack-env.sh is sourced, before the chain directory is
# made and before any service starts; the override is logged once and only when
# one is in force; the vLLM start line, the readiness check and both transport
# files take the values; the model server is not started after an overridden
# hard stop has passed.
chain11_call_line="$(first_line_with 'chain_model_variables || exit 2' "$chain11_run")"
[ -n "$chain11_call_line" ] || pin_failed "chain-run.sh: chain_model_variables not called"
[ "$chain11_call_line" -lt \
    "$(first_line_with 'source "$SCRIPT_DIR/stack-env.sh"' "$chain11_run")" ] ||
    pin_failed "chain-run.sh: the model checks after stack-env.sh"
[ "$chain11_call_line" -lt \
    "$(first_line_with 'mkdir -p "$chain_dir/trajectories"' "$chain11_run")" ] ||
    pin_failed "chain-run.sh: the model checks after the chain directory"
[ "$chain11_call_line" -lt \
    "$(first_line_with 'start_clean_service --supervise-child chain-vllm' "$chain11_run")" ] ||
    pin_failed "chain-run.sh: the model checks after the vLLM start"
[ "$(grep -c 'CHAIN_MODEL_OVERRIDE' "$chain11_run")" = 1 ] ||
    pin_failed "chain-run.sh: the override line not logged exactly once"
sed -n '/^if \[ "\$model_override" = 1 \] || \[ "\$hard_stop_override" = 1 \]; then$/,/^fi$/p' \
    "$chain11_run" | grep -Fq 'CHAIN_MODEL_OVERRIDE' ||
    pin_failed "chain-run.sh: the override line not behind the override test"
grep -Fq -- '--model "$model_snapshot" --served-model-name "$model_alias" \' "$chain11_run" ||
    pin_failed "chain-run.sh: the vLLM start line does not take the values"
grep -Fq '"$chain_dir/vllm/models.json" "$model_alias"' "$chain11_run" ||
    pin_failed "chain-run.sh: the readiness check does not take the alias"
grep -Fq '"expected_server_alias": alias, "model_artifact": snapshot,' "$chain11_run" ||
    pin_failed "chain-run.sh: the transport config does not take the values"
sed -n '/^start_vllm() {$/,/^}$/p' "$chain11_run" >"$chain11_root/start_vllm.sh"
[ "$(wc -l <"$chain11_root/start_vllm.sh" | tr -d ' ')" -gt 50 ] &&
    grep -Fq 'CHAIN_MODEL_HARD_STOP' "$chain11_root/start_vllm.sh" &&
    grep -Fq '[ "${hard_stop_override:-0}" = 1 ]' "$chain11_root/start_vllm.sh" &&
    grep -Fq 'return 1' "$chain11_root/start_vllm.sh" ||
    pin_failed "chain-run.sh: start_vllm does not stop after an overridden hard stop"
awk '/^write_transport_config\(\) \{$/ { on = 1 } on { print } on && /^PY$/ { body = 1 } on && body && /^}$/ { exit }' \
    "$chain11_run" >"$chain11_root/write_transport_config.sh"
[ -s "$chain11_root/write_transport_config.sh" ] ||
    pin_failed "chain-run.sh: write_transport_config not found"
chain11_transport() {
    local name="$1" alias="$2" revision="$3" snapshot="$4" dir
    dir="$chain11_root/transport/$name"
    mkdir -p "$dir/vllm"
    (
        set -u
        . "$chain11_root/write_transport_config.sh"
        chain_dir="$dir"
        vllm_port=1234
        model_alias="$alias"
        model_revision="$revision"
        model_snapshot="$snapshot"
        call_deadline_seconds=300
        thinking_profile=0
        thinking_control=0
        SLURM_JOB_ID=selftest
        write_transport_config
    ) >/dev/null 2>&1 || pin_failed "chain-run.sh: write_transport_config failed for $name"
}
chain11_transport default cp5105-qwen3-8b "$chain11_default_revision" "$chain11_root_snapshot"
for chain11_file in local-http.json serving-manifest.json; do
    chain11_path="$chain11_root/transport/default/vllm/$chain11_file"
    grep -Fq -- '"expected_server_alias": "cp5105-qwen3-8b"' "$chain11_path" &&
        grep -Fq -- "\"model_artifact\": \"$chain11_root_snapshot\"" "$chain11_path" &&
        grep -Fq -- "\"model_revision\": \"$chain11_default_revision\"" "$chain11_path" ||
        pin_failed "chain-run.sh: $chain11_file does not hold the present values"
done
chain11_transport override cp5105-test-model "$chain11_rev" "$chain11_snapshot"
for chain11_file in local-http.json serving-manifest.json; do
    chain11_path="$chain11_root/transport/override/vllm/$chain11_file"
    grep -Fq -- '"expected_server_alias": "cp5105-test-model"' "$chain11_path" &&
        grep -Fq -- "\"model_artifact\": \"$chain11_snapshot\"" "$chain11_path" &&
        grep -Fq -- "\"model_revision\": \"$chain11_rev\"" "$chain11_path" ||
        pin_failed "chain-run.sh: $chain11_file does not hold the override values"
done
# The two Python ranking scripts read the same two variables, with the same rules,
# and a bad value stops them with one line before they start anything.
cat >"$chain11_root/model-values.py" <<'PY'
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("model_script", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.ALIAS)
print(module.REVISION)
PY
chain11_python() {
    local name="$1" script="$2" dir rc
    shift 2
    dir="$chain11_root/python/$name"
    mkdir -p "$dir"
    rc=0
    env -i "PATH=$PATH" "$@" python3 "$chain11_root/model-values.py" "$script" \
        >"$dir/out.txt" 2>"$dir/err.txt" || rc=$?
    printf '%s\n' "$rc" >"$dir/rc.txt"
}
for chain11_script in chain-transport-check.py chain-offline-check.py; do
    chain11_python "default-$chain11_script" "$SCRIPT_DIR/$chain11_script"
    [ "$(cat "$chain11_root/python/default-$chain11_script/rc.txt")" = 0 ] &&
        [ "$(sed -n '1p' "$chain11_root/python/default-$chain11_script/out.txt")" = cp5105-qwen3-8b ] &&
        [ "$(sed -n '2p' "$chain11_root/python/default-$chain11_script/out.txt")" = "$chain11_default_revision" ] &&
        [ ! -s "$chain11_root/python/default-$chain11_script/err.txt" ] ||
        pin_failed "$chain11_script: the default alias and revision changed"
    chain11_python "override-$chain11_script" "$SCRIPT_DIR/$chain11_script" \
        "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev"
    [ "$(cat "$chain11_root/python/override-$chain11_script/rc.txt")" = 0 ] &&
        [ "$(sed -n '1p' "$chain11_root/python/override-$chain11_script/out.txt")" = cp5105-test-model ] &&
        [ "$(sed -n '2p' "$chain11_root/python/override-$chain11_script/out.txt")" = "$chain11_rev" ] ||
        pin_failed "$chain11_script: the override alias and revision not read"
    chain11_python "bad-$chain11_script" "$SCRIPT_DIR/$chain11_script" \
        "STACK_CHAIN_MODEL_ALIAS=Bad_Alias" "STACK_CHAIN_MODEL_REVISION=$chain11_rev"
    [ "$(cat "$chain11_root/python/bad-$chain11_script/rc.txt")" = 2 ] &&
        [ "$(wc -l <"$chain11_root/python/bad-$chain11_script/err.txt" | tr -d ' ')" = 1 ] &&
        grep -Fq 'STACK_CHAIN_MODEL_ALIAS must match' \
            "$chain11_root/python/bad-$chain11_script/err.txt" ||
        pin_failed "$chain11_script: a bad alias does not stop it with one line"
done
# Refusals happen after the shell's own startup only: the whole script, under a
# clean environment, writes its one line and creates nothing under STACK_ROOT.
chain11_full() {
    local name="$1" dir rc
    shift
    dir="$chain11_root/full/$name"
    mkdir -p "$dir"
    rc=0
    env -i "HOME=$chain11_root/home" "PATH=$PATH" "STACK_DIR=$SCRIPT_DIR" \
        "STACK_ROOT=$dir/stackroot" "STACK_DEPLOYMENT_ID=selftest-chain11-$name" \
        "$@" "$BASH" "$chain11_run" >"$dir/out.txt" 2>"$dir/err.txt" || rc=$?
    printf '%s\n' "$rc" >"$dir/rc.txt"
    [ "$rc" = 2 ] && [ ! -s "$dir/out.txt" ] &&
        [ "$(wc -l <"$dir/err.txt" | tr -d ' ')" = 1 ] &&
        [ ! -e "$dir/stackroot" ] ||
        pin_failed "chain-run.sh: a full run with $name did not stop before creating anything (rc=$rc)"
}
chain11_full bad_alias "STACK_CHAIN_MODEL_ALIAS=Bad_Alias" \
    "STACK_CHAIN_MODEL_REVISION=$chain11_rev" "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot"
chain11_full partial "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model"
chain11_full hard_stop_end "SLURM_JOB_END_TIME=1003599" "STACK_CHAIN_HARD_STOP_SECONDS=2580"
chain11_full bad_gdn STACK_CHAIN_GDN_PREFILL_BACKEND=Triton
printf 'chain-run: STACK_CHAIN_GDN_PREFILL_BACKEND must be triton\n' \
    >"$chain11_root/full/bad_gdn/err.want"
cmp "$chain11_root/full/bad_gdn/err.txt" "$chain11_root/full/bad_gdn/err.want" ||
    pin_failed "chain-run.sh: the whole script's stderr is not exactly the GDN diagnostic"
[ ! -s "$chain11_root/full/bad_gdn/out.txt" ] ||
    pin_failed "chain-run.sh: the whole script prints on standard output for a bad GDN value"

# chain11 (the 27B jobs): the optional GDN prefill backend switch. Unset or
# empty changes nothing; exactly triton adds vLLM's two arguments as the last
# two of its command line and logs one line; any other value (a line feed or a
# carriage return included) stops the run with the model values' one line,
# before anything starts, and the value is never printed.
chain11_gdn_run="$chain11_root/gdn-run.sh"
cat >"$chain11_gdn_run" <<'SH'
#!/bin/bash
set -u
set +e
. "$1"
job_started_at="${CHAIN11_JOB_STARTED_AT:-1000000}"
chain_model_variables >"$3" 2>"$2"
rc=$?
gdn_count="${#gdn_prefill_backend_args[@]}"
gdn_joined=""
if [ "$gdn_count" -gt 0 ]; then
    gdn_joined="$(printf '%s ' "${gdn_prefill_backend_args[@]}")"
    gdn_joined="${gdn_joined% }"
fi
printf '%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\n' "$rc" "${model_override:-}" "${hard_stop_override:-}" \
    "${model_alias:-}" "${model_revision:-}" "${model_snapshot:-}" "${hard_stop_seconds:-}" \
    "${gdn_override:-}" "$gdn_count" "$gdn_joined"
SH
chain11_gdn_case() {
    local name="$1" dir
    shift
    dir="$chain11_root/gdn/$name"
    mkdir -p "$dir"
    env -i "HOME=$chain11_root/home" "PATH=$PATH" "CHAIN11_JOB_STARTED_AT=1000000" "$@" \
        "$BASH" "$chain11_gdn_run" "$chain11_root/chain_model_variables.sh" \
        "$dir/err.txt" "$dir/stdout.txt" >"$dir/out.txt" 2>&1
}
chain11_gdn_expect() {
    local name="$1" want="$2" dir
    shift 2
    chain11_gdn_case "$name" "$@"
    dir="$chain11_root/gdn/$name"
    [ "$(cat "$dir/out.txt")" = "$want" ] ||
        pin_failed "chain-run.sh: gdn $name gives '$(cat "$dir/out.txt")' not '$want'"
    [ ! -s "$dir/err.txt" ] || pin_failed "chain-run.sh: gdn $name prints on standard error"
    [ ! -s "$dir/stdout.txt" ] || pin_failed "chain-run.sh: gdn $name prints on standard output"
}
chain11_gdn_refused() {
    local name="$1" marker="$2" dir
    shift 2
    chain11_gdn_case "$name" "$@"
    dir="$chain11_root/gdn/$name"
    [ "$(cut -d'|' -f1 "$dir/out.txt")" = 2 ] ||
        pin_failed "chain-run.sh: gdn $name accepted: $(cat "$dir/out.txt")"
    [ "$(wc -l <"$dir/err.txt" | tr -d ' ')" = 1 ] ||
        pin_failed "chain-run.sh: gdn $name does not print exactly one line: $(cat "$dir/err.txt")"
    [ "$(cat "$dir/err.txt")" = "chain-run: STACK_CHAIN_GDN_PREFILL_BACKEND must be triton" ] ||
        pin_failed "chain-run.sh: gdn $name refused for another reason: $(cat "$dir/err.txt")"
    [ ! -s "$dir/stdout.txt" ] ||
        pin_failed "chain-run.sh: gdn $name prints on standard output when refused"
    if [ -n "$marker" ] &&
        grep -Fq -- "$marker" "$dir/out.txt" "$dir/err.txt" "$dir/stdout.txt" 2>/dev/null; then
        pin_failed "chain-run.sh: gdn $name prints part of the rejected value"
    fi
}
chain11_gdn_defaults="cp5105-qwen3-8b|$chain11_default_revision|$chain11_root_snapshot|2580"
chain11_gdn_expect unset "0|0|0|$chain11_gdn_defaults|0|0|"
chain11_gdn_expect empty "0|0|0|$chain11_gdn_defaults|0|0|" STACK_CHAIN_GDN_PREFILL_BACKEND=
chain11_gdn_expect triton_only "0|0|0|$chain11_gdn_defaults|1|2|--gdn-prefill-backend triton" \
    STACK_CHAIN_GDN_PREFILL_BACKEND=triton
chain11_gdn_expect with_model_and_hard_stop \
    "0|1|1|cp5105-test-model|$chain11_rev|$chain11_snapshot|9000|1|2|--gdn-prefill-backend triton" \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot" STACK_CHAIN_HARD_STOP_SECONDS=9000 \
    STACK_CHAIN_GDN_PREFILL_BACKEND=triton
chain11_gdn_refused wrong_case Triton STACK_CHAIN_GDN_PREFILL_BACKEND=Triton
chain11_gdn_refused trailing_blank "triton " "STACK_CHAIN_GDN_PREFILL_BACKEND=triton "
chain11_gdn_refused other_word tritonx STACK_CHAIN_GDN_PREFILL_BACKEND=tritonx
chain11_gdn_refused trailing_line_feed "" "STACK_CHAIN_GDN_PREFILL_BACKEND=triton"$'\n'
chain11_gdn_refused line_break secondline \
    "STACK_CHAIN_GDN_PREFILL_BACKEND=triton"$'\n'"secondline"
chain11_gdn_refused carriage_return secondline \
    "STACK_CHAIN_GDN_PREFILL_BACKEND=triton"$'\r'"secondline"
chain11_gdn_refused refused_with_model tritonx \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" "STACK_CHAIN_MODEL_REVISION=$chain11_rev" \
    "STACK_CHAIN_MODEL_SNAPSHOT=$chain11_snapshot" STACK_CHAIN_HARD_STOP_SECONDS=9000 \
    STACK_CHAIN_GDN_PREFILL_BACKEND=tritonx
# The GDN value is checked before the model values: a partial model override and
# a bad GDN value both present give the GDN diagnostic, not the model one.
chain11_gdn_refused precedence_over_partial_model tritonx \
    "STACK_CHAIN_MODEL_ALIAS=cp5105-test-model" STACK_CHAIN_GDN_PREFILL_BACKEND=tritonx
[ "$(grep -c 'STACK_CHAIN_GDN_PREFILL_BACKEND' "$chain11_run")" = 2 ] ||
    pin_failed "chain-run.sh: STACK_CHAIN_GDN_PREFILL_BACKEND read in a place not expected"
[ "$(grep -c -- '--gdn-prefill-backend' "$chain11_run")" = 1 ] ||
    pin_failed "chain-run.sh: --gdn-prefill-backend passed in a place not expected"
# The two words are the last arguments of the vLLM command, after
# --override-generation-config, and only when the switch is set: the captured
# argument list without the switch plus the two words equals the one with it.
sed -n '/^start_vllm() {$/,/^}$/p' "$chain11_run" >"$chain11_root/start_vllm_gdn.sh"
[ -s "$chain11_root/start_vllm_gdn.sh" ] ||
    pin_failed "chain-run.sh: start_vllm not found"
awk '/--override-generation-config/ { getline; if ($0 !~ /gdn_prefill_backend_args/) exit 1; found = 1 }
     END { exit(found ? 0 : 1) }' "$chain11_root/start_vllm_gdn.sh" ||
    pin_failed "chain-run.sh: the two words are not the last arguments after --override-generation-config"
chain11_vllm_args() {
    local name="$1" gdn_args="$2" dir
    dir="$chain11_root/vllm-args"
    mkdir -p "$dir/cuda/bin" "$dir/chain-dir" "$dir/chain-dir/vllm"
    printf '#!/bin/sh\necho "nvcc: synthetic"\n' >"$dir/cuda/bin/nvcc"
    chmod 700 "$dir/cuda/bin/nvcc"
    (
        set -u
        . "$chain11_root/start_vllm_gdn.sh"
        chain_dir="$dir/chain-dir"
        chain_python="$(command -v python3)"
        vllm_cuda_home="$dir/cuda"
        vllm_key_file="$dir/vllm.key"
        vllm_curl_config="$dir/vllm.curl"
        STACK_ROOT="$dir/stack"
        SERVICE_ENV_FILE="$dir/service.env"
        STACK_SLURM_GPU_TOKENS=0
        model_snapshot="$chain11_snapshot"
        model_alias="cp5105-test-model"
        vllm_ready_seconds=1
        model_deadline=9999999999
        hard_stop=9999999999
        hard_stop_override=0
        memory_strict_stop=0
        gdn_prefill_backend_args=()
        max_model_len=16384
        vllm_thinking_args=()
        if [ -n "$gdn_args" ]; then
            gdn_prefill_backend_args=(--gdn-prefill-backend triton)
        fi
        write_env_file() { :; }
        start_clean_service() {
            printf '%s\n' "$@" >"$dir/$name.args"
            printf '%s\n' "$#" >"$dir/$name.argc"
            printf 'call\n' >>"$dir/$name.calls"
            return 1
        }
        rc=0
        start_vllm >"$dir/$name.out" 2>&1 || rc=$?
        printf '%s\n' "$rc" >"$dir/$name.rc"
    )
}
chain11_vllm_args_hostile_ifs() {
    local name="set_hostile_ifs" gdn_args="$1" dir
    dir="$chain11_root/vllm-args"
    (
        set -u
        . "$chain11_root/start_vllm_gdn.sh"
        chain_dir="$dir/chain-dir"
        chain_python="$(command -v python3)"
        vllm_cuda_home="$dir/cuda"
        vllm_key_file="$dir/vllm.key"
        vllm_curl_config="$dir/vllm.curl"
        STACK_ROOT="$dir/stack"
        SERVICE_ENV_FILE="$dir/service.env"
        STACK_SLURM_GPU_TOKENS=0
        model_snapshot="$chain11_snapshot"
        model_alias="cp5105-test-model"
        vllm_ready_seconds=1
        model_deadline=9999999999
        hard_stop=9999999999
        hard_stop_override=0
        memory_strict_stop=0
        gdn_prefill_backend_args=(--gdn-prefill-backend triton)
        max_model_len=16384
        vllm_thinking_args=()
        write_env_file() { :; }
        start_clean_service() {
            printf '%s\n' "$@" >"$dir/$name.args"
            printf '%s\n' "$#" >"$dir/$name.argc"
            printf 'call\n' >>"$dir/$name.calls"
            return 1
        }
        IFS='- '
        rc=0
        start_vllm >"$dir/$name.out" 2>&1 || rc=$?
        printf '%s\n' "$rc" >"$dir/$name.rc"
    )
}
# The enabled run is built by chain_model_variables from the environment and
# then launched, so a lost override between the parser and the launch is caught.
chain11_vllm_args_from_parser() {
    local dir
    dir="$chain11_root/vllm-args"
    (
        set -u
        . "$chain11_root/chain_model_variables.sh"
        job_started_at=1000000
        STACK_CHAIN_GDN_PREFILL_BACKEND=triton
        chain_model_variables
        [ "${gdn_override:-0}" = 1 ] && [ "${#gdn_prefill_backend_args[@]}" = 2 ]
        chain_dir="$dir/chain-dir"
        chain_python="$(command -v python3)"
        vllm_cuda_home="$dir/cuda"
        vllm_key_file="$dir/vllm.key"
        vllm_curl_config="$dir/vllm.curl"
        STACK_ROOT="$dir/stack"
        SERVICE_ENV_FILE="$dir/service.env"
        STACK_SLURM_GPU_TOKENS=0
        model_snapshot="$chain11_snapshot"
        model_alias="cp5105-test-model"
        vllm_ready_seconds=1
        model_deadline=9999999999
        hard_stop=9999999999
        hard_stop_override=0
        memory_strict_stop=0
        . "$chain11_root/start_vllm_gdn.sh"
        write_env_file() { :; }
        start_clean_service() {
            printf '%s\n' "$@" >"$dir/from-parser.args"
            printf '%s\n' "$#" >"$dir/from-parser.argc"
            printf 'call\n' >>"$dir/from-parser.calls"
            return 1
        }
        rc=0
        start_vllm >"$dir/from-parser.out" 2>&1 || rc=$?
        printf '%s\n' "$rc" >"$dir/from-parser.rc"
    ) || { printf 'parser-to-launch setup failed\n' >"$chain11_root/vllm-args/from-parser.setup"; }
}
# A start that returns success reaches the readiness check; the start is still
# attempted exactly once, so a second start after a successful first one would
# be counted.
chain11_vllm_args_success_start() {
    local dir
    dir="$chain11_root/vllm-args"
    (
        set -u
        . "$chain11_root/start_vllm_gdn.sh"
        chain_dir="$dir/chain-dir"
        chain_python="$(command -v python3)"
        vllm_cuda_home="$dir/cuda"
        vllm_key_file="$dir/vllm.key"
        vllm_curl_config="$dir/vllm.curl"
        STACK_ROOT="$dir/stack"
        SERVICE_ENV_FILE="$dir/service.env"
        STACK_SLURM_GPU_TOKENS=0
        model_snapshot="$chain11_snapshot"
        model_alias="cp5105-test-model"
        vllm_ready_seconds=1
        model_deadline=9999999999
        hard_stop=9999999999
        hard_stop_override=0
        memory_strict_stop=0
        max_model_len=16384
        vllm_thinking_args=()
        log() { printf '[chain-run] %s\n' "$*"; }
        write_env_file() { :; }
        tracked_process_alive() { return 1; }
        start_clean_service() {
            printf 'call\n' >>"$dir/success.calls"
            return 0
        }
        rc=0
        start_vllm >"$dir/success.out" 2>&1 || rc=$?
        printf '%s\n' "$rc" >"$dir/success.rc"
    )
}
rm -f "$chain11_root/vllm-args/"*.calls "$chain11_root/vllm-args/"*.args
chain11_vllm_args unset ""
chain11_vllm_args set "--gdn-prefill-backend triton"
chain11_vllm_args_hostile_ifs "--gdn-prefill-backend triton"
chain11_vllm_args_from_parser
chain11_vllm_args_success_start
for chain11_args_case in unset set set_hostile_ifs; do
    [ "$(cat "$chain11_root/vllm-args/$chain11_args_case.rc")" = 1 ] ||
        pin_failed "chain-run.sh: the vLLM argument capture did not stop the start ($chain11_args_case)"
    awk 'previous == "--port" && $0 ~ /^[0-9]+$/ { print "PORT"; previous = $0; next }
         { print; previous = $0 }' "$chain11_root/vllm-args/$chain11_args_case.args" \
        >"$chain11_root/vllm-args/$chain11_args_case.canon"
done
chain11_unset_lines="$(wc -l <"$chain11_root/vllm-args/unset.canon" | tr -d ' ')"
chain11_set_lines="$(wc -l <"$chain11_root/vllm-args/set.canon" | tr -d ' ')"
[ "$chain11_set_lines" = "$((chain11_unset_lines + 2))" ] ||
    pin_failed "chain-run.sh: the vLLM argument list gains more or fewer than two arguments"
[ "$(sed -n "1,${chain11_unset_lines}p" "$chain11_root/vllm-args/set.canon")" = \
    "$(cat "$chain11_root/vllm-args/unset.canon")" ] ||
    pin_failed "chain-run.sh: the arguments before the switch are not the ones without it"
[ "$(tail -n 2 "$chain11_root/vllm-args/set.canon")" = \
    "$(printf '%s\n' --gdn-prefill-backend triton)" ] ||
    pin_failed "chain-run.sh: the last two arguments are not --gdn-prefill-backend triton"
[ "$(cat "$chain11_root/vllm-args/set_hostile_ifs.canon")" = \
    "$(cat "$chain11_root/vllm-args/set.canon")" ] ||
    pin_failed "chain-run.sh: the two arguments do not survive a hostile IFS"
# The whole invocation is anchored independently: its argument count and the
# number of start attempts, so an argument shared by both captures (or a retry)
# cannot pass unnoticed.
[ "$(cat "$chain11_root/vllm-args/unset.argc")" = 32 ] ||
    pin_failed "chain-run.sh: the vLLM invocation without the switch has $(cat "$chain11_root/vllm-args/unset.argc") arguments, not 32"
[ "$(cat "$chain11_root/vllm-args/set.argc")" = 34 ] ||
    pin_failed "chain-run.sh: the vLLM invocation with the switch has $(cat "$chain11_root/vllm-args/set.argc") arguments, not 34"
[ "$(cat "$chain11_root/vllm-args/set_hostile_ifs.argc")" = 34 ] ||
    pin_failed "chain-run.sh: the hostile-IFS invocation does not have 34 arguments"
for chain11_args_case in unset set set_hostile_ifs; do
    [ "$(wc -l <"$chain11_root/vllm-args/$chain11_args_case.calls" | tr -d ' ')" = 1 ] ||
        pin_failed "chain-run.sh: the vLLM start is attempted more than once ($chain11_args_case)"
done
[ ! -e "$chain11_root/vllm-args/from-parser.setup" ] ||
    pin_failed "chain-run.sh: the parser-to-launch harness failed"
[ "$(cat "$chain11_root/vllm-args/from-parser.rc")" = 1 ] ||
    pin_failed "chain-run.sh: the parser-to-launch capture did not stop the start"
[ "$(cat "$chain11_root/vllm-args/from-parser.argc")" = 34 ] ||
    pin_failed "chain-run.sh: a triton setting read by chain_model_variables does not reach the launch as 34 arguments"
awk 'previous == "--port" && $0 ~ /^[0-9]+$/ { print "PORT"; previous = $0; next }
     { print; previous = $0 }' "$chain11_root/vllm-args/from-parser.args" \
    >"$chain11_root/vllm-args/from-parser.canon"
[ "$(cat "$chain11_root/vllm-args/from-parser.canon")" = \
    "$(cat "$chain11_root/vllm-args/set.canon")" ] ||
    pin_failed "chain-run.sh: the launch from the parser is not the enabled launch"
[ "$(wc -l <"$chain11_root/vllm-args/from-parser.calls" | tr -d ' ')" = 1 ] ||
    pin_failed "chain-run.sh: the parse-to-launch path starts the service more than once"
[ "$(wc -l <"$chain11_root/vllm-args/success.calls" | tr -d ' ')" = 1 ] ||
    pin_failed "chain-run.sh: a successful start is followed by another start"
grep -Fq -- '--enable-log-requests --generation-config vllm \' "$chain11_run" ||
    pin_failed "chain-run.sh: the vLLM start line lost a fixed argument"
grep -Fq -- '--host 127.0.0.1 --port "$vllm_port" --dtype bfloat16 --max-model-len "$max_model_len" \' \
    "$chain11_run" ||
    pin_failed "chain-run.sh: the vLLM start line lost a fixed argument"
# The complete disabled invocation, as the program writes it, with the port
# normalised: an independent baseline, so a change shared by both captures
# cannot pass.
{
    printf '%s\n' --supervise-child chain-vllm
    printf '%s\n' "$chain11_root/vllm-args/chain-dir/vllm/vllm.log"
    printf '%s\n' "$chain11_root/vllm-args/service.env"
    printf '%s\n' "$chain11_root/vllm-args/stack"
    printf '%s\n' "$(command -v python3)"
    printf '%s\n' -m vllm.entrypoints.openai.api_server
    printf '%s\n' --model "$chain11_snapshot"
    printf '%s\n' --served-model-name cp5105-test-model
    printf '%s\n' --host 127.0.0.1
    printf '%s\n' --port PORT
    printf '%s\n' --dtype bfloat16
    printf '%s\n' --max-model-len 16384
    printf '%s\n' --max-num-seqs 1
    printf '%s\n' --gpu-memory-utilization 0.85
    printf '%s\n' --enforce-eager
    printf '%s\n' --seed 0
    printf '%s\n' --enable-log-requests
    printf '%s\n' --generation-config vllm
    printf '%s\n' --override-generation-config '{"temperature": 0.7, "top_p": 0.8, "top_k": 20}'
} >"$chain11_root/vllm-args/expected.canon"
[ "$(cat "$chain11_root/vllm-args/unset.canon")" = \
    "$(cat "$chain11_root/vllm-args/expected.canon")" ] ||
    pin_failed "chain-run.sh: the vLLM invocation without the switch is not the expected one"
[ "$(tail -n 1 "$chain11_root/vllm-args/unset.canon")" = \
    '{"temperature": 0.7, "top_p": 0.8, "top_k": 20}' ] ||
    pin_failed "chain-run.sh: the generation-config JSON is not one argument before the switch"
# The line is logged once and only when the switch is set.
sed -n '/^if \[ "${gdn_override:-0}" = 1 \]; then$/,/^fi$/p' "$chain11_run" \
    >"$chain11_root/gdn-log.sh"
[ -s "$chain11_root/gdn-log.sh" ] ||
    pin_failed "chain-run.sh: the GDN log line not found behind its test"
chain11_gdn_log() {
    local name="$1" flag="$2" dir
    dir="$chain11_root/gdn-log/$name"
    mkdir -p "$dir"
    (
        set -u
        log() { printf '[chain-run] %s\n' "$*"; }
        gdn_override="$flag"
        . "$chain11_root/gdn-log.sh"
    ) >"$dir/out.txt" 2>"$dir/err.txt"
}
chain11_gdn_log unset 0
[ ! -s "$chain11_root/gdn-log/unset/out.txt" ] ||
    pin_failed "chain-run.sh: the GDN log line is printed without the switch"
[ ! -s "$chain11_root/gdn-log/unset/err.txt" ] ||
    pin_failed "chain-run.sh: the GDN block prints on standard error without the switch"
chain11_gdn_log set 1
printf '[chain-run] CHAIN_GDN_PREFILL_BACKEND value=triton\n' \
    >"$chain11_root/gdn-log/set/out.want"
cmp "$chain11_root/gdn-log/set/out.txt" "$chain11_root/gdn-log/set/out.want" ||
    pin_failed "chain-run.sh: the GDN log line on standard output is not exactly the expected one"
[ ! -s "$chain11_root/gdn-log/set/err.txt" ] ||
    pin_failed "chain-run.sh: the GDN log line does not go to standard output"
[ "$(grep -c 'CHAIN_GDN_PREFILL_BACKEND value=triton' "$chain11_run")" = 1 ] ||
    pin_failed "chain-run.sh: the GDN log line not written exactly once"
chain11_gdn_log_line="$(first_line_with 'CHAIN_GDN_PREFILL_BACKEND value=triton' "$chain11_run")"
chain11_model_log_line="$(first_line_with 'CHAIN_MODEL_OVERRIDE alias=' "$chain11_run")"
[ -n "$chain11_gdn_log_line" ] && [ -n "$chain11_model_log_line" ] &&
    [ "$chain11_gdn_log_line" -gt "$chain11_model_log_line" ] ||
    pin_failed "chain-run.sh: the GDN log line is not after the model override line's place"
# Between the two lines is the model block's fi and the GDN block's own if, and
# nothing else, so no other output can come between them.
chain11_log_between="$(sed -n "$((chain11_model_log_line + 1)),$((chain11_gdn_log_line - 1))p" \
    "$chain11_run" | sed '/^[[:space:]]*$/d')"
[ "$(printf '%s\n' "$chain11_log_between" | wc -l | tr -d ' ')" = 2 ] &&
    [ "$(printf '%s\n' "$chain11_log_between" | sed -n '1p')" = "fi" ] &&
    [ "$(printf '%s\n' "$chain11_log_between" | sed -n '2p')" = 'if [ "${gdn_override:-0}" = 1 ]; then' ] ||
    pin_failed "chain-run.sh: something else stands between the model and the GDN log lines"
# The log line is in the main flow, not inside the model override's block: the
# GDN if starts at column 0 and after the fi that closes the model override's
# block, so a GDN-only run reaches it.
chain11_model_if_line="$(first_line_with 'if [ "$model_override" = 1 ] || [ "$hard_stop_override" = 1 ]; then' "$chain11_run")"
chain11_gdn_if_line="$(grep -n -F -x 'if [ "${gdn_override:-0}" = 1 ]; then' "$chain11_run" | head -n 1 | cut -d: -f1)"
[ -n "$chain11_model_if_line" ] && [ -n "$chain11_gdn_if_line" ] ||
    pin_failed "chain-run.sh: the model or GDN override block not found at column 0"
chain11_model_fi_line="$(awk -v from="$chain11_model_if_line" 'NR > from && /^fi$/ { print NR; exit }' "$chain11_run")"
[ -n "$chain11_model_fi_line" ] && [ "$chain11_gdn_if_line" -gt "$chain11_model_fi_line" ] ||
    pin_failed "chain-run.sh: the GDN log line is nested inside the model override's block"

# chain-summary.py: an evidence directory without records gives every
# trajectory an outcome and fails the scripted check.
mkdir -p "$test_root/chain-empty"
printf '%s\n' '{"trajectories": [{"id": "scripted", "case_id": "c", "seed": 0, "mode": "scripted"}]}' \
    >"$test_root/chain-empty/run-plan.json"
printf '%s\n' '{"scripted": {"state": "not_started"}}' >"$test_root/chain-empty/run-state.json"
if python3 "$SCRIPT_DIR/chain-summary.py" "$test_root/chain-empty" --check-scripted \
    >"$test_root/chain-empty.out"; then
    echo "chain-summary.py passed a scripted check without any record" >&2
    exit 1
fi
grep -Fq 'not_started' "$test_root/chain-empty.out"
grep -Fq 'CHAIN_SCRIPTED_FAILED' "$test_root/chain-empty.out"

# The sbatch refuses a checkpoint root that is, or after creation would be, the
# August root or inside it, and anything not absolute or with . or ..; it
# refuses before creating anything.
guard_home="$test_root/guard-home"
mkdir -p "$guard_home/lakehouse-checkpoints" "$guard_home/elsewhere"
ln -s "$guard_home/lakehouse-checkpoints" "$guard_home/alias-checkpoints"
ln -s "$guard_home" "$guard_home/elsewhere/home-link"
for guard_root in \
    "$guard_home/lakehouse-checkpoints" \
    "$guard_home/lakehouse-checkpoints/" \
    "$guard_home/alias-checkpoints" \
    "$guard_home/lakehouse-checkpoints/new-part/.." \
    "$guard_home/./lakehouse-checkpoints" \
    "$guard_home/lakehouse-checkpoints/inside" \
    "$guard_home/alias-checkpoints/inside" \
    "$guard_home/elsewhere/home-link/lakehouse-checkpoints" \
    "relative/checkpoints"; do
    guard_rc=0
    env -i "HOME=$guard_home" "PATH=$PATH" "SLURM_JOB_ID=guard-test" \
        "STACK_DIR=$SCRIPT_DIR" "STACK_ROOT=$test_root/guard-root" \
        "STACK_DEPLOYMENT_ID=guard-test" "STACK_CHECKPOINT_ROOT=$guard_root" \
        bash "$SCRIPT_DIR/slurm-stack.sbatch" >"$test_root/guard.out" 2>&1 || guard_rc=$?
    if [ "$guard_rc" -ne 2 ] || \
        ! grep -Fq 'refusing to start: STACK_CHECKPOINT_ROOT=' "$test_root/guard.out"; then
        cat "$test_root/guard.out" >&2
        echo "checkpoint-root guard did not refuse $guard_root (rc=$guard_rc)" >&2
        exit 1
    fi
done
[ -z "$(ls -A "$guard_home/lakehouse-checkpoints")" ]
[ ! -e "$guard_home/slurm" ]
[ ! -e "$guard_home/relative" ]

# fake-planner.py answers only this run's bearer, and by the nodes already
# present, not by call order; rejected requests are not logged.
planner_log_dir="$test_root/planner"
python3 -c 'import secrets; print(secrets.token_hex(32))' >"$test_root/planner.token"
chmod 600 "$test_root/planner.token"
printf 'header = "Authorization: Bearer %s"\n' "$(cat "$test_root/planner.token")" \
    >"$test_root/planner.curl"
printf 'header = "Authorization: Bearer %s"\n' "$(python3 -c 'print("0" * 64)')" \
    >"$test_root/planner-wrong.curl"
chmod 600 "$test_root/planner.curl" "$test_root/planner-wrong.curl"
python3 "$SCRIPT_DIR/fake-planner.py" --port-file "$test_root/planner.port" \
    --log-dir "$planner_log_dir" --token-file "$test_root/planner.token" \
    >"$test_root/planner.log" 2>&1 &
test_child_pid=$!
for _ in $(seq 1 50); do
    [ -s "$test_root/planner.port" ] && break
    sleep 0.1
done
planner_port="$(cat "$test_root/planner.port")"
# Usage: planner_ask NODES [curl config]; prints the HTTP code.
planner_ask() {
    local body config="${2:-$test_root/planner.curl}"
    body="$(python3 -c '
import json, sys
system = "GOAL: g\nAVAILABLE NODES (existing, immutable, reference by id):\n" + sys.argv[1] + "\nrest"
print(json.dumps({"model": "scripted", "messages": [
    {"role": "system", "content": system}, {"role": "user", "content": "u"}]}))
' "$1")"
    curl -sS --max-time 5 --config "$config" -o "$test_root/planner-reply.json" -w '%{http_code}' \
        -H 'Content-Type: application/json' --data "$body" \
        "http://127.0.0.1:$planner_port/v1/chat/completions"
}
planner_plan() {
    python3 -c '
import json, sys
reply = json.load(open(sys.argv[1]))
plan = json.loads(reply["choices"][0]["message"]["content"])
ops = plan.get("ops", [])
print(plan["next"], " ".join("%s:%s:%s" % (o["id"], o["ref"], ",".join(o["inputs"])) for o in ops))
' "$test_root/planner-reply.json"
}
[ "$(planner_ask 'Symbols' "$test_root/planner-wrong.curl")" = 401 ]
[ "$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
    --data '{}' "http://127.0.0.1:$planner_port/v1/chat/completions")" = 401 ]
[ "$(planner_ask 'Symbols, n_largest, n_income')" = 200 ]
[ "$(planner_plan)" = "STOP " ]
[ "$(planner_ask 'Symbols')" = 200 ]
[ "$(planner_plan)" = "subgraph n_largest:largest_company:" ]
[ "$(planner_ask 'Symbols, n_largest')" = 200 ]
[ "$(planner_plan)" = "subgraph n_income:income_of:n_largest" ]
[ "$(curl -sS --max-time 5 --config "$test_root/planner.curl" -o /dev/null -w '%{http_code}' \
    -H 'Content-Type: application/json' --data '{"messages": []}' \
    "http://127.0.0.1:$planner_port/v1/chat/completions")" = 422 ]
[ -s "$planner_log_dir/request-003.json" ]
[ ! -e "$planner_log_dir/request-004.json" ]
grep -Fq '"available_nodes": [' "$planner_log_dir/request-001.json"
kill "$test_child_pid"
wait "$test_child_pid" 2>/dev/null || true
test_child_pid=""
grep -Fq 'fake-planner stopped: 3 answered, 2 rejected' "$test_root/planner.log"

# The clients of Redis and MinIO get their credentials in their environment only. A
# value written as `env NAME=value command` is in the argument list of an env(1)
# process that any user of the node can read, so the helper functions may not start
# one with a credential, and the clients' own arguments may not hold one. Stubs on
# PATH record the arguments and the environment of the clients and the arguments of
# every env(1); an old-style function is run as the check of the check.
credential_stub_test() (
    set -euo pipefail
    stub_bin="$test_root/stub-bin"
    stub_log="$test_root/stub-log"
    mkdir -p "$stub_bin" "$stub_log"
    for stub in redis-cli mc; do
        {
            printf '#!/bin/bash\nprintf "%%s\\n" "$*" >"%s/%s.args"\n/usr/bin/env >"%s/%s.env"\n' \
                "$stub_log" "$stub" "$stub_log" "$stub"
            printf 'printf "%%s\\n" "$#" >"%s/%s.count"\n[ ! -e "%s/read-stdin" ] || cat >"%s/%s.stdin"\n' \
                "$stub_log" "$stub" "$stub_log" "$stub_log" "$stub"
        } >"$stub_bin/$stub"
    done
    printf '#!/bin/bash\nprintf "%%s\\n" "$*" >>"%s/env.args"\nexec /usr/bin/env "$@"\n' \
        "$stub_log" >"$stub_bin/env"
    chmod 700 "$stub_bin"/*
    PATH="$stub_bin:$PATH"
    # Usage: expect_clean CLIENT SECRET...: the client ran, its arguments and the
    # arguments of every env(1) hold none of the secrets, its environment holds one.
    expect_clean() {
        local client="$1" secret
        shift
        [ -s "$stub_log/$client.args" ]
        for secret in "$@"; do
            if grep -Fq -- "$secret" "$stub_log/$client.args"; then
                echo "credential in the arguments of $client" >&2
                return 1
            fi
            if [ -f "$stub_log/env.args" ] && grep -Fq -- "$secret" "$stub_log/env.args"; then
                echo "credential in the arguments of an env process" >&2
                return 1
            fi
        done
    }
    # The check of the check: the old form is found.
    (
        env -i "HOME=$HOME" "PATH=$PATH" "REDISCLI_AUTH=$STACK_REDIS_PASSWORD" redis-cli ping
        if expect_clean redis-cli "$STACK_REDIS_PASSWORD" 2>/dev/null; then
            echo "the check does not see a credential in an env process" >&2
            exit 1
        fi
        grep -Fq "REDISCLI_AUTH=$STACK_REDIS_PASSWORD" "$stub_log/redis-cli.env"
    )
    for script in stack-up.sh health.sh stack-down.sh; do
        rm -f "$stub_log"/*
        (
            eval "$(sed -n '/^redis_cli() ($/,/^)$/p' "$SCRIPT_DIR/$script")"
            redis_cli ping extra
        )
        expect_clean redis-cli "$STACK_REDIS_PASSWORD"
        grep -Fq "REDISCLI_AUTH=$STACK_REDIS_PASSWORD" "$stub_log/redis-cli.env"
        grep -Eq -- '-p [0-9]+ ping extra$' "$stub_log/redis-cli.args"
        # HOME, PATH and the one named variable; bash may add _ and SHLVL, PWD, OLDPWD.
        if grep -Ev '^(HOME|PATH|REDISCLI_AUTH|_|SHLVL|PWD|OLDPWD)=' "$stub_log/redis-cli.env" |
            grep -Eq '^[A-Za-z_][A-Za-z0-9_]*='; then
            echo "redis_cli of $script passes on more variables than it needs" >&2
            exit 1
        fi
    done
    for script in stack-up.sh health.sh e2e-smoke.sh; do
        rm -f "$stub_log"/*
        (
            eval "$(sed -n '/^minio_app_mc() ($/,/^)$/p' "$SCRIPT_DIR/$script")"
            minio_app_mc stat thing
        )
        expect_clean mc "$MINIO_APP_PASSWORD" "$STACK_MINIO_APP_MC_URL"
        grep -Fq "MC_HOST_${STACK_MINIO_ALIAS}=$STACK_MINIO_APP_MC_URL" "$stub_log/mc.env"
        [ "$(cat "$stub_log/mc.args")" = "stat thing" ]
        if grep -Ev "^(HOME|PATH|MC_CONFIG_DIR|MC_HOST_${STACK_MINIO_ALIAS}|_|SHLVL|PWD|OLDPWD)=" "$stub_log/mc.env" |
            grep -Eq '^[A-Za-z_][A-Za-z0-9_]*='; then
            echo "minio_app_mc of $script passes on more variables than it needs" >&2
            exit 1
        fi
        # Argument boundaries and standard input reach the client; an IFS of the caller and
        # an exported function of the caller do not change what it gets.
        : >"$stub_log/read-stdin"
        (
            eval "$(sed -n '/^minio_app_mc() ($/,/^)$/p' "$SCRIPT_DIR/$script")"
            caller_function() { :; }
            export -f caller_function
            IFS=:
            printf 'one line\n' | minio_app_mc pipe "a b" ""
        )
        rm -f "$stub_log/read-stdin"
        [ "$(cat "$stub_log/mc.count")" = 3 ]
        [ "$(cat "$stub_log/mc.stdin")" = "one line" ]
        if grep -q 'caller_function' "$stub_log/mc.env"; then
            echo "minio_app_mc of $script passes on an exported function" >&2
            exit 1
        fi
    done
    rm -f "$stub_log"/*
    (
        eval "$(sed -n '/^minio_root_mc() ($/,/^)$/p' "$SCRIPT_DIR/stack-up.sh")"
        minio_root_mc admin info root
    )
    expect_clean mc "$MINIO_ROOT_PASSWORD" "$STACK_MINIO_ROOT_MC_URL"
    grep -Fq "MC_HOST_${STACK_MINIO_ROOT_ALIAS}=$STACK_MINIO_ROOT_MC_URL" "$stub_log/mc.env"
    rm -f "$stub_log"/*
    (
        eval "$(sed -n '/^checkpoint_minio_mc() ($/,/^)$/p' "$SCRIPT_DIR/checkpoint.sh")"
        checkpoint_minio_mc mirror a b
    )
    expect_clean mc "$MINIO_APP_PASSWORD" "$STACK_MINIO_APP_MC_URL"
    grep -Fq "MC_HOST_${STACK_MINIO_ALIAS}=$STACK_MINIO_APP_MC_URL" "$stub_log/mc.env"
    # The exit status of the client is the status of the function.
    printf '#!/bin/bash\nexit 7\n' >"$stub_bin/mc"
    client_rc=0
    (
        eval "$(sed -n '/^minio_app_mc() ($/,/^)$/p' "$SCRIPT_DIR/health.sh")"
        minio_app_mc anything
    ) || client_rc=$?
    [ "$client_rc" = 7 ]
)
credential_stub_test
# An alias that is no part of a variable name is refused before any credential is exported.
for bad_alias in 'stack-minio' 'a b' 'x=y'; do
    if alias_out="$( (STACK_MINIO_ALIAS="$bad_alias"; export STACK_MINIO_ALIAS; source "$SCRIPT_DIR/stack-env.sh") 2>&1)"; then
        echo "stack-env.sh takes the MinIO alias '$bad_alias'" >&2
        exit 1
    fi
    case "$alias_out" in
        *"invalid STACK_MINIO_ALIAS"*) ;;
        *) echo "stack-env.sh refuses the MinIO alias '$bad_alias' for another reason: $alias_out" >&2; exit 1 ;;
    esac
done
# The sources: no env(1) call that names a credential value as an argument.
python3 - "$SCRIPT_DIR" <<'PY'
import re
import sys
from pathlib import Path

directory = Path(sys.argv[1])
bad = []
for path in sorted(list(directory.glob("*.sh")) + list(directory.glob("*.sbatch"))):
    if path.name == "test-stack-scripts.sh":
        continue
    text = re.sub(r"\\\n\s*", " ", path.read_text(encoding="utf-8"))
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if re.search(r'(^|[\s(;|&])env\s.*(REDISCLI_AUTH|MC_HOST_|_PASSWORD|_SECRET|_TOKEN|API_KEY)[A-Za-z0-9_{}$]*=', stripped):
            bad.append("%s: %s" % (path.name, stripped[:100]))
if bad:
    print("\n".join(bad), file=sys.stderr)
    sys.exit("an env command names a credential as an argument")
PY

# A live same-identity PID whose ownership evidence cannot be revalidated must
# never be signalled and must retain its record for inspection/retry. `/proc`
# is available on the SoC Linux nodes; macOS still runs the static assertions.
grep -Fq 'remove_conclusively_stale_record "$name"' "$SCRIPT_DIR/process-lib.sh"
grep -Fq 'ownership verification failed; record retained and no process was signalled' \
    "$SCRIPT_DIR/process-lib.sh"
if [ -r "/proc/$$/stat" ]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/process-lib.sh"
    env STACK_DEPLOYMENT_ID="$STACK_DEPLOYMENT_ID" sleep 30 &
    test_child_pid=$!
    sleep 0.1
    test_child_start="$(process_start_time "$test_child_pid")"
    test_child_pgid="$(process_pgid "$test_child_pid")"
    printf '%s %s %s %s\n' \
        "$test_child_pid" "$((test_child_pgid + 1))" "$test_child_start" \
        "$STACK_DEPLOYMENT_ID" >"$STACK_PID_DIR/ownership-failure.pid"
    chmod 600 "$STACK_PID_DIR/ownership-failure.pid"
    if stop_tracked_service ownership-failure 1 >/dev/null 2>&1; then
        echo "stop unexpectedly accepted ambiguous ownership evidence" >&2
        exit 1
    fi
    kill -0 "$test_child_pid"
    [ -e "$STACK_PID_DIR/ownership-failure.pid" ]
    kill "$test_child_pid"
    wait "$test_child_pid" 2>/dev/null || true
    test_child_pid=""
    stop_tracked_service ownership-failure 1 >/dev/null
    [ ! -e "$STACK_PID_DIR/ownership-failure.pid" ]

    # Redis 5 may erase its own environment while updating the process title.
    # The supervised-child mode keeps an exact, marker-bearing parent PID/PGID
    # and still tears down the whole child group without a pattern kill.
    mkdir -p "$STACK_RUNTIME_DIR/service-env"
    supervised_env="$STACK_RUNTIME_DIR/service-env/selftest-supervised.env"
    printf 'export STACK_DEPLOYMENT_ID=%q\nexport STACK_RUNTIME_DIR=%q\n' \
        "$STACK_DEPLOYMENT_ID" "$STACK_RUNTIME_DIR" >"$supervised_env"
    chmod 600 "$supervised_env"
    start_tracked_service supervised "$STACK_ROOT/supervised.log" \
        env -i "HOME=$HOME" "PATH=$PATH" \
        "STACK_DEPLOYMENT_ID=$STACK_DEPLOYMENT_ID" \
        "STACK_RUNTIME_DIR=$STACK_RUNTIME_DIR" \
        bash "$SCRIPT_DIR/run-service.sh" --supervise-child \
        "$supervised_env" "$STACK_ROOT" \
        bash -c 'unset STACK_DEPLOYMENT_ID; exec sleep 30'
    tracked_process_alive supervised
    stop_tracked_service supervised 2 >/dev/null
    [ ! -e "$STACK_PID_DIR/supervised.pid" ]
fi

# chain8: the proxy answers before the engine's api task times out (170 < 180).
# These two files belong to other parts of the release, so this pin comes last.
proxy_timeout="$(sed -n 's/^UPSTREAM_TIMEOUT_DEFAULT = \([0-9][0-9]*\)$/\1/p' "$SCRIPT_DIR/chain-text-proxy.py" 2>/dev/null || true)"
text_timeout="$(sed -n 's/^TEXT_TIMEOUT_SECONDS = \([0-9][0-9]*\)\.0$/\1/p' \
    "$SCRIPT_DIR/../../../src/analytics_agent/chain/textnode.py" 2>/dev/null || true)"
[ "$proxy_timeout" = 170 ] || pin_failed "chain-text-proxy.py: UPSTREAM_TIMEOUT_DEFAULT = 170"
[ "$text_timeout" = 180 ] || pin_failed "textnode.py: TEXT_TIMEOUT_SECONDS = 180.0"
[ "$proxy_timeout" -lt "$text_timeout" ] || pin_failed "proxy timeout not below the text node's"

# chain12: one thinking switch.  Unset or empty is 2c2c093's command line,
# configuration, yaml and record; exactly 1 is the profile, and the control
# value keeps that profile with enable_thinking false.  The header must name
# the switch's variables itself and no file outside the repository.
chain12_run="$chain11_run"
chain12_func="$chain11_root/chain_model_variables.sh"
[ -s "$chain12_func" ] || pin_failed "chain-run.sh: no chain_model_variables for chain12"
if grep -Eq 'RELEASE-SPEC|sibling design|\.md' <(sed -n '18,28p' "$chain12_run"); then
    pin_failed "chain-run.sh: the chain12 header names a file outside the repository"
fi
for chain12_name in STACK_CHAIN_THINKING STACK_CHAIN_THINKING_EFFORT \
    STACK_CHAIN_THINKING_JSON STACK_CHAIN_THINKING_CONTROL; do
    grep -Fq "$chain12_name" <(sed -n '18,28p' "$chain12_run") ||
        pin_failed "chain-run.sh: the chain12 header does not name $chain12_name"
done
# The checks below run chain_model_variables and the two extracted functions.
cat >"$chain11_root/chain12-case.sh" <<'SH'
#!/bin/bash
set -u
set +e
. "$1"
job_started_at="${STACK_JOB_STARTED_AT-${CHAIN12_JOB_STARTED_AT-1000000}}"
vllm_thinking_args=(); model_thinking_args=()
[ "${CHAIN12_NOCASEMATCH:-}" = 1 ] || true
if [ "${CHAIN12_NOCASEMATCH:-}" = 1 ]; then shopt -s nocasematch; fi
chain_model_variables >"$3" 2>"$2"
rc=$?
join() {
    local out="" item
    if [ "$#" -gt 0 ]; then
        for item in "$@"; do out="$out$item|"; done
        out="${out%|}"
    fi
    printf '%s' "$out"
}
printf 'rc=%s|profile=%s|effort=%s|json=%s|max_model_len=%s|call=%s|rewrite=%s|planner=%s|vllm_count=%s|vllm=%s|model_count=%s|model=%s|hard=%s|control=%s|start=%s\n' \
    "$rc" "${thinking_profile:-}" "${thinking_effort:-}" "${thinking_json_mode:-}" \
    "${max_model_len:-}" "${call_deadline_seconds:-}" "${rewrite_start_limit_seconds:-}" \
    "${planner_timeout_seconds:-}" "${#vllm_thinking_args[@]}" "$(join ${vllm_thinking_args[@]+"${vllm_thinking_args[@]}"})" \
    "${#model_thinking_args[@]}" "$(join ${model_thinking_args[@]+"${model_thinking_args[@]}"})" \
    "${hard_stop_seconds:-}" "${thinking_control:-}" "${job_started_at:-}"
SH
chain12_case() {
    local name="$1" dir start=1000000 pair
    shift
    dir="$chain11_root/chain12/$name"
    mkdir -p "$dir"
    for pair in "$@"; do
        case "$pair" in
            CHAIN12_JOB_STARTED_AT=*) start="${pair#*=}" ;;
        esac
    done
    env -i "HOME=$chain11_root/home" "PATH=$PATH" "CHAIN12_JOB_STARTED_AT=$start" "$@" \
        "$BASH" "$chain11_root/chain12-case.sh" "$chain12_func" \
        "$dir/err.txt" "$dir/stdout.txt" >"$dir/out.txt" 2>&1 || true
}
chain12_expect() {
    local name="$1" want="$2" dir
    shift 2
    chain12_case "$name" "$@"
    dir="$chain11_root/chain12/$name"
    [ "$(cat "$dir/out.txt")" = "$want" ] ||
        pin_failed "chain-run.sh: thinking $name gives '$(cat "$dir/out.txt")' not '$want'"
    [ ! -s "$dir/err.txt" ] || pin_failed "chain-run.sh: thinking $name prints on standard error"
    [ ! -s "$dir/stdout.txt" ] || pin_failed "chain-run.sh: thinking $name prints on standard output"
}
chain12_refused() {
    local name="$1" line="$2" dir
    shift 2
    chain12_case "$name" "$@"
    dir="$chain11_root/chain12/$name"
    [ "$(cut -d'|' -f1 "$dir/out.txt")" = "rc=2" ] ||
        pin_failed "chain-run.sh: thinking $name accepted: $(cat "$dir/out.txt")"
    [ "$(wc -l <"$dir/err.txt" | tr -d ' ')" = 1 ] ||
        pin_failed "chain-run.sh: thinking $name does not print exactly one line: $(cat "$dir/err.txt")"
    [ "$(cat "$dir/err.txt")" = "$line" ] ||
        pin_failed "chain-run.sh: thinking $name refused for another reason: $(cat "$dir/err.txt")"
    [ ! -s "$dir/stdout.txt" ] ||
        pin_failed "chain-run.sh: thinking $name prints on standard output when refused"
}
chain12_expect off 'rc=0|profile=0|effort=default|json=auto|max_model_len=16384|call=300|rewrite=540|planner=900|vllm_count=0|vllm=|model_count=0|model=|hard=2580|control=0|start=1000000'
chain12_expect on 'rc=0|profile=1|effort=default|json=auto|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=2|vllm=--reasoning-parser|qwen3|model_count=3|model=--thinking|--max-tokens|16384|hard=2580|control=0|start=1000000' STACK_CHAIN_THINKING=1
chain12_expect on_control 'rc=0|profile=1|effort=default|json=auto|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=2|vllm=--reasoning-parser|qwen3|model_count=3|model=--thinking|--max-tokens|16384|hard=2580|control=1|start=1000000' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_CONTROL=1
[ "$(cut -d'|' -f2-13 "$chain11_root/chain12/on/out.txt")" = \
    "$(cut -d'|' -f2-13 "$chain11_root/chain12/on_control/out.txt")" ] ||
    pin_failed "chain-run.sh: the control changes more than enable_thinking and the log word"
chain12_expect on_control_memory 'rc=0|profile=1|effort=default|json=auto|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=2|vllm=--reasoning-parser|qwen3|model_count=3|model=--thinking|--max-tokens|16384|hard=2580|control=1|start=1000000' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_CONTROL=1 STACK_CHAIN_MEMORY=1 STACK_CHAIN_MEMORY_PACK=/pool STACK_CHAIN_MEMORY_COUNT=1 STACK_CHAIN_MEMORY_SHA256=4d44b2c4221b8e1e415dc795fc216d81833c4bd7e623475ef19a66545eafb453 STACK_CHAIN_MEMORY_EXPECTED=/expected.json STACK_CHAIN_MEMORY_SAME_STRUCTURE=1 STACK_CHAIN_MEMORY_STRICT=1
chain12_expect on_effort 'rc=0|profile=1|effort=medium|json=auto|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=4|vllm=--reasoning-parser|qwen3|--default-chat-template-kwargs|{"reasoning_effort": "medium"}|model_count=3|model=--thinking|--max-tokens|16384|hard=2580|control=0|start=1000000' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_EFFORT=medium
chain12_expect on_json 'rc=0|profile=1|effort=default|json=compact|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=4|vllm=--reasoning-parser|qwen3|--structured-outputs-config|{"backend": "xgrammar", "disable_any_whitespace": true}|model_count=3|model=--thinking|--max-tokens|16384|hard=2580|control=0|start=1000000' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_JSON=compact
chain12_expect on_both 'rc=0|profile=1|effort=medium|json=compact|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=6|vllm=--reasoning-parser|qwen3|--default-chat-template-kwargs|{"reasoning_effort": "medium"}|--structured-outputs-config|{"backend": "xgrammar", "disable_any_whitespace": true}|model_count=3|model=--thinking|--max-tokens|16384|hard=2580|control=0|start=1000000' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_EFFORT=medium STACK_CHAIN_THINKING_JSON=compact
chain12_expect hard_36000 'rc=0|profile=1|effort=default|json=auto|max_model_len=32768|call=1200|rewrite=2400|planner=3700|vllm_count=2|vllm=--reasoning-parser|qwen3|model_count=3|model=--thinking|--max-tokens|16384|hard=36000|control=0|start=1000000' STACK_CHAIN_THINKING=1 STACK_CHAIN_HARD_STOP_SECONDS=36000
chain12_expect hard_9000 'rc=0|profile=0|effort=default|json=auto|max_model_len=16384|call=300|rewrite=540|planner=900|vllm_count=0|vllm=|model_count=0|model=|hard=9000|control=0|start=1000000' STACK_CHAIN_HARD_STOP_SECONDS=9000
chain12_refused thinking_zero 'chain-run: STACK_CHAIN_THINKING must be 1' STACK_CHAIN_THINKING=0
chain12_refused thinking_text 'chain-run: STACK_CHAIN_THINKING must be 1' STACK_CHAIN_THINKING=yes
chain12_refused thinking_newline 'chain-run: STACK_CHAIN_THINKING must be 1' STACK_CHAIN_THINKING=1$'\n'x
chain12_refused with_text_node 'chain-run: STACK_CHAIN_THINKING cannot be combined with STACK_CHAIN_TEXT_NODE' STACK_CHAIN_THINKING=1 STACK_CHAIN_TEXT_NODE=1
chain12_refused effort_without 'chain-run: STACK_CHAIN_THINKING_EFFORT requires STACK_CHAIN_THINKING=1' STACK_CHAIN_THINKING_EFFORT=medium
chain12_refused json_without 'chain-run: STACK_CHAIN_THINKING_JSON requires STACK_CHAIN_THINKING=1' STACK_CHAIN_THINKING_JSON=compact
chain12_refused effort_bad 'chain-run: STACK_CHAIN_THINKING_EFFORT must be medium' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_EFFORT=high
chain12_refused json_bad 'chain-run: STACK_CHAIN_THINKING_JSON must be compact' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_JSON=full
chain12_refused control_bad 'chain-run: STACK_CHAIN_THINKING_CONTROL must be 1' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_CONTROL=0
chain12_refused control_newline 'chain-run: STACK_CHAIN_THINKING_CONTROL must be 1' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_CONTROL=1$'\n'x
chain12_refused control_without 'chain-run: STACK_CHAIN_THINKING_CONTROL requires STACK_CHAIN_THINKING=1' STACK_CHAIN_THINKING_CONTROL=1
chain12_refused effort_nocasematch 'chain-run: STACK_CHAIN_THINKING_EFFORT must be medium' CHAIN12_NOCASEMATCH=1 STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_EFFORT=MEDIUM
chain12_refused json_nocasematch 'chain-run: STACK_CHAIN_THINKING_JSON must be compact' CHAIN12_NOCASEMATCH=1 STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_JSON=COMPACT
chain12_refused effort_newline 'chain-run: STACK_CHAIN_THINKING_EFFORT must be medium' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_EFFORT=medium$'\n'x
chain12_refused json_newline 'chain-run: STACK_CHAIN_THINKING_JSON must be compact' STACK_CHAIN_THINKING=1 STACK_CHAIN_THINKING_JSON=compact$'\n'x
chain12_refused hard_stop_abc 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to 36000' STACK_CHAIN_THINKING=1 STACK_CHAIN_HARD_STOP_SECONDS=abc
chain12_refused hard_stop_36001 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to 36000' STACK_CHAIN_THINKING=1 STACK_CHAIN_HARD_STOP_SECONDS=36001
chain12_expect padded_start 'rc=0|profile=0|effort=default|json=auto|max_model_len=16384|call=300|rewrite=540|planner=900|vllm_count=0|vllm=|model_count=0|model=|hard=2580|control=0|start=1700000000' CHAIN12_JOB_STARTED_AT=01700000000
chain12_refused oversized_start 'chain-run: STACK_JOB_STARTED_AT must be an integer number of epoch seconds when STACK_CHAIN_HARD_STOP_SECONDS is set' CHAIN12_JOB_STARTED_AT=18446744073709551616
chain12_refused empty_start 'chain-run: STACK_JOB_STARTED_AT must be an integer number of epoch seconds when STACK_CHAIN_HARD_STOP_SECONDS is set' STACK_CHAIN_HARD_STOP_SECONDS=600 STACK_JOB_STARTED_AT=
chain12_refused hard_stop_9001 'chain-run: STACK_CHAIN_HARD_STOP_SECONDS must be an integer from 600 to 9000' STACK_CHAIN_HARD_STOP_SECONDS=9001
# The memory-on control carries both the memory options and the thinking ones.
cat >"$chain11_root/chain12-memory-args.sh" <<'SH'
#!/bin/bash
set -u
. "$1"
chain_dir="$2"
memory_ready=1
memory_args
SH
chain12_memory() {
    local out="$1" control="$2" vars=()
    [ -z "$control" ] || vars=("STACK_CHAIN_THINKING_CONTROL=$control")
    env -i "HOME=$chain11_root/home" "PATH=$PATH" "STACK_CHAIN_MEMORY=1" \
        "STACK_CHAIN_MEMORY_SAME_STRUCTURE=1" "STACK_CHAIN_THINKING=1" \
        ${vars[@]+"${vars[@]}"} "$BASH" \
        "$chain11_root/chain12-memory-args.sh" "$SCRIPT_DIR/chain-memory-lib.sh" \
        "$chain11_root/chain12/on_control_memory/chain" >"$out" 2>&1
}
chain12_memory "$chain11_root/memory-control-args.txt" 1
chain12_memory "$chain11_root/memory-profile-args.txt" ""
grep -qxF -- '--memory on --memory-store '"$chain11_root"'/chain12/on_control_memory/chain/memory/pool.sqlite' "$chain11_root/memory-control-args.txt" &&
    grep -qxF -- '--memory-same-structure' "$chain11_root/memory-control-args.txt" ||
    pin_failed "chain-memory-lib.sh: the memory-on control loses the memory options"
[ "$(cat "$chain11_root/memory-control-args.txt")" = "$(cat "$chain11_root/memory-profile-args.txt")" ] ||
    pin_failed "chain-memory-lib.sh: the control changes the memory options"
# 2400 + 1200 < 3700 is the profile's own sum.
chain12_on="$(cat "$chain11_root/chain12/on/out.txt")"
chain12_rewrite="$(printf '%s\n' "$chain12_on" | cut -d'|' -f7 | cut -d= -f2)"
chain12_call="$(printf '%s\n' "$chain12_on" | cut -d'|' -f6 | cut -d= -f2)"
chain12_planner="$(printf '%s\n' "$chain12_on" | cut -d'|' -f8 | cut -d= -f2)"
[ "$((chain12_rewrite + chain12_call))" -lt "$chain12_planner" ] ||
    pin_failed "chain-run.sh: rewrite start plus one call is not below the planner timeout"
# The profile's log line is one line, after the override lines, and exact.
chain12_log='CHAIN_THINKING enabled=$((1 - thinking_control)) effort=<default|medium> json=<auto|compact> max_model_len=32768 max_tokens=16384 call_deadline_seconds=1200 rewrite_start_limit_seconds=2400 planner_timeout_seconds=3700 reasoning_parser=qwen3'
[ "$(grep -cF 'CHAIN_THINKING enabled=$((1 - thinking_control)) effort=$thinking_effort json=$thinking_json_mode max_model_len=32768 max_tokens=16384 call_deadline_seconds=1200 rewrite_start_limit_seconds=2400 planner_timeout_seconds=3700 reasoning_parser=qwen3' "$chain12_run")" = 1 ] ||
    pin_failed "chain-run.sh: the thinking log line not logged exactly once"
[ "$(first_line_with 'CHAIN_THINKING enabled=' "$chain12_run")" -gt \
    "$(first_line_with 'CHAIN_GDN_PREFILL_BACKEND' "$chain12_run")" ] ||
    pin_failed "chain-run.sh: the thinking log line is not after the override lines"
# vLLM gets the profile arguments after the gdn ones, and the adapter only in
# the model pass.
[ "$(grep -c -- '--reasoning-parser qwen3' "$chain12_run")" = 1 ] ||
    pin_failed "chain-run.sh: --reasoning-parser not passed exactly once"
[ "$(grep -c -- '--default-chat-template-kwargs' "$chain12_run")" = 1 ] ||
    pin_failed "chain-run.sh: the effort argument not passed exactly once"
[ "$(grep -c -- '--structured-outputs-config' "$chain12_run")" = 1 ] ||
    pin_failed "chain-run.sh: the json argument not passed exactly once"
grep -Fq '${vllm_thinking_args[@]+"${vllm_thinking_args[@]}"} || return 1' "$chain12_run" ||
    pin_failed "chain-run.sh: the vLLM thinking arguments are not in the start"
[ "$(grep -c 'model_thinking_args' "$chain12_run")" = 3 ] ||
    pin_failed "chain-run.sh: the adapter thinking arguments not set and used once"
sed -n '/^run_model_pass() {$/,/^}$/p' "$chain12_run" | grep -Fq '${model_thinking_args[@]+"${model_thinking_args[@]}"} \' ||
    pin_failed "chain-run.sh: the adapter thinking arguments are not in the model pass"
chain12_pass="$(sed -n '/^run_model_pass() {$/,/^}$/p' "$chain12_run")"
[ "$(printf '%s\n' "$chain12_pass" | grep -nF '$(memory_args) \' | cut -d: -f1)" -lt \
    "$(printf '%s\n' "$chain12_pass" | grep -nF '${model_thinking_args[@]+"${model_thinking_args[@]}"} \' | cut -d: -f1)" ] &&
    [ "$(printf '%s\n' "$chain12_pass" | grep -nF '${model_thinking_args[@]+"${model_thinking_args[@]}"} \' | cut -d: -f1)" -lt \
    "$(printf '%s\n' "$chain12_pass" | grep -nF -- '--max-rewrites' | cut -d: -f1)" ] ||
    pin_failed "chain-run.sh: memory, thinking and rewrite arguments are not in one model-pass line"
if sed -n '/^if start_adapter "\$chain_dir\/plan-scripted.json"; then$/,/^else$/p' "$chain12_run" |
        grep -Fq 'model_thinking_args'; then
    pin_failed "chain-run.sh: the scripted adapter gets the thinking arguments"
fi
# The transport config of the profile: thinking true and the 1200 s deadlines.
chain12_transport() {
    local dir="$chain11_root/thinking-transport"
    mkdir -p "$dir/vllm"
    (
        set -u
        . "$chain11_root/write_transport_config.sh"
        chain_dir="$dir"
        vllm_port=1234
        model_alias="cp5105-test-model"
        model_revision="$chain11_rev"
        model_snapshot="$chain11_snapshot"
        call_deadline_seconds=1200
        thinking_profile=1
        thinking_control=0
        SLURM_JOB_ID=selftest
        write_transport_config
    ) >/dev/null 2>&1 || pin_failed "chain-run.sh: thinking write_transport_config failed"
    grep -Fq '"enable_thinking": true' "$dir/vllm/local-http.json" ||
        pin_failed "chain-run.sh: thinking transport does not enable thinking"
    grep -Fq '"socket_timeout_seconds": 1200.0' "$dir/vllm/local-http.json" &&
        grep -Fq '"total_deadline_seconds": 1200.0' "$dir/vllm/local-http.json" ||
        pin_failed "chain-run.sh: thinking transport does not take the 1200 s deadlines"
}
chain12_transport
chain12_transport_control() {
    local dir="$chain11_root/thinking-transport-control"
    mkdir -p "$dir/vllm"
    (
        set -u
        . "$chain11_root/write_transport_config.sh"
        chain_dir="$dir"
        vllm_port=1234
        model_alias="cp5105-test-model"
        model_revision="$chain11_rev"
        model_snapshot="$chain11_snapshot"
        call_deadline_seconds=1200
        thinking_profile=1
        thinking_control=1
        SLURM_JOB_ID=selftest
        write_transport_config
    ) >/dev/null 2>&1 || pin_failed "chain-run.sh: control write_transport_config failed"
    grep -Fq '"enable_thinking": false' "$dir/vllm/local-http.json" ||
        pin_failed "chain-run.sh: control transport does not disable thinking"
    grep -Fq '"socket_timeout_seconds": 1200.0' "$dir/vllm/local-http.json" &&
        grep -Fq '"total_deadline_seconds": 1200.0' "$dir/vllm/local-http.json" ||
        pin_failed "chain-run.sh: control transport does not keep the 1200 s deadlines"
    grep -Fq '"enable_thinking": true' "$chain11_root/thinking-transport/vllm/local-http.json" ||
        pin_failed "chain-run.sh: the profile transport lost enable_thinking true"
}
chain12_transport_control
# Everything but enable_thinking is identical between the profile and its control.
diff <(sed 's/"enable_thinking": true/"enable_thinking": X/' "$chain11_root/thinking-transport/vllm/local-http.json") \
    <(sed 's/"enable_thinking": false/"enable_thinking": X/' "$chain11_root/thinking-transport-control/vllm/local-http.json") \
    >/dev/null || pin_failed "chain-run.sh: the control transport differs beyond enable_thinking"
# The log line reads enabled=0 with the control and 1 without it, same words.
grep -Fq 'CHAIN_THINKING enabled=$((1 - thinking_control)) effort=$thinking_effort json=$thinking_json_mode' "$chain12_run" ||
    pin_failed "chain-run.sh: the log line does not use the control"
sed -n '/CHAIN_THINKING enabled=/p' "$chain12_run" >"$chain11_root/chain12-log-line.txt"
[ -s "$chain11_root/chain12-log-line.txt" ] || pin_failed "chain-run.sh: no thinking log line"
for chain12_control in 0 1; do
    cat >"$chain11_root/chain12-log-run.sh" <<SH
log() { printf 'LOG %s\n' "\$*"; }
thinking_control=$chain12_control
thinking_effort=default
thinking_json_mode=auto
SH
    sed 's/^[[:space:]]*log /log /' "$chain11_root/chain12-log-line.txt" >>"$chain11_root/chain12-log-run.sh"
    chain12_log_out="$("$BASH" "$chain11_root/chain12-log-run.sh")"
    case "$chain12_control" in
        0) want="LOG CHAIN_THINKING enabled=1 effort=default json=auto max_model_len=32768 max_tokens=16384 call_deadline_seconds=1200 rewrite_start_limit_seconds=2400 planner_timeout_seconds=3700 reasoning_parser=qwen3" ;;
        1) want="LOG CHAIN_THINKING enabled=0 effort=default json=auto max_model_len=32768 max_tokens=16384 call_deadline_seconds=1200 rewrite_start_limit_seconds=2400 planner_timeout_seconds=3700 reasoning_parser=qwen3" ;;
    esac
    [ "$chain12_log_out" = "$want" ] ||
        pin_failed "chain-run.sh: the log line with control $chain12_control is '$chain12_log_out'"
done
chain12_render_dir="$chain11_root/thinking-render"
mkdir -p "$chain12_render_dir/stack"
cp "$SCRIPT_DIR/chain-trajectory.yaml" "$chain12_render_dir/stack/chain-trajectory.yaml"
# The function is defined before its top-level call, and that call line is run.
chain12_definition_line="$(grep -n '^render_thinking_trajectory() {$' "$chain12_run" | cut -d: -f1)"
chain12_call_line="$(grep -nF '[ "$thinking_profile" != 1 ] || render_thinking_trajectory' "$chain12_run" | cut -d: -f1)"
[ -n "$chain12_definition_line" ] && [ -n "$chain12_call_line" ] &&
    [ "$chain12_definition_line" -lt "$chain12_call_line" ] ||
    pin_failed "chain-run.sh: render_thinking_trajectory is not defined before its call"
cat >"$chain11_root/chain12-render-call.sh" <<SH
set -u
set +e
SCRIPT_DIR="$chain12_render_dir/stack"
chain_dir="$chain12_render_dir/call-chain"
mkdir -p "\$chain_dir"
thinking_profile=1
SH
sed -n '/^render_thinking_trajectory() {$/,/^}$/p' "$chain12_run" >>"$chain11_root/chain12-render-call.sh"
grep -F '[ "$thinking_profile" != 1 ] || render_thinking_trajectory' "$chain12_run" >>"$chain11_root/chain12-render-call.sh"
chain12_render_rc=0
"$BASH" "$chain11_root/chain12-render-call.sh" >"$chain11_root/render-call.out" 2>"$chain11_root/render-call.err" || chain12_render_rc=$?
[ "$chain12_render_rc" = 0 ] || pin_failed "chain-run.sh: the top-level render call failed"
[ ! -s "$chain11_root/render-call.err" ] || pin_failed "chain-run.sh: the top-level render call prints on standard error"
[ -s "$chain12_render_dir/call-chain/chain-trajectory.thinking.yaml" ] ||
    pin_failed "chain-run.sh: the top-level render call did not write the rendered yaml"
# The yaml: the template keeps 900.0, the profile's rendered copy has 3700.0.
sed -n '/^render_thinking_trajectory() {$/,/^}$/p' "$chain12_run" >"$chain11_root/render-thinking.sh"
[ -s "$chain11_root/render-thinking.sh" ] || pin_failed "chain-run.sh: no render_thinking_trajectory"
chain12_render() {
    local stack="$1" chain="$2" out="$3" err="$4"
    (
        set +e
        set -u
        SCRIPT_DIR="$stack"
        chain_dir="$chain"
        . "$chain11_root/render-thinking.sh"
        render_thinking_trajectory
    ) >"$out" 2>"$err"
}
mkdir -p "$chain12_render_dir/chain"
chain12_render_rc=0
chain12_render "$chain12_render_dir/stack" "$chain12_render_dir/chain" \
    "$chain12_render_dir/out.txt" "$chain12_render_dir/err.txt" || chain12_render_rc=$?
[ "$chain12_render_rc" = 0 ] || pin_failed "chain-run.sh: rendering the one-line template failed"
grep -Fq '    timeout_sec: 3700.0' "$chain12_render_dir/chain/chain-trajectory.thinking.yaml" ||
    pin_failed "chain-run.sh: the rendered yaml does not have 3700.0"
grep -Fq '    timeout_sec: 900.0' "$chain12_render_dir/stack/chain-trajectory.yaml" ||
    pin_failed "chain-run.sh: the template yaml was changed"
[ ! -s "$chain12_render_dir/out.txt" ] || pin_failed "chain-run.sh: rendering prints on standard output"
[ ! -s "$chain12_render_dir/err.txt" ] || pin_failed "chain-run.sh: rendering prints on standard error"
# Not exactly one occurrence stops the run with one line.
mkdir -p "$chain12_render_dir/two"
printf '    timeout_sec: 900.0\n    timeout_sec: 900.0\n' >"$chain12_render_dir/two/chain-trajectory.yaml"
mkdir -p "$chain12_render_dir/two-chain"
chain12_render_rc=0
chain12_render "$chain12_render_dir/two" "$chain12_render_dir/two-chain" \
    "$chain12_render_dir/two-out.txt" "$chain12_render_dir/two-err.txt" || chain12_render_rc=$?
[ "$chain12_render_rc" = 1 ] || pin_failed "chain-run.sh: two timeout lines did not stop the rendering"
[ "$(wc -l <"$chain12_render_dir/two-err.txt" | tr -d ' ')" = 1 ] ||
    pin_failed "chain-run.sh: two timeout lines do not print exactly one line"
grep -Fq 'must hold exactly one timeout_sec: 900.0' "$chain12_render_dir/two-err.txt" ||
    pin_failed "chain-run.sh: two timeout lines print another line"
# An inline comment leaves the template valid but the substitution does nothing.
mkdir -p "$chain12_render_dir/inline"
printf '    timeout_sec: 900.0  # still 900
' >"$chain12_render_dir/inline/chain-trajectory.yaml"
mkdir -p "$chain12_render_dir/inline-chain"
chain12_render_rc=0
chain12_render "$chain12_render_dir/inline" "$chain12_render_dir/inline-chain" \
    "$chain12_render_dir/inline-out.txt" "$chain12_render_dir/inline-err.txt" || chain12_render_rc=$?
[ "$chain12_render_rc" = 1 ] || pin_failed "chain-run.sh: an inline comment did not stop the rendering"
[ "$(wc -l <"$chain12_render_dir/inline-err.txt" | tr -d ' ')" = 1 ] ||
    pin_failed "chain-run.sh: the inline-comment stop is not one line"
# A template whose real planner timeout is another value is not approved.
mkdir -p "$chain12_render_dir/wrong-field"
printf 'driver:\n  api:\n    timeout_sec: 600.0\ngoal: >-\n  text timeout_sec: 900.0\n' >"$chain12_render_dir/wrong-field/chain-trajectory.yaml"
mkdir -p "$chain12_render_dir/wrong-field-chain"
chain12_render_rc=0
chain12_render "$chain12_render_dir/wrong-field" "$chain12_render_dir/wrong-field-chain" \
    "$chain12_render_dir/wrong-field-out.txt" "$chain12_render_dir/wrong-field-err.txt" || chain12_render_rc=$?
[ "$chain12_render_rc" = 1 ] || pin_failed "chain-run.sh: a wrong planner timeout was approved"
[ "$(wc -l <"$chain12_render_dir/wrong-field-err.txt" | tr -d ' ')" = 1 ] ||
    pin_failed "chain-run.sh: the wrong-field stop is not one line"
# A timeout line moved to driver.output_location is not the api timeout.
mkdir -p "$chain12_render_dir/sibling"
printf 'driver:\n  api:\n    url: http://127.0.0.1:1\n  output_location:\n    timeout_sec: 900.0\n' >"$chain12_render_dir/sibling/chain-trajectory.yaml"
mkdir -p "$chain12_render_dir/sibling-chain"
chain12_render_rc=0
chain12_render "$chain12_render_dir/sibling" "$chain12_render_dir/sibling-chain" \
    "$chain12_render_dir/sibling-out.txt" "$chain12_render_dir/sibling-err.txt" || chain12_render_rc=$?
[ "$chain12_render_rc" = 1 ] || pin_failed "chain-run.sh: a sibling timeout was approved"
# The sbatch timeout: 4800 by default, 4800 to 40000 with the switch only.
sed -n '/^chain_run_timeout_variables() {$/,/^}$/p' "$SCRIPT_DIR/slurm-stack.sbatch" >"$chain11_root/sbatch-timeout.sh"
[ -s "$chain11_root/sbatch-timeout.sh" ] || pin_failed "slurm-stack.sbatch: no chain_run_timeout_variables"
cat >"$chain11_root/sbatch-timeout-case.sh" <<'SH'
#!/bin/bash
set -u
set +e
chain_run_timeout=4800
. "$1"
chain_run_timeout_variables >"$3" 2>"$2"
printf 'rc=%s|timeout=%s\n' "$?" "$chain_run_timeout"
SH
chain12_timeout() {
    local name="$1" dir
    shift
    dir="$chain11_root/timeout/$name"
    mkdir -p "$dir"
    env -i "HOME=$chain11_root/home" "PATH=$PATH" "$@" "$BASH" \
        "$chain11_root/sbatch-timeout-case.sh" "$chain11_root/sbatch-timeout.sh" \
        "$dir/err.txt" "$dir/stdout.txt" >"$dir/out.txt" 2>&1
}
chain12_timeout default
[ "$(cat "$chain11_root/timeout/default/out.txt")" = "rc=0|timeout=4800" ] ||
    pin_failed "slurm-stack.sbatch: the default timeout is not 4800"
chain12_timeout raised STACK_CHAIN_THINKING=1 STACK_CHAIN_RUN_TIMEOUT_SECONDS=28000
[ "$(cat "$chain11_root/timeout/raised/out.txt")" = "rc=0|timeout=28000" ] ||
    pin_failed "slurm-stack.sbatch: the thinking timeout is not taken"
chain12_timeout max STACK_CHAIN_THINKING=1 STACK_CHAIN_RUN_TIMEOUT_SECONDS=40000
[ "$(cat "$chain11_root/timeout/max/out.txt")" = "rc=0|timeout=40000" ] ||
    pin_failed "slurm-stack.sbatch: 40000 is not accepted"
for chain12_bad in "no_switch|STACK_CHAIN_RUN_TIMEOUT_SECONDS=4800" \
    "low|STACK_CHAIN_THINKING=1 STACK_CHAIN_RUN_TIMEOUT_SECONDS=4799" \
    "high|STACK_CHAIN_THINKING=1 STACK_CHAIN_RUN_TIMEOUT_SECONDS=40001" \
    "text|STACK_CHAIN_THINKING=1 STACK_CHAIN_RUN_TIMEOUT_SECONDS=abc" \
    "empty|STACK_CHAIN_THINKING=1 STACK_CHAIN_RUN_TIMEOUT_SECONDS="; do
    chain12_name="${chain12_bad%%|*}"
    chain12_vars="${chain12_bad#*|}"
    chain12_timeout "$chain12_name" $chain12_vars
    chain12_dir="$chain11_root/timeout/$chain12_name"
    [ "$(cat "$chain12_dir/out.txt")" = "rc=2|timeout=4800" ] ||
        pin_failed "slurm-stack.sbatch: timeout $chain12_name not refused: $(cat "$chain12_dir/out.txt")"
    [ "$(wc -l <"$chain12_dir/err.txt" | tr -d ' ')" = 1 ] ||
        pin_failed "slurm-stack.sbatch: timeout $chain12_name does not print one line"
done
grep -Fq 'chain_run_timeout_variables || exit 2' "$SCRIPT_DIR/slurm-stack.sbatch" ||
    pin_failed "slurm-stack.sbatch: the timeout value is not checked"
[ "$(grep -c 'timeout --signal=TERM --kill-after=180 "\$chain_run_timeout" bash "\$STACK_DIR/chain-run.sh"' "$SCRIPT_DIR/slurm-stack.sbatch")" = 1 ] ||
    pin_failed "slurm-stack.sbatch: chain-run.sh is not bounded by chain_run_timeout"

echo "STACK_SCRIPT_SELF_TEST_OK"
