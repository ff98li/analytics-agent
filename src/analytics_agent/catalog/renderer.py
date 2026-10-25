"""Deterministic catalog renderer: TypedDraft -> complete JobSpec.

The renderer is the only component that composes executable content.  All
SQL, prompts, config, structural outputs and aggregate rows come from the
trusted registry's catalog-owned fragments; the draft carries only the
template id, entities and closed edit actions.  Scope decisions honor
``TypedDraft`` fields exclusively — NL request text never enters scope or
content decisions.  The output URI is composed and checked through the
single :func:`~analytics_agent.catalog.scope.validate_private_uri` authority
plus the request-id grammar; ``storage_class`` is fixed to ``USER_PRIVATE``.

Determinism: the same (draft, scope, context, catalog revision) renders
byte-identical ``rendered_workflow`` values and identical hashes.  No B0-style
default fallback exists: a missing entity is an error, never a guess.
"""

from __future__ import annotations

import re

from analytics_agent.catalog import registry as _registry
from analytics_agent.catalog.canonical import canonical_json_bytes, canonical_sha256
from analytics_agent.catalog.contracts import (
    CatalogScope,
    EditAction,
    RenderContext,
    RenderedJob,
    RenderError,
    TypedDraft,
)
from analytics_agent.catalog.scope import normalize_entity, validate_private_uri, validate_scope
from analytics_agent.models import JobSpec, PlannerMetadata, PolicyMetadata, JobOutput, LogicalPlan, request_fingerprint

_REQUEST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")

_RENDER_ERROR_CODES = (
    "TEMPLATE_UNKNOWN",
    "ENTITY_MISSING",
    "ENTITY_CARDINALITY",
    "ENTITY_UNKNOWN",
    "ENTITY_DUPLICATE",
    "ENTITY_GRAMMAR",
    "EDIT_UNKNOWN",
    "EDIT_FORBIDDEN_TEMPLATE",
    "EDIT_DUPLICATE",
    "REQUEST_ID_INVALID",
    "SCOPE_INVALID",
    "URI_UNSAFE",
)


def _render_fail(code: str, path: str, detail: str) -> RenderError:
    return RenderError(code, path, detail)


def _validate_request_id(request_id: str) -> None:
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise _render_fail("REQUEST_ID_INVALID", "request_id", "grammar")
    if ".." in request_id or request_id.endswith("."):
        raise _render_fail("REQUEST_ID_INVALID", "request_id", "dot")
    if "%" in request_id or "/" in request_id or "\\" in request_id:
        raise _render_fail("REQUEST_ID_INVALID", "request_id", "forbidden-char")


def _resolve_edits(draft: TypedDraft, entry) -> bool:
    """Validate the closed edit DSL for *entry* and return the flag state."""

    seen_flags: set[str] = set()
    include_market = False
    for action in draft.edit_spec:
        if not isinstance(action, EditAction):
            raise _render_fail("EDIT_UNKNOWN", "edit_spec", "not an EditAction")
        if action.action != "set_flag" or action.flag != "include_market_context":
            raise _render_fail("EDIT_UNKNOWN", "edit_spec", "action")
        allowed = any(
            allowed.flag == action.flag for allowed in entry.edit_allowlist
        )
        if not allowed:
            raise _render_fail(
                "EDIT_FORBIDDEN_TEMPLATE", "edit_spec", "flag not allowed"
            )
        if action.flag in seen_flags:
            raise _render_fail("EDIT_DUPLICATE", "edit_spec", "flag")
        seen_flags.add(action.flag)
        if action.flag == "include_market_context":
            include_market = action.value
    return include_market


