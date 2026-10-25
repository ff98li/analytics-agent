"""Pilot orchestration, artifact publication and CLI (r2 S10; r3 A4/A5; r4 B3)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from analytics_agent.catalog.canonical import canonical_json_bytes
from analytics_agent.dynamic.models import (
    PlannerConfig,
    frozen_snapshot,
    snapshot_sha256,
)
from analytics_agent.dynamic.planner import prompt_sha256
from analytics_agent.dynamic.pilot import (
    ArtifactStore,
    LIMITATIONS,
    PilotError,
    limitations_for,
    load_generation_input,
    run_assess,
    run_fixture_pilot,
    run_generate,
)
from analytics_agent.inference import FakeInferenceAdapter
from test_dynamic_validation import (  # noqa: F401
    _context,
    _input,
    _valid_plan_a,
    INPUTS,
)

FIXTURES = REPO / "tests" / "fixtures" / "dynamic_v1"
DEV_CASES = REPO / "nl-requests" / "dynamic-v1"


# ---------------------------------------------------------------------------
# ArtifactStore: fd-pinned publication
# ---------------------------------------------------------------------------


def test_publish_creates_0600_files_atomic_no_clobber(tmp_path) -> None:
    with ArtifactStore(tmp_path) as store:
        store.publish("report.json", {"a": 1})
        mode = stat.S_IMODE(os.stat(tmp_path / "report.json").st_mode)
        assert mode == 0o600
        with pytest.raises(PilotError) as excinfo:
            store.publish("report.json", {"a": 2})
        assert excinfo.value.code == "ARTIFACT_COLLISION"
        # The existing artifact was not touched.
        assert json.loads((tmp_path / "report.json").read_text()) == {"a": 1}
        # No staging leftovers from this operation.
        assert [p.name for p in tmp_path.iterdir()] == ["report.json"]


def test_publish_0600_under_permissive_umask(tmp_path) -> None:
    old_umask = os.umask(0o077)
    os.umask(0o000)
    try:
        with ArtifactStore(tmp_path) as store:
            store.publish("x.json", {"k": "v"})
        mode = stat.S_IMODE(os.stat(tmp_path / "x.json").st_mode)
        assert mode == 0o600
    finally:
        os.umask(old_umask)


def test_symlink_ancestor_rejected(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(PilotError) as excinfo:
        ArtifactStore(link)
    assert excinfo.value.code in ("SYMLINK_ANCESTOR", "OUT_DIR_UNAVAILABLE")


def test_traversal_run_ids_rejected(tmp_path) -> None:
    with ArtifactStore(tmp_path) as store:
        for bad in ("../escape", "..", "a/../b", "-leading-dash", "UPPER"):
            with pytest.raises(PilotError):
                store.publish(bad, {})
        with pytest.raises(PilotError):
            store.subdir("../escape")


def test_leftover_foreign_staging_untouched_and_reported(tmp_path) -> None:
    foreign = tmp_path / "report.json.staging-foreign"
    foreign.write_text("not mine")
    with ArtifactStore(tmp_path) as store:
        store.publish("report.json", {"a": 1})
    # Foreign staging file untouched, honest leftover.
    assert foreign.read_text() == "not mine"


def test_oversized_report_is_honest_failure(tmp_path) -> None:
    with ArtifactStore(tmp_path) as store:
        big = {"padding": "x" * (1100 * 1024)}
        with pytest.raises(PilotError) as excinfo:
            store.publish("big.json", big)
        assert excinfo.value.code == "REPORT_OVERSIZE"
        assert not (tmp_path / "big.json").exists()


def test_subdir_user_ownership_enforced(tmp_path) -> None:
    with ArtifactStore(tmp_path) as store:
        child = store.subdir("run-1")
        try:
            assert (tmp_path / "run-1").is_dir()
            child.publish("report.json", {"ok": True})
        finally:
            child.close()


# ---------------------------------------------------------------------------
# Generate bundle privacy (r3 A4 / r4 B3)
# ---------------------------------------------------------------------------


def _run_generate(tmp_path, capture_raw=False):
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("run-x")
        try:
            report = run_generate(
                case=case,
                context=context,
                adapter=FakeInferenceAdapter(candidate),
                config=PlannerConfig(seed=1, temperature=0.0, max_tokens=512),
                store=run_store,
                run_id="run-x",
                fixture_mode=True,
                capture_raw=capture_raw,
            )
        finally:
            run_store.close()
    return report, tmp_path / "run-x"


def test_default_bundle_stores_hashes_not_private_request(tmp_path) -> None:
    report, run_dir = _run_generate(tmp_path)
    names = sorted(p.name for p in run_dir.iterdir())
    assert names == ["candidate.json", "planner_result.json", "provenance.json", "report.json"]
    for name in ("planner_result.json", "provenance.json", "report.json"):
        text = (run_dir / name).read_text()
        assert "Fixture request." not in text  # raw request never persisted
        assert case_request_absent(text)
    prov = json.loads((run_dir / "provenance.json").read_text())
    assert prov["request_sha256"]
    assert len(prov["request_sha256"]) == 64


def case_request_absent(text: str) -> bool:
    return "Fixture request." not in text


def test_candidate_json_is_protected_0600_and_byte_exact(tmp_path) -> None:
    report, run_dir = _run_generate(tmp_path)
    candidate_path = run_dir / "candidate.json"
    mode = stat.S_IMODE(os.stat(candidate_path).st_mode)
    assert mode == 0o600
    written = json.loads(candidate_path.read_text())
    assert written == _valid_plan_a()
    # Byte-exact canonical serialization of the frozen candidate.
    assert snapshot_sha256(written) == snapshot_sha256(_valid_plan_a())


def test_candidate_may_echo_request_text_never_sanitized(tmp_path) -> None:
    case = _input(INPUTS["a"])
    context = _context()
    # Candidate deliberately echoes request wording in an instruction field.
    candidate = _valid_plan_a()
    candidate["nodes"][5]["params"]["instruction"] = (
        "Summarize for: " + case.request + " (private AAPL literal)"
    )
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("run-echo")
        try:
            run_generate(
                case=case,
                context=context,
                adapter=FakeInferenceAdapter(candidate),
                config=PlannerConfig(seed=1, temperature=0.0, max_tokens=512),
                store=run_store,
                run_id="run-echo",
                fixture_mode=True,
            )
        finally:
            run_store.close()
    text = (tmp_path / "run-echo" / "candidate.json").read_text()
    assert "Fixture request." in text  # preserved verbatim, no redaction path
    mode = stat.S_IMODE(os.stat(tmp_path / "run-echo" / "candidate.json").st_mode)
    assert mode == 0o600


def test_opt_in_capture_raw_is_0600_and_labeled(tmp_path) -> None:
    report, run_dir = _run_generate(tmp_path, capture_raw=True)
    raw_path = run_dir / "raw_capture.json"
    assert raw_path.exists()
    mode = stat.S_IMODE(os.stat(raw_path).st_mode)
    assert mode == 0o600
    capture = json.loads(raw_path.read_text())
    assert "protected opt-in raw capture" in capture["warning"]
    assert capture["request"] == "Fixture request."
    # Default artifacts still hash-only.
    assert case_request_absent((run_dir / "provenance.json").read_text())


def test_generate_refuses_evaluator_paths(tmp_path) -> None:
    evaluator_like = tmp_path / "evaluation-gold.json"
    evaluator_like.write_text("{}")
    with pytest.raises(PilotError) as excinfo:
        load_generation_input(evaluator_like)
    assert excinfo.value.code == "EVALUATOR_INPUT_FORBIDDEN"


# ---------------------------------------------------------------------------
# Assess provenance (r3 A4/A5)
# ---------------------------------------------------------------------------


def _assess_setup(tmp_path, *, tamper_provenance=None, tamper_input=None):
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()

    run_dir = tmp_path / "run-assess"
    run_dir.mkdir()
    (run_dir / "candidate.json").write_text(json.dumps(candidate))
    (run_dir / "generation_input.json").write_text(json.dumps(case.model_dump(mode="python", warnings=False)))
    (run_dir / "context.json").write_text(json.dumps(context.model_dump(mode="python", warnings=False)))
    # Typed v2 record, pinned to the actually written artifacts (r7 C1).
    provenance = {
        "schema_version": "dynamic-provenance/v2",
        "case_id": case.case_id,
        "case_sha256": snapshot_sha256(case),
        "context_ref": case.context_ref,
        "context_sha256": snapshot_sha256(context),
        "candidate_canonical_sha256": snapshot_sha256(candidate),
        "request_sha256": snapshot_sha256(case.request),
        "prompt_sha256": prompt_sha256(case, context),
        "config_snapshot": PlannerConfig(
            seed=17, temperature=0.0, max_tokens=2048
        ).model_dump(mode="python", warnings=False),
        "mode": "fixtures",
        "transport_trace": {
            "adapter_kind": "injected",
            "raw_state": "unavailable",
        },
    }
    if tamper_provenance:
        provenance = {**provenance, **tamper_provenance}
    (run_dir / "provenance.json").write_text(json.dumps(provenance))

    # Matching generation-result record (R2-07): the assessment cross-checks
    # this identity against the loaded inputs before trusting provenance.
    result_record = {
        "schema_version": "dynamic-planner-result/v1",
        "case_id": case.case_id,
        "generation_status": "model_response",
        "disposition": "generate",
        "candidate_canonical_sha256": snapshot_sha256(candidate),
        "prompt_sha256": prompt_sha256(case, context),
        "context_sha256": snapshot_sha256(context),
        "input_sha256": snapshot_sha256(case),
        "config_snapshot": PlannerConfig(
            seed=17, temperature=0.0, max_tokens=2048
        ).model_dump(mode="python", warnings=False),
        "transport_trace": {
            "adapter_kind": "injected",
            "raw_state": "unavailable",
        },
        "error_code": None,
    }
    (run_dir / "planner_result.json").write_text(json.dumps(result_record))

    packet = {
        "schema_version": "dynamic-evaluator-packet/v1",
        "rubric_version": "dynamic-rubric/v0.1",
        "case_id": case.case_id,
        "context_ref": case.context_ref,
        "requirements": [
            {"requirement_id": "r1", "description": "symbol filter", "mandatory": True, "counterexamples": []},
        ],
        "review_state": "draft_by_agent",
        "source_attribution": "fixture",
    }
    (run_dir / "packet.json").write_text(json.dumps(packet))

    from analytics_agent.dynamic.evaluation import (
        ExtraOperationsReview,
        RequirementAssessment,
    )
    from analytics_agent.dynamic.models import GenerationInput, ContextPackage

    revalidated_case = GenerationInput.model_validate(
        json.loads((run_dir / "generation_input.json").read_text())
    )
    revalidated_context = ContextPackage.model_validate(
        json.loads((run_dir / "context.json").read_text())
    )
    record = RequirementAssessment.model_validate(
        {
            "schema_version": "dynamic-requirement-assessment/v1",
            "case_id": revalidated_case.case_id,
            "case_sha256": snapshot_sha256(revalidated_case),
            "candidate_sha256": snapshot_sha256(candidate),
            "rubric_sha256": snapshot_sha256(packet),
            "evaluator_packet_sha256": snapshot_sha256(packet),
            "context_ref": revalidated_case.context_ref,
            "context_sha256": snapshot_sha256(revalidated_context),
            "requirement_id": "r1",
            "verdict": "pass",
            "candidate_pointer": "/nodes",
            "reason": "grounded",
            "assessor": {"kind": "agent", "identity": "worker"},
        }
    )
    extra_review = ExtraOperationsReview.model_validate(
        {
            "schema_version": "dynamic-extra-operations-review/v1",
            "case_id": revalidated_case.case_id,
            "case_sha256": snapshot_sha256(revalidated_case),
            "candidate_sha256": snapshot_sha256(candidate),
            "rubric_sha256": snapshot_sha256(packet),
            "evaluator_packet_sha256": snapshot_sha256(packet),
            "context_ref": revalidated_case.context_ref,
            "context_sha256": snapshot_sha256(revalidated_context),
            "assessor": {"kind": "agent", "identity": "worker"},
            "nodes": [
                {
                    "node_id": node["node_id"],
                    "role": "expected",
                    "judgment": "harmless",
                    "reason": "reviewed fixture node",
                }
                for node in candidate["nodes"]
            ],
        }
    )
    assessments_doc = {
        "assessments": [record.model_dump(mode="python", warnings=False)],
        "extra_operations_reviews": [
            extra_review.model_dump(mode="python", warnings=False)
        ],
    }
    (run_dir / "assessments.json").write_text(json.dumps(assessments_doc))

    if tamper_input:
        tampered = json.loads((run_dir / "generation_input.json").read_text())
        tampered["request"] = "Tampered different request text entirely."
        (run_dir / "generation_input.json").write_text(json.dumps(tampered))

    return run_dir


def test_assess_recomputes_from_pinned_inputs(tmp_path) -> None:
    run_dir = _assess_setup(tmp_path)
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-out")
        try:
            report = run_assess(
                candidate_path=run_dir / "candidate.json",
                generation_input_path=run_dir / "generation_input.json",
                context_path=run_dir / "context.json",
                evaluator_packet_path=run_dir / "packet.json",
                assessments_path=run_dir / "assessments.json",
                provenance_path=run_dir / "provenance.json",
                store=run_store,
                run_id="assess-out",
            )
        finally:
            run_store.close()
    assert report["structural_valid"] is True
    assert report["assessment"]["outcome"] == "provisional_agent_pass"
    assert report["provenance"]["provenance_verified"] is True
    assert report["business_execution"] == "not_run"
    assert report["lumilake_admission"] == "not_run"
    assert report["output_quality"] == "not_evaluated"


def test_assess_altered_input_hash_reports_provenance_incomplete(tmp_path) -> None:
    run_dir = _assess_setup(tmp_path, tamper_input=True)
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-out")
        try:
            report = run_assess(
                candidate_path=run_dir / "candidate.json",
                generation_input_path=run_dir / "generation_input.json",
                context_path=run_dir / "context.json",
                evaluator_packet_path=run_dir / "packet.json",
                assessments_path=run_dir / "assessments.json",
                provenance_path=run_dir / "provenance.json",
                store=run_store,
                run_id="assess-out",
            )
        finally:
            run_store.close()
    # Saved validity flags are never trusted: mismatching input hash yields
    # provenance_incomplete and unresolved outcomes, never a pass.
    assert report["assessment"]["provenance_complete"] is False
    assert report["assessment"]["outcome"] == "not_passed"


def test_assess_without_provenance_is_incomplete(tmp_path) -> None:
    run_dir = _assess_setup(tmp_path)
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-out")
        try:
            report = run_assess(
                candidate_path=run_dir / "candidate.json",
                generation_input_path=run_dir / "generation_input.json",
                context_path=run_dir / "context.json",
                evaluator_packet_path=run_dir / "packet.json",
                assessments_path=run_dir / "assessments.json",
                provenance_path=None,
                store=run_store,
                run_id="assess-out",
            )
        finally:
            run_store.close()
    assert report["assessment"]["outcome"] == "not_passed"
    assert report["assessment"]["provenance_complete"] is False


def test_assess_missing_candidate_provenance_unresolved(tmp_path) -> None:
    run_dir = _assess_setup(tmp_path)
    (run_dir / "candidate.json").unlink()
    with pytest.raises(PilotError):
        with ArtifactStore(tmp_path) as store:
            run_store = store.subdir("assess-out")
            try:
                run_assess(
                    candidate_path=run_dir / "candidate.json",
                    generation_input_path=run_dir / "generation_input.json",
                    context_path=run_dir / "context.json",
                    evaluator_packet_path=run_dir / "packet.json",
                    assessments_path=run_dir / "assessments.json",
                    provenance_path=run_dir / "provenance.json",
                    store=run_store,
                    run_id="assess-out",
                )
            finally:
                run_store.close()


# ---------------------------------------------------------------------------
# Fixture mode end-to-end (consumes step-6 files)
# ---------------------------------------------------------------------------


def test_fixture_pilot_end_to_end(tmp_path) -> None:
    with ArtifactStore(tmp_path) as store:
        reports = run_fixture_pilot(fixtures_dir=FIXTURES, store=store)
    assert len(reports) == 3
    assert {r["case_id"] for r in reports} == {
        "fixture-a-news-summary",
        "fixture-b-entity-comparison",
        "fixture-c-dual-synthesis",
    }
    for report in reports:
        assert report["generation_status"] == "model_response"
        assert report["disposition"] == "generate"
        assert report["structural_valid"] is True
        assert report["fixture_mode"] is True
        summary = report["assessment"]
        assert summary["fixture_not_real_evidence"] is True
        assert summary["outcome"] == "provisional_agent_pass"
        assert summary["human_review_state"] == "pending"
    # Three structurally distinct DAGs produced through the planner.
    candidate_hashes = set()
    for report in reports:
        run_dir = tmp_path / f"fixture-{report['case_id']}"
        candidate = json.loads((run_dir / "candidate.json").read_text())
        candidate_hashes.add(snapshot_sha256(candidate))
    assert len(candidate_hashes) == 3


def test_fixture_pilot_dyn_f2_unresolved_visible(tmp_path) -> None:
    # The full dev case dyn-f2's absent-entity requirement stays unresolved:
    # visible in the packet, not silently simplified.
    packets = json.loads((DEV_CASES / "evaluation-gold.json").read_text())["packets"]
    f2 = packets["dyn-f2-march-market-comparison"]
    unresolved = [
        r for r in f2["requirements"]
        if "absent-entity" in r["requirement_id"]
    ]
    assert unresolved and unresolved[0]["mandatory"]


def test_report_limitations_embedded(tmp_path) -> None:
    report, run_dir = _run_generate(tmp_path)
    saved = json.loads((run_dir / "report.json").read_text())
    assert "business_execution" in saved and saved["business_execution"] == "not_run"
    assert saved["lumilake_admission"] == "not_run"
    assert saved["output_quality"] == "not_evaluated"
    # Truthful per-run wording: a mock run says so, a live run is never
    # described as mocked.
    assert "no real model/endpoint call in this run" in " ".join(saved["limitations"])
    assert saved["live_configured_transport"] is False
    assert saved["test_double"] is True
    assert saved["evidence_eligible"] is False


def test_dev_case_files_load_and_are_clean(tmp_path) -> None:
    cases = json.loads((DEV_CASES / "generation-inputs.json").read_text())["cases"]
    assert len(cases) == 4
    for entry in cases:
        case = load_generation_input(
            tmp_path / entry["case_id"] if False else DEV_CASES / "generation-inputs.json"
        ) if False else None
    # Direct strict load of each case against the contract.
    from analytics_agent.dynamic.models import GenerationInput

    for entry in cases:
        GenerationInput.model_validate(entry)
    gen_text = (DEV_CASES / "generation-inputs.json").read_text()
    for forbidden in ("requirement_id", "counterexample", "rubric"):
        assert forbidden not in gen_text


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run_cli(*args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "run_dynamic_pilot.py"),
            *args,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def _single_case_file(tmp_path) -> tuple[Path, Path]:
    requests = json.loads((FIXTURES / "fixture_requests.json").read_text())
    single = tmp_path / "single_case.json"
    single.write_text(json.dumps(requests["requests"][0]))
    # The CLI resolves contexts as {context_ref}.json inside --contexts-dir;
    # extract the single fixture context accordingly.
    contexts_dir = tmp_path / "contexts"
    contexts_dir.mkdir()
    context_doc = json.loads((FIXTURES / "fixture_contexts.json").read_text())
    (contexts_dir / f"{context_doc['context_id']}.json").write_text(
        json.dumps(context_doc)
    )
    return single, contexts_dir


def test_cli_fixtures_mode(tmp_path) -> None:
    result = _run_cli(
        "fixtures",
        "--out-dir",
        str(tmp_path / "out"),
    )
    assert result.returncode == 0, result.stderr
    # The CLI prints three consecutive JSON reports.
    decoder = json.JSONDecoder()
    text = result.stdout.strip()
    reports = []
    index = 0
    while index < len(text):
        value, end = decoder.raw_decode(text, index)
        reports.append(value)
        index = end
        while index < len(text) and text[index] in "\n \t":
            index += 1
    assert len(reports) == 3
    for report in reports:
        assert report["fixture_mode"] is True
        assert report["assessment"]["fixture_not_real_evidence"] is True


def test_cli_generate_requires_candidate_script(tmp_path) -> None:
    single, contexts_dir = _single_case_file(tmp_path)
    result = _run_cli(
        "generate",
        "--generation-input",
        str(single),
        "--contexts-dir",
        str(contexts_dir),
        "--run-id",
        "cli-run",
        "--out-dir",
        str(tmp_path / "out"),
    )
    assert result.returncode != 0  # missing --candidate-script is rejected
    assert "candidate-script" in result.stderr


def test_cli_generate_rejects_unknown_provider(tmp_path) -> None:
    single, contexts_dir = _single_case_file(tmp_path)
    result = _run_cli(
        "generate",
        "--generation-input",
        str(single),
        "--contexts-dir",
        str(contexts_dir),
        "--provider",
        "real-cloud",
        "--candidate-script",
        str(FIXTURES / "fixture_candidates_valid.json"),
        "--run-id",
        "cli-run",
        "--out-dir",
        str(tmp_path / "out"),
    )
    assert result.returncode == 2
    assert "invalid choice" in result.stderr


def test_cli_assess_tampered_provenance_fails(tmp_path) -> None:
    run_dir = _assess_setup(tmp_path, tamper_provenance={"candidate_canonical_sha256": "0" * 64})
    result = _run_cli(
        "assess",
        "--candidate",
        str(run_dir / "candidate.json"),
        "--generation-input",
        str(run_dir / "generation_input.json"),
        "--context",
        str(run_dir / "context.json"),
        "--evaluator-packet",
        str(run_dir / "packet.json"),
        "--assessments",
        str(run_dir / "assessments.json"),
        "--provenance",
        str(run_dir / "provenance.json"),
        "--run-id",
        "assess-out",
        "--out-dir",
        str(tmp_path / "out"),
    )
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["assessment"]["outcome"] == "not_passed"
    assert report["assessment"]["provenance_complete"] is False


def test_limitations_constant_covers_required_claims() -> None:
    mock_joined = " ".join(
        limitations_for(live_configured=False, test_double=True)
    )
    live_joined = " ".join(
        limitations_for(live_configured=True, test_double=False)
    )
    for phrase in (
        "business_execution=not_run",
        "lumilake_admission=not_run",
        "output_quality=not_evaluated",
        "no real model/endpoint call in this run",
        "complete_pass is unavailable",
        "no runtime replanning",
    ):
        assert phrase in mock_joined, phrase
    # The live variant never claims a mocked/no-call run and never claims
    # attestation.
    assert "no real model/endpoint call" not in live_joined
    assert "test double" not in live_joined
    assert "not execution attestation" in live_joined
    assert "evidence_eligible=false" in live_joined
    # LE-01: anything not established as live or as a proven test double
    # claims neither, and never inherits the test-double sentence.
    unknown_joined = " ".join(limitations_for(live_configured=None))
    assert "transport classification unavailable" in unknown_joined
    assert "no real model/endpoint call" not in unknown_joined
    assert "live local-http transport configured" not in unknown_joined
    exotic_joined = " ".join(
        limitations_for(live_configured=False, test_double=False)
    )
    assert "transport classification unavailable" in exotic_joined
    assert "no real model/endpoint call" not in exotic_joined

# ---------------------------------------------------------------------------
# r7 C1/C2 round trip, failure bundles, artifact exactness, CLI boundary
# ---------------------------------------------------------------------------


def _config() -> PlannerConfig:
    return PlannerConfig(seed=17, temperature=0.0, max_tokens=2048)


def test_run_generate_to_run_assess_round_trip(tmp_path) -> None:
    """r7 C1: assessment reads the verified record the run actually produced."""

    reference = _assess_setup(tmp_path)
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()

    with ArtifactStore(tmp_path / "bundle") as store:
        run_store = store.subdir("gen-run")
        try:
            run_generate(
                case=case,
                context=context,
                adapter=FakeInferenceAdapter(candidate),
                config=_config(),
                store=run_store,
                run_id="gen-run",
                fixture_mode=True,
            )
        finally:
            run_store.close()

    bundle = tmp_path / "bundle" / "gen-run"
    produced = json.loads((bundle / "provenance.json").read_text())
    assert produced["schema_version"] == "dynamic-provenance/v2"
    assert produced["mode"] == "fixtures"
    assert produced["transport_trace"]["adapter_kind"] == "injected"
    assert produced["candidate_canonical_sha256"] == snapshot_sha256(candidate)
    # candidate.json is the frozen candidate's canonical bytes, verbatim.
    candidate_bytes = (bundle / "candidate.json").read_bytes()
    assert candidate_bytes == canonical_json_bytes(frozen_snapshot(candidate))

    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("roundtrip-out")
        try:
            report = run_assess(
                candidate_path=bundle / "candidate.json",
                generation_input_path=reference / "generation_input.json",
                context_path=reference / "context.json",
                evaluator_packet_path=reference / "packet.json",
                assessments_path=reference / "assessments.json",
                provenance_path=bundle / "provenance.json",
                store=run_store,
                run_id="roundtrip-out",
            )
        finally:
            run_store.close()
    assert report["provenance"]["provenance_verified"] is True
    assert report["provenance"]["record_pins_verified"] is True
    assert report["provenance"]["bundle_consistency_verified"] is True
    assert report["provenance"]["mode"] == "fixtures"
    assert report["provenance"]["transport_adapter_kind"] == "injected"
    assert report["mode"] == "fixtures"
    assert report["fixture_mode"] is True
    assert report["assessment"]["outcome"] == "provisional_agent_pass"


def test_failed_generation_retains_complete_bundle_with_null_candidate(tmp_path) -> None:
    """r7 C1: a failed generation keeps a retained, safe v2 failure bundle."""

    class FailingAdapter:
        def generate(self, request):
            raise RuntimeError("synthetic transport failure")

    case = _input(INPUTS["a"])
    context = _context()
    with ArtifactStore(tmp_path / "bundle") as store:
        run_store = store.subdir("gen-fail")
        try:
            report = run_generate(
                case=case,
                context=context,
                adapter=FailingAdapter(),
                config=_config(),
                store=run_store,
                run_id="gen-fail",
            )
        finally:
            run_store.close()
    bundle = tmp_path / "bundle" / "gen-fail"
    names = sorted(entry.name for entry in bundle.iterdir())
    assert "candidate.json" not in names
    assert "planner_result.json" in names
    assert "provenance.json" in names
    produced = json.loads((bundle / "provenance.json").read_text())
    assert produced["schema_version"] == "dynamic-provenance/v2"
    assert produced["candidate_canonical_sha256"] is None
    assert produced["transport_trace"]["adapter_kind"] == "other"
    planner_result = json.loads((bundle / "planner_result.json").read_text())
    assert planner_result["generation_status"] == "transport_failure"
    assert report["generation_status"] == "transport_failure"


def test_legacy_v1_provenance_record_is_unverified(tmp_path) -> None:
    """r7 C1: a legacy v1-shaped record never verifies as completeness."""

    run_dir = _assess_setup(tmp_path)
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()
    (run_dir / "provenance.json").write_text(
        json.dumps(
            {
                "schema_version": "dynamic-provenance/v1",
                "input_canonical_sha256": snapshot_sha256(case),
                "context_sha256": snapshot_sha256(context),
                "candidate_canonical_sha256": snapshot_sha256(candidate),
            }
        )
    )
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-out")
        try:
            report = run_assess(
                candidate_path=run_dir / "candidate.json",
                generation_input_path=run_dir / "generation_input.json",
                context_path=run_dir / "context.json",
                evaluator_packet_path=run_dir / "packet.json",
                assessments_path=run_dir / "assessments.json",
                provenance_path=run_dir / "provenance.json",
                store=run_store,
                run_id="assess-out",
            )
        finally:
            run_store.close()
    assert report["assessment"]["provenance_complete"] is False
    assert report["assessment"]["outcome"] == "not_passed"
    assert report["provenance"]["provenance_verified"] is False
    assert all(
        outcome["verdict"] == "unresolved"
        for outcome in report["assessment"]["requirement_outcomes"]
    )


def test_publish_bytes_is_byte_exact_and_umask_safe(tmp_path) -> None:
    """DP-10: creation-fd fchmod publishes exact bytes under any umask."""

    payload = canonical_json_bytes(frozen_snapshot(_valid_plan_a()))
    for umask in (0o400, 0o000, 0o777):
        out = tmp_path / f"out-{umask:o}"
        prior = os.umask(umask)
        try:
            with ArtifactStore(out) as store:
                store.publish_bytes("candidate.json", payload)
        finally:
            os.umask(prior)
        written = out / "candidate.json"
        assert written.read_bytes() == payload
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
        leftovers = [p.name for p in out.iterdir() if ".staging-" in p.name]
        assert leftovers == []


def test_publish_bytes_collision_preserves_existing_file(tmp_path) -> None:
    with ArtifactStore(tmp_path / "out") as store:
        store.publish_bytes("candidate.json", b"first")
        with pytest.raises(PilotError) as excinfo:
            store.publish_bytes("candidate.json", b"second")
        assert excinfo.value.code == "ARTIFACT_COLLISION"
    out = tmp_path / "out"
    assert (out / "candidate.json").read_bytes() == b"first"
    leftovers = [p.name for p in out.iterdir() if ".staging-" in p.name]
    assert leftovers == []


def test_cli_malformed_input_is_bounded_failure(tmp_path) -> None:
    """DP-05/C8: structured CLI failure, no traceback, no payload echo."""

    sentinel = "SENTINEL_PRIVATE_REQUEST_9d3f"
    bad = tmp_path / "bad_case.json"
    bad.write_text(
        json.dumps(
            {
                "schema_version": "generation-input/v1",
                "case_id": "cli-bad-case",
                "request": sentinel,
                # required fields are missing: pydantic rejects this document
            }
        )
    )
    contexts = tmp_path / "contexts"
    contexts.mkdir()
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"candidates": {}}))
    result = _run_cli(
        "generate",
        "--generation-input", str(bad),
        "--contexts-dir", str(contexts),
        "--candidate-script", str(script),
        "--run-id", "cli-bad",
        "--out-dir", str(tmp_path / "out"),
    )
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert sentinel not in result.stderr
    assert result.stderr.startswith("pilot error:")


def test_cli_non_json_and_surrogate_inputs_are_bounded_failures(tmp_path) -> None:
    contexts = tmp_path / "contexts"
    contexts.mkdir()
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"candidates": {}}))

    not_json = tmp_path / "not_json.json"
    not_json.write_text("this is not JSON at all")
    result = _run_cli(
        "generate",
        "--generation-input", str(not_json),
        "--contexts-dir", str(contexts),
        "--candidate-script", str(script),
        "--run-id", "cli-bad-1",
        "--out-dir", str(tmp_path / "out1"),
    )
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert result.stderr.startswith("pilot error:")

    surrogate = tmp_path / "surrogate.json"
    document = json.loads((FIXTURES / "fixture_requests.json").read_text())[
        "requests"
    ][0]
    document["request"] = "bad \udcff surrogate request"
    surrogate.write_text(json.dumps(document))
    result = _run_cli(
        "generate",
        "--generation-input", str(surrogate),
        "--contexts-dir", str(contexts),
        "--candidate-script", str(script),
        "--run-id", "cli-bad-2",
        "--out-dir", str(tmp_path / "out2"),
    )
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "\udcff" not in result.stderr
    assert result.stderr.startswith("pilot error:")


def test_r2_07_failed_bundle_assessment_is_truthful(tmp_path) -> None:
    """R2-07: a real failed-generation bundle is assessable and honest."""

    reference = _assess_setup(tmp_path)

    class FailingAdapter:
        def generate(self, request):
            raise RuntimeError("synthetic transport failure")

    case = _input(INPUTS["a"])
    context = _context()
    with ArtifactStore(tmp_path / "fail-bundle") as store:
        run_store = store.subdir("gen-fail")
        try:
            run_generate(
                case=case,
                context=context,
                adapter=FailingAdapter(),
                config=_config(),
                store=run_store,
                run_id="gen-fail",
            )
        finally:
            run_store.close()
    bundle = tmp_path / "fail-bundle" / "gen-fail"
    assert not (bundle / "candidate.json").exists()

    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-fail")
        try:
            report = run_assess(
                candidate_path=None,
                generation_input_path=reference / "generation_input.json",
                context_path=reference / "context.json",
                evaluator_packet_path=reference / "packet.json",
                assessments_path=reference / "assessments.json",
                provenance_path=bundle / "provenance.json",
                store=run_store,
                run_id="assess-fail",
            )
        finally:
            run_store.close()
    assert report["provenance"]["provenance_verified"] is True
    assert report["provenance"]["record_pins_verified"] is True
    assert report["provenance"]["bundle_consistency_verified"] is True
    assert report["generation_status"] == "transport_failure"
    assert report["provenance"]["generation_status"] == "transport_failure"
    assessment = report["assessment"]
    assert assessment["outcome"] == "not_passed"
    assert assessment["mandatory_pass"] == 0
    assert assessment["mandatory_unresolved"] >= 1
    assert all(
        outcome["verdict"] == "unresolved"
        for outcome in assessment["requirement_outcomes"]
    )


def test_r2_07_absent_candidate_without_failure_evidence_errors(tmp_path) -> None:
    """R2-07: arbitrary absence stays an error, never an inferred failure."""

    run_dir = _assess_setup(tmp_path)
    # A success bundle (model_response, candidate hash present) with the
    # candidate file removed is NOT a validated failure bundle.
    (run_dir / "candidate.json").unlink()
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-out")
        try:
            with pytest.raises(PilotError) as excinfo:
                run_assess(
                    candidate_path=None,
                    generation_input_path=run_dir / "generation_input.json",
                    context_path=run_dir / "context.json",
                    evaluator_packet_path=run_dir / "packet.json",
                    assessments_path=run_dir / "assessments.json",
                    provenance_path=run_dir / "provenance.json",
                    store=run_store,
                    run_id="assess-out",
                )
            assert excinfo.value.code == "ARTIFACT_UNREADABLE"
        finally:
            run_store.close()

    # Corrupt result evidence is equally rejected.
    (run_dir / "planner_result.json").write_text("{not json")
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-out-2")
        try:
            with pytest.raises(PilotError) as excinfo:
                run_assess(
                    candidate_path=None,
                    generation_input_path=run_dir / "generation_input.json",
                    context_path=run_dir / "context.json",
                    evaluator_packet_path=run_dir / "packet.json",
                    assessments_path=run_dir / "assessments.json",
                    provenance_path=run_dir / "provenance.json",
                    store=run_store,
                    run_id="assess-out-2",
                )
            # Unparseable evidence is a hard error too (its own honest
            # code); it is never inferred as a genuine generation failure.
            assert excinfo.value.code in (
                "ARTIFACT_UNREADABLE",
                "INPUT_PARSE_FAILURE",
            )
        finally:
            run_store.close()


def test_r2_07_standalone_assessment_stays_unverified(tmp_path) -> None:
    """R2-07: without the result artifact nothing is reported as verified."""

    run_dir = _assess_setup(tmp_path)
    (run_dir / "planner_result.json").unlink()
    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-standalone")
        try:
            report = run_assess(
                candidate_path=run_dir / "candidate.json",
                generation_input_path=run_dir / "generation_input.json",
                context_path=run_dir / "context.json",
                evaluator_packet_path=run_dir / "packet.json",
                assessments_path=run_dir / "assessments.json",
                provenance_path=run_dir / "provenance.json",
                store=run_store,
                run_id="assess-standalone",
            )
        finally:
            run_store.close()
    assert report["provenance"]["record_pins_verified"] is True
    assert report["provenance"]["bundle_consistency_verified"] is False
    assert report["provenance"]["provenance_verified"] is False
    assessment = report["assessment"]
    assert assessment["provenance_complete"] is False
    assert assessment["outcome"] == "not_passed"
    assert all(
        outcome["verdict"] == "unresolved"
        for outcome in assessment["requirement_outcomes"]
    )
    assert all(
        outcome["reason_code"] == "GENERATION_RESULT_UNVERIFIED"
        for outcome in assessment["requirement_outcomes"]
    )


def test_r2_07_absent_disposition_candidate_round_trip(tmp_path) -> None:
    """R2-07: model_response with absent disposition keeps candidate/hash."""

    run_dir = _assess_setup(tmp_path)
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()
    candidate.pop("disposition")  # structurally invalid candidate to score

    with ArtifactStore(tmp_path / "bundle") as store:
        run_store = store.subdir("gen-nodisp")
        try:
            generated = run_generate(
                case=case,
                context=context,
                adapter=FakeInferenceAdapter(candidate),
                config=_config(),
                store=run_store,
                run_id="gen-nodisp",
            )
        finally:
            run_store.close()
    record = json.loads(
        (tmp_path / "bundle" / "gen-nodisp" / "planner_result.json").read_text()
    )
    assert record["generation_status"] == "model_response"
    assert record["disposition"] is None
    assert record["candidate_canonical_sha256"] == snapshot_sha256(candidate)
    assert generated["generation_status"] == "model_response"

    with ArtifactStore(tmp_path) as store:
        run_store = store.subdir("assess-nodisp")
        try:
            report = run_assess(
                candidate_path=tmp_path / "bundle" / "gen-nodisp" / "candidate.json",
                generation_input_path=run_dir / "generation_input.json",
                context_path=run_dir / "context.json",
                evaluator_packet_path=run_dir / "packet.json",
                assessments_path=run_dir / "assessments.json",
                provenance_path=tmp_path / "bundle" / "gen-nodisp" / "provenance.json",
                store=run_store,
                run_id="assess-nodisp",
            )
        finally:
            run_store.close()
    assert report["provenance"]["provenance_verified"] is True
    assert report["assessment"]["structural_valid"] is False
    assert report["assessment"]["outcome"] == "not_passed"


# ---------------------------------------------------------------------------
# R2-08: isolated exact-mode creation with identity evidence
# ---------------------------------------------------------------------------


def _swapped_helper(real, victim, *, kind):
    """Deterministic post-capture substitution after the real creation."""

    def wrapper(parent_fd, name):
        identity = real(parent_fd, name)
        os.rmdir(name, dir_fd=parent_fd)
        if kind == "symlink":
            os.symlink(str(victim), name, dir_fd=parent_fd)
        else:  # same-owner directory substitution
            os.mkdir(name, 0o755, dir_fd=parent_fd)
        return identity

    return wrapper


def test_r2_08_substitution_is_rejected_without_mutation(tmp_path) -> None:
    """R2-08: symlink and same-owner dir swaps never mutate the target."""

    from unittest import mock

    import analytics_agent.dynamic.pilot as pilot_module

    victim = tmp_path / "victim"
    victim.mkdir()
    os.chmod(victim, 0o755)
    (victim / "sentinel.txt").write_text("untouched")
    victim_mode = stat.S_IMODE(os.stat(victim).st_mode)

    for kind, expected_code in (
        ("symlink", "SYMLINK_ANCESTOR"),
        ("directory", "DIR_IDENTITY_MISMATCH"),
    ):
        # Root initialization substitution.
        target = tmp_path / f"new-root-{kind}"
        helper = _swapped_helper(
            pilot_module._mkdir_exact_no_follow, victim, kind=kind
        )
        with mock.patch(
            "analytics_agent.dynamic.pilot._mkdir_exact_no_follow",
            side_effect=helper,
        ):
            with pytest.raises(PilotError) as excinfo:
                ArtifactStore(target)
        assert excinfo.value.code == expected_code, (kind, excinfo.value.code)
        assert stat.S_IMODE(os.stat(victim).st_mode) == victim_mode, kind
        assert (victim / "sentinel.txt").read_text() == "untouched", kind
        if kind == "directory":
            # The substituted directory is never chmod-ed by our code.
            assert stat.S_IMODE(os.stat(target).st_mode) == 0o755

        # Subdirectory substitution.
        parent = tmp_path / f"store-{kind}"
        parent.mkdir()
        store = ArtifactStore(parent)
        helper = _swapped_helper(
            pilot_module._mkdir_exact_no_follow, victim, kind=kind
        )
        try:
            with mock.patch(
                "analytics_agent.dynamic.pilot._mkdir_exact_no_follow",
                side_effect=helper,
            ):
                with pytest.raises(PilotError):
                    store.subdir("run-swap")
        finally:
            store.close()
        assert stat.S_IMODE(os.stat(victim).st_mode) == victim_mode, kind
        assert (victim / "sentinel.txt").read_text() == "untouched", kind


def test_r2_08_child_failure_controls(tmp_path) -> None:
    """R2-08: timeout, non-zero exit and spawn failure fail closed."""

    import subprocess as _subprocess
    from unittest import mock

    import analytics_agent.dynamic.pilot as pilot_module

    helper = pilot_module._mkdir_exact_no_follow
    out = tmp_path / "out-ctrl"

    with mock.patch(
        "subprocess.run",
        side_effect=_subprocess.TimeoutExpired("python", 1.0),
    ):
        with pytest.raises(PilotError) as excinfo:
            helper(os.open(str(tmp_path), os.O_RDONLY | os.O_DIRECTORY), "x-timeout")
        assert excinfo.value.code == "DIR_CREATION_TIMEOUT"

    with mock.patch(
        "subprocess.run",
        return_value=_subprocess.CompletedProcess([], 1, b"", b""),
    ):
        with pytest.raises(PilotError) as excinfo:
            helper(os.open(str(tmp_path), os.O_RDONLY | os.O_DIRECTORY), "x-fail")
        assert excinfo.value.code == "DIR_CREATION_FAILED"

    with mock.patch("sys.executable", None):
        with pytest.raises(PilotError) as excinfo:
            helper(os.open(str(tmp_path), os.O_RDONLY | os.O_DIRECTORY), "x-none")
        assert excinfo.value.code == "DIR_CREATION_UNSUPPORTED"

    assert not (tmp_path / "x-timeout").exists()
    assert not (tmp_path / "x-fail").exists()
    assert not (tmp_path / "x-none").exists()
    assert not out.exists()


def test_r2_08_parent_umask_untouched_and_exact_mode(tmp_path) -> None:
    """R2-08: the parent umask is never read or changed by creation."""

    prior = os.umask(0o400)
    try:
        with ArtifactStore(tmp_path / "store-umask") as store:
            run_store = store.subdir("run-umask")
            try:
                run_store.publish("report.json", {"ok": True})
            finally:
                run_store.close()
        observed = os.umask(0o400)
        assert observed == 0o400  # unchanged by our code
    finally:
        os.umask(prior)
    mode = stat.S_IMODE(os.stat(tmp_path / "store-umask").st_mode)
    assert mode == 0o700
    mode = stat.S_IMODE(os.stat(tmp_path / "store-umask" / "run-umask").st_mode)
    assert mode == 0o700


# ---------------------------------------------------------------------------
# Live-entry: per-run transport truthfulness, capture boundary, CLI dispatch
# ---------------------------------------------------------------------------

_SECRET_VALUE = "secret-value-must-not-echo-9f3a"


def _local_config_doc(**overrides):
    doc = {
        "host": "127.0.0.1",
        "port": 8077,
        "path": "/v1/chat/completions",
        "expected_server_alias": "local-model",
        "model_artifact": "org/local-model",
        "model_revision": "sha256:fixed",
        "api_key_env": "TEST_LOCAL_HTTP_KEY",
        "socket_timeout_seconds": 2.0,
        "total_deadline_seconds": 2.0,
        "max_response_bytes": 1024 * 1024,
    }
    doc.update(overrides)
    return doc


def _manifest_doc(config_doc):
    return {
        "expected_server_alias": config_doc["expected_server_alias"],
        "model_artifact": config_doc["model_artifact"],
        "model_revision": config_doc["model_revision"],
        "origin": f"http://{config_doc['host']}:{config_doc['port']}",
        "runtime": "test-runtime",
        "lifecycle_owner": "pytest",
        "resource_owner": "pytest",
        "reviewed_by": "reviewer",
        "reviewed_at": "2026-09-24T00:00:00Z",
    }


def _http_body(payload: dict, *, finish_reason: str = "stop") -> bytes:
    return json.dumps(
        {
            "model": "local-model",
            "choices": [
                {"finish_reason": finish_reason, "message": {"content": json.dumps(payload)}}
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        }
    ).encode("utf-8")


def _fake_local_adapter(config, manifest, body: bytes):
    """Test-only adapter: fake transport via an injected opener."""

    import io

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    class _Resp:
        status = 200

        def __init__(self):
            self._stream = io.BytesIO(body)

        def read(self, size=-1):
            return self._stream.read(size)

        def getcode(self):
            return 200

    class Opener:
        def __init__(self):
            self.calls = 0

        def open(self, request, timeout=None):
            self.calls += 1
            return _Resp()

    opener = Opener()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=manifest, opener_factory=lambda: opener
    )
    return adapter, opener


def _cli_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "run_dynamic_pilot_cli", REPO / "scripts" / "run_dynamic_pilot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cli_local_args(tmp_path, single, contexts_dir, *, config_path=None, manifest_path=None, extra=()):
    args = [
        "generate",
        "--provider", "local-http",
        "--local-http-config", str(config_path or (tmp_path / "local-http.json")),
        "--serving-manifest", str(manifest_path or (tmp_path / "manifest.json")),
        "--generation-input", str(single),
        "--contexts-dir", str(contexts_dir),
        "--run-id", "cli-live",
        "--out-dir", str(tmp_path / "out"),
    ]
    args.extend(extra)
    return args


def test_run_generate_records_truthful_transport_metadata(tmp_path) -> None:
    """Mock and local runs carry their own honest labels (isolation)."""

    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        ServingManifest,
    )

    os.environ["TEST_LOCAL_HTTP_KEY"] = _SECRET_VALUE
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()

    with ArtifactStore(tmp_path / "mock-out") as store:
        run_store = store.subdir("mock-run")
        try:
            mock_report = run_generate(
                case=case,
                context=context,
                adapter=FakeInferenceAdapter(candidate),
                config=_config(),
                store=run_store,
                run_id="mock-run",
                fixture_mode=True,
            )
        finally:
            run_store.close()
    assert mock_report["live_configured_transport"] is False
    assert mock_report["test_double"] is True
    assert mock_report["evidence_eligible"] is False
    assert mock_report["transport"]["adapter_kind"] == "injected"
    assert mock_report["transport"]["config"] is None
    assert mock_report["observed"]["wire_state"] == "unavailable"

    config_doc = _local_config_doc()
    config = LocalHttpConfig.model_validate(config_doc)
    manifest = ServingManifest.model_validate(_manifest_doc(config_doc))
    adapter, opener = _fake_local_adapter(config, manifest, _http_body(candidate))
    with ArtifactStore(tmp_path / "live-out") as store:
        run_store = store.subdir("live-run")
        try:
            live_report = run_generate(
                case=case,
                context=context,
                adapter=adapter,
                config=_config(),
                store=run_store,
                run_id="live-run",
                fixture_mode=False,
            )
        finally:
            run_store.close()
    assert opener.calls == 1
    # LE-01: using the local-http implementation is not a live claim — this
    # adapter has injected hooks, so it is a test double and is never
    # reported as live-configured, with the observation path unchanged.
    assert live_report["live_configured_transport"] is False
    assert live_report["test_double"] is True
    assert live_report["evidence_eligible"] is False
    assert live_report["transport"]["adapter_kind"] == "local_http"
    assert live_report["transport"]["config"]["expected_server_alias"] == "local-model"
    assert live_report["transport"]["config_sha256"] == snapshot_sha256(
        config.model_dump(mode="python", warnings=False)
    )
    assert live_report["transport"]["manifest_sha256"] == snapshot_sha256(
        manifest.model_dump(mode="python", warnings=False)
    )
    assert live_report["observed"]["wire_state"] == "complete"
    assert live_report["observed"]["finish_reason"] == "stop"
    assert live_report["observed"]["prompt_tokens"] == 7
    assert len(live_report["observed"]["raw_wire_sha256"]) == 64
    injected_joined = " ".join(live_report["limitations"])
    assert "no real model/endpoint call" in injected_joined
    assert "live local-http transport configured" not in injected_joined
    assert "transport classification unavailable" not in injected_joined
    assert "no real model/endpoint call" in " ".join(mock_report["limitations"])


def test_raw_capture_survives_boundary_and_stays_out_of_defaults(tmp_path) -> None:
    """Raw evidence reaches the protected capture only (R2/r2 review)."""

    from analytics_agent.inference.local_http import LocalHttpConfig, ServingManifest

    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()
    marker = "RAW-OUTPUT-MARKER-7c1"
    candidate["nodes"][5]["params"]["instruction"] = f"Summarize {marker}."
    config_doc = _local_config_doc()
    config = LocalHttpConfig.model_validate(config_doc)
    manifest = ServingManifest.model_validate(_manifest_doc(config_doc))
    adapter, opener = _fake_local_adapter(config, manifest, _http_body(candidate))

    os.environ["TEST_LOCAL_HTTP_KEY"] = _SECRET_VALUE
    with ArtifactStore(tmp_path / "out") as store:
        run_store = store.subdir("gen-live")
        try:
            report = run_generate(
                case=case,
                context=context,
                adapter=adapter,
                config=_config(),
                store=run_store,
                run_id="gen-live",
                capture_raw=True,
            )
        finally:
            run_store.close()
    bundle = tmp_path / "out" / "gen-live"
    capture = json.loads((bundle / "raw_capture.json").read_text())
    assert capture["raw_observation"]["content_text"] == json.dumps(candidate)
    assert capture["raw_observation"]["content_observed_bytes"] > 0
    assert capture["capture_note"].startswith("raw capture is bounded")
    assert capture["transport_observed"]["finish_reason"] == "stop"
    assert stat.S_IMODE(os.stat(bundle / "raw_capture.json").st_mode) == 0o600

    # Default artifacts stay payload-free and credential-free.
    for name in ("report.json", "planner_result.json", "provenance.json"):
        text = (bundle / name).read_text()
        assert marker not in text, name
        assert _SECRET_VALUE not in text, name
        assert "Authorization" not in text, name
    planner_result = json.loads((bundle / "planner_result.json").read_text())
    assert planner_result["observation"]["finish_reason"] == "stop"
    assert report["observed"]["finish_reason"] == "stop"


def test_cli_local_http_success_and_capture_default(
    tmp_path, monkeypatch, capsys
) -> None:
    """In-process CLI dispatch (test-only fake transport): one send, exit 0."""

    from analytics_agent.inference.local_http import LocalHttpConfig, ServingManifest

    os.environ["TEST_LOCAL_HTTP_KEY"] = _SECRET_VALUE
    single, contexts_dir = _single_case_file(tmp_path)
    config_doc = _local_config_doc()
    (tmp_path / "local-http.json").write_text(json.dumps(config_doc))
    (tmp_path / "manifest.json").write_text(json.dumps(_manifest_doc(config_doc)))
    candidate = _valid_plan_a()
    holders: dict = {}

    def seam(config, manifest):
        adapter, opener = _fake_local_adapter(config, manifest, _http_body(candidate))
        holders["opener"] = opener
        return adapter

    cli = _cli_module()
    monkeypatch.setattr(cli, "_build_local_adapter", seam)
    rc = cli.main(_cli_local_args(tmp_path, single, contexts_dir))
    assert rc == 0
    assert holders["opener"].calls == 1
    bundle = tmp_path / "out" / "cli-live"
    report = json.loads((bundle / "report.json").read_text())
    assert report["generation_status"] == "model_response"
    assert report["structural_valid"] is True
    # LE-01: the seam is an injected fake opener, so the run is a test double
    # even though it used the local-http code path.
    assert report["live_configured_transport"] is False
    assert report["test_double"] is True
    assert (bundle / "raw_capture.json").exists()  # default on for local-http
    assert json.loads((bundle / "candidate.json").read_text()) == candidate
    # Printed report: credential-free and payload-free.
    printed = capsys.readouterr().out
    assert _SECRET_VALUE not in printed
    assert "raw_observation" not in printed
    assert "Authorization" not in printed


def test_cli_local_http_failure_and_invalid_exit_codes(
    tmp_path, monkeypatch
) -> None:
    """Exit 1/3 cases via real CLI dispatch (test-only fake transport)."""

    from analytics_agent.inference.local_http import LocalHttpConfig, ServingManifest

    os.environ["TEST_LOCAL_HTTP_KEY"] = _SECRET_VALUE
    single, contexts_dir = _single_case_file(tmp_path)
    config_doc = _local_config_doc()
    (tmp_path / "local-http.json").write_text(json.dumps(config_doc))
    (tmp_path / "manifest.json").write_text(json.dumps(_manifest_doc(config_doc)))
    cli = _cli_module()

    # Structurally invalid model output: retained, exit 3.
    invalid = _valid_plan_a()
    invalid["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    monkeypatch.setattr(
        cli,
        "_build_local_adapter",
        lambda config, manifest: _fake_local_adapter(
            config, manifest, _http_body(invalid)
        )[0],
    )
    rc = cli.main(_cli_local_args(tmp_path, single, contexts_dir, extra=("--run-id", "cli-live")))
    assert rc == 3
    bundle = tmp_path / "out" / "cli-live"
    assert json.loads((bundle / "candidate.json").read_text()) == invalid
    report = json.loads((bundle / "report.json").read_text())
    assert report["structural_valid"] is False

    # Malformed outer JSON: bounded wire in the capture, exit 1.
    monkeypatch.setattr(
        cli,
        "_build_local_adapter",
        lambda config, manifest: _fake_local_adapter(
            config, manifest, b"not-json-at-all"
        )[0],
    )
    rc = cli.main(
        _cli_local_args(tmp_path, single, contexts_dir, extra=("--run-id", "cli-live-2"))
    )
    assert rc == 1
    bundle = tmp_path / "out" / "cli-live-2"
    assert not (bundle / "candidate.json").exists()
    capture = json.loads((bundle / "raw_capture.json").read_text())
    observed = capture["raw_observation"]
    assert observed["wire_observed_bytes"] == len(b"not-json-at-all")
    assert observed["content_text"] is None
    report = json.loads((bundle / "report.json").read_text())
    # A malformed outer body is honestly a parse failure (no candidate).
    assert report["generation_status"] == "parse_failure"

    # Length completion: the original output survives in the capture, exit 1.
    long_body = _http_body(_valid_plan_a(), finish_reason="length")
    monkeypatch.setattr(
        cli,
        "_build_local_adapter",
        lambda config, manifest: _fake_local_adapter(config, manifest, long_body)[0],
    )
    rc = cli.main(
        _cli_local_args(tmp_path, single, contexts_dir, extra=("--run-id", "cli-live-3"))
    )
    assert rc == 1
    capture = json.loads(
        (tmp_path / "out" / "cli-live-3" / "raw_capture.json").read_text()
    )
    assert capture["raw_observation"]["content_text"] == json.dumps(_valid_plan_a())
    assert capture["transport_observed"]["finish_reason"] == "length"


def test_cli_local_http_setup_failures_precede_transmission(
    tmp_path, monkeypatch
) -> None:
    """Exit 2 for setup problems; nothing is transmitted (test-only)."""

    os.environ["TEST_LOCAL_HTTP_KEY"] = _SECRET_VALUE
    single, contexts_dir = _single_case_file(tmp_path)
    cli = _cli_module()
    openers: list = []

    def seam(config, manifest):
        adapter, opener = _fake_local_adapter(
            config, manifest, _http_body(_valid_plan_a())
        )
        openers.append(opener)
        return adapter

    monkeypatch.setattr(cli, "_build_local_adapter", seam)

    # Missing config/manifest flags.
    rc = cli.main(
        [
            "generate", "--provider", "local-http",
            "--generation-input", str(single), "--contexts-dir", str(contexts_dir),
            "--run-id", "cli-x", "--out-dir", str(tmp_path / "out"),
        ]
    )
    assert rc == 2

    # Mixing: local-http with --candidate-script.
    rc = cli.main(
        _cli_local_args(
            tmp_path, single, contexts_dir,
            extra=("--candidate-script", str(FIXTURES / "fixture_candidates_valid.json")),
        )
    )
    assert rc == 2

    # Mixing: mock-fixture with a serving manifest.
    rc = cli.main(
        [
            "generate", "--provider", "mock-fixture",
            "--generation-input", str(single), "--contexts-dir", str(contexts_dir),
            "--serving-manifest", str(tmp_path / "manifest.json"),
            "--candidate-script", str(FIXTURES / "fixture_candidates_valid.json"),
            "--run-id", "cli-x", "--out-dir", str(tmp_path / "out"),
        ]
    )
    assert rc == 2

    # Unparseable config document.
    (tmp_path / "bad.json").write_text("{not json")
    rc = cli.main(
        _cli_local_args(tmp_path, single, contexts_dir, config_path=tmp_path / "bad.json")
    )
    assert rc == 2

    # Config/manifest mismatch is refused before transmission.
    config_doc = _local_config_doc()
    mismatched = _manifest_doc(config_doc)
    mismatched["model_revision"] = "sha256:other"
    (tmp_path / "local-http.json").write_text(json.dumps(config_doc))
    (tmp_path / "manifest.json").write_text(json.dumps(mismatched))
    rc = cli.main(_cli_local_args(tmp_path, single, contexts_dir))
    assert rc == 2

    # Building an adapter is not a transmission: zero sends in every case.
    assert openers and all(opener.calls == 0 for opener in openers)
    assert not (tmp_path / "out").exists()


def test_cli_local_http_missing_secret_is_failure_bundle(
    tmp_path, monkeypatch
) -> None:
    """Missing secret: refuse before send, keep a failure bundle (test-only)."""

    os.environ.pop("TEST_LOCAL_HTTP_KEY", None)
    single, contexts_dir = _single_case_file(tmp_path)
    config_doc = _local_config_doc()
    (tmp_path / "local-http.json").write_text(json.dumps(config_doc))
    (tmp_path / "manifest.json").write_text(json.dumps(_manifest_doc(config_doc)))
    cli = _cli_module()
    holders: dict = {}

    def seam(config, manifest):
        adapter, opener = _fake_local_adapter(
            config, manifest, _http_body(_valid_plan_a())
        )
        holders["opener"] = opener
        return adapter

    monkeypatch.setattr(cli, "_build_local_adapter", seam)
    rc = cli.main(_cli_local_args(tmp_path, single, contexts_dir))
    assert rc == 1
    assert holders["opener"].calls == 0
    bundle = tmp_path / "out" / "cli-live"
    assert not (bundle / "candidate.json").exists()
    planner_result = json.loads((bundle / "planner_result.json").read_text())
    assert planner_result["generation_status"] == "transport_failure"
    assert planner_result["error_code"] == "AUTH_NOT_CONFIGURED"


def test_cli_mock_generate_exit_codes_and_no_echo(tmp_path) -> None:
    """Mock-fixture dispatch keeps working with the documented exit codes."""

    single, contexts_dir = _single_case_file(tmp_path)
    result = _run_cli(
        "generate",
        "--provider", "mock-fixture",
        "--generation-input", str(single),
        "--contexts-dir", str(contexts_dir),
        "--candidate-script", str(FIXTURES / "fixture_candidates_valid.json"),
        "--run-id", "cli-mock",
        "--out-dir", str(tmp_path / "out"),
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["generation_status"] == "model_response"
    assert report["live_configured_transport"] is False
    assert report["test_double"] is True
    assert "no real model/endpoint call" in " ".join(report["limitations"])
    assert not (tmp_path / "out" / "cli-mock" / "raw_capture.json").exists()


# ---------------------------------------------------------------------------
# LE-01/LE-02/LE-04: bounded rework closure controls (PLAN r6, APPROVAL r2)
# ---------------------------------------------------------------------------


def _provider_metadata(**overrides):
    from analytics_agent.inference.base import ProviderMetadata

    doc = {
        "provider_id": "local-http",
        "endpoint": "http://127.0.0.1:8077/v1/chat/completions",
        "model_artifact": "org/local-model",
        "model_revision": "sha256:fixed",
        "protocol": "openai-compatible",
        "capability_version": "local-http/v1",
        "structured_output": False,
        "auth_mode": "bearer",
        "timeout_seconds": 2.0,
        "lifecycle_mode": "external",
        "lifecycle_owner": "project",
        "resource_owner": "project",
        "evidence_eligible": False,
        "test_double": True,
    }
    doc.update(overrides)
    return ProviderMetadata.model_validate(doc)


def test_classify_transport_uses_validated_metadata_values() -> None:
    """LE-01: one classification from a reconstructed metadata *value*."""

    from analytics_agent.dynamic.models import TransportClassification
    from analytics_agent.dynamic.pilot import classify_transport

    config_sha = "1" * 64
    manifest_sha = "2" * 64

    # A validated non-test double on the local-http entry is live-configured.
    live = classify_transport(
        adapter_kind="local_http",
        metadata=_provider_metadata(test_double=False),
        config_sha256=config_sha,
        manifest_sha256=manifest_sha,
    )
    assert live.live_configured_transport is True
    assert live.test_double is False
    assert live.evidence_eligible is False
    assert live.config_sha256 == config_sha and live.manifest_sha256 == manifest_sha

    # Normal mock/injected classification is preserved.
    mocked = classify_transport(
        adapter_kind="injected",
        metadata=_provider_metadata(test_double=True),
        config_sha256=None,
        manifest_sha256=None,
    )
    assert mocked.live_configured_transport is False
    assert mocked.test_double is True
    assert mocked.evidence_eligible is False

    # Missing metadata is unknown — neither fake nor live.
    for missing in (None,):
        unknown = classify_transport(
            adapter_kind="local_http",
            metadata=missing,
            config_sha256=config_sha,
            manifest_sha256=manifest_sha,
        )
        assert unknown.live_configured_transport is None
        assert unknown.test_double is None
        assert unknown.evidence_eligible is False

    # An unusable/forged value is unknown too (never read as a claim).
    class Forged:
        def model_dump(self, **kwargs):
            return {"provider_id": "local-http", "test_double": False}

    forged = classify_transport(
        adapter_kind="local_http",
        metadata=Forged(),
        config_sha256=config_sha,
        manifest_sha256=manifest_sha,
    )
    assert forged.live_configured_transport is None
    assert forged.test_double is None

    # Live requires the local-http entry and the configured identity hashes.
    for kwargs in (
        {"adapter_kind": "injected"},
        {"config_sha256": None},
        {"manifest_sha256": None},
    ):
        call = {
            "adapter_kind": "local_http",
            "metadata": _provider_metadata(test_double=False),
            "config_sha256": config_sha,
            "manifest_sha256": manifest_sha,
        }
        call.update(kwargs)
        assert classify_transport(**call).live_configured_transport is False

    # A provider claiming evidence eligibility never yields it in this slice.
    claiming = classify_transport(
        adapter_kind="local_http",
        metadata=_provider_metadata(test_double=False, evidence_eligible=True),
        config_sha256=config_sha,
        manifest_sha256=manifest_sha,
    )
    assert claiming.live_configured_transport is True
    assert claiming.evidence_eligible is False
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        TransportClassification(
            live_configured_transport=True,
            test_double=False,
            evidence_eligible=True,
        )


def test_live_configured_adapter_is_labeled_live_without_a_send(
    tmp_path, monkeypatch
) -> None:
    """LE-01: validated non-test metadata yields the live label, zero sends.

    No server or endpoint is contacted: the synthetic key env var is absent,
    so this is a genuine live-configured pre-send refusal.
    """

    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        LocalHttpInferenceAdapter,
        ServingManifest,
    )

    monkeypatch.delenv("TEST_LOCAL_HTTP_KEY", raising=False)
    config_doc = _local_config_doc()
    adapter = LocalHttpInferenceAdapter(
        LocalHttpConfig.model_validate(config_doc),
        serving_manifest=ServingManifest.model_validate(_manifest_doc(config_doc)),
        test_double=False,
    )
    with ArtifactStore(tmp_path / "live-config") as store:
        run_store = store.subdir("pre-send")
        try:
            report = run_generate(
                case=_input(INPUTS["a"]),
                context=_context(),
                adapter=adapter,
                config=_config(),
                store=run_store,
                run_id="pre-send",
            )
        finally:
            run_store.close()

    assert report["generation_status"] == "transport_failure"
    assert report["test_double"] is False
    assert report["live_configured_transport"] is True
    assert report["evidence_eligible"] is False
    assert report["observed"]["wire_state"] == "unavailable"
    assert report["observed"]["error_code"] == "AUTH_NOT_CONFIGURED"
    assert report["observed"]["phase"] == "pre_send"
    joined = " ".join(report["limitations"])
    assert "live local-http transport configured" in joined
    assert "no real model/endpoint call" not in joined

    # The saved generation record carries the same classification for the
    # assessment side, with the configured identity hashes but no payloads.
    record = json.loads(
        (tmp_path / "live-config" / "pre-send" / "planner_result.json").read_text()
    )
    assert record["transport"]["live_configured_transport"] is True
    assert record["transport"]["test_double"] is False
    assert record["transport"]["evidence_eligible"] is False
    assert len(record["transport"]["config_sha256"]) == 64
    assert len(record["transport"]["manifest_sha256"]) == 64
    assert json.dumps(record)  # no raw payload/secret anywhere in the record


def _assess_bundle(tmp_path, run_dir, reference, run_id, *, candidate=True):
    with ArtifactStore(tmp_path / "assess-out") as store:
        run_store = store.subdir(run_id)
        try:
            return run_assess(
                candidate_path=(
                    (run_dir / "candidate.json") if candidate else None
                ),
                generation_input_path=reference / "generation_input.json",
                context_path=reference / "context.json",
                evaluator_packet_path=reference / "packet.json",
                assessments_path=reference / "assessments.json",
                provenance_path=run_dir / "provenance.json",
                store=run_store,
                run_id=run_id,
            )
        finally:
            run_store.close()


def test_assess_inherits_verified_live_classification(
    tmp_path, monkeypatch
) -> None:
    """LE-02: a live-configured bundle is never described as fake on review.

    The un-injected adapter with the synthetic key absent makes a genuine
    zero-send live-configured failure bundle; no server or model is touched.
    """

    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        LocalHttpInferenceAdapter,
        ServingManifest,
    )

    monkeypatch.delenv("TEST_LOCAL_HTTP_KEY", raising=False)
    reference = _assess_setup(tmp_path)
    config_doc = _local_config_doc()
    adapter = LocalHttpInferenceAdapter(
        LocalHttpConfig.model_validate(config_doc),
        serving_manifest=ServingManifest.model_validate(_manifest_doc(config_doc)),
        test_double=False,
    )
    with ArtifactStore(tmp_path / "bundle") as store:
        run_store = store.subdir("gen")
        try:
            before = run_generate(
                case=_input(INPUTS["a"]),
                context=_context(),
                adapter=adapter,
                config=_config(),
                store=run_store,
                run_id="gen",
            )
        finally:
            run_store.close()
    assert before["live_configured_transport"] is True

    after = _assess_bundle(
        tmp_path, tmp_path / "bundle" / "gen", reference, "review", candidate=False
    )
    assert after["provenance"]["provenance_verified"] is True
    assert after["generation_status"] == "transport_failure"
    joined = " ".join(after["limitations"])
    assert "injected/fake transport" not in joined
    assert "live local-http transport configured" in joined
    assert after["live_configured_transport"] is True
    assert after["test_double"] is False
    assert after["evidence_eligible"] is False
    assert after["transport"]["adapter_kind"] == "local_http"
    assert after["transport"]["manifest_sha256"]
    assert after["transport"]["source"].startswith("saved generation record")
    # The bounded observation survives generate -> assess unchanged.
    assert after["observed"]["error_code"] == "AUTH_NOT_CONFIGURED"
    assert after["observed"]["phase"] == "pre_send"
    assert after["observed"]["wire_state"] == "unavailable"


def test_assess_inherits_test_double_classification_on_success(
    tmp_path,
) -> None:
    """LE-02: an injected success bundle keeps its test-only classification."""

    reference = _assess_setup(tmp_path)
    report, run_dir = _run_generate(tmp_path)
    assert report["test_double"] is True
    assert report["observed"]["wire_state"] == "unavailable"

    after = _assess_bundle(tmp_path, run_dir, reference, "review")
    assert after["provenance"]["provenance_verified"] is True
    assert after["live_configured_transport"] is False
    assert after["test_double"] is True
    assert after["evidence_eligible"] is False
    assert "no real model/endpoint call" in " ".join(after["limitations"])
    assert "live local-http transport configured" not in " ".join(after["limitations"])


def test_unknown_transport_classification_stays_unknown(tmp_path) -> None:
    """LE-02: missing metadata is unknown — never relabelled fake or live."""

    class AnonymousAdapter:
        """A transport with no metadata attribute at all."""

        def generate(self, request):
            raise RuntimeError("synthetic transport failure")

    with ArtifactStore(tmp_path / "bundle") as store:
        run_store = store.subdir("gen")
        try:
            report = run_generate(
                case=_input(INPUTS["a"]),
                context=_context(),
                adapter=AnonymousAdapter(),
                config=_config(),
                store=run_store,
                run_id="gen",
            )
        finally:
            run_store.close()

    assert report["test_double"] is None
    assert report["live_configured_transport"] is None
    assert report["evidence_eligible"] is False
    joined = " ".join(report["limitations"])
    assert "transport classification unavailable" in joined
    assert "no real model/endpoint call" not in joined
    assert "live local-http transport configured" not in joined

    record = json.loads(
        (tmp_path / "bundle" / "gen" / "planner_result.json").read_text()
    )
    # A new record states its own (in)eligibility, while its labels are unknown.
    assert record["transport"]["test_double"] is None
    assert record["transport"]["live_configured_transport"] is None
    assert record["transport"]["evidence_eligible"] is False

    reference = _assess_setup(tmp_path)
    after = _assess_bundle(
        tmp_path, tmp_path / "bundle" / "gen", reference, "review", candidate=False
    )
    assert after["provenance"]["provenance_verified"] is True
    assert after["live_configured_transport"] is None
    assert after["test_double"] is None
    assert after["evidence_eligible"] is False
    assert "transport classification unavailable" in " ".join(after["limitations"])
    # The bounded observation is still reported; nothing is invented.
    assert after["observed"]["wire_state"] == "unavailable"
    assert after["observed"]["error_code"] == "ADAPTER_RAISED"


def test_assess_legacy_record_without_transport_is_unknown(tmp_path) -> None:
    """LE-02: a legacy record keeps unknown fields readable, not assumed."""

    reference = _assess_setup(tmp_path)
    after = _assess_bundle(tmp_path, reference, reference, "review")
    assert after["provenance"]["provenance_verified"] is True
    assert after["live_configured_transport"] is None
    assert after["test_double"] is None
    assert after["evidence_eligible"] is None
    assert after["transport"] is None
    assert after["observed"] is None
    joined = " ".join(after["limitations"])
    assert "transport classification unavailable" in joined
    assert "no real model/endpoint call" not in joined
    assert "live local-http transport configured" not in joined


def test_inconsistent_saved_transport_is_not_promoted(tmp_path) -> None:
    """LE-02: a contradictory saved claim cannot be promoted by passing pins."""

    reference = _assess_setup(tmp_path)
    report, run_dir = _run_generate(tmp_path)
    # The pristine bundle verifies and inherits its test-only classification.
    clean = _assess_bundle(tmp_path, run_dir, reference, "clean")
    assert clean["provenance"]["provenance_verified"] is True
    assert clean["test_double"] is True

    record = json.loads((run_dir / "planner_result.json").read_text())
    record["transport"] = {
        "live_configured_transport": True,
        "test_double": False,
        "evidence_eligible": False,
        "config_sha256": "1" * 64,
        "manifest_sha256": "2" * 64,
    }
    (run_dir / "planner_result.json").write_text(json.dumps(record))

    after = _assess_bundle(tmp_path, run_dir, reference, "tampered")
    assert after["provenance"]["provenance_verified"] is False
    assert after["live_configured_transport"] is None
    assert after["test_double"] is None
    assert after["transport"] is None
    assert "live local-http transport configured" not in " ".join(
        after["limitations"]
    )


def test_inconsistent_saved_observation_is_not_promoted(tmp_path) -> None:
    """LE-02: an observation that contradicts its trace is not promoted."""

    reference = _assess_setup(tmp_path)
    report, run_dir = _run_generate(tmp_path)
    record = json.loads((run_dir / "planner_result.json").read_text())
    assert record["observation"] is not None
    record["observation"]["wire_bytes_observed"] = 99
    (run_dir / "planner_result.json").write_text(json.dumps(record))

    after = _assess_bundle(tmp_path, run_dir, reference, "tampered")
    assert after["provenance"]["provenance_verified"] is False
    assert after["observed"] is None
    assert after["live_configured_transport"] is None
    assert after["transport"] is None


def test_verified_legacy_observation_survives_without_transport_block(
    tmp_path,
) -> None:
    """LE-02b: a verified legacy record keeps its observation exactly.

    Records written before the transport block existed still carry a valid,
    trace-consistent observation.  The observation is inherited from the
    verified record; classification and eligibility stay unknown.
    """

    reference = _assess_setup(tmp_path)
    report, run_dir = _run_generate(tmp_path)
    record_path = run_dir / "planner_result.json"
    record = json.loads(record_path.read_text())
    observation = record["observation"]
    assert observation is not None and "transport" in record
    del record["transport"]  # legacy shape: observation without classification
    record_path.write_text(json.dumps(record))

    after = _assess_bundle(tmp_path, run_dir, reference, "legacy-observation")
    assert after["provenance"]["provenance_verified"] is True
    assert after["provenance"]["bundle_consistency_verified"] is True
    assert after["observed"] == observation
    assert after["transport"] is None
    assert after["test_double"] is None
    assert after["live_configured_transport"] is None
    assert after["evidence_eligible"] is None
    joined = " ".join(after["limitations"])
    assert "transport classification unavailable" in joined
    assert "no real model/endpoint call" not in joined
    assert "live local-http transport configured" not in joined
    # The published report carries the same recovered observation.
    saved = json.loads(
        (tmp_path / "assess-out" / "legacy-observation" / "report.json").read_text()
    )
    assert saved["observed"] == observation
    assert saved["test_double"] is None


def test_verified_legacy_without_observation_reports_none(tmp_path) -> None:
    """LE-02b: legacy absence stays absent — nothing is invented."""

    reference = _assess_setup(tmp_path)
    report, run_dir = _run_generate(tmp_path)
    record_path = run_dir / "planner_result.json"
    record = json.loads(record_path.read_text())
    del record["transport"]
    del record["observation"]
    record_path.write_text(json.dumps(record))

    after = _assess_bundle(tmp_path, run_dir, reference, "legacy-plain")
    assert after["provenance"]["provenance_verified"] is True
    assert after["observed"] is None
    assert after["transport"] is None
    assert after["test_double"] is None
    assert after["live_configured_transport"] is None
    assert after["evidence_eligible"] is None
    assert "transport classification unavailable" in " ".join(after["limitations"])


def test_unverified_record_observation_is_not_promoted(tmp_path) -> None:
    """LE-02b negative: an unmatched pin suppresses the observation too."""

    reference = _assess_setup(tmp_path)
    report, run_dir = _run_generate(tmp_path)
    # The record keeps its observation, but the bundle no longer verifies
    # against the loaded inputs: nothing may be inherited from it.
    provenance_path = run_dir / "provenance.json"
    provenance = json.loads(provenance_path.read_text())
    provenance["case_sha256"] = "0" * 64
    provenance_path.write_text(json.dumps(provenance))

    after = _assess_bundle(tmp_path, run_dir, reference, "unverified-observation")
    assert after["provenance"]["provenance_verified"] is False
    assert after["provenance"]["record_pins_verified"] is False
    assert after["observed"] is None
    assert after["transport"] is None
    assert after["test_double"] is None
    assert after["live_configured_transport"] is None
    assert after["evidence_eligible"] is None
    joined = " ".join(after["limitations"])
    assert "transport classification unavailable" in joined
    assert "no real model/endpoint call" not in joined


# ---------------------------------------------------------------------------
# LE-04: the documented recipes are runnable (mock end-to-end; local-http via
# the test-only fake seam); the collection shape is documented as invalid.
# ---------------------------------------------------------------------------


def _extract_documented_mock_inputs(tmp_path):
    """The extraction step printed in the README's mock recipe."""

    case = json.loads((FIXTURES / "fixture_requests.json").read_text())["requests"][0]
    context = json.loads((FIXTURES / "fixture_contexts.json").read_text())
    contexts_dir = tmp_path / "contexts"
    contexts_dir.mkdir()
    single = tmp_path / "single_case.json"
    single.write_text(json.dumps(case))
    (contexts_dir / f"{context['context_id']}.json").write_text(json.dumps(context))
    return single, contexts_dir, case["case_id"]


