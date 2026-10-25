"""Pilot orchestration: generate/assess/fixture runs with bounded artifacts.

Approved plan r2 section 10, r3 A4/A5, r4 B3.  Behavior:

- ``ArtifactStore`` pins the output directory by file descriptor after a
  no-follow component walk from the filesystem root (any symlink in the
  chain is rejected); the final directory must be owned by the current
  euid.  All writes are fd-relative (``dir_fd``), so post-init ancestor
  substitution cannot divert or alias them.  Publication is: bounded
  serialization -> private ``O_CREAT|O_EXCL|O_NOFOLLOW`` staging ->
  ``fchmod(0600)`` -> ``fsync`` -> atomic no-clobber ``os.link`` publish ->
  unlink own staging -> best-effort dir fsync.  Cleanup removes only this
  operation's own staging files.
- Default run bundles persist ``candidate.json`` (the verbatim model output;
  protected sensitive output that may echo request wording — never
  sanitized, r4 B3) plus hash-only ``planner_result.json``,
  ``provenance.json`` and ``report.json``.  Raw request/input/context/
  response content is persisted only with explicit ``--capture-raw`` as
  clearly labeled protected files.  Credentials are never persisted.
- ``assess`` recomputes structural validation from the raw candidate plus
  the explicitly pinned generation input and context artifacts, verifying
  their hashes against the bundle's recorded provenance; missing or
  mismatched provenance is reported as incomplete and yields unresolved
  outcomes, never a pass (r3 A4/r3 A5).
- Fixture mode is explicitly labeled; fixture results can never be
  relabelled real evidence.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from analytics_agent.catalog.canonical import canonical_json_bytes, loads_strict
from analytics_agent.dynamic.models import (
    ContextPackage,
    DynamicValidationResult,
    GenerationInput,
    GenerationProvenance,
    PlannerConfig,
    PlannerResultRecord,
    StrictContract,
    TransportClassification,
    frozen_snapshot,
    snapshot_sha256,
)
from analytics_agent.inference.base import ProviderMetadata
from analytics_agent.dynamic.evaluation import (
    AssessmentSummary,
    AssessorIdentity,
    EvaluatorPacket,
    ExtraOperationsReview,
    RequirementAssessment,
    assess_candidate,
    generation_result_consistent,
)
from analytics_agent.dynamic.validation import validate_candidate
from pydantic import ConfigDict, Field

RUN_ID_RE = r"^[a-z0-9][a-z0-9._-]{0,62}$"
_REPORT_BYTE_CAP = 1024 * 1024

LIMITATIONS: tuple[str, ...] = (
    "logical DAG only; not executable in Lumilake; no SQL compiler/emitter",
    "lumilake_admission=not_run; business_execution=not_run; output_quality=not_evaluated",
    "request-time composition only; no runtime replanning",
    "no memory migration or correction retrieval; generation cannot load evaluator packets",
    "all development cases are agent-drafted with human case review pending; provisional outcomes only",
    "complete_pass is unavailable in this tranche; no held-out quotas, no formal accuracy data",
    "publishedDate and statement date are TEXT with parsing semantics pending; quarter vocabulary unverified; text ordering is deterministic byte-order (semantics review-level)",
    "declared semantics: null never satisfies predicates; divide-by-zero yields null; no blank-string handling",
    "summarize/synthesize instructions are semantically unverified",
    "F2 absent-entity null+flag requirement stays unresolved; F1 first-nonblank stays unsupported",
    "no new dependencies; no infra/model provisioning",
)

# Truthful per-run transport wording: a live configured transport is never
# described as mocked, a mock/injected run never claims real inference, and a
# run whose classification could not be established claims neither (LE-01).
_MOCK_TRANSPORT_LIMITATION = (
    "no real model/endpoint call in this run; injected/fake transport is a "
    "test double and never evidence-eligible"
)
_LIVE_TRANSPORT_LIMITATION = (
    "live local-http transport configured for this run; configuration is not "
    "execution attestation and evidence promotion remains deferred "
    "(evidence_eligible=false)"
)
_UNKNOWN_TRANSPORT_LIMITATION = (
    "transport classification unavailable for this run; the validated "
    "transport metadata does not establish a live-configured local-http "
    "entry, so neither live-configured nor test-double is claimed"
)


def limitations_for(
    *, live_configured: bool | None, test_double: bool | None = None
) -> list[str]:
    """Per-run limitations with honest transport wording (LE-01).

    A proven live-configured non-test entry says so; a proven test double says
    so; anything else — missing or unusable metadata, or validated non-test
    metadata that is not the configured local-http entry — claims neither.
    """

    if live_configured is True:
        transport_sentence = _LIVE_TRANSPORT_LIMITATION
    elif test_double is True:
        transport_sentence = _MOCK_TRANSPORT_LIMITATION
    else:
        transport_sentence = _UNKNOWN_TRANSPORT_LIMITATION
    return [
        *LIMITATIONS[:3],
        transport_sentence,
        *LIMITATIONS[3:],
    ]


def _trusted_provider_metadata(value: Any) -> ProviderMetadata | None:
    """Reconstruct the metadata *value* it is given — never an adapter.

    The value must reconstruct through the fixed existing
    ``ProviderMetadata`` contract; a forged, partial or otherwise unusable
    value is not a trusted metadata record, so the caller reports unknown
    labels instead of treating its claims as facts.
    """

    if value is None:
        return None
    try:
        return ProviderMetadata.model_validate(
            value.model_dump(mode="python", warnings=False)
        )
    except Exception:
        return None


def classify_transport(
    *,
    adapter_kind: str,
    metadata: Any,
    config_sha256: str | None,
    manifest_sha256: str | None,
) -> TransportClassification:
    """Transport labels from reconstructed, validated provider metadata.

    Using the local-http implementation is not the same claim as being a
    configured non-test transport: ``live_configured_transport`` additionally
    requires validated metadata proving ``test_double is False`` and the
    configured config/manifest identity hashes.  Missing or unusable metadata
    yields unknown labels (``None``) — never fake and never live — while a
    proven test double keeps its test-only wording.  ``evidence_eligible`` is
    never promoted in this slice: configuration is not attestation.
    """

    provider = _trusted_provider_metadata(metadata)
    if provider is None:
        return TransportClassification()
    test_double = bool(provider.test_double)
    live = (
        adapter_kind == "local_http"
        and provider.test_double is False
        and config_sha256 is not None
        and manifest_sha256 is not None
    )
    return TransportClassification(
        live_configured_transport=live,
        test_double=test_double,
        evidence_eligible=False,
        config_sha256=config_sha256,
        manifest_sha256=manifest_sha256,
    )


class PilotError(RuntimeError):
    """Payload-free honest pilot failure."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}{': ' + detail if detail else ''}")
        self.code = code


