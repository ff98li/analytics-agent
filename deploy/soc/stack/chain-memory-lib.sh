# shellcheck shell=bash
# Release chain9: the memory steps of chain-run.sh (release-chain9 DESIGN.md
# I.10). This file defines functions only; chain-run.sh sources it right after
# chain-text-lib.sh, so nothing here may run or read a variable at load time.
# The switch is STACK_CHAIN_MEMORY=1; any other value, or none, is off, and
# then every function returns at once without a file, a line or a command.
# Release chain9, line L: STACK_CHAIN_MEMORY_RANKER names a ranking process
# instead of the store's ranking. STACK_CHAIN_MEMORY_RANKER_PYTHON is then
# required, STACK_CHAIN_MEMORY_RANKER_SCRIPT defaults to
# $SCRIPT_DIR/chain-rank-<name>.py, and STACK_CHAIN_MEMORY_RANKER_OPTIONS holds
# space-separated KEY=VALUE tokens with no white space inside a token. With the
# ranker switch unset every function prints, runs and writes nothing new.
# Every step is fail-soft unless Part B's strict switch turns it into a stop:
# no function exits the run, changes pipeline_rc or stop_failed, or writes
# outside $chain_dir/memory; a failure is a marker line (or, strict, a
# CHAIN10_MEMORY_STOP line). No function here prints a secret.
# Release chain10, Part B: the pool is handed in by STACK_CHAIN_MEMORY_PACK,
# _COUNT, _SHA256, _EXPECTED, _SAME_STRUCTURE and _STRICT. Every variable a
# function sets for itself is local; the variables shared with chain-run.sh are
# memory_ready (1 only after a pool build whose record was read),
# memory_strict_stop (1 when strict setup failed: chain-run.sh skips vLLM and
# sets pipeline_rc), memory_strict_setup and memory_strict_choices (1 when the
# strict checks still have to run) and memory_expected (the expected file).

