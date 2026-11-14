# shellcheck shell=bash
# Release chain8: the text-node steps of chain-run.sh (RELEASE chain8, DESIGN.md
# A.3 and C). This file defines functions only. chain-run.sh sources it before
# its own variables exist and calls text_vars once they do, so nothing here may
# run or read a variable at load time. Every step is fail-soft: none exits the
# run or changes pipeline_rc, and a failed proxy stop never sets stop_failed.
# No function here prints a secret.

text_vars() {
    # Sets every chain8 variable; safe under set -u whether the switch is on or off.
    text_node="${STACK_CHAIN_TEXT_NODE:-0}"
    flowmesh_src="${STACK_FLOWMESH_SRC:-$HOME/src/FlowMesh}"
    proxy_port="${STACK_CHAIN_PROXY_PORT:-}"
    text_bearer_file="$STACK_RUNTIME_DIR/chain-text-bearer.token"
    proxy_ready_file="$STACK_RUNTIME_DIR/chain-text-proxy.ready"
    fallback_marker="$STACK_RUNTIME_DIR/flowmesh-tree-fallback"
    run_dir="$chain_dir"
    pass_tag=""
    text_ready=0
    text_skip_reason=""
    text_pass_a=0
    finals_a_skip=""
    pass_b_skip=""
    finals_b_skip=""
    finals_a_dir="$chain_dir/finals-a"
    passb_dir="$chain_dir/pass-b"
    finals_b_dir="$chain_dir/finals-b"
    windows_dir="$chain_dir/windows"
    text_args=()
    # Time limits of the sequence, counted from the job's start (DESIGN.md C).
    start_limit_finals_a=$((job_started_at + 2640))
    hard_stop_finals_a=$((job_started_at + 2760))
    hard_stop_own_a=$((job_started_at + 3000))
    start_limit_b=$((job_started_at + 3060))
    hard_stop_b=$((job_started_at + 3780))
    hard_stop_own_b1=$((job_started_at + 3900))
    start_limit_finals_b=$((job_started_at + 3960))
    hard_stop_finals_b=$((job_started_at + 4140))
    hard_stop_own_b2=$((job_started_at + 4380))
}

text_setup() {
    # Row 0: the proxy's bearer file, the plans of the three later passes and
    # the windows directory. A failure sets text_ready=0 with reason setup.
    local key="${FLOWMESH_API_KEY:-}" step=""
    case "$proxy_port" in
        ''|*[!0-9]*) step=port ;;
    esac
    # redact_copy refuses a secret file shorter than 32 characters, which would
    # break every archive copy, so a short key creates no file.
    if [ -z "$step" ] && [ "${#key}" -lt 32 ]; then
        step=bearer
    fi
    # The file gets its name only once it holds the whole key: a write that
    # fails partway leaves a .partial file that nothing reads, so a short
    # bearer file can never stop the archive copies either. The key reaches
    # the child through its environment, never through a command line.
    if [ -z "$step" ] && ! CHAIN8_BEARER="$key" python3 - "$text_bearer_file" <<'PY'
import os
import sys

target = sys.argv[1]
data = (os.environ.get("CHAIN8_BEARER", "") + "\n").encode("utf-8")
if len(data) < 33:
    sys.exit(1)
partial = target + ".partial"
try:
    with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
        handle.write(data)
    if os.path.getsize(partial) != len(data):
        sys.exit(1)
    os.replace(partial, target)
except OSError:
    sys.exit(1)
PY
    then
        step=bearer
    fi
    if [ -z "$step" ] && ! write_text_plans; then
        step=plans
    fi
    if [ -z "$step" ] && ! { mkdir -p "$windows_dir" && chmod 700 "$windows_dir"; }; then
        step=windows
    fi
    if [ -n "$step" ]; then
        log "CHAIN8_TEXT_SETUP_FAILED $step"
        text_ready=0
        [ -n "$text_skip_reason" ] || text_skip_reason=setup
        return 1
    fi
    log "CHAIN8_TEXT_SETUP_OK"
    if [ -e "$fallback_marker" ]; then
        text_ready=0
        [ -n "$text_skip_reason" ] || text_skip_reason=fallback
    else
        text_ready=1
    fi
    return 0
}