class RunReport(StrictContract):
    schema_version: str = Field(default="dynamic-run-report/v1")
    mode: str = Field(min_length=1, max_length=32)
    run_id: str = Field(min_length=1, max_length=64)
    case_id: str | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)
    generation_status: str | None = None
    disposition: str | None = None
    structural_valid: bool | None = None
    assessment: dict[str, Any] | None = None
    business_execution: str = "not_run"
    lumilake_admission: str = "not_run"
    output_quality: str = "not_evaluated"
    fixture_mode: bool = False
    transport: dict[str, Any] | None = None
    observed: dict[str, Any] | None = None
    live_configured_transport: bool | None = None
    test_double: bool | None = None
    evidence_eligible: bool | None = None
    # A report that did not classify its transport claims neither live nor
    # test-double wording (LE-01): the default is the unknown sentence.
    limitations: list[str] = Field(
        default_factory=lambda: limitations_for(live_configured=None)
    )


_CHILD_CREATE_TIMEOUT_SECONDS = 10.0
_CHILD_CREATE_SCRIPT = """\
import os, stat, sys
fd = int(sys.argv[1]); name = sys.argv[2]
os.umask(0)
try:
    os.mkdir(name, 0o700, dir_fd=fd)
except FileExistsError:
    sys.exit(3)
try:
    created_fd = os.open(
        name, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=fd,
    )
except OSError:
    sys.exit(4)
try:
    info = os.fstat(created_fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        sys.exit(5)
    if stat.S_IMODE(info.st_mode) != 0o700:
        sys.exit(6)
    sys.stdout.write("%d %d" % (info.st_dev, info.st_ino))
finally:
    os.close(created_fd)
"""


