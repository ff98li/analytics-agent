"""Strict Phase 2 catalog contracts for drafts, edits, scope, context,
rendered jobs and template/fragment/role definitions.

All models extend the frozen :class:`~analytics_agent.models.StrictModel`
(``extra="forbid"``) but declare strict field types (``StrictStr``,
``StrictBool``, ``StrictInt`` or strict containers) so Pydantic never coerces
draft or scope inputs: tuple-to-list, string-to-int, numeric/string-to-bool
and scalar-to-list coercion all raise ``ValidationError``.  Catalog-owned
template, fragment and role contracts (B3) are trusted authoring data; the
renderer, validator and scorers that consume them arrive in later batches.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from analytics_agent.models import JobSpec, StrictModel


class EditAction(StrictModel):
    """A single pinned compare-v2 edit; the complete DSL for this slice."""

    action: Literal["set_flag"]
    flag: Literal["include_market_context"]
    value: StrictBool


class TypedDraft(StrictModel):
    """Typed model output validated before any rendering."""

    draft_schema: Literal["phase2-draft/v0.1"]
    template_id: StrictStr = Field(min_length=1)
    entities: list[StrictStr] = Field(default_factory=list, strict=True)
    edit_spec: list[EditAction] = Field(default_factory=list, strict=True)


class CatalogScope(StrictModel):
    """Caller-supplied trusted scope; drafts and NL text can never expand it."""

    scope_version: StrictStr = "phase2-scope/v0.1"
    allowed_entities: list[StrictStr] = Field(strict=True)
    allowed_data_sources: list[StrictStr] = Field(strict=True)
    output_bucket: StrictStr = "lumilake-private"
    output_prefix: StrictStr = "runs/"
    max_compare_entities: StrictInt = 4


class RenderContext(StrictModel):
    """Trusted per-request provenance; no invented defaults."""

    request_id: StrictStr = Field(min_length=1)
    nl_request: StrictStr = Field(min_length=1)
    generator_id: StrictStr = Field(min_length=1)
    model_artifact: StrictStr | None = None
    prompt_version: StrictStr | None = None
    memory_snapshot: StrictStr | None = None


class RenderedJob(StrictModel):
    """Renderer output wrapping a complete :class:`JobSpec` plus catalog
    provenance.  ``active_required_sources`` is the required r3 field: the
    sorted physical-source list resolved from active fragments at render
    time.  Omission is a contract violation, not a silent default."""

    job_spec: JobSpec
    catalog_version: StrictStr
    catalog_hash: StrictStr
    draft_hash: StrictStr
    rendered_workflow_hash: StrictStr
    active_required_sources: list[StrictStr] = Field(strict=True)


class RenderError(ValueError):
    """Stable render failure exposing ``.code`` and ``.path``.

    The message never echoes raw SQL, prompt or payload values.
    """

    def __init__(self, code: str, path: str, detail: str) -> None:
        super().__init__(f"{code} at {path}: {detail}")
        self.code = code
        self.path = path
        self.detail = detail


class FragmentSpec(StrictModel):
    """One catalog-owned executable fragment plus its physical sources.

    ``required_sources`` lists physical table names only — CTE names are
    never declared.  The declaration is trusted authoring data used for
    scope authorization and registry self-consistency; it is not a scan of
    candidate SQL.
    """

    kind: Literal["sql", "prompt", "config"]
    text: StrictStr
    required_sources: list[StrictStr] = Field(default_factory=list, strict=True)


class RoleBinding(StrictModel):
    """A semantic role key assigned to nodes by exact content equality.

    ``content`` is the catalog-derived reference intrinsic payload of the
    op (placeholder-substituted); ``role_key`` is the multiset key, e.g.
    ``["entity_query", "AAPL"]`` or ``["synthesis"]``.  Per-template role
    content must be unique so matching can never be ambiguous.
    """

    role_key: tuple[StrictStr, ...]
    content: dict[str, Any]


class RelationRule(StrictModel):
    """One required or forbidden relation between role keys.

    ``kind`` ``requires`` means the destination role must consume the
    source role; ``forbids`` fails validation when the relation is
    present.  Output-facing rules use the reserved destination
    ``("output", name)``.
    """

    kind: Literal["requires", "forbids"]
    source_role: tuple[StrictStr, ...]
    destination_role: tuple[StrictStr, ...]


class TemplateEntry(StrictModel):
    """One catalog template: identity, fragments, DSL allowlist and the
    evaluation mapping.  All content is catalog-owned trusted data.
    """

    template_id: StrictStr
    family: StrictStr
    provenance: Literal["project_defined"]
    schema_version: StrictStr
    min_entities: StrictInt
    max_entities: StrictInt
    entity_placeholder: StrictStr = "{symbol}"
    edit_allowlist: list[EditAction] = Field(default_factory=list, strict=True)
    fragments: dict[str, FragmentSpec] = Field(strict=True)
    allowed_op_types: list[StrictStr] = Field(strict=True)
    output_storage_class: Literal["USER_PRIVATE"] = "USER_PRIVATE"
    forbidden_capabilities: list[StrictStr] = Field(
        default_factory=lambda: ["external_network", "shell", "host_path"],
        strict=True,
    )
    roles: list[RoleBinding]
    required_relations: list[RelationRule] = Field(
        default_factory=list, strict=True
    )
    forbidden_relations: list[RelationRule] = Field(
        default_factory=list, strict=True
    )
    workflow_outputs: list[tuple[StrictStr, StrictStr]] = Field(strict=True)