def render_draft(draft: TypedDraft, scope: CatalogScope, context: RenderContext) -> RenderedJob:
    """Render *draft* against trusted *scope*/*context* into a RenderedJob.

    Raises :class:`~analytics_agent.catalog.contracts.RenderError` with
    stable codes for any unknown template, entity, cardinality, edit, scope
    or URI failure.  The result embeds the trusted registry's catalog
    version/hash, the draft hash and the rendered-workflow hash.
    """

    normalized_scope_entities = validate_scope(scope)
    _validate_request_id(context.request_id)

    entry = _registry.get_template(draft.template_id)
    if entry is None:
        raise _render_fail("TEMPLATE_UNKNOWN", "template_id", "not in registry")

    if not draft.entities:
        raise _render_fail("ENTITY_MISSING", "entities", "empty")
    entities: list[str] = []
    seen: set[str] = set()
    for raw in draft.entities:
        try:
            entity = normalize_entity(raw)
        except RenderError as exc:
            raise _render_fail("ENTITY_GRAMMAR", "entities", exc.detail) from exc
        if entity in seen:
            raise _render_fail("ENTITY_DUPLICATE", "entities", "duplicate")
        seen.add(entity)
        entities.append(entity)

    if not entry.min_entities <= len(entities) <= entry.max_entities:
        raise _render_fail(
            "ENTITY_CARDINALITY",
            "entities",
            f"expected {entry.min_entities}..{entry.max_entities}",
        )
    if (
        entry.template_id == "project.compare-v2"
        and len(entities) > scope.max_compare_entities
    ):
        raise _render_fail(
            "ENTITY_CARDINALITY",
            "entities",
            "exceeds scope max_compare_entities",
        )
    for entity in entities:
        if entity not in normalized_scope_entities:
            raise _render_fail("ENTITY_UNKNOWN", "entities", "out of scope")

    include_market = _resolve_edits(draft, entry)

    workflow = _registry._expand(entry, entities, include_market)

    active_fragments: list[str] = []
    if entry.template_id == "project.profile-v2":
        active_fragments = [entry.fragments["profile_sql"]]
    elif include_market:
        active_fragments = [
            entry.fragments["fundamentals_sql"],
            entry.fragments["market_sql"],
        ]
    else:
        active_fragments = [entry.fragments["fundamentals_sql"]]
    active_required_sources = sorted(
        {source for fragment in active_fragments for source in fragment.required_sources}
    )

    output_uri = f"s3://{scope.output_bucket}/{scope.output_prefix}{context.request_id}/"
    try:
        validate_private_uri(output_uri, scope)
    except RenderError as exc:
        raise _render_fail("URI_UNSAFE", "output.uri", exc.detail) from exc

    job_spec = JobSpec(
        request_id=context.request_id,
        request_fingerprint=request_fingerprint(context.nl_request),
        nl_request=context.nl_request,
        disposition="generate",
        logical_plan=LogicalPlan(
            template_id=draft.template_id,
            edit_spec=[action.model_dump() for action in draft.edit_spec],
        ),
        bindings={
            "symbols": {"kind": "literal_list", "values": list(entities)}
        },
        output=JobOutput(
            storage_class=entry.output_storage_class,
            uri=output_uri,
        ),
        rendered_workflow=workflow,
        policy=PolicyMetadata(
            execution_domain="LOCAL_TRUSTED",
            forbidden_capabilities=list(entry.forbidden_capabilities),
        ),
        planner_metadata=PlannerMetadata(
            generator_id=context.generator_id,
            model_artifact=context.model_artifact,
            prompt_version=context.prompt_version,
            catalog_version=_registry.CATALOG_VERSION,
            memory_snapshot=context.memory_snapshot,
        ),
    )

    draft_hash = canonical_sha256(draft.model_dump(mode="json"))
    rendered_workflow_hash = canonical_sha256(workflow)
    assert canonical_json_bytes(workflow)  # workflow must be canonicalizable

    return RenderedJob(
        job_spec=job_spec,
        catalog_version=_registry.CATALOG_VERSION,
        catalog_hash=_registry.catalog_hash(),
        draft_hash=draft_hash,
        rendered_workflow_hash=rendered_workflow_hash,
        active_required_sources=active_required_sources,
    )