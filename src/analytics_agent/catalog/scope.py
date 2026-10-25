"""Trusted scope validation and the private-URI authority for the catalog.

The scope is caller-supplied trusted input.  Drafts and NL request text can
never alter it.  The URI authority implements the controlling r3 revision of
the private-namespace rule: no percent decoding is performed and any raw
``%`` is rejected outright, paths are checked component-wise, and the URI
must recompute byte-for-byte from its parsed pieces.
"""

from __future__ import annotations

import re
import unicodedata

from analytics_agent.catalog.contracts import CatalogScope

PRIVATE_BUCKETS = ("lumilake-private",)
CATALOG_MAX_COMPARE_ENTITIES = 4
DEMO_SOURCES = (
    "lumilake_demo.instrument_profile",
    "lumilake_demo.financial_income_statement",
    "lumilake_demo.ohlc_10m",
    "lumilake_demo.market_metrics",
    "lumilake_demo.news_metadata",
)

_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_ENTITY_RE = re.compile(r"^[A-Z0-9]{1,5}$")
_SCHEME = "s3://"


def normalize_entity(raw: str) -> str:
    """Return the normalized entity: NFKC -> strip -> uppercase.

    Any failure of the pinned ASCII grammar raises ``RenderError`` with code
    ``ENTITY_GRAMMAR``; the message never echoes the raw value.
    """

    if not isinstance(raw, str):
        raise _entity_error("entity is not a string")
    normalized = unicodedata.normalize("NFKC", raw).strip().upper()
    if not _ENTITY_RE.match(normalized):
        raise _entity_error("normalized entity fails grammar")
    return normalized


def _entity_error(reason: str, path: str = "entities") -> RenderError:
    from analytics_agent.catalog.contracts import RenderError

    return RenderError("ENTITY_GRAMMAR", path, reason)


def _scope_error(detail_code: str, path: str) -> RenderError:
    from analytics_agent.catalog.contracts import RenderError

    return RenderError("SCOPE_INVALID", path, detail_code)


def _uri_error(detail_code: str, path: str) -> RenderError:
    from analytics_agent.catalog.contracts import RenderError

    return RenderError("URI_UNSAFE", path, detail_code)


def _valid_segment(segment: str) -> bool:
    # fullmatch, not match(...$): Python's ``$`` also matches before a final
    # newline, so ``"runs\n"`` would otherwise pass the segment grammar.
    # Controls are rejected explicitly as well (fullmatch alone cannot
    # express the ``[^[:cntrl:]]`` constraint together with the pinned class).
    return (
        _SEGMENT_RE.fullmatch(segment) is not None
        and ".." not in segment
        and not segment.endswith(".")
        and all(ord(ch) >= 0x20 and ch != "\x7f" for ch in segment)
    )


def validate_scope(scope: CatalogScope) -> list[str]:
    """Validate a trusted :class:`CatalogScope` and return normalized entities.

    Returns the normalized, deduplicated entity list on success.  Any
    violation raises ``RenderError`` with code ``SCOPE_INVALID`` and a safe
    detail code; all failures fail closed.
    """

    if not scope.allowed_entities:
        raise _scope_error("ENTITIES_EMPTY", "allowed_entities")
    normalized: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(scope.allowed_entities):
        path = f"allowed_entities[{index}]"
        if not isinstance(raw, str):
            raise _scope_error("ENTITY_NOT_STRING", path)
        entity = unicodedata.normalize("NFKC", raw).strip().upper()
        if not _ENTITY_RE.match(entity):
            raise _scope_error("ENTITY_GRAMMAR", path)
        if entity in seen:
            raise _scope_error("ENTITY_DUPLICATE", path)
        seen.add(entity)
        normalized.append(entity)

    if not scope.allowed_data_sources:
        raise _scope_error("SOURCES_EMPTY", "allowed_data_sources")
    for index, source in enumerate(scope.allowed_data_sources):
        if source not in DEMO_SOURCES:
            raise _scope_error(
                "SOURCE_UNKNOWN", f"allowed_data_sources[{index}]"
            )

    if scope.output_bucket not in PRIVATE_BUCKETS:
        raise _scope_error("BUCKET_NOT_PRIVATE", "output_bucket")

    _validate_prefix(scope.output_prefix)

    if not 2 <= scope.max_compare_entities <= CATALOG_MAX_COMPARE_ENTITIES:
        raise _scope_error(
            "COMPARE_CAP_OUT_OF_RANGE", "max_compare_entities"
        )
    return normalized


