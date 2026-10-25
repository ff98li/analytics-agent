"""Separated development-case assessment (plan r2 S9; r3 A1/A5; r4 B2).

Evaluator packets hold mandatory requirements, counterexamples and review
state separately from generation inputs.  Assessment records are case-bound
and hash-bound: every ``RequirementAssessment`` and ``ExtraOperationsReview``
carries the stored expected pins (``case_id``/``case_sha256``,
``evaluator_packet_sha256``, ``context_ref``/``context_sha256``,
``candidate_sha256``, ``rubric_sha256``) that the assessor actually reviewed;
aggregation compares stored pins against the actually loaded artifacts before
trusting any record (r4 B2).  Cross-case replay, stale hashes, ungrounded
pointers, duplicate node entries and unsupported/unresolved coverage can
never yield a pass.

Two-level outcome (r3 A5): ``provisional_agent_pass`` is the maximum
attainable while case-level human review is pending;
``complete_pass`` is explicitly unavailable in this tranche — no invented
reviewed real cases, no fake human review, no automatic semantic oracle.
"""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from analytics_agent.dynamic.models import (
    NAME_NODE_ID,
    ContextPackage,
    GenerationInput,
    GenerationProvenance,
    PlannerConfig,
    PlannerResultRecord,
    StrictContract,
    frozen_snapshot,
    is_hex64,
    snapshot_sha256,
)
from analytics_agent.dynamic.planner import prompt_sha256
from analytics_agent.dynamic.validation import validate_candidate

RUBRIC_VERSION = "dynamic-rubric/v0.1"


def requirement_set_sha256(requirement_ids: list[str]) -> str:
    """Canonical hash over the sorted requirement-id set (packet pin)."""

    return hashlib.sha256(
        "\x00".join(sorted(requirement_ids)).encode("utf-8")
    ).hexdigest()


class RequirementSpec(StrictContract):
    """One requirement inside an evaluator packet."""

    requirement_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    description: str = Field(min_length=1, max_length=2000)
    mandatory: bool
    counterexamples: list[Annotated[str, Field(min_length=1, max_length=1000)]] = (
        Field(default_factory=list, max_length=16)
    )


class EvaluatorPacket(StrictContract):
    """Evaluator-side packet for one case; never loadable by generation."""

    schema_version: Literal["dynamic-evaluator-packet/v1"] = (
        "dynamic-evaluator-packet/v1"
    )
    rubric_version: Literal["dynamic-rubric/v0.1"] = RUBRIC_VERSION
    case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    context_ref: str = Field(min_length=1, max_length=64)
    requirements: list[RequirementSpec] = Field(min_length=1, max_length=64)
    review_state: Literal["draft_by_agent", "human_reviewed"] = "draft_by_agent"
    source_attribution: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_unique_requirement_ids(self) -> "EvaluatorPacket":
        ids = [entry.requirement_id for entry in self.requirements]
        if len(ids) != len(set(ids)):
            raise ValueError("requirement_id values must be unique")
        return self

    @property
    def requirement_ids(self) -> list[str]:
        return [entry.requirement_id for entry in self.requirements]

    @property
    def requirement_set_sha256(self) -> str:
        return requirement_set_sha256(self.requirement_ids)


class AssessorIdentity(StrictContract):
    kind: Literal["agent", "human"]
    identity: str = Field(min_length=1, max_length=128)


class RequirementAssessment(StrictContract):
    """One grounded verdict; stored pins bind it to what was reviewed (r4 B2)."""

    schema_version: Literal["dynamic-requirement-assessment/v1"] = (
        "dynamic-requirement-assessment/v1"
    )
    case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    case_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    rubric_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evaluator_packet_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    context_ref: str = Field(min_length=1, max_length=64)
    context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    requirement_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    verdict: Literal["pass", "fail", "unresolved"]
    candidate_pointer: str = Field(pattern=r"^(/[^/~]*)*$")
    reason: str = Field(min_length=1, max_length=2000)
    assessor: AssessorIdentity