write_text_plans() {
    # finals-a and finals-b get the four scripted finals, pass-b the model
    # trajectories of chain7 (plan-model.json of phase 0); each directory gets
    # its run plan and a run state with every trajectory not_started.
    python3 - "$chain_dir" "$SCRIPT_DIR" <<'PY'
import json
import os
import sys

chain_dir, script_dir = sys.argv[1:]
shorts = ["f1-news-lite", "f2-single-aapl", "f2-pair-aapl-nvda", "f3-income-news-lite"]
finals = [{"id": "final-%s" % short, "case_id": "dev-v02-%s" % short, "seed": 0,
           "mode": "scripted", "replies": "%s/chain-finals/%s.json" % (script_dir, short)}
          for short in shorts]
with open(os.path.join(chain_dir, "plan-model.json"), encoding="utf-8") as handle:
    model = json.load(handle)["trajectories"]


def write(name, plan_name, items):
    directory = os.path.join(chain_dir, name)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    for file_name in (plan_name, "run-plan.json"):
        with open(os.path.join(directory, file_name), "w", encoding="utf-8") as handle:
            json.dump({"trajectories": items}, handle, indent=2)
    with open(os.path.join(directory, "run-state.json"), "w", encoding="utf-8") as handle:
        json.dump({item["id"]: {"state": "not_started"} for item in items},
                  handle, indent=2, sort_keys=True)


write("finals-a", "plan-finals.json", finals)
write("pass-b", "plan-model.json", model)
write("finals-b", "plan-finals.json", finals)
PY
}

set_text_args() {
    # Usage: set_text_args view | set_text_args engine PASS_NAME. The only
    # writer of the adapter's text flags (DESIGN.md B.1).
    case "$1" in
        view)
            text_args=(--text-mode view --text-model "$model_alias") ;;
        engine)
            text_args=(--text-mode engine --text-model "$model_alias"
                --text-url-base "http://127.0.0.1:$proxy_port/r/$2") ;;
        *)
            text_args=()
            return 1 ;;
    esac
}

mark_offset() {
    # Usage: mark_offset NAME; appends the sizes of vllm.log and lumilake.log
    # and the time to windows/offsets.jsonl.
    python3 - "$windows_dir/offsets.jsonl" "$1" "$chain_dir/vllm/vllm.log" \
        "$STACK_ROOT/logs/lumilake.log" <<'PY' || { log "could not record mark $1"; return 1; }
import json
import os
import sys
import time

out, name, vllm_log, lumilake_log = sys.argv[1:]


def size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


line = json.dumps({"name": name, "vllm_bytes": size(vllm_log),
                   "lumilake_bytes": size(lumilake_log),
                   "epoch_ms": int(time.time() * 1000)})
try:
    with open(out, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
except OSError:
    sys.exit(1)
PY
}

cut_window() {
    # Usage: cut_window FROM TO SPAN; copies the bytes of vllm.log between two
    # marks into windows/vllm-SPAN.log. The file appears only when the cut
    # worked, so close_pass can tell a failed cut from an empty span.
    python3 - "$windows_dir/offsets.jsonl" "$1" "$2" "$chain_dir/vllm/vllm.log" \
        "$windows_dir/vllm-$3.log" <<'PY' || { log "CHAIN8_WINDOW_FAILED $3"; return 1; }
import json
import os
import sys

offsets, start_name, end_name, source, target = sys.argv[1:]
marks = {}
try:
    with open(offsets, encoding="utf-8") as handle:
        for raw in handle:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("vllm_bytes"), int):
                marks[entry.get("name")] = entry["vllm_bytes"]
except OSError:
    sys.exit(1)
if start_name not in marks or end_name not in marks:
    sys.exit(1)
start, end = marks[start_name], marks[end_name]
try:
    total = os.path.getsize(source)
except OSError:
    sys.exit(1)
if not 0 <= start <= end <= total:
    sys.exit(1)
with open(source, "rb") as handle:
    handle.seek(start)
    data = handle.read(end - start)
if len(data) != end - start:
    sys.exit(1)
partial = target + ".partial"
with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
    handle.write(data)
os.replace(partial, target)
PY
}