def _mkdir_exact_no_follow(parent_fd: int, name: str) -> tuple[int, int]:
    """Create one directory with an exact 0700 mode; return its identity.

    R2-08: the parent's umask is never read or changed and no name-based
    permission is ever repaired.  Creation runs in an isolated child
    interpreter; ``pass_fds`` hands over the parent-pinned directory fd so
    the child creates inside the exact directory the parent opened.  The
    child sets ``umask(0)`` locally, creates the entry, opens it with a
    no-follow descriptor, validates directory/owner/exact-mode and reports
    bounded identity evidence ``(st_dev, st_ino)``.

    The caller reopens the name with ``O_NOFOLLOW`` and compares identity
    before use.  Precise guarantee: the reopened identity matches the
    identity the child observed and validated, and a substituted entry is
    rejected without mutation.  This is not proof of the original ``mkdir``
    inode and not universal race protection; it claims no isolation from an
    actor holding equivalent same-UID authority over the parent.
    """

    import subprocess
    import sys

    if not sys.executable:
        raise PilotError(
            "DIR_CREATION_UNSUPPORTED", "no interpreter for isolated creation"
        )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD_CREATE_SCRIPT, str(parent_fd), name],
            pass_fds=(parent_fd,),
            capture_output=True,
            timeout=_CHILD_CREATE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # subprocess.run kills and reaps the child before re-raising.
        raise PilotError(
            "DIR_CREATION_TIMEOUT", "isolated creation timed out"
        ) from None
    except OSError:
        raise PilotError(
            "DIR_CREATION_FAILED", "isolated creation could not start"
        ) from None
    if proc.returncode == 3:
        raise PilotError(
            "DIR_CREATION_RACE", "directory appeared during creation"
        )
    if proc.returncode != 0:
        raise PilotError("DIR_CREATION_FAILED", "isolated creation failed")
    try:
        device_text, inode_text = proc.stdout.decode("ascii").strip().split(" ")
        return int(device_text), int(inode_text)
    except Exception:
        raise PilotError(
            "DIR_CREATION_UNVERIFIED", "creation identity unavailable"
        ) from None