class NodeReview(StrictContract):
    """Typed per-node review entry (DP-03, plan r5 section 2 step 4).

    ``role`` distinguishes an expected operation from an extra one;
    ``judgment`` records the validated human/agent assessment.  This is
    reviewed assessment input, not an automatic semantic oracle: the
    ``changes_answer`` / ``constraint_violating`` / ``unresolved`` judgments
    block a provisional pass, while a genuinely harmless extra may pass.
    """

    node_id: str = Field(pattern=NAME_NODE_ID)
    role: Literal["expected", "extra"]
    judgment: Literal[
        "harmless", "changes_answer", "constraint_violating", "unresolved"
    ]
    reason: str = Field(min_length=1, max_length=2000)


BLOCKING_JUDGMENTS = frozenset(
    {"changes_answer", "constraint_violating", "unresolved"}
)


class ExtraOperationsReview(StrictContract):
    """Typed hash-bound review accounting for every candidate node (r3 A1).

    Every candidate node id must appear exactly once, with its role and
    judgment; duplicate, missing or unknown node ids make the record
    invalid and block a provisional pass.
    """

    schema_version: Literal["dynamic-extra-operations-review/v1"] = (
        "dynamic-extra-operations-review/v1"
    )
    case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    case_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    rubric_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evaluator_packet_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    context_ref: str = Field(min_length=1, max_length=64)
    context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    assessor: AssessorIdentity
    nodes: list[NodeReview] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def require_unique_nodes(self) -> "ExtraOperationsReview":
        ids = [entry.node_id for entry in self.nodes]
        if len(ids) != len(set(ids)):
            raise ValueError("extra-operations node entries must be unique")
        return self



class RequirementOutcome(StrictContract):
    requirement_id: str
    mandatory: bool
    verdict: Literal["pass", "fail", "unresolved"]
    record_valid: bool
    reason_code: str


class AssessmentSummary(StrictContract):
    """Conservative aggregation result; unresolved counts stay visible.

    ``provenance_complete`` is a *verified* completeness: the typed v2
    provenance record's identities and pins were recomputed against the
    actually loaded case/context/candidate (r6 A1/r7 C1).  Missing, stale or
    contradictory provenance forces every affected requirement outcome to
    ``unresolved`` with coherently recomputed counts.
    """

    schema_version: Literal["dynamic-assessment-summary/v1"] = (
        "dynamic-assessment-summary/v1"
    )
    case_id: str
    provenance_complete: bool
    record_pins_verified: bool = False
    bundle_consistency_verified: bool = False
    structural_valid: bool
    packet_identity_valid: bool = False
    invalid_records: int = 0
    candidate_sha256: str | None = None
    case_sha256: str | None = None
    context_sha256: str | None = None
    rubric_sha256: str | None = None
    evaluator_packet_sha256: str | None = None
    requirement_set_sha256: str | None = None
    mandatory_pass: int = 0
    mandatory_fail: int = 0
    mandatory_unresolved: int = 0
    non_mandatory_pass: int = 0
    non_mandatory_fail: int = 0
    non_mandatory_unresolved: int = 0
    unsupported_count: int = 0
    unresolved_count: int = 0
    extra_operations_review_valid: bool = False
    extra_operations_blocks: bool = True
    extra_operations_reason: str = "NO_REVIEW_RECORD"
    provenance_mode: Literal["fixtures", "generate", "assess"] | None = None
    provenance_transport_kind: Literal[
        "local_http", "injected", "fake", "other"
    ] | None = None
    human_review_state: Literal["pending", "reviewed"] = "pending"
    outcome: Literal[
        "provisional_agent_pass",
        "not_passed",
        "complete_pass_unavailable_this_tranche",
    ]
    requirement_outcomes: list[RequirementOutcome] = Field(
        default_factory=list, max_length=128
    )


def _pointer_resolves(pointer: str, candidate: dict[str, Any]) -> bool:
    """Pointer grounding against the frozen candidate snapshot.

    Canonical form is RFC 6901 (``/nodes/1``).  A bracketed array form
    (``/nodes[1]``) is accepted for readability but normalized before the
    walk; every array index must be in bounds.
    """

    if pointer == "":
        return True  # RFC 6901: "" is the whole document; "/" is not
    normalized = pointer
    while "[" in normalized:
        start = normalized.index("[")
        end = normalized.find("]", start)
        if end == -1:
            return False
        index_text = normalized[start + 1 : end]
        if not index_text.isdigit():
            return False
        normalized = normalized[:start] + "/" + index_text + normalized[end + 1 :]
    if not normalized.startswith("/"):
        return False
    current: Any = candidate
    for token in normalized.split("/")[1:]:
        if token == "":
            # RFC 6901: an empty token denotes the member with key "".
            # "/" only grounds when such a key genuinely exists.
            if not isinstance(current, dict) or "" not in current:
                return False
            current = current[""]
            continue
        if isinstance(current, dict):
            if token not in current:
                return False
            current = current[token]
        elif isinstance(current, list):
            if not token.isdigit():
                return False
            index = int(token)
            if index >= len(current):
                return False
            current = current[index]
        else:
            return False
    return True


