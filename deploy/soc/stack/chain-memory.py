#!/usr/bin/env python3
"""Release chain9: the memory store's two jobs outside the adapter.

  build-pool  the pool of worked examples: checks the demonstrations data
              (freeze hash, pack, leak rules, validator, sizes), writes the
              store, reads it back and queries every development request.
  archive     one dev, non-retrievable episode per model trajectory of a run,
              from the adapter's records, into an episodes store of its own
              (never the pool: a store holding a train episode is refused).

A thin command line over analytics_agent.chain.memory (build_store and
write_run_episodes). Standard library plus our package; no network, no model.
--agent-src DIR puts DIR first on sys.path (on the Air); in the job PYTHONPATH
carries the tree.

Usage:
  chain-memory.py build-pool [--agent-src DIR] --pack-dir DIR --demonstrations FILE
                             --freeze FILE --store PATH --record PATH [--expect 4]
                             [--same-structure] [--demonstrations-sha256 SHA256]
                             [--ranker NAME --ranker-python FILE --ranker-script FILE
                              --ranker-workdir DIR [--ranker-option KEY=VALUE ...]]
  chain-memory.py check-expected [--agent-src DIR] (--record POOL.json --pack-dir DIR
                             | --start adapter/memory.json --plan PLAN.json)
                             --expected FILE
  chain-memory.py archive [--agent-src DIR] --arm {on,off} --run-dir DIR --pack-dir DIR
                          --store PATH --export PATH --record PATH --run-label LABEL
                          [--summary FILE] [--created-at ISO]

Exit codes: 0 OK; 1 the build failed, or the archive skipped a trajectory for a
reason other than not_started or found a DIFFERENT episode; 2 bad arguments, or
a store that cannot be opened (POOL_STORE included).
"""

import argparse
import json
import os
import sys

sys.dont_write_bytecode = True


def build_parser():
    parser = argparse.ArgumentParser(description="chain9 memory store: build-pool, archive")
    commands = parser.add_subparsers(dest="command", required=True)

    pool = commands.add_parser("build-pool", help="build the pool store of demonstrations")
    pool.add_argument("--agent-src", help="src directory of the working tree")
    pool.add_argument("--pack-dir", required=True)
    pool.add_argument("--demonstrations", required=True)
    pool.add_argument("--freeze", required=True)
    pool.add_argument("--store", required=True)
    pool.add_argument("--record", required=True)
    pool.add_argument("--expect", type=int, default=4)
    pool.add_argument("--ranker", metavar="NAME",
                      help="the ranking process's name; with the four options below")
    pool.add_argument("--ranker-python", metavar="FILE",
                      help="the interpreter that runs the ranking script")
    pool.add_argument("--ranker-script", metavar="FILE", help="the ranking script, one file")
    pool.add_argument("--ranker-workdir", metavar="DIR",
                      help="a directory the ranking process may write into")
    pool.add_argument("--ranker-option", metavar="KEY=VALUE", action="append", default=[],
                      help="an option for the ranking script, repeatable")
    pool.add_argument("--same-structure", action="store_true",
                      help="the pool follows Part A: only the case's own structure")
    pool.add_argument("--demonstrations-sha256", metavar="SHA256",
                      help="refuse a demonstrations.json with another sha256 (Part B)")

    expected = commands.add_parser("check-expected",
                                   help="Part B: the expected examples of a pool or a run")
    expected.add_argument("--agent-src", help="src directory of the working tree")
    expected.add_argument("--record", help="a build-pool record (pool.json)")
    expected.add_argument("--start", help="a run's adapter/memory.json")
    expected.add_argument("--plan", help="the plan file of the model trajectories")
    expected.add_argument("--expected", required=True,
                          help="a chain10-expected/v1 file")
    expected.add_argument("--pack-dir", help="the pack whose cases.json names the cases")

    archive = commands.add_parser("archive", help="one episode per trajectory of a run")
    archive.add_argument("--agent-src", help="src directory of the working tree")
    archive.add_argument("--arm", required=True, choices=("on", "off"))
    archive.add_argument("--run-dir", required=True)
    archive.add_argument("--pack-dir", required=True)
    archive.add_argument("--store", required=True)
    archive.add_argument("--export", required=True)
    archive.add_argument("--record", required=True)
    archive.add_argument("--run-label", required=True)
    archive.add_argument("--summary")
    archive.add_argument("--created-at")
    return parser