class ArtifactStore:
    """FD-pinned, no-follow, atomic, no-clobber artifact publication (r3 A4).

    The final directory may be created when absent (only the final component);
    every ancestor must already exist, be a real directory and contain no
    symlinks.  The pinned directory must be owned by the current euid.
    """

    def __init__(self, out_dir: str | Path, *, create: bool = True) -> None:
        path = Path(out_dir).absolute()
        raw = str(path)
        if raw != os.path.normpath(raw) or ".." in path.parts:
            raise PilotError("PATH_TRAVERSAL", "output path is not normalized")
        current_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for position, component in enumerate(path.parts[1:]):
                is_final = position == len(path.parts) - 2
                try:
                    next_fd = os.open(
                        component,
                        os.O_RDONLY
                        | os.O_DIRECTORY
                        | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=current_fd,
                    )
                except FileNotFoundError:
                    if is_final and create:
                        identity = _mkdir_exact_no_follow(current_fd, component)
                        try:
                            next_fd = os.open(
                                component,
                                os.O_RDONLY
                                | os.O_DIRECTORY
                                | getattr(os, "O_NOFOLLOW", 0),
                                dir_fd=current_fd,
                            )
                        except OSError as exc:
                            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                                raise PilotError(
                                    "SYMLINK_ANCESTOR",
                                    "symlink in output path chain",
                                ) from None
                            raise PilotError(
                                "OUT_DIR_UNAVAILABLE",
                                "output path component is unavailable",
                            ) from None
                        created = os.fstat(next_fd)
                        if (
                            not stat.S_ISDIR(created.st_mode)
                            or created.st_uid != os.geteuid()
                            or stat.S_IMODE(created.st_mode) != 0o700
                            or (created.st_dev, created.st_ino) != identity
                        ):
                            os.close(next_fd)
                            raise PilotError(
                                "DIR_IDENTITY_MISMATCH",
                                "created directory identity did not verify",
                            )
                    else:
                        raise PilotError(
                            "OUT_DIR_UNAVAILABLE",
                            "output path component is unavailable",
                        ) from None
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.EMLINK):
                        raise PilotError(
                            "SYMLINK_ANCESTOR", "symlink in output path chain"
                        ) from None
                    raise PilotError(
                        "OUT_DIR_UNAVAILABLE", "output path component is unavailable"
                    ) from None
                os.close(current_fd)
                current_fd = next_fd
                info = os.fstat(current_fd)
                if not stat.S_ISDIR(info.st_mode):
                    raise PilotError("OUT_DIR_NOT_DIRECTORY")
            info = os.fstat(current_fd)
            if info.st_uid != os.geteuid():
                raise PilotError(
                    "OUT_DIR_NOT_USER_OWNED", "output directory is not user-owned"
                )
        except Exception:
            os.close(current_fd)
            raise
        self._fd = current_fd
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def subdir(self, name: str) -> "ArtifactStore":
        """Create/attach a no-clobber run subdirectory pinned by fd."""

        self._validate_component_name(name)
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        created_identity: tuple[int, int] | None = None
        try:
            fd = os.open(name, flags, dir_fd=self._fd)
        except FileNotFoundError:
            created_identity = _mkdir_exact_no_follow(self._fd, name)
            try:
                fd = os.open(name, flags, dir_fd=self._fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PilotError("SYMLINK_RUN_DIR") from None
                raise
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PilotError("SYMLINK_RUN_DIR") from None
            raise
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            os.close(fd)
            raise PilotError("RUN_DIR_INVALID")
        if created_identity is not None and (
            stat.S_IMODE(info.st_mode) != 0o700
            or (info.st_dev, info.st_ino) != created_identity
        ):
            os.close(fd)
            raise PilotError(
                "DIR_IDENTITY_MISMATCH",
                "created run directory identity did not verify",
            )
        child = ArtifactStore.__new__(ArtifactStore)
        child._fd = fd
        child._path = self._path / name
        return child

    @staticmethod
    def _validate_component_name(name: str) -> None:
        import re

        if not re.fullmatch(RUN_ID_RE, name) or ".." in name or name.startswith("-"):
            raise PilotError("RUN_ID_INVALID")

    def publish(self, name: str, payload: dict[str, Any]) -> None:
        """Bounded serialize -> staging -> fsync -> atomic link publish."""

        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
        ).encode("utf-8")
        if len(encoded) > _REPORT_BYTE_CAP:
            raise PilotError("REPORT_OVERSIZE", "serialized artifact exceeds 1 MiB")
        self.publish_bytes(name, encoded)

    def publish_bytes(self, name: str, data: bytes) -> None:
        """Byte-exact publication through the same fd-pinned staging path.

        The final artifact is exactly ``data`` (no re-serialization), and
        the staging mode is set with ``os.fchmod`` on the creation fd before
        the first write — never by reopening through the umask-dependent
        path (DP-10), so restrictive umask values cannot break publication.
        """

        self._validate_component_name(name)
        if len(data) > _REPORT_BYTE_CAP:
            raise PilotError("REPORT_OVERSIZE", "artifact exceeds 1 MiB")
        staging = f"{name}.staging-{secrets.token_hex(8)}"
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        staging_fd = os.open(
            staging,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | nofollow,
            0o600,
            dir_fd=self._fd,
        )
        try:
            self._write_staging(staging_fd, data)
        except BaseException:
            try:
                os.close(staging_fd)
            except OSError:
                pass
            try:
                os.unlink(staging, dir_fd=self._fd)
            except FileNotFoundError:
                pass
            raise
        try:
            os.link(staging, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        except FileExistsError:
            # Collision: the existing artifact stays untouched; remove only
            # this operation's own staging file before failing honestly.
            try:
                os.unlink(staging, dir_fd=self._fd)
            except FileNotFoundError:
                pass
            raise PilotError("ARTIFACT_COLLISION", f"{name} already exists") from None
        except Exception:
            # Interrupted publish: clean only this operation's own staging file
            # and report the partial failure honestly.
            try:
                os.unlink(staging, dir_fd=self._fd)
            except FileNotFoundError:
                pass
            raise
        else:
            try:
                os.unlink(staging, dir_fd=self._fd)
            except FileNotFoundError:
                pass
            try:
                os.fsync(self._fd)
            except OSError:
                pass  # dir fsync unavailable on some platforms; publish is atomic

    @staticmethod
    def _write_staging(fd: int, data: bytes) -> None:
        """Set exact mode on the creation fd, write all bytes, fsync, close."""

        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise PilotError("ARTIFACT_WRITE_FAILURE")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)

    def write_protected(self, name: str, payload: dict[str, Any]) -> None:
        """Protected opt-in capture: clearly labeled, 0600, no-clobber."""

        self.publish(name, payload)

    def read(self, name: str) -> dict[str, Any]:
        import re

        if not re.fullmatch(RUN_ID_RE, name):
            raise PilotError("RUN_ID_INVALID")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(name, os.O_RDONLY | nofollow, dir_fd=self._fd)
        try:
            with os.fdopen(fd, "rb") as handle:
                text = handle.read(_REPORT_BYTE_CAP + 1).decode("utf-8")
        except UnicodeDecodeError:
            raise PilotError("ARTIFACT_READ_FAILURE") from None
        value = loads_strict(text)
        if not isinstance(value, dict):
            raise PilotError("ARTIFACT_NOT_OBJECT")
        return value

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "ArtifactStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Loading helpers
# ---------------------------------------------------------------------------


def load_json_file(path: str | Path) -> dict[str, Any]:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise PilotError(
            "ARTIFACT_UNREADABLE", "input artifact cannot be read"
        ) from None
    if len(data) > _REPORT_BYTE_CAP:
        raise PilotError("INPUT_OVERSIZE", "input artifact exceeds 1 MiB")
    try:
        value = loads_strict(data.decode("utf-8"))
    except (UnicodeDecodeError, Exception) as exc:
        raise PilotError("INPUT_PARSE_FAILURE", "input artifact is not strict JSON") from None
    if not isinstance(value, dict):
        raise PilotError("INPUT_NOT_OBJECT")
    return value


