"""CLI for the dynamic planning pilot (task 20260909-dynamic-planning-pilot).

Commands:
- ``generate``: generation input + trusted contexts dir + provider config
  only.  There is no argument that can point at evaluator/gold content.
- ``assess``: saved candidate + pinned generation input + context +
  evaluator packet + assessments (+ optional recorded provenance); structural
  validity is recomputed, never trusted from saved flags.
- ``fixtures``: explicit fixture/test mode over tests/fixtures/dynamic_v1;
  all outputs are labeled fixture/not-real-evidence.

Limitations (also embedded in every report): this tranche produces typed
logical workflow DAGs only — no SQL compiler/emitter, no Lumilake admission,
no business execution (not_run), no output-quality evaluation, no real
model/endpoint call (mocked transport only, never evidence-eligible), no
memory migration, human case review pending, complete_pass unavailable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from analytics_agent.dynamic.models import PlannerConfig
from analytics_agent.dynamic.pilot import (
    LIMITATIONS,
    ArtifactStore,
    PilotError,
    limitations_for,
    load_context,
    load_generation_input,
    run_assess,
    run_fixture_pilot,
    run_generate,
)
from analytics_agent.dynamic.planner import PlanInputError
from pydantic import ValidationError


def _config_from_args(args: argparse.Namespace) -> PlannerConfig:
    return PlannerConfig(
        seed=args.seed,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
    )


def _print_report(report: dict) -> None:
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))


def _context_for(case, contexts_dir: Path):
    return load_context(contexts_dir / f"{case.context_ref}.json")


def _capture_default(args: argparse.Namespace) -> bool:
    """Explicit flag wins; local-http runs capture by default (diagnosis)."""

    if args.capture_raw is not None:
        return bool(args.capture_raw)
    return args.provider == "local-http"


def _exit_for_report(report: dict) -> int:
    """Documented exit meaning (SPEC 5): true process status, not semantics.

    0 = candidate persisted and structurally valid; 3 = candidate persisted
    but structurally invalid; 1 = no candidate (transport/parse failure).
    Shell pipelines still need ``pipefail`` to observe this.
    """

    if report.get("generation_status") == "model_response":
        return 0 if report.get("structural_valid") else 3
    return 1


def _build_local_adapter(config, manifest):
    """Production local-http adapter seam (un-injected, not a test double).

    Tests monkeypatch this seam with a fake-opener adapter that keeps the
    default ``test_double=True`` labeling.
    """

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    return LocalHttpInferenceAdapter(
        config, serving_manifest=manifest, test_double=False
    )


def _cmd_generate_local(args: argparse.Namespace) -> int:
    from analytics_agent.dynamic.pilot import load_json_file
    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        LocalHttpTransportError,
        ServingManifest,
    )

    if args.candidate_script:
        print(
            "error: local-http mode does not accept --candidate-script "
            "(no fixture/mock mixing)",
            file=sys.stderr,
        )
        return 2
    if not args.local_http_config or not args.serving_manifest:
        print(
            "error: local-http mode requires --local-http-config and "
            "--serving-manifest",
            file=sys.stderr,
        )
        return 2

    case = load_generation_input(args.generation_input)
    context = _context_for(case, Path(args.contexts_dir))

    # Trusted config/manifest are validated before anything is transmitted
    # and before any artifact store is opened; no server is provisioned and
    # no endpoint is probed here.
    try:
        config = LocalHttpConfig.model_validate(
            load_json_file(args.local_http_config)
        )
        manifest = ServingManifest.model_validate(
            load_json_file(args.serving_manifest)
        )
        adapter = _build_local_adapter(config, manifest)
        # Local, side-effect-free readiness check (origin/config/manifest
        # identity) — not an endpoint probe and not a server start.
        readiness = getattr(adapter, "readiness", None)
        if callable(readiness):
            state = readiness()
            if getattr(state, "state", None) != "ready":
                print(
                    f"pilot error: {getattr(state, 'detail_code', 'NOT_READY')}",
                    file=sys.stderr,
                )
                return 2
    except PilotError as exc:
        print(f"pilot error: {exc.code}", file=sys.stderr)
        return 2
    except LocalHttpTransportError as exc:
        print(f"pilot error: {exc.code}", file=sys.stderr)
        return 2
    except (ValidationError, ValueError, TypeError, KeyError):
        print("pilot error: CONFIG_OR_MANIFEST_INVALID", file=sys.stderr)
        return 2

    with ArtifactStore(args.out_dir) as store:
        run_store = store.subdir(args.run_id)
        try:
            report = run_generate(
                case=case,
                context=context,
                adapter=adapter,
                config=_config_from_args(args),
                store=run_store,
                run_id=args.run_id,
                fixture_mode=False,
                capture_raw=_capture_default(args),
            )
        finally:
            run_store.close()
    _print_report(report)
    return _exit_for_report(report)


def _cmd_generate_mock(args: argparse.Namespace) -> int:
    if args.local_http_config or args.serving_manifest:
        print(
            "error: mock-fixture mode does not accept --local-http-config or "
            "--serving-manifest (no fixture/mock mixing)",
            file=sys.stderr,
        )
        return 2
    if not args.candidate_script:
        print(
            "error: mock-fixture generation requires --candidate-script",
            file=sys.stderr,
        )
        return 2

    case = load_generation_input(args.generation_input)
    context = _context_for(case, Path(args.contexts_dir))

    from analytics_agent.inference import FakeInferenceAdapter
    from analytics_agent.dynamic.pilot import load_json_file

    scripted_doc = load_json_file(args.candidate_script)
    if "candidates" in scripted_doc:
        scripted = scripted_doc["candidates"].get(case.case_id)
        if scripted is None:
            print(
                f"error: candidate script has no entry for case {case.case_id}",
                file=sys.stderr,
            )
            return 2
    else:
        scripted = scripted_doc
    adapter = FakeInferenceAdapter(scripted)

    with ArtifactStore(args.out_dir) as store:
        run_store = store.subdir(args.run_id)
        try:
            report = run_generate(
                case=case,
                context=context,
                adapter=adapter,
                config=_config_from_args(args),
                store=run_store,
                run_id=args.run_id,
                fixture_mode=True,
                capture_raw=_capture_default(args),
            )
        finally:
            run_store.close()
    _print_report(report)
    return _exit_for_report(report)


def cmd_generate(args: argparse.Namespace) -> int:
    if args.provider == "local-http":
        return _cmd_generate_local(args)
    return _cmd_generate_mock(args)


def cmd_assess(args: argparse.Namespace) -> int:
    with ArtifactStore(args.out_dir) as store:
        run_store = store.subdir(args.run_id)
        try:
            report = run_assess(
                candidate_path=args.candidate,
                generation_input_path=args.generation_input,
                context_path=args.context,
                evaluator_packet_path=args.evaluator_packet,
                assessments_path=args.assessments,
                provenance_path=args.provenance,
                store=run_store,
                run_id=args.run_id,
                planner_result_path=args.planner_result,
            )
        finally:
            run_store.close()
    _print_report(report)
    return 0


def cmd_fixtures(args: argparse.Namespace) -> int:
    with ArtifactStore(args.out_dir) as store:
        reports = run_fixture_pilot(
            fixtures_dir=args.fixtures_dir,
            store=store,
            config=PlannerConfig(
                seed=args.seed,
                temperature=args.temperature,
                max_tokens=args.max_tokens,
            ),
        )
    for report in reports:
        _print_report(report)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_dynamic_pilot",
        description=(
            "Dynamic planning pilot CLI. Logical DAG only; "
            "business_execution=not_run; lumilake_admission=not_run; "
            "output_quality=not_evaluated; no real model call in this tranche."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser(
        "generate", help="Generate one candidate from a generation input."
    )
    gen.add_argument("--generation-input", required=True)
    gen.add_argument("--contexts-dir", required=True)
    gen.add_argument(
        "--provider",
        choices=("mock-fixture", "local-http"),
        default="mock-fixture",
        help=(
            "mock-fixture = scripted test transport (default, test-only); "
            "local-http = trusted local endpoint from --local-http-config "
            "and --serving-manifest."
        ),
    )
    gen.add_argument(
        "--candidate-script",
        help="Scripted candidate JSON (mock-fixture mode only).",
    )
    gen.add_argument(
        "--local-http-config",
        default=None,
        help="Trusted LocalHttpConfig JSON (local-http mode; required).",
    )
    gen.add_argument(
        "--serving-manifest",
        default=None,
        help="Operator-reviewed ServingManifest JSON (local-http mode; required).",
    )
    gen.add_argument("--run-id", required=True)
    gen.add_argument("--out-dir", required=True)
    gen.add_argument("--seed", type=int, default=17)
    gen.add_argument("--temperature", type=float, default=0.0)
    gen.add_argument("--max-tokens", type=int, default=2048)
    gen.add_argument(
        "--capture-raw",
        action="store_true",
        default=None,
        help=(
            "Protected raw capture, 0600 (default: on for local-http runs, "
            "off for mock-fixture)."
        ),
    )
    gen.add_argument(
        "--no-capture-raw",
        dest="capture_raw",
        action="store_false",
        default=None,
        help="Disable the protected raw capture.",
    )
    gen.set_defaults(func=cmd_generate)

    assess_cmd = sub.add_parser(
        "assess", help="Recompute structural validity from pinned inputs."
    )
    assess_cmd.add_argument(
        "--candidate",
        default=None,
        help=(
            "Saved candidate JSON. Omit only to assess a validated "
            "failed-generation bundle (null candidate hash plus a matching "
            "planner_result.json); an arbitrary missing artifact still fails."
        ),
    )
    assess_cmd.add_argument("--generation-input", required=True)
    assess_cmd.add_argument("--context", required=True)
    assess_cmd.add_argument("--evaluator-packet", required=True)
    assess_cmd.add_argument("--assessments", required=True)
    assess_cmd.add_argument("--provenance", default=None)
    assess_cmd.add_argument(
        "--planner-result",
        default=None,
        help="Generation-result record; defaults to planner_result.json beside --provenance.",
    )
    assess_cmd.add_argument("--run-id", required=True)
    assess_cmd.add_argument("--out-dir", required=True)
    assess_cmd.set_defaults(func=cmd_assess)

    fixtures = sub.add_parser(
        "fixtures", help="Explicit fixture/test mode (not real evidence)."
    )
    fixtures.add_argument(
        "--fixtures-dir",
        default=str(
            Path(__file__).resolve().parent.parent
            / "tests"
            / "fixtures"
            / "dynamic_v1"
        ),
    )
    fixtures.add_argument("--out-dir", required=True)
    fixtures.add_argument("--seed", type=int, default=17)
    fixtures.add_argument("--temperature", type=float, default=0.0)
    fixtures.add_argument("--max-tokens", type=int, default=2048)
    fixtures.set_defaults(func=cmd_fixtures)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PlanInputError as exc:
        # Typed safe-domain failure at the planner input boundary: code only,
        # never the raw request/candidate payload.
        print(f"pilot error: {exc.code}", file=sys.stderr)
        return 1
    except PilotError as exc:
        print(f"pilot error: {exc.code}: {exc}", file=sys.stderr)
        return 1
    except (ValidationError, ValueError, UnicodeDecodeError, OSError) as exc:
        # Bounded and payload-free: no traceback, no raw Pydantic payload,
        # no private request echo; a failure never becomes success (DP-05).
        print(f"pilot error: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())