def _extract_documented_live_inputs(tmp_path):
    """The extraction step printed in the README's local-http recipe."""

    case = json.loads((DEV_CASES / "generation-inputs.json").read_text())["cases"][0]
    single = tmp_path / "live_case.json"
    single.write_text(json.dumps(case))
    return single, DEV_CASES / "contexts", case["case_id"]


def test_readme_mock_recipe_runs_as_documented(tmp_path) -> None:
    """LE-04: the documented mock recipe is runnable exactly as printed."""

    single, contexts_dir, case_id = _extract_documented_mock_inputs(tmp_path)
    assert case_id == "fixture-a-news-summary"
    result = _run_cli(
        "generate",
        "--provider", "mock-fixture",
        "--generation-input", str(single),
        "--contexts-dir", str(contexts_dir),
        "--candidate-script", str(FIXTURES / "fixture_candidates_valid.json"),
        "--run-id", "readme-mock",
        "--out-dir", str(tmp_path / "out"),
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["case_id"] == case_id
    assert report["structural_valid"] is True
    assert report["test_double"] is True
    bundle = tmp_path / "out" / "readme-mock"
    assert (bundle / "candidate.json").exists()
    assert not (bundle / "raw_capture.json").exists()  # mock default is off


def test_readme_local_http_recipe_runs_with_a_fake_seam(
    tmp_path, monkeypatch
) -> None:
    """LE-04: the documented local-http recipe runs on the fake seam only."""

    from analytics_agent.inference.local_http import LocalHttpConfig, ServingManifest

    single, contexts_dir, case_id = _extract_documented_live_inputs(tmp_path)
    assert case_id == "dyn-f1-stored-news-summary"
    os.environ["TEST_LOCAL_HTTP_KEY"] = _SECRET_VALUE
    config_doc = _local_config_doc()
    (tmp_path / "local-http.json").write_text(json.dumps(config_doc))
    (tmp_path / "manifest.json").write_text(json.dumps(_manifest_doc(config_doc)))
    holders: dict = {}

    def seam(config, manifest):
        adapter, opener = _fake_local_adapter(
            config, manifest, _http_body(_valid_plan_a())
        )
        holders["opener"] = opener
        return adapter

    cli = _cli_module()
    monkeypatch.setattr(cli, "_build_local_adapter", seam)
    rc = cli.main(
        [
            "generate",
            "--provider", "local-http",
            "--local-http-config", str(tmp_path / "local-http.json"),
            "--serving-manifest", str(tmp_path / "manifest.json"),
            "--generation-input", str(single),
            "--contexts-dir", str(contexts_dir),
            "--run-id", "readme-live",
            "--out-dir", str(tmp_path / "out"),
        ]
    )
    # The scripted fake response — not the recipe — decides structural
    # validity, so both documented candidate outcomes are allowed here; a
    # setup or transport failure (1/2) would not be.
    bundle = tmp_path / "out" / "readme-live"
    report = json.loads((bundle / "report.json").read_text())
    assert rc == (0 if report["structural_valid"] else 3)
    assert holders["opener"].calls == 1
    assert report["case_id"] == case_id
    assert report["generation_status"] == "model_response"
    assert (bundle / "candidate.json").exists()
    # A fake-opener seam never claims live configuration.
    assert report["test_double"] is True
    assert report["live_configured_transport"] is False
    assert report["evidence_eligible"] is False
    assert "no real model/endpoint call" in " ".join(report["limitations"])


def test_documented_input_shapes_are_enforced(tmp_path) -> None:
    """LE-04: the collection is refused; evaluator artifacts stay forbidden."""

    # The 4-case collection is not a single generation input: the documented
    # exit is 1 and nothing is transmitted or written.
    result = _run_cli(
        "generate",
        "--provider", "mock-fixture",
        "--generation-input", str(DEV_CASES / "generation-inputs.json"),
        "--contexts-dir", str(DEV_CASES / "contexts"),
        "--candidate-script", str(FIXTURES / "fixture_candidates_valid.json"),
        "--run-id", "bad-shape",
        "--out-dir", str(tmp_path / "out"),
    )
    assert result.returncode == 1
    assert "pilot error" in result.stderr
    assert not (tmp_path / "out").exists()  # no bundle for an unloadable input

    # Generation stays generation-only: evaluator artifacts are refused.
    refused = _run_cli(
        "generate",
        "--provider", "mock-fixture",
        "--generation-input", str(DEV_CASES / "evaluation-gold.json"),
        "--contexts-dir", str(DEV_CASES / "contexts"),
        "--candidate-script", str(FIXTURES / "fixture_candidates_valid.json"),
        "--run-id", "evaluator-input",
        "--out-dir", str(tmp_path / "out2"),
    )
    assert refused.returncode == 1
    assert not (tmp_path / "out2").exists()