def load_generation_input(path: str | Path) -> GenerationInput:
    """Structural rejection: evaluator packets cannot serve as generation input."""

    if Path(path).name == "evaluation-gold.json":
        raise PilotError(
            "EVALUATOR_INPUT_FORBIDDEN",
            "evaluator artifacts cannot be generation inputs",
        )
    raw = load_json_file(path)
    return GenerationInput.model_validate(raw)


def load_context(path: str | Path) -> ContextPackage:
    return ContextPackage.model_validate(load_json_file(path))


def load_evaluator_packet(path: str | Path) -> EvaluatorPacket:
    return EvaluatorPacket.model_validate(load_json_file(path))


def load_assessment_records(
    path: str | Path,
) -> tuple[list[RequirementAssessment], dict[str, ExtraOperationsReview]]:
    """Load assessment records plus extra-ops reviews keyed by case_id."""

    raw = load_json_file(path)
    assessments = [
        RequirementAssessment.model_validate(entry)
        for entry in raw.get("assessments", [])
    ]
    reviews: dict[str, ExtraOperationsReview] = {}
    for entry in raw.get("extra_operations_reviews", []):
        review = ExtraOperationsReview.model_validate(entry)
        if review.case_id in reviews:
            raise PilotError(
                "DUPLICATE_EXTRA_OPS_REVIEW", f"{review.case_id} reviewed twice"
            )
        reviews[review.case_id] = review
    return assessments, reviews


# ---------------------------------------------------------------------------
# Generate
# ---------------------------------------------------------------------------


