#!/usr/bin/env python3
"""Release chain10: the thin command line over analytics_agent.chain.writeback.

  chain-writeback.py --agent-src DIR --run DIR --train-pack DIR --test-pack DIR
                     --verdicts FILE --predicates FILE --run-label LABEL
                     --out DIR [--checked-at ISO]

Reads a donor run's collected evidence, gates every model trajectory, writes
gate-report.json, gate-report.txt and, when at least one entry passes, the
frozen pool pack (pool-pack/demonstrations.json and pool-pack/FREEZE.txt), and
builds that pack once in a scratch directory with build_store(...,
same_structure=True) on the test pack. Nothing of it is printed by the module;
this file prints the WRITEBACK lines.

Exit codes: 0 the gate ran (also when no entry passes); 1 the pool build
failed (WRITEBACK_FAIL BUILD <reason>); 2 a broken input (missing file,
unknown case, pack mismatch, existing --out).
"""

import argparse
import sys

sys.dont_write_bytecode = True


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-src", required=True,
                        help="src directory of the working tree")
    parser.add_argument("--run", required=True, help="the collected evidence directory")
    parser.add_argument("--train-pack", required=True,
                        help="the pack of the donor run; its cases.json holds the donors")
    parser.add_argument("--test-pack", required=True,
                        help="the pack of the test job; the same context and binding")
    parser.add_argument("--verdicts", required=True,
                        help="the file compare_tables.py --json wrote for this run")
    parser.add_argument("--predicates", required=True,
                        help="the predicates file of the release form")
    parser.add_argument("--run-label", required=True, help="the run's label")
    parser.add_argument("--out", required=True, help="a directory that does not exist")
    parser.add_argument("--checked-at", help="an aware ISO time; makes the bytes deterministic")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.agent_src:
        sys.path.insert(0, args.agent_src)
    try:
        from analytics_agent.chain import writeback
    except Exception as exc:  # noqa: BLE001
        print("WRITEBACK_FAIL IMPORT %s" % type(exc).__name__, flush=True)
        return 1
    try:
        result = writeback.execute(
            run=args.run, train_pack=args.train_pack, test_pack=args.test_pack,
            verdicts=args.verdicts, predicates=args.predicates,
            run_label=args.run_label, out=args.out, checked_at=args.checked_at)
    except writeback.InputError as exc:
        print("WRITEBACK_FAIL INPUT %s" % exc, flush=True)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("WRITEBACK_FAIL INTERNAL %s" % type(exc).__name__, flush=True)
        return 1
    for line in result.lines:
        print(line, flush=True)
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
