# shellcheck shell=bash
# Release chain9: the memory steps of chain-run.sh (release-chain9 DESIGN.md
# I.10). This file defines functions only; chain-run.sh sources it right after
# chain-text-lib.sh, so nothing here may run or read a variable at load time.
# The switch is STACK_CHAIN_MEMORY=1; any other value, or none, is off, and
# then every function returns at once without a file, a line or a command.
# Every step is fail-soft: no function exits the run, changes pipeline_rc or
# stop_failed, or writes outside $chain_dir/memory; a failure is a marker line.
# No function here prints a secret. Every variable a function sets for itself
# is local; the one shared variable is memory_ready (1 only after a pool build
# whose record was read).

memory_setup() {
    # Before the model phase's adapter starts (after the scripted trajectory's
    # verdict): build the pool store from the staged demonstrations with
    # chain-memory.py build-pool under timeout 120. memory_ready=1 and
    # CHAIN9_MEMORY_SETUP_OK only when the build exits 0 and its record says so;
    # else CHAIN9_MEMORY_SKIPPED <reason> and the model phase runs without memory.
    local pack="$SCRIPT_DIR/chain-memory-pack" dir="$chain_dir/memory" store rc reason="" summary=""
    store="$dir/pool.sqlite"
    memory_ready=0
    [ "${STACK_CHAIN_MEMORY:-}" = 1 ] || return 0
    if [ "${text_node:-0}" = 1 ]; then
        reason=text_node
    elif [ ! -f "$pack/demonstrations.json" ] || [ ! -f "$pack/FREEZE.txt" ]; then
        reason=no_pack
    elif ! { mkdir -p "$dir" && chmod 700 "$dir"; }; then
        reason=no_dir
    else
        # memory_args hands the store's path to the adapter unquoted.
        case "$store" in
            *[[:space:]]*|*[\*\?\[]*) reason=unsafe_path ;;
        esac
    fi
    if [ -z "$reason" ]; then
        timeout 120 "$chain_python" "$SCRIPT_DIR/chain-memory.py" build-pool \
            --agent-src "$chain_src/src" --pack-dir "$chain_pack" \
            --demonstrations "$pack/demonstrations.json" --freeze "$pack/FREEZE.txt" \
            --store "$store" --record "$dir/pool.json" >>"$dir/build-pool.log" 2>&1
        rc=$?
        case "$rc" in
            0)
                if [ ! -f "$store" ]; then
                    reason=record_unreadable
                elif ! summary="$(python3 -c 'import json, re, sys
try:
    record = json.load(open(sys.argv[1], encoding="utf-8"))
    demos, content = record["demos"], record["content_sha256"]
    good = (record.get("ok") is True and type(demos) is int and demos > 0
            and isinstance(content, str) and re.match("^[0-9a-f]{64}$", content) is not None)
except Exception:
    good = False
if not good:
    sys.exit(1)
print("demos=%d content_sha256=%s" % (demos, content))' "$dir/pool.json" 2>/dev/null)" || [ -z "$summary" ]; then
                    reason=record_unreadable
                fi ;;
            124) reason=build_timeout ;;
            *) reason="build_failed rc=$rc" ;;
        esac
        # A store the build left behind is never read: it gets another name.
        if [ -n "$reason" ] && [ -e "$store" ] && [ ! -e "$store.failed" ]; then
            python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' \
                "$store" "$store.failed" >/dev/null 2>&1 || true
        fi
    fi
    if [ -n "$reason" ]; then
        log "CHAIN9_MEMORY_SKIPPED $reason"
        return 0
    fi
    memory_ready=1
    log "CHAIN9_MEMORY_SETUP_OK $summary"
    return 0
}

memory_args() {
    # The model phase's two adapter options, or nothing. chain-run.sh puts the
    # output unquoted on the adapter's command line, so it prints nothing else.
    [ "${STACK_CHAIN_MEMORY:-}" = 1 ] || return 0
    [ "${memory_ready:-0}" = 1 ] || return 0
    printf '%s\n' "--memory on --memory-store $chain_dir/memory/pool.sqlite"
}

memory_archive() {
    # After the model trajectories (vLLM was ready) and before the summary,
    # also when memory was skipped (the episodes then say arm off): one episode
    # per model trajectory from the adapter's records, with chain-memory.py
    # archive under timeout 120, into an episodes store of its own (never the
    # pool). Not with the text node: the two are never combined.
    local dir="$chain_dir/memory" arm=off rc line
    [ "${STACK_CHAIN_MEMORY:-}" = 1 ] || return 0
    [ "${text_node:-0}" != 1 ] || return 0
    [ "${memory_ready:-0}" != 1 ] || arm=on
    if ! { mkdir -p "$dir" && chmod 700 "$dir"; }; then
        log "CHAIN9_MEMORY_ARCHIVE_FAILED no_dir"
        return 0
    fi
    timeout 120 "$chain_python" "$SCRIPT_DIR/chain-memory.py" archive \
        --agent-src "$chain_src/src" --arm "$arm" --run-dir "$chain_dir" --pack-dir "$chain_pack" \
        --store "$dir/episodes.sqlite" --export "$dir/episodes.json" --record "$dir/archive.json" \
        --run-label "job-${SLURM_JOB_ID:-0}" >>"$dir/archive.log" 2>&1
    rc=$?
    if [ "$rc" = 124 ]; then
        log "CHAIN9_MEMORY_ARCHIVE_FAILED timeout rc=$rc"
        return 0
    fi
    # Exit 0 with the counts; exit 3 with the record's reason (nothing was
    # archived); exit 1 when the record cannot be read.
    line="$(python3 -c 'import json, re, sys
try:
    record = json.load(open(sys.argv[1], encoding="utf-8"))
    reason = record.get("reason")
    episodes, skipped = record.get("store_episodes"), record.get("skipped")
except Exception:
    sys.exit(1)
if record.get("version") != "chain9-archive/v1":
    sys.exit(1)
if reason:
    print(re.sub("[^A-Za-z0-9_:.-]", "_", str(reason).split()[0])[:64])
    sys.exit(3)
if type(episodes) is not int or not isinstance(skipped, dict):
    sys.exit(1)
print("episodes=%d skipped=%d" % (episodes, len(skipped)))' "$dir/archive.json" 2>/dev/null)"
    case "$?" in
        0) log "CHAIN9_MEMORY_ARCHIVE rc=$rc $line" ;;
        3) log "CHAIN9_MEMORY_ARCHIVE_FAILED refused rc=$rc ${line:-unknown}" ;;
        *) log "CHAIN9_MEMORY_ARCHIVE_FAILED record_unreadable rc=$rc" ;;
    esac
    return 0
}