def run_generate(
    *,
    case: GenerationInput,
    context: ContextPackage,
    adapter: Any,
    config: PlannerConfig,
    store: ArtifactStore,
    run_id: str,
    fixture_mode: bool = False,
    capture_raw: bool = False,
    include_report: bool = True,
) -> dict[str, Any]:
    """Run one bounded generation and persist the default bundle (r3 A4/r4 B3).

    With ``include_report=False`` the caller publishes the single final
    ``report.json`` itself (used by fixture mode to attach the assessment).
    """

    from analytics_agent.dynamic.planner import generate_plan

    outcome = generate_plan(case, context, adapter, config)
    validation: DynamicValidationResult | None = None
    if outcome.candidate is not None:
        validation = validate_candidate(outcome.candidate, case, context)

    # One typed v2 producer/reader contract (r7 C1): failed generations keep
    # a complete, retained bundle with a null candidate hash.
    provenance = GenerationProvenance(
        case_id=case.case_id,
        case_sha256=snapshot_sha256(case),
        context_ref=context.context_id,
        context_sha256=snapshot_sha256(context),
        candidate_canonical_sha256=outcome.candidate_canonical_sha256,
        request_sha256=snapshot_sha256(case.request),
        prompt_sha256=outcome.prompt_sha256,
        config_snapshot=outcome.config_snapshot,
        mode="fixtures" if fixture_mode else "generate",
        transport_trace=outcome.transport_trace,
    )

    # Per-run transport truthfulness (LE-01): one classification, derived from
    # the adapter's own *validated* metadata value plus the configured
    # snapshots (no secret values; only the env-var *name*), is reused for the
    # saved record and the report.  Configuration is not execution attestation.
    adapter_kind = outcome.transport_trace.adapter_kind
    adapter_config = getattr(adapter, "config", None)
    adapter_manifest = getattr(adapter, "manifest", None)
    config_dump = (
        adapter_config.model_dump(mode="python", warnings=False)
        if adapter_config is not None
        else None
    )
    manifest_dump = (
        adapter_manifest.model_dump(mode="python", warnings=False)
        if adapter_manifest is not None
        else None
    )
    classification = classify_transport(
        adapter_kind=adapter_kind,
        metadata=getattr(adapter, "metadata", None),
        config_sha256=(
            snapshot_sha256(config_dump) if config_dump is not None else None
        ),
        manifest_sha256=(
            snapshot_sha256(manifest_dump) if manifest_dump is not None else None
        ),
    )
    live_configured = classification.live_configured_transport
    transport_record: dict[str, Any] = {
        "adapter_kind": adapter_kind,
        "live_configured_transport": live_configured,
        "test_double": classification.test_double,
        "evidence_eligible": classification.evidence_eligible,
        "config": config_dump,
        "config_sha256": classification.config_sha256,
        "manifest": manifest_dump,
        "manifest_sha256": classification.manifest_sha256,
    }

    if outcome.candidate is not None:
        # r4 B3/r8 C7: candidate.json is protected sensitive output (may
        # echo request wording) published as the frozen candidate's
        # canonical bytes verbatim — byte-equal, never re-serialized.
        store.publish_bytes(
            "candidate.json",
            canonical_json_bytes(frozen_snapshot(outcome.candidate)),
        )
    # One typed generation-result contract (R2-07): the same record the
    # assessment side reconstructs, written for success and failure alike.
    result_record = PlannerResultRecord(
        case_id=outcome.case_id,
        generation_status=outcome.generation_status,
        disposition=outcome.disposition,
        candidate_canonical_sha256=outcome.candidate_canonical_sha256,
        prompt_sha256=outcome.prompt_sha256,
        context_sha256=outcome.context_sha256,
        input_sha256=outcome.input_sha256,
        config_snapshot=outcome.config_snapshot,
        transport_trace=outcome.transport_trace,
        error_code=outcome.error_code,
        observation=outcome.observation,
        transport=classification,
    )
    store.publish(
        "planner_result.json",
        result_record.model_dump(mode="python", warnings=False),
    )
    store.publish(
        "provenance.json", provenance.model_dump(mode="python", warnings=False)
    )

    observed_record = (
        outcome.observation.model_dump(mode="python", warnings=False)
        if outcome.observation is not None
        else None
    )

    report = RunReport(
        mode="fixtures" if fixture_mode else "generate",
        run_id=run_id,
        case_id=case.case_id,
        provenance={
            "request_sha256": provenance.request_sha256,
            "case_sha256": provenance.case_sha256,
            "context_ref": provenance.context_ref,
            "context_sha256": provenance.context_sha256,
            "candidate_canonical_sha256": provenance.candidate_canonical_sha256,
            "mode": provenance.mode,
            "transport_adapter_kind": provenance.transport_trace.adapter_kind,
        },
        generation_status=outcome.generation_status,
        disposition=outcome.disposition,
        structural_valid=(validation.valid if validation else None),
        fixture_mode=fixture_mode,
        transport=transport_record,
        observed=observed_record,
        live_configured_transport=classification.live_configured_transport,
        test_double=classification.test_double,
        evidence_eligible=classification.evidence_eligible,
        limitations=limitations_for(
            live_configured=classification.live_configured_transport,
            test_double=classification.test_double,
        ),
    )
    report_dict = report.model_dump(mode="python", warnings=False)
    if include_report:
        store.publish("report.json", report_dict)

    if capture_raw:
        labeled = {
            "warning": (
                "protected opt-in raw capture; contains private request/"
                "input/context content and bounded observed transport bytes; "
                "never for default publication"
            ),
            "request": case.request,
            "generation_input": frozen_snapshot(case),
            "context": frozen_snapshot(context),
        }
        if outcome.candidate is not None:
            labeled["candidate"] = frozen_snapshot(outcome.candidate)
        if outcome.observation is not None:
            labeled["transport_observed"] = observed_record
        if outcome.raw_observation is not None:
            labeled["raw_observation"] = outcome.raw_observation.model_dump(
                mode="python", warnings=False
            )
            labeled["capture_note"] = (
                "raw capture is bounded; wire_capture_truncated/"
                "content_capture_truncated and the observed/captured byte "
                "counts disclose any bound.  Capture truncation is not model "
                "truncation (see finish_reason)."
            )
        store.write_protected("raw_capture.json", labeled)

    return report_dict


# ---------------------------------------------------------------------------
# Assess
# ---------------------------------------------------------------------------


def _failure_bundle_accepted(
    *,
    result_record: PlannerResultRecord | None,
    provenance: GenerationProvenance | None,
    case: GenerationInput,
    context: ContextPackage,
) -> bool:
    """True only for a genuine, identity-consistent failed-generation bundle.

    Requires the reconstructed result record to prove a failure (failure
    status with a null candidate hash and an error code, enforced by the
    record's own invariants) and every identity pin to agree with the
    provenance record and the loaded inputs.  Anything else keeps the
    ordinary unreadable-artifact error.
    """

    if result_record is None or provenance is None:
        return False
    if result_record.generation_status not in ("transport_failure", "parse_failure"):
        return False
    if result_record.candidate_canonical_sha256 is not None:
        return False
    return generation_result_consistent(
        result_record,
        provenance=provenance,
        case=case,
        context=context,
        candidate_sha256=None,
    )