memory_setup() {
    # Before the model phase's adapter starts (after the scripted trajectory's
    # verdict): build the pool store from the staged demonstrations with
    # chain-memory.py build-pool under timeout 120. memory_ready=1 and
    # CHAIN9_MEMORY_SETUP_OK only when the build exits 0 and its record says so;
    # else CHAIN9_MEMORY_SKIPPED <reason> and the model phase runs without memory.
    local pack="${STACK_CHAIN_MEMORY_PACK:-$SCRIPT_DIR/chain-memory-pack}"
    local dir="$chain_dir/memory" store rc reason="" summary=""
    local count="${STACK_CHAIN_MEMORY_COUNT:-}" sha="${STACK_CHAIN_MEMORY_SHA256:-}"
    local expected="${STACK_CHAIN_MEMORY_EXPECTED:-}"
    local same_structure="${STACK_CHAIN_MEMORY_SAME_STRUCTURE:-}"
    local strict="${STACK_CHAIN_MEMORY_STRICT:-}"
    local build_args=()
    local ranker="${STACK_CHAIN_MEMORY_RANKER:-}"
    local ranker_python="${STACK_CHAIN_MEMORY_RANKER_PYTHON:-}"
    local ranker_script="" ranker_options="${STACK_CHAIN_MEMORY_RANKER_OPTIONS:-}"
    local ranker_args=() option="" value=""
    store="$dir/pool.sqlite"
    memory_ready=0
    [ "${STACK_CHAIN_MEMORY:-}" = 1 ] || return 0
    # Part B 5.5: the expected file alone does nothing; only the strict switch
    # makes it part of the setup.
    [ "$strict" = 1 ] || expected=""
    if [ "${text_node:-0}" = 1 ]; then
        reason=text_node
    elif [ -z "${STACK_CHAIN_MEMORY_PACK:-}" ] && \
            { [ ! -f "$pack/demonstrations.json" ] || [ ! -f "$pack/FREEZE.txt" ]; }; then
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
        # Part B: the explicit pool's own values. A bad one is a setup reason,
        # never an abort (the strict switch turns any setup reason into a stop).
        case "$pack" in
            *[[:space:]]*|*[\*\?\[]*) reason="${reason:-pack_path}" ;;
        esac
        if [ -z "$reason" ] && [ -n "$expected" ]; then
            case "$expected" in
                *[[:space:]]*|*[\*\?\[]*) reason=expected ;;
            esac
        fi
        if [ -n "${STACK_CHAIN_MEMORY_PACK:-}" ] && \
                { [ ! -d "$pack" ] || [ ! -f "$pack/demonstrations.json" ] || \
                  [ ! -f "$pack/FREEZE.txt" ]; }; then
            reason="${reason:-pack_path}"
        fi
        if [ -n "$count" ]; then
            case "$count" in
                [1-9]|[1-9][0-9]|100) ;;
                *) reason="${reason:-count}" ;;
            esac
        fi
        if [ -n "$sha" ]; then
            case "$sha" in
                *[!0-9a-f]*) reason="${reason:-sha256}" ;;
                *) [ "${#sha}" = 64 ] || reason="${reason:-sha256}" ;;
            esac
        fi
        if [ -n "$expected" ] && { [ ! -f "$expected" ] || [ ! -r "$expected" ]; }; then
            reason="${reason:-expected}"
        fi
        if [ "$strict" = 1 ] && [ -z "$reason" ]; then
            if [ -z "$count" ]; then
                reason=strict_needs_count
            elif [ -z "$sha" ]; then
                reason=strict_needs_sha256
            elif [ -z "$expected" ]; then
                reason=strict_needs_expected
            elif [ "$same_structure" != 1 ]; then
                reason=strict_needs_same_structure
            fi
        fi
    fi
    if [ -z "$reason" ] && [ -n "$ranker" ]; then
        # The ranking process's own checks: its paths and options are handed to
        # the adapter unquoted, and its workdirs live under $dir.
        ranker_script="${STACK_CHAIN_MEMORY_RANKER_SCRIPT:-$SCRIPT_DIR/chain-rank-$ranker.py}"
        for value in "$ranker" "$ranker_python" "$ranker_script" \
                     "$dir/ranker-build" "$dir/ranker"; do
            case "$value" in
                *[[:space:]]*|*[\*\?\[]*) reason="${reason:-ranker_unsafe_path}" ;;
            esac
        done
        if [ -z "$ranker_python" ] || [ ! -f "$ranker_python" ] || [ ! -r "$ranker_python" ]; then
            reason="${reason:-ranker_python}"
        fi
        if [ ! -f "$ranker_script" ] || [ ! -r "$ranker_script" ]; then
            reason="${reason:-ranker_script}"
        fi
        case "$ranker_options" in
            *[\*\?\[]*) reason="${reason:-ranker_option}" ;;
        esac
        for option in $ranker_options; do
            case "$option" in
                *=*) [ -n "${option%%=*}" ] || reason="${reason:-ranker_option}" ;;
                *) reason="${reason:-ranker_option}" ;;
            esac
        done
        if [ -z "$reason" ] && ! { mkdir -p "$dir/ranker-build" "$dir/ranker" \
                && chmod 700 "$dir/ranker-build" "$dir/ranker"; }; then
            reason=ranker_dir
        fi
    fi
    if [ -z "$reason" ]; then
        [ -z "$count" ] || build_args+=(--expect "$count")
        if [ "$same_structure" = 1 ]; then
            build_args+=(--same-structure)
        fi
        [ -z "$sha" ] || build_args+=(--demonstrations-sha256 "$sha")
        if [ -n "$ranker" ]; then
            ranker_args=(--ranker "$ranker" --ranker-python "$ranker_python"
                         --ranker-script "$ranker_script"
                         --ranker-workdir "$dir/ranker-build")
            for option in $ranker_options; do
                ranker_args+=(--ranker-option "$option")
            done
        fi
        timeout 120 "$chain_python" "$SCRIPT_DIR/chain-memory.py" build-pool \
            --agent-src "$chain_src/src" --pack-dir "$chain_pack" \
            --demonstrations "$pack/demonstrations.json" --freeze "$pack/FREEZE.txt" \
            --store "$store" --record "$dir/pool.json" \
            "${build_args[@]+"${build_args[@]}"}" \
            "${ranker_args[@]+"${ranker_args[@]}"}" >>"$dir/build-pool.log" 2>&1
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
        # Part B: with the strict switch a setup failure is told to chain-run.sh
        # by a variable (the script sets pipeline_rc and skips vLLM itself).
        if [ "$strict" = 1 ]; then
            memory_strict_stop=1
            log "CHAIN10_MEMORY_STOP setup $reason"
            return 0
        fi
        log "CHAIN9_MEMORY_SKIPPED $reason"
        return 0
    fi
    memory_ready=1
    log "CHAIN9_MEMORY_SETUP_OK $summary"
    if [ "$strict" = 1 ]; then
        # The setup-side expected check runs in chain-run.sh; these globals are
        # what it and the choices check need.
        memory_strict_setup=1
        memory_strict_choices=1
        memory_expected="$expected"
    fi
    return 0
}

memory_args() {
    # The model phase's two adapter options, or nothing. chain-run.sh puts the
    # output unquoted on the adapter's command line, so it prints nothing else.
    # With STACK_CHAIN_MEMORY_RANKER set (memory_ready then means its build
    # passed) it also prints that process's options, one word each.
    local ranker="${STACK_CHAIN_MEMORY_RANKER:-}"
    local ranker_python="${STACK_CHAIN_MEMORY_RANKER_PYTHON:-}"
    local ranker_script="" ranker_options="${STACK_CHAIN_MEMORY_RANKER_OPTIONS:-}" option=""
    [ "${STACK_CHAIN_MEMORY:-}" = 1 ] || return 0
    [ "${memory_ready:-0}" = 1 ] || return 0
    printf '%s\n' "--memory on --memory-store $chain_dir/memory/pool.sqlite"
    if [ "${STACK_CHAIN_MEMORY_SAME_STRUCTURE:-}" = 1 ]; then
        printf '%s\n' "--memory-same-structure"
    fi
    [ -n "$ranker" ] || return 0
    ranker_script="${STACK_CHAIN_MEMORY_RANKER_SCRIPT:-$SCRIPT_DIR/chain-rank-$ranker.py}"
    printf '%s\n' "--memory-ranker $ranker --memory-ranker-python $ranker_python --memory-ranker-script $ranker_script --memory-ranker-workdir $chain_dir/memory/ranker"
    for option in $ranker_options; do
        printf '%s\n' "--memory-ranker-option $option"
    done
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