text_preflight() {
    # Row 4: records which FlowMesh tree runs and whether the fork's renderer
    # imports; sends nothing and never gates. The only writer of
    # text-preflight.json is chain-own-step.py --preflight.
    local expected observed="" fallback=0 origins
    expected="$(readlink -f "$flowmesh_src" 2>/dev/null)" || expected=""
    [ -n "$expected" ] || expected="$flowmesh_src"
    if read_process_record flowmesh; then
        observed="$(readlink -f "/proc/$STACK_RECORD_PID/cwd" 2>/dev/null)" || observed=""
    fi
    [ ! -e "$fallback_marker" ] || fallback=1
    origins="$(grep -c '^export LUMILAKE_API_TRUSTED_ORIGINS=' \
        "$STACK_RUNTIME_DIR/service-env/lumilake.env" 2>/dev/null)"
    case "$origins" in ''|*[!0-9]*) origins=0 ;; esac
    env -i "HOME=$HOME" "PATH=$PATH" "LANG=${LANG:-C.UTF-8}" "LC_ALL=${LC_ALL:-C.UTF-8}" PYTHONDONTWRITEBYTECODE=1 \
        "$chain_python" -I "$SCRIPT_DIR/chain-own-step.py" --preflight \
        --out "$chain_dir/text-preflight.json" --fork-src "$flowmesh_src/src" \
        --expected-tree "$expected" --observed-tree "$observed" --fallback "$fallback" \
        --trusted-origins-count "$origins" || true
    log "CHAIN8_TEXT_PREFLIGHT $(python3 - "$chain_dir/text-preflight.json" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    data = {}
if not isinstance(data, dict):
    data = {}
versions = data.get("versions") if isinstance(data.get("versions"), dict) else {}
tabulate = versions.get("tabulate") or "missing"
print("ok=%d tree_match=%d tabulate=%s" % (
    1 if data.get("ok") is True else 0, 1 if data.get("tree_match") is True else 0,
    "".join(ch for ch in str(tabulate) if ch.isprintable() and not ch.isspace()) or "missing"))
PY
)"
    return 0
}

start_text_proxy() {
    # Row 4: starts the recording proxy and waits up to 30 s for its ready file.
    local tries
    mkdir -p "$chain_dir/text-proxy" && chmod 700 "$chain_dir/text-proxy" || {
        log "CHAIN8_PROXY_NOT_READY"; return 1; }
    write_env_file chain-text-proxy "PATH=$PATH" "HOME=$HOME" \
        "LANG=${LANG:-C.UTF-8}" "LC_ALL=${LC_ALL:-C.UTF-8}" "PYTHONDONTWRITEBYTECODE=1"
    if ! start_clean_service chain-text-proxy "$chain_dir/text-proxy/proxy.log" "$SERVICE_ENV_FILE" "$STACK_ROOT" \
        "$chain_python" -I "$SCRIPT_DIR/chain-text-proxy.py" --listen-port "$proxy_port" --upstream-port "$vllm_port" \
        --upstream-key-file "$vllm_key_file" --bearer-file "$text_bearer_file" --record-dir "$chain_dir/text-proxy" \
        --ready-file "$proxy_ready_file" --upstream-timeout 170 --max-body-bytes 4194304; then
        log "CHAIN8_PROXY_NOT_READY"
        return 1
    fi
    for tries in $(seq 1 60); do
        if proxy_alive; then
            log "CHAIN8_PROXY_READY port=$proxy_port"
            return 0
        fi
        tracked_process_alive chain-text-proxy || break
        sleep 0.5
    done
    log "CHAIN8_PROXY_NOT_READY"
    return 1
}