def run_assess(
    *,
    candidate_path: str | Path | None,
    generation_input_path: str | Path,
    context_path: str | Path,
    evaluator_packet_path: str | Path,
    assessments_path: str | Path,
    provenance_path: str | Path | None,
    store: ArtifactStore,
    run_id: str,
    planner_result_path: str | Path | None = None,
) -> dict[str, Any]:
    """Recompute structural validity from pinned inputs; verify provenance.

    Both bundle shapes are supported (R2-07): a success bundle loads the
    candidate and cross-checks the generation-result identity, while a
    failure bundle (no candidate file, ``candidate_path=None``) is accepted
    only when the reconstructed result record and provenance prove the
    failure and agree on every identity pin — an arbitrary missing or
    corrupt artifact still raises the ordinary error.  Generation mode and
    transport classification are copied from the *verified* record, never
    from a CLI default (r7 C1/C2); unverified provenance leaves all
    affected outcomes unresolved with coherent counts.
    """

    case = load_generation_input(generation_input_path)
    context = load_context(context_path)
    packet = load_evaluator_packet(evaluator_packet_path)
    assessments, extra_reviews = load_assessment_records(assessments_path)
    extra_review = extra_reviews.get(case.case_id)

    provenance: GenerationProvenance | None = None
    if provenance_path is not None:
        try:
            provenance = GenerationProvenance.model_validate(
                load_json_file(provenance_path)
            )
        except PilotError:
            raise
        except Exception:
            # A v1-shaped or otherwise unusable record never verifies.
            provenance = None

    result_path = planner_result_path
    if result_path is None and provenance_path is not None:
        result_path = Path(provenance_path).with_name("planner_result.json")
    result_record: PlannerResultRecord | None = None
    if result_path is not None and Path(result_path).exists():
        try:
            result_record = PlannerResultRecord.model_validate(
                load_json_file(result_path)
            )
        except PilotError:
            raise
        except Exception:
            # An unusable result artifact simply never verifies.
            result_record = None

    candidate: dict[str, Any] | None = None
    candidate_file = None if candidate_path is None else Path(candidate_path)
    if candidate_file is not None and candidate_file.exists():
        candidate = load_json_file(candidate_file)
    elif not _failure_bundle_accepted(
        result_record=result_record,
        provenance=provenance,
        case=case,
        context=context,
    ):
        raise PilotError("ARTIFACT_UNREADABLE", "input artifact cannot be read")

    summary: AssessmentSummary = assess_candidate(
        case=case,
        context=context,
        candidate=candidate,
        packet=packet,
        assessments=assessments,
        extra_operations_review=extra_review,
        provenance=provenance,
        generation_result=result_record,
    )

    verified_mode = (
        summary.provenance_mode if summary.provenance_complete else None
    )

    # One verified reader (LE-02/LE-02b): the loaded generation record is the
    # only source, and only after this assessment verified its identity pins
    # and bundle consistency — never the mode, the adapter kind or an
    # unrelated report.  The bounded observation is inherited whenever the
    # verified record carries one, independently of whether it also carries a
    # transport classification, while classification and eligibility come
    # only from the transport block: a legacy record keeps unknown
    # labels/eligibility with its observation intact, and anything unverified
    # or contradictory promotes neither.
    verified_record = (
        result_record
        if summary.provenance_complete and result_record is not None
        else None
    )
    saved_transport = (
        verified_record.transport if verified_record is not None else None
    )
    observed_record = (
        verified_record.observation.model_dump(mode="python", warnings=False)
        if verified_record is not None and verified_record.observation is not None
        else None
    )
    if saved_transport is not None:
        live_configured: bool | None = saved_transport.live_configured_transport
        test_double: bool | None = saved_transport.test_double
        evidence_eligible: bool | None = saved_transport.evidence_eligible
        transport_record: dict[str, Any] | None = {
            "adapter_kind": summary.provenance_transport_kind,
            "live_configured_transport": live_configured,
            "test_double": test_double,
            "evidence_eligible": evidence_eligible,
            "config_sha256": saved_transport.config_sha256,
            "manifest_sha256": saved_transport.manifest_sha256,
            "source": (
                "saved generation record; identity pins verified against the "
                "loaded inputs (internal consistency, not attestation)"
            ),
        }
    else:
        live_configured = None
        test_double = None
        evidence_eligible = None
        transport_record = None

    report = RunReport(
        mode=verified_mode or "assess",
        run_id=run_id,
        case_id=case.case_id,
        provenance={
            "request_sha256": provenance.request_sha256 if provenance else None,
            "case_sha256": summary.case_sha256,
            "context_ref": case.context_ref,
            "context_sha256": summary.context_sha256,
            "candidate_canonical_sha256": summary.candidate_sha256,
            "evaluator_packet_sha256": summary.evaluator_packet_sha256,
            "requirement_set_sha256": summary.requirement_set_sha256,
            "provenance_verified": summary.provenance_complete,
            "record_pins_verified": summary.record_pins_verified,
            "bundle_consistency_verified": summary.bundle_consistency_verified,
            "mode": summary.provenance_mode,
            "transport_adapter_kind": summary.provenance_transport_kind,
            "generation_status": (
                result_record.generation_status
                if result_record is not None
                else None
            ),
        },
        generation_status=(
            result_record.generation_status if result_record is not None else None
        ),
        structural_valid=summary.structural_valid,
        assessment=summary.model_dump(mode="python", warnings=False),
        fixture_mode=(verified_mode == "fixtures"),
        transport=transport_record,
        observed=observed_record,
        live_configured_transport=live_configured,
        test_double=test_double,
        evidence_eligible=evidence_eligible,
        limitations=limitations_for(
            live_configured=live_configured, test_double=test_double
        ),
    )
    store.publish("report.json", report.model_dump(mode="python", warnings=False))
    return report.model_dump(mode="python", warnings=False)