def _stored_pins_match(
    record: RequirementAssessment | ExtraOperationsReview,
    *,
    case: GenerationInput,
    candidate_sha256: str,
    rubric_sha256: str,
    packet: EvaluatorPacket,
    context: ContextPackage,
) -> bool:
    return (
        record.case_id == case.case_id
        and record.case_sha256 == snapshot_sha256(case)
        and record.candidate_sha256 == candidate_sha256
        and record.rubric_sha256 == rubric_sha256
        and record.evaluator_packet_sha256 == snapshot_sha256(packet)
        and record.context_ref == case.context_ref
        and record.context_sha256 == snapshot_sha256(context)
    )


def _attributable_requirement_id(record: object, packet_ids: set[str]) -> str | None:
    """Bounded, payload-free attribution for an invalid record (R3-01).

    Returns the record's requirement id only when it is an exact ``str``
    (``type(value) is str``, so no subclass or other object is ever hashed
    or used as a key) *and* is already a member of the packet.  Unknown,
    unhashable or non-string values yield ``None``: the record still counts
    as invalid and blocks the pass globally, but no requirement is marked
    invalid by fabricated attribution.
    """

    try:
        value = getattr(record, "requirement_id", None)
    except Exception:
        return None
    if type(value) is not str:
        return None
    if value not in packet_ids:
        return None
    return value


def _provenance_state(
    provenance: GenerationProvenance | None,
    *,
    case: GenerationInput,
    context: ContextPackage,
    candidate_sha256: str | None,
) -> tuple[bool, str | None, str | None]:
    """Verified provenance pins (r6 A1/r7 C1/C2; R2-01) — derived, not asserted.

    Every pin is checked against an independently loaded artifact or a
    recomputation from the loaded inputs: case/context/candidate as before,
    plus ``request_sha256`` (recomputed from ``case.request``),
    ``prompt_sha256`` (recomputed through the deterministic prompt builder
    for this case+context) and a strict ``PlannerConfig`` reconstruction of
    ``config_snapshot``.  This is internal consistency, **not** execution
    attestation: a consistent fabricated bundle is still not proof that
    generation ran.  ``mode``/``adapter_kind`` stay independent vocabularies.
    """

    if provenance is None:
        return False, None, None
    try:
        record = GenerationProvenance.model_validate(
            provenance.model_dump(mode="python", warnings=False)
        )
    except Exception:
        return False, None, None
    candidate_state_ok = (
        candidate_sha256 is None and record.candidate_canonical_sha256 is None
    ) or (
        candidate_sha256 is not None
        and record.candidate_canonical_sha256 == candidate_sha256
    )
    try:
        request_ok = record.request_sha256 == snapshot_sha256(case.request)
        prompt_ok = record.prompt_sha256 == prompt_sha256(case, context)
    except Exception:
        return False, None, None
    try:
        PlannerConfig.model_validate(record.config_snapshot)
        config_ok = True
    except Exception:
        config_ok = False
    pins_ok = (
        record.case_id == case.case_id
        and record.case_sha256 == snapshot_sha256(case)
        and record.context_ref == case.context_ref
        and record.context_sha256 == snapshot_sha256(context)
        and candidate_state_ok
        and request_ok
        and prompt_ok
        and config_ok
    )
    if not pins_ok:
        return False, None, None
    return True, record.mode, record.transport_trace.adapter_kind