stop_text_proxy() {
    # A failed stop is logged only; it never sets stop_failed (DESIGN.md C row 14).
    [ "${text_node:-0}" = 1 ] || return 0
    stop_tracked_service chain-text-proxy 20 || log "CHAIN8_PROXY_STOP_FAILED"
    return 0
}

proxy_alive() {
    # True only while our proxy runs and its ready file names our port, so the
    # bearer never reaches another listener on that port.
    local port=""
    case "$proxy_port" in ''|*[!0-9]*) return 1 ;; esac
    tracked_process_alive chain-text-proxy || return 1
    [ -r "$proxy_ready_file" ] || return 1
    port="$(cat "$proxy_ready_file" 2>/dev/null)" || return 1
    [ "$port" = "$proxy_port" ]
}

run_finals() {
    # Usage: run_finals PASS_NAME PASS_DIR CAP; the four scripted finals, each
    # with deadline min(now + 300, CAP), on their own adapter.
    local pass="$1" dir="$2" cap="$3" ids id now deadline
    ids="$(python3 - "$dir/plan-finals.json" <<'PY'
import json
import sys

print(" ".join(item["id"] for item in json.load(open(sys.argv[1], encoding="utf-8"))["trajectories"]))
PY
)" || { log "could not read the plan of $pass"; return 1; }
    if start_adapter "$dir/plan-finals.json" ${text_args[@]+"${text_args[@]}"}; then
        for id in $ids; do
            now="$(date +%s)"
            if [ "$now" -ge "$cap" ]; then
                log "$pass time used up; $id and the rest stay not_started"
                break
            fi
            deadline=$((now + 300))
            [ "$deadline" -le "$cap" ] || deadline="$cap"
            run_trajectory "$id" "$deadline" || true
            archive_copy
        done
    else
        log "adapter did not start for $pass"
    fi
    stop_adapter
}

run_own_step() {
    # Usage: run_own_step PASS_NAME PASS_DIR DEADLINE; our own text request for
    # every final of one pass, sent through the proxy (DESIGN.md B.6).
    if ! proxy_alive; then
        log "CHAIN8_OWN_STEP_SKIPPED proxy pass=$1"
        return 0
    fi
    local rc=0
    env -i "HOME=$HOME" "PATH=$PATH" "LANG=${LANG:-C.UTF-8}" "LC_ALL=${LC_ALL:-C.UTF-8}" PYTHONDONTWRITEBYTECODE=1 \
        "$chain_python" -I "$SCRIPT_DIR/chain-own-step.py" --pass-name "$1" --pass-dir "$2" \
        --fork-src "$flowmesh_src/src" --proxy-port "$proxy_port" --bearer-file "$text_bearer_file" \
        --deadline-epoch "$3" >"$2/own-step.log" 2>&1 || rc=$?
    local counts=""
    if [ -f "$2/own-step/run.json" ]; then
        # The marker line of F carries four integers; a run.json without them
        # gives a plain line instead of a marker in another format.
        counts="$(python3 - "$2/own-step/run.json" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
values = []
for key in ("sent", "no_text_node", "not_sent", "failed"):
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        sys.exit(1)
    values.append(value)
print("sent=%d no_text_node=%d not_sent=%d failed=%d" % tuple(values))
PY
)" || counts=""
    fi
    if [ -n "$counts" ]; then
        log "CHAIN8_OWN_STEP pass=$1 $counts"
    elif [ -f "$2/own-step/run.json" ]; then
        log "own step of $1 wrote an unreadable own-step/run.json (exit $rc); see $2/own-step.log"
    else
        log "own step of $1 wrote no own-step/run.json (exit $rc); see $2/own-step.log"
    fi
    return 0
}

