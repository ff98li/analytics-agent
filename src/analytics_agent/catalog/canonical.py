"""Canonical JSON serialization and safety guards for catalog artifacts.

Byte-stable canonicalization is the backbone of evidence hashing, catalog
hashes and context binding.  The canonical form follows the pinned Phase 2
conventions: sorted keys, compact separators, UTF-8, ``ensure_ascii=False``
and ``allow_nan=False``.  Dict insertion order never matters; list order
always does.  Only JSON-native values with string keys are accepted, and the
recursive guard is bounded by an explicit depth budget so cyclic or over-deep
structures raise a stable :class:`CanonicalizationError` instead of an
uncaught ``RecursionError``.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

MAX_CANONICAL_DEPTH = 64


class CanonicalizationError(ValueError):
    """Stable error for non-canonical or non-JSON-safe input.

    The message never echoes raw values, so a rejected payload cannot leak
    through diagnostics.
    """

    def __init__(self, reason: str, *, path: str = "$") -> None:
        super().__init__(f"canonicalization failed at {path}: {reason}")
        self.reason = reason
        self.path = path


def assert_json_safe(value: Any) -> None:
    """Recursively validate that *value* is representable as canonical JSON.

    Allowed: ``None``, ``bool``, finite ``int``/``float``, ``str``, ``list``
    and ``dict`` with string keys only.  Rejected with
    :class:`CanonicalizationError`: tuples, sets, bytes, datetimes, non-string
    dict keys, any other type, non-finite floats and invalid Unicode (lone
    surrogates).  The recursion carries an explicit depth budget bounded by
    :data:`MAX_CANONICAL_DEPTH`, so cycles and over-deep nesting are converted
    into stable errors rather than ``RecursionError``.

    Depth convention: the top-level scalar has depth 0; a container is
    entered before its children are visited, so children of the top-level
    container are at depth 1.
    """

    _assert_json_safe(value, 0, "$")


def _assert_json_safe(value: Any, depth: int, path: str) -> None:
    if depth > MAX_CANONICAL_DEPTH:
        raise CanonicalizationError(
            f"value deeper than MAX_CANONICAL_DEPTH={MAX_CANONICAL_DEPTH}",
            path=path,
        )
    if value is None or type(value) is bool:
        return
    # bool is an int subclass; the exact-type check above already handled it.
    if type(value) is int:
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise CanonicalizationError("non-finite float", path=path)
        return
    if type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CanonicalizationError(
                "invalid unicode in string", path=path
            ) from exc
        return
    if type(value) is list:
        child_depth = depth + 1
        for index, item in enumerate(value):
            _assert_json_safe(item, child_depth, f"{path}[{index}]")
        return
    if type(value) is dict:
        for key in value:
            if type(key) is not str:
                raise CanonicalizationError("non-string dict key", path=path)
            try:
                key.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise CanonicalizationError(
                    "invalid unicode in dict key", path=path
                ) from exc
        child_depth = depth + 1
        # Key positions are structural: paths never embed raw dict keys so a
        # rejected payload cannot leak through diagnostics.
        for index, (_key, item) in enumerate(value.items()):
            _assert_json_safe(item, child_depth, f"{path}.key[{index}]")
        return
    type_name = type(value).__name__
    raise CanonicalizationError(f"unsupported type {type_name}", path=path)


def canonical_json_bytes(value: Any) -> bytes:
    """Return the canonical UTF-8 JSON encoding of *value*.

    Dict insertion order does not affect the result; list order is
    significant.  Non-JSON-safe input raises :class:`CanonicalizationError`.
    """

    _assert_json_safe(value, 0, "$")
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (UnicodeEncodeError, ValueError, RecursionError) as exc:
        # Boundary conversion for raw serializer failures (e.g. integers
        # beyond the interpreter's int-to-string digit limit): always a
        # payload-free stable error, never a leaked exception.
        raise CanonicalizationError("value is not serializably canonical") from exc


def canonical_sha256(value: Any) -> str:
    """Return the SHA-256 hex digest over the canonical bytes of *value*."""

    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _reject_constant(token: Any) -> Any:
    raise CanonicalizationError("non-finite float literal")


def _reject_duplicate(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            # Structural diagnostic only: never embed the rejected key or
            # value so a private payload cannot leak through the error.
            raise CanonicalizationError("duplicate JSON key")
        result[key] = item
    return result


def loads_strict(text: str) -> Any:
    """Load JSON text strictly: duplicate keys and non-finite literals are
    rejected and the parsed result is checked by :func:`assert_json_safe`.

    Malformed input raises a stable :class:`CanonicalizationError`, never an
    uncaught parser exception.
    """

    if not isinstance(text, str):
        raise CanonicalizationError("input is not a string")
    try:
        value = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate,
        )
    except CanonicalizationError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        # RecursionError boundary: extremely deep JSON text can exhaust the
        # recursive decoder before any depth guard here runs; convert it to
        # the stable payload-free error instead of leaking it.
        raise CanonicalizationError("malformed JSON") from exc
    assert_json_safe(value)
    return value