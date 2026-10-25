"""Assessment records and conservative aggregation (r2 S9; r3 A1/A5; r4 B2)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from analytics_agent.dynamic.evaluation import (
    AssessorIdentity,
    EvaluatorPacket,
    ExtraOperationsReview,
    NodeReview,
    RequirementAssessment,
    assess_candidate,
    requirement_set_sha256,
    unavailable_complete_pass_note,
)
from analytics_agent.dynamic.planner import prompt_sha256
from analytics_agent.dynamic.validation import validate_candidate
from analytics_agent.dynamic.models import (
    GenerationProvenance,
    PlannerConfig,
    TransportTrace,
    snapshot_sha256,
)
from test_dynamic_validation import (  # noqa: F401
    _context,
    _input,
    _valid_plan_a,
    INPUTS,
)

AGENT = AssessorIdentity(kind="agent", identity="glm-5.3-worker")
HUMAN = AssessorIdentity(kind="human", identity="external-reviewer")


def _packet(case_id: str = "fixture-case", context_ref: str = "fixture") -> EvaluatorPacket:
    return EvaluatorPacket.model_validate(
        {
            "schema_version": "dynamic-evaluator-packet/v1",
            "rubric_version": "dynamic-rubric/v0.1",
            "case_id": case_id,
            "context_ref": context_ref,
            "requirements": [
                {
                    "requirement_id": "req.symbol-filter",
                    "description": "Filter restricts to the bound symbol.",
                    "mandatory": True,
                    "counterexamples": ["all-symbol top-five"],
                },
                {
                    "requirement_id": "req.limit-after-filter",
                    "description": "Limit applies after filtering.",
                    "mandatory": True,
                    "counterexamples": ["limit-before-filter"],
                },
                {
                    "requirement_id": "req.evidence-retained",
                    "description": "Outputs retain ids/titles/urls.",
                    "mandatory": False,
                    "counterexamples": [],
                },
            ],
            "review_state": "draft_by_agent",
            "source_attribution": "fixture packet",
        }
    )


def _pins(case, packet, candidate_sha, context):
    return {
        "case_id": case.case_id,
        "case_sha256": snapshot_sha256(case),
        "candidate_sha256": candidate_sha,
        "rubric_sha256": snapshot_sha256(packet),
        "evaluator_packet_sha256": snapshot_sha256(packet),
        "context_ref": case.context_ref,
        "context_sha256": snapshot_sha256(context),
    }


def _assessment(case, packet, candidate_sha, context, requirement_id, pointer="/nodes"):
    return RequirementAssessment.model_validate(
        {
            "schema_version": "dynamic-requirement-assessment/v1",
            **_pins(case, packet, candidate_sha, context),
            "requirement_id": requirement_id,
            "verdict": "pass",
            "candidate_pointer": pointer,
            "reason": "checked against the pinned candidate",
            "assessor": AGENT.model_dump(),
        }
    )


def _node_entries(candidate, *, judgment="harmless"):
    """Typed per-node review entries for every candidate node (r8 C5)."""

    return [
        {
            "node_id": node["node_id"],
            "role": "expected",
            "judgment": judgment,
            "reason": "reviewed fixture node; no result-dropping behavior",
        }
        for node in candidate["nodes"]
    ]


def _extra_review(case, packet, candidate, context):
    return ExtraOperationsReview.model_validate(
        {
            "schema_version": "dynamic-extra-operations-review/v1",
            **_pins(
                case, packet, snapshot_sha256(candidate), context
            ),
            "assessor": AGENT.model_dump(),
            "nodes": _node_entries(candidate),
        }
    )


def _provenance(case, context, candidate, *, mode="fixtures", kind="injected"):
    """Typed v2 provenance record pinned to the actually loaded artifacts."""

    return GenerationProvenance.model_validate(
        {
            "schema_version": "dynamic-provenance/v2",
            "case_id": case.case_id,
            "case_sha256": snapshot_sha256(case),
            "context_ref": case.context_ref,
            "context_sha256": snapshot_sha256(context),
            "candidate_canonical_sha256": (
                snapshot_sha256(candidate) if candidate is not None else None
            ),
            "request_sha256": snapshot_sha256(case.request),
            "prompt_sha256": prompt_sha256(case, context),
            "config_snapshot": PlannerConfig(
                seed=17, temperature=0.0, max_tokens=2048
            ).model_dump(mode="python", warnings=False),
            "mode": mode,
            "transport_trace": TransportTrace(
                adapter_kind=kind, raw_state="unavailable"
            ).model_dump(mode="python", warnings=False),
        }
    )


def _generation_result(case, context, candidate, *, kind="injected"):
    """Matching generation-result record for the same producer identities."""

    from analytics_agent.dynamic.models import PlannerResultRecord

    return PlannerResultRecord.model_validate(
        {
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
            "transport_trace": TransportTrace(
                adapter_kind=kind, raw_state="unavailable"
            ).model_dump(mode="python", warnings=False),
            "error_code": None,
        }
    )


def _full_pass_setup():
    case = _input(INPUTS["a"])
    context = _context()
    candidate = _valid_plan_a()
    packet = _packet()
    validation = validate_candidate(candidate, case, context)
    assert validation.valid
    candidate_sha = snapshot_sha256(candidate)
    assessments = [
        _assessment(case, packet, candidate_sha, context, "req.symbol-filter", "/nodes[1]"),
        _assessment(case, packet, candidate_sha, context, "req.limit-after-filter", "/nodes[3]"),
        _assessment(case, packet, candidate_sha, context, "req.evidence-retained", "/nodes[4]"),
    ]
    extra = _extra_review(case, packet, candidate, context)
    provenance = _provenance(case, context, candidate)
    generation_result = _generation_result(case, context, candidate)
    return (
        case, context, candidate, packet, provenance, assessments, extra,
        generation_result,
    )


# ---------------------------------------------------------------------------
# Provisional pass and complete-pass unavailability
# ---------------------------------------------------------------------------


def test_full_agent_pass_is_provisional_only() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "provisional_agent_pass"
    assert summary.provenance_complete
    assert summary.structural_valid
    assert not summary.extra_operations_blocks
    assert summary.human_review_state == "pending"
    note = unavailable_complete_pass_note()
    assert "unavailable" in note


def test_perfect_records_never_yield_complete_pass() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    # Even human-kind records cannot produce complete_pass: the case-level
    # human review state is pinned pending in this tranche (r3 A5), and
    # provisional_agent_pass is defined for agent-kind records only.
    human_assessments = [
        RequirementAssessment.model_validate(
            {
                **_pins(case, packet, snapshot_sha256(candidate), context),
                "requirement_id": record.requirement_id,
                "verdict": "pass",
                "candidate_pointer": record.candidate_pointer,
                "reason": "human reviewed",
                "assessor": HUMAN.model_dump(),
            }
        )
        for record in assessments
    ]
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=human_assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert summary.human_review_state == "pending"
    assert summary.provenance_complete
    assert summary.mandatory_pass == len(
        [o for o in packet.requirements if o.mandatory]
    )


def test_missing_mandatory_requirement_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    partial = assessments[:2]  # drop the non-mandatory one is fine; drop mandatory:
    partial = [a for a in assessments if a.requirement_id != "req.limit-after-filter"]
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=partial,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert summary.mandatory_unresolved >= 1
    code = next(
        o.reason_code
        for o in summary.requirement_outcomes
        if o.requirement_id == "req.limit-after-filter"
    )
    assert code == "MISSING_RECORD"


# ---------------------------------------------------------------------------
# Pointer grounding and record validity
# ---------------------------------------------------------------------------


def test_ungrounded_pointer_is_unresolved_not_pass() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    candidate_sha = snapshot_sha256(candidate)
    bad_pointer = _assessment(
        case, packet, candidate_sha, context, "req.symbol-filter", "/nodes[99]"
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=[bad_pointer, *assessments[1:]],
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    outcome = next(
        o for o in summary.requirement_outcomes
        if o.requirement_id == "req.symbol-filter"
    )
    assert outcome.verdict == "unresolved"
    assert outcome.reason_code == "POINTER_UNGROUNDED"


def test_stale_candidate_hash_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    stale = [
        RequirementAssessment.model_validate(
            {
                **_pins(case, packet, "0" * 64, context),
                "requirement_id": record.requirement_id,
                "verdict": "pass",
                "candidate_pointer": record.candidate_pointer,
                "reason": "stale",
                "assessor": AGENT.model_dump(),
            }
        )
        for record in assessments
    ]
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=stale,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert all(
        o.reason_code == "PIN_MISMATCH" or o.verdict == "unresolved"
        for o in summary.requirement_outcomes
        if o.mandatory
    )


def test_duplicate_requirement_records_block() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    duplicated = [assessments[0], assessments[0], *assessments[1:]]
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=duplicated,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    outcome = next(
        o for o in summary.requirement_outcomes
        if o.requirement_id == assessments[0].requirement_id
    )
    assert outcome.reason_code == "DUPLICATE_REQUIREMENT_RECORDS"


# ---------------------------------------------------------------------------
# Case binding / cross-case replay (r3 A1 / r4 B2)
# ---------------------------------------------------------------------------


def test_cross_case_replay_blocked() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    other_case = _input(INPUTS["b"])
    # Records bound to case A replayed against case B must fail.
    summary = assess_candidate(
        case=other_case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert summary.case_id == other_case.case_id
    assert all(
        o.reason_code == "PIN_MISMATCH" for o in summary.requirement_outcomes
    )


def test_changed_requirement_text_same_ids_blocks_old_records() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    changed = EvaluatorPacket.model_validate(
        {
            **packet.model_dump(mode="python", warnings=False),
            "requirements": [
                {
                    "requirement_id": spec.requirement_id,
                    "description": spec.description + " (revised text)",
                    "mandatory": spec.mandatory,
                    "counterexamples": spec.counterexamples,
                }
                for spec in packet.requirements
            ],
        }
    )
    assert changed.requirement_ids == packet.requirement_ids
    assert snapshot_sha256(changed) != snapshot_sha256(packet)
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=changed,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    # The stored evaluator_packet_sha256 pins no longer match the loaded packet.
    assert all(
        o.reason_code == "PIN_MISMATCH" for o in summary.requirement_outcomes
    )


def test_changed_context_schema_same_ref_blocks_old_records() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    changed_context_raw = context.model_dump(mode="python", warnings=False)
    for table in changed_context_raw["tables"]:
        for column in table["columns"]:
            column["nullable"] = not column["nullable"]
    from analytics_agent.dynamic.models import ContextPackage

    changed_context = ContextPackage.model_validate(changed_context_raw)
    assert snapshot_sha256(changed_context) != snapshot_sha256(context)
    summary = assess_candidate(
        case=case,
        context=changed_context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"


# ---------------------------------------------------------------------------
# Coverage gates independent of records (r3 A1)
# ---------------------------------------------------------------------------


def test_unsupported_with_all_pass_records_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    candidate_with_gap = dict(candidate)
    candidate_with_gap["unsupported"] = ["first-nonblank fallback"]
    candidate_with_gap["unresolved"] = ["text date ordering"]
    validation_gap = validate_candidate(candidate_with_gap, case, context)
    provenance_gap = _provenance(case, context, candidate_with_gap)
    candidate_sha = snapshot_sha256(candidate_with_gap)
    gap_assessments = [
        RequirementAssessment.model_validate(
            {
                **_pins(case, packet, candidate_sha, context),
                "requirement_id": record.requirement_id,
                "verdict": "pass",
                "candidate_pointer": record.candidate_pointer,
                "reason": "grounded",
                "assessor": AGENT.model_dump(),
            }
        )
        for record in assessments
    ]
    gap_extra = ExtraOperationsReview.model_validate(
        {
            **_pins(case, packet, candidate_sha, context),
            "assessor": AGENT.model_dump(),
            "nodes": _node_entries(candidate_with_gap),
        }
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate_with_gap,
        packet=packet,
        assessments=gap_assessments,
        extra_operations_review=gap_extra,
        provenance=provenance_gap,
        generation_result=_generation_result(case, context, candidate_with_gap),
    )
    assert summary.outcome == "not_passed"
    assert summary.unsupported_count == 1
    assert summary.unresolved_count == 1
    # unsupported-visible-while-structurally-valid: the representable part validated.
    assert summary.structural_valid is True or validation_gap.valid is True


def test_missing_provenance_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=None,
        packet=packet,
        assessments=[],
        extra_operations_review=None,
        provenance=None,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert not summary.provenance_complete
    assert summary.mandatory_unresolved >= 1


# ---------------------------------------------------------------------------
# Extra-operations review gating (r3 A1 / r4 B2)
# ---------------------------------------------------------------------------


def test_extra_ops_node_set_must_match_candidate_exactly() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    short = ExtraOperationsReview.model_validate(
        {
            **_pins(case, packet, snapshot_sha256(candidate), context),
            "assessor": AGENT.model_dump(),
            "nodes": _node_entries(candidate)[:-1],
        }
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=short,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert not summary.extra_operations_review_valid
    assert summary.extra_operations_blocks
    assert summary.extra_operations_reason == "NODE_COVERAGE_MISMATCH"


def test_extra_ops_unknown_node_entry_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    entries = _node_entries(candidate) + [
        {
            "node_id": "not_a_candidate_node",
            "role": "extra",
            "judgment": "harmless",
            "reason": "unknown node id",
        }
    ]
    unknown = ExtraOperationsReview.model_validate(
        {
            **_pins(case, packet, snapshot_sha256(candidate), context),
            "assessor": AGENT.model_dump(),
            "nodes": entries,
        }
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=unknown,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert summary.extra_operations_reason == "NODE_COVERAGE_MISMATCH"


def test_extra_ops_duplicate_node_entries_invalid() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    entries = _node_entries(candidate)
    with pytest.raises(Exception):
        ExtraOperationsReview.model_validate(
            {
                **_pins(case, packet, snapshot_sha256(candidate), context),
                "assessor": AGENT.model_dump(),
                "nodes": entries + [entries[0]],
            }
        )


def test_missing_extra_ops_review_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=None,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert summary.extra_operations_blocks


def test_structural_validity_must_be_recomputed_and_match() -> None:
    """API trust note: validity is recomputed, never supplied by a caller."""

    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    # An actually invalid candidate cannot ride on perfect-looking records:
    # the same records/provenance pinned to the mutated candidate still fail.
    invalid = _valid_plan_a()
    invalid["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    assert not validate_candidate(invalid, case, context).valid
    invalid_sha = snapshot_sha256(invalid)
    invalid_assessments = [
        _assessment(
            case, packet, invalid_sha, context,
            record.requirement_id, record.candidate_pointer,
        )
        for record in assessments
    ]
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=invalid,
        packet=packet,
        assessments=invalid_assessments,
        extra_operations_review=_extra_review(case, packet, invalid, context),
        provenance=_provenance(case, context, invalid),
        generation_result=_generation_result(case, context, invalid),
    )
    assert not summary.structural_valid
    assert summary.outcome == "not_passed"


def test_caller_supplied_validation_argument_is_gone() -> None:
    """API trust note: no caller-asserted validation object exists at all."""

    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    with pytest.raises(TypeError):
        assess_candidate(
            case=case,
            context=context,
            candidate=candidate,
            packet=packet,
            assessments=assessments,
            extra_operations_review=extra,
            validation=object(),  # type: ignore[call-arg]
        )


# ---------------------------------------------------------------------------
# Visibility rules
# ---------------------------------------------------------------------------


def test_non_mandatory_fail_visible_but_not_blocking() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    candidate_sha = snapshot_sha256(candidate)
    mixed = [
        RequirementAssessment.model_validate(
            {
                **_pins(case, packet, candidate_sha, context),
                "requirement_id": "req.symbol-filter",
                "verdict": "pass",
                "candidate_pointer": "/nodes[1]",
                "reason": "ok",
                "assessor": AGENT.model_dump(),
            }
        ),
        RequirementAssessment.model_validate(
            {
                **_pins(case, packet, candidate_sha, context),
                "requirement_id": "req.limit-after-filter",
                "verdict": "pass",
                "candidate_pointer": "/nodes[3]",
                "reason": "ok",
                "assessor": AGENT.model_dump(),
            }
        ),
        RequirementAssessment.model_validate(
            {
                **_pins(case, packet, candidate_sha, context),
                "requirement_id": "req.evidence-retained",
                "verdict": "fail",
                "candidate_pointer": "/nodes[4]",
                "reason": "evidence missing",
                "assessor": AGENT.model_dump(),
            }
        ),
    ]
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=mixed,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "provisional_agent_pass"
    assert summary.non_mandatory_fail == 1
    assert summary.non_mandatory_pass == 0


def test_unresolved_anywhere_blocks_both_levels() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    candidate_sha = snapshot_sha256(candidate)
    unresolved_non_mandatory = RequirementAssessment.model_validate(
        {
            **_pins(case, packet, candidate_sha, context),
            "requirement_id": "req.evidence-retained",
            "verdict": "unresolved",
            "candidate_pointer": "/nodes[4]",
            "reason": "cannot verify",
            "assessor": AGENT.model_dump(),
        }
    )
    mixed = [a for a in assessments if a.requirement_id != "req.evidence-retained"]
    mixed.append(unresolved_non_mandatory)
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=mixed,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.outcome == "not_passed"
    assert summary.non_mandatory_unresolved == 1


def test_requirement_set_hash_pins_id_set() -> None:
    packet = _packet()
    assert (
        requirement_set_sha256(packet.requirement_ids)
        == packet.requirement_set_sha256
    )
    reordered = EvaluatorPacket.model_validate(
        {
            **packet.model_dump(mode="python", warnings=False),
            "requirements": list(reversed(packet.requirements)),
        }
    )
    assert reordered.requirement_set_sha256 == packet.requirement_set_sha256
    changed = EvaluatorPacket.model_validate(
        {
            **packet.model_dump(mode="python", warnings=False),
            "requirements": packet.requirements[:2],
        }
    )
    assert changed.requirement_set_sha256 != packet.requirement_set_sha256


def test_packet_rejects_duplicate_requirement_ids() -> None:
    raw = _packet().model_dump(mode="python", warnings=False)
    raw["requirements"].append(dict(raw["requirements"][0]))
    with pytest.raises(Exception):
        EvaluatorPacket.model_validate(raw)


# ---------------------------------------------------------------------------
# DP-03 typed extra-node judgments
# ---------------------------------------------------------------------------


def _review_with_sort_judgment(case, packet, candidate, context, judgment, role):
    entries = _node_entries(candidate)
    for entry in entries:
        if entry["node_id"] == "sort_id":
            entry["judgment"] = judgment
            entry["role"] = role
    return ExtraOperationsReview.model_validate(
        {
            **_pins(case, packet, snapshot_sha256(candidate), context),
            "assessor": AGENT.model_dump(),
            "nodes": entries,
        }
    )


def test_dp03_harmless_extra_sort_may_pass() -> None:
    """Positive control: the idempotent sort is a genuinely harmless extra."""

    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    review = _review_with_sort_judgment(
        case, packet, candidate, context, "harmless", "extra"
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=review,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.extra_operations_review_valid
    assert not summary.extra_operations_blocks
    assert summary.outcome == "provisional_agent_pass"


def test_dp03_changes_answer_judgment_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    review = _review_with_sort_judgment(
        case, packet, candidate, context, "changes_answer", "extra"
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=review,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.extra_operations_blocks
    assert summary.extra_operations_reason == "BLOCKING_JUDGMENT"
    assert summary.outcome == "not_passed"


def test_dp03_unresolved_and_constraint_violating_judgments_block() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    for judgment in ("unresolved", "constraint_violating"):
        review = _review_with_sort_judgment(
            case, packet, candidate, context, judgment, "expected"
        )
        summary = assess_candidate(
            case=case,
            context=context,
            candidate=candidate,
            packet=packet,
            assessments=assessments,
            extra_operations_review=review,
            provenance=provenance,
        generation_result=generation_result,
        )
        assert summary.extra_operations_blocks, judgment
        assert summary.outcome == "not_passed"


# ---------------------------------------------------------------------------
# DP-04 record integrity, identity, pointer grounding, provenance
# ---------------------------------------------------------------------------


def test_dp04_unknown_requirement_record_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    unknown = RequirementAssessment.model_validate(
        {
            **_pins(case, packet, snapshot_sha256(candidate), context),
            "requirement_id": "req.not-in-packet",
            "verdict": "unresolved",
            "candidate_pointer": "/nodes",
            "reason": "unknown requirement",
            "assessor": AGENT.model_dump(),
        }
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=[*assessments, unknown],
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.invalid_records == 1
    assert summary.outcome == "not_passed"


def test_dp04_packet_identity_mismatch_blocks() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    other_packet = _packet(case_id="other-case-id")
    records = [
        RequirementAssessment.model_validate(
            {
                **_pins(case, other_packet, snapshot_sha256(candidate), context),
                "requirement_id": record.requirement_id,
                "verdict": "pass",
                "candidate_pointer": record.candidate_pointer,
                "reason": "ok",
                "assessor": AGENT.model_dump(),
            }
        )
        for record in assessments
    ]
    review = ExtraOperationsReview.model_validate(
        {
            **_pins(case, other_packet, snapshot_sha256(candidate), context),
            "assessor": AGENT.model_dump(),
            "nodes": _node_entries(candidate),
        }
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=other_packet,
        assessments=records,
        extra_operations_review=review,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert not summary.packet_identity_valid
    assert summary.outcome == "not_passed"


def test_dp04_slash_pointer_requires_real_empty_key() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    candidate_sha = snapshot_sha256(candidate)
    slash = _assessment(case, packet, candidate_sha, context, "req.symbol-filter", "/")
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=[slash, *assessments[1:]],
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    outcome = next(
        o for o in summary.requirement_outcomes
        if o.requirement_id == "req.symbol-filter"
    )
    assert outcome.reason_code == "POINTER_UNGROUNDED"
    # "" stays the RFC 6901 root and grounds.
    root = _assessment(case, packet, candidate_sha, context, "req.symbol-filter", "")
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=[root, *assessments[1:]],
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    outcome = next(
        o for o in summary.requirement_outcomes
        if o.requirement_id == "req.symbol-filter"
    )
    assert outcome.reason_code == "OK"


def test_provenance_verification_is_derived_not_asserted() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    spoofed = provenance.model_copy(update={"case_sha256": "f" * 64})
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=spoofed,
        generation_result=generation_result,
    )
    assert not summary.provenance_complete
    assert summary.provenance_mode is None
    assert summary.outcome == "not_passed"
    assert all(
        o.verdict == "unresolved" for o in summary.requirement_outcomes
    )


def test_unverified_provenance_forces_coherent_counts() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=None,
        generation_result=generation_result,
    )
    assert not summary.provenance_complete
    assert summary.outcome == "not_passed"
    assert summary.mandatory_pass == 0
    assert summary.mandatory_unresolved == 2
    assert summary.non_mandatory_unresolved == 1
    assert all(
        o.verdict == "unresolved" for o in summary.requirement_outcomes
    )
    assert all(
        o.reason_code == "PROVENANCE_UNVERIFIED"
        for o in summary.requirement_outcomes
    )


def test_verified_fixture_provenance_carries_classification() -> None:
    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.provenance_complete
    assert summary.provenance_mode == "fixtures"
    assert summary.provenance_transport_kind == "injected"
    assert summary.outcome == "provisional_agent_pass"

def test_r2_01_request_prompt_config_pins_are_recomputed() -> None:
    """R2-01: request/prompt/config pins are checked, not self-described."""

    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    baseline = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert baseline.provenance_complete
    assert baseline.outcome == "provisional_agent_pass"

    mutations = {
        "request_sha256": "0" * 64,
        "prompt_sha256": "0" * 64,
        "config_snapshot": {"arbitrary": "self-description"},
    }
    for field, value in mutations.items():
        tampered = provenance.model_copy(update={field: value})
        summary = assess_candidate(
            case=case,
            context=context,
            candidate=candidate,
            packet=packet,
            assessments=assessments,
            extra_operations_review=extra,
            provenance=tampered,
        generation_result=generation_result,
        )
        assert not summary.provenance_complete, field
        assert summary.outcome == "not_passed", field
        assert summary.mandatory_pass == 0, field
        assert summary.mandatory_unresolved == 2, field
        assert all(
            outcome.verdict == "unresolved"
            for outcome in summary.requirement_outcomes
        ), field


def test_r2_02_forged_review_variants_block() -> None:
    """R2-02: model_copy/model_construct reviews cannot pass the boundary."""

    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    first, *rest = extra.nodes
    variants = {
        "unknown_judgment": extra.model_copy(
            update={"nodes": [first.model_copy(update={"judgment": "totally_fine"}), *rest]}
        ),
        "invalid_role": extra.model_copy(
            update={"nodes": [first.model_copy(update={"role": "unexpected"}), *rest]}
        ),
        "empty_reason": extra.model_copy(
            update={"nodes": [first.model_copy(update={"reason": ""}), *rest]}
        ),
    }
    for label, review in variants.items():
        summary = assess_candidate(
            case=case,
            context=context,
            candidate=candidate,
            packet=packet,
            assessments=assessments,
            extra_operations_review=review,
            provenance=provenance,
        generation_result=generation_result,
        )
        assert summary.extra_operations_blocks, label
        assert summary.extra_operations_reason == "REVIEW_INVALID", label
        assert summary.outcome == "not_passed", label


def test_r2_02_forged_requirement_record_blocks() -> None:
    """R2-02: a forged requirement record is invalid, never trusted."""

    case, context, candidate, packet, provenance, assessments, extra, generation_result = _full_pass_setup()
    forged = assessments[0].model_copy(update={"verdict": "definitely_pass"})
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=[forged, *assessments[1:]],
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=generation_result,
    )
    assert summary.invalid_records >= 1
    assert summary.outcome == "not_passed"
    outcome = next(
        o for o in summary.requirement_outcomes
        if o.requirement_id == forged.requirement_id
    )
    assert outcome.verdict == "unresolved"
    assert outcome.reason_code in ("RECORD_INVALID", "PIN_MISMATCH")


# ---------------------------------------------------------------------------
# R3-01: malformed records fail closed without exceptions
# ---------------------------------------------------------------------------


def test_r3_01_unhashable_id_is_rejected_without_attribution() -> None:
    """R3-01: an unhashable id blocks globally, never blames a requirement."""

    case, context, candidate, packet, provenance, assessments, extra, result = (
        _full_pass_setup()
    )
    base = assessments[0].model_dump(mode="python", warnings=False)
    variants = [
        assessments[0].model_copy(update={"requirement_id": []}),
        RequirementAssessment.model_construct(**{**base, "requirement_id": []}),
    ]
    for bad in variants:
        summary = assess_candidate(
            case=case,
            context=context,
            candidate=candidate,
            packet=packet,
            assessments=[bad, *assessments[1:]],
            extra_operations_review=extra,
            provenance=provenance,
            generation_result=result,
        )
        assert summary.invalid_records >= 1
        assert summary.outcome == "not_passed"
        outcomes = {o.requirement_id: o for o in summary.requirement_outcomes}
        # No fabricated attribution: untouched requirements keep verdicts.
        for other in ("req.limit-after-filter", "req.evidence-retained"):
            assert outcomes[other].verdict == "pass", other
            assert outcomes[other].reason_code == "OK", other
            assert outcomes[other].record_valid is True, other
        assert all(
            o.reason_code != "RECORD_INVALID" for o in summary.requirement_outcomes
        )


@pytest.mark.parametrize(
    "update",
    [{"assessor": None}, {"assessor": {"kind": "agent"}}],
)
def test_r3_01_attributable_malformed_records_fail_closed(update) -> None:
    """R3-01: attributable malformed records invalidate only their requirement."""

    case, context, candidate, packet, provenance, assessments, extra, result = (
        _full_pass_setup()
    )
    base = assessments[0].model_dump(mode="python", warnings=False)
    variants = [
        assessments[0].model_copy(update=update),
        RequirementAssessment.model_construct(**{**base, **update}),
    ]
    for bad in variants:
        summary = assess_candidate(
            case=case,
            context=context,
            candidate=candidate,
            packet=packet,
            assessments=[bad, *assessments[1:]],
            extra_operations_review=extra,
            provenance=provenance,
            generation_result=result,
        )
        assert summary.invalid_records >= 1
        assert summary.outcome == "not_passed"
        outcomes = {o.requirement_id: o for o in summary.requirement_outcomes}
        affected = outcomes["req.symbol-filter"]
        assert affected.verdict == "unresolved"
        assert affected.record_valid is False
        assert affected.reason_code == "RECORD_INVALID"
        # Other valid requirements retain their prior outcomes.
        for other in ("req.limit-after-filter", "req.evidence-retained"):
            assert outcomes[other].verdict == "pass", other
            assert outcomes[other].reason_code == "OK", other
            assert outcomes[other].record_valid is True, other
        # Counts are scoped to the affected requirement.
        assert summary.mandatory_unresolved == 1
        assert summary.mandatory_pass == 1
        assert summary.non_mandatory_pass == 1


def test_r3_01_mixed_valid_and_invalid_records_block() -> None:
    """R3-01: a rejected duplicate never becomes an accepted single record."""

    case, context, candidate, packet, provenance, assessments, extra, result = (
        _full_pass_setup()
    )
    forged = assessments[0].model_copy(update={"assessor": None})
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=[assessments[0], forged, *assessments[1:]],
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=result,
    )
    assert summary.outcome == "not_passed"
    outcomes = {o.requirement_id: o for o in summary.requirement_outcomes}
    assert outcomes["req.symbol-filter"].verdict == "unresolved"
    assert outcomes["req.symbol-filter"].reason_code == "RECORD_INVALID"
    assert outcomes["req.limit-after-filter"].verdict == "pass"


def test_r3_01_healthy_control_unchanged() -> None:
    """R3-01: normalization leaves the healthy pass path exactly as it was."""

    case, context, candidate, packet, provenance, assessments, extra, result = (
        _full_pass_setup()
    )
    summary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra,
        provenance=provenance,
        generation_result=result,
    )
    assert summary.invalid_records == 0
    assert summary.outcome == "provisional_agent_pass"
    assert {o.reason_code for o in summary.requirement_outcomes} == {"OK"}