close_pass() {
    # Usage: close_pass PASS_NAME PASS_DIR SPAN; the pass's Lumilake window and
    # its summary over its own vLLM window (DESIGN.md C rows 8 and 13).
    local pass="$1" dir="$2" span="$3" from to vllm_args
    case "$span" in
        pass-a) from=""; to=pass-a-end ;;
        finals-a) from=pass-a-end; to=finals-a-end ;;
        pass-b) from=pass-b-start; to=pass-b-end ;;
        finals-b) from=own-b1-end; to=finals-b-end ;;
        *) log "unknown span $span"; return 1 ;;
    esac
    # pass-a's Lumilake window starts at chain7's start offset; the others at a mark.
    python3 - "$windows_dir/offsets.jsonl" "$from" "$to" "$chain_dir/lumilake-log-start-offset" \
        "$STACK_ROOT/logs/lumilake.log" "$dir/lumilake-window.log" <<'PY' || log "no Lumilake window for $pass"
import json
import os
import sys

offsets, start_name, end_name, start_file, source, target = sys.argv[1:]
marks = {}
try:
    with open(offsets, encoding="utf-8") as handle:
        for raw in handle:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("lumilake_bytes"), int):
                marks[entry.get("name")] = entry["lumilake_bytes"]
except OSError:
    pass
if start_name:
    start = marks.get(start_name)
else:
    try:
        text = open(start_file, encoding="utf-8").read().strip()
        start = int(text) if text.isdigit() else 0
    except OSError:
        start = 0
end = marks.get(end_name)
try:
    total = os.path.getsize(source)
except OSError:
    sys.exit(1)
if start is None or end is None or not 0 <= start <= end <= total:
    sys.exit(1)
with open(source, "rb") as handle:
    handle.seek(start)
    data = handle.read(end - start)
with open(target, "wb") as handle:
    handle.write(data)
PY
    if [ -f "$windows_dir/vllm-$span.log" ]; then
        vllm_args=(--vllm-log "$windows_dir/vllm-$span.log")
    elif [ "$span" = pass-a ]; then
        # At arm A's close the whole log holds pass-a's planner lines only.
        vllm_args=(--vllm-log "$chain_dir/vllm/vllm.log")
    else
        vllm_args=(--vllm-log "$chain_dir/vllm/vllm.log" --vllm-pairing not-decidable)
    fi
    "$chain_python" "$SCRIPT_DIR/chain-summary.py" "$dir" "${vllm_args[@]}" \
        --json "$dir/summary.json" >"$dir/summary.txt" 2>&1 || log "summary of $pass exited non-zero"
    # Only pass-a's summary goes to the job's output, as chain7's did.
    [ "$pass" != pass-a ] || cat "$dir/summary.txt"
    return 0
}

close_arm_a() {
    # Row 8: windows and summaries of arm A, then its manifest and an archive
    # copy. Nothing later writes a file the manifest lists.
    local count
    cut_window pass-a-start pass-a-end pass-a
    cut_window pass-a-end finals-a-end finals-a
    cut_window finals-a-end own-a-end own-a
    close_pass pass-a "$chain_dir" pass-a
    close_pass finals-a "$finals_a_dir" finals-a
    [ -n "$finals_a_skip" ] || log "CHAIN8_FINALS_A_CLOSED"
    count="$(write_arm_a_manifest)" || count=0
    case "$count" in ''|*[!0-9]*) count=0 ;; esac
    archive_copy
    log "CHAIN8_ARM_A_CLOSED files=$count"
    return 0
}