def _validate_prefix(prefix: str) -> None:
    if not isinstance(prefix, str) or not prefix:
        raise _scope_error("PREFIX_EMPTY", "output_prefix")
    if "%" in prefix:
        raise _scope_error("PREFIX_PERCENT", "output_prefix")
    if "\\" in prefix:
        raise _scope_error("PREFIX_BACKSLASH", "output_prefix")
    if not prefix.endswith("/"):
        raise _scope_error("PREFIX_NOT_SLASH_TERMINATED", "output_prefix")
    segments = prefix.split("/")[:-1]
    for index, segment in enumerate(segments):
        if not _valid_segment(segment):
            raise _scope_error(
                "PREFIX_SEGMENT_INVALID", f"output_prefix[{index}]"
            )


def validate_private_uri(uri: str, scope: CatalogScope) -> None:
    """Validate a candidate private output URI against *scope*.

    The two-argument API validates the URI/prefix/request-segment structure
    only; comparing an external expected ``request_id`` is downstream (B5/B7).
    Controlling r3 rules: reject any raw ``%`` anywhere, reject ``@`` anywhere
    and any ``:`` after the scheme, no percent decoding, component-wise path
    checks, and recomposition must equal the input byte-for-byte.
    """

    if not isinstance(uri, str) or not uri:
        raise _uri_error("URI_EMPTY", "uri")
    if not uri.startswith(_SCHEME):
        raise _uri_error("SCHEME_NOT_S3", "uri")
    if uri.count(_SCHEME) != 1:
        raise _uri_error("SCHEME_DUPLICATED", "uri")
    if len(uri) > len(_SCHEME) and uri[len(_SCHEME)] == "/":
        raise _uri_error("EMPTY_AUTHORITY", "uri")
    if "%" in uri:
        raise _uri_error("PERCENT_ENCODING", "uri")
    if "@" in uri:
        raise _uri_error("AUTHORITY_AT", "uri")

    rest = uri[len(_SCHEME):]
    if ":" in rest:
        raise _uri_error("COLON_AFTER_SCHEME", "uri")

    slash = rest.find("/")
    if slash < 1:
        raise _uri_error("BUCKET_EMPTY", "uri")
    bucket = rest[:slash]
    path = rest[slash + 1:]
    if bucket != scope.output_bucket:
        raise _uri_error("BUCKET_MISMATCH", "uri")

    if any(ch in path for ch in ("?", "#", "\\", "\x00")):
        raise _uri_error("PATH_FORBIDDEN_CHAR", "uri")
    for ch in path:
        if ord(ch) < 0x20 or ch == "\x7f":
            raise _uri_error("PATH_CONTROL_CHAR", "uri")

    if not path:
        raise _uri_error("PATH_EMPTY", "uri")
    if not path.endswith("/"):
        raise _uri_error("PATH_NOT_SLASH_TERMINATED", "uri")
    segments = path.split("/")[:-1]
    if any(segment == "" for segment in segments):
        raise _uri_error("PATH_EMPTY_SEGMENT", "uri")
    for segment in segments:
        if not _valid_segment(segment):
            raise _uri_error("PATH_SEGMENT_INVALID", "uri")
    if ".." in path:
        raise _uri_error("PATH_TRAVERSAL", "uri")

    prefix = scope.output_prefix
    if not path.startswith(prefix):
        raise _uri_error("PREFIX_MISMATCH", "uri")
    run_segment = path[len(prefix):]
    if run_segment.endswith("/"):
        run_segment = run_segment[:-1]
    if "/" in run_segment:
        raise _uri_error("RUN_EXTRA_SEGMENTS", "uri")
    if not _valid_segment(run_segment):
        raise _uri_error("RUN_SEGMENT_INVALID", "uri")
    if len(segments) == 0 or segments[-1] != run_segment:
        raise _uri_error("RUN_SEGMENT_MISMATCH", "uri")

    recomposed = _SCHEME + bucket + "/" + "/".join(segments) + "/"
    if recomposed != uri:
        raise _uri_error("RECOMPOSITION_MISMATCH", "uri")