# ---------------------------------------------------------------------------
# Fixture mode
# ---------------------------------------------------------------------------


def run_fixture_pilot(
    *,
    fixtures_dir: str | Path,
    store: ArtifactStore,
    config: PlannerConfig | None = None,
) -> list[dict[str, Any]]:
    """Explicit fixture/test mode; outputs labeled fixture, not real evidence.

    Per case: generate (bundle without report) -> validate -> assess -> one
    final report publish.  Intermediate bundle files are published by
    ``run_generate`` with ``include_report=False`` so the single final
    ``report.json`` is written exactly once.
    """

    from analytics_agent.inference import FakeInferenceAdapter

    fixtures = Path(fixtures_dir)
    context = ContextPackage.model_validate(
        load_json_file(fixtures / "fixture_contexts.json")
    )
    requests = {
        entry["case_id"]: GenerationInput.model_validate(entry)
        for entry in load_json_file(fixtures / "fixture_requests.json")["requests"]
    }
    candidates = load_json_file(fixtures / "fixture_candidates_valid.json")[
        "candidates"
    ]
    packets_raw = load_json_file(fixtures / "fixture_evaluator_packets.json")[
        "packets"
    ]
    assessments, extra_reviews = load_assessment_records(
        fixtures / "assessments_dev.json"
    )

    config = config or PlannerConfig(seed=17, temperature=0.0, max_tokens=2048)
    reports: list[dict[str, Any]] = []
    for case_id, case in requests.items():
        candidate = candidates[case_id]
        run_id = f"fixture-{case_id}"
        run_store = store.subdir(run_id)
        try:
            adapter = FakeInferenceAdapter(candidate)
            gen_report = run_generate(
                case=case,
                context=context,
                adapter=adapter,
                config=config,
                store=run_store,
                run_id=run_id,
                fixture_mode=True,
                include_report=False,
            )
            packet = EvaluatorPacket.model_validate(packets_raw[case_id])
            case_assessments = [
                record for record in assessments if record.case_id == case_id
            ]
            case_review = extra_reviews.get(case_id)
            # Real round trip (r7 C1): the assessment reads the provenance
            # record this run actually produced.
            provenance = GenerationProvenance.model_validate(
                run_store.read("provenance.json")
            )
            result_record = PlannerResultRecord.model_validate(
                run_store.read("planner_result.json")
            )
            summary = assess_candidate(
                case=case,
                context=context,
                candidate=candidate,
                packet=packet,
                assessments=case_assessments,
                extra_operations_review=case_review,
                provenance=provenance,
                generation_result=result_record,
            )
            gen_report["assessment"] = summary.model_dump(
                mode="python", warnings=False
            )
            gen_report["assessment"]["fixture_not_real_evidence"] = True
            final_report = {
                **gen_report,
                "business_execution": "not_run",
                "lumilake_admission": "not_run",
                "output_quality": "not_evaluated",
                "fixture_mode": True,
                "fixture_not_real_evidence": True,
                "limitations": list(LIMITATIONS),
            }
            run_store.publish("report.json", final_report)
            reports.append(final_report)
        finally:
            run_store.close()
    return reports


__all__ = [
    "ArtifactStore",
    "LIMITATIONS",
    "classify_transport",
    "limitations_for",
    "PilotError",
    "RunReport",
    "load_assessment_records",
    "load_context",
    "load_evaluator_packet",
    "load_generation_input",
    "load_json_file",
    "run_assess",
    "run_fixture_pilot",
    "run_generate",
]