def generation_result_consistent(
    record: PlannerResultRecord | None,
    *,
    provenance: GenerationProvenance | None,
    case: GenerationInput,
    context: ContextPackage,
    candidate_sha256: str | None,
) -> bool:
    """Strict cross-check of the generation-result identity (R2-07).

    The result record is reconstructed through its fixed schema and then
    every identity it shares with the provenance record and the loaded
    inputs is compared: case id, input/context/prompt pins, config
    snapshot, the complete transport trace and the candidate hash
    (recomputed; null iff no candidate).  Anything that fails to
    reconstruct, or any mismatch, is simply not consistent.
    """

    if record is None or provenance is None:
        return False
    try:
        record = PlannerResultRecord.model_validate(
            record.model_dump(mode="python", warnings=False)
        )
    except Exception:
        return False
    return (
        record.case_id == case.case_id
        and record.case_id == provenance.case_id
        and record.input_sha256 == snapshot_sha256(case)
        and record.input_sha256 == provenance.case_sha256
        and record.context_sha256 == snapshot_sha256(context)
        and record.context_sha256 == provenance.context_sha256
        and record.prompt_sha256 == provenance.prompt_sha256
        and record.config_snapshot == provenance.config_snapshot
        and record.transport_trace == provenance.transport_trace
        and record.candidate_canonical_sha256 == candidate_sha256
        and record.candidate_canonical_sha256
        == provenance.candidate_canonical_sha256
    )


def _review_blocking_reason(
    review: ExtraOperationsReview,
    *,
    case: GenerationInput,
    context: ContextPackage,
    packet: EvaluatorPacket,
    candidate_sha256: str | None,
    rubric_sha256: str,
    candidate_snapshot: dict[str, Any] | None,
) -> str:
    """Structured reason for a blocking/invalid extra-operations review.

    ``OK`` means the review verifies: pins match, every candidate node is
    reviewed exactly once and no judgment blocks.  Anything else is a
    fail-closed, payload-free reason code.
    """

    try:
        # R2-02: reconstruct the review record and every nested NodeReview
        # through the fixed schema; unknown judgment/role, empty reason or
        # forged objects block here rather than defaulting to harmless.
        review = ExtraOperationsReview.model_validate(
            review.model_dump(mode="python", warnings=False)
        )
    except Exception:
        return "REVIEW_INVALID"
    if not _stored_pins_match(
        review,
        case=case,
        candidate_sha256=candidate_sha256 or "",
        rubric_sha256=rubric_sha256,
        packet=packet,
        context=context,
    ):
        return "PIN_MISMATCH"
    if candidate_snapshot is None:
        return "CANDIDATE_MISSING"
    entries = list(review.nodes)
    node_ids = [entry.node_id for entry in entries]
    candidate_nodes = [
        node.get("node_id")
        for node in candidate_snapshot.get("nodes", [])
        if isinstance(node, dict)
    ]
    if len(node_ids) != len(set(node_ids)):
        return "DUPLICATE_NODE_REVIEWS"
    if set(node_ids) != set(candidate_nodes):
        return "NODE_COVERAGE_MISMATCH"
    if any(entry.judgment in BLOCKING_JUDGMENTS for entry in entries):
        return "BLOCKING_JUDGMENT"
    return "OK"