def write_record(path, record):
    temporary = path + ".tmp"
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
              "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary, path)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "build-pool" and args.expect < 1:
        parser.error("--expect must be at least 1")
    if args.agent_src:
        sys.path.insert(0, os.path.abspath(args.agent_src))
    try:
        from analytics_agent.chain import memory
    except Exception as exc:
        print("MEMORY_IMPORT_FAILED %s" % type(exc).__name__, flush=True)
        return 2

    if args.command == "check-expected":
        record_mode = (args.record is not None and args.pack_dir is not None
                       and args.start is None and args.plan is None)
        start_mode = (args.start is not None and args.plan is not None
                      and args.record is None and args.pack_dir is None)
        if record_mode:
            ok, line = memory.check_expected_record(args.record, args.expected, args.pack_dir)
        elif start_mode:
            ok, line = memory.check_expected_start(args.start, args.plan, args.expected)
        else:
            print("MEMORY_EXPECTED_FAIL BAD_ARGUMENT", flush=True)
            return 2
        print(line, flush=True)
        return 0 if ok else 1

    if args.command == "build-pool":
        ranker = None
        ranker_values = (args.ranker, args.ranker_python, args.ranker_script,
                         args.ranker_workdir)
        ranker_given = [value is not None for value in ranker_values]
        if any(ranker_given) and not all(ranker_given):
            parser.error("--ranker, --ranker-python, --ranker-script and "
                         "--ranker-workdir go together")
        if args.ranker_option and args.ranker is None:
            parser.error("--ranker-option needs --ranker")
        if args.ranker is not None:
            options = {}
            for text in args.ranker_option or []:
                key, separator, value = text.partition("=")
                if not separator or not key:
                    parser.error("--ranker-option %r is not KEY=VALUE" % text)
                if key in options:
                    parser.error("--ranker-option %s given twice" % key)
                options[key] = value
            try:
                ranker = memory.RankerSpec(args.ranker, args.ranker_python, args.ranker_script,
                                           options, args.ranker_workdir)
            except ValueError as exc:
                parser.error("--ranker invalid: %s" % exc)
        try:
            ok, record, lines = memory.build_store(
                args.demonstrations, args.freeze, args.pack_dir, args.store, args.expect,
                ranker, same_structure=args.same_structure,
                demonstrations_sha256=args.demonstrations_sha256)
        except Exception as exc:  # build_store reports its own failures; this is a fault
            ok, record = False, {"version": memory.POOL_RECORD_VERSION, "ok": False,
                                 "reason": "INTERNAL %s" % type(exc).__name__}
            lines = ["MEMORY_STORE_FAIL INTERNAL %s" % type(exc).__name__]
        for line in lines:
            print(line, flush=True)
        try:
            write_record(args.record, record)
        except Exception as exc:
            print("MEMORY_STORE_FAIL RECORD %s" % type(exc).__name__, flush=True)
            return 1
        return 0 if ok else 1

    try:
        ok, record, lines = memory.write_run_episodes(
            args.run_dir, args.arm, args.pack_dir, args.store, args.export, args.run_label,
            summary_path=args.summary, created_at=args.created_at)
    except Exception as exc:
        ok, record = False, {"version": memory.ARCHIVE_RECORD_VERSION, "ok": False,
                             "arm": args.arm, "reason": "INTERNAL %s" % type(exc).__name__}
        lines = ["MEMORY_EPISODES_FAILED arm=%s INTERNAL %s" % (args.arm, type(exc).__name__)]
    for line in lines:
        print(line, flush=True)
    try:
        write_record(args.record, record)
    except Exception as exc:
        print("MEMORY_EPISODES_FAILED arm=%s RECORD %s" % (args.arm, type(exc).__name__),
              flush=True)
        return 1
    reason = record.get("reason")
    if reason and str(reason).split()[0].split(":")[0] in memory.ARCHIVE_STORE_REASONS:
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