close_arm_b() {
    # Row 13: windows and summaries of arm B, then an archive copy.
    cut_window pass-b-start pass-b-end pass-b
    cut_window pass-b-end own-b1-end own-b1
    cut_window own-b1-end finals-b-end finals-b
    cut_window finals-b-end own-b2-end own-b2
    close_pass pass-b "$passb_dir" pass-b
    close_pass finals-b "$finals_b_dir" finals-b
    archive_copy
    [ -n "$pass_b_skip" ] || log "CHAIN8_PASS_B_CLOSED"
    [ -n "$finals_b_skip" ] || log "CHAIN8_FINALS_B_CLOSED"
    return 0
}

write_arm_a_manifest() {
    # sha256 of every file arm A wrote, and of the vLLM log's prefix; prints
    # the number of files (DESIGN.md B.7).
    python3 - "$chain_dir" <<'PY'
import hashlib
import json
import os
import sys

root = sys.argv[1]
SKIP_DIRS = ("pass-b/", "finals-b/", "windows/")
SKIP_FILES = {"text-proxy/proxy.log", "vllm/vllm.log", "secret-scan.json", "arm-a-manifest.json"}


def digest(path):
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


files = {}
for current, dirs, names in os.walk(root):
    dirs.sort()
    for name in sorted(names):
        path = os.path.join(current, name)
        relative = os.path.relpath(path, root).replace(os.sep, "/")
        if relative.startswith(SKIP_DIRS) or relative in SKIP_FILES:
            continue
        if "/" not in relative and relative.startswith("text-summary."):
            continue
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        files[relative] = digest(path)
vllm_log = os.path.join(root, "vllm", "vllm.log")
prefix = {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()}
if os.path.isfile(vllm_log):
    with open(vllm_log, "rb") as handle:
        data = handle.read()
    prefix = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
manifest = {"version": "chain8-arm-a-manifest/v1", "files": files, "vllm_log_prefix": prefix}
target = os.path.join(root, "arm-a-manifest.json")
partial = target + ".partial"
with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, indent=2, sort_keys=True)
os.replace(partial, target)
print(len(files))
PY
}

secret_scan() {
    # EXIT trap, before the in-place redaction: counts of the three secrets in
    # every file under logs/. Prints and stores counts only, never a value.
    [ "${text_node:-0}" = 1 ] || return 0
    local line
    line="$(python3 - "$STACK_ROOT/logs" "$chain_dir/secret-scan.json" \
        "$text_bearer_file" "$vllm_key_file" "$adapter_token_file" <<'PY'
import json
import os
import sys

logs, out = sys.argv[1:3]
names = ("text_bearer", "vllm_key", "adapter_token")
secrets = {}
for name, path in zip(names, sys.argv[3:6]):
    try:
        value = open(path, encoding="utf-8").read().strip().encode("utf-8")
    except OSError:
        value = b""
    if value:
        secrets[name] = value
files = {}
unreadable = []
totals = {name: 0 for name in names}
out_real = os.path.realpath(out)
for current, dirs, file_names in os.walk(logs):
    dirs.sort()
    for file_name in sorted(file_names):
        path = os.path.join(current, file_name)
        if os.path.realpath(path) == out_real or os.path.islink(path):
            continue
        relative = os.path.relpath(path, logs).replace(os.sep, "/")
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            unreadable.append(relative)
            continue
        counts = {name: (data.count(secrets[name]) if name in secrets else 0) for name in names}
        if any(counts.values()):
            files[relative] = counts
            for name in names:
                totals[name] += counts[name]
report = {"files": files, "totals": totals, "unreadable": unreadable}
partial = out + ".partial"
with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
    json.dump(report, handle, indent=2, sort_keys=True)
os.replace(partial, out)
print("text_bearer=%d vllm_key=%d adapter_token=%d" % (
    totals["text_bearer"], totals["vllm_key"], totals["adapter_token"]))
PY
)" || line=""
    # The marker line of F carries three counts; a failed scan gives a plain line.
    if [ -n "$line" ]; then
        log "CHAIN8_SECRET_SCAN $line"
    else
        log "secret scan failed; no counts"
    fi
    return 0
}