def assess_candidate(
    *,
    case: GenerationInput,
    context: ContextPackage,
    candidate: dict[str, Any] | None,
    packet: EvaluatorPacket,
    assessments: list[RequirementAssessment],
    extra_operations_review: ExtraOperationsReview | None,
    provenance: GenerationProvenance | None = None,
    generation_result: PlannerResultRecord | None = None,
) -> AssessmentSummary:
    """Aggregate assessments conservatively; nothing missing becomes a pass.

    Structural validity is always recomputed internally (API trust note):
    there is no caller-supplied validation object that could establish
    graph validity.  Provenance is checked in two explicitly separated
    tiers (R2-01/R2-07): ``record_pins_verified`` recomputes every pin
    against the loaded inputs, and ``bundle_consistency_verified``
    additionally cross-checks the generation-result identity.  Without a
    result artifact the assessment stays conservatively unverified
    (``provenance_complete=False``, all affected outcomes unresolved) —
    unchecked consistency is never reported as verified.
    """

    candidate_snapshot = frozen_snapshot(candidate) if candidate is not None else None
    candidate_sha256 = (
        snapshot_sha256(candidate_snapshot) if candidate_snapshot is not None else None
    )
    case_sha = snapshot_sha256(case)
    context_sha = snapshot_sha256(context)
    rubric_sha = snapshot_sha256(packet)
    packet_sha = snapshot_sha256(packet)

    validation = (
        validate_candidate(candidate, case, context) if candidate is not None else None
    )
    structural_valid = bool(
        validation is not None
        and validation.valid
        and validation.candidate_sha256 == candidate_sha256
    )

    packet_identity_valid = (
        packet.case_id == case.case_id
        and packet.context_ref == case.context_ref
        and case.context_ref == context.context_id
    )

    record_pins_verified, provenance_mode, transport_kind = _provenance_state(
        provenance,
        case=case,
        context=context,
        candidate_sha256=candidate_sha256,
    )
    bundle_consistency_verified = generation_result_consistent(
        generation_result,
        provenance=provenance,
        case=case,
        context=context,
        candidate_sha256=candidate_sha256,
    )
    provenance_complete = record_pins_verified and bundle_consistency_verified

    packet_ids = {spec.requirement_id for spec in packet.requirements}
    # R2-02/R3-01: normalize every record exactly once through the fixed
    # schema before any membership, grouping or assessor access.  The
    # reconstruction is bounded to one record (never a whole-function
    # swallow): a record that cannot be reconstructed is invalid, is
    # counted, blocks a provisional pass and is never used as a dict/set
    # key.  Only normalized instances are consumed downstream.
    normalized: list[RequirementAssessment] = []
    invalid_records = 0
    invalid_requirement_ids: set[str] = set()
    for record in assessments:
        try:
            candidate_record = RequirementAssessment.model_validate(
                record.model_dump(mode="python", warnings=False)
            )
        except Exception:
            invalid_records += 1
            attributed = _attributable_requirement_id(record, packet_ids)
            if attributed is not None:
                invalid_requirement_ids.add(attributed)
            continue
        if candidate_record.requirement_id not in packet_ids:
            invalid_records += 1
            continue
        normalized.append(candidate_record)

    unsupported_count = len(candidate_snapshot.get("unsupported", [])) if candidate_snapshot else 0
    unresolved_count = len(candidate_snapshot.get("unresolved", [])) if candidate_snapshot else 0

    outcomes: list[RequirementOutcome] = []
    records_by_requirement: dict[str, list[RequirementAssessment]] = {}
    for record in normalized:
        records_by_requirement.setdefault(record.requirement_id, []).append(record)

    for spec in packet.requirements:
        records = records_by_requirement.get(spec.requirement_id, [])
        verdict: str | None = None
        record_valid = False
        reason_code = "MISSING_RECORD"
        if spec.requirement_id in invalid_requirement_ids:
            # An invalid record attributable to this requirement keeps it
            # invalid/unresolved even when a valid record also exists for it
            # (a rejected duplicate never becomes an accepted single record).
            reason_code = "RECORD_INVALID"
        elif not records:
            reason_code = "MISSING_RECORD"
        elif len(records) > 1:
            reason_code = "DUPLICATE_REQUIREMENT_RECORDS"
        else:
            record = records[0]
            record_valid = _stored_pins_match(
                record,
                case=case,
                candidate_sha256=candidate_sha256 or "",
                rubric_sha256=rubric_sha,
                packet=packet,
                context=context,
            )
            if not record_valid:
                reason_code = "PIN_MISMATCH"
            elif candidate_snapshot is None:
                reason_code = "CANDIDATE_MISSING"
            elif not _pointer_resolves(
                record.candidate_pointer, candidate_snapshot
            ):
                record_valid = False
                reason_code = "POINTER_UNGROUNDED"
            else:
                verdict = record.verdict
                reason_code = "OK"
        if verdict is None:
            verdict = "unresolved"
        outcomes.append(
            RequirementOutcome(
                requirement_id=spec.requirement_id,
                mandatory=spec.mandatory,
                verdict=verdict,
                record_valid=record_valid,
                reason_code=reason_code,
            )
        )

    # Unverified provenance affects every requirement: force the otherwise
    # OK outcomes to unresolved so the counts stay coherent with a
    # not_passed outcome (r6 A1); never a contradictory pass verdict.  The
    # reason distinguishes unverifiable pins from an unchecked bundle.
    if not provenance_complete:
        unverified_reason = (
            "PROVENANCE_UNVERIFIED"
            if not record_pins_verified
            else "GENERATION_RESULT_UNVERIFIED"
        )
        outcomes = [
            RequirementOutcome(
                requirement_id=outcome.requirement_id,
                mandatory=outcome.mandatory,
                verdict="unresolved",
                record_valid=False,
                reason_code=(
                    unverified_reason
                    if outcome.reason_code == "OK"
                    else outcome.reason_code
                ),
            )
            for outcome in outcomes
        ]

    mandatory = [o for o in outcomes if o.mandatory]
    non_mandatory = [o for o in outcomes if not o.mandatory]

    extra_valid = False
    extra_blocks = True
    extra_reason = "NO_REVIEW_RECORD"
    if extra_operations_review is not None:
        try:
            extra_reason = _review_blocking_reason(
                extra_operations_review,
                case=case,
                context=context,
                packet=packet,
                candidate_sha256=candidate_sha256,
                rubric_sha256=rubric_sha,
                candidate_snapshot=candidate_snapshot,
            )
        except Exception:
            # A malformed/forged review record blocks without leaking a
            # raw validation payload.
            extra_reason = "REVIEW_INVALID"
        extra_valid = extra_reason == "OK"
        extra_blocks = not extra_valid

    mandatory_all_pass = all(o.verdict == "pass" for o in mandatory) and bool(mandatory)
    no_unresolved = (
        all(o.verdict != "unresolved" for o in outcomes)
        and unresolved_count == 0
        and unsupported_count == 0
    )
    agent_records_only = all(
        record.assessor.kind == "agent"
        for records in records_by_requirement.values()
        for record in records
    )

    provisional = (
        provenance_complete
        and packet_identity_valid
        and invalid_records == 0
        and structural_valid
        and mandatory_all_pass
        and no_unresolved
        and not extra_blocks
        and agent_records_only
    )

    return AssessmentSummary(
        case_id=case.case_id,
        provenance_complete=provenance_complete,
        record_pins_verified=record_pins_verified,
        bundle_consistency_verified=bundle_consistency_verified,
        structural_valid=structural_valid,
        packet_identity_valid=packet_identity_valid,
        invalid_records=invalid_records,
        candidate_sha256=candidate_sha256,
        case_sha256=case_sha,
        context_sha256=context_sha,
        rubric_sha256=rubric_sha,
        evaluator_packet_sha256=packet_sha,
        requirement_set_sha256=packet.requirement_set_sha256,
        mandatory_pass=sum(1 for o in mandatory if o.verdict == "pass"),
        mandatory_fail=sum(1 for o in mandatory if o.verdict == "fail"),
        mandatory_unresolved=sum(1 for o in mandatory if o.verdict == "unresolved"),
        non_mandatory_pass=sum(1 for o in non_mandatory if o.verdict == "pass"),
        non_mandatory_fail=sum(1 for o in non_mandatory if o.verdict == "fail"),
        non_mandatory_unresolved=sum(
            1 for o in non_mandatory if o.verdict == "unresolved"
        ),
        unsupported_count=unsupported_count,
        unresolved_count=unresolved_count,
        extra_operations_review_valid=extra_valid,
        extra_operations_blocks=extra_blocks,
        extra_operations_reason=extra_reason,
        provenance_mode=provenance_mode if provenance_complete else None,
        provenance_transport_kind=transport_kind if provenance_complete else None,
        human_review_state="pending",
        outcome=(
            "provisional_agent_pass"
            if provisional
            else "complete_pass_unavailable_this_tranche"
            if False
            else "not_passed"
        ),
        requirement_outcomes=outcomes,
    )


def unavailable_complete_pass_note() -> str:
    """r3 A5: complete_pass is structurally defined but unavailable now."""

    return (
        "complete_pass requires a separately bound human-reviewed annotation "
        "artifact; no reviewed real cases exist in this tranche, so complete "
        "pass is unavailable_this_tranche and provisional_agent_pass is the "
        "maximum attainable outcome"
    )


__all__ = [
    "AssessorIdentity",
    "AssessmentSummary",
    "BLOCKING_JUDGMENTS",
    "EvaluatorPacket",
    "ExtraOperationsReview",
    "NodeReview",
    "RequirementAssessment",
    "RequirementOutcome",
    "RequirementSpec",
    "RUBRIC_VERSION",
    "assess_candidate",
    "generation_result_consistent",
    "requirement_set_sha256",
    "unavailable_complete_pass_